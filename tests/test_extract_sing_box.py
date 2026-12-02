#!/usr/bin/env python3
import importlib.util
import io
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "extract_sing_box.py"
SPEC = importlib.util.spec_from_file_location("extract_sing_box", SCRIPT)
extract_sing_box = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(extract_sing_box)

EXPECTED = "sing-box-1.14.6-linux-amd64/sing-box"


class ExtractSingBoxTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.archive = self.directory / "release.tar.gz"
        self.destination = self.directory / "sing-box"

    def tearDown(self):
        self.temporary.cleanup()

    def make_archive(self, extra_member=None):
        with tarfile.open(self.archive, "w:gz") as package:
            payload = b"test sing-box binary"
            binary = tarfile.TarInfo(EXPECTED)
            binary.size = len(payload)
            binary.mode = 0o755
            package.addfile(binary, io.BytesIO(payload))
            if extra_member is not None:
                package.addfile(extra_member)

    def test_extracts_only_expected_binary(self):
        self.make_archive()
        extract_sing_box.extract_binary(
            self.archive, self.destination, EXPECTED
        )
        self.assertEqual(self.destination.read_bytes(), b"test sing-box binary")
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o700)

    def test_rejects_parent_path_anywhere_in_archive(self):
        unsafe = tarfile.TarInfo("safe/../../escape")
        unsafe.size = 0
        self.make_archive(unsafe)
        with self.assertRaises(extract_sing_box.ArchiveError):
            extract_sing_box.extract_binary(
                self.archive, self.destination, EXPECTED
            )
        self.assertFalse(self.destination.exists())

    def test_rejects_symbolic_link(self):
        link = tarfile.TarInfo("sing-box-1.14.6-linux-amd64/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        self.make_archive(link)
        with self.assertRaises(extract_sing_box.ArchiveError):
            extract_sing_box.extract_binary(
                self.archive, self.destination, EXPECTED
            )
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
