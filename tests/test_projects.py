import tempfile
import unittest
from pathlib import Path

from agent_remote_mcp import projects


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "app"
        self.root.mkdir()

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
