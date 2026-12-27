#!/usr/bin/env python3
"""One-off check of film files on an external drive (.ts and other video files): which are good, which can go.

Run on the Mac mini (the drive must be mounted there).  With no folder given, a Finder window opens so you can click
through the drives and folders to the one to check:
    python3 ~/EPG-Manager/mac/check_external_titles.py
    python3 ~/EPG-Manager/mac/check_external_titles.py "/Volumes/DRIVE/Folder"            look and report, change nothing
    python3 ~/EPG-Manager/mac/check_external_titles.py "/Volumes/DRIVE/Folder" --apply     also use Wanted
    python3 ~/EPG-Manager/mac/check_external_titles.py "/Volumes/DRIVE/Folder" --delete    also delete (--apply is included;
                                                                                         it asks you to type DELETE)

For every video file in the folder (and the folders inside it) it works out which film it is from the file name,
asks the dashboard's IMDb/OMDb search for the film's year and running time, decodes the whole file with ffmpeg and
counts the errors, and checks Plex.  Then it puts the file in one group:
    Plex has it        Plex already has an equal or longer copy that decodes well: this file adds nothing
                       (--delete removes it, even when this copy is good)
    Damaged            decode errors (more than --max-errors, default 49: 50 or more is damaged), no audio, or unreadable, and Plex has no
                       good copy: with --apply the film goes on Wanted (the dashboard ignores one already there);
                       --delete removes the file, but only once the film is on Wanted
    Good and complete  decodes with no errors and is nearly the whole film: a candidate for Plex (never added
                       automatically; watch it first)
    Good but short     clean but well short of the film (or its running time is unknown): never goes to Plex;
                       with --apply the film goes on Wanted so a whole copy is recorded; the file is never deleted
    TV                 a series episode, or a film this script could not identify: left alone
The report also says when a good copy is better than the one in Plex (longer), when two files on the drive are the
same film, and when a file has no sound.

Nothing is ever put into Plex, moved or overwritten.  Deleting happens only with --delete, after a list of every
file and a typed DELETE, and every deletion is written to external_titles_deleted.log beside recording_agent.json.
Results are remembered in external_titles_cache.json there, so a second run only decodes new files.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import check_years as years  # noqa: E402
import plex_movie_years as base  # noqa: E402
import review_incomplete as review  # noqa: E402
import tidy_library as tidy  # noqa: E402
import triage_incomplete as triage  # noqa: E402
import wanted_from_empty as scan  # noqa: E402

NEARLY_WHOLE = 0.97
DAMAGED_ERROR_LINES = 50
JUNK_WORDS = re.compile(
    r'\b(480p|576p|720p|1080p|2160p|4k|uhd|hdtv|hdrip|dvdrip|bdrip|brrip|bluray|blu ray|webrip|web dl|webdl|x264|x265|h264|h265|'
    r'hevc|xvid|divx|aac|ac3|dts|remux|proper|repack|extended|unrated|incomplete|damaged|review|recorded|copy)\b', re.I)

GROUPS = [
    ('redundant', 'Plex already has an equal or longer copy that decodes well: this adds nothing'),
    ('damaged', 'Damaged, no sound or unreadable, and Plex has no good copy'),
    ('complete', 'Good and complete: a candidate for Plex (watch it first; never added automatically)'),
    ('short', 'Good but short, or the running time is unknown: never for Plex'),
    ('other', 'TV episodes, or films this script could not identify: left alone'),
]


def guess_title(filename):
    """(title, year) guessed from a file name; year is '' when the name has none."""
    stem = os.path.splitext(os.path.basename(filename))[0]
    stem = re.sub(r'\s+-\s+\d{4}-\d{2}-\d{2}.*$', '', stem)          # the recorder's "- 2026-12-01_2000" tail
    stem = re.sub(r'[ _.-]+(?:19|20)\d{6}[ _.-]+\d{4,6}$', '', stem)    # the older "_20260118_230500" tail
    text = re.sub(r'[._]+', ' ', stem)
    year = ''
    found = re.search(r'[\(\[]\s*((?:19|20)\d{2})\s*[\)\]]|\s((?:19|20)\d{2})(?:\s|$)', text)
    if found:
        year = found.group(1) or found.group(2)
        text = text[:found.start()] + ' ' + text[found.end():] if found.start() > 0 else text[found.end():]
    text = JUNK_WORDS.sub(' ', text)
    text = re.sub(r'[\(\[].*?[\)\]]', ' ', text)
    text = re.sub(r'\s*-\s*$', '', re.sub(r'\s+', ' ', text)).strip(' -')
    return text, year


def classify(info):
    """(verdict, text).  ``info``: video, audio, errors (None = could not decode), minutes, runtime (0 = unknown),
    identified (bool), tv, plex_minutes (0 = none), plex_errors (None = not decoded), max_errors."""
    if info.get('tv'):
        return 'other', 'a TV episode: left alone'
    if not info.get('identified'):
        return 'other', 'could not tell which film this is from its name'
    minutes = info['minutes']
    plex = info.get('plex_minutes') or 0
    plex_bad = info.get('plex_errors')
    if plex and minutes and plex >= minutes - 1 and plex_bad is not None and plex_bad < DAMAGED_ERROR_LINES:
        return 'redundant', f'Plex has {plex:.0f} min (this file {minutes:.0f} min), and it decodes' + (
            ' cleanly' if plex_bad == 0 else f' with {plex_bad} minor errors')
    errors = info.get('errors')
    if not info.get('video') or not minutes or errors is None:
        return 'damaged', 'ffprobe or ffmpeg cannot read a video from this file'
    if not info.get('audio'):
        return 'damaged', 'there is no sound track'
    if errors > info.get('max_errors', 0):
        return 'damaged', f'{errors} decode error(s)'
    runtime = info.get('runtime') or 0
    better = ''
    if plex and minutes > plex + 1:
        better = f'; longer than the copy in Plex ({plex:.0f} min)'
    if runtime and minutes > 1.5 * runtime + 15:
        return 'short', (f"the file's clock says {minutes:.0f} min for a {runtime} min film, so its length cannot be trusted "
                         f'(a .ts with broken timestamps); watch it by eye' + better)
    if runtime and minutes >= NEARLY_WHOLE * runtime:
        return 'complete', f'{minutes:.0f} of {runtime} min, no errors' + better
    if runtime:
        return 'short', f'{minutes:.0f} of {runtime} min' + better
    return 'short', f"{minutes:.0f} min, the film's running time is unknown" + better


def _matches(server, title):
    """The dashboard search's answers for a title: a list of {title, year, runtime}."""
    import filler
    import urllib.parse
    import urllib.request
    url = server.rstrip('/') + '/epg-web/api/wanted/movie-matches?type=movie&q=' + urllib.parse.quote(title)
    try:
        request = urllib.request.Request(url, headers={'User-Agent': 'epg-manager-external-check'})
        with urllib.request.urlopen(request, timeout=30) as reply:
            return json.loads(reply.read().decode('utf-8')).get('matches') or []
    except Exception:
        return []


def identify(server, title, year, minutes=0):
    """(clean title, year, running minutes) from the dashboard's search, or None when it is not certain.

    A title listed with several years (Terminator 2, Dirty Harry) is settled by the file's own length when exactly
    one of the listed films has a running time within 8 minutes of it.
    """
    try:
        import filler
        found = filler.lookup_film({'server_url': server}, f'{title} ({year})' if year else title)
    except Exception:
        return None
    if found and found[1]:
        return found[0], str(found[1]), int(found[2] or 0)
    if year or not minutes or minutes < 60:
        return None
    try:
        import filler
        import recording_agent as agent
        key = agent._title_key(title)
        close = []
        for m in _matches(server, title):
            if agent._title_key(agent.split_title_year(m.get('title', ''))[0]) != key:
                continue
            got = re.search(r'(\d+)', str(m.get('runtime') or ''))
            run = int(got.group(1)) if got else 0
            if run and abs(run - minutes) <= 8 and str(m.get('year', ''))[:4]:
                close.append((m.get('title') or title, str(m['year'])[:4], run))
        return close[0] if len({c[1] for c in close}) == 1 else None
    except Exception:
        return None


def examine(path, movies_dir, tv_dir, server, ffprobe, ffmpeg, cache, max_errors):
    name = os.path.basename(path)
    title, year = guess_title(name)
    finger = triage.fingerprint(path)
    saved = cache.get(path)
    if saved and saved.get('fingerprint') == finger and saved.get('errors') is not None:
        facts, errors, ident = dict(saved['facts']), saved['errors'], saved.get('ident')
    else:
        facts = triage.probe(path, ffprobe)
        errors = review.count_decode_errors(path, ffmpeg) if facts['video'] else None
        ident = None
    if not ident:    # a film not recognised last time is looked up again: the name guess or the search may have improved
        found = identify(server, title, year, facts['minutes']) if server and title else None
        ident = list(found) if found else None
    cache[path] = {'fingerprint': finger, 'errors': errors, 'facts': dict(facts), 'ident': ident}
    clean_title, clean_year, runtime = (ident[0], ident[1], ident[2]) if ident else (title, year, 0)
    info = {'video': facts['video'], 'audio': facts['audio'], 'errors': errors, 'minutes': facts['minutes'],
            'runtime': runtime, 'identified': bool(ident), 'tv': False, 'plex_minutes': 0, 'plex_errors': None,
            'max_errors': max_errors}
    plex_folders = []
    if ident and movies_dir:
        plex_folders = review.folders_for(movies_dir, clean_title, clean_year)
        if plex_folders:
            lengths = {m: years.file_minutes(os.path.join(movies_dir, m), ffprobe) for m in plex_folders}
            best = max(lengths, key=lengths.get)
            info['plex_minutes'] = lengths[best]
            if facts['minutes'] and info['plex_minutes'] >= facts['minutes'] - 1:
                video = review.main_video(os.path.join(movies_dir, best))
                info['plex_errors'] = review.count_decode_errors(video, ffmpeg) if video else None
    elif not ident and tv_dir and title and review.folders_for(tv_dir, title, ''):
        info['tv'] = True
    verdict, text = classify(info)
    return {'path': path, 'name': name, 'size': finger['size'], 'minutes': facts['minutes'], 'verdict': verdict,
            'text': text, 'title': clean_title, 'year': clean_year, 'in_plex': bool(plex_folders),
            'audio': facts['audio'], 'video': facts['video']}


def duplicate_notes(rows):
    """Lines naming films that appear more than once on the drive."""
    groups = {}
    for r in rows:
        if r['verdict'] in ('complete', 'short', 'damaged') and r['year']:
            groups.setdefault((base.fold_title(r['title']), r['year']), []).append(r)
    return [f'{rs[0]["title"]} ({rs[0]["year"]}) is on the drive {len(rs)} times: ' + ', '.join(r['name'] for r in rs)
            for rs in groups.values() if len(rs) > 1]


def format_report(rows):
    lines = []
    for verdict, heading in GROUPS:
        group = [r for r in rows if r['verdict'] == verdict]
        if not group:
            continue
        lines.append(f'{heading} ({len(group)}, {tidy.size_text(sum(r["size"] for r in group))}):')
        for r in sorted(group, key=lambda r: r['name'].lower()):
            lines.append(f"  {r['name']}  [{tidy.size_text(r['size'])}, {r['minutes']:.0f} min]:  {r['text']}")
        lines.append('')
    notes = duplicate_notes(rows)
    if notes:
        lines.append('Same film more than once on the drive (nothing is deleted for this):')
        lines += [f'  {n}' for n in notes]
        lines.append('')
    return '\n'.join(lines).rstrip() or 'No video files found.'


def use_wanted(rows, server, add=None, year_of=None):
    """Put damaged and short films that Plex has no folder for on Wanted.  Returns ({path: True for films on Wanted}, problems)."""
    add = add or scan.add_to_wanted
    on_wanted, problems, seen = set(), [], {}
    for r in rows:
        if r['verdict'] not in ('damaged', 'short') or r['in_plex'] or not r['year']:
            continue
        key = (r['title'].lower(), r['year'])
        if key not in seen:
            reason = add(server, {'title': r['title'], 'year': r['year'], 'imdb_id': ''})
            seen[key] = not reason
            if reason:
                problems.append(f"{r['title']} ({r['year']}): not added to Wanted ({reason})")
        if seen[key]:
            on_wanted.add(r['path'])
    return on_wanted, problems


def deletable(rows, on_wanted):
    """Files that may be deleted: copies Plex already has well, and damaged ones whose film is now on Wanted."""
    return [r for r in rows if r['verdict'] == 'redundant' or (r['verdict'] == 'damaged' and r['path'] in on_wanted)]


def delete_files(files, log_path, input_fn=input, remove=os.remove):
    """List the files, ask for a typed DELETE, delete them and log each.  Returns the number deleted."""
    if not files:
        print('\nNothing to delete.')
        return 0
    print(f'\nThese {len(files)} file(s) would be deleted ({tidy.size_text(sum(r["size"] for r in files))}):')
    for r in files:
        print(f"  {r['path']}   ({r['text']})")
    if input_fn('\nType DELETE (capitals) to delete them, anything else to keep them all: ').strip() != 'DELETE':
        print('Nothing was deleted.')
        return 0
    deleted = 0
    for r in files:
        try:
            if os.path.isfile(r['path']):
                remove(r['path'])
                deleted += 1
                with open(log_path, 'a', encoding='utf-8') as handle:
                    handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  deleted {r['path']}  ({r['text']})\n")
        except OSError as exc:
            print(f"  Could not delete {r['path']}: {exc}")
    print(f'Deleted {deleted} file(s).  Logged in {log_path}')
    return deleted


def choose_folder(run=None):
    """Open the Mac's folder chooser (starting at the mounted drives) and return the chosen folder, or '' if cancelled."""
    run = run or subprocess.run
    script = ('POSIX path of (choose folder with prompt "Choose the folder with the films to check" '
              'default location (POSIX file "/Volumes"))')
    try:
        done = run(['osascript', '-e', script], capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ''
    if done.returncode != 0:
        return ''
    return done.stdout.strip().rstrip('/') or ''


def video_files(folder):
    found = []
    for root, _dirs, files in os.walk(folder):
        for name in files:
            if not name.startswith('.') and os.path.splitext(name)[1].lower() in scan.VIDEO_EXTENSIONS:
                found.append(os.path.join(root, name))
    return sorted(found)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('folder', nargs='?', default='', help='the folder on the external drive (leave out to choose it in Finder)')
    parser.add_argument('--config', default='~/EPG-Manager/recording_agent.json')
    parser.add_argument('--max-errors', type=int, default=DAMAGED_ERROR_LINES - 1,
                        help='decode errors a "good" copy may have (default 49: 1 to 49 is minor, as everywhere else)')
    parser.add_argument('--apply', action='store_true', help='put damaged and short films on Wanted')
    parser.add_argument('--delete', action='store_true', help='delete damaged copies (once on Wanted) and copies Plex has')
    parser.add_argument('--delete-in-plex', action='store_true',
                        help='delete ONLY the copies Plex already has well; touches nothing else and does not use Wanted')
    args = parser.parse_args(argv)
    if not args.folder:
        print('A Finder window is opening: click through to the folder with the films, then press Choose ...')
        args.folder = choose_folder()
        if not args.folder:
            print('No folder was chosen (or the chooser could not open).  You can also give the folder after the command.')
            return 1
    if not os.path.isdir(args.folder):
        print(f'Cannot open {args.folder}. Is the drive mounted?')
        return 1
    movies_dir, server = base.load_defaults(args.config)
    tv_dir, _s = base.load_defaults(args.config, tv=True)
    movies_dir = movies_dir if movies_dir and os.path.isdir(movies_dir) else ''
    tv_dir = tv_dir if tv_dir and os.path.isdir(tv_dir) else ''
    if not movies_dir:
        print('Plex Movies is not mounted, so nothing can be compared with Plex.  Mount it and run again.')
        return 1
    ffprobe = base.load_config_value(args.config, 'ffprobe') or 'ffprobe'
    ffmpeg = base.load_config_value(args.config, 'ffmpeg') or 'ffmpeg'
    config_dir = os.path.dirname(os.path.expanduser(args.config)) or '.'
    cache_path = os.path.join(config_dir, 'external_titles_cache.json')
    cache = triage.load_cache(cache_path)
    paths = video_files(args.folder)
    print(f'Checking {len(paths)} file(s) in {args.folder} (a decode takes a few minutes per film; results are remembered) ...\n')
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(lambda p: examine(p, movies_dir, tv_dir, server, ffprobe, ffmpeg, cache, args.max_errors), paths))
    triage.save_cache(cache_path, cache)
    print(format_report(rows))
    on_wanted = set()
    if args.apply or args.delete:
        on_wanted, problems = use_wanted(rows, server)
        print(f'\n{len(on_wanted)} file(s) are for films now on Wanted.')
        for problem in problems:
            print(f'  Problem: {problem}')
    if args.delete:
        delete_files(deletable(rows, on_wanted), os.path.join(config_dir, 'external_titles_deleted.log'))
    elif args.delete_in_plex:
        delete_files(deletable(rows, set()), os.path.join(config_dir, 'external_titles_deleted.log'))
    elif not args.apply:
        print('\nNothing was changed.  --apply uses Wanted; --delete also deletes what the report marks.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
