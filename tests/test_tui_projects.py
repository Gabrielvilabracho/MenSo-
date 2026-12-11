import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from menso.tui_projects import TuiProjectsError, load_tui_projects


class TuiProjectsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-tui-projects-")
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        self.config = self.home / ".config" / "menso" / "tui-projects.json"
        self.databases = {
            "configured": self.home / "configured.sqlite3",
            "git-project": self.home / "git.sqlite3",
        }

    def write_config(self, text=None):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            text = json.dumps({key: str(path) for key, path in self.databases.items()})
        self.config.write_text(text, encoding="utf-8")
        self.config.chmod(0o600)

    def init_repo(self):
        repo = self.home / "git-project"
        subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
        subdir = repo / "nested" / "workspace"
        subdir.mkdir(parents=True)
        return repo, subdir

    def test_selects_config_then_git_from_a_subdirectory_without_opening_databases(self):
        self.write_config()
        repo, subdir = self.init_repo()
        project_config = repo / ".menso" / "config.json"
        project_config.parent.mkdir()
        project_config.write_text('{"project": "configured"}', encoding="utf-8")
        before = self.config.read_bytes()

        with patch("sqlite3.connect", side_effect=AssertionError("Opened SQLite")), \
                patch("menso.session.uuid4", side_effect=AssertionError("Created a session ID")):
            self.assertEqual(load_tui_projects(subdir), (self.databases, "configured"))
            project_config.unlink()
            self.assertEqual(load_tui_projects(subdir), (self.databases, "git-project"))

        self.assertEqual(self.config.read_bytes(), before)
        self.assertTrue(all(not path.exists() for path in self.databases.values()))

    def test_no_selection_for_unknown_or_unlisted_project(self):
        self.write_config()
        plain_directory = self.home / "unidentified"
        plain_directory.mkdir()
        self.assertEqual(load_tui_projects(plain_directory), (self.databases, None))

        repo, subdir = self.init_repo()
        project_config = repo / ".menso" / "config.json"
        project_config.parent.mkdir()
        for content in ('{"project": "not-enabled"}', '{"project": ""}'):
            with self.subTest(content=content):
                project_config.write_text(content, encoding="utf-8")
                self.assertEqual(load_tui_projects(subdir), (self.databases, None))

    def test_missing_config_does_not_create_files_or_use_opencode_settings(self):
        self.config.parent.mkdir(parents=True)
        for operation in ("capture", "close"):
            path = self.config.with_name(f"opencode-{operation}.json")
            path.write_text("not TUI configuration", encoding="utf-8")
            path.chmod(0o600)
        before = set(self.home.rglob("*"))
        with self.assertRaisesRegex(TuiProjectsError, r"Missing.*tui-projects\.json"):
            load_tui_projects(self.home)
        self.assertEqual(set(self.home.rglob("*")), before)
        self.write_config()
        self.assertEqual(load_tui_projects(self.home), (self.databases, None))

    def test_rejects_invalid_json_and_invalid_entries(self):
        for text, reason in (
            ("{", "JSON"),
            ("[]", "JSON object"),
            ('{"": "/db"}', "non-empty"),
            ('{"  ": "/db"}', "non-empty"),
            ('{"one": "/db", "o\\u006ee": "/other"}', "Duplicate"),
            ('{"one": "relative.db"}', "absolute"),
            ('{"one": 123}', "absolute"),
        ):
            with self.subTest(text=text):
                self.write_config(text)
                before = set(self.home.rglob("*"))
                with self.assertRaisesRegex(TuiProjectsError, reason):
                    load_tui_projects(self.home)
                self.assertEqual(set(self.home.rglob("*")), before)
                self.assertEqual(self.config.read_text(encoding="utf-8"), text)

    def test_rejects_any_mode_other_than_0600(self):
        self.write_config()
        for mode in (0o400, 0o644, 0o700, 0o4600):
            with self.subTest(mode=oct(mode)):
                self.config.chmod(mode)
                with self.assertRaisesRegex(TuiProjectsError, "0600"):
                    load_tui_projects(self.home)

    def test_rejects_config_not_owned_by_the_current_user(self):
        self.write_config()
        with patch("os.geteuid", return_value=self.config.stat().st_uid + 1):
            with self.assertRaisesRegex(TuiProjectsError, "owned by the current user"):
                load_tui_projects(self.home)

    def test_rejects_symlink_to_private_config_and_non_regular_file(self):
        self.write_config()
        target = self.config.rename(self.config.with_name("private.json"))
        self.config.symlink_to(target)
        with self.assertRaisesRegex(TuiProjectsError, "symbolic link"):
            load_tui_projects(self.home)
        self.assertTrue(self.config.is_symlink())

        self.config.unlink()
        self.config.mkdir(mode=0o600)
        with self.assertRaisesRegex(TuiProjectsError, "regular file"):
            load_tui_projects(self.home)
