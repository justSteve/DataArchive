"""Tests for python/reorg_plan.py (move map for the Z:\\Harvest reorganization) [da-plp].

Run:  cd /root/projects/DataArchive && PYTHONPATH=python python3 -m unittest python/tests/test_reorg_plan.py -v
"""
import unittest

import reorg_plan as rp


def rules(*specs):
    return [rp.compile_rule(s, i) for i, s in enumerate(specs, 1)]


class Classify(unittest.TestCase):
    def test_folder_rule_keeps_the_path_below_it(self):
        r = rules({'from': 'NASR\\OldNAS\\Public\\Shared Pictures', 'to': 'Photos\\NAS'})
        rule, dest = rp.classify('NASR\\OldNAS\\Public\\Shared Pictures\\2014_10_18\\a.jpg', 'NASR', r)
        self.assertEqual(dest, 'Photos\\NAS\\2014_10_18\\a.jpg')
        self.assertEqual(rule['index'], 1)

    def test_file_directly_in_the_folder(self):
        r = rules({'from': 'IPHN', 'to': 'Photos\\Phones\\iPhone'})
        self.assertEqual(rp.classify('IPHN\\IMG_1.HEIC', 'IPHN', r)[1], 'Photos\\Phones\\iPhone\\IMG_1.HEIC')

    def test_folder_name_must_match_whole(self):
        r = rules({'from': '*\\Users\\*\\Pictures', 'to': 'Photos\\{label} {2}'})
        self.assertIsNone(rp.classify('DVRC\\Users\\steve\\Pictures2\\a.jpg', 'DVRC', r)[0])
        self.assertEqual(rp.classify('DVRC\\Users\\steve\\pictures\\x\\a.jpg', 'DVRC', r)[1],
                         'Photos\\DVRC steve\\x\\a.jpg')

    def test_star_is_one_folder_and_doublestar_many(self):
        one = rules({'from': '*\\Pictures', 'to': 'P'})
        self.assertIsNone(rp.classify('A\\B\\Pictures\\a.jpg', 'A', one)[0])
        many = rules({'from': '**\\Pictures', 'to': 'P'})
        self.assertEqual(rp.classify('A\\B\\Pictures\\a.jpg', 'A', many)[1], 'P\\a.jpg')

    def test_partial_star_inside_a_name(self):
        r = rules({'from': '*\\Users\\*\\OneDrive - *', 'to': 'Career\\{label}'})
        self.assertEqual(rp.classify('DTJX\\Users\\steve\\OneDrive - OnCourse\\a.doc', 'DTJX', r)[1],
                         'Career\\DTJX\\a.doc')
        self.assertIsNone(rp.classify('DTJX\\Users\\steve\\OneDrive\\a.doc', 'DTJX', r)[0])

    def test_first_rule_wins(self):
        r = rules({'from': '*\\Users\\*\\Pictures\\PaulaPhone', 'to': 'Photos\\Phones\\PaulaPhone'},
                  {'from': '*\\Users\\*\\Pictures', 'to': 'Photos\\Pictures'})
        self.assertEqual(rp.classify('POCL\\Users\\steve\\Pictures\\PaulaPhone\\Camera\\a.jpg', 'POCL', r)[1],
                         'Photos\\Phones\\PaulaPhone\\Camera\\a.jpg')

    def test_files_filter_claims_only_those_names(self):
        r = rules({'from': '**', 'files': ['*.ost'], 'to': 'Mail\\{label}'})
        self.assertEqual(rp.classify('HFJR\\Users\\S\\AppData\\Outlook\\a@b.OST', 'HFJR', r)[1],
                         'Mail\\HFJR\\a@b.OST')   # '**' swallowed the folders: the file lands flat
        self.assertIsNone(rp.classify('HFJR\\Users\\S\\AppData\\Outlook\\a.dat', 'HFJR', r)[0])

    def test_unclaimed_goes_to_unsorted_with_its_whole_path(self):
        self.assertEqual(rp.classify('X1BK\\odd\\a.bin', 'X1BK', [])[1], '_Unsorted\\X1BK\\odd\\a.bin')

    def test_stay_keeps_the_path(self):
        r = rules({'from': 'ClipMate', 'stay': True})
        self.assertEqual(rp.classify('ClipMate\\blobs\\ab\\x', 'ClipMate', r)[1], 'ClipMate\\blobs\\ab\\x')

    def test_bad_rules_are_refused(self):
        with self.assertRaises(rp.RuleError):
            rp.compile_rule({'from': 'A', 'to': 'B\\{2}'}, 1)
        with self.assertRaises(rp.RuleError):
            rp.compile_rule({'from': 'A'}, 1)
        with self.assertRaises(rp.RuleError):
            rp.compile_rule({'from': '', 'to': 'B'}, 1)


class Outs(unittest.TestCase):
    RULES = [{"from": "L\\Users\\*\\AppData\\Local\\Docker", "out": "drop", "why": "Docker"},
             {"from": "L\\Backups\\Set", "out": "unpack", "why": "backup set"},
             {"from": "L\\Users\\*\\Downloads", "to": "Downloads\\{1}"}]

    def rules(self):
        return [rp.compile_rule(r, i) for i, r in enumerate(self.RULES, 1)]

    def test_drop_and_unpack_get_no_destination_and_say_why(self):
        rows = [("L\\Users\\s\\AppData\\Local\\Docker\\x.vhdx", "L", 9, None),
                ("L\\Backups\\Set\\a.001", "L", 5, None)]
        got = {r["from"]: r for r in rp.build_map(rows, self.rules())}
        self.assertEqual([(r["action"], r["to"], r["why"]) for r in got.values()],
                         [("drop", None, "Docker"), ("unpack", None, "backup set")])

    def test_a_verdict_overrides_the_folder_rule_and_keep_does_not(self):
        rows = [("L\\Users\\s\\Downloads\\setup.exe", "L", 9, None),
                ("L\\Users\\s\\Downloads\\trip.mp4", "L", 9, None)]
        verdicts = {"l\\users\\s\\downloads\\setup.exe": ("drop", "program"),
                    "l\\users\\s\\downloads\\trip.mp4": ("keep", "media")}
        got = {r["from"].rsplit("\\", 1)[-1]: r for r in rp.build_map(rows, self.rules(), verdicts)}
        self.assertEqual((got["setup.exe"]["action"], got["setup.exe"]["to"]), ("drop", None))
        self.assertEqual((got["trip.mp4"]["action"], got["trip.mp4"]["to"]), ("move", "Downloads\\s\\trip.mp4"))

    def test_summary_lists_what_is_not_kept_and_every_path_for_review(self):
        rules = self.rules()
        recs = rp.build_map([("L\\Backups\\Set\\a.001", "L", 5, None),
                             ("L\\Users\\s\\Downloads\\k.pem", "L", 1, None)], rules,
                            {"l\\users\\s\\downloads\\k.pem": ("review", "keys")})
        s = rp.summarize(recs, rules)
        self.assertEqual([(g["action"], g["files"]) for g in s["not_kept"]], [("unpack", 1), ("review", 1)])
        self.assertEqual(s["not_kept"][1]["paths"], ["L\\Users\\s\\Downloads\\k.pem"])
        self.assertIn("k.pem", rp.render_report(s, rules, "rules.json", "20261226"))

    def test_out_needs_a_reason_and_no_destination(self):
        for bad in ({"from": "A", "out": "drop"}, {"from": "A", "out": "burn", "why": "x"},
                    {"from": "A", "out": "drop", "why": "x", "to": "B"}):
            with self.assertRaises(rp.RuleError):
                rp.compile_rule(bad, 1)


class BuildMap(unittest.TestCase):
    R = None

    def setUp(self):
        self.R = rules({'from': 'A\\Music', 'to': 'Music'}, {'from': 'B\\Music', 'to': 'Music'},
                       {'from': 'C\\Music', 'to': 'Music'}, {'from': 'Keep', 'stay': True})

    def by_from(self, recs):
        return {r['from']: r for r in recs}

    def test_same_content_at_same_place_is_set_aside_not_dropped(self):
        m = self.by_from(rp.build_map([('B\\Music\\x.mp3', 'B', 5, 'AA'), ('A\\Music\\x.mp3', 'A', 5, 'aa')], self.R))
        self.assertEqual((m['A\\Music\\x.mp3']['action'], m['A\\Music\\x.mp3']['to']), ('move', 'Music\\x.mp3'))
        self.assertEqual((m['B\\Music\\x.mp3']['action'], m['B\\Music\\x.mp3']['to']),
                         ('duplicate', '_Duplicates\\B\\Music\\x.mp3'))

    def test_different_content_is_renamed_with_the_label(self):
        m = self.by_from(rp.build_map([('A\\Music\\x.mp3', 'A', 5, 'aa'), ('B\\Music\\x.mp3', 'B', 6, 'bb'),
                                       ('C\\Music\\x.mp3', 'C', 7, 'cc')], self.R))
        self.assertEqual(m['B\\Music\\x.mp3']['to'], 'Music\\x (B).mp3')
        self.assertEqual(m['C\\Music\\x.mp3']['to'], 'Music\\x (C).mp3')
        self.assertEqual(m['B\\Music\\x.mp3']['action'], 'move-renamed')

    def test_no_hash_is_never_called_a_duplicate(self):
        m = self.by_from(rp.build_map([('A\\Music\\x.mp3', 'A', 5, None), ('B\\Music\\x.mp3', 'B', 5, None)], self.R))
        self.assertEqual(m['B\\Music\\x.mp3']['action'], 'move-renamed')

    def test_every_file_appears_once_and_no_two_share_a_destination(self):
        rows = [(f'{l}\\Music\\{n}.mp3', l, s, h) for l in 'ABC' for n, s, h in
                (('x', 1, 'h1'), ('y', 2, None), ('z', 3, 'h3'))]
        rows += [('Keep\\a', 'Keep', 1, 'k'), ('D\\loose.txt', 'D', 1, 'l')]
        recs = rp.build_map(rows, self.R)
        self.assertEqual(sorted(r['from'] for r in recs), sorted(r[0] for r in rows))
        dests = [r['to'].lower() for r in recs]
        self.assertEqual(len(dests), len(set(dests)))
        acts = {r['from']: r['action'] for r in recs}
        self.assertEqual(acts['Keep\\a'], 'stay')
        self.assertEqual(acts['D\\loose.txt'], 'unsorted')

    def test_map_is_the_same_whatever_order_the_rows_arrive_in(self):
        rows = [('B\\Music\\x.mp3', 'B', 6, 'bb'), ('A\\Music\\x.mp3', 'A', 5, 'aa'), ('C\\Music\\x.mp3', 'C', 5, 'aa')]
        a = rp.build_map(rows, self.R)
        b = rp.build_map(list(reversed(rows)), self.R)
        self.assertEqual(a, b)

    def test_summary_counts_add_up_and_flags_long_paths(self):
        rows = [('A\\Music\\' + 'n' * 300 + '.mp3', 'A', 5, 'aa'), ('D\\deep\\er\\a.txt', 'D', 7, 'dd')]
        recs = rp.build_map(rows, self.R)
        s = rp.summarize(recs, self.R)
        self.assertEqual(s['files'], 2)
        self.assertEqual(sum(v['files'] for v in s['by_action'].values()), 2)
        self.assertEqual(s['too_long'], 1)
        self.assertEqual(s['unclaimed_folders'][0]['folder'], 'D')
        self.assertIn('Music', rp.render_report(s, self.R, 'rules.json', '20261225'))


if __name__ == '__main__':
    unittest.main()
