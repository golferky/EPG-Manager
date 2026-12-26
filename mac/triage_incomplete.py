#!/usr/bin/env python3
"""Check every file in "Incomplete Recordings" with ffprobe and ffmpeg, say which can be saved, and sort them.

Run on the Mac mini:
    python3 ~/EPG-Manager/mac/triage_incomplete.py                 look and report, change nothing
    python3 ~/EPG-Manager/mac/triage_incomplete.py --repair        also try to repair damaged ones (new files)
    python3 ~/EPG-Manager/mac/triage_incomplete.py --apply         also sort the files into folders and use Wanted

For each "Title - INCOMPLETE - date.mp4" (or DAMAGED) it asks ffprobe for the running time and the streams
(a file with no readable video is hopeless), decodes the whole file with ffmpeg and counts the errors
(0 clean, 1 to 49 minor, 50 or more damaged), looks up the film's real running time, and checks Plex.
Then it puts the file in one of these groups:
    Plex has it      Plex has a longer or equal copy that decodes well: this file adds nothing
    Repaired         a copy made with a stream-copy rewrite (--repair) decodes cleanly and is as long: look at it
    Check by eye     decodes cleanly and is nearly the whole film, so it may be good: watch it, and if it is
                     complete and clean you can add it to Plex yourself (it is never added automatically)
    Short            clean but well short of the film: it stays until the film is recorded again
    Hopeless         damaged beyond repair or unreadable: it stays until Plex has a clean copy
    TV               a series episode: check by hand
With --apply each file is MOVED (never deleted, never overwritten) into a folder of that name inside
"Incomplete Recordings", a film that is not in Plex and is not already on Wanted is added to Wanted so it
records again, and the report ends with what could be deleted when you decide.  Nothing is ever put into Plex.

Results are remembered in triage_incomplete_cache.json beside recording_agent.json, so a second run only
decodes new files.  --repair never touches the original: the repaired copy goes in "Repaired" beside it.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import check_years as years  # noqa: E402
import plex_movie_years as base  # noqa: E402
import review_incomplete as review  # noqa: E402
import tidy_library as tidy  # noqa: E402
import wanted_from_empty as scan  # noqa: E402

DAMAGED_ERROR_LINES = 50
NEARLY_WHOLE = 0.97          # share of the film's running time that counts as nearly the whole film
REPAIR_LENGTH_SHARE = 0.99   # a repaired copy must keep this share of the original's length

FOLDERS = {
    'covered': 'Plex has it',
    'repaired': 'Check by eye',
    'check': 'Check by eye',
    'short': 'Short - re-record',
    'hopeless': 'Hopeless',
    'tv': 'TV',
}
GROUPS = [
    ('covered', 'Plex already has an equal or longer copy that decodes well: these add nothing'),
    ('repaired', 'Repaired: a rewritten copy decodes cleanly and is as long (the original is untouched)'),
    ('check', 'Clean and nearly the whole film: watch them, and add to Plex yourself if complete'),
    ('short', 'Clean but well short of the film: kept until the film is recorded again'),
    ('hopeless', 'Damaged beyond repair or unreadable: kept until Plex has a clean copy'),
    ('tv', 'TV episodes: check by hand'),
]


def probe(path, ffprobe='ffprobe'):
    """{'minutes', 'video', 'audio'} from ffprobe; minutes is 0 and video False when it cannot read the file."""
    try:
        out = subprocess.run([ffprobe, '-v', 'error', '-show_entries', 'format=duration:stream=codec_type',
                              '-of', 'json', path], capture_output=True, text=True, timeout=120,
                             stdin=subprocess.DEVNULL).stdout
        data = json.loads(out or '{}')
    except (OSError, ValueError, subprocess.SubprocessError):
        return {'minutes': 0.0, 'video': False, 'audio': False}
    kinds = [s.get('codec_type') for s in data.get('streams') or []]
    try:
        minutes = float((data.get('format') or {}).get('duration') or 0) / 60.0
    except ValueError:
        minutes = 0.0
    return {'minutes': minutes, 'video': 'video' in kinds, 'audio': 'audio' in kinds}


def repair_copy(source, destination, ffmpeg='ffmpeg'):
    """Rewrite ``source`` to ``destination`` by copying its streams (no re-encoding), skipping corrupt packets.

    Returns True when ffmpeg finished and wrote a file.  The original is never touched.
    """
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    temporary = destination + '.part.mp4'
    cmd = [ffmpeg, '-nostdin', '-v', 'error', '-y', '-fflags', '+genpts+discardcorrupt', '-err_detect', 'ignore_err',
           '-i', source, '-map', '0:v:0', '-map', '0:a?', '-c', 'copy', '-movflags', '+faststart', temporary]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=4 * 3600, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        done = None
    if done is None or done.returncode != 0 or not os.path.exists(temporary) or os.path.getsize(temporary) == 0:
        if os.path.exists(temporary):
            os.remove(temporary)
        return False
    os.replace(temporary, destination)
    return True


def classify(info):
    """(verdict, text) from the facts about one file.

    ``info``: minutes, video, errors (None = could not decode), runtime (0 = unknown), plex_minutes (0 = not in
    Plex), plex_errors (None = not checked), tv, repaired (None, or {'minutes', 'errors'} of a repaired copy).
    """
    minutes, errors, runtime = info['minutes'], info['errors'], info['runtime']
    if info.get('tv'):
        return 'tv', 'TV show: check by hand'
    if not info['video'] or not minutes or errors is None:
        return 'hopeless', 'ffprobe or ffmpeg cannot read a video from this file'
    plex = info.get('plex_minutes') or 0
    if plex and plex >= minutes - 1:
        bad = info.get('plex_errors')
        if bad is None or bad < DAMAGED_ERROR_LINES:
            return 'covered', f'Plex has {plex:.0f} min (this file {minutes:.0f} min)' + (
                ', decodes cleanly' if bad == 0 else '')
    repaired = info.get('repaired')
    if repaired and repaired['errors'] == 0 and repaired['minutes'] >= REPAIR_LENGTH_SHARE * minutes and (
            not runtime or repaired['minutes'] >= NEARLY_WHOLE * runtime):
        return 'repaired', f'repaired copy is {repaired["minutes"]:.0f} min and decodes cleanly' + (
            f' (the film runs {runtime} min)' if runtime else '')
    if errors >= DAMAGED_ERROR_LINES:
        return 'hopeless', f'{errors} decode errors' + (' and a repair did not clear them' if repaired else '')
    if runtime and minutes >= NEARLY_WHOLE * runtime:
        return 'check', f'{minutes:.0f} of {runtime} min, ' + ('decodes cleanly' if not errors else f'{errors} minor decode errors')
    if runtime:
        return 'short', f'{minutes:.0f} of {runtime} min' + ('' if not errors else f', {errors} minor decode errors')
    return 'short', f'{minutes:.0f} min, the film\'s running time is unknown' + ('' if not errors else f', {errors} minor decode errors')


def fingerprint(path):
    stat = os.stat(path)
    return {'size': stat.st_size, 'mtime': int(stat.st_mtime)}


def load_cache(path):
    try:
        with open(path) as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(path, cache):
    try:
        with open(path + '.tmp', 'w') as handle:
            json.dump(cache, handle)
        os.replace(path + '.tmp', path)
    except OSError:
        pass


def lookup_runtime(server, title, year):
    """Running minutes of a film from the dashboard's IMDb/OMDb search, or 0 when it is not certain."""
    try:
        import filler
        found = filler.lookup_film({'server_url': server}, f'{title} ({year})' if year else title)
    except Exception:
        return 0
    return int(found[2]) if found and found[2] else 0


def lookup_year(server, title):
    """The film's year from the dashboard's IMDb/OMDb search, or '' when it is not certain (several years, or none)."""
    try:
        import filler
        found = filler.lookup_film({'server_url': server}, title)
    except Exception:
        return ''
    return str(found[1]) if found and found[1] else ''


def triage(folder, movies_dir, tv_dir, server, ffprobe='ffprobe', ffmpeg='ffmpeg', repair=False,
           cache=None, workers=2, lookup=lookup_runtime):
    cache = cache if cache is not None else {}
    repaired_dir = os.path.join(folder, 'Repaired')

    def one(name):
        title, year, date = review.parse_name(name)
        path = os.path.join(folder, name)
        finger = fingerprint(path)
        saved = cache.get(path)
        if saved and saved.get('fingerprint') == finger and saved.get('errors') is not None:
            facts = dict(saved['facts'])
            errors = saved['errors']
        else:
            facts = probe(path, ffprobe)
            errors = review.count_decode_errors(path, ffmpeg) if facts['video'] else None
            facts['runtime'] = lookup(server, title, year) if server else 0
            cache[path] = {'fingerprint': finger, 'errors': errors, 'facts': dict(facts)}
        info = dict(facts, errors=errors, tv=False, plex_minutes=0, plex_errors=None, repaired=None)
        movies = review.folders_for(movies_dir, title, year) if movies_dir else []
        if movies:
            lengths = {m: years.file_minutes(os.path.join(movies_dir, m), ffprobe) for m in movies}
            best = max(lengths, key=lengths.get)
            info['plex_minutes'] = lengths[best]
            if info['plex_minutes'] >= facts['minutes'] - 1:
                video = review.main_video(os.path.join(movies_dir, best))
                info['plex_errors'] = review.count_decode_errors(video, ffmpeg) if video else None
        elif tv_dir and review.folders_for(tv_dir, title, ''):
            info['tv'] = True
        if repair and errors and facts['video'] and not info['tv']:
            target = os.path.join(repaired_dir, os.path.splitext(name)[0] + ' - REPAIRED.mp4')
            if not os.path.exists(target):
                repair_copy(path, target, ffmpeg)
            if os.path.exists(target):
                rep = probe(target, ffprobe)
                info['repaired'] = {'minutes': rep['minutes'], 'errors': review.count_decode_errors(target, ffmpeg) or 0}
        verdict, text = classify(info)
        return {'name': name, 'title': title, 'year': year, 'date': date, 'size': finger['size'],
                'minutes': facts['minutes'], 'verdict': verdict, 'text': text,
                'in_plex': bool(info['plex_minutes']), 'repaired_file': (
                    os.path.join(repaired_dir, os.path.splitext(name)[0] + ' - REPAIRED.mp4')
                    if verdict == 'repaired' else '')}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, review.incomplete_files(folder)))


def unique_path(folder, name):
    path = os.path.join(folder, name)
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(name)
    number = 2
    while os.path.exists(os.path.join(folder, f'{stem} ({number}){ext}')):
        number += 1
    return os.path.join(folder, f'{stem} ({number}){ext}')


def apply_plan(rows, folder, server, add=None, year_of=None):
    """Move each file into its group folder and put films that are not in Plex on Wanted.

    Nothing is deleted or overwritten.  Returns (moved, wanted, problems).
    """
    add = add or scan.add_to_wanted
    year_of = year_of or (lambda title: lookup_year(server, title))
    moved = wanted = 0
    problems = []
    seen = set()
    for row in rows:
        target_dir = os.path.join(folder, FOLDERS[row['verdict']])
        os.makedirs(target_dir, exist_ok=True)
        try:
            shutil.move(os.path.join(folder, row['name']), unique_path(target_dir, row['name']))
            moved += 1
        except (OSError, shutil.Error) as exc:
            problems.append(f"{row['name']}: not moved ({exc})")
            continue
        if row['verdict'] in ('short', 'hopeless', 'check') and not row['in_plex']:
            added, problem = want_film(row['title'], row['year'], seen, server, add, year_of)
            wanted += added
            if problem:
                problems.append(problem)
    return moved, wanted, problems


def want_film(title, year, seen, server, add, year_of):
    """Put one film on Wanted.  Returns (1 or 0 added, a problem text or '').  A name with no year is looked up first."""
    year = year or year_of(title)
    if not year:
        return 0, f'{title}: not added to Wanted (its year is not certain; add it by hand with its year)'
    key = (title.lower(), year)
    if key in seen:
        return 0, ''
    seen.add(key)
    reason = add(server, {'title': title, 'year': year, 'imdb_id': ''})
    if reason:
        return 0, f'{title} ({year}): not added to Wanted ({reason})'
    return 1, ''


def wanted_from_folders(folder, movies_dir, server, add=None, year_of=None):
    """Put the films in the Short and Hopeless folders (and Check by eye) that Plex has no folder for on Wanted.

    For files that --apply already moved.  Moves and deletes nothing.  Returns (added, problems).
    """
    add = add or scan.add_to_wanted
    year_of = year_of or (lambda title: lookup_year(server, title))
    added, problems, seen = 0, [], set()
    for verdict in ('short', 'hopeless', 'check'):
        sub = os.path.join(folder, FOLDERS[verdict])
        if not os.path.isdir(sub):
            continue
        for name in review.incomplete_files(sub):
            title, year, _date = review.parse_name(name)
            if movies_dir and review.folders_for(movies_dir, title, year):
                continue
            count, problem = want_film(title, year, seen, server, add, year_of)
            added += count
            if problem:
                problems.append(problem)
    return added, problems


def format_report(rows):
    lines = []
    for verdict, heading in GROUPS:
        group = [r for r in rows if r['verdict'] == verdict]
        if not group:
            continue
        lines.append(f'{heading} ({len(group)}, {tidy.size_text(sum(r["size"] for r in group))}):')
        for r in sorted(group, key=lambda r: (r['title'].lower(), r['date'])):
            lines.append(f"  {r['title']}  [{r['date']}]  {tidy.size_text(r['size'])}, {r['minutes']:.0f} min:  {r['text']}")
        lines.append('')
    covered = [r for r in rows if r['verdict'] == 'covered']
    if covered:
        lines.append(f'Could be deleted when you decide: the {len(covered)} "Plex has it" file(s), '
                     f'{tidy.size_text(sum(r["size"] for r in covered))}.  Tell me "delete" and I will give the command.')
    return '\n'.join(lines).rstrip() or 'No incomplete recordings found.'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config', default='~/EPG-Manager/recording_agent.json')
    parser.add_argument('--folder', help='Incomplete Recordings folder (default: next to the Movies folder)')
    parser.add_argument('--repair', action='store_true', help='try a stream-copy rewrite of files with decode errors')
    parser.add_argument('--apply', action='store_true', help='move the files into group folders and add films to Wanted')
    parser.add_argument('--wanted-only', action='store_true',
                        help='move nothing: put the films in the Short, Hopeless and Check by eye folders on Wanted')
    args = parser.parse_args(argv)
    movies_dir, server = base.load_defaults(args.config)
    tv_dir, _server = base.load_defaults(args.config, tv=True)
    folder = args.folder or (os.path.join(os.path.dirname(os.path.abspath(movies_dir)), 'Incomplete Recordings')
                             if movies_dir else '')
    if not folder or not os.path.isdir(folder):
        print(f'Cannot open the Incomplete Recordings folder ({folder or "not set"}). Is the Plex share mounted?')
        return 1
    if args.wanted_only:
        added, problems = wanted_from_folders(folder, movies_dir if movies_dir and os.path.isdir(movies_dir) else '', server)
        print(f'Added {added} film(s) to Wanted.  Nothing was moved or deleted.')
        for problem in problems:
            print(f'  Problem: {problem}')
        return 0
    ffprobe = base.load_config_value(args.config, 'ffprobe') or 'ffprobe'
    ffmpeg = base.load_config_value(args.config, 'ffmpeg') or 'ffmpeg'
    cache_path = os.path.join(os.path.dirname(os.path.expanduser(args.config)) or '.', 'triage_incomplete_cache.json')
    cache = load_cache(cache_path)
    print(f'Checking the files in {folder} (a decode takes a few minutes per film; results are remembered) ...\n')
    rows = triage(folder, movies_dir if movies_dir and os.path.isdir(movies_dir) else '',
                  tv_dir if tv_dir and os.path.isdir(tv_dir) else '', server, ffprobe, ffmpeg,
                  repair=args.repair, cache=cache)
    save_cache(cache_path, cache)
    print(format_report(rows))
    if args.apply and rows:
        copying = base.recorder_copying(server)
        if copying:
            print('\nThe recorder is copying right now (' + ', '.join(copying) + '). Run --apply again when it has finished.')
            return 1
        moved, wanted, problems = apply_plan(rows, folder, server)
        print(f'\nMoved {moved} file(s) into folders inside {folder}; added {wanted} film(s) to Wanted.  Nothing was deleted.')
        for problem in problems:
            print(f'  Problem: {problem}')
    else:
        print('\nNothing was moved or deleted.' + ('' if args.apply else '  Add --apply to sort the files and use Wanted.'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
