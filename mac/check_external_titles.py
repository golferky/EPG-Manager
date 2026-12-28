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

    python3 ~/EPG-Manager/mac/check_external_titles.py "/Volumes/DRIVE/Folder" --fix-lengths    remux clean files with a broken clock (the .ts length
                                                                                          reads 1000+ minutes) into a .remux folder beside them,
                                                                                          to find their real length and name the film
    --name "Gravity=Gravity (2013)"                   name a film the script could not identify (repeat for each file); the year is
                                                                                          checked against the file's length, so a wrong year shows up as short
    python3 ~/EPG-Manager/mac/check_external_titles.py "/Volumes/DRIVE/Folder" --add-to-plex   --fix-lengths, then put the clean, complete films Plex
                                                                                          lacks into Plex (type ADD); see below

--add-to-plex: only films that decode with 0 errors (or up to --add-max-errors N minor ones), run nearly the whole film and have a known year.  Each is made
into an .mp4 (no re-encoding), decoded again, copied to Movies/<Title (Year)>/<Title (Year)>.mp4 and checked.  Plex's
own copy is replaced only when it is under 90% of the film's running time or damaged: the old file is moved to
'Movies Replaced' beside Movies, never deleted.  The drive files are never touched.  One file per film.

Without --add-to-plex nothing is ever put into Plex, moved or overwritten.  Deleting happens only with --delete, after a list of every
file and a typed DELETE, and every deletion is written to external_titles_deleted.log beside recording_agent.json.
Results are remembered in external_titles_cache.json there, so a second run only decodes new files.
"""
import argparse
import json
import os
import re
import shutil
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


NAME_OVERRIDES = []      # [(part of a file name, title, year)] from --name; the longest matching part wins


def parse_names(items):
    """--name "Gravity=Gravity (2013)" entries as (part of the file name in lower case, title, year)."""
    out = []
    for item in items or []:
        part, _eq, wanted = item.partition('=')
        found = re.match(r'^(.*?)\s*\(((?:19|20)\d{2})\)\s*$', wanted.strip())
        if not part.strip() or not _eq or not found or not found.group(1):
            raise ValueError(f'--name needs the form "part of file name=Film Title (Year)": {item}')
        out.append((part.strip().lower(), found.group(1).strip(), found.group(2)))
    return out


def named_by_user(filename):
    """(title, year) given with --name for this file, or None."""
    low = os.path.basename(filename).lower()
    hits = [o for o in NAME_OVERRIDES if o[0] in low]
    if not hits:
        return None
    best = max(hits, key=lambda o: len(o[0]))
    return best[1], best[2]


def guess_title(filename):
    """(title, year) guessed from a file name; year is '' when the name has none."""
    given = named_by_user(filename)
    if given:
        return given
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


def plex_facts(info, movies_dir, title, year, minutes, ffprobe, ffmpeg):
    """Fill ``info`` (plex_minutes, plex_errors) from Plex's folders for this film.  Returns (folders, best folder)."""
    folders = review.folders_for(movies_dir, title, year)
    if not folders:
        return [], ''
    lengths = {m: years.file_minutes(os.path.join(movies_dir, m), ffprobe) for m in folders}
    best = max(lengths, key=lengths.get)
    info['plex_minutes'] = lengths[best]
    if minutes and info['plex_minutes'] >= minutes - 1:
        video = review.main_video(os.path.join(movies_dir, best))
        info['plex_errors'] = review.count_decode_errors(video, ffmpeg) if video else None
    return folders, best


def examine(path, movies_dir, tv_dir, server, ffprobe, ffmpeg, cache, max_errors):
    name = os.path.basename(path)
    title, year = guess_title(name)
    finger = triage.fingerprint(path)
    saved = cache.get(path)
    if saved and saved.get('fingerprint') == finger and saved.get('errors') is not None:
        facts, errors, ident = dict(saved['facts']), saved['errors'], saved.get('ident')
        if named_by_user(name):
            ident = None         # a name you gave with --name wins over an earlier guess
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
    best = ''
    if ident and movies_dir:
        plex_folders, best = plex_facts(info, movies_dir, clean_title, clean_year, facts['minutes'], ffprobe, ffmpeg)
    elif not ident and tv_dir and title and review.folders_for(tv_dir, title, ''):
        info['tv'] = True
    verdict, text = classify(info)
    return {'path': path, 'name': name, 'size': finger['size'], 'minutes': facts['minutes'], 'verdict': verdict,
            'text': text, 'title': clean_title, 'year': clean_year, 'in_plex': bool(plex_folders),
            'audio': facts['audio'], 'video': facts['video'], 'errors': errors, 'runtime': runtime,
            'identified': bool(ident), 'plex_minutes': info['plex_minutes'], 'plex_errors': info['plex_errors'],
            'plex_folder': best}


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


REMUX_DIR = '.remux'
ADD_SHORTFALL = 0.9          # Plex's copy is replaced only when it is under this share of the drive copy (or damaged)
MP4_EXTENSIONS = ('.mp4', '.m4v')


def needs_real_length(row, max_errors):
    """A clean file whose clock cannot be trusted (a .ts with broken timestamps), so a remux must measure it."""
    if row.get('errors') is None or row['errors'] > max_errors or not (row.get('video') and row.get('audio')):
        return False
    minutes, runtime = row.get('minutes') or 0, row.get('runtime') or 0
    if runtime and minutes > 1.5 * runtime + 15:
        return True
    return (not row.get('identified')) and minutes > 200


def remux_path(path):
    return os.path.join(os.path.dirname(path), REMUX_DIR, os.path.splitext(os.path.basename(path))[0] + '.mp4')


def remux_copy(source, destination, ffmpeg='ffmpeg'):
    """Copy the streams of ``source`` into an .mp4 without re-encoding (this also repairs a broken clock).
    The original is never touched.  True when a file was written."""
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    temporary = destination + '.part.mp4'
    cmd = [ffmpeg, '-nostdin', '-v', 'error', '-y', '-fflags', '+genpts', '-i', source, '-map', '0:v:0', '-map', '0:a?',
           '-c', 'copy', '-movflags', '+faststart', temporary]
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


def fix_lengths(rows, server, movies_dir, ffmpeg, ffprobe, max_errors, remux=remux_copy, probe=triage.probe,
                ident=identify, free=lambda path: shutil.disk_usage(path).free, say=print):
    """Remux every clean file whose length cannot be trusted, measure the real length, identify the film when that was
    the problem, and update the row's verdict.  Writes only into a .remux folder beside each file.  Returns the changed rows."""
    changed = []
    for row in rows:
        if not needs_real_length(row, max_errors):
            continue
        target = remux_path(row['path'])
        if not (os.path.exists(target) and os.path.getsize(target) > 0):
            if free(os.path.dirname(row['path'])) < row['size'] * 1.05:
                say(f"  {row['name']}: not enough free space on the drive to remux it; skipped")
                continue
            say(f"  Remuxing {row['name']} ({tidy.size_text(row['size'])}) ...")
            if not remux(row['path'], target, ffmpeg):
                say(f"  {row['name']}: ffmpeg could not remux it; left as it was")
                continue
        real = probe(target, ffprobe)
        if not real.get('minutes'):
            say(f"  {row['name']}: the remuxed copy cannot be read; left as it was")
            continue
        was = row['verdict']
        row['minutes'], row['remux'] = real['minutes'], target
        if not row.get('identified'):
            title, year = guess_title(row['name'])
            found = ident(server, title, year, real['minutes']) if server and title else None
            if found:
                row.update(title=found[0], year=found[1], runtime=found[2], identified=True)
        info = {'video': row['video'], 'audio': row['audio'], 'errors': row['errors'], 'minutes': row['minutes'],
                'runtime': row['runtime'], 'identified': row['identified'], 'tv': False, 'plex_minutes': 0,
                'plex_errors': None, 'max_errors': max_errors}
        row['in_plex'] = False
        if row['identified'] and movies_dir:
            folders, best = plex_facts(info, movies_dir, row['title'], row['year'], row['minutes'], ffprobe, ffmpeg)
            row['in_plex'], row['plex_folder'] = bool(folders), best
            row['plex_minutes'], row['plex_errors'] = info['plex_minutes'], info['plex_errors']
        row['verdict'], row['text'] = classify(info)
        changed.append((row, was))
    return changed


def plan_additions(rows, max_errors=0):
    """(adds, skipped): the clean, complete, identified films that Plex lacks (or holds only a cut-short or damaged
    copy of).  One file per film; each entry is (row, 'add' or 'replace').  ``skipped`` is a list of (row, why)."""
    adds, skipped, chosen = [], [], {}
    candidates = [r for r in rows if r['verdict'] == 'complete']
    for row in candidates:
        if row.get('errors') is None or row['errors'] > max_errors:
            skipped.append((row, f"{row.get('errors')} decode error(s), more than the {max_errors} allowed: decide by eye"))
        elif not (row.get('title') and row.get('year')):
            skipped.append((row, 'no year known'))
        else:
            chosen.setdefault((base.fold_title(row['title']), row['year']), []).append(row)
    for group in chosen.values():
        group.sort(key=lambda r: (abs(r['minutes'] - r['runtime']), -r['size']))
        for extra in group[1:]:
            skipped.append((extra, f"the same film is already chosen from {group[0]['name']}"))
        row = group[0]
        if not row.get('in_plex'):
            adds.append((row, 'add'))
            continue
        shortfall = row['plex_minutes'] < ADD_SHORTFALL * row['runtime']      # the film's own length: a recording runs a few minutes long
        damaged = row.get('plex_errors') is not None and row['plex_errors'] >= DAMAGED_ERROR_LINES
        if shortfall or damaged:
            adds.append((row, 'replace'))
        else:
            skipped.append((row, f"Plex already has a similar-length copy ({row['plex_minutes']:.0f} min)"))
    adds.sort(key=lambda pair: pair[0]['name'].lower())
    return adds, skipped


def _same_name_free(folder, name):
    """A name in ``folder`` that does not exist yet (name, or name with a number)."""
    stem, ext = os.path.splitext(name)
    candidate, number = name, 1
    while os.path.exists(os.path.join(folder, candidate)):
        number += 1
        candidate = f'{stem} ({number}){ext}'
    return os.path.join(folder, candidate)


def add_to_plex(adds, movies_dir, ffmpeg, ffprobe, log_path, input_fn=input, remux=remux_copy, probe=triage.probe,
                count_errors=review.count_decode_errors, say=print, max_errors=0, free=lambda path: shutil.disk_usage(path).free):
    """Show the list, ask for a typed ADD, then put each film into Plex as Movies/<Title (Year)>/<Title (Year)>.mp4:
    an .mp4 is made without re-encoding, decoded (it must show 0 errors and be nearly the whole film), copied and
    checked.  A cut-short or damaged Plex copy is moved to 'Movies Replaced' beside Movies, never deleted.  The drive
    file is never touched.  Returns the number added."""
    if not adds:
        say('\nNothing to add to Plex.')
        return 0
    total = sum(r['size'] for r, _how in adds)
    say(f'\nThese {len(adds)} film(s) would go into Plex ({tidy.size_text(total)}):')
    for row, how in adds:
        said = f"replaces Plex's {row['plex_minutes']:.0f} min copy" if how == 'replace' else 'new'
        flaws = f"{row['errors']} minor error(s)" if row.get('errors') else 'no errors'
        say(f"  {row['title']} ({row['year']})  {row['minutes']:.0f} of {row['runtime']} min, {flaws}   [{said}]   {row['name']}")
    if free(movies_dir) < total * 1.02:
        say(f'\nPlex does not have room for {tidy.size_text(total)}.  Nothing was added.')
        return 0
    if input_fn('\nType ADD (capitals) to put them in Plex, anything else to add nothing: ').strip() != 'ADD':
        say('Nothing was added.')
        return 0
    replaced_root = os.path.join(os.path.dirname(movies_dir.rstrip('/')), 'Movies Replaced')
    added = 0
    for row, how in adds:
        label = f"{row['title']} ({row['year']})"
        source, made = row['path'], False
        if os.path.splitext(source)[1].lower() not in MP4_EXTENSIONS:
            source = row.get('remux') or remux_path(row['path'])
            if not (os.path.exists(source) and os.path.getsize(source) > 0):
                say(f'  {label}: making an .mp4 ...')
                if not remux(row['path'], source, ffmpeg):
                    say(f'  {label}: ffmpeg could not make an .mp4; skipped')
                    continue
            made = True
            errors = count_errors(source, ffmpeg)
            length = probe(source, ffprobe).get('minutes') or 0
            if errors is None or errors > max_errors or length < NEARLY_WHOLE * row['runtime']:
                say(f'  {label}: the .mp4 showed {errors} error(s) and {length:.0f} min; not added')
                continue
        folder_name = row.get('plex_folder') if how == 'replace' and row.get('plex_folder') else None
        folder_name = folder_name or re.sub(r'[<>:"/\\|?*]', '', label).strip()
        folder = os.path.join(movies_dir, folder_name)
        final = os.path.join(folder, folder_name + '.mp4')
        part = final + '.part'
        try:
            os.makedirs(folder, exist_ok=True)
            shutil.copyfile(source, part)
            if os.path.getsize(part) != os.path.getsize(source) or abs(
                    (probe(part, ffprobe).get('minutes') or 0) - (probe(source, ffprobe).get('minutes') or 0)) > 1:
                os.remove(part)
                say(f'  {label}: the copy in Plex did not match; not added')
                continue
            if how == 'replace':
                aside = os.path.join(replaced_root, folder_name)
                os.makedirs(aside, exist_ok=True)
                for name in sorted(os.listdir(folder)):
                    old = os.path.join(folder, name)
                    if old != part and os.path.isfile(old) and os.path.splitext(name)[1].lower() in scan.VIDEO_EXTENSIONS:
                        shutil.move(old, _same_name_free(aside, name))
            os.replace(part, final)
        except OSError as exc:
            say(f'  {label}: {exc}; not added')
            continue
        added += 1
        with open(log_path, 'a', encoding='utf-8') as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {how} {final}  from {row['path']}\n")
        say(f'  Added {label}')
        if made and os.path.exists(source):
            os.remove(source)           # our own scratch .mp4 on the drive; the original file stays
    say(f'\nAdded {added} of {len(adds)}.  Logged in {log_path}.  The drive files were not touched; once Plex plays them, '
        f'--delete-in-plex removes those copies.')
    return added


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
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith('.')]       # our own .remux scratch folder is not a film folder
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
    parser.add_argument('--add-max-errors', type=int, default=0, metavar='N',
                        help='with --add-to-plex: also add films showing up to N minor decode errors (default 0)')
    parser.add_argument('--fix-lengths', action='store_true',
                        help='remux clean files whose clock is broken (into a .remux folder beside them) to measure their real length')
    parser.add_argument('--add-to-plex', action='store_true',
                        help='after --fix-lengths, put the clean complete films Plex lacks into Plex (asks you to type ADD)')
    parser.add_argument('--name', action='append', default=[], metavar='"PART=Title (Year)"',
                        help='name a film the script could not: part of its file name, =, the title and year; repeat for each file')
    args = parser.parse_args(argv)
    try:
        NAME_OVERRIDES[:] = parse_names(args.name)
    except ValueError as exc:
        print(exc)
        return 1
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
    if args.fix_lengths or args.add_to_plex:
        print('\nMeasuring real lengths of the clean files whose clock cannot be trusted ...')
        changed = fix_lengths(rows, server, movies_dir, ffmpeg=ffmpeg, ffprobe=ffprobe, max_errors=args.max_errors)
        print(f'\nReal length found for {len(changed)} file(s):')
        for row, was in changed:
            print(f"  {row['name']}: {row['minutes']:.0f} min now ({was} -> {row['verdict']}): {row['text']}")
        triage.save_cache(cache_path, cache)
    if args.add_to_plex:
        adds, skipped = plan_additions(rows, args.add_max_errors)
        for row, why in skipped:
            print(f"  Not added: {row['name']}: {why}")
        add_to_plex(adds, movies_dir, ffmpeg, ffprobe, os.path.join(config_dir, 'external_titles_added.log'), max_errors=args.add_max_errors)
        return 0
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
