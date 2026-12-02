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
    beside the holding folder's videos (never deleted); an episode already in Plex is not touched there: its held video(s) are MOVED to an ``Already in Plex`` folder (never deleted).  The rest stay held and
    are listed with Claude's evidence and runner-up so they can be checked by eye (then --accept with identify_episodes.py).
What leaves the Mac: transcripts and the episode list go to Claude.  Nothing is deleted or overwritten.
"""
import argparse
import json
import os
import shutil
import sys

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


def pick_filed(names, sizes):
    """Which of the repeats of one episode to file: the largest file (a cut-short copy is smaller), then the name."""
    return sorted(names, key=lambda n: (-sizes.get(n, 0), n))[0]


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
    parser.add_argument('--apply', action='store_true', help='file the sure ones in Plex')
    args = parser.parse_args(argv)

    from recording_agent import load_config, resolve_show_dir
    cfg = load_config(os.path.expanduser(args.config))
    folder = os.path.expanduser(args.holding)
    if not folder:
        tv_root = cfg.get('plex_tv_path', '/Volumes/Plex/TV Shows')
        base = str(cfg.get('needs_episode_path', '') or '') or os.path.join(os.path.dirname(tv_root.rstrip('/')), 'TV Needing Episode Info')
        folder = os.path.join(base, args.show)
    if not os.path.isdir(folder):
        print('No such folder:', folder)
        return 1
    files = sorted(n for n in os.listdir(folder) if n.lower().endswith(VIDEO_TYPES) and not n.startswith('.'))
    transcripts = se.load([folder])
    store = os.path.join(folder, ANSWERS)
    answers = {}
    if os.path.exists(store) and not args.redo:
        with open(store, encoding='utf-8') as handle:
            answers = json.load(handle)
    todo = [n for n in files if n in transcripts and n not in answers]
    print('%d video(s) held, %d with a transcript, %d already answered, %d to ask.' % (len(files), len(transcripts), len(answers), len(todo)))
    if args.limit:
        todo = todo[:args.limit]
    if todo:
        import shutil as _sh
        key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
        via = args.via
        if via == 'auto':
            via = 'cli' if _sh.which('claude') else ('api' if key else '')
        if not via or (via == 'api' and not key) or (via == 'cli' and not _sh.which('claude')):
            print('Neither the claude command nor ANTHROPIC_API_KEY is available (see the notes at the top of this file).')
            return 2
        model = args.model or ('sonnet' if via == 'cli' else ace.DEFAULT_MODEL)
        _year, tmdb = ne.load_tmdb(args.server, args.show)
        try:
            _y, omdb = ne.load_omdb(args.server, args.show, max_minutes=5)
        except Exception:
            omdb = []
        episodes = merge_episodes(tmdb, omdb)
        for i, name in enumerate(todo, 1):
            answer = ask_with_retry(lambda: (ace.ask_cli(model, args.show, episodes, transcripts[name]) if via == 'cli'
                                             else ace.ask(key, model, args.show, episodes, transcripts[name])))
            print('[%d/%d] %s -> %s' % (i, len(todo), name, answer.get('error') or '%s (%s)' % (ace.code(answer) or '?', answer.get('confidence', '?'))))
            if 'error' not in answer:
                answers[name] = answer
                with open(store, 'w', encoding='utf-8') as handle:
                    json.dump(answers, handle, indent=1)
    else:
        _year = ''
        episodes = []

    decided = decide({n: a for n, a in answers.items() if n in files}, transcripts)
    sizes = {n: os.path.getsize(os.path.join(folder, n)) for n in files}
    by_code = {}
    for name, d in decided.items():
        if d['status'] == 'sure':
            by_code.setdefault(d['code'], []).append(name)
    sure = {c: pick_filed(ns, sizes) for c, ns in by_code.items()}
    review = [n for n in files if n not in decided or decided[n]['status'] != 'sure']
    print('\n=== SURE: %d episode(s) from %d video(s) ===' % (len(sure), sum(len(v) for v in by_code.values())))
    for code in sorted(sure):
        print('  %s  %s%s' % (code, sure[code], '  (+%d repeat)' % (len(by_code[code]) - 1) if len(by_code[code]) > 1 else ''))
    print('\n=== TO CHECK BY EYE: %d video(s) ===' % len(review))
    for name in review:
        d = decided.get(name)
        if not d:
            print('  %s: not asked yet (no transcript or not answered)' % name)
            continue
        a = answers[name]
        print('  %s: %s - %s' % (name, d['code'] or '?', d['why']))
        print('      %s' % str(a.get('evidence', ''))[:200])
        if a.get('alternative'):
            print('      or: %s' % a['alternative'])
    if not args.apply:
        print('\nNothing was moved.  Run again with --apply to file the sure ones.')
        return 0

    year, tmdb = ne.load_tmdb(args.server, args.show)
    show_dir = resolve_show_dir(cfg.get('plex_tv_path', '/Volumes/Plex/TV Shows'), args.show, year)
    lookup = {'S%02dE%02d' % (int(e['season']), int(e['number'])): e for e in tmdb}
    filed = 0
    for code, name in sorted(sure.items()):
        ep = lookup.get(code)
        if not ep:
            print('SKIPPED (not in the episode list): %s %s' % (code, name))
            continue
        dest = os.path.join(show_dir, 'Season %02d' % int(ep['season']), ne.target_name(args.show, ep))
        if os.path.exists(dest):
            print('ALREADY IN PLEX: %s' % dest)
            aside = os.path.join(folder, 'Already in Plex')
            os.makedirs(aside, exist_ok=True)
            for extra in by_code[code]:
                shutil.move(os.path.join(folder, extra), os.path.join(aside, extra))
                print('   moved to Already in Plex (not deleted): %s' % extra)
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(os.path.join(folder, name), dest)
        filed += 1
        print('filed -> %s' % dest)
        for extra in by_code[code]:
            if extra != name:
                rep = os.path.join(folder, 'Repeats')
                os.makedirs(rep, exist_ok=True)
                shutil.move(os.path.join(folder, extra), os.path.join(rep, extra))
                print('   repeat kept in Repeats: %s' % extra)
    print('\nFiled %d episode(s).' % filed)
    return 0


if __name__ == '__main__':
    sys.exit(main())
