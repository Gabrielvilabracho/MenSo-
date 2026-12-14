"""Install a verified MenSo release on a fresh, disconnected Ubuntu ARM64 builder."""

import argparse
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile


UNITS = ("menso.service", "menso-backup.service", "menso-backup.timer")
_HIGH_PRIORITY_UNITS = (
    "etc/systemd/system.control", "run/systemd/system.control",
    "run/systemd/transient", "run/systemd/generator.early",
)
_MENSO = {
    "mcp_server.py", "schema.sql", "requirements.txt",
    *(f"menso/{name}.py" for name in (
        "__init__", "exchange", "opencode_ids", "service", "session", "storage", "tui", "tui_projects"
    )),
}
_DEPLOY = {f"deploy/linux/{name}" for name in (
    "check_data_volume.py", "backup_sqlite.py", "upload_backup.py", "backup_job.py", *UNITS
)}
_TOOLS = {
    "aws_cli": ("awscli-arm64.zip", (2, 17, 34), ("/usr/local/bin/aws", "/usr/bin/aws")),
    "ssm_agent": ("amazon-ssm-agent-arm64.deb", (3, 3, 40, 0), (
        "/usr/bin/amazon-ssm-agent", "/snap/amazon-ssm-agent/current/amazon-ssm-agent",
    )),
}
_ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C.UTF-8",
    "PIP_CONFIG_FILE": os.devnull,
}


class ImageError(Exception):
    """The build could not be verified or installed."""


def require_platform(system, machine, os_release, implementation, version):
    if (system, machine, os_release.get("ID"), os_release.get("VERSION_ID"),
        implementation, tuple(version[:2])) != ("linux", "aarch64", "ubuntu", "24.04", "cpython", (3, 12)):
        raise ImageError("The installer requires Ubuntu 24.04 ARM64 with CPython 3.12")


def _digest(source, expected, label, destination=None):
    if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise ImageError(f"Missing or invalid approved SHA-256 for {label}")
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ImageError(f"Expected a regular file for {label}")
            if destination is None:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("wb") as target:
                    shutil.copyfileobj(stream, target)
                with destination.open("rb") as target:
                    actual = hashlib.file_digest(target, "sha256").hexdigest()
    except OSError:
        raise ImageError(f"Missing or unreadable local input for {label}") from None
    if actual != expected:
        raise ImageError(f"SHA-256 mismatch for {label}")


def _protected_path(root, relative, *, directory=False):
    """Check all visited ancestors, including the targets of base executable links."""
    pending = deque(Path(relative).parts)
    if not pending or Path(relative).is_absolute():
        raise ImageError(f"Unsafe image path: {relative}")
    current = root
    owner = os.geteuid()
    root_info = root.lstat()
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != owner or root_info.st_mode & 0o022:
        raise ImageError("Unsafe image root")
    links = 0
    while pending:
        part = pending.popleft()
        if part == "..":
            if current == root:
                raise ImageError(f"Unsafe image path: {relative}")
            current = current.parent
            continue
        path = current / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            if directory:
                return path.joinpath(*pending)
            raise ImageError(f"Missing base executable: {relative}") from None
        if info.st_uid != owner:
            raise ImageError(f"Unsafe image path: {path}")
        if stat.S_ISLNK(info.st_mode):
            links += 1
            if directory or links > 40:
                raise ImageError(f"Unsafe image link: {path}")
            target = path.readlink()
            if target.is_absolute():
                current = root
                target = target.relative_to("/")
            pending.extendleft(reversed(target.parts))
            continue
        expected_type = stat.S_ISDIR if pending or directory else stat.S_ISREG
        if info.st_mode & 0o022 or not expected_type(info.st_mode):
            raise ImageError(f"Unsafe image path: {path}")
        current = path
    return current


def verify_inputs(manifest, inputs, stage, base_root=Path("/")):
    fields = {"schema", "release", "menso", "deployment", "wheels", *_TOOLS}
    if not isinstance(manifest, dict) or set(manifest) != fields or manifest["schema"] != 1:
        raise ImageError("Invalid pilot image input manifest")
    release = manifest["release"]
    if (not isinstance(release, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", release)
            or release.lower().endswith("rc1")):
        raise ImageError("An approved new release ID is required; the 29.10 rc1 is incomplete")

    artifacts = {}
    for section, required in (("menso", _MENSO), ("deployment", _DEPLOY)):
        files = manifest[section]
        if not isinstance(files, dict) or set(files) != required:
            raise ImageError(f"Incorrect file inventory for {section}")
        for name, entry in files.items():
            if not isinstance(entry, dict) or (section == "deployment" and not entry.get("version")):
                raise ImageError(f"Missing manifest entry or version for {name}")
            artifacts[name] = entry.get("sha256")

    wheels = manifest["wheels"]
    if not isinstance(wheels, dict) or not wheels:
        raise ImageError("An approved offline wheel set is required")
    for name, checksum in wheels.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]+\.whl", name):
            raise ImageError("Wheel names must be local .whl basenames")
        artifacts[f"wheels/{name}"] = checksum

    base_binaries = {}
    for tool, (artifact, floor, base_paths) in _TOOLS.items():
        entry = manifest[tool]
        if not isinstance(entry, dict) or entry.get("mode") not in ("base", "local"):
            raise ImageError(f"Missing approved {tool} input")
        mode, version, checksum = entry["mode"], entry.get("version"), entry.get("sha256")
        fields = {"mode", "version", "sha256", "path"} if mode == "base" else {"mode", "version", "sha256"}
        if set(entry) != fields:
            raise ImageError(f"Invalid manifest fields for {tool}")
        if (not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,6}(\.[0-9]{1,6})+", version)
                or len(version.split(".")) != len(floor) or tuple(map(int, version.split("."))) < floor):
            raise ImageError(f"Missing or unsupported approved {tool} version")
        present = [path for path in base_paths if (base_root / path.lstrip("/")).exists()]
        if mode == "local":
            if present:
                raise ImageError(f"{tool} is already present; approve the base binary instead")
            artifacts[artifact] = checksum
        else:
            path = entry["path"]
            if present != [path]:
                raise ImageError(f"Invalid or shadowed base binary path for {tool}")
            binary = _protected_path(base_root, path.lstrip("/"))
            _digest(binary, checksum, tool)
            base_binaries[tool] = binary
    for name, checksum in artifacts.items():
        _digest(inputs / name, checksum, name, stage / name)
    for tool, binary in base_binaries.items():
        _tool_version(tool, str(binary), manifest[tool])
    return manifest


def _run(*command):
    result = subprocess.run(command, check=True, env=_ENV, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return result.stdout


def _tool_version(tool, binary, entry):
    flag, pattern = {
        "aws_cli": ("--version", r"^aws-cli/([0-9.]+)(?:\s|$)"),
        "ssm_agent": ("-version", r"^(?:SSM Agent version:\s*)?([0-9.]+)(?:\s|$)"),
    }[tool]
    match = re.search(pattern, _run(binary, flag).strip(), re.MULTILINE)
    if not match or match[1] != entry["version"]:
        raise ImageError(f"Installed {tool} version did not match the manifest")


def install(plan, stage, root):
    prefix = root / "opt/menso"
    masks = root / "etc/systemd/system"
    units = root / "usr/local/lib/systemd/system"
    for path in ("opt", "etc/systemd/system", "usr/local/lib/systemd/system", *_HIGH_PRIORITY_UNITS):
        _protected_path(root, path, directory=True)
    if plan["aws_cli"]["mode"] == "local":
        _protected_path(root, "usr/local/bin", directory=True)
        if os.path.lexists(root / "usr/local/aws-cli"):
            raise ImageError("Use a fresh image without an existing AWS CLI install directory")
    for directory in _HIGH_PRIORITY_UNITS:
        for unit in UNITS:
            if os.path.lexists(root / directory / unit):
                raise ImageError(f"Existing higher-priority systemd unit: {unit}")
    if any(os.path.lexists(path) for path in (
        prefix, root / "etc/menso", root / "var/lib/menso",
        *(directory / unit for directory in (masks, units) for unit in UNITS),
    )):
        raise ImageError("Use a fresh image without an existing MenSo installation or configuration")

    # Persistent masks take precedence over packaged units without contacting systemd.
    masks.mkdir(parents=True, exist_ok=True)
    for unit in UNITS:
        (masks / unit).symlink_to("/dev/null")

    release = prefix / "releases" / plan["release"]
    release.mkdir(parents=True)
    _run("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
         "--shell", "/usr/sbin/nologin", "menso")
    for name in (*plan["menso"], *plan["deployment"]):
        destination = release / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(stage / name, destination)
        destination.chmod(0o644)

    _run("/usr/bin/python3.12", "-I", "-B", "-m", "venv", str(release / ".venv"))
    python = str(release / ".venv/bin/python")
    pip = (python, "-I", "-B", "-m", "pip", "--disable-pip-version-check")
    _run(*pip, "install", "--no-index", "--no-deps", "--only-binary=:all:", "--no-cache-dir",
         *(str(stage / "wheels" / name) for name in sorted(plan["wheels"])))
    _run(*pip, "check")
    _run(python, "-E", "-B", str(release / "mcp_server.py"), "--help")

    aws, ssm = plan["aws_cli"], plan["ssm_agent"]
    if aws["mode"] == "local":
        _run("/usr/bin/unzip", "-q", str(stage / "awscli-arm64.zip"), "-d", str(stage))
        _run(str(stage / "aws/install"), "--install-dir", "/usr/local/aws-cli", "--bin-dir", "/usr/local/bin")
        _tool_version("aws_cli", "/usr/local/bin/aws", aws)
    if ssm["mode"] == "local":
        _run("/usr/bin/dpkg", "--install", str(stage / "amazon-ssm-agent-arm64.deb"))
        _tool_version("ssm_agent", "/usr/bin/amazon-ssm-agent", ssm)

    units.mkdir(parents=True, exist_ok=True)
    for unit in UNITS:
        destination = units / unit
        shutil.copyfile(stage / "deploy/linux" / unit, destination)
        destination.chmod(0o644)
    (release / "image-inputs.json").write_text(json.dumps(plan, indent=2) + "\n")
    for directory, subdirs, files in os.walk(release):
        for path in (Path(directory) / name for name in (*subdirs, *files)):
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o022)
    (prefix / "current").symlink_to(Path("releases") / plan["release"])


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--manifest", type=Path, required=True, help="Reviewed release manifest")
    parser.add_argument("--inputs", type=Path, required=True, help="Directory holding the local artifacts")
    args = parser.parse_args()
    try:
        os_release = platform.freedesktop_os_release() if sys.platform == "linux" else {}
        require_platform(sys.platform, platform.machine(), os_release, sys.implementation.name, sys.version_info)
        if os.geteuid() != 0:
            raise ImageError("The installer must run as root in the disposable builder")
        os.umask(0o022)
        manifest = json.loads(args.manifest.read_text())
        with tempfile.TemporaryDirectory(prefix="menso-image-", dir="/var/tmp") as scratch:
            stage = Path(scratch)
            plan = verify_inputs(manifest, args.inputs, stage)
            install(plan, stage, Path("/"))
    except (ImageError, OSError, ValueError, subprocess.CalledProcessError) as error:
        reason = str(error) if isinstance(error, ImageError) else "could not read inputs or complete a build command"
        print(f"MenSo image preparation failed: {reason}. Do not capture this builder.", file=sys.stderr)
        return 1
    print(f"Installed MenSo {manifest['release']}; MenSo units are masked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
