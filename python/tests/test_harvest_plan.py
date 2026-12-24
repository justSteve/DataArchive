"""Tests for harvest_plan.py dedupe against the master archive. [co-2xplv]

Run:  cd /root/projects/DataArchive && PYTHONPATH=python python3 -m unittest python/tests/test_harvest_plan.py -v

What these guard: a file is skipped as a duplicate only when its twin is really on Z:
(checked on disk under --verify-root), fingerprints match regardless of case, and drives
harvested without a progress file (DVRC, Tera1A, NASR) still count as archived.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harvest_plan as hp

SCHEMA = """
CREATE TABLE drives (drive_id INTEGER PRIMARY KEY, drive_code TEXT, label TEXT);
CREATE TABLE scans (scan_id INTEGER PRIMARY KEY, drive_id INTEGER);
CREATE TABLE files (file_id INTEGER PRIMARY KEY, scan_id INTEGER, path TEXT, size_bytes INTEGER, extension TEXT);
CREATE TABLE file_hashes (hash_id INTEGER PRIMARY KEY, scan_id INTEGER, file_id INTEGER, hash_type TEXT, hash_value TEXT);
"""
A = "a" * 64
B = "b" * 64
C = "c" * 64
D = "d" * 64
E = "e" * 64


class World:
    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.z = root / "z"
        (self.z / "Harvest").mkdir(parents=True)
        self.harvester = root / "Harvester"
        (self.harvester / "progress").mkdir(parents=True)
        (self.harvester / "manifests").mkdir()
        self.db_path = root / "archive.db"
        self.db = sqlite3.connect(self.db_path)
        self.db.executescript(SCHEMA)
        self.fid = 0

    def drive(self, code: str, scan_id: int) -> None:
        self.db.execute("INSERT INTO drives VALUES (?, ?, ?)", (scan_id, code, code))
        self.db.execute("INSERT INTO scans VALUES (?, ?)", (scan_id, scan_id))

    def file(self, scan_id: int, path: str, size: int, h: str | None) -> None:
        self.fid += 1
        self.db.execute("INSERT INTO files VALUES (?, ?, ?, ?, ?)",
                        (self.fid, scan_id, path, size, Path(path).suffix))
        if h:
            self.db.execute("INSERT INTO file_hashes (scan_id, file_id, hash_type, hash_value) VALUES (?, ?, 'sha256', ?)",
                            (scan_id, self.fid, h))
        self.db.commit()

    def on_z(self, rel: str, size: int) -> None:
        p = self.z / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)

    def run(self, config: dict, *extra: str) -> list[dict]:
        cfg = Path(self.tmp.name) / "cfg.json"
        cfg.write_text(json.dumps(config))
        argv = ["harvest_plan.py", "--config", str(cfg), "--db", str(self.db_path),
                "--staging", "Z:\\Harvest", "--verify-root", str(self.z), *extra]
        with mock.patch.object(hp, "HARVESTER_ROOT_WSL", self.harvester), \
                mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
            hp.main()
        stem = f"harvest-{config['label']}" + ("-rescue" if "--rescue-only" in extra else "")
        out = self.harvester / "manifests" / f"{stem}.jsonl"
        return [json.loads(l) for l in out.read_text().splitlines()]


def by_path(recs: list[dict]) -> dict[str, dict]:
    return {r["src"].split("\\")[-1]: r for r in recs}


class NormHash(unittest.TestCase):
    def test_case_and_prefix(self) -> None:
        self.assertEqual(hp.norm_hash("sha256:" + A.upper()), A)
        self.assertEqual(hp.norm_hash(A.upper()), A)
        self.assertIsNone(hp.norm_hash(None))


class ArchivePath(unittest.TestCase):
    def test_staging_and_z_paths_map_under_harvest(self) -> None:
        z = "/mnt/z"
        self.assertEqual(hp.archive_path("W:\\DTJX\\a\\b.txt", z), "/mnt/z/Harvest/DTJX/a/b.txt")
        self.assertEqual(hp.archive_path("F:\\WWYY\\x.xls", z), "/mnt/z/Harvest/WWYY/x.xls")
        self.assertEqual(hp.archive_path("Z:\\Harvest\\SVNK\\u\\f.url", z), "/mnt/z/Harvest/SVNK/u/f.url")


class Plan(unittest.TestCase):
    def setUp(self) -> None:
        self.w = World()
        self.addCleanup(self.w.tmp.cleanup)
        self.w.drive("WWYY", 1)
        self.w.drive("Tera1A", 2)
        self.w.drive("NASR", 3)
        self.w.drive("DVRC", 4)
        self.w.drive("X1BK", 9)
        # WWYY copied with an upper-case progress record; twin present on Z.
        (self.w.harvester / "progress" / "harvest-WWYY.progress.jsonl").write_text(
            json.dumps({"dst": "F:\\WWYY\\w.xls", "status": "done", "bytes": 10, "hash": A.upper()}) + "\n")
        self.w.on_z("Harvest/WWYY/w.xls", 10)
        # Tera1A: catalogued upper-case, no progress file; one file on Z, one never copied.
        self.w.file(2, "My Pictures/t.jpg", 20, B.upper())
        self.w.on_z("Harvest/Tera1A/My Pictures/t.jpg", 20)
        self.w.file(2, "PicasaRoot/p.jpg", 30, C.upper())
        # NASR: catalogued under OldNAS's root, on Z under Harvest/NASR/OldNAS.
        self.w.file(3, "Steve/n.doc", 40, D)
        self.w.on_z("Harvest/NASR/OldNAS/Steve/n.doc", 40)
        # DVRC: catalogued, but the file never reached Z.
        self.w.file(4, "Users/steve/.gemini/r.jpg", 50, E)
        # X1BK, the new scan: each matches one of the above (lower-case), plus an internal duplicate.
        for name, size, h in [("w.xls", 10, A), ("t.jpg", 20, B), ("p.jpg", 30, C),
                              ("n.doc", 40, D), ("r.jpg", 50, E)]:
            self.w.file(9, f"Users/steve/{name}", size, h)
        self.w.file(9, "Users/steve/copy-of-p.jpg", 30, C)
        self.cfg = {"label": "X1BK", "drive_letter": "W", "source_root": "W:\\X1-backup",
                    "exclude_paths": []}

    def test_dupes_only_when_twin_is_on_z(self) -> None:
        recs = by_path(self.w.run(self.cfg))
        self.assertEqual(recs["w.xls"]["action"], "skip:dupe")      # upper-case progress hash
        self.assertEqual(recs["t.jpg"]["action"], "skip:dupe")      # Tera1A, no progress file
        self.assertEqual(recs["n.doc"]["action"], "skip:dupe")      # NASR, OldNAS prefix
        self.assertEqual(recs["p.jpg"]["action"], "copy")           # Tera1A claim, twin not on Z
        self.assertEqual(recs["r.jpg"]["action"], "copy")           # DVRC claim, twin not on Z
        self.assertIn("dupe_unverified", recs["r.jpg"])
        self.assertEqual(recs["copy-of-p.jpg"]["action"], "skip:dupe")  # same file earlier in this run

    def test_source_root_and_destination(self) -> None:
        recs = by_path(self.w.run(self.cfg))
        self.assertEqual(recs["p.jpg"]["src"], "W:\\X1-backup\\Users\\steve\\p.jpg")
        self.assertEqual(recs["p.jpg"]["dst"], "Z:\\Harvest\\X1BK\\Users\\steve\\p.jpg")


class Protected(unittest.TestCase):
    """A file's folder must not be the reason a mail store or database is left behind. [da-rbn]"""

    def setUp(self) -> None:
        self.w = World()
        self.addCleanup(self.w.tmp.cleanup)
        self.w.drive("DTJX", 1)
        self.w.file(1, "Users/steve/Documents/letter.doc", 100, None)
        self.w.file(1, "Users/steve/AppData/Local/Microsoft/Outlook/steve.ost", 5000, A)
        self.w.file(1, "Users/steve/AppData/Local/Temp/junk.bin", 900, None)
        self.w.file(1, "Windows/System32/sys.mdf", 700, None)
        self.w.file(1, "Program Files/SQL/DATA/master.mdf", 600, None)
        self.w.file(1, "Program Files/SQL/DATA/bw33.mdf", 800, B)
        self.w.file(1, "VMs/big.vhd", 3 * 1073741824, None)
        self.w.file(1, "Users/steve/AppData/Local/Lync/Tracing/trace.etl.bak", 400, None)
        self.cfg = {"label": "DTJX", "drive_letter": "E", "scan_id": 1,
                    "include": ["Users/steve/Documents"], "exclude_ext": [],
                    "exclude_paths": ["Users/steve/AppData"], "protected_review_gb": 2}

    def test_protected_types_survive_path_skips(self) -> None:
        recs = by_path(self.w.run(self.cfg))
        self.assertEqual(recs["letter.doc"]["action"], "copy")
        self.assertEqual(recs["steve.ost"]["action"], "copy")
        self.assertEqual(recs["steve.ost"]["rescued"], "protected-type")
        self.assertEqual(recs["steve.ost"]["dst"],
                         "Z:\\Harvest\\DTJX\\Users\\steve\\AppData\\Local\\Microsoft\\Outlook\\steve.ost")
        self.assertEqual(recs["bw33.mdf"]["action"], "copy")
        self.assertEqual(recs["junk.bin"]["action"], "skip:path")       # ordinary file, still skipped
        self.assertEqual(recs["sys.mdf"]["action"], "skip:path")        # under Windows
        self.assertEqual(recs["master.mdf"]["action"], "skip:path")     # SQL Server's own database
        self.assertEqual(recs["trace.etl.bak"]["action"], "skip:path")  # a trace log, not a backup
        self.assertEqual(recs["big.vhd"]["action"], "review:large")     # held, not silently dropped
        self.assertIsNone(recs["big.vhd"]["dst"])

    def test_rescue_only_lists_just_the_rescues_and_spares_the_main_manifest(self) -> None:
        main = self.w.harvester / "manifests" / "harvest-DTJX.jsonl"
        main.write_text("ORIGINAL\n")
        self.w.on_z("Harvest/DTJX/Program Files/SQL/DATA/bw33.mdf", 800)   # brought over earlier
        recs = by_path(self.w.run(self.cfg, "--rescue-only"))
        self.assertEqual(main.read_text(), "ORIGINAL\n")
        self.assertEqual(sorted(recs), ["big.vhd", "bw33.mdf", "steve.ost"])
        self.assertEqual(recs["steve.ost"]["action"], "copy")
        self.assertEqual(recs["bw33.mdf"]["action"], "skip:present")
        self.assertEqual(recs["big.vhd"]["action"], "review:large")

    def test_rescued_file_already_on_z_by_hash_is_a_dupe(self) -> None:
        (self.w.harvester / "progress" / "harvest-HFJR.progress.jsonl").write_text(
            json.dumps({"dst": "Z:\\Harvest\\HFJR\\o.ost", "status": "done", "bytes": 5000, "hash": A}) + "\n")
        self.w.on_z("Harvest/HFJR/o.ost", 5000)
        recs = by_path(self.w.run(self.cfg, "--rescue-only"))
        self.assertEqual(recs["steve.ost"]["action"], "skip:dupe")


class ZeroFilled(unittest.TestCase):
    """A file whose hash is that of all-zero bytes has nothing to copy. [da-83a]"""

    def test_zero_filled_is_skipped_but_real_content_is_copied(self) -> None:
        import hashlib
        w = World()
        self.addCleanup(w.tmp.cleanup)
        w.drive("SVNK", 1)
        w.file(1, "Users/steve/OneDrive/Photos/ph.jpg", 4096, hashlib.sha256(bytes(4096)).hexdigest())
        w.file(1, "Users/steve/OneDrive/Photos/real.jpg", 4096, A)
        w.file(1, "Users/steve/OneDrive/Photos/nohash.jpg", 4096, None)
        recs = by_path(w.run({"label": "SVNK", "drive_letter": "K", "scan_id": 1, "exclude_paths": []}))
        self.assertEqual(recs["ph.jpg"]["action"], "skip:zero-filled")
        self.assertIsNone(recs["ph.jpg"]["dst"])
        self.assertEqual(recs["real.jpg"]["action"], "copy")
        self.assertEqual(recs["nohash.jpg"]["action"], "copy")


class ArchiveDiskIsRequired(unittest.TestCase):
    def test_plan_refuses_when_the_archive_disk_is_not_there(self) -> None:
        w = World()
        w.drive("AAAA", 1)
        w.file(1, "Docs/a.txt", 2000, A)
        cfg = Path(w.tmp.name) / "cfg.json"
        cfg.write_text(json.dumps({"label": "AAAA", "drive_letter": "D", "scan_id": 1}))
        argv = ["harvest_plan.py", "--config", str(cfg), "--db", str(w.db_path),
                "--verify-root", str(Path(w.tmp.name) / "not-mounted")]
        with mock.patch.object(hp, "HARVESTER_ROOT_WSL", w.harvester), \
                mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
            with self.assertRaises(SystemExit) as cm:
                hp.main()
        self.assertEqual(cm.exception.code, 2)
        self.assertFalse((w.harvester / "manifests" / "harvest-AAAA.jsonl").exists())

    def test_a_done_record_is_not_a_duplicate_unless_the_copy_is_on_the_disk(self) -> None:
        # WWYY 2026: 79,705 'done' records, 8 files on Z. A record alone must not cause a skip.
        w = World()
        w.drive("AAAA", 1)
        w.file(1, "Docs/a.txt", 2000, A)
        (w.harvester / "progress" / "harvest-OLD.progress.jsonl").write_text(
            json.dumps({"src": "D:\\x\\a.txt", "dst": "W:\\OLD\\x\\a.txt", "status": "done",
                        "bytes": 2000, "hash": A}) + "\n")
        recs = w.run({"label": "AAAA", "drive_letter": "D", "scan_id": 1})
        self.assertEqual(recs[0]["action"], "copy")
        self.assertIn("dupe_unverified", recs[0])


class LowValueAndMedia(unittest.TestCase):
    """The scanners catalog everything since 2026-12-24; leaving a file out is a manifest
    row, and a camera file is not left out for its folder. [da-rnq F5/F6]"""

    def setUp(self) -> None:
        self.w = World()
        self.addCleanup(self.w.tmp.cleanup)
        self.w.drive("AAAA", 1)
        self.cfg = {"label": "AAAA", "drive_letter": "D", "scan_id": 1, "include": ["Users"]}
        MB = 1024 * 1024
        for path, size in [
            ("Users/s/proj/node_modules/x/index.js", 3000),
            ("Users/s/proj/.git/objects/ab/cd", 3000),
            ("Users/s/AppData/Local/App/Cache/f.dat", 3000),
            ("Users/s/AppData/Local/Temp/t.txt", 3000),
            ("Users/s/Documents/Temp/mine.txt", 3000),        # a Temp folder of his own
            ("Users/s/Documents/Logs/chat.log", 3000),
            ("Users/s/AppData/Local/Temp/found.pst", 3000),   # protected type in a low-value folder
            ("Users/s/AppData/Local/Temp/IMG_0001.JPG", 3 * MB),
            ("Users/s/AppData/Local/Temp/thumb.jpg", 20000),
            ("Scratch/DCIM/IMG_0002.CR2", 4000),              # outside the include list
            ("Scratch/DCIM/clip.mov", 5 * MB),
            ("Scratch/icons/big.png", 2 * MB),
            ("Scratch/notes.txt", 3000),
            ("Program Files/WindowsApps/Game/Assets/intro.mp4", 9 * MB),
            ("Windows/Web/Wallpaper/img0.jpg", 3 * MB),
        ]:
            self.w.file(1, path, size, None)

    def actions(self, cfg=None, *extra):
        return {r["src"].split("\\")[-1]: r for r in self.w.run(cfg or self.cfg, *extra)}

    def test_low_value_folders_are_recorded_skips(self) -> None:
        recs = self.actions()
        for name, low_dir in [("index.js", "node_modules"), ("cd", ".git"), ("f.dat", "cache"), ("t.txt", "temp")]:
            self.assertEqual(recs[name]["action"], "skip:lowvalue", name)
            self.assertEqual(recs[name]["low_dir"], low_dir)
        self.assertEqual(recs["mine.txt"]["action"], "copy")    # Temp outside app data is his
        self.assertEqual(recs["chat.log"]["action"], "copy")

    def test_protected_and_camera_files_survive_folder_rules(self) -> None:
        recs = self.actions()
        self.assertEqual((recs["found.pst"]["action"], recs["found.pst"]["rescued"]), ("copy", "protected-type"))
        for name in ("IMG_0001.JPG", "IMG_0002.CR2", "clip.mov", "big.png"):
            self.assertEqual((recs[name]["action"], recs[name].get("rescued")), ("copy", "media"), name)
        self.assertEqual(recs["thumb.jpg"]["action"], "skip:lowvalue")   # under the size floor
        self.assertEqual(recs["notes.txt"]["action"], "skip:path")
        self.assertEqual(recs["intro.mp4"]["action"], "skip:path")       # a store app's own clip
        self.assertEqual(recs["img0.jpg"]["action"], "skip:path")        # the OS folder

    def test_config_can_take_a_low_value_folder_back(self) -> None:
        recs = self.actions({**self.cfg, "keep_dir_names": [".git"]})
        self.assertEqual(recs["cd"]["action"], "copy")
        self.assertEqual(recs["index.js"]["action"], "skip:lowvalue")

    def test_rescue_only_lists_media_too(self) -> None:
        recs = self.actions(None, "--rescue-only")
        self.assertEqual(sorted(recs), ["IMG_0001.JPG", "IMG_0002.CR2", "big.png", "clip.mov", "found.pst"])


if __name__ == "__main__":
    unittest.main()
