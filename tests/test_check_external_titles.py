import os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'mac'))
import check_external_titles as ext


def info(**kw):
    base = {'video': True, 'audio': True, 'errors': 0, 'minutes': 100.0, 'runtime': 100, 'identified': True, 'tv': False,
            'plex_minutes': 0, 'plex_errors': None, 'max_errors': 0}
    base.update(kw)
    return base


class GuessTitle(unittest.TestCase):
    def test_names(self):
        g = ext.guess_title
        self.assertEqual(g('Heat (1995).ts'), ('Heat', '1995'))
        self.assertEqual(g('The.Man.2005.1080p.BluRay.x264.ts'), ('The Man', '2005'))
        self.assertEqual(g('Rocky_III.ts'), ('Rocky III', ''))
        self.assertEqual(g('Galaxy Quest - INCOMPLETE - 2026-12-01_2000.ts'), ('Galaxy Quest', ''))
        self.assertEqual(g('Mission Impossible 2 [2000].mkv'), ('Mission Impossible 2', '2000'))

    def test_underscore_date_tail_is_removed(self):
        g = ext.guess_title
        self.assertEqual(g('10_Cloverfield_Lane_20260118_230500.ts'), ('10 Cloverfield Lane', ''))
        self.assertEqual(g('Terminator_2__Judgment_Day_20260110_200000.ts'), ('Terminator 2 Judgment Day', ''))
        self.assertEqual(g('The_Angry_Birds_Movie_20260109_174500.ts'), ('The Angry Birds Movie', ''))


class Identify(unittest.TestCase):
    def test_several_years_are_settled_by_the_file_length(self):
        import filler
        old_look, old_matches = filler.lookup_film, ext._matches
        filler.lookup_film = lambda cfg, title: None
        ext._matches = lambda server, title: [
            {'title': 'Terminator 2: Judgment Day', 'year': '1991', 'runtime': '137 min'},
            {'title': 'Terminator 2: Judgment Day', 'year': '2003', 'runtime': '40 min'}]
        try:
            self.assertEqual(ext.identify('http://x', 'Terminator 2 Judgment Day', '', 139),
                             ('Terminator 2: Judgment Day', '1991', 137))
            self.assertIsNone(ext.identify('http://x', 'Terminator 2 Judgment Day', '', 0))
            self.assertIsNone(ext.identify('http://x', 'Terminator 2 Judgment Day', '', 90))
        finally:
            filler.lookup_film, ext._matches = old_look, old_matches


class Classify(unittest.TestCase):
    def test_absurd_length_is_not_complete(self):
        v, text = ext.classify(info(minutes=1446.0, runtime=122))
        self.assertEqual(v, 'short')
        self.assertIn('cannot be trusted', text)

    def test_default_allows_minor_errors(self):
        import subprocess, sys
        out = subprocess.run([sys.executable, ext.__file__, '--help'], capture_output=True, text=True).stdout
        self.assertIn('default 49', out)
        self.assertEqual(ext.classify(info(errors=3, max_errors=ext.DAMAGED_ERROR_LINES - 1))[0], 'complete')

    def test_groups(self):
        c = lambda **kw: ext.classify(info(**kw))[0]
        self.assertEqual(c(plex_minutes=101, plex_errors=0), 'redundant')
        self.assertEqual(c(plex_minutes=101, plex_errors=0, errors=300), 'redundant')        # damaged here, Plex has it well
        self.assertEqual(c(plex_minutes=101, plex_errors=400), 'complete')                   # Plex copy damaged: ours counts
        self.assertEqual(c(plex_minutes=101, plex_errors=None), 'complete')                  # Plex copy not decoded: never delete on a guess
        self.assertEqual(c(errors=3), 'damaged')                                             # any error, as the owner asked
        self.assertEqual(c(errors=3, max_errors=5), 'complete')
        self.assertEqual(c(audio=False), 'damaged')
        self.assertEqual(c(video=False), 'damaged')
        self.assertEqual(c(errors=None), 'damaged')
        self.assertEqual(c(), 'complete')
        self.assertEqual(c(minutes=60), 'short')
        self.assertEqual(c(runtime=0), 'short')
        self.assertEqual(c(identified=False), 'other')
        self.assertEqual(c(tv=True), 'other')
        self.assertIn('longer than the copy in Plex', ext.classify(info(plex_minutes=80, plex_errors=None))[1])


def row(name, verdict, year='2000', in_plex=False, title=None):
    return {'path': '/d/' + name, 'name': name, 'size': 10, 'minutes': 90.0, 'verdict': verdict, 'text': 't',
            'title': title or name, 'year': year, 'in_plex': in_plex, 'audio': True, 'video': True}


class Wanted(unittest.TestCase):
    def test_damaged_is_deleted_only_when_on_wanted(self):
        rows = [row('A', 'damaged'), row('B', 'damaged', in_plex=True), row('C', 'redundant', in_plex=True),
                row('D', 'complete'), row('E', 'damaged', year=''), row('F', 'short')]
        added = []
        on_wanted, problems = ext.use_wanted(rows, 'http://x', add=lambda s, r: added.append(r['title']) or '')
        self.assertEqual(sorted(added), ['A', 'F'])                                  # B has a Plex folder, E has no year
        names = sorted(r['name'] for r in ext.deletable(rows, on_wanted))
        self.assertEqual(names, ['A', 'C'])                                          # F is short: never deleted

    def test_in_plex_only_deletes_nothing_else(self):
        rows = [row('A', 'damaged'), row('C', 'redundant', in_plex=True), row('D', 'complete'), row('F', 'short')]
        self.assertEqual([r['name'] for r in ext.deletable(rows, set())], ['C'])

    def test_a_failed_wanted_add_keeps_the_damaged_file(self):
        rows = [row('A', 'damaged')]
        on_wanted, problems = ext.use_wanted(rows, 'http://x', add=lambda s, r: 'dashboard down')
        self.assertEqual((ext.deletable(rows, on_wanted), len(problems)), ([], 1))


class Delete(unittest.TestCase):
    def test_needs_a_typed_delete(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'a.ts')
            open(path, 'wb').close()
            files = [dict(row('a.ts', 'redundant'), path=path)]
            log = os.path.join(d, 'log.txt')
            self.assertEqual(ext.delete_files(files, log, input_fn=lambda _p: 'yes'), 0)
            self.assertTrue(os.path.exists(path))
            self.assertEqual(ext.delete_files(files, log, input_fn=lambda _p: 'DELETE'), 1)
            self.assertFalse(os.path.exists(path))
            self.assertIn('a.ts', open(log).read())

    def test_same_film_twice_is_reported(self):
        notes = ext.duplicate_notes([row('Heat.ts', 'complete', title='Heat', year='1995'),
                                     row('Heat2.ts', 'damaged', title='Heat', year='1995')])
        self.assertEqual(len(notes), 1)


class ChooseFolder(unittest.TestCase):
    def test_returns_the_chosen_folder_without_the_trailing_slash(self):
        class Done: returncode, stdout = 0, '/Volumes/Drive/Films/\n'
        self.assertEqual(ext.choose_folder(run=lambda *a, **k: Done()), '/Volumes/Drive/Films')

    def test_cancel_or_failure_gives_nothing(self):
        class Cancelled: returncode, stdout = 1, ''
        self.assertEqual(ext.choose_folder(run=lambda *a, **k: Cancelled()), '')
        def boom(*a, **k): raise OSError('no osascript')
        self.assertEqual(ext.choose_folder(run=boom), '')


if __name__ == '__main__':
    unittest.main()
