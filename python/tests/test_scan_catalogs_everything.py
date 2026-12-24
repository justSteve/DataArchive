"""The scanners catalog everything they can reach and name what they do not. [da-rnq F5/F10]

Run:  cd /root/projects/DataArchive && PYTHONPATH=python python3 -m unittest python/tests/test_scan_catalogs_everything.py -v

Before 2026-12-24 both scanners dropped folders named cache/temp/tmp/logs/node_modules/.git
(and Windows.old, Recovery at any depth) before the catalog saw them, so no plan could ever
rule on those files.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import scan_drive_win as sw
from core.file_scanner import FileScanner

TREE = [
    "Users/s/Documents/a.docx",
    "Users/s/Documents/Temp/mine.txt",
    "Users/s/Documents/recovery/notes.txt",        # a folder name, not the OS folder
    "Users/s/proj/node_modules/x/index.js",
    "Users/s/proj/.git/config",
    "Users/s/AppData/Local/Temp/found.pst",
    "Users/s/AppData/Local/App/Cache/IMG_1.jpg",
    "Users/s/vendor/lib.php",
    "Users/s/packages/thing/readme.txt",
    "Program Files/SQL/DATA/bw.mdf",
    "Program Files/App/app.txt",
    "Windows/System32/kernel32.dll",
    "Windows.old/Users/old/Pictures/p.jpg",
    "Windows.old/Windows/System32/k.dll",
    "Recovery/x.wim",
    "System Volume Information/tracking.log",
    "$RECYCLE.BIN/S-1-5/$R1.docx",
]


def build(root: Path) -> None:
    for rel in TREE:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * (200 * 1024 if rel.endswith(".jpg") else 2048))
    os.symlink(root / "Users", root / "Documents and Settings")


EXPECT = {r for r in TREE if not r.startswith(
    ("Windows/", "Windows.old/Windows/", "Recovery/", "System Volume Information/"))}
NOT_WALKED = {"Windows", "Windows.old/Windows", "Recovery", "System Volume Information"}


class WindowsScanner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        build(self.root)
        sw.GAPS.clear()
        self.recs = {r["path"]: r for r in sw.scan_files(str(self.root), True, True, False) if r}

    def test_everything_but_os_folders_is_cataloged(self) -> None:
        self.assertEqual(set(self.recs), EXPECT)

    def test_what_is_left_out_is_named(self) -> None:
        rel = lambda p: str(Path(p).relative_to(self.root)).replace(os.sep, "/")
        self.assertEqual({rel(g["path"]) for g in sw.GAPS if g["kind"] == "not-walked"}, NOT_WALKED)
        self.assertEqual({rel(g["path"]) for g in sw.GAPS if g["kind"] == "link"}, {"Documents and Settings"})

    def test_low_value_zones_are_marked_and_hash_only_keep_types(self) -> None:
        r = self.recs
        self.assertFalse(r["Users/s/Documents/a.docx"]["low_value"])
        self.assertTrue(r["Users/s/Documents/a.docx"]["hash"])
        for path in ("Users/s/proj/node_modules/x/index.js", "Users/s/proj/.git/config",
                     "Program Files/App/app.txt", "$RECYCLE.BIN/S-1-5/$R1.docx"):
            self.assertTrue(r[path]["low_value"], path)
            self.assertIsNone(r[path]["hash"], path)
        for path in ("Users/s/AppData/Local/Temp/found.pst", "Program Files/SQL/DATA/bw.mdf",
                     "Users/s/AppData/Local/App/Cache/IMG_1.jpg"):
            self.assertTrue(r[path]["low_value"], path)
            self.assertTrue(r[path]["hash"], path)
        self.assertFalse(r["Windows.old/Users/old/Pictures/p.jpg"]["low_value"])

    def test_an_unreadable_file_is_named(self) -> None:
        sw.GAPS.clear()
        self.assertIsNone(sw.compute_sha256(str(self.root / "no-such-file")))
        self.assertEqual([g["kind"] for g in sw.GAPS], ["hash-failed"])


class LinuxScanner(unittest.TestCase):
    def test_everything_but_os_folders_is_cataloged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build(root)
            scanner = FileScanner(str(root), is_windows_boot=True)
            got = {f["path"].replace(os.sep, "/") for f in scanner.scan(show_progress=False)}
            self.assertEqual(got, EXPECT)
            rel = lambda p: str(Path(p).relative_to(root)).replace(os.sep, "/")
            self.assertEqual({rel(g["path"]) for g in scanner.gaps if g["kind"] == "not-walked"}, NOT_WALKED)
            self.assertEqual({rel(g["path"]) for g in scanner.gaps if g["kind"] == "link"},
                             {"Documents and Settings"})


if __name__ == "__main__":
    unittest.main()
