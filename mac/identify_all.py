#!/usr/bin/env python3
"""Identify EVERY held episode of a show in one go: ask Claude about each, cross-check repeats, file only the sure ones.

Run on the Mac mini (needs the ``claude`` command signed in, or ANTHROPIC_API_KEY, like ask_claude_episode.py):
    python3 ~/EPG-Manager/mac/identify_all.py --show "Everybody Loves Raymond"            # asks, prints the report, moves nothing
    python3 ~/EPG-Manager/mac/identify_all.py --show "Everybody Loves Raymond" --apply    # also files the sure ones in Plex

How it decides (a guess is never filed on one answer alone):
  * Claude's answers are kept in ``.claude_answers.json`` in the holding folder, so a stopped run carries on where it was
    and a second run asks nothing new.  ``--redo`` asks again.  ``--limit N`` asks about only N new videos (to try it).
  * Videos that Claude calls the SAME episode are compared by what is said (similar_episodes: a repeat scores 0.8+).
    All alike = repeats, which support each other.  Unlike (under 0.7) = a conflict: none of them is filed.
  * SURE = Claude said "high" and there is no conflict, or "medium" and a repeat of it was said "high".
  * ``--apply`` files each sure episode once in ``<TV>/<Show>/Season NN/``; extra repeats are MOVED to a ``Repeats`` folder
    beside the holding folder's videos ; an episode already in Plex is not touched there: its held video(s) are MOVED to an ``Already in Plex`` folder.  Those duplicates (and ``Repeats``) are DELETED after ``--keep-days`` days (default 7, 0 keeps them), but only when the Plex copy still exists and is not smaller than the duplicate; each deletion is logged in ``duplicates_deleted.log``.  The rest stay held and
    are listed with Claude's evidence and runner-up so they can be checked by eye (then --accept with identify_episodes.py).
What leaves the Mac: transcripts and the episode list go to Claude.  Nothing is deleted or overwritten.
"""
import argparse
import json
import os
import re
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from episode_match import merge_episodes  # noqa: E402
import ask_claude_episode as ace  # noqa: E402
import name_episodes as ne  # noqa: E402
import similar_episodes as se  # noqa: E402

VIDEO_TYPES = ('.mp4', '.mkv', '.m4v')
SAME = 0.8          # speech similarity at or above this: the same episode
DIFFERENT = 0.7     # below this: not the same episode
ANSWERS = '.claude_answers.json'


def decide(answers, transcripts):
    """{name: {'code', 'status', 'why'}} from {name: answer}.  status: sure / repeat-of-sure / review / none."""
    vectors = {n: se.vector(transcripts.get(n, '')) for n in answers}
    groups = {}
    for name, answer in answers.items():
        code = ace.code(answer) if 'error' not in answer else ''
        if code:
            groups.setdefault(code, []).append(name)
    out = {n: {'code': '', 'status': 'none', 'why': str(a.get('error') or 'no answer')[:120]} for n, a in answers.items()}
    for code, names in groups.items():
        names = sorted(names)
        sim = lambda a, b: se.cosine(vectors[a], vectors[b])
        # Videos given the same episode that say the same things form a cluster (repeats of each other).
        clusters = []
        for name in names:
            for cluster in clusters:
                if any(sim(name, other) >= SAME for other in cluster):
                    cluster.append(name)
                    break
            else:
                clusters.append([name])
        clusters.sort(key=len, reverse=True)
        trusted = clusters[0] if len(clusters[0]) > 1 and (len(clusters) == 1 or len(clusters[1]) < len(clusters[0])) else []
        if len(names) == 1:
            trusted = names
        for name in names:
            conf = str(answers[name].get('confidence', '')).lower()
            if len(names) > 1 and name not in trusted:
                low = min(sim(name, other) for other in names if other != name)
                status, why = 'review', 'does not match the other videos given %s (lowest %.2f)' % (code, low)
            elif conf == 'high':
                status, why = 'sure', 'high confidence' + (' and %d repeat(s) agree' % (len(trusted) - 1) if len(trusted) > 1 else '')
            elif conf == 'medium' and any(str(answers[n].get('confidence', '')).lower() == 'high' for n in trusted if n != name):
                status, why = 'sure', 'medium, but a repeat of it was high'
            else:
                status, why = 'review', 'confidence %s' % (conf or '?')
            out[name] = {'code': code, 'status': status, 'why': why}
    return out


def ask_with_retry(ask_once, tries=3):
    """Ask again when the answer was not usable JSON (Claude sometimes puts an unescaped quote in its evidence)."""
    answer = {}
    for _ in range(tries):
        answer = ask_once()
        if 'error' not in answer or 'JSON' not in str(answer.get('error')):
            break
    return answer


def parse_accept(text):
    """{'2026-11-28_1503': 'S07E02'} from '2026-11-28_1503=S07E02,2026-12-01_0517=S05E09'."""
    found = {}
    for part in [p for p in str(text or '').split(',') if p.strip()]:
        stamp, _eq, code = part.strip().partition('=')
        code = code.strip().upper()
        if not re.fullmatch(r'S\d{2}E\d{2}', code) or not stamp.strip():
            raise ValueError('use STAMP=SxxEyy, for example 2026-11-28_1503=S07E02 (got %r)' % part)
        found[stamp.strip()] = code
    return found


def apply_accepted(decided, files, accepted):
    """Mark the videos with these stamps as sure with the episode you checked by eye.  Returns the stamps not found."""
    missing = []
    for stamp, code in accepted.items():
        names = [n for n in files if ace.stamp_of(n) == stamp]
        if not names:
            missing.append(stamp)
        for name in names:
            decided[name] = {'code': code, 'status': 'sure', 'why': 'accepted by you'}
    return missing


def pick_filed(names, sizes):
    """Which of the repeats of one episode to file: the largest file (a cut-short copy is smaller), then the name."""
    return sorted(names, key=lambda n: (-sizes.get(n, 0), n))[0]


def find_claude():
    """The path of the ``claude`` command, or ''.  The recorder runs from launchd with a short PATH, so the usual places are
    searched too (``~/.local/bin`` is where it installs by default)."""
    found = shutil.which('claude')
    if found:
        return found
    for folder in ('~/.local/bin', '/opt/homebrew/bin', '/usr/local/bin', '~/.claude/local'):
        path = os.path.join(os.path.expanduser(folder), 'claude')
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return ''


def holding_for(cfg, show, holding=''):
    folder = os.path.expanduser(holding)
    if not folder:
        tv_root = cfg.get('plex_tv_path', '/Volumes/Plex/TV Shows')
        base = str(cfg.get('needs_episode_path', '') or '') or os.path.join(os.path.dirname(tv_root.rstrip('/')), 'TV Needing Episode Info')
        folder = os.path.join(base, show)
    return folder


DUPLICATES = '.duplicates.json'          # in the holding folder: which Plex copy each moved-aside duplicate is a copy of
DUPLICATES_LOG = 'duplicates_deleted.log'


def read_duplicates(folder):
    try:
        with open(os.path.join(folder, DUPLICATES), encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_duplicates(folder, data):
    with open(os.path.join(folder, DUPLICATES), 'w', encoding='utf-8') as handle:
        json.dump(data, handle, indent=1)


def adopt_duplicates(folder, answers, lookup, show_dir, show, entries, now):
    """Duplicates moved aside before this record existed: if Claude's answer names an episode whose Plex copy is there,
    start their clock now (so they are deleted ``keep-days`` from now, not at once)."""
    for sub in ('Already in Plex', 'Repeats'):
        place = os.path.join(folder, sub)
        if not os.path.isdir(place):
            continue
        for name in os.listdir(place):
            key = sub + '/' + name
            if key in entries or not name.lower().endswith(VIDEO_TYPES) or name.startswith('.'):
                continue
            ep = lookup.get(ace.code(answers.get(name) or {}))
            if not ep:
                continue
            plex = os.path.join(show_dir, 'Season %02d' % int(ep['season']), ne.target_name(show, ep))
            if os.path.isfile(plex):
                entries[key] = {'plex': plex, 'moved': now}


def prune_duplicates(folder, keep_days, now=None, say=print):
    """Delete the duplicates moved aside at least ``keep_days`` days ago.

    A duplicate is deleted only when its Plex copy still exists and the duplicate is not clearly bigger (a longer or
    better copy is kept and reported).  Each deletion is logged.  Returns {'deleted': n, 'bytes': n, 'kept_larger': [...]}.
    """
    now = time.time() if now is None else now
    out = {'deleted': 0, 'bytes': 0, 'kept_larger': []}
    if not keep_days:
        return out
    entries = read_duplicates(folder)
    for key in sorted(entries):
        entry = entries[key]
        path = os.path.join(folder, key)
        if not os.path.isfile(path):
            del entries[key]                         # already gone (you removed it): forget it
            continue
        if now - float(entry.get('moved') or now) < keep_days * 86400:
            continue
        plex = str(entry.get('plex') or '')
        if not os.path.isfile(plex):
            continue                                 # the Plex copy is not there: never delete the only copy
        size, plex_size = os.path.getsize(path), os.path.getsize(plex)
        if size > plex_size * 1.1:
            out['kept_larger'].append(key)           # this copy is bigger than the one in Plex: look at it before it goes
            continue
        os.remove(path)
        out['deleted'] += 1
        out['bytes'] += size
        del entries[key]
        say('deleted duplicate (%d days old, the Plex copy is there): %s' % (keep_days, key))
        try:
            with open(os.path.join(folder, DUPLICATES_LOG), 'a', encoding='utf-8') as log:
                log.write('%s deleted %s (%d MB); Plex copy: %s\n'
                          % (time.strftime('%Y-%m-%d %H:%M', time.localtime(now)), key, size // 1000000, plex))
        except OSError:
            pass
    write_duplicates(folder, entries)
    return out


def run(show, folder, cfg, server, apply_it=False, model='', via='auto', limit=0, redo=False, say=print, accept=None,
        prune_days=0):
    """Ask about every held video not yet answered, decide, and (apply_it) file the sure ones.

    Returns {'code': 0 ok / 1 no folder / 2 no way to ask, 'asked', 'filed', 'already', 'review', 'error'}; ``say`` gets
    the report lines.  Nothing is deleted or overwritten.
    """
    from recording_agent import resolve_show_dir
    result = {'code': 0, 'asked': 0, 'filed': 0, 'already': 0, 'review': 0, 'error': '', 'outcomes': {},
              'deleted': 0, 'kept_larger': []}
    if not os.path.isdir(folder):
        say('No such folder: %s' % folder)
        result['code'] = 1
        return result
    files = sorted(n for n in os.listdir(folder) if n.lower().endswith(VIDEO_TYPES) and not n.startswith('.'))
    transcripts = se.load([folder])
    store = os.path.join(folder, ANSWERS)
    answers = {}
    if os.path.exists(store) and not redo:
        with open(store, encoding='utf-8') as handle:
            answers = json.load(handle)
    todo = [n for n in files if n in transcripts and n not in answers]
    say('%d video(s) held, %d with a transcript, %d already answered, %d to ask.' % (len(files), len(transcripts), len(answers), len(todo)))
    if limit:
        todo = todo[:limit]
    if todo:
        key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
        claude = find_claude()
        if via == 'auto':
            via = 'cli' if claude else ('api' if key else '')
        if not via or (via == 'api' and not key) or (via == 'cli' and not claude):
            say('Neither the claude command nor ANTHROPIC_API_KEY is available (see the notes at the top of identify_all.py).')
            result.update({'code': 2, 'error': 'the claude command was not found'})
            return result
        ace.CLAUDE = claude or 'claude'
        model = model or ('sonnet' if via == 'cli' else ace.DEFAULT_MODEL)
        _year, tmdb = ne.load_tmdb(server, show)
        try:
            _y, omdb = ne.load_omdb(server, show, max_minutes=5)
        except Exception:
            omdb = []
        episodes = merge_episodes(tmdb, omdb)
        for i, name in enumerate(todo, 1):
            answer = ask_with_retry(lambda: (ace.ask_cli(model, show, episodes, transcripts[name]) if via == 'cli'
                                             else ace.ask(key, model, show, episodes, transcripts[name])))
            say('[%d/%d] %s -> %s' % (i, len(todo), name, answer.get('error') or '%s (%s)' % (ace.code(answer) or '?', answer.get('confidence', '?'))))
            if 'error' not in answer:
                answers[name] = answer
                result['asked'] += 1
                with open(store, 'w', encoding='utf-8') as handle:
                    json.dump(answers, handle, indent=1)
            elif str(answer['error']).startswith(('claude stopped', 'could not run claude', 'the API answered', 'could not reach')):
                result['error'] = str(answer['error'])[:200]      # a limit or an outage: stop here, the rest wait for next time
                break

    decided = decide({n: a for n, a in answers.items() if n in files}, transcripts)
    for stamp in apply_accepted(decided, files, accept or {}):
        say('NOTE: no held video has the stamp %s' % stamp)
    sizes = {n: os.path.getsize(os.path.join(folder, n)) for n in files}
    by_code = {}
    for name, d in decided.items():
        if d['status'] == 'sure':
            by_code.setdefault(d['code'], []).append(name)
    sure = {c: pick_filed(ns, sizes) for c, ns in by_code.items()}
    review = [n for n in files if n not in decided or decided[n]['status'] != 'sure']
    result['review'] = len(review)
    for name in review:                      # what we know about a video that stays held
        d = decided.get(name)
        result['outcomes'][name] = {'state': 'held', 'code': d['code'] if d else '', 'title': ''}
    say('\n=== SURE: %d episode(s) from %d video(s) ===' % (len(sure), sum(len(v) for v in by_code.values())))
    for code in sorted(sure):
        say('  %s  %s%s' % (code, sure[code], '  (+%d repeat)' % (len(by_code[code]) - 1) if len(by_code[code]) > 1 else ''))
    say('\n=== TO CHECK BY EYE: %d video(s) ===' % len(review))
    for name in review:
        d = decided.get(name)
        if not d:
            say('  %s: not asked yet (no transcript or not answered)' % name)
            continue
        a = answers[name]
        say('  %s: %s - %s' % (name, d['code'] or '?', d['why']))
        say('      %s' % str(a.get('evidence', ''))[:200])
        if a.get('alternative'):
            say('      or: %s' % a['alternative'])
    if not apply_it:
        say('\nNothing was moved.  Run again with --apply to file the sure ones.')
        return result

    year, tmdb = ne.load_tmdb(server, show)
    show_dir = resolve_show_dir(cfg.get('plex_tv_path', '/Volumes/Plex/TV Shows'), show, year)
    lookup = {'S%02dE%02d' % (int(e['season']), int(e['number'])): e for e in tmdb}
    dups = {}
    for code, name in sorted(sure.items()):
        ep = lookup.get(code)
        if not ep:
            say('SKIPPED (not in the episode list): %s %s' % (code, name))
            continue
        dest = os.path.join(show_dir, 'Season %02d' % int(ep['season']), ne.target_name(show, ep))
        if os.path.exists(dest):
            say('ALREADY IN PLEX: %s' % dest)
            aside = os.path.join(folder, 'Already in Plex')
            os.makedirs(aside, exist_ok=True)
            for extra in by_code[code]:
                shutil.move(os.path.join(folder, extra), os.path.join(aside, extra))
                dups['Already in Plex/' + extra] = {'plex': dest, 'moved': time.time()}
                result['already'] += 1
                result['outcomes'][extra] = {'state': 'already', 'code': code, 'title': ep.get('name') or ''}
                say('   moved to Already in Plex (not deleted): %s' % extra)
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(os.path.join(folder, name), dest)
        result['filed'] += 1
        result['outcomes'][name] = {'state': 'filed', 'code': code, 'title': ep.get('name') or ''}
        say('filed -> %s' % dest)
        for extra in by_code[code]:
            if extra != name:
                result['outcomes'][extra] = {'state': 'repeat', 'code': code, 'title': ep.get('name') or ''}
                rep = os.path.join(folder, 'Repeats')
                os.makedirs(rep, exist_ok=True)
                shutil.move(os.path.join(folder, extra), os.path.join(rep, extra))
                dups['Repeats/' + extra] = {'plex': dest, 'moved': time.time()}
                say('   repeat kept in Repeats: %s' % extra)
    say('\nFiled %d episode(s).' % result['filed'])
    entries = read_duplicates(folder)
    entries.update(dups)
    adopt_duplicates(folder, answers, lookup, show_dir, show, entries, time.time())
    write_duplicates(folder, entries)
    if prune_days:
        gone = prune_duplicates(folder, prune_days, say=say)
        result['deleted'], result['kept_larger'] = gone['deleted'], gone['kept_larger']
        for key in gone['kept_larger']:
            say('KEPT (bigger than the Plex copy, look at it): %s' % key)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--show', required=True)
    parser.add_argument('--server', default='http://192.168.1.176:5001')
    parser.add_argument('--config', default='~/EPG-Manager/recording_agent.json')
    parser.add_argument('--holding', default='', help='the holding folder of this show (default: found from the config)')
    parser.add_argument('--model', default='')
    parser.add_argument('--via', choices=['auto', 'cli', 'api'], default='auto')
    parser.add_argument('--limit', type=int, default=0, help='ask about at most N videos not yet answered')
    parser.add_argument('--redo', action='store_true', help='ask again about videos already answered')
    parser.add_argument('--accept', default='', help='videos you checked by eye, filed as that episode: 2026-11-28_1503=S07E02,...')
    parser.add_argument('--keep-days', type=int, default=7, help='delete duplicates moved aside this many days ago (0 keeps them)')
    parser.add_argument('--apply', action='store_true', help='file the sure ones in Plex')
    args = parser.parse_args(argv)
    try:
        accept = parse_accept(args.accept)
    except ValueError as exc:
        print(exc)
        return 2
    from recording_agent import load_config
    cfg = load_config(os.path.expanduser(args.config))
    folder = holding_for(cfg, args.show, args.holding)
    return run(args.show, folder, cfg, args.server, args.apply, args.model, args.via, args.limit, args.redo, accept=accept,
               prune_days=args.keep_days)['code']


if __name__ == '__main__':
    sys.exit(main())
