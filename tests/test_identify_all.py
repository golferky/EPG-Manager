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


if __name__ == '__main__':
    unittest.main()
