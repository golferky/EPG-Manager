import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "mac"))

import filler  # noqa: E402
import recording_agent  # noqa: E402


def make_cfg(root):
    return {"local_recordings": str(Path(root) / "rec"), "ffmpeg": "ffmpeg", "epg_url": "http://panel.invalid:826",
            "epg_user": "u", "epg_pass": "p", "plex_tv_path": str(Path(root) / "Plex" / "TV Shows"),
            "server_url": "http://dash.invalid", "plex_mount_marker": "", "auto_identify": False}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class FakeProcess:
    """An FFmpeg that writes its segment and ends after ``run_for`` seconds of fake time (or when stopped)."""
    def __init__(self, clock, target, run_for, rc=0, size=2048):
        self.clock, self.end, self.rc = clock, clock.t + run_for, rc
        self.stopped = False
        Path(target).write_bytes(b"v" * size)

    def poll(self):
        return self.rc if (self.stopped or self.clock.t >= self.end) else None

    def terminate(self):
        self.stopped = True

    def kill(self):
        self.stopped = True

    def wait(self, timeout=None):
        return self.rc


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = make_cfg(self.tmp)
        self.clock = Clock()
        self.info = {"id": 3, "channel": "RAYMOND", "show": "Everybody Loves Raymond", "stream_id": "555",
                     "start_ts": 1000.0, "until_ts": 1000.0 + 3600}

    def _popen(self, durations):
        durations = list(durations)

        def popen(command, **kwargs):
            target = command[-1]
            return FakeProcess(self.clock, target, durations.pop(0) if durations else 10 ** 9)
        return popen

    def test_the_command_has_no_reconnect_options_and_no_stdin(self):
        command = filler.build_capture_command(self.cfg, "555", 600, "/x/y.ts")
        self.assertIn("-nostdin", command)
        self.assertIn("-rw_timeout", command)
        self.assertFalse([c for c in command if "reconnect" in str(c)])
        self.assertEqual(command[-1], "/x/y.ts")

    def test_it_records_until_the_end_of_the_opening(self):
        api = mock.Mock()
        api.filler_status.return_value = {}
        path, seconds, drops = filler.capture(self.cfg, api, self.info, popen=self._popen([]), now=self.clock.now,
                                              sleep=self.clock.sleep, log=lambda *a: None)
        self.assertTrue(Path(path).exists())
        self.assertEqual(drops, 0)
        self.assertAlmostEqual(seconds, 3600, delta=10)

    def test_it_stops_at_once_when_the_dashboard_says_stop(self):
        api = mock.Mock()
        api.filler_status.side_effect = [{"stop": False}, {"stop": True}]
        path, seconds, drops = filler.capture(self.cfg, api, self.info, popen=self._popen([]), now=self.clock.now,
                                              sleep=self.clock.sleep, log=lambda *a: None)
        self.assertLess(seconds, 60)
        self.assertTrue(Path(path).exists())

    def test_a_shrinking_opening_ends_the_capture_early(self):
        api = mock.Mock()
        api.filler_status.return_value = {"until_ts": 1000.0 + 120}
        _path, seconds, _drops = filler.capture(self.cfg, api, self.info, popen=self._popen([]), now=self.clock.now,
                                                sleep=self.clock.sleep, log=lambda *a: None)
        self.assertLess(seconds, 200)

    def test_a_dropped_stream_starts_a_new_segment_and_the_segments_are_joined(self):
        api = mock.Mock()
        api.filler_status.return_value = {}
        path, _seconds, drops = filler.capture(self.cfg, api, self.info, popen=self._popen([300]), now=self.clock.now,
                                               sleep=self.clock.sleep, log=lambda *a: None)
        self.assertEqual(drops, 1)
        self.assertEqual(Path(path).stat().st_size, 4096)     # two segments of 2048 bytes
        self.assertFalse([p for p in Path(path).parent.glob("*seg*")])

    def test_nothing_captured_gives_no_path(self):
        api = mock.Mock()
        api.filler_status.return_value = {}

        def empty(command, **kwargs):
            return FakeProcess(self.clock, command[-1], 100, size=0)
        path, _s, _d = filler.capture(self.cfg, api, self.info, popen=empty, now=self.clock.now, sleep=self.clock.sleep,
                                      log=lambda *a: None)
        self.assertIsNone(path)


class AfterwardsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = make_cfg(self.tmp)

    def test_repair_keeps_the_original_if_the_copy_fails(self):
        original = Path(self.tmp) / "a.ts"
        original.write_bytes(b"x" * 10)
        failed = mock.Mock(returncode=1)
        self.assertEqual(filler.repair(self.cfg, original, run=lambda *a, **k: failed), original)

    def test_the_holding_folder_is_beside_the_tv_library_and_named_for_the_show(self):
        folder = filler.holding_folder(self.cfg, "Everybody Loves Raymond")
        self.assertEqual(folder.name, "Everybody Loves Raymond")
        self.assertEqual(folder.parent.name, "TV Needing Episode Info")

    def test_old_working_captures_are_removed_but_episodes_and_new_files_stay(self):
        folder = filler.captures_dir(self.cfg)
        old, new = folder / "old.ts", folder / "new.clean.ts"
        episode_dir = folder / "episodes" / "Show"
        episode_dir.mkdir(parents=True)
        episode = episode_dir / "Show - 2026-11-22_0808.mp4"
        for path in (old, new, episode):
            path.write_bytes(b"x")
        long_ago = time.time() - 30 * 86400
        os.utime(old, (long_ago, long_ago))
        os.utime(episode, (long_ago, long_ago))
        self.assertEqual(filler.prune_old_captures(self.cfg, 0), 0)
        self.assertTrue(old.exists())
        self.assertEqual(filler.prune_old_captures(self.cfg, 7), 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists() and episode.exists())

    def test_confident_episodes_are_filed_in_plex_and_the_rest_are_held(self):
        self.cfg["auto_file_matches"] = True
        import identify_episodes as ident
        import name_episodes as ne
        episodes = [
            {"season": 2, "number": 5, "name": "The Sculpture", "summary": "Marie unveils a giant marble sculpture of Robert in the living room and everyone pretends to admire it."},
            {"season": 3, "number": 9, "name": "Golf Weekend", "summary": "Ray sneaks away for a golf tournament while Frank hides the car keys in the garage."},
            {"season": 1, "number": 1, "name": "Pilot", "summary": "Ray forgets the anniversary dinner and Debra sulks while his parents argue about lasagna."},
        ]
        speech = {"a": ("so marie brought over the sculpture and it is huge marble robert looks like a giant in the living room "
                        "everyone says it is beautiful and admire it but nobody wants it in the house ") * 6,
                  "b": "okay well see you later bye " * 3}
        folder = Path(self.tmp) / "eps"
        folder.mkdir()
        files = []
        for key in ("a", "b"):
            path = folder / f"Everybody Loves Raymond - 2026-11-22_080{'8' if key == 'a' else '9'}.mp4"
            path.write_bytes(b"x" * 100)
            files.append(path)
        order = iter(["a", "b"])
        Path(self.cfg["plex_tv_path"]).mkdir(parents=True)          # Plex is mounted
        info = {"show": "Everybody Loves Raymond"}
        with mock.patch.object(ne, "load_tmdb", return_value=("1996", episodes)), \
             mock.patch.object(ne, "load_omdb", return_value=("1996", [])), \
             mock.patch.object(ident, "transcribe", side_effect=lambda *a, **k: (speech[next(order)], "model")):
            filed, held, notes = filler.identify_and_file(self.cfg, files, info, log=lambda *a: None)
        self.assertEqual((filed, held), (1, 1))
        plex = Path(self.cfg["plex_tv_path"])
        found = list(plex.rglob("*.mp4"))
        self.assertEqual(len(found), 1)
        self.assertIn("S02E05", found[0].name)
        self.assertEqual(len(list(filler.holding_folder(self.cfg, "Everybody Loves Raymond").glob("*.mp4"))), 1)

    def test_by_default_nothing_is_filed_by_itself_and_the_guesses_are_written_beside_it(self):
        import identify_episodes as ident
        import name_episodes as ne
        episodes = [
            {"season": 2, "number": 5, "name": "The Sculpture", "summary": "Marie unveils a giant marble sculpture of Robert in the living room and everyone pretends to admire it."},
            {"season": 3, "number": 9, "name": "Golf Weekend", "summary": "Ray sneaks away for a golf tournament while Frank hides the car keys in the garage."},
        ]
        speech = ("so marie brought over the sculpture and it is huge marble robert looks like a giant in the living room "
                  "everyone says it is beautiful and admire it but nobody wants it in the house ") * 6
        folder = Path(self.tmp) / "eps"
        folder.mkdir()
        path = folder / "Everybody Loves Raymond - 2026-11-22_0808.mp4"
        path.write_bytes(b"x" * 100)
        Path(self.cfg["plex_tv_path"]).mkdir(parents=True)
        with mock.patch.object(ne, "load_tmdb", return_value=("1996", episodes)), \
             mock.patch.object(ne, "load_omdb", return_value=("1996", [])), \
             mock.patch.object(ident, "transcribe", return_value=(speech, "model")):
            filed, held, _notes = filler.identify_and_file(self.cfg, [path], {"show": "Everybody Loves Raymond"},
                                                            log=lambda *a: None)
        self.assertEqual((filed, held), (0, 1))
        self.assertEqual(list(Path(self.cfg["plex_tv_path"]).rglob("*.mp4")), [])
        note = (filler.holding_folder(self.cfg, "Everybody Loves Raymond") / "Candidates.txt").read_text()
        self.assertIn("2026-11-22_0808.mp4: S02E05 The Sculpture", note)
        kept = filler.holding_folder(self.cfg, "Everybody Loves Raymond") / ".transcripts" / (path.name + ".txt")
        self.assertEqual(kept.read_text(), speech)               # the speech is kept for comparing repeats

    def test_without_the_speech_package_everything_is_held_and_nothing_is_lost(self):
        import identify_episodes as ident
        import name_episodes as ne
        folder = Path(self.tmp) / "eps"
        folder.mkdir()
        path = folder / "Show - 2026-11-22_0808.mp4"
        path.write_bytes(b"x" * 100)
        with mock.patch.object(ne, "load_tmdb", return_value=("1996", [])), \
             mock.patch.object(ne, "load_omdb", return_value=("1996", [])), \
             mock.patch.object(ident, "transcribe", side_effect=SystemExit("install faster-whisper")):
            filed, held, notes = filler.identify_and_file(self.cfg, [path], {"show": "Show"}, log=lambda *a: None)
        self.assertEqual((filed, held), (0, 1))
        self.assertIn("faster-whisper", notes[0])
        self.assertTrue((filler.holding_folder(self.cfg, "Show") / path.name).exists())


class RunCaptureTests(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg(tempfile.mkdtemp())
        self.info = {"id": 4, "show": "S", "channel": "C", "stream_id": "1", "start_ts": 1.0, "until_ts": 2.0}

    def test_a_whole_run_is_reported(self):
        api = mock.Mock()
        path = Path(self.cfg["local_recordings"]) / "x.ts"
        with mock.patch.object(filler, "capture", return_value=(path, 3000, 1)), \
             mock.patch.object(filler, "repair", return_value=path), \
             mock.patch.object(filler, "cut_episodes", return_value=["e1", "e2"]), \
             mock.patch.object(filler, "identify_and_file", return_value=(1, 1, ["note"])):
            report = filler.run_capture(self.cfg, api, self.info, log=lambda *a: None)
        self.assertEqual((report["status"], report["episodes"], report["filed"], report["held"], report["drops"]),
                         ("done", 2, 1, 1, 1))
        api.filler_finish.assert_called_once()

    def test_a_short_capture_is_not_cut(self):
        api = mock.Mock()
        with mock.patch.object(filler, "capture", return_value=(Path("/x.ts"), 600, 0)), \
             mock.patch.object(filler, "cut_episodes") as cut:
            report = filler.run_capture(self.cfg, api, self.info, log=lambda *a: None)
        self.assertEqual(report["status"], "too_short")
        cut.assert_not_called()

    def test_an_error_is_reported_not_raised(self):
        api = mock.Mock()
        with mock.patch.object(filler, "capture", side_effect=RuntimeError("boom")):
            report = filler.run_capture(self.cfg, api, self.info, log=lambda *a: None)
        self.assertEqual(report["status"], "failed")
        self.assertIn("boom", report["note"])
        api.filler_finish.assert_called_once()


class AgentLoopTests(unittest.TestCase):
    def test_no_opening_starts_nothing_and_an_opening_starts_a_worker(self):
        api = mock.Mock()
        api.filler_next.return_value = None
        self.assertIsNone(recording_agent.maybe_start_filler(api, {}))
        api.filler_next.return_value = {"id": 1, "channel": "C", "until_ts": time.time() + 60}
        started = []

        class Thread:
            def __init__(self, target, args, daemon, name):
                self.target, self.args = target, args

            def start(self):
                started.append(self.args)
        worker = recording_agent.maybe_start_filler(api, {"x": 1}, thread_factory=Thread)
        self.assertIsNotNone(worker)
        self.assertEqual(started[0][2]["id"], 1)

    def test_a_dashboard_without_the_feature_is_not_an_error(self):
        api = mock.Mock()
        api.filler_next.side_effect = RuntimeError("HTTP 404")
        self.assertIsNone(recording_agent.maybe_start_filler(api, {}))


if __name__ == "__main__":
    unittest.main()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = make_cfg(self.tmp)
        self.folder = filler.captures_dir(self.cfg)
        self.channels = [{"channel_id": "r", "channel": "EVERYBODY LOVES RAYMOND", "show": "Everybody Loves Raymond",
                          "skip_start": 36.0, "keep_after": 15.5, "max_minutes": 22}]

    def _capture(self, name, megabytes, age_seconds):
        path = self.folder / name
        path.write_bytes(b"x" * int(megabytes * 1e6))
        old = time.time() - age_seconds
        os.utime(path, (old, old))
        return path

    def test_only_settled_unprocessed_raw_captures_are_leftovers(self):
        settled = self._capture("Everybody_Loves_Raymond_1795434240.ts", 1, 3600)
        self._capture("Everybody_Loves_Raymond_1795440000.ts", 1, 30)                    # still being written
        done = self._capture("Everybody_Loves_Raymond_1795430000.ts", 1, 7200)
        Path(str(done) + filler.PROCESSED_SUFFIX).write_text("x")
        self._capture("Everybody_Loves_Raymond_1795434240.clean.ts", 1, 3600)             # a repaired copy
        active = self._capture("Everybody_Loves_Raymond_1795441111.ts", 1, 3600)
        filler.ACTIVE_CAPTURES.add(str(active))
        try:
            found = filler.leftover_captures(self.cfg)
        finally:
            filler.ACTIVE_CAPTURES.discard(str(active))
        self.assertEqual([(p.name, slug, ts) for p, slug, ts in found],
                         [(settled.name, "Everybody_Loves_Raymond", 1795434240)])

    def test_a_cut_off_capture_is_cut_identified_filed_and_marked_handled(self):
        raw = self._capture("Everybody_Loves_Raymond_1795434240.ts", 120, 3600)
        calls = []
        with mock.patch.object(filler, "repair", side_effect=lambda cfg, p, run=None: calls.append("repair") or p), \
             mock.patch.object(filler, "cut_episodes", side_effect=lambda *a, **k: calls.append("cut") or ["e1"]), \
             mock.patch.object(filler, "identify_and_file", return_value=(1, 0, [])) as ident:
            done = filler.recover_leftovers(self.cfg, mock.Mock(), self.channels, log=lambda *a: None)
        self.assertEqual((done, calls), (1, ["repair", "cut"]))
        self.assertEqual(ident.call_args[0][2]["profile"]["skip_start"], 36.0)
        self.assertTrue(Path(str(raw) + filler.PROCESSED_SUFFIX).exists())
        with mock.patch.object(filler, "cut_episodes") as cut:
            self.assertEqual(filler.recover_leftovers(self.cfg, mock.Mock(), self.channels, log=lambda *a: None), 0)
        cut.assert_not_called()                   # not processed twice

    def test_a_recovered_capture_reports_its_result_to_the_dashboard(self):
        raw = self._capture("Everybody_Loves_Raymond_1795434240.ts", 120, 3600)
        api = mock.Mock()
        def ident(cfg, files, info, log=print):
            info["episode_list"] = [{"when": "14:21", "code": "S06E17", "title": "The Skit", "state": "filed"}]
            return (1, 0, ["note"])
        with mock.patch.object(filler, "repair", side_effect=lambda cfg, p, run=None: p), \
             mock.patch.object(filler, "cut_episodes", return_value=["e1"]), \
             mock.patch.object(filler, "identify_and_file", side_effect=ident):
            filler.recover_leftovers(self.cfg, api, self.channels, log=lambda *a: None)
        api.filler_recovered.assert_called_once()
        start, report = api.filler_recovered.call_args[0]
        self.assertEqual(start, 1795434240)
        self.assertEqual((report["status"], report["episodes"], report["filed"], report["held"]), ("done", 1, 1, 0))
        self.assertEqual(report["episode_list"][0]["code"], "S06E17")
        self.assertGreaterEqual(report["seconds"], 0)
        self.assertFalse(Path(str(raw) + filler.REPORT_SUFFIX).exists())      # the dashboard took it

    def test_a_report_the_dashboard_could_not_take_is_kept_and_sent_on_a_later_pass(self):
        raw = self._capture("Everybody_Loves_Raymond_1795434240.ts", 120, 3600)
        api = mock.Mock()
        api.filler_recovered.side_effect = OSError("connection refused")
        with mock.patch.object(filler, "repair", side_effect=lambda cfg, p, run=None: p), \
             mock.patch.object(filler, "cut_episodes", return_value=["e1"]), \
             mock.patch.object(filler, "identify_and_file", return_value=(1, 0, [])):
            self.assertEqual(filler.recover_leftovers(self.cfg, api, self.channels, log=lambda *a: None), 1)
        report_file = Path(str(raw) + filler.REPORT_SUFFIX)
        self.assertTrue(report_file.exists())                                  # kept for later
        api.filler_recovered.side_effect = None
        api.filler_recovered.reset_mock()
        with mock.patch.object(filler, "cut_episodes") as cut:
            filler.recover_leftovers(self.cfg, api, self.channels, log=lambda *a: None)
        cut.assert_not_called()                                                # the capture is not cut again
        api.filler_recovered.assert_called_once()
        self.assertFalse(report_file.exists())

    def test_a_tiny_capture_or_one_for_an_unchosen_channel_is_marked_and_left_alone(self):
        small = self._capture("Everybody_Loves_Raymond_1795434089.ts", 13, 3600)
        other = self._capture("Some_Other_Show_1795434300.ts", 200, 3600)
        with mock.patch.object(filler, "cut_episodes") as cut:
            self.assertEqual(filler.recover_leftovers(self.cfg, mock.Mock(), self.channels, log=lambda *a: None), 0)
        cut.assert_not_called()
        self.assertTrue(small.exists() and other.exists())
        self.assertTrue(Path(str(small) + filler.PROCESSED_SUFFIX).exists())
        self.assertTrue(Path(str(other) + filler.PROCESSED_SUFFIX).exists())

    def test_a_capture_that_ran_to_its_end_marks_itself_handled(self):
        api = mock.Mock()
        raw = self.folder / "Show_1795440000.ts"
        raw.write_bytes(b"x" * 10)
        info = {"id": 4, "show": "S", "channel": "C", "stream_id": "1", "start_ts": 1795440000.0, "until_ts": 2.0}
        with mock.patch.object(filler, "capture", return_value=(raw, 3000, 0)), \
             mock.patch.object(filler, "repair", return_value=Path(str(raw)[:-3] + ".clean.ts")), \
             mock.patch.object(filler, "cut_episodes", return_value=[]):
            filler.run_capture(self.cfg, api, info, log=lambda *a: None)
        self.assertTrue(Path(str(raw) + filler.PROCESSED_SUFFIX).exists())


class FilmCaptureTests(unittest.TestCase):
    """A film channel: films are named from the provider's timeline and filed in Movies only when certainly complete."""

    def setUp(self):
        self.temp = tempfile.mkdtemp()
        self.cfg = make_cfg(self.temp)
        self.cfg["plex_path"] = str(Path(self.temp) / "Plex" / "Movies")
        Path(self.cfg["plex_path"]).mkdir(parents=True)
        self.info = {"start_ts": 1000.0, "film": True}
        self.lines = []

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp, ignore_errors=True)

    def _cut(self, name="Heat.mp4"):
        path = Path(self.temp) / "cuts" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"film" * 100)
        return path

    def _timeline(self, title, start, end):
        return [(1000.0 + t, title) for t in range(int(start), int(end), 60)]

    def _file(self, span, timeline, found):
        return filler.file_films(self.cfg, [span], self.info, timeline, lookup=lambda t: found, log=self.lines.append)

    def test_title_needs_agreeing_lookups_through_the_middle(self):
        line = self._timeline("Heat", 0, 8000)
        self.assertEqual(filler.film_title(line, 1000.0, 0, 8000), "Heat")
        self.assertIsNone(filler.film_title(line[:2], 1000.0, 0, 8000))              # too few lookups
        mixed = self._timeline("Heat", 0, 4000) + self._timeline("Top Gun", 4000, 8000)
        self.assertIsNone(filler.film_title(mixed, 1000.0, 0, 8000))                  # two films in the middle
        edge = self._timeline("Other Film", 0, 1000) + self._timeline("Heat", 1000, 8000)
        self.assertEqual(filler.film_title(edge, 1000.0, 0, 8000), "Heat")            # the handover at the edge is ignored

    def test_complete_film_is_filed_in_movies_and_the_cut_removed(self):
        cut = self._cut()
        filed, held, _ = self._file((cut, 0, 170 * 60), self._timeline("Heat", 0, 170 * 60), ("Heat", "1995", 170))
        self.assertEqual((filed, held), (1, 0))
        self.assertTrue((Path(self.cfg["plex_path"]) / "Heat (1995)" / "Heat.mp4").exists())
        self.assertFalse(cut.exists())

    def test_partial_film_is_never_filed(self):
        cut = self._cut()
        filed, held, _ = self._file((cut, 0, 100 * 60), self._timeline("Heat", 0, 100 * 60), ("Heat", "1995", 170))
        self.assertEqual((filed, held), (0, 1))
        self.assertFalse(list(Path(self.cfg["plex_path"]).rglob("*.mp4")))
        review = filler.film_review_folder(self.cfg, "Heat (1995)")
        self.assertTrue((review / "Heat.mp4").exists())
        self.assertIn("partial", (review / "Notes.txt").read_text())

    def test_unknown_runtime_year_or_title_is_held(self):
        for found, timeline in ((("Heat", "1995", 0), self._timeline("Heat", 0, 9000)), (None, self._timeline("Heat", 0, 9000)),
                                ("x", [])):
            cut = self._cut("Film %s.mp4" % time.time())
            filed, held, _ = self._file((cut, 0, 9000), timeline, found if found != "x" else ("Heat", "1995", 150))
            self.assertEqual((filed, held), (0, 1))
        self.assertFalse(list(Path(self.cfg["plex_path"]).rglob("*.mp4")))

    def test_film_already_in_plex_is_not_overwritten(self):
        existing = Path(self.cfg["plex_path"]) / "Heat (1995)" / "Heat.mp4"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"original")
        cut = self._cut()
        filed, held, _ = self._file((cut, 0, 170 * 60), self._timeline("Heat", 0, 170 * 60), ("Heat", "1995", 170))
        self.assertEqual((filed, held), (0, 1))
        self.assertEqual(existing.read_bytes(), b"original")

    def test_completeness_window(self):
        self.assertTrue(filler.film_is_complete(170, 170))
        self.assertTrue(filler.film_is_complete(190, 170))          # commercials inside
        self.assertFalse(filler.film_is_complete(150, 170))
        self.assertFalse(filler.film_is_complete(170, 0))
        self.assertFalse(filler.film_is_complete(400, 170))

    def test_timeline_polls_once_a_minute_and_saves(self):
        clock = Clock()
        path = Path(self.temp) / "cap.ts.titles.json"
        line = filler.TitleTimeline(self.cfg, {"stream_id": "5"}, str(path), clock.now)
        with mock.patch.object(recording_agent, "fetch_now_playing", return_value={"title": "Heat"}) as fetch:
            line.poll(); line.poll()
            clock.t += 61
            line.poll()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(filler.load_titles(str(path)[:-len(filler.TITLES_SUFFIX)])), 2)


class NameHeldEpisodesTests(unittest.TestCase):
    def test_runs_the_batch_naming_and_reports_what_it_filed(self):
        import identify_all
        result = {"code": 0, "asked": 3, "filed": 2, "already": 1, "review": 1, "error": ""}
        lines = []
        with mock.patch.object(identify_all, "run", return_value=result) as run:
            filed, notes, _o = filler.name_held_episodes({"server_url": "http://x", "needs_episode_path": "/h"}, "Show", True,
                                                     log=lines.append)
        self.assertEqual((filed, notes), (2, []))
        self.assertTrue(run.call_args.kwargs["apply_it"])
        self.assertTrue(any("filed 2" in line for line in lines))

    def test_a_usage_limit_leaves_things_held_and_says_so(self):
        import identify_all
        result = {"code": 0, "asked": 0, "filed": 0, "already": 0, "review": 5, "error": "claude stopped with code 1: limit"}
        with mock.patch.object(identify_all, "run", return_value=result):
            filed, notes, _o = filler.name_held_episodes({"server_url": "http://x"}, "Show", True, log=lambda *a: None)
        self.assertEqual(filed, 0)
        self.assertIn("stopped", notes[0])

    def test_nothing_runs_when_plex_is_not_mounted_or_it_crashes(self):
        import identify_all
        self.assertEqual(filler.name_held_episodes({}, "Show", False)[0], 0)
        with mock.patch.object(identify_all, "run", side_effect=RuntimeError("boom")):
            filed, notes, _o = filler.name_held_episodes({"server_url": "http://x"}, "Show", True, log=lambda *a: None)
        self.assertEqual(filed, 0)
        self.assertIn("boom", notes[0])


class EpisodeListTests(unittest.TestCase):
    def test_each_video_of_the_capture_gets_its_state(self):
        files = [Path("/x/Show - 2026-12-02_0733.mp4"), Path("/x/Show - 2026-12-02_0755.mp4"), Path("/x/Show - 2026-12-02_0816.mp4")]
        final = {files[2].name: "Show - 2026-12-02_0816 (2).mp4"}
        outcomes = {files[0].name: {"state": "filed", "code": "S03E05", "title": "The Visit"},
                    "Show - 2026-12-02_0816 (2).mp4": {"state": "held", "code": "S04E01", "title": ""}}
        listed = filler.episode_list(files, final, outcomes)
        self.assertEqual([e["when"] for e in listed], ["07:33", "07:55", "08:16"])
        self.assertEqual((listed[0]["state"], listed[0]["code"], listed[0]["title"]), ("filed", "S03E05", "The Visit"))
        self.assertEqual((listed[1]["state"], listed[1]["code"]), ("held", ""))      # nothing known about it
        self.assertEqual(listed[2]["code"], "S04E01")                                # found by its renamed holding file


class FillerMayAskTests(unittest.TestCase):
    """An Eaglecast recording must not keep a 24/7 capture off the free PrimeStreams connection."""

    def test_asks_while_one_recording_runs_when_a_slot_is_free(self):
        self.assertTrue(recording_agent.filler_may_ask({"rec1": object()}, 2))

    def test_asks_when_idle(self):
        self.assertTrue(recording_agent.filler_may_ask({}, 2))

    def test_does_not_ask_when_every_recording_slot_is_taken(self):
        self.assertFalse(recording_agent.filler_may_ask({"a": object(), "b": object()}, 2))
