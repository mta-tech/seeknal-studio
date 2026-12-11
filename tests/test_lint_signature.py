from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

import studio_lint


ROOT = Path(__file__).resolve().parents[1]


class LintIndexSignatureTests(unittest.TestCase):
    def test_replaced_file_changes_signature_with_size_and_mtime_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "demo"
            shutil.copytree(ROOT / "demo", project, ignore=shutil.ignore_patterns("target", "logs", ".omc"))
            source = project / "seeknal" / "sources" / "orders.yml"
            original = source.stat()
            _, before = studio_lint.discover_project_files(project)

            replacement = source.with_suffix(".replacement")
            replacement.write_text(source.read_text().replace("name: orders", "name: orderz"))
            self.assertEqual(original.st_size, replacement.stat().st_size)
            os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
            os.replace(replacement, source)

            current = source.stat()
            self.assertEqual(original.st_size, current.st_size)
            self.assertEqual(original.st_mtime_ns, current.st_mtime_ns)
            _, after = studio_lint.discover_project_files(project)
            self.assertNotEqual(before, after)


if __name__ == "__main__":
    unittest.main()
