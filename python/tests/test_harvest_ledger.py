"""harvest_ledger: where a file's hash comes from. [da-rnq F9]

Run:  cd /root/projects/DataArchive && PYTHONPATH=python python3 -m unittest python/tests/test_harvest_ledger.py -v
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harvest_ledger as hl

CAT = "c" * 64


class Ledger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.t = t
        # Z:\Harvest with three files: one copied with a progress record, one from a
        # catalog-claim drive (NASR, under OldNAS), one nobody recorded.
        self.z = t / "Harvest"
        for rel, data in [("AAAA/a.txt", b"aaaa"), ("NASR/OldNAS/Steve/n.doc", b"nnnnn"), ("AAAA/stray.bin", b"zz")]:
            p = self.z / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        self.listing = t / "listing.txt"
        self.listing.write_text("".join(
            f"\t{n}\tZ:\\Harvest\\{rel}\r\n" for n, rel in
            [(4, "AAAA\\a.txt"), (5, "NASR\\OldNAS\\Steve\\n.doc"), (2, "AAAA\\stray.bin")]), encoding="utf-16")
        (t / "progress").mkdir()
        (t / "progress" / "harvest-AAAA.progress.jsonl").write_text(json.dumps(
            {"src": "D:\\a.txt", "dst": "Z:\\Harvest\\AAAA\\a.txt", "status": "done", "bytes": 4, "hash": "A" * 64}) + "\n")
        self.archive = t / "archive.db"
        db = sqlite3.connect(self.archive)
        db.executescript("""
            CREATE TABLE drives (drive_id INTEGER PRIMARY KEY, drive_code TEXT);
            CREATE TABLE scans (scan_id INTEGER PRIMARY KEY, drive_id INTEGER);
            CREATE TABLE files (file_id INTEGER PRIMARY KEY, scan_id INTEGER, path TEXT, size_bytes INTEGER);
            CREATE TABLE file_hashes (file_id INTEGER, hash_type TEXT, hash_value TEXT);
            INSERT INTO drives VALUES (1, 'NASR'); INSERT INTO scans VALUES (1, 1);
            INSERT INTO files VALUES (1, 1, 'Steve/n.doc', 5);
            INSERT INTO files VALUES (2, 1, 'Steve/empty-hash.doc', 5);
        """)
        db.execute("INSERT INTO file_hashes VALUES (1, 'sha256', ?)", (CAT.upper(),))
        db.execute("INSERT INTO file_hashes VALUES (2, 'sha256', '')")
        db.commit()
        db.close()

    def run_ledger(self, *extra: str) -> dict[str, tuple]:
        out = self.t / "ledger.db"
        argv = ["harvest_ledger.py", "--listing", str(self.listing), "--db", str(out),
                "--archive-db", str(self.archive), "--z-root", str(self.z),
                "--hash-cache", str(self.t / "z-hashes.db"), "--json-output", *extra]
        with mock.patch.object(hl, "HARVESTER", str(self.t)), mock.patch.object(sys, "argv", argv), \
                mock.patch("sys.stdout"):
            hl.main()
        db = sqlite3.connect(out)
        rows = {r[0]: r[1:] for r in db.execute("SELECT rel_path, hash, status, src FROM ledger")}
        db.close()
        return rows

    def test_progress_then_catalog_then_nothing(self) -> None:
        rows = self.run_ledger()
        self.assertEqual(rows["AAAA\\a.txt"][:2], ("a" * 64, "done"))
        self.assertEqual(rows["NASR\\OldNAS\\Steve\\n.doc"], (CAT, "catalog", "[NASR] Steve/n.doc"))
        self.assertEqual(rows["AAAA\\stray.bin"][:2], (None, "no-record"))

    def test_hash_missing_reads_the_file_on_z_and_remembers(self) -> None:
        rows = self.run_ledger("--hash-missing")
        want = hashlib.sha256(b"zz").hexdigest()
        self.assertEqual(rows["AAAA\\stray.bin"][:2], (want, "hashed-on-z"))
        (self.z / "AAAA" / "stray.bin").unlink()          # second run must not need the file
        self.assertEqual(self.run_ledger("--hash-missing")["AAAA\\stray.bin"][0], want)


if __name__ == "__main__":
    unittest.main()
