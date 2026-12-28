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


def film(**kw):
    base = {'path': '/drive/F/Alfie_20251223.ts', 'name': 'Alfie_20251223.ts', 'size': 3 * 10 ** 9, 'minutes': 111.0,
            'verdict': 'complete', 'text': '', 'title': 'Alfie', 'year': '1966', 'in_plex': False, 'audio': True,
            'video': True, 'errors': 0, 'runtime': 114, 'identified': True, 'plex_minutes': 0, 'plex_errors': None,
            'plex_folder': ''}
    base.update(kw)
    return base


class FixLengths(unittest.TestCase):
    def test_which_files_need_a_real_length(self):
        n = ext.needs_real_length
        self.assertTrue(n(film(minutes=1400.0), 49))                       # a 114 min film that reads 1400
        self.assertFalse(n(film(), 49))                                    # a sane length
        self.assertFalse(n(film(minutes=1400.0, errors=80), 49))           # damaged: never
        self.assertTrue(n(film(identified=False, runtime=0, minutes=900.0), 49))
        self.assertFalse(n(film(identified=False, runtime=0, minutes=95.0), 49))

    def test_the_remuxed_length_settles_the_verdict_and_names_the_film(self):
        rows = [film(minutes=1400.0, verdict='short'), film(path='/drive/F/Titanic.ts', name='Titanic.ts', title='Titanic',
                year='', runtime=0, identified=False, minutes=1580.0, verdict='other')]
        made = []
        found = lambda server, title, year, minutes: ('Titanic', '1997', 194) if title == 'Titanic' else None
        changed = ext.fix_lengths(rows, 'srv', '', 'ffmpeg', 'ffprobe', 49,
                                  remux=lambda src, dst, ff: (made.append(dst), True)[1],
                                  probe=lambda path, ff: {'minutes': 112.0 if 'Alfie' in path else 195.0},
                                  ident=found, free=lambda path: 10 ** 12, say=lambda *a: None)
        self.assertEqual(len(changed), 2)
        self.assertEqual(rows[0]['verdict'], 'complete')
        self.assertEqual(rows[1]['verdict'], 'complete')
        self.assertEqual(rows[1]['title'], 'Titanic')
        self.assertTrue(all('/.remux/' in m for m in made))

    def test_not_enough_room_changes_nothing(self):
        rows = [film(minutes=1400.0, verdict='short')]
        changed = ext.fix_lengths(rows, 'srv', '', 'ffmpeg', 'ffprobe', 49, remux=lambda *a: True,
                                  probe=lambda *a: {'minutes': 100}, free=lambda path: 1, say=lambda *a: None)
        self.assertEqual(changed, [])
        self.assertEqual(rows[0]['verdict'], 'short')

    def test_scratch_folder_is_not_scanned_as_films(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, '.remux'))
            for p in ('a.ts', os.path.join('.remux', 'a.mp4')):
                open(os.path.join(d, p), 'w').close()
            self.assertEqual([os.path.basename(p) for p in ext.video_files(d)], ['a.ts'])


class PlanAdditions(unittest.TestCase):
    def test_only_clean_complete_identified_films(self):
        adds, skipped = ext.plan_additions([film(), film(name='b.ts', path='/d/b.ts', title='B', errors=5),
                                            film(name='c.ts', path='/d/c.ts', title='C', year=''),
                                            film(name='d.ts', path='/d/d.ts', title='D', verdict='short')])
        self.assertEqual([(r['title'], how) for r, how in adds], [('Alfie', 'add')])
        self.assertEqual(len(skipped), 2)

    def test_one_file_per_film(self):
        a = film(minutes=114.0, name='a.ts', path='/d/a.ts')
        b = film(minutes=120.0, name='b.ts', path='/d/b.ts')
        adds, skipped = ext.plan_additions([b, a])
        self.assertEqual([r['name'] for r, how in adds], ['a.ts'])
        self.assertEqual(skipped[0][0]['name'], 'b.ts')

    def test_plex_copy_replaced_only_when_cut_short_or_damaged(self):
        short = film(title='King Kong', year='2005', in_plex=True, plex_minutes=27, plex_folder='King Kong (2005)',
                    minutes=191.0, runtime=187, name='k.ts', path='/d/k.ts')
        similar = film(in_plex=True, plex_minutes=108, plex_folder='Alfie (1966)')
        damaged = film(title='Heat', year='1995', in_plex=True, plex_minutes=170, plex_errors=300, name='h.ts', path='/d/h.ts')
        padded = film(title='Jurassic Park III', year='2001', in_plex=True, plex_minutes=96, minutes=111.0, runtime=92,
                      name='j.ts', path='/d/j.ts')            # a padded recording is not an upgrade over a whole Plex copy
        adds, skipped = ext.plan_additions([short, similar, damaged, padded])
        self.assertEqual(sorted((r['title'], how) for r, how in adds), [('Heat', 'replace'), ('King Kong', 'replace')])
        self.assertEqual(sorted(r['title'] for r, why in skipped), ['Alfie', 'Jurassic Park III'])


class AddToPlex(unittest.TestCase):
    def _setup(self, d):
        drive, movies = os.path.join(d, 'drive'), os.path.join(d, 'Movies')
        os.makedirs(drive)
        os.makedirs(movies)
        src = os.path.join(drive, 'Alfie.ts')
        open(src, 'wb').write(b'x' * 100)
        return drive, movies, src

    def _run(self, adds, movies, answer='ADD', count=0, minutes=114.0):
        def fake_remux(src, dst, ff):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            open(dst, 'wb').write(b'm' * 90)
            return True
        out = []
        n = ext.add_to_plex(adds, movies, 'ffmpeg', 'ffprobe', os.path.join(movies, '..', 'added.log'),
                            input_fn=lambda prompt: answer, remux=fake_remux, probe=lambda p, f: {'minutes': minutes},
                            count_errors=lambda p, f: count, say=lambda *a: out.append(' '.join(map(str, a))),
                            free=lambda p: 10 ** 12)
        return n, out

    def test_needs_a_typed_add(self):
        with tempfile.TemporaryDirectory() as d:
            drive, movies, src = self._setup(d)
            n, _ = self._run([(film(path=src), 'add')], movies, answer='yes')
            self.assertEqual(n, 0)
            self.assertEqual(os.listdir(movies), [])

    def test_a_new_film_is_made_into_mp4_copied_and_the_original_kept(self):
        with tempfile.TemporaryDirectory() as d:
            drive, movies, src = self._setup(d)
            n, _ = self._run([(film(path=src), 'add')], movies)
            self.assertEqual(n, 1)
            self.assertTrue(os.path.isfile(os.path.join(movies, 'Alfie (1966)', 'Alfie (1966).mp4')))
            self.assertTrue(os.path.isfile(src))                                    # the drive file is untouched
            self.assertFalse(os.path.exists(os.path.join(drive, '.remux', 'Alfie.mp4')))   # scratch removed
            self.assertIn('add', open(os.path.join(d, 'added.log')).read())

    def test_errors_in_the_new_mp4_stop_the_add(self):
        with tempfile.TemporaryDirectory() as d:
            drive, movies, src = self._setup(d)
            n, _ = self._run([(film(path=src), 'add')], movies, count=3)
            self.assertEqual(n, 0)
            self.assertEqual(os.listdir(movies), [])

    def test_a_cut_short_plex_copy_is_moved_aside_not_deleted(self):
        with tempfile.TemporaryDirectory() as d:
            drive, movies, src = self._setup(d)
            old = os.path.join(movies, 'Alfie (1966)')
            os.makedirs(old)
            open(os.path.join(old, 'Alfie.mkv'), 'wb').write(b'old')
            n, _ = self._run([(film(path=src, in_plex=True, plex_minutes=27, plex_folder='Alfie (1966)'), 'replace')], movies)
            self.assertEqual(n, 1)
            self.assertEqual(sorted(os.listdir(old)), ['Alfie (1966).mp4'])
            self.assertEqual(open(os.path.join(d, 'Movies Replaced', 'Alfie (1966)', 'Alfie.mkv'), 'rb').read(), b'old')

    def test_no_room_in_plex_adds_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            drive, movies, src = self._setup(d)
            n = ext.add_to_plex([(film(path=src), 'add')], movies, 'f', 'p', os.path.join(d, 'l'), input_fn=lambda p: 'ADD',
                                free=lambda p: 1, say=lambda *a: None)
            self.assertEqual(n, 0)


class AddMaxErrors(unittest.TestCase):
    def test_minor_errors_are_added_only_up_to_the_limit(self):
        rows = [film(name='a.ts', path='/d/a.ts', title='A', errors=3), film(name='b.ts', path='/d/b.ts', title='B', errors=9)]
        self.assertEqual(ext.plan_additions(rows)[0], [])
        adds, skipped = ext.plan_additions(rows, max_errors=5)
        self.assertEqual([r['title'] for r, how in adds], ['A'])
        self.assertEqual([r['title'] for r, why in skipped], ['B'])


class NameOverrides(unittest.TestCase):
    def tearDown(self):
        ext.NAME_OVERRIDES[:] = []

    def test_parse_and_longest_match_wins(self):
        ext.NAME_OVERRIDES[:] = ext.parse_names(['Swingers=Swingers (1996)', 'Swingers_20251223=Swingers (1996)', 'Gravity=Gravity (2013)'])
        self.assertEqual(ext.guess_title('Gravity_20251222_202500.ts'), ('Gravity', '2013'))
        self.assertEqual(ext.guess_title('Elf_20251224_033000.ts'), ('Elf', ''))

    def test_bad_form_is_refused(self):
        for bad in ('Gravity', 'Gravity=Gravity', '=Gravity (2013)'):
            with self.assertRaises(ValueError):
                ext.parse_names([bad])
