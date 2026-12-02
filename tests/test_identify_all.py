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


if __name__ == '__main__':
    unittest.main()
