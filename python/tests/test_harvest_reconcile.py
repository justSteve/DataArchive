"""Reconcile: every planned file is either on Z or named as an exception."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import harvest_reconcile as hr  # noqa: E402

A = "a" * 64
B = "b" * 64


class RelKey(unittest.TestCase):
    def test_staging_letters_and_harvest_prefix_fold_to_one_key(self) -> None:
        self.assertEqual(hr.rel_key("W:\\POCL\\a\\b.txt"), "pocl\\a\\b.txt")
        self.assertEqual(hr.rel_key("Z:\\Harvest\\POCL\\a\\B.txt"), "pocl\\a\\b.txt")
        self.assertEqual(hr.rel_key("[DVRC] Users/steve/x.doc"), "dvrc\\users\\steve\\x.doc")
        self.assertIsNone(hr.rel_key(None))


class Judge(unittest.TestCase):
    def setUp(self) -> None:
        self.on_z = {"aaaa\\docs\\a.txt": 100, "bbbb\\b.bin": 50}
        self.hashes = {B}

    def j(self, rec, last=None):
        return hr.judge(rec, self.on_z, self.hashes, last or {})[0]

    def test_copy_at_destination(self) -> None:
        self.assertEqual(self.j({"action": "copy", "src": "D:\\Docs\\a.txt", "size": 100,
                                 "dst": "Z:\\Harvest\\AAAA\\Docs\\a.txt"}), "at-destination")

    def test_copy_wrong_size_is_not_settled(self) -> None:
        self.assertEqual(self.j({"action": "copy", "src": "s", "size": 101,
                                 "dst": "Z:\\Harvest\\AAAA\\Docs\\a.txt"}), "never-copied")

    def test_copy_elsewhere_by_hash(self) -> None:
        self.assertEqual(self.j({"action": "copy", "src": "s", "size": 50, "hash": "sha256:" + B.upper(),
                                 "dst": "Z:\\Harvest\\AAAA\\gone.bin"}), "on-z-by-hash")

    def test_copy_failed_carries_the_error(self) -> None:
        rec = {"action": "copy", "src": "s", "size": 7, "dst": "Z:\\Harvest\\AAAA\\x"}
        out = hr.judge(rec, self.on_z, self.hashes,
                       {"s": {"status": "error", "error": "The cloud file provider is not running."}})
        self.assertEqual(out, ("copy-failed", "The cloud file provider is not running."))

    def test_done_record_without_the_file_is_an_exception(self) -> None:
        rec = {"action": "copy", "src": "s", "size": 7, "dst": "Z:\\Harvest\\AAAA\\x"}
        self.assertEqual(self.j(rec, {"s": {"status": "done", "dst": "W:\\AAAA\\x"}}), "copied-then-gone")

    def test_covered_needs_the_covering_file(self) -> None:
        rec = {"action": "copy", "src": "s", "size": 50, "dst": "Z:\\Harvest\\AAAA\\x"}
        self.assertEqual(self.j(rec, {"s": {"status": "covered", "covered_by": "Z:\\Harvest\\BBBB\\b.bin"}}),
                         "covered")
        self.assertEqual(self.j(rec, {"s": {"status": "covered", "covered_by": "Z:\\Harvest\\BBBB\\no.bin"}}),
                         "covered-but-cover-not-on-z")

    def test_dupe_needs_its_twin(self) -> None:
        self.assertEqual(self.j({"action": "skip:dupe", "src": "s", "size": 50, "hash": B,
                                 "dupe_of": "W:\\XXXX\\q"}), "twin-on-z-by-hash")
        self.assertEqual(self.j({"action": "skip:dupe", "src": "s", "size": 50, "hash": A,
                                 "dupe_of": "W:\\BBBB\\b.bin"}), "twin-on-z-by-path")
        self.assertEqual(self.j({"action": "skip:dupe", "src": "s", "size": 50, "hash": A,
                                 "dupe_of": "F:\\WWYY\\q"}), "dupe-without-twin")

    def test_skips_that_need_no_check(self) -> None:
        self.assertIsNone(hr.judge({"action": "skip:path", "src": "s", "size": 1}, {}, set(), {}))


class Label(unittest.TestCase):
    def test_a_file_settled_in_any_manifest_is_settled_and_the_rest_are_named(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            m1, m2 = t / "harvest-AAAA.jsonl", t / "harvest-AAAA-rescan.jsonl"
            m1.write_text("\n".join(json.dumps(r) for r in [
                {"action": "copy", "src": "D:\\one", "size": 10, "dst": "W:\\AAAA\\one"},
                {"action": "copy", "src": "D:\\two", "size": 10, "dst": "W:\\AAAA\\two"},
                {"action": "skip:dupe", "src": "D:\\three", "size": 5, "hash": A, "dupe_of": "W:\\OLD\\t"},
            ]) + "\n")
            m2.write_text(json.dumps({"action": "copy", "src": "D:\\one", "size": 10,
                                      "dst": "Z:\\Harvest\\AAAA\\one"}) + "\n")
            on_z = {"aaaa\\one": 10}
            counts, nbytes, out = hr.reconcile_label("AAAA", [m1, m2], on_z, set(),
                                                     {"D:\\two": {"status": "error", "error": "boom"}}, t / "rec")
            self.assertEqual(counts["at-destination"], 1)
            self.assertEqual(counts["copy-failed"], 1)
            self.assertEqual(counts["dupe-without-twin"], 1)
            rows = [json.loads(l) for l in out.read_text().splitlines()]
            self.assertEqual({r["src"]: r["problem"] for r in rows},
                             {"D:\\two": "copy-failed", "D:\\three": "dupe-without-twin"})
            self.assertEqual(rows[0]["detail"], "boom")

    def test_zero_filled_and_accepted_rows_are_not_exceptions(self) -> None:
        # SVNK: 11,512 all-zero placeholder copies were deleted from Z on purpose; RSTV: the
        # SQL Server databases were left behind on a ruling. Neither is a failed harvest.
        import hashlib
        zero = hashlib.sha256(bytes(2000)).hexdigest()
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            m = t / "harvest-AAAA.jsonl"
            m.write_text("\n".join(json.dumps(r) for r in [
                {"action": "copy", "src": "D:\\ph.docx", "size": 2000, "hash": zero, "dst": "Z:\\Harvest\\AAAA\\ph.docx"},
                {"action": "skip:dupe", "src": "D:\\ph2.docx", "size": 2000, "hash": zero, "dupe_of": "W:\\OLD\\ph"},
                {"action": "copy", "src": "D:\\Sql\\DATA\\bw.mdf", "size": 10, "dst": "Z:\\Harvest\\AAAA\\Sql\\DATA\\bw.mdf"},
                {"action": "copy", "src": "D:\\Users\\s\\mail.ost", "size": 10, "dst": "Z:\\Harvest\\AAAA\\Users\\s\\mail.ost"},
            ]) + "\n")
            rules = [{"label": "AAAA", "problem": "never-copied", "src_glob": "*\\sql\\data\\*",
                      "reason": "covered by Z", "decided": "2026-12-03"},
                     {"label": "BBBB", "problem": "never-copied", "src_glob": "*", "reason": "x", "decided": "y"}]
            counts, _, out = hr.reconcile_label("AAAA", [m], {}, set(), {}, t / "rec", rules)
            self.assertEqual(dict(counts), {"zero-filled": 2, "accepted": 1, "never-copied": 1})
            rows = {r["src"]: r for r in map(json.loads, out.read_text().splitlines())}
            self.assertEqual(set(rows), {"D:\\Sql\\DATA\\bw.mdf", "D:\\Users\\s\\mail.ost"})
            self.assertEqual(rows["D:\\Sql\\DATA\\bw.mdf"]["accepted"], "covered by Z (2026-12-03)")
            self.assertNotIn("accepted", rows["D:\\Users\\s\\mail.ost"])

    def test_hashes_read_from_z_count_while_the_file_is_still_there(self) -> None:
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "z-hashes.db"
            db = sqlite3.connect(cache)
            db.execute("CREATE TABLE z_hashes (rel_path TEXT PRIMARY KEY, size INTEGER, sha256 TEXT, hashed_at TEXT)")
            db.executemany("INSERT INTO z_hashes VALUES (?,?,?,'')",
                           [("AAAA\\Here.txt", 10, A), ("AAAA\\resized.txt", 10, B), ("AAAA\\gone.txt", 10, "c" * 64)])
            db.commit()
            db.close()
            hashes: set[str] = set()
            n = hr.add_hashed_on_z(str(cache), {"aaaa\\here.txt": 10, "aaaa\\resized.txt": 11}, hashes)
            self.assertEqual((n, hashes), (1, {A}))

    def test_a_rule_can_name_its_files_in_a_list(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "set.txt").write_text("E:\\Users\\s\\OneDrive\\a.xlsm\n\n", encoding="utf-8")
            f = Path(d) / "rules.json"
            f.write_text(json.dumps([{"label": "L", "problem": "copy-failed", "src_list": "set.txt",
                                      "reason": "ignore", "decided": "2026-12-26"}]), encoding="utf-8")
            rules = hr.load_accepted(f)
            self.assertEqual(hr.accepted_reason(rules, "L", "copy-failed", "e:\\users\\S\\onedrive\\A.xlsm"),
                             "ignore (2026-12-26)")
            self.assertIsNone(hr.accepted_reason(rules, "L", "copy-failed", "E:\\Users\\s\\OneDrive\\b.xlsm"))
            self.assertIsNone(hr.accepted_reason(rules, "L", "never-copied", "E:\\Users\\s\\OneDrive\\a.xlsm"))
            f.write_text(json.dumps([{"label": "L", "problem": "copy-failed",
                                      "reason": "ignore", "decided": "2026-12-26"}]), encoding="utf-8")
            with self.assertRaises(ValueError):
                hr.load_accepted(f)

    def test_an_accepted_rule_must_say_why(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "a.json"
            f.write_text(json.dumps([{"label": "A", "problem": "never-copied", "src_glob": "*"}]))
            with self.assertRaises(ValueError):
                hr.load_accepted(f)
        self.assertTrue(all(r["reason"] for r in hr.load_accepted()))   # the repo's own file loads


class Progress(unittest.TestCase):
    def test_hash_counts_only_when_the_file_is_on_z_and_a_late_error_does_not_hide_a_success(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            p = Path(t)
            (p / "harvest-X.progress.jsonl").write_text("\n".join(json.dumps(r) for r in [
                {"src": "s1", "dst": "W:\\X\\here", "status": "done", "bytes": 4, "hash": A},
                {"src": "s2", "dst": "W:\\X\\gone", "status": "done", "bytes": 4, "hash": B},
                {"src": "s1", "dst": "W:\\X\\here", "status": "error", "error": "retry failed"},
            ]) + "\n")
            hashes, last = hr.read_progress(p, {"x\\here": 4})
            self.assertEqual(hashes, {A})
            self.assertEqual(last["s1"]["status"], "done")


if __name__ == "__main__":
    unittest.main()
