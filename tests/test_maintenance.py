import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from gracia import cli, maintenance


class CleanUploadsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.uploads, self.staging = tmp / "uploads", tmp / "staging"
        self.settings = {
            "gracia.uploads_dir": str(self.uploads),
            "gracia.staging_dir": str(self.staging),
        }

    def make(self, parent, name, old, *files):
        week = time.time() - 7 * 24 * 3600
        directory = parent / name
        directory.mkdir(parents=True)
        for file in files:
            (directory / file).write_bytes(b"data")
            if old:
                os.utime(directory / file, (week, week))
        if old:
            os.utime(directory, (week, week))
        return directory

    def test_the_old_directories_of_uploads_and_staging_are_taken_away(self):
        old_upload = self.make(self.uploads, "old", True, "upload.json", "a.pdf")
        fresh_upload = self.make(self.uploads, "fresh", False, "upload.json")
        old_staged = self.make(self.staging, "a" * 128, True, "a.pdf")
        fresh_staged = self.make(self.staging, "b" * 128, False, "b.pdf")
        # an old directory with a file that was written lately (an upload that goes on)
        going = self.make(self.uploads, "going", True, "upload.json")
        (going / "data").write_bytes(b"more")
        loose = self.uploads / "readme.txt"
        loose.write_text("not an upload")

        cleaned = maintenance.clean_uploads(self.settings)
        self.assertEqual(
            sorted(cleaned.removed), ["staging/" + "a" * 128, "uploads/old"]
        )
        self.assertEqual(cleaned.failed, {})
        self.assertFalse(old_upload.exists())
        self.assertFalse(old_staged.exists())
        for kept in (fresh_upload, fresh_staged, going, loose):
            self.assertTrue(kept.exists(), kept)

        # the age is a setting of the call; only directories are touched
        cleaned = maintenance.clean_uploads(self.settings, max_age_hours=0)
        self.assertEqual(len(cleaned.removed), 3)
        self.assertFalse(fresh_upload.exists())
        self.assertFalse(fresh_staged.exists())
        self.assertTrue(loose.exists())

    def test_directories_that_are_not_there_are_no_trouble(self):
        self.assertEqual(maintenance.clean_uploads(self.settings).removed, [])

    def test_the_command_says_what_it_did(self):
        self.make(self.uploads, "old", True, "upload.json")
        config = Path(self._tmp.name) / "config.ini"
        config.write_text(
            "[app:main]\n"
            f"gracia.uploads_dir = {self.uploads}\n"
            f"gracia.staging_dir = {self.staging}\n"
            f"gracia.db = {Path(self._tmp.name) / 'x.db'}\n"
        )
        out = StringIO()
        with redirect_stdout(out):
            code = cli.main(["-c", str(config), "maintenance", "--max-age-hours", "1"])
        self.assertEqual(code, 0)
        self.assertIn("removed 1 directories", out.getvalue())
        self.assertFalse((self.uploads / "old").exists())
