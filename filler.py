"""Fill an idle PrimeStreams connection with a 24/7 channel, then turn the capture into episodes.

The dashboard decides when there is an opening (no recording due soon, nobody watching) and which channel to capture;
the recorder runs it here.  A capture is always the lowest priority: it ends early the moment the dashboard says so
(a recording or a viewer needs the connection).  Afterwards the capture is repaired, cut into episodes, each episode
is identified from what is said in it, and the confident ones are filed in Plex.  An episode that cannot be
identified goes to the holding folder, never into Plex.  Nothing here ever deletes an episode.
"""
import json
import os
import re
import urllib.parse
import urllib.request
import shutil
import subprocess
import sys
import time
from pathlib import Path

import recording_agent

CAPTURE_DIRNAME = '247 captures'
ACTIVE_CAPTURES = set()         # capture files being written right now by this recorder
STATUS_POLL_SECONDS = 5
STALL_TIMEOUT_MICROSECONDS = str(120 * 1000000)
DROP_PAUSE_SECONDS = 15
MAX_EMPTY_IN_A_ROW = 5
TERMINATE_WAIT_SECONDS = 10
MIN_CAPTURE_SECONDS = 20 * 60           # shorter than this is not worth cutting
VIDEO_TYPES = ('.mp4', '.mkv', '.m4v')
CHAIN_GAP_SECONDS = 22.0
START_GAP_SECONDS = 10.0     # a gap this long between blacks ends the break when finding where an episode starts


def captures_dir(cfg):
    problem = recording_agent.recordings_folder_problem(cfg)
    if problem:
        raise RuntimeError(problem)
    path = Path(os.path.expanduser(cfg['local_recordings'])) / CAPTURE_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _tools_on_path():
    """The mac/ tools (split, identify) live beside this file; they are imported only when needed."""
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'mac')
    if folder not in sys.path:
        sys.path.insert(0, folder)


def build_capture_command(cfg, stream_id, seconds, target):
    """FFmpeg for one segment.  No reconnect options: on a 24/7 feed a reconnect makes the provider restart a minute early."""
    url = recording_agent.stream_url(cfg, stream_id, 'primestreams', 'ts')
    return [cfg.get('ffmpeg', 'ffmpeg'), '-nostdin', '-hide_banner', '-loglevel', 'warning', '-y',
            '-rw_timeout', STALL_TIMEOUT_MICROSECONDS, '-i', url, '-t', str(int(max(1, seconds))),
            '-c', 'copy', '-f', 'mpegts', str(target)]


def _stop_process(process):
    process.terminate()
    try:
        process.wait(timeout=TERMINATE_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def capture(cfg, api, info, popen=subprocess.Popen, now=time.time, sleep=time.sleep, log=print):
    """Record the channel until ``info['until_ts']`` or until the dashboard says stop.

    Returns (path of the joined capture or None, seconds captured, number of drops).  A dropped stream is started
    again after a short pause, as a new segment; the segments are joined at the end.
    """
    folder = captures_dir(cfg)
    stem = folder / ('%s_%d' % (re.sub(r'[^A-Za-z0-9]+', '_', info.get('show') or info.get('channel') or 'channel').strip('_'),
                                int(info['start_ts'])))
    joined = Path(str(stem) + '.ts')
    ACTIVE_CAPTURES.add(str(joined))
    until = float(info['until_ts'])
    segments, drops, empty, attempt, began, stopped = [], 0, 0, 0, now(), False
    timeline = TitleTimeline(cfg, info, str(joined) + TITLES_SUFFIX, now) if info.get('film') else None
    while until - now() > 30 and not stopped:
        segment = recording_agent.segment_path(str(joined), attempt)
        command = build_capture_command(cfg, info['stream_id'], until - now(), segment)
        with open(str(joined) + '.log', 'a', encoding='utf-8') as errors:
            process = popen(command, stdout=subprocess.DEVNULL, stderr=errors, stdin=subprocess.DEVNULL)
            last_poll = now()
            while process.poll() is None:
                sleep(1)
                if now() >= until:
                    _stop_process(process)
                    stopped = True
                    break
                if timeline:
                    timeline.poll()
                if now() - last_poll >= STATUS_POLL_SECONDS:
                    last_poll = now()
                    try:
                        status = api.filler_status(info['id'], sum(
                            os.path.getsize(part) for part in segments + [segment] if os.path.exists(part)))
                    except Exception:
                        status = {}
                    if status.get('until_ts'):
                        until = min(until, float(status['until_ts']))
                    if status.get('stop'):
                        log('[filler] the dashboard asked it to stop')
                        _stop_process(process)
                        stopped = True
                        break
        segments.append(segment)
        size = os.path.getsize(segment) if os.path.exists(segment) else 0
        empty = empty + 1 if size == 0 else 0
        if stopped or until - now() <= 30 or empty >= MAX_EMPTY_IN_A_ROW:
            break
        drops += 1
        log('[filler] the stream stopped early (drop %d); starting again in %d s' % (drops, DROP_PAUSE_SECONDS))
        sleep(DROP_PAUSE_SECONDS)
        attempt += 1
    ACTIVE_CAPTURES.discard(str(joined))
    seconds = now() - began
    existing = [Path(s) for s in segments if os.path.exists(s) and os.path.getsize(s) > 0]
    for empty_segment in segments:
        if Path(empty_segment) not in existing and os.path.exists(empty_segment):
            os.remove(empty_segment)
    if not existing:
        return None, seconds, drops
    # The first segment is the final file itself: later segments are appended to it.
    first, rest = existing[0], existing[1:]
    if first != joined:
        os.replace(first, joined)
    if rest:
        with open(joined, 'ab') as out:
            for part in rest:
                with open(part, 'rb') as source:
                    shutil.copyfileobj(source, out)
                os.remove(part)
    return joined, seconds, drops


def repair(cfg, path, run=subprocess.run):
    """Copy the capture into a file with a continuous clock (a joined capture has a break at each drop).  Returns the new path."""
    clean = Path(str(path)[:-3] + '.clean.ts')
    result = run([cfg.get('ffmpeg', 'ffmpeg'), '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(path),
                  '-c', 'copy', str(clean)], stdin=subprocess.DEVNULL)
    if result.returncode != 0 or not clean.exists() or clean.stat().st_size == 0:
        return path
    return clean


TITLES_SUFFIX = '.titles.json'
TITLE_POLL_SECONDS = 60
FILM_MIN_AGREEING_POLLS = 3         # lookups, inside the middle of a cut, that must all name the same film
FILM_MIN_RUNTIME_SHARE = 0.9        # a cut shorter than this share of the film's running time is not the whole film
FILM_MAX_RUNTIME_SHARE = 1.4        # longer than this (plus ten minutes) is two films or a missed break
FILM_FOLDER = 'Films Needing Review'


class TitleTimeline:
    """What the provider's own guide says is on the channel, asked once a minute while a film capture runs.

    The list ``[[time, title], ...]`` is kept beside the capture (``<capture>.titles.json``) so a film can be named
    after the capture has ended.  A failed lookup just leaves a gap; it never stops the capture.
    """

    def __init__(self, cfg, info, path, now=time.time):
        self.cfg, self.info, self.path, self.now = cfg, info, path, now
        self.entries, self.next_at = [], 0.0

    def poll(self):
        if self.now() < self.next_at:
            return
        self.next_at = self.now() + TITLE_POLL_SECONDS
        try:
            playing = recording_agent.fetch_now_playing(self.cfg, 'primestreams', self.info.get('stream_id'), self.now(), timeout=4)
        except Exception:
            playing = None
        if playing and playing.get('title'):
            self.entries.append([self.now(), playing['title']])
            try:
                Path(self.path).write_text(json.dumps(self.entries), encoding='utf-8')
            except OSError:
                pass


def load_titles(capture_path):
    """The saved title timeline of a capture (the raw capture's path or the repaired one's), or []."""
    base = str(capture_path).replace('.clean.ts', '.ts')
    try:
        data = json.loads(Path(base + TITLES_SUFFIX).read_text(encoding='utf-8'))
        return [(float(t), str(name)) for t, name in data]
    except (OSError, ValueError, TypeError):
        return []


def film_title(timeline, capture_start, cut_start, cut_end):
    """The film a cut is, from what the provider said was on during its middle; None when that is not clear.

    Only lookups inside the middle 60% of the cut count (the edges are where one film hands over to the next), at least
    ``FILM_MIN_AGREEING_POLLS`` of them, and no two may clearly disagree.  The capture clock and the file clock drift by
    a few seconds per dropped stream, which does not matter on a film that is over an hour long.
    """
    length = cut_end - cut_start
    low, high = capture_start + cut_start + 0.2 * length, capture_start + cut_start + 0.8 * length
    names = [name for when, name in timeline if low <= when <= high]
    if len(names) < FILM_MIN_AGREEING_POLLS:
        return None
    first = names[0]
    if any(recording_agent.titles_clearly_differ(first, other) for other in names[1:]):
        return None
    return max(set(names), key=names.count)


def lookup_film(cfg, title):
    """(clean title, year, running minutes) of a film from the dashboard's IMDb/OMDb search, or None when not certain.

    A title the search lists with more than one year, none given in the guide's title, is not certain.
    """
    base, hint = recording_agent.split_title_year(title)
    url = cfg['server_url'].rstrip('/') + '/epg-web/api/wanted/movie-matches?type=movie&q=' + urllib.parse.quote(title)
    try:
        request = urllib.request.Request(url, headers={'User-Agent': 'epg-manager-filler'})
        with urllib.request.urlopen(request, timeout=30) as reply:
            matches = json.loads(reply.read().decode('utf-8')).get('matches') or []
    except Exception:
        return None
    key = recording_agent._title_key(base)
    same = [m for m in matches if recording_agent._title_key(recording_agent.split_title_year(m.get('title', ''))[0]) == key]
    if hint:
        same = [m for m in same if str(m.get('year', ''))[:4] == hint] or same
    years = {str(m.get('year', ''))[:4] for m in same}
    if not same or len(years) != 1:
        return None
    best = same[0]
    found = re.search(r'(\d+)', str(best.get('runtime') or ''))
    return best.get('title') or base, str(best.get('year', ''))[:4], int(found.group(1)) if found else 0


def film_is_complete(minutes, runtime):
    """True only when the cut's length matches the film's running time (a film is never filed on a guess)."""
    if not runtime:
        return False
    return FILM_MIN_RUNTIME_SHARE * runtime <= minutes <= FILM_MAX_RUNTIME_SHARE * runtime + 10


def film_review_folder(cfg, name):
    base = str(cfg.get('films_review_path', '') or '')
    if not base:
        base = os.path.join(os.path.dirname(str(cfg.get('plex_path', '/Volumes/Plex/Movies')).rstrip('/')), FILM_FOLDER)
    return Path(base) / recording_agent.safe_filename(name or 'Unidentified')


def file_films(cfg, spans, info, timeline, lookup=None, log=print):
    """File each cut film in Plex's Movies when it is certainly complete, otherwise hold it.  Returns (filed, held, notes).

    A film is filed only when it was named by the provider's guide throughout its middle, found by title and year, is the
    right length for its running time, is not already in Plex and Plex is mounted.  Anything else goes to
    ``Films Needing Review/<title>/`` with a note saying why.  A partial film never goes into Plex.
    """
    lookup = lookup or (lambda title: lookup_film(cfg, title))
    plex_root = cfg.get('plex_path', '/Volumes/Plex/Movies')
    plex_ready = recording_agent.plex_mount_available(Path(plex_root), cfg.get('plex_mount_marker', ''))
    filed, held, notes = 0, 0, []

    def hold(path, folder_name, why):
        folder = film_review_folder(cfg, folder_name)
        dest = _move(path, folder / Path(path).name)
        try:
            with open(folder / 'Notes.txt', 'a', encoding='utf-8') as handle:
                handle.write('%s: %s\n' % (Path(dest).name, why))
        except OSError:
            pass
        log('[filler] held %s: %s' % (Path(path).name, why))
        return 1

    for path, start, end in spans:
        minutes = (end - start) / 60.0
        title = film_title(timeline, float(info['start_ts']), start, end)
        if not title:
            held += hold(path, 'Unidentified', 'the provider guide did not name one film throughout (%.0f min)' % minutes)
            continue
        found = lookup(title)
        if not found:
            held += hold(path, title, 'could not find its year and running time for "%s" (%.0f min)' % (title, minutes))
            continue
        name, year, runtime = found
        label = '%s (%s)' % (name, year)
        if not film_is_complete(minutes, runtime):
            held += hold(path, label, 'cut is %.0f min but the film runs %s min: not filed in case it is partial'
                         % (minutes, runtime or 'an unknown number of'))
            continue
        if not plex_ready:
            held += hold(path, label, 'Plex is not mounted')
            continue
        if recording_agent.find_movie_candidates(cfg, plex_root, label, year):
            held += hold(path, label, 'already in Plex or the private folder; nothing was overwritten')
            continue
        try:
            dest = recording_agent.verified_transfer(path, plex_root, label, None, None, year)
        except Exception as exc:
            held += hold(path, label, 'the copy to Plex failed (%s)' % exc)
            continue
        try:
            Path(path).unlink()          # the verified copy is in Plex; this was only our own cut
        except OSError:
            pass
        filed += 1
        log('[filler] filed %s' % dest)
    return filed, held, notes


def holding_folder(cfg, show):
    """Where an episode that could not be identified waits: the holding folder, in a folder for the show."""
    tv_root = cfg.get('plex_tv_path', '/Volumes/Plex/TV Shows')
    base = str(cfg.get('needs_episode_path', '') or '')
    if not base:
        base = os.path.join(os.path.dirname(tv_root.rstrip('/')), 'TV Needing Episode Info')
    return Path(base) / recording_agent.safe_filename(show)


def _unique(path):
    path = Path(path)
    if not path.exists():
        return path
    number = 2
    while True:
        candidate = path.with_name('%s (%d)%s' % (path.stem, number, path.suffix))
        if not candidate.exists():
            return candidate
        number += 1


def _move(source, destination):
    destination = _unique(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(destination))
    return destination


def cut_episodes(cfg, clean_path, info, log=print, spans=None):
    """Cut the capture into its complete episodes.  Returns [(file, label)] of what was cut."""
    _tools_on_path()
    import split_247 as split
    profile = info.get('profile') or {}
    show = info.get('show') or 'Episode'
    blacks, read_length = split.find_blacks(str(clean_path))
    total = max(read_length, 0.0) or split.probe_duration(str(clean_path))
    episodes, skipped = split.episodes_from_blacks(
        blacks, total, float(profile.get('min_black', 4.0)),
        float(profile.get('min_minutes', 15.0)) * 60, float(profile.get('max_minutes', 45.0)) * 60)
    for start, end, why in skipped:
        log('[filler] skipped %s to %s: %s' % (split.clock(start), split.clock(end), why))
    skip_start = float(profile.get('skip_start', 0.0))
    # A channel that needs a lead-in skipped finds each episode's start by the run of blacks after its marker (any break
    # layout); the fixed skip is the fallback.
    chain_gap = float(profile.get('chain_gap', CHAIN_GAP_SECONDS if skip_start else 0.0))
    start_gap = float(profile.get('start_gap', START_GAP_SECONDS))
    cuts = split.trim_episodes(episodes, skip_start, float(profile.get('keep_after', 0.0)), blacks, chain_gap, start_gap)
    began = float(info['start_ts'])
    out_dir = Path(clean_path).parent / 'episodes' / recording_agent.safe_filename(show)
    out_dir.mkdir(parents=True, exist_ok=True)
    made = []
    for cut_start, cut_end in cuts:
        length = cut_end - cut_start
        target = _unique(out_dir / split.episode_filename(show, began, cut_start))
        result = subprocess.run([cfg.get('ffmpeg', 'ffmpeg'), '-nostdin', '-loglevel', 'error', '-i', str(clean_path),
                                 '-ss', '%.2f' % cut_start, '-t', '%.2f' % length, '-c:v', 'copy', '-c:a', 'aac',
                                 str(target)], stdin=subprocess.DEVNULL)
        if result.returncode == 0 and split.cut_is_good(str(target), length):
            made.append(target)
            if spans is not None:
                spans.append((target, cut_start, cut_end))
        else:
            log('[filler] a cut did not come out right; removing the unfinished file')
            try:
                target.unlink()
            except OSError:
                pass
    return made


def _write_candidates(cfg, show, name, row, count=3):
    """Note an episode's closest guesses in the holding folder, so it can be confirmed by eye and filed by hand."""
    try:
        guesses = []
        for score, episode in (row.get('ranked') or [])[:count]:
            guesses.append('S%02dE%02d %s (%.2f)' % (int(episode['season']), int(episode['number']),
                                                    episode.get('name', ''), score))
        folder = holding_folder(cfg, show)
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / 'Candidates.txt', 'a', encoding='utf-8') as handle:
            handle.write('%s: %s\n' % (name, '; '.join(guesses) if guesses else 'no guess'))
    except Exception:
        pass


def _keep_transcript(cfg, show, name, text):
    """Save what was said in an episode beside the held episodes (``.transcripts``, the same place the identify tool
    uses), so repeats can be found by comparing speech and later guesses can use it."""
    try:
        store = holding_folder(cfg, show) / '.transcripts'
        store.mkdir(parents=True, exist_ok=True)
        (store / (name + '.txt')).write_text(text, encoding='utf-8')
    except Exception:
        pass


def identify_and_file(cfg, files, info, log=print):
    """Listen to each episode, file the confident ones in Plex, hold the rest.  Returns (filed, held, notes)."""
    _tools_on_path()
    show = info.get('show') or ''
    filed, held, notes = 0, 0, []
    tv_root = cfg.get('plex_tv_path', '/Volumes/Plex/TV Shows')
    plex_ready = recording_agent.plex_mount_available(Path(tv_root), cfg.get('plex_mount_marker', ''))
    # Matching a plot to speech is a guess that was wrong on Nov 23 with scores of 1.00, so by default nothing is filed
    # by itself: every episode is held with its closest guesses written beside it (``Candidates.txt``).
    auto_file = bool(cfg.get('auto_file_matches', False))
    rows, year = [], ''
    try:
        import identify_episodes as ident
        import name_episodes as ne
        from episode_match import merge_episodes
        year, tmdb_eps = ne.load_tmdb(cfg['server_url'], show)
        try:
            _y, omdb_eps = ne.load_omdb(cfg['server_url'], show, max_minutes=10)
        except Exception as exc:
            notes.append(f'OMDb plots unavailable ({exc})')
            omdb_eps = []
        episodes = merge_episodes(tmdb_eps, omdb_eps)
        names = [Path(f).name for f in files]
        transcripts, model = {}, None
        for path in files:
            text, model = ident.transcribe(str(path), cfg.get('whisper_model', 'small.en'), model)
            transcripts[Path(path).name] = text
            _keep_transcript(cfg, show, Path(path).name, text)
        # Transcripts kept from earlier captures show which words every episode of the show says.
        background = ident.saved_transcripts([str(holding_folder(cfg, show))])
        rows = ident.plan(names, transcripts, episodes, background=background)
    except SystemExit as exc:               # the speech package could not be imported
        import sys as _sys
        notes.append('%s [python: %s]' % (exc, _sys.executable))
    except Exception as exc:
        notes.append(f'could not identify: {exc}')
    by_name = {r['name']: r for r in rows}
    final_names = {}                         # the name each of this capture's videos ended up with in the holding folder
    direct = {}                              # videos filed right here (auto_file_matches), by their own name
    for path in files:
        row = by_name.get(Path(path).name)
        episode = row['episode'] if row and row['status'] == 'ok' else None
        if row and not (episode and plex_ready and auto_file):
            _write_candidates(cfg, show, Path(path).name, row)
        if episode and plex_ready and auto_file:
            show_dir = recording_agent.resolve_show_dir(tv_root, show, year)
            dest = Path(show_dir) / ('Season %02d' % int(episode['season'])) / ne.target_name(show, episode)
            if dest.exists():
                _move(path, holding_folder(cfg, show) / 'Already in Plex' / Path(path).name)
                direct[Path(path).name] = {'state': 'already', 'code': 'S%02dE%02d' % (int(episode['season']), int(episode['number'])),
                                           'title': episode.get('name') or ''}
                held += 1
                log('[filler] %s is already in Plex; kept in the holding folder' % ne.target_name(show, episode))
            else:
                _move(path, dest)
                direct[Path(path).name] = {'state': 'filed', 'code': 'S%02dE%02d' % (int(episode['season']), int(episode['number'])),
                                           'title': episode.get('name') or ''}
                filed += 1
                log('[filler] filed %s' % dest)
        else:
            final_names[Path(path).name] = _move(path, holding_folder(cfg, show) / Path(path).name).name
            held += 1
    outcomes = {}
    if files and show and cfg.get('auto_identify', True):
        auto_filed, auto_notes, outcomes = name_held_episodes(cfg, show, plex_ready, log)
        filed += auto_filed
        held = max(0, held - auto_filed)
        notes.extend(auto_notes)
    outcomes = dict(outcomes, **direct)
    info['episode_list'] = episode_list(files, final_names, outcomes)
    already = sum(1 for e in info['episode_list'] if e['state'] in ('already', 'repeat'))
    held = sum(1 for e in info['episode_list'] if e['state'] == 'held')      # only what needs a look, not copies Plex already has
    if already:
        notes.append('%d already in Plex' % already)
    return filed, held, notes


def episode_list(files, final_names, outcomes):
    """One short entry per video this capture cut: what it is and where it is now, for the dashboard's capture list.

    [{'when': '0733', 'code': 'S03E05', 'title': 'The Visit', 'state': 'filed' | 'already' | 'repeat' | 'held'}].
    """
    listed = []
    for path in files:
        name = Path(path).name
        outcome = outcomes.get(final_names.get(name, name)) or {}
        stamp = re.search(r'(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})', name)
        listed.append({'when': ('%s:%s' % (stamp.group(2), stamp.group(3))) if stamp else name[-12:],
                       'code': outcome.get('code', ''), 'title': outcome.get('title', ''),
                       'state': outcome.get('state', 'held')})
    return listed


def name_held_episodes(cfg, show, plex_ready, log=print):
    """Ask Claude which episode every held video of the show is and file the sure ones (``mac/identify_all.py``).

    Runs after each capture, so nothing is left to do by hand.  It also takes in videos held from earlier captures that
    were not answered yet (a usage limit, no connection).  Never raises: when Claude cannot be reached the videos simply
    stay held and the next capture tries again.  ``auto_identify: false`` in recording_agent.json switches it off.
    Returns (episodes filed, notes, {video name: outcome}).
    """
    if not plex_ready:
        return 0, ['automatic naming skipped: Plex is not mounted'], {}
    _tools_on_path()
    try:
        import identify_all
        result = identify_all.run(show, str(holding_folder(cfg, show)), cfg, cfg['server_url'], apply_it=True,
                                  say=lambda text: log('[filler] ' + text) if text.startswith(('filed', 'ALREADY', 'SKIPPED', '   ', 'deleted', 'KEPT')) else None,
                                  prune_days=int(cfg.get('duplicate_keep_days', 7) or 0))
    except Exception as exc:
        return 0, [f'automatic naming failed: {exc}'], {}
    log('[filler] automatic naming: asked %d, filed %d, already in Plex %d, %d left to check'
        % (result['asked'], result['filed'], result['already'], result['review']))
    notes = []
    if result['error']:
        notes.append('automatic naming stopped: ' + result['error'])
    if result.get('deleted'):
        log('[filler] deleted %d duplicate video(s) older than %s days (their Plex copies are there)' % (result['deleted'], cfg.get('duplicate_keep_days', 7)))
    if result.get('kept_larger'):
        notes.append('%d duplicate(s) kept: bigger than the Plex copy' % len(result['kept_larger']))
    return result['filed'], notes, result.get('outcomes') or {}


def prune_old_captures(cfg, keep_days, now=time.time):
    """Remove working captures (the raw and repaired files) older than ``keep_days``; 0 keeps them all.  Episodes are never touched."""
    if not keep_days:
        return 0
    removed = 0
    cutoff = now() - float(keep_days) * 86400
    for path in captures_dir(cfg).glob('*.ts*'):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            pass
    return removed


PROCESSED_SUFFIX = '.processed'
REPORT_SUFFIX = '.report.json'                 # a recovered capture's result, kept until the dashboard has it
SETTLE_SECONDS = 600            # a capture file not written to for this long is finished (or was cut off)
RECOVER_MIN_BYTES = 90 * 1000 * 1000       # about 20 minutes of a 24/7 channel


def _slug(text):
    return re.sub(r'[^A-Za-z0-9]+', '_', text or '').strip('_')


def leftover_captures(cfg, now=time.time):
    """Raw captures nobody processed: (path, slug, start_ts).  A capture counts once it has not been written to for
    ``SETTLE_SECONDS``, which covers a recorder restart that cut one off.  Repaired copies (``.clean.ts``) and ones
    already handled (marked ``.processed``) are skipped."""
    found = []
    for path in sorted(captures_dir(cfg).glob('*.ts')):
        if path.name.endswith('.clean.ts') or Path(str(path) + PROCESSED_SUFFIX).exists() or str(path) in ACTIVE_CAPTURES:
            continue
        try:
            if now() - path.stat().st_mtime < SETTLE_SECONDS:
                continue
        except OSError:
            continue
        match = re.fullmatch(r'(.+)_(\d{9,11})\.ts', path.name)
        if match:
            found.append((path, match.group(1), int(match.group(2))))
    return found


def send_recovery_reports(cfg, api, log=print):
    """Hand the dashboard the result of every recovered capture it has not yet been told about.  A report is removed once
    the dashboard has taken it; if the dashboard is unreachable it stays and goes again on the next pass."""
    sent = 0
    for report_file in sorted(captures_dir(cfg).glob('*' + REPORT_SUFFIX)):
        try:
            data = json.loads(report_file.read_text())
            start_ts, report = data['start_ts'], data['report']
        except (OSError, ValueError, KeyError, TypeError):
            try:
                report_file.unlink()                    # unreadable: nothing to send, and it must not block the rest
            except OSError:
                pass
            continue
        try:
            api.filler_recovered(start_ts, report)
        except Exception as exc:                        # the dashboard is not reachable: keep the file, try again later
            log('[filler] could not report the recovered capture to the dashboard yet: %s' % exc)
            break
        try:
            report_file.unlink()
        except OSError:
            pass
        sent += 1
    return sent


def recover_leftovers(cfg, api, channels, log=print, now=time.time):
    """Process captures a restart cut off: repair, cut, identify and file them like a finished capture.

    ``channels`` is the dashboard's chosen-channel list (each with its show and cut settings); a capture is matched to
    its channel by the show name in its file name.  A capture that is too small, or that matches no chosen channel,
    is marked handled and left where it is.  Returns how many were processed.
    """
    by_slug = {_slug(c.get('show') or c.get('channel')): c for c in channels}
    done = 0
    for path, slug, started in leftover_captures(cfg, now):
        marker = Path(str(path) + PROCESSED_SUFFIX)
        entry = by_slug.get(slug)
        try:
            size = path.stat().st_size
            written_until = path.stat().st_mtime        # the last write: when the capture really stopped
        except OSError:
            continue
        if entry is None or size < RECOVER_MIN_BYTES:
            marker.write_text('skipped: ' + ('no matching channel' if entry is None else 'too small'))
            continue
        profile = {k: entry.get(k) for k in ('skip_start', 'keep_after', 'min_minutes', 'max_minutes') if entry.get(k) is not None}
        info = {'show': entry.get('show', ''), 'channel': entry.get('channel', ''), 'start_ts': float(started),
                'profile': profile, 'film': bool(entry.get('film'))}
        log('[filler] recovering the capture %s (%.0f MB)' % (path.name, size / 1e6))
        try:
            clean = repair(cfg, path)
            spans = []
            files = cut_episodes(cfg, clean, info, log=log, spans=spans)
            if info['film']:
                filed, held, notes = file_films(cfg, spans, info, load_titles(clean), log=log) if files else (0, 0, [])
            else:
                filed, held, notes = identify_and_file(cfg, files, info, log=log) if files else (0, 0, [])
            marker.write_text('processed: %d episode(s), %d filed, %d held %s' % (len(files), filed, held, '; '.join(notes)))
            log('[filler] recovered %s: %d episode(s), %d in Plex, %d held' % (path.name, len(files), filed, held))
            done += 1
            # The dashboard's history row was left "running" or "cut off": give it the real result.  The report is kept in a
            # file until the dashboard has taken it, so an outage right now does not lose it.
            report_file = Path(str(path) + REPORT_SUFFIX)
            try:
                report_file.write_text(json.dumps({'start_ts': started, 'report': {
                    'status': 'done', 'seconds': max(0, int(written_until - started)), 'drops': 0,
                    'episodes': len(files), 'filed': filed, 'held': held, 'file': str(clean),
                    'note': '; '.join(notes), 'episode_list': info.get('episode_list') or []}}))
            except OSError as exc:
                log('[filler] could not keep the report of %s: %s' % (path.name, exc))
        except Exception as exc:
            log('[filler] could not recover %s: %s' % (path.name, exc))
    send_recovery_reports(cfg, api, log=log)        # this pass's results, and any an earlier outage left behind
    return done


def run_capture(cfg, api, info, log=print):
    """One whole capture: record, repair, cut, identify, file.  Reports the outcome to the dashboard."""
    report = {'status': 'failed', 'file': '', 'seconds': 0, 'drops': 0, 'episodes': 0, 'filed': 0, 'held': 0, 'note': ''}
    try:
        path, seconds, drops = capture(cfg, api, info, log=log)
        report.update({'seconds': int(seconds), 'drops': drops})
        if path is None:
            report['note'] = 'nothing was captured'
        elif seconds < MIN_CAPTURE_SECONDS:
            report.update({'status': 'too_short', 'file': str(path), 'note': 'too short to cut into episodes'})
        else:
            clean = repair(cfg, path)
            report['file'] = str(clean)
            spans = []
            files = cut_episodes(cfg, clean, info, log=log, spans=spans)
            report['episodes'] = len(files)
            if info.get('film'):
                filed, held, notes = file_films(cfg, spans, info, load_titles(clean), log=log) if files else (0, 0, [])
            else:
                filed, held, notes = identify_and_file(cfg, files, info, log=log) if files else (0, 0, [])
            report.update({'status': 'done', 'filed': filed, 'held': held, 'note': '; '.join(notes),
                           'episode_list': info.get('episode_list') or []})
        if report['status'] in ('done', 'too_short') and report['file']:
            try:
                raw = Path(report['file'])
                raw = raw.with_name(raw.name.replace('.clean.ts', '.ts'))
                Path(str(raw) + PROCESSED_SUFFIX).write_text('processed by the capture itself')
            except OSError:
                pass
        prune_old_captures(cfg, info.get('keep_days', 7))
    except Exception as exc:
        report['note'] = str(exc)[:300]
        log('[filler] error: %s' % exc)
    try:
        api.filler_finish(info['id'], report)
    except Exception as exc:
        log('[filler] could not report to the dashboard: %s' % exc)
    return report
