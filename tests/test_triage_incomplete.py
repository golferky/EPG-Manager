import os, shutil, subprocess, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'mac'))
import triage_incomplete as tri

HAVE_FFMPEG = bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))


def info(**kw):
    base = {'minutes': 100.0, 'video': True, 'errors': 0, 'runtime': 100, 'plex_minutes': 0, 'plex_errors': None,
            'tv': False, 'repaired': None}
    base.update(kw)
    return base


class Classify(unittest.TestCase):
    def test_groups(self):
        self.assertEqual(tri.classify(info(plex_minutes=101, plex_errors=0))[0], 'covered')
        self.assertEqual(tri.classify(info(plex_minutes=101, plex_errors=300))[0], 'check')   # Plex copy damaged: keep ours
        self.assertEqual(tri.classify(info(minutes=99, errors=0))[0], 'check')
        self.assertEqual(tri.classify(info(minutes=60, errors=0))[0], 'short')
        self.assertEqual(tri.classify(info(minutes=99, errors=400))[0], 'hopeless')
        self.assertEqual(tri.classify(info(minutes=99, errors=400, repaired={'minutes': 99, 'errors': 0}))[0], 'repaired')
        self.assertEqual(tri.classify(info(minutes=99, errors=400, repaired={'minutes': 70, 'errors': 0}))[0], 'hopeless')
        self.assertEqual(tri.classify(info(video=False))[0], 'hopeless')
        self.assertEqual(tri.classify(info(errors=None))[0], 'hopeless')
        self.assertEqual(tri.classify(info(tv=True))[0], 'tv')
        self.assertEqual(tri.classify(info(runtime=0, minutes=95))[0], 'short')   # running time unknown: never "nearly whole"


@unittest.skipUnless(HAVE_FFMPEG, 'needs ffmpeg')
class WithRealFiles(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.folder = os.path.join(self.dir, 'Incomplete Recordings')
        os.makedirs(self.folder)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make(self, name, seconds=3):
        path = os.path.join(self.folder, name)
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'testsrc=duration={seconds}:size=160x120:rate=10',
                        '-f', 'lavfi', '-i', f'sine=duration={seconds}', '-c:v', 'libx264', '-c:a', 'aac', '-shortest', path], check=True)
        return path

    def test_probe_and_triage_and_apply(self):
        self.make('Clean Film (2001) - INCOMPLETE - 2026-12-01_2000.mp4')
        junk = os.path.join(self.folder, 'Broken Film (2002) - INCOMPLETE - 2026-12-02_2000.mp4')
        with open(junk, 'wb') as h:
            h.write(os.urandom(5000))
        facts = tri.probe(os.path.join(self.folder, 'Clean Film (2001) - INCOMPLETE - 2026-12-01_2000.mp4'))
        self.assertTrue(facts['video'] and facts['audio'])
        self.assertFalse(tri.probe(junk)['video'])
        rows = tri.triage(self.folder, '', '', '', lookup=lambda server, title, year: 0)
        verdicts = {r['title']: r['verdict'] for r in rows}
        self.assertEqual(verdicts, {'Clean Film': 'short', 'Broken Film': 'hopeless'})   # no running time known: never "check"
        added = []
        moved, wanted, problems = tri.apply_plan(rows, self.folder, 'http://x', add=lambda s, row: added.append(row['title']) or '')
        self.assertEqual((moved, wanted, problems), (2, 2, []))
        self.assertEqual(sorted(added), ['Broken Film', 'Clean Film'])
        self.assertTrue(os.path.exists(os.path.join(self.folder, 'Short - re-record', 'Clean Film (2001) - INCOMPLETE - 2026-12-01_2000.mp4')))
        self.assertTrue(os.path.exists(os.path.join(self.folder, 'Hopeless', os.path.basename(junk))))

    def test_covered_by_plex_is_moved_and_not_added_to_wanted(self):
        self.make('Have It (2003) - INCOMPLETE - 2026-12-01_2000.mp4')
        rows = [{'name': 'Have It (2003) - INCOMPLETE - 2026-12-01_2000.mp4', 'title': 'Have It', 'year': '2003', 'date': 'x',
                 'size': 1, 'minutes': 1, 'verdict': 'covered', 'text': '', 'in_plex': True, 'repaired_file': ''}]
        added = []
        moved, wanted, _p = tri.apply_plan(rows, self.folder, 'http://x', add=lambda s, r: added.append(r) or '')
        self.assertEqual((moved, wanted, added), (1, 0, []))
        self.assertTrue(os.path.isdir(os.path.join(self.folder, 'Plex has it')))

    def test_name_without_a_year_is_looked_up_for_wanted(self):
        rows = [{'name': 'No Year - INCOMPLETE - 2026-12-01_2000.mp4', 'title': 'No Year', 'year': '', 'date': 'x', 'size': 1,
                 'minutes': 1, 'verdict': 'short', 'text': '', 'in_plex': False, 'repaired_file': ''},
                {'name': 'Unsure - INCOMPLETE - 2026-12-01_2000.mp4', 'title': 'Unsure', 'year': '', 'date': 'x', 'size': 1,
                 'minutes': 1, 'verdict': 'hopeless', 'text': '', 'in_plex': False, 'repaired_file': ''}]
        for r in rows:
            open(os.path.join(self.folder, r['name']), 'wb').close()
        added = []
        moved, wanted, problems = tri.apply_plan(rows, self.folder, 'http://x', add=lambda s, r: added.append(r) or '',
                                                 year_of=lambda title: '1999' if title == 'No Year' else '')
        self.assertEqual((moved, wanted), (2, 1))
        self.assertEqual(added, [{'title': 'No Year', 'year': '1999', 'imdb_id': ''}])
        self.assertEqual(len(problems), 1)
        self.assertIn('Unsure', problems[0])

    def test_wanted_from_folders_uses_moved_files_and_moves_nothing(self):
        for sub, name in (('Short - re-record', 'Short One - INCOMPLETE - 2026-12-01_2000.mp4'),
                          ('Hopeless', 'Bad One - INCOMPLETE - 2026-12-02_2000.mp4'),
                          ('Plex has it', 'Covered - INCOMPLETE - 2026-12-03_2000.mp4')):
            os.makedirs(os.path.join(self.folder, sub), exist_ok=True)
            open(os.path.join(self.folder, sub, name), 'wb').close()
        added = []
        count, problems = tri.wanted_from_folders(self.folder, '', 'http://x', add=lambda s, r: added.append(r['title']) or '',
                                                  year_of=lambda title: '2000')
        self.assertEqual((count, problems, sorted(added)), (2, [], ['Bad One', 'Short One']))
        self.assertTrue(os.path.exists(os.path.join(self.folder, 'Plex has it', 'Covered - INCOMPLETE - 2026-12-03_2000.mp4')))

    def test_repair_copy_never_touches_the_original(self):
        path = self.make('Fixme (2004) - INCOMPLETE - 2026-12-01_2000.mp4')
        before = os.path.getsize(path)
        target = os.path.join(self.folder, 'Repaired', 'Fixme - REPAIRED.mp4')
        self.assertTrue(tri.repair_copy(path, target))
        self.assertEqual(os.path.getsize(path), before)
        self.assertTrue(tri.probe(target)['video'])


if __name__ == '__main__':
    unittest.main()
