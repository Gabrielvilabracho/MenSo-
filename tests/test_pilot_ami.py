import hashlib
import json
from pathlib import Path
import runpy
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


_DEPLOY = Path(__file__).resolve().parents[1] / "deploy/linux"
_INSTALLER = _DEPLOY / "install_pilot_image.py"
_MANIFEST = _DEPLOY / "pilot-image-inputs.json"


class PilotImageTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.api = runpy.run_path(str(_INSTALLER))
        self.manifest = json.loads(_MANIFEST.read_text())
        self.inputs = self.root / "inputs"
        self.stage = self.root / "stage"
        self.stage.mkdir()
        self.image = self.root / "image"
        self.image.mkdir()
        self.manifest["release"] = "synthetic-pilot"
        for section in ("menso", "deployment"):
            for name in self.manifest[section]:
                self.manifest[section][name]["sha256"] = self.fixture(name)
        wheel = "mcp-1.30.0-py3-none-any.whl"
        self.manifest["wheels"] = {wheel: self.fixture(f"wheels/{wheel}")}
        self.manifest["aws_cli"] = {
            "mode": "local", "version": "2.17.34", "sha256": self.fixture("awscli-arm64.zip"),
        }
        self.manifest["ssm_agent"] = {
            "mode": "local", "version": "3.3.40.0", "sha256": self.fixture("amazon-ssm-agent-arm64.deb"),
        }

    def fixture(self, relative):
        path = self.inputs / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = f"synthetic fixture for {relative}".encode()
        path.write_bytes(payload)
        return hashlib.sha256(payload).hexdigest()

    def test_incomplete_or_altered_artifacts_block_before_any_installation(self):
        verify = self.api["verify_inputs"]
        error = self.api["ImageError"]
        with patch.object(subprocess, "run") as client:
            with self.assertRaisesRegex(error, "release"):
                verify(json.loads(_MANIFEST.read_text()), self.inputs, self.stage, self.image)
            path = self.inputs / "deploy/linux/backup_job.py"
            original = path.read_bytes()
            path.write_bytes(b"altered backup job")
            with self.assertRaisesRegex(error, "SHA-256 mismatch.*backup_job"):
                verify(self.manifest, self.inputs, self.stage, self.image)
            path.write_bytes(original)
            (self.inputs / "amazon-ssm-agent-arm64.deb").unlink()
            with self.assertRaisesRegex(error, "Missing or unreadable.*amazon-ssm-agent"):
                verify(self.manifest, self.inputs, self.stage, self.image)
            client.assert_not_called()
        self.assertEqual(list(self.image.iterdir()), [])

    def test_wrong_platform_is_rejected(self):
        check = self.api["require_platform"]
        error = self.api["ImageError"]
        for platform, machine, distro, version in (
            ("darwin", "arm64", "ubuntu", (3, 12)),
            ("linux", "x86_64", "ubuntu", (3, 12)),
            ("linux", "aarch64", "debian", (3, 12)),
            ("linux", "aarch64", "ubuntu", (3, 13)),
        ):
            with self.subTest(platform=platform, machine=machine, distro=distro, version=version):
                with self.assertRaisesRegex(error, "Ubuntu 24.04 ARM64 with CPython 3.12"):
                    check(platform, machine, {"ID": distro, "VERSION_ID": "24.04"}, "cpython", version)
        check("linux", "aarch64", {"ID": "ubuntu", "VERSION_ID": "24.04"}, "cpython", (3, 12))

    def test_install_plan_only_uses_verified_local_inputs_and_masks_units(self):
        plan = self.api["verify_inputs"](self.manifest, self.inputs, self.stage, self.image)
        executed = []

        def fake(command, **kwargs):
            executed.append(command)
            self.assertTrue(all((self.image / "etc/systemd/system" / unit).is_symlink()
                                for unit in self.api["UNITS"]))
            outputs = {"--version": "aws-cli/2.17.34 Python/example", "-version": "SSM Agent version: 3.3.40.0"}
            return subprocess.CompletedProcess(command, 0, stdout=outputs.get(command[-1], ""))

        with patch.object(subprocess, "run", side_effect=fake):
            self.api["install"](plan, self.stage, self.image)
        release = self.image / "opt/menso/releases/synthetic-pilot"
        self.assertEqual((self.image / "opt/menso/current").resolve(), release)
        self.assertEqual(json.loads((release / "image-inputs.json").read_text()), self.manifest)
        self.assertEqual(stat.S_IMODE((release / "mcp_server.py").stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(release.stat().st_mode) & 0o022, 0)
        for unit in self.api["UNITS"]:
            self.assertEqual((self.image / "etc/systemd/system" / unit).readlink(), Path("/dev/null"))
            self.assertTrue((self.image / "usr/local/lib/systemd/system" / unit).is_file())
        pip = next(cmd for cmd in executed if "install" in cmd and "pip" in cmd)
        self.assertTrue({"--no-index", "--no-deps", "--only-binary=:all:"} <= set(pip))
        self.assertEqual([arg for arg in pip if arg.endswith(".whl")],
                         [str(self.stage / "wheels/mcp-1.30.0-py3-none-any.whl")])
        self.assertFalse(any(Path(cmd[0]).name == "systemctl" for cmd in executed))
        self.assertFalse((self.image / "etc/menso").exists())
        self.assertFalse((self.image / "var/lib/menso").exists())

    def test_checked_in_deployment_digests_match_and_release_is_blocked(self):
        manifest = json.loads(_MANIFEST.read_text())
        self.assertIsNone(manifest["release"])
        self.assertFalse(manifest["wheels"])
        for name, entry in manifest["deployment"].items():
            path = _DEPLOY.parents[1] / name
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry["sha256"])

    def approve_base_aws(self, mode=0o755):
        executable = self.image / "usr/local/bin/aws"
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"synthetic approved base executable")
        executable.chmod(mode)
        self.manifest["aws_cli"] = {
            "mode": "base", "path": "/usr/local/bin/aws", "version": "2.17.34",
            "sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
        }
        return executable

    def verify_and_apply(self):
        plan = self.api["verify_inputs"](self.manifest, self.inputs, self.stage, self.image)
        self.api["install"](plan, self.stage, self.image)

    def test_base_version_mismatch_is_rejected_before_apply(self):
        executable = self.approve_base_aws()
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 0, stdout="aws-cli/2.17.35 Python/mock"
        )) as runner:
            with self.assertRaisesRegex(self.api["ImageError"], "aws_cli.*version"):
                self.verify_and_apply()
        self.assertEqual([call.args[0] for call in runner.call_args_list], [(str(executable), "--version")])
        self.assertFalse((self.image / "opt/menso").exists())
        self.assertFalse((self.image / "etc/systemd/system").exists())

    def test_writable_base_executable_or_target_parent_is_rejected_before_execution(self):
        executable = self.approve_base_aws(mode=0o777)
        with patch.object(subprocess, "run") as runner:
            with self.assertRaisesRegex(self.api["ImageError"], "Unsafe.*aws"):
                self.verify_and_apply()
            real = self.image / "vendor/bin/aws"
            real.parent.mkdir(parents=True)
            executable.replace(real)
            real.chmod(0o755)
            real.parent.parent.chmod(0o777)
            executable.symlink_to("../../../vendor/bin/aws")
            with self.assertRaisesRegex(self.api["ImageError"], "Unsafe.*vendor"):
                self.verify_and_apply()
            runner.assert_not_called()
        self.assertFalse((self.image / "opt/menso").exists())

    def test_writable_release_parent_is_rejected(self):
        opt = self.image / "opt"
        opt.mkdir()
        opt.chmod(0o777)
        with patch.object(subprocess, "run") as runner:
            with self.assertRaisesRegex(self.api["ImageError"], "Unsafe.*opt"):
                self.verify_and_apply()
            runner.assert_not_called()
        self.assertFalse((opt / "menso").exists())

    def test_higher_priority_unit_is_rejected(self):
        unit = self.image / "etc/systemd/system.control/menso.service"
        unit.parent.mkdir(parents=True)
        before = b"[Service]\nExecStart=/bin/true\n"
        unit.write_bytes(before)
        with patch.object(subprocess, "run") as runner:
            with self.assertRaisesRegex(self.api["ImageError"], "higher-priority.*menso.service"):
                self.verify_and_apply()
            runner.assert_not_called()
        self.assertEqual(unit.read_bytes(), before)
        self.assertFalse((self.image / "opt/menso").exists())
