"""WSL copier: a failed copy leaves nothing at the destination."""
from __future__ import annotations

import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_PATH = Path(__file__).resolve().parents[2] / "Harvester" / "harvest-execute-wsl.py"
_spec = importlib.util.spec_from_file_location("harvest_execute_wsl", _PATH)
hx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hx)


class CopyOne(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.src = self.root / "src" / "a.bin"
        self.src.parent.mkdir()
        self.src.write_bytes(b"hello world")
        self.dst = self.root / "z" / "LABEL" / "deep" / "a.bin"

    def leftovers(self) -> list[str]:
        z = self.root / "z"
        return sorted(str(p.relative_to(z)) for p in z.rglob("*")) if z.exists() else []

    def test_good_copy_lands_whole_with_no_part_file(self) -> None:
        h = hashlib.sha256(b"hello world").hexdigest()
        self.assertEqual(hx.copy_one(str(self.src), str(self.dst), 11, h), 11)
        self.assertEqual(self.dst.read_bytes(), b"hello world")
        self.assertEqual(list(self.dst.parent.iterdir()), [self.dst])

    def test_unreadable_source_leaves_no_file_and_no_folder(self) -> None:
        real_open = open

        def eio(path, *a, **k):
            if str(path) == str(self.src):
                raise OSError(5, "Input/output error")
            return real_open(path, *a, **k)

        with mock.patch("builtins.open", eio), self.assertRaises(OSError):
            hx.copy_one(str(self.src), str(self.dst), 11)
        self.assertEqual(self.leftovers(), [])

    def test_read_failing_mid_copy_leaves_nothing(self) -> None:
        with mock.patch.object(hx.shutil, "copyfile", side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(OSError):
                hx.copy_one(str(self.src), str(self.dst), 11)
        self.assertEqual(self.leftovers(), [])

    def test_size_mismatch_leaves_nothing(self) -> None:
        with self.assertRaises(IOError):
            hx.copy_one(str(self.src), str(self.dst), 99)
        self.assertEqual(self.leftovers(), [])

    def test_hash_mismatch_leaves_nothing(self) -> None:
        with self.assertRaises(IOError):
            hx.copy_one(str(self.src), str(self.dst), 11, "0" * 64)
        self.assertEqual(self.leftovers(), [])

    def test_empty_source_is_refused(self) -> None:
        self.src.write_bytes(b"")
        with self.assertRaises(IOError):
            hx.copy_one(str(self.src), str(self.dst))
        self.assertEqual(self.leftovers(), [])

    def test_failed_copy_keeps_the_file_already_at_the_destination(self) -> None:
        self.dst.parent.mkdir(parents=True)
        self.dst.write_bytes(b"earlier good copy")
        with self.assertRaises(IOError):
            hx.copy_one(str(self.src), str(self.dst), 99)
        self.assertEqual(self.dst.read_bytes(), b"earlier good copy")
        self.assertEqual(list(self.dst.parent.iterdir()), [self.dst])

    def test_good_copy_replaces_a_read_only_destination(self) -> None:
        self.dst.parent.mkdir(parents=True)
        self.dst.write_bytes(b"old")
        self.dst.chmod(0o444)
        hx.copy_one(str(self.src), str(self.dst), 11)
        self.assertEqual(self.dst.read_bytes(), b"hello world")


if __name__ == "__main__":
    unittest.main()
