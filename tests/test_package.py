"""The ZIP file in the repository must be the plugin as it is now."""
import os
import sys
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import build  # noqa: E402


class Package(unittest.TestCase):
    def test_zip_is_up_to_date(self):
        with zipfile.ZipFile(build.TARGET) as z:
            packed = {name: z.read(name) for name in z.namelist()}
        self.assertEqual(sorted(packed), sorted(build.contents()))
        self.assertTrue(packed == build.contents(), "Run: python3 build.py")
