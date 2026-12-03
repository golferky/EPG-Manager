import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'mac'))
import identify_all as ia

A = 'ray debra marie frank robert ' * 3 + 'lasagna recipe dinner party'
B = 'ray debra marie frank robert ' * 3 + 'lasagna recipe dinner party extra'
C = 'golf tournament trophy club cheat caddie bogey putter ' * 3


def ans(s, e, c):
    return {'season': s, 'episode': e, 'confidence': c}


class Decide(unittest.TestCase):
    def test_high_alone_is_sure(self):
        d = ia.decide({'a.mp4': ans(1, 2, 'high')}, {'a.mp4': A})
        self.assertEqual(d['a.mp4']['status'], 'sure')

    def test_low_is_review(self):
        d = ia.decide({'a.mp4': ans(1, 2, 'low')}, {'a.mp4': A})
        self.assertEqual(d['a.mp4']['status'], 'review')

    def test_medium_backed_by_high_repeat(self):
        d = ia.decide({'a.mp4': ans(1, 2, 'high'), 'b.mp4': ans(1, 2, 'medium')}, {'a.mp4': A, 'b.mp4': B})
        self.assertEqual(d['b.mp4']['status'], 'sure')

    def test_conflict_blocks_all(self):
        d = ia.decide({'a.mp4': ans(1, 2, 'high'), 'c.mp4': ans(1, 2, 'high')}, {'a.mp4': A, 'c.mp4': C})
        self.assertEqual({v['status'] for v in d.values()}, {'review'})

    def test_odd_one_out_does_not_block_repeats(self):
        d = ia.decide({'a.mp4': ans(1, 2, 'high'), 'b.mp4': ans(1, 2, 'high'), 'c.mp4': ans(1, 2, 'high')},
                      {'a.mp4': A, 'b.mp4': B, 'c.mp4': C})
        self.assertEqual((d['a.mp4']['status'], d['b.mp4']['status'], d['c.mp4']['status']), ('sure', 'sure', 'review'))

    def test_error_is_none(self):
        d = ia.decide({'a.mp4': {'error': 'x'}}, {'a.mp4': A})
        self.assertEqual(d['a.mp4']['status'], 'none')

    def test_pick_largest(self):
        self.assertEqual(ia.pick_filed(['a', 'b'], {'a': 1, 'b': 5}), 'b')


class Retry(unittest.TestCase):
    def test_retries_bad_json_only(self):
        replies = iter([{'error': 'the answer was not valid JSON'}, {'season': 1, 'episode': 2}])
        self.assertEqual(ia.ask_with_retry(lambda: next(replies))['season'], 1)
        calls = []
        ia.ask_with_retry(lambda: calls.append(1) or {'error': 'claude stopped with code 1'})
        self.assertEqual(len(calls), 1)


class Accept(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(ia.parse_accept('2026-11-28_1503=s07e02, 2026-12-01_0517=S05E09'),
                         {'2026-11-28_1503': 'S07E02', '2026-12-01_0517': 'S05E09'})
        with self.assertRaises(ValueError):
            ia.parse_accept('2026-11-28_1503=7x2')

    def test_accepted_overrides_a_conflict_and_reports_unknown_stamps(self):
        files = ['Show - 2026-11-28_1503.mp4', 'Show - 2026-11-28_1503 (2).mp4']
        decided = {files[0]: {'code': 'S07E02', 'status': 'review', 'why': 'conflict'}}
        missing = ia.apply_accepted(decided, files, {'2026-11-28_1503': 'S07E02', '2026-01-01_0000': 'S01E01'})
        self.assertEqual(missing, ['2026-01-01_0000'])
        self.assertEqual({decided[n]['status'] for n in files}, {'sure'})


class PruneDuplicates(unittest.TestCase):
    DAY = 86400

    def _setup(self, dup_size=100, plex_size=100, plex=True, moved_days_ago=8):
        import tempfile, time
        root = tempfile.mkdtemp()
        folder = os.path.join(root, "holding")
        os.makedirs(os.path.join(folder, "Already in Plex"))
        dup = os.path.join(folder, "Already in Plex", "Show - 2026-12-01_0100.mp4")
        with open(dup, "wb") as handle:
            handle.write(b"x" * dup_size)
        plex_path = os.path.join(root, "TV", "Show - S01E01.mp4")
        os.makedirs(os.path.dirname(plex_path))
        if plex:
            with open(plex_path, "wb") as handle:
                handle.write(b"y" * plex_size)
        now = 1_000_000_000.0
        ia.write_duplicates(folder, {"Already in Plex/Show - 2026-12-01_0100.mp4":
                                     {"plex": plex_path, "moved": now - moved_days_ago * self.DAY}})
        return folder, dup, now

    def test_an_old_duplicate_with_its_plex_copy_is_deleted_and_logged(self):
        folder, dup, now = self._setup()
        out = ia.prune_duplicates(folder, 7, now=now, say=lambda *_: None)
        self.assertEqual(out["deleted"], 1)
        self.assertFalse(os.path.exists(dup))
        self.assertEqual(ia.read_duplicates(folder), {})
        with open(os.path.join(folder, ia.DUPLICATES_LOG)) as handle:
            self.assertIn("Already in Plex/Show - 2026-12-01_0100.mp4", handle.read())

    def test_a_young_duplicate_is_kept(self):
        folder, dup, now = self._setup(moved_days_ago=3)
        self.assertEqual(ia.prune_duplicates(folder, 7, now=now, say=lambda *_: None)["deleted"], 0)
        self.assertTrue(os.path.exists(dup))

    def test_without_the_plex_copy_nothing_is_ever_deleted(self):
        folder, dup, now = self._setup(plex=False, moved_days_ago=30)
        self.assertEqual(ia.prune_duplicates(folder, 7, now=now, say=lambda *_: None)["deleted"], 0)
        self.assertTrue(os.path.exists(dup))

    def test_a_copy_clearly_bigger_than_the_plex_one_is_kept_and_reported(self):
        folder, dup, now = self._setup(dup_size=200, plex_size=100, moved_days_ago=30)
        out = ia.prune_duplicates(folder, 7, now=now, say=lambda *_: None)
        self.assertEqual((out["deleted"], len(out["kept_larger"])), (0, 1))
        self.assertTrue(os.path.exists(dup))

    def test_zero_days_keeps_everything(self):
        folder, dup, now = self._setup(moved_days_ago=30)
        self.assertEqual(ia.prune_duplicates(folder, 0, now=now)["deleted"], 0)
        self.assertTrue(os.path.exists(dup))

    def test_a_file_you_removed_yourself_is_forgotten_not_an_error(self):
        folder, dup, now = self._setup(moved_days_ago=30)
        os.remove(dup)
        self.assertEqual(ia.prune_duplicates(folder, 7, now=now, say=lambda *_: None)["deleted"], 0)
        self.assertEqual(ia.read_duplicates(folder), {})

    def test_duplicates_from_before_the_record_get_a_fresh_clock(self):
        import tempfile
        root = tempfile.mkdtemp()
        folder = os.path.join(root, "holding")
        os.makedirs(os.path.join(folder, "Repeats"))
        name = "Show - 2026-11-23_0100.mp4"
        with open(os.path.join(folder, "Repeats", name), "wb") as handle:
            handle.write(b"x")
        show_dir = os.path.join(root, "TV")
        plex = os.path.join(show_dir, "Season 01", ia.ne.target_name("Show", {"season": 1, "number": 1, "name": "Pilot"}))
        os.makedirs(os.path.dirname(plex))
        with open(plex, "wb") as handle:
            handle.write(b"x")
        entries = {}
        ia.adopt_duplicates(folder, {name: {"season": 1, "episode": 1}}, {"S01E01": {"season": 1, "number": 1, "name": "Pilot"}},
                            show_dir, "Show", entries, 5000.0)
        self.assertEqual(entries["Repeats/" + name]["moved"], 5000.0)
        self.assertEqual(entries["Repeats/" + name]["plex"], plex)


if __name__ == '__main__':
    unittest.main()
