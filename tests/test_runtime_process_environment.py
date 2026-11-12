"""Desktop SDK children must not inherit an unrelated Python selection."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import server


class RuntimeProcessEnvironmentTests(unittest.TestCase):
    def test_managed_python_and_user_uv_are_available_with_minimal_desktop_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            uv = home / ".local/bin/uv"
            uv.parent.mkdir(parents=True)
            uv.write_text("#!/bin/sh\nexit 0\n")
            uv.chmod(0o700)
            original = "/usr/bin:/bin"
            with patch.dict(os.environ, {"HOME": str(home), "PATH": original,
                                         "UV_PYTHON": "unverified-system-python",
                                         "ATLAS_API_URL": "configured-governance"}, clear=True), \
                    patch.object(server, "PYTHON", Path("/managed-sdk/bin/python")):
                child = server.clean_environment()
            self.assertEqual("/managed-sdk/bin/python", child["UV_PYTHON"])
            self.assertEqual(str(uv), shutil.which("uv", path=child["PATH"]))
            self.assertTrue(child["PATH"].startswith(original + os.pathsep))
            self.assertEqual("configured-governance", child["ATLAS_API_URL"])
