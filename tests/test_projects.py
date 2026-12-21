import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_remote_mcp import projects


class SourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "app"
        self.root.mkdir()
        self.git("init", "--quiet", "-b", "main")
        (self.root / "src").mkdir()
        (self.root / "src/example file.py").write_text("old\n")
        (self.root / ".env").write_text("sensitive")
        (self.root / "private.pem").write_text("sensitive")
        (self.root / "credentials.json").write_text("sensitive")
        for name in ("api-key", "read-only-key", "allow-control-key", "cloudflare.token"):
            (self.root / name).write_text("sensitive")
        (self.root / "image.bin").write_bytes(b"\0hello")
        (self.root / "shortcut").symlink_to(self.root / ".env")
        self.git("add", ".")
        (self.root / "untracked").write_text("sensitive")
        (self.root / "src/example file.py").write_text("hello\nHello, world.\n--help\n")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, check=True)

    def test_current_contents_and_ranges(self):
        result = projects.excerpt(self.root, "src/example file.py", 2, 1)
        self.assertEqual(result["text"], "Hello, world.")
        self.assertEqual(result["total_lines"], 3)
        self.assertTrue(result["truncated"])
        self.assertIn("src/example file.py", projects.files(self.root))
        self.assertIn("AM src/example file.py", projects.changes(self.root)["files"])

    def test_literal_search(self):
        result = projects.search(self.root, "HELLO", 1)
        self.assertEqual(
            result["matches"], [{"line": 1, "text": "hello", "path": "src/example file.py"}]
        )
        self.assertTrue(result["truncated"])
        self.assertEqual(projects.search(self.root, "--help", 5)["matches"][0]["line"], 3)
        for text in ("sensitive", ".*", "absent"):
            self.assertEqual(projects.search(self.root, text, 5)["matches"], [])
        with self.assertRaises(ValueError):
            projects.search(self.root, "\0", 5)

    def test_paths_and_private_files(self):
        for path in (
            ".env",
            "../private",
            "/etc/hosts",
            ".git/config",
            "credentials.json",
            "api-key",
            "read-only-key",
            "allow-control-key",
            "cloudflare.token",
            "private.pem",
            "shortcut",
            "image.bin",
            "src/../.env",
            "untracked",
            "src//example file.py",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                projects.excerpt(self.root, path, 1, 5)

    def test_parent_symlink_after_indexing(self):
        outside = self.root.parent / "outside"
        (self.root / "src").rename(outside)
        (self.root / "src").symlink_to(outside)
        self.assertEqual(projects.search(self.root, "hello", 10)["matches"], [])
        with self.assertRaises(ValueError):
            projects.excerpt(self.root, "src/example file.py", 1, 1)

    def test_project_scope(self):
        roots = projects.projects([self.root])
        self.assertEqual(projects.get_project(roots, "app"), self.root)
        with self.assertRaises(ValueError):
            projects.get_project(roots, str(self.root))
        duplicate = self.root.parent / "second/app"
        duplicate.mkdir(parents=True)
        with self.assertRaises(ValueError):
            projects.projects([self.root, duplicate])
        self.root.rename(self.root.parent / "moved")
        self.root.symlink_to(duplicate)
        with self.assertRaises(ValueError):
            projects.get_project(roots, "app")
