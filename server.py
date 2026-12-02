#!/usr/bin/env python3
"""EPG Manager Web — Guide · Recommendations · Channels · Schedule · Conversions"""
import functools
import html as _html
import unicodedata
import faulthandler, glob, hashlib, hmac, json, os, re, secrets, shutil, signal, sqlite3, subprocess, threading, time, uuid
from bisect import bisect_left
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from flask import Flask, jsonify, render_template_string, request

# Diagnostic: `kill -USR1 <server pid>` writes every thread's stack to the log, which
# shows which background job is holding a stuck database lock.
try:
    faulthandler.register(signal.SIGUSR1, all_threads=True)
except (AttributeError, ValueError, OSError):
    pass

def _build_version():
    """Show the deployed revision so the web header cannot go stale."""
    try:
        revision = subprocess.check_output(
            ['git', 'rev-parse', '--short', 'HEAD'],
            cwd=os.path.dirname(os.path.abspath(__file__)), text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        revision = ''
    return f"v20261106b{('-' + revision) if revision else ''}"

# Shown in the dashboard header.  Bump it with every change: "v" + the date + a letter
# (a, b, c ...) for the change that day; the letter starts again at "a" on a new day.
VERSION = "v20261202a"

app = Flask(__name__)

# Every recording gets a short cushion for slightly late programme changes.
# Sports get a much larger, planned cushion because a game can go to overtime.
# The sports cushion is stored in the booking's stop time, rather than added
# only when FFmpeg starts, so source-conflict checks can see it in advance.
RECORDING_TAIL_SECONDS = 45
SPORTS_OVERTIME_CUSHION_SECONDS = 90 * 60

BASE_DIR = os.path.abspath(
    os.environ.get('EPG_BASE_DIR', os.path.expanduser('~/epg'))
)

# Always create the recordings table on startup, regardless of how Flask is launched
def _bootstrap():
    try:
        import sqlite3 as _sq3, os as _os, json as _js
        _cfg_path = _os.path.join(BASE_DIR, 'epg_config.json')
        _cfg = _js.load(open(_cfg_path)) if _os.path.exists(_cfg_path) else {}
        _db  = _cfg.get('guide_db_path', _os.path.join(BASE_DIR, 'guide.db'))
        _os.makedirs(_os.path.dirname(_db), exist_ok=True)
        ensure_guide_db(_db)
        _c   = _sq3.connect(_db)
        _c.execute('''CREATE TABLE IF NOT EXISTS recordings (
            rec_id TEXT PRIMARY KEY, title TEXT, channel TEXT, channel_id TEXT,
            start_ts REAL, stop_ts REAL, start_time TEXT,
            status TEXT DEFAULT "queued", failure_reason TEXT, file TEXT,
            created_at TEXT, backend TEXT DEFAULT "local", stream_id TEXT,
            agent_id TEXT, lease_until REAL, heartbeat_at REAL, updated_at TEXT,
            episode_title TEXT, season_num INTEGER, episode_num INTEGER,
            is_series INTEGER DEFAULT 0, auto_upgrade INTEGER DEFAULT 0,
            quality_decision TEXT, result_json TEXT)''')
        for _col, _typedef in [
                ('backend', 'TEXT DEFAULT "local"'), ('stream_id', 'TEXT'),
                ('agent_id', 'TEXT'), ('lease_until', 'REAL'),
                ('heartbeat_at', 'REAL'), ('updated_at', 'TEXT'),
                ('quality_decision', 'TEXT'), ('result_json', 'TEXT'),
                ('episode_title', 'TEXT'), ('season_num', 'INTEGER'), ('episode_num', 'INTEGER'),
                ('is_series', 'INTEGER DEFAULT 0'), ('auto_upgrade', 'INTEGER DEFAULT 0'),
                ('stream_provider', "TEXT DEFAULT 'primestreams'"),
                ('stream_extension', "TEXT DEFAULT 'ts'"),
                ('guide_stop_ts', 'REAL'),
                ('overtime_cushion_seconds', 'INTEGER DEFAULT 0'),
                ('private', 'INTEGER DEFAULT 0'),
            ('origin', 'TEXT'), ('origin', 'TEXT')]:
            try:
                _c.execute(f'ALTER TABLE recordings ADD COLUMN {_col} {_typedef}')
            except _sq3.OperationalError as _e:
                if 'duplicate column name' not in str(_e).lower():
                    raise
        # Migrate guide table — add episode columns if missing (safe no-op if already present)
        for _col, _typedef in [('episode_title', 'TEXT'), ('season_num', 'INTEGER'), ('episode_num', 'INTEGER'), ('prog_type', 'TEXT'),
                               ('year', 'TEXT'), ('program_id', 'TEXT')]:
            try:
                _c.execute(f'ALTER TABLE guide ADD COLUMN {_col} {_typedef}')
            except Exception:
                pass
        _c.commit(); _c.close()
        print('[bootstrap] recordings table ready')
    except Exception as _e:
        print(f'[bootstrap] recordings table ERROR: {_e}')
app.secret_key = os.urandom(24)

CONFIG_FILE      = os.path.join(BASE_DIR, 'epg_config.json')
SCHEDULE_FILE    = os.path.join(BASE_DIR, 'epg_schedule.json')
WATCHLIST_FILE   = os.path.join(BASE_DIR, 'epg_watchlist.json')

# ── Config ────────────────────────────────────────────────────────────────────

def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE) as f:
            return json.load(f)
    return {
        'guide_path':    '/Volumes/EPG/guide/guide.xml',
        'guide_db_path': os.path.join(BASE_DIR, 'guide.db'),
        'db_path':       '/Volumes/EPG/Movies.db',
        'timezone':      'America/New_York',
        'ts_input':      os.path.expanduser('~/Movies'),
        'ts_output':     os.path.expanduser('~/Movies/Converted'),
        'sd_user':       '',
        'sd_pass':       '',
        'epg_url':       'http://primestreams.tv:826/',
        'epg_user':      '',
        'epg_pass':      '',
        'plex_path':     '/Volumes/Plex/Movies',
        'rec_path':      os.path.expanduser('~/Movies/Recordings'),
        'recording_backend': 'local',
        'recording_agent_token': '',
    }

def save_config(cfg):
    os.makedirs(BASE_DIR, exist_ok=True)
    with open(CONFIG_FILE, 'w') as f:
        json.dump(cfg, f, indent=2)

# ── Schedule ──────────────────────────────────────────────────────────────────

def load_schedule():
    if os.path.exists(SCHEDULE_FILE):
        with open(SCHEDULE_FILE) as f:
            return json.load(f)
    return []

def save_schedule(s):
    with open(SCHEDULE_FILE, 'w') as f:
        json.dump(s, f, indent=2)

# ── Watchlist ─────────────────────────────────────────────────────────────────

def load_watchlist():
    if os.path.exists(WATCHLIST_FILE):
        with open(WATCHLIST_FILE) as f:
            return json.load(f)
    return []

def save_watchlist(wl):
    with open(WATCHLIST_FILE, 'w') as f:
        json.dump(wl, f, indent=2)

# ── Movies.db ────────────────────────────────────────────────────────────────

def _channel_match_base(value):
    """Normalize a channel name without treating distinct feeds as aliases.

    In particular, Paramount+ with Showtime is not interchangeable with a
    provider's generic Showtime feed.  Collapsing those names caused guide
    airings to be captured from the wrong live stream, which is worse than
    leaving an airing unavailable until we have a verified mapping.
    """
    # Xtream providers frequently prefix names as "US| HBO HD".  The region
    # label is not part of the channel's identity and prevents a clean match
    # against the existing Schedules Direct guide otherwise.
    value = re.sub(r'^\s*(?:US|USA)\s*[|:/-]\s*', '', value or '', flags=re.I)
    base = re.sub(r'[^a-z0-9]', '', value.lower())
    if base.startswith('sho2'):
        base = 'showtime2' + base[4:]
    geographic = ''
    if base.endswith('pacific'):
        base = base[:-7]
        geographic = 'west'
    changed = True
    while changed:
        changed = False
        for suffix in ('us', 'uk', 'za', 'ca', 'au', 'uhd', 'hd', 'sd'):
            if base.endswith(suffix) and len(base) > len(suffix) + 2:
                base = base[:-len(suffix)]
                changed = True
                break
    base += geographic
    # These are the provider's established short IDs for the branded Movie
    # Channel feeds.  Schedules Direct spells the same networks out in full.
    # Treat only these exact, unambiguous forms as aliases; broad fuzzy
    # matching is deliberately avoided because it caused wrong-program plays.
    return {
        'themoviechannel': 'tmc',
        'themoviechannelwest': 'tmcwest',
        'themoviechannelextra': 'tmcxtra',
        'themoviechannelextrawest': 'tmcxtrawest',
        # These are established provider XMLTV IDs, not fuzzy guesses.  The
        # SD guide uses the current public network names while the provider
        # retains its original internal channel IDs.
        'cinemaxaction': 'actionmax',
        'cinemaxactionwest': 'actionmaxwest',
        'cinemaxhits': 'moremax',
        'cinemaxhitswest': 'moremaxwest',
        'hbodrama': 'hbosignature',
        # HBO Drama's west feed reports an ambiguous provider ID.  Do not
        # add it until that source has identified itself consistently.
        'hbomovies': 'hbozone',
        'hbomovieswest': 'hbozonewest',
    }.get(base, base)


def _same_linear_channel_name(left, right):
    """Return whether two display names are the same verified linear feed.

    The aliases in ``_channel_match_base`` cover only verified provider IDs.
    Paramount+ with Showtime is the current name of the Showtime linear
    channel; bridge only that exact east/west rebrand, never a broad fuzzy
    Paramount/Showtime match.
    """
    left_base = _channel_match_base(left)
    right_base = _channel_match_base(right)
    if left_base == right_base:
        return True
    return (left_base, right_base) in {
        ('paramountwithshowtime', 'showtime'),
        ('showtime', 'paramountwithshowtime'),
        ('paramountwithshowtimewest', 'showtimewest'),
        ('showtimewest', 'paramountwithshowtimewest'),
    }


def _authority_id_matches(channel_id, epg_channel_id, provider_name=''):
    """Allow an exact provider ID or a verified, same-name rebrand."""
    if not epg_channel_id or str(epg_channel_id) == str(channel_id):
        return True
    # Some providers retain a former XMLTV ID after a network rebrand.  A
    # matching human name (CINEMAX CLASSICS ↔ cinemaxclassics.us) is safe.
    return bool(provider_name and
                _channel_match_base(channel_id) == _channel_match_base(provider_name))


def _primestream_authoritative_channel(channel_id, stream_id, guide_name=''):
    """Return whether a stored PrimeStreams stream is safe for this guide ID.

    Provider display labels are not reliable identifiers: one stream labelled
    ``CINEMAX CLASSICS`` identified itself as ``5starmax.us`` and played the
    wrong channel.  When the provider supplies its XMLTV channel ID, use it
    as the source of truth and reject a conflicting legacy/name mapping.
    """
    try:
        db_path = _guide_db_path()
        now = time.time()
        cached = _provider_stream_authority_cache
        if cached['path'] != db_path or now - cached['loaded_at'] >= 300:
            conn = sqlite3.connect(db_path)
            rows = conn.execute('''SELECT stream_id, epg_channel_id, provider_name
                                   FROM provider_stream_authority
                                   WHERE provider='primestreams' ''').fetchall()
            conn.close()
            cached.update({
                'path': db_path, 'loaded_at': now,
                'by_stream': {str(row[0]): (str(row[1]), str(row[2] or '')) for row in rows},
            })
        authority = cached['by_stream'].get(str(stream_id))
        if not authority:
            return True
        epg_channel_id, provider_name = authority
        # Numeric Schedules Direct station IDs cannot be compared directly.
        # Compare the guide display name to the provider's *authoritative
        # XMLTV ID*, never just its display label.  A prior provider labelled
        # a 5StarMax stream "CINEMAX CLASSICS" while serving the wrong feed;
        # trusting that label is what caused wrong-program playback.
        return (_authority_id_matches(channel_id, epg_channel_id, provider_name)
                or bool(guide_name and
                        _same_linear_channel_name(guide_name, epg_channel_id)))
    except Exception:
        # Older databases can still use their existing mapping until the next
        # provider refresh records authoritative IDs.
        return True


def _invalidate_provider_stream_authority_cache():
    _provider_stream_authority_cache.update({'path': '', 'loaded_at': 0, 'by_stream': {}})

def _is_premium_channel(name):
    """Networks normally treated as premium in the Favorites guide section."""
    normalized = _channel_match_base(name)
    premium_prefixes = (
        'hbo', 'showtime', 'starz', 'encore', 'cinemax', 'mgm', 'epix',
        # Cinemax Action and Cinemax Hits are matched under their original network names.
        'actionmax', 'moremax',
        # Showtime's own channels, as the guide abbreviates them ("SHO x BET", "SHO Extreme").  Not a bare "sho":
        # that would take in shopping channels.
        'shoxbet', 'shoextreme', 'shonext', 'shoshowcase', 'shofamilyzone', 'showomen',
        # This is the premium Paramount+ with Showtime linear feed.  Do not
        # use a broad "paramount" prefix: Paramount Network is ad-supported.
        'paramountwithshowtime',
        # Sky Cinema is a premium movie service too.  Treat it the same as
        # HBO/Showtime so its ad-free movie airings can be recorded/upgraded.
        'skycinema',
        # PrimeStreams movie feeds that carry uninterrupted films, despite
        # not being branded as a traditional US premium network.
        'screenpix', 'hollywoodsuite',
    )
    return normalized.startswith(premium_prefixes)


def _is_premium_favorite_channel(name):
    """Which group a starred channel sits in on the guide's Favorites list (display only).

    Premium networks, plus Flix, The Movie Channel and the Encore family's Indieplex/Movieplex/Retroplex, which the
    owner keeps with them.  This does NOT make those channels "premium" for recording choices or the Premium movies view.
    """
    base = _channel_match_base(name)
    return (_is_premium_channel(name) or base in ('flix', 'flixwest')
            or base.startswith(('indieplex', 'movieplex', 'retroplex', 'tmc', 'themoviechannel')))


# Commercial-free channels that are not "premium" in the Favorites sense: Flix and The Movie
# Channel (Showtime's sister networks), TCM, and Crave's premium channels.
_COMMERCIAL_FREE_EXTRA_PREFIXES = ('flix', 'themoviechannel', 'tmc', 'tcm', 'turnerclassicmovies', 'crave',
                                   'indieplex', 'movieplex', 'retroplex')      # the Starz Encore family's ad-free plex channels


def _is_commercial_free_channel(name):
    """Channels we can reliably treat as commercial-free for movie recording."""
    return _is_premium_channel(name) or _channel_match_base(name).startswith(_COMMERCIAL_FREE_EXTRA_PREFIXES)


def _is_rerecord_channel(name):
    """May a film we already have be recorded again from this channel?

    Only from a commercial-free channel that is not an explicitly non-English feed: a
    second copy from an ad-supported or foreign channel is not wanted.
    """
    return _is_commercial_free_channel(name) and not _is_foreign_recording_feed(name)


def _is_premium_movie_channel(name):
    """Premium, commercial-free movie networks for the Eaglecast premium view."""
    return _is_premium_channel(name)


def _guide_program_matches_content(program, content):
    """Return whether a guide programme belongs in a user-facing content view.

    Guide suppliers are not perfectly consistent about categories, so these
    checks intentionally accept the common variants instead of relying on a
    single provider-specific label.  ``premium_movies`` is handled as a
    channel filter by ``api_guide`` because it means premium movie networks,
    not merely programmes tagged as movies.
    """
    if not content or content in ('all', 'premium_movies', 'non_english', 'adult', 'local'):     # the last three are channel views in api_guide
        return True
    category = str(program.get('category') or '').lower()
    prog_type = str(program.get('prog_type') or '').upper()
    text = f'{category} {program.get("title") or ""}'.lower()
    if content == 'movies':
        return prog_type == 'MV' or bool(re.search(r'\b(movie|movies|film|cinema)\b', category))
    if content == 'sports':
        return bool(re.search(r'\b(sport|nfl|nba|wnba|mlb|nhl|nca[ab]|football|baseball|basketball|hockey|soccer|golf|tennis|wrestling|ufc|mma|boxing|racing|nascar|formula)\b', text))
    sport_filters = {
        'sports_football':   r'\b(football|nfl|ncaaf|college football|cfb|super bowl)\b',
        'sports_basketball': r'\b(basketball|nba|wnba|ncaab|march madness)\b',
        'sports_baseball':   r'\b(baseball|mlb|minor league baseball)\b',
        'sports_golf':       r'\b(golf|pga|lpga)\b',
        'sports_hockey':     r'\b(hockey|nhl|ahl)\b',
        'sports_soccer':     r'\b(soccer|mls|premier league|champions league|serie a|bundesliga)\b',
        'sports_tennis':     r'\b(tennis|atp|wta)\b',
        'sports_racing':     r'\b(racing|nascar|formula 1|indycar|motogp)\b',
    }
    if content in sport_filters:
        return bool(re.search(sport_filters[content], text))
    if content == 'news':
        return bool(re.search(r'\b(news|weather|politic|business news)\b', text))
    if content == 'docs':
        return bool(re.search(r'\b(documentary|history|nature|science|biography|docuseries)\b', text))
    if content == 'reality':
        return bool(re.search(r'\b(reality|game show|talk show|talk)\b', text))
    if content == 'tv':
        # Series and episodic programming normally carries an episode marker.
        # Keep broad TV categories too, while excluding the dedicated views.
        return (prog_type in {'EP', 'SH'} or program.get('season_num') is not None
                or bool(re.search(r'\b(tv|series|drama|comedy|scripted|children|animation)\b', category)))
    return True


def _is_foreign_recording_feed(name):
    """Exclude clearly non-English feeds from every new recording choice.

    This intentionally keys off explicit language/region labels in a channel
    name.  It does not guess from a show's title, and does not reject ordinary
    English-language Canadian or US regional feeds.
    """
    return bool(re.search(
        r'\b(?:latino|latina|latam|latin america|español|espanol|spanish|'
        r'french|français|francais|german|deutsch|italian|italiano|'
        r'portuguese|português|portugues|brazilian|arabic|hindi|punjabi|'
        r'urdu|chinese|mandarin|cantonese|korean|japanese|vietnamese|'
        r'tagalog|filipino|russian|polish|greek|turkish)\b',
        name or '', re.I))


_NON_LATIN_SCRIPT = re.compile(r'[\u0400-\u06ff\u0750-\u077f\u0900-\u0dff\u0e00-\u0eff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]')
_FOREIGN_NETWORKS = re.compile(
    r'(?:telemundo|univision|unimas|unim\u00e1s|galavision|azteca|abs-?cbn|tv globo|record tv|zee tv|cctv)', re.I)


# Over-the-air stations of the Cincinnati market, for the "Local channels" view.  Edit this list to follow a move.
LOCAL_CALL_SIGNS = ('wcpo', 'wkrc', 'wlwt', 'wxix', 'wcet', 'wpto', 'wstr')

DEFAULT_LOCAL_ZIP = '45202'      # Cincinnati


def _base_call_sign(sign):
    """WCPO-DT, WCPODT, WCPO-DT2 and WCPO all give wcpo; a four-letter sign such as WGTV is left whole."""
    text = str(sign or '').lower().strip()
    base = re.split(r'[-_ /]', text)[0]
    base = re.sub(r'[^a-z0-9]', '', base)
    if len(base) > 4:
        base = re.sub(r'\d+$', '', base)
        if len(base) > 4 and base.endswith(('dt', 'hd', 'ld', 'cd', 'lp')):
            base = base[:-2]
    return base


def _local_regex(call_signs):
    signs = sorted({b for b in (_base_call_sign(c) for c in call_signs if c) if b}, key=len, reverse=True)
    if not signs:
        return None
    return re.compile(r'(?<![a-z0-9])(?:' + '|'.join(signs) + r')(?:[- ]?(?:dt|hd|tv|ld|cd|lp))?\d*(?![a-z0-9])')


def _is_local_channel(name, call_signs=LOCAL_CALL_SIGNS, place=''):
    """True for a channel that carries one of the area's call signs (WCPO, WLWT ...) or names its place."""
    text = str(name or '').lower()
    rx = _local_regex(call_signs)
    if rx and rx.search(text):
        return True
    return bool(place) and place.lower() in text


def _local_call_signs_for_zip(zip_code):
    """Call signs for a ZIP from Schedules Direct, remembered in the config; None when they cannot be had."""
    zip_code = re.sub(r'\D', '', str(zip_code or ''))[:5]
    if len(zip_code) != 5:
        return None
    cfg = load_config()
    known = cfg.get('local_stations') or {}
    if known.get(zip_code):
        return known[zip_code]
    if zip_code == DEFAULT_LOCAL_ZIP:
        return list(LOCAL_CALL_SIGNS)
    try:
        from sd_guide import ota_callsigns
        signs = ota_callsigns(cfg.get('sd_user', ''), cfg.get('sd_pass', ''), zip_code)
    except Exception as exc:
        print(f'[local] could not look up stations for {zip_code}: {exc}')
        return None
    if signs:
        known[zip_code] = signs
        cfg['local_stations'] = known
        save_config(cfg)
    return signs or None


def _is_non_english_channel(name, language=''):
    """Whether a guide channel is clearly non-English, for the guide's Hide non-English switch.

    Uses the language Schedules Direct gives the station when we have it (a station whose languages
    do not include English), then the language labels the recording rule already uses, writing that is
    not Latin script, and a short list of well-known foreign-language networks.  It judges the channel,
    not each programme, so a Spanish show on an English channel is still shown.
    """
    languages = [part.strip().lower() for part in str(language or '').split(',') if part.strip()]
    if languages and not any(code == 'en' or code.startswith('en-') for code in languages):    # en, en-CA, en-GB ...
        return True
    text = name or ''
    return bool(_is_foreign_recording_feed(text) or _NON_LATIN_SCRIPT.search(text) or _FOREIGN_NETWORKS.search(text))


_ADULT_CHANNELS = re.compile(
    r'(?:brazzers|playboy|penthouse|hustler|dorcel|private (?:spice|tv|gold)|red ?light|\bxxx\b|erotic|eroxx|sextreme|'
    r'vivid tv|naughty america|hot ?choice|spice (?:ultra|xtra|live)|adult time|babes tv|red ?hot)', re.I)


def _is_adult_channel(name):
    """Whether a guide channel is clearly an adult-content channel (by name; "Adult Swim" is not one)."""
    return bool(_ADULT_CHANNELS.search(name or ''))


def _is_adult_programme(category):
    """Gracenote tags adult programmes with the genre "Adults only"."""
    return 'adults only' in str(category or '').lower()


def _is_automatic_recording_quarantined_channel(name):
    """Keep verified guide/stream mismatches out of unattended recordings.

    Tastemade's September 2026 guide listings were verified against recordings
    from both available providers and did not match the aired programming.
    This is deliberately limited to automatic work (series, retry, upgrade),
    so an explicitly requested one-off recording can still be made.
    """
    normalized = re.sub(r'[^a-z0-9]+', '', (name or '').lower())
    return normalized.startswith('tastemade') or _is_adult_channel(name)     # adult channels are never booked by automation


def _is_bad_channel(cfg, channel_id, channel_name):
    """Is this channel on the owner's "do not record automatically from here" list?

    ``"bad_channels": ["Channel name or id", ...]`` in the dashboard config.  It only affects
    unattended recording (Wanted films and quality upgrades); a Record you press yourself still works.
    """
    listed = cfg.get('bad_channels') or []
    if isinstance(listed, str):
        listed = [listed]
    wanted = {fold_title(str(item)) for item in listed if str(item).strip()}
    return bool(wanted) and (fold_title(channel_name or '') in wanted or fold_title(channel_id or '') in wanted)


def _is_quality_variant_channel_name(name):
    """Whether a label differs only by an SD/HD quality suffix."""
    return bool(re.search(r'\b(?:SD|HD)\b', name or '', re.I))


def _quality_duplicate_channel_key(name):
    """Normalize a channel label after removing SD/HD quality qualifiers.

    This deliberately leaves geographic variants such as East, West, and
    Pacific intact: those can carry different programming and must remain
    independently recordable.
    """
    without_quality = re.sub(r'\b(?:SD|HD)\b', '', name or '', flags=re.I)
    return re.sub(r'[^a-z0-9]', '', without_quality.lower())


_TITLE_LIGATURES = {'\u00e6': 'ae', '\u0153': 'oe', '\u00df': 'ss', '\u00f8': 'o', '\u0111': 'd',
                    '\u00f0': 'd', '\u00fe': 'th', '\u0142': 'l', '\u0131': 'i'}


def fold_title(value):
    """Title identity for matching: lower case, accents and ligatures folded to plain letters,
    everything but letters and digits dropped.

    "\u00c6on Flux" and "Aeon Flux" are the same film, as are "Am\u00e9lie" and "Amelie".  A
    database stores the special spelling; a Plex folder usually has the plain one.
    """
    text = str(value or '').lower().replace('&', ' and ')
    for special, plain in _TITLE_LIGATURES.items():
        text = text.replace(special, plain)
    text = unicodedata.normalize('NFKD', text)
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r'[^a-z0-9]', '', text)


def _log_omdb_error(answer):
    """Say in the log why OMDb gave nothing, unless it simply has no such title."""
    if isinstance(answer, dict) and answer.get('Response') == 'False':
        reason = str(answer.get('Error') or '')
        if reason and 'not found' not in reason.lower():
            print(f'[OMDb] {reason}')


def _metadata_title_matches(requested_title, returned_title):
    """Require an exact normalized provider title before using its metadata.

    OMDb's ``t=`` endpoint may return a longer partial match (for example,
    asking for *Wolves* can return *Dances with Wolves*).  A missing poster is
    safer than attaching the wrong poster, cast, plot, or Plex folder name.
    """
    return bool(fold_title(requested_title)) and fold_title(requested_title) == fold_title(returned_title)


def _metadata_runtime_minutes(value):
    """Parse an OMDb-style runtime (for example ``127 min``) safely."""
    match = re.search(r'\d+', str(value or ''))
    return int(match.group()) if match else 0


def _metadata_runtime_is_plausible(expected_minutes, returned_runtime):
    """Reject a clearly different-length same-title result when duration is known."""
    runtime = _metadata_runtime_minutes(returned_runtime)
    if not expected_minutes or not runtime:
        return True
    return abs(runtime - float(expected_minutes)) <= max(25, float(expected_minutes) * 0.35)

def get_db():
    cfg = load_config()
    path = cfg.get('db_path', '/Volumes/EPG/Movies.db')
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn

def db_rows(sql, params=()):
    try:
        conn = get_db()
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        print(f'[DB] {e}')
        return []

def db_run(sql, params=()):
    try:
        conn = get_db()
        conn.execute(sql, params)
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f'[DB] {e}')
        return False

# ── EPG Parsing ───────────────────────────────────────────────────────────────

_epg = {'channels': [], 'channel_map': {}, 'programmes': [], 'programme_starts': [], 'loaded': None}
_startup_status = {
    'loading': False,
    # The first visible guide window is available before the full multi-week
    # guide has been prepared.  Keeping this separate prevents a restart from
    # presenting an empty web page while a large database is read.
    'background_loading': False,
    'phase': '',
    'completed': 0,
    'total': 0,
}
_ps_channel_cache = {'paths': (), 'loaded_at': 0, 'ids': set()}
_provider_live_epg_lock = threading.Lock()
_stream_quality_scan = {'running': False, 'completed': 0, 'total': 0, 'last_done': 0.0}
STREAM_SCAN_MARGIN_SECONDS = 900          # no sampling from 15 minutes before a recording until it ends
STREAM_SCAN_MIN_INTERVAL = 6 * 3600       # a full sampling at most every 6 hours (each Refresh Guide used to start one)
STREAM_SCAN_PATIENCE_SECONDS = 12 * 3600  # how long one probe waits for a quiet connection before giving up
_stream_quality_scan_lock = threading.Lock()
_commercial_review_lock = threading.Lock()
_commercial_review_running = set()
_commercial_copy_jobs = {}

def _parse_dt(s):
    s = s.strip()
    tz = timezone.utc
    if ' ' in s:
        dt_str, tz_str = s.split(' ', 1)
        sign = 1 if tz_str[0] == '+' else -1
        tz_h, tz_m = int(tz_str[1:3]), int(tz_str[3:5])
        tz = timezone(timedelta(hours=tz_h, minutes=tz_m) * sign)
    else:
        dt_str = s
    return datetime.strptime(dt_str[:14], '%Y%m%d%H%M%S').replace(tzinfo=tz)

def get_ps_channel_ids(guide_db_path, movies_db_path):
    """Return set of guide.db channel_ids that have a primestreams stream_id in Movies.db.
    Handles both direct ID matches and name-based fallbacks."""
    cache_paths = (guide_db_path, movies_db_path)
    if (_ps_channel_cache['paths'] == cache_paths and
            time.time() - _ps_channel_cache['loaded_at'] < 300):
        return set(_ps_channel_cache['ids'])
    try:
        import re as _re
        # All Movies.db guide_channels with a stream
        mconn = sqlite3.connect(movies_db_path)
        try:
            bad_guide_channels = {row[0] for row in mconn.execute(
                'SELECT guide_channel FROM channels WHERE is_bad=1 AND guide_channel IS NOT NULL'
            ).fetchall()}
        except sqlite3.OperationalError:
            bad_guide_channels = set()
        try:
            mrows = mconn.execute(
                '''SELECT guide_channel, stream_id, sd_station_id FROM channels
                   WHERE stream_id IS NOT NULL AND guide_channel IS NOT NULL
                     AND guide_channel != "" AND (is_bad=0 OR is_bad IS NULL)'''
            ).fetchall()
        except sqlite3.OperationalError:
            # Older installations predate the local ``is_bad`` safety flag.
            mrows = mconn.execute(
                '''SELECT guide_channel, stream_id, NULL AS sd_station_id FROM channels
                   WHERE stream_id IS NOT NULL AND guide_channel IS NOT NULL
                     AND guide_channel != ""'''
            ).fetchall()
        mconn.close()

        gconn = sqlite3.connect(guide_db_path)
        # guide has millions of programme rows.  Reading DISTINCT channel pairs
        # from it made the first series-record click appear frozen for minutes.
        # guide_channels is the compact canonical channel list maintained on
        # every guide import; retain the old query only for an older database
        # that has not populated it yet.
        grows = gconn.execute(
            'SELECT channel_id, channel_name FROM guide_channels '
            'WHERE channel_id IS NOT NULL AND channel_name IS NOT NULL'
        ).fetchall()
        if not grows:
            grows = gconn.execute('SELECT DISTINCT channel_id, channel_name FROM guide').fetchall()
        try:
            authority = {r[0]: (r[1], r[2] or '') for r in gconn.execute(
                "SELECT stream_id, epg_channel_id, provider_name FROM provider_stream_authority WHERE provider='primestreams'"
            ).fetchall()}
            discovered_ids = {r[0] for r in gconn.execute(
                'SELECT channel_id, stream_id FROM discovered_streams'
            ).fetchall() if r[0] not in bad_guide_channels and
                            (not authority.get(r[1]) or _authority_id_matches(r[0], *authority[r[1]]))}
        except sqlite3.OperationalError:
            authority = {}
            discovered_ids = set()
        gconn.close()

        ps_rows = [
            row for row in mrows
            if not authority.get(str(row[1])) or _authority_id_matches(row[0], *authority[str(row[1])])
        ]
        ps_guide_channels = {row[0] for row in ps_rows}

        result = set(discovered_ids)
        # Build lookup dicts
        id_to_norm = {cid: _channel_match_base(cname) for cid, cname in grows}
        id_to_name = {cid: cname or '' for cid, cname in grows}
        name_map = {}
        for cid, cname in grows:
            key = id_to_norm[cid]
            name_map.setdefault(key, set()).add(cid)
            if cid in ps_guide_channels:
                result.add(cid)   # direct match

        def _pick_best(cids, target_norm):
            """When multiple guide channels match one PS stream, pick the closest by name length."""
            return min(cids, key=lambda cid: abs(len(id_to_norm.get(cid, '')) - len(target_norm)))

        # Fallback: normalise Movies.db guide_channel and look up in name_map.
        # A saved SD station identity is stronger than the display name.  Some
        # source lineups have unrelated stations all called "HBO Hits"; merging
        # those schedules by label draws overlapping programmes on one row.
        for row in ps_rows:
            gc = row[0]
            station_id = re.sub(r'^sd\.', '', str(row[2] or ''), flags=re.I)
            if station_id and station_id in id_to_norm:
                result.add(station_id)
                continue
            base = _channel_match_base(gc)
            # Exact match on base — pick single best to avoid East/West duplicates
            if base in name_map:
                result.add(_pick_best(name_map[base], base))
                # Schedules Direct often carries a numeric HD/SD sibling while
                # PrimeStreams uses the unsuffixed canonical channel name.
                # _channel_match_base intentionally strips quality suffixes, so
                # also inspect the original display name for those siblings.
                result.update(
                    cid for cid in name_map[base]
                    if re.search(r'\b(?:UHD|HD|SD)\b', id_to_name.get(cid, ''), re.I)
                )
                for quality_variant in (base + 'hd', base + 'sd', base + 'uhd'):
                    if quality_variant in name_map:
                        result.add(_pick_best(name_map[quality_variant], quality_variant))
                continue
            # Prefix match
            for cname_norm, cids in name_map.items():
                if len(cname_norm) >= 3 and len(base) >= 3:
                    if base.startswith(cname_norm) or cname_norm.startswith(base):
                        result.add(_pick_best(cids, base))
        _ps_channel_cache.update({'paths': cache_paths, 'loaded_at': time.time(), 'ids': set(result)})
        return result
    except Exception as e:
        print(f'[ps_channel_ids] {e}')
        return set()

# These exceptions are deliberately narrow.  They are added only after a
# current-frame check against the Schedules Direct programme, because some
# Eaglecast feeds use non-US group labels even though they carry the correct
# US linear channel.  Do not turn the ``TV|`` label into a broad name match.
EAGLECAST_VERIFIED_STREAM_OVERRIDES = {
    # Checked 2026-10-17 against the live SD listing: Halloween: The Curse of
    # Michael Myers on Cinemax Classics.
    'cinemaxclassics': ('2151813', 'TV| CINEMAX CLASSICS RAW', 'ts'),
    # Checked 2026-10-17 against the live SD listing: College Football on
    # local ABC 7 Los Angeles / KABC.  This affiliate must not be inferred
    # from a generic ABC name; the provider feed explicitly identifies KABC.
    'kabc': ('172930', 'US| ABC 7 LOS ANGELES CA (KABC)', 'ts'),
    'kabcdt': ('172930', 'US| ABC 7 LOS ANGELES CA (KABC)', 'ts'),
    # PrimeStreams does not carry STARZ 1/2; Eaglecast lists them by name.
    # Added 2026-11-15 so Wanted films airing there can be scheduled; confirm
    # with the dashboard's live play that the picture is the right channel.
    'starz1': ('176929', 'CA| STARZ 1 HD', 'ts'),
    'starz2': ('176930', 'CA| STARZ 2 HD', 'ts'),
}

def _eaglecast_verified_override(channel_id, guide_db_path=None):
    """Return a manually frame-verified Eaglecast stream for this guide ID."""
    try:
        conn = sqlite3.connect(guide_db_path or _guide_db_path())
        names = [row[0] for row in conn.execute(
            'SELECT channel_name FROM guide_channels WHERE channel_id=?', (channel_id,)
        ).fetchall()]
        if not names:
            names = [row[0] for row in conn.execute(
                'SELECT DISTINCT channel_name FROM guide WHERE channel_id=?', (channel_id,)
            ).fetchall()]
        conn.close()
        for name in names:
            stream = EAGLECAST_VERIFIED_STREAM_OVERRIDES.get(_channel_match_base(name))
            if stream:
                return stream
    except Exception:
        pass
    return None

def get_eaglecast_channel_ids(guide_db_path=None):
    """Guide channel ids with a locally verified Eaglecast live-stream map."""
    if not _eaglecast_enabled():
        return set()
    db_path = guide_db_path or _guide_db_path()
    try:
        conn = sqlite3.connect(db_path, timeout=3)
        conn.execute('PRAGMA busy_timeout=3000')
        guide_rows = conn.execute(
            'SELECT channel_id, channel_name FROM guide_channels'
        ).fetchall()
        conn.close()
    except Exception:
        guide_rows = []
    verified = {
        channel_id for channel_id, channel_name in guide_rows
        if _channel_match_base(channel_name) in EAGLECAST_VERIFIED_STREAM_OVERRIDES
    }
    try:
        conn = sqlite3.connect(db_path, timeout=3)
        conn.execute('PRAGMA busy_timeout=3000')
        rows = conn.execute(
            '''SELECT channel_id, guide_channel_name, provider_channel_name, stream_id
               FROM provider_streams WHERE provider=?''', ('eaglecast',)
        ).fetchall()
        conn.close()
        verified.update(
            row[0] for row in rows
            if (_same_linear_channel_name(row[1], row[2])
                and not _is_quarantined_eaglecast_stream(row[3]))
        )
    except Exception:
        pass
    return verified

def get_recordable_channel_ids(guide_db_path, movies_db_path):
    """All guide channels that have either PrimeStreams or Eaglecast."""
    return get_ps_channel_ids(guide_db_path, movies_db_path) | get_eaglecast_channel_ids(guide_db_path)

def _query_in_chunks(conn, select_prefix, ids, extra_params=(), chunk_size=500):
    """Run SELECT...WHERE channel_id IN(...) in chunks to avoid SQLite 999-variable limit."""
    ids = list(ids)
    rows = []
    for i in range(0, len(ids), chunk_size):
        chunk = ids[i:i + chunk_size]
        ph = ','.join('?' * len(chunk))
        rows.extend(conn.execute(f"{select_prefix} ({ph})", list(extra_params) + chunk).fetchall())
    return rows

_eaglecast_panel_expiry_cache = {'at': 0.0, 'ts': None, 'known': False}


def _eaglecast_panel_expiry():
    """The account's own expiry (epoch seconds) from the provider panel, when it reports one; cached 6 hours."""
    cache = _eaglecast_panel_expiry_cache
    if time.time() - cache['at'] < 6 * 3600:
        return cache['ts'] if cache['known'] else None
    ts, known = None, False
    try:
        cfg = _load_eaglecast_test_config()
        if all(cfg.get(key) for key in ('server_url', 'username', 'password')):
            from urllib import request as urlreq
            from urllib.parse import quote
            url = (f"{cfg['server_url'].rstrip('/')}/player_api.php?username={quote(str(cfg['username']), safe='')}"
                   f"&password={quote(str(cfg['password']), safe='')}")
            with urlreq.urlopen(url, timeout=8) as response:
                info = (json.loads(response.read()) or {}).get('user_info') or {}
            raw = info.get('exp_date')
            if raw not in (None, '', 'null'):
                ts, known = float(raw), True
    except Exception:
        ts, known = None, False        # never log the address: it carries the login
    cache.update({'at': time.time(), 'ts': ts, 'known': known})
    return ts


def _eaglecast_expiry():
    """(epoch seconds, where it came from) for the Eaglecast subscription end, or (None, '')."""
    panel = _eaglecast_panel_expiry()
    if panel:
        return panel, 'the provider account'
    try:
        cfg = load_config()
        text = str(cfg.get('eaglecast_expires', '') or '').strip()
        if text:
            from zoneinfo import ZoneInfo
            day = datetime.strptime(text, '%Y-%m-%d')
            end = day.replace(hour=23, minute=59, second=59, tzinfo=ZoneInfo(cfg.get('timezone', 'America/New_York')))
            return end.timestamp(), 'the date you entered'
    except Exception:
        pass
    return None, ''


def _eaglecast_enabled():
    """False once the owner has switched Eaglecast off, or its subscription has run out."""
    try:
        if load_config().get('eaglecast_enabled', True) is False:
            return False
        expiry, _source = _eaglecast_expiry()
        return not (expiry and expiry < time.time())
    except Exception:
        return True


def _eaglecast_stream_for_channel(channel_id):
    if not _eaglecast_enabled():
        return None
    try:
        conn = sqlite3.connect(_guide_db_path())
        row = conn.execute('''SELECT stream_id, provider_channel_name, stream_extension,
                                      guide_channel_name
                              FROM provider_streams
                              WHERE provider='eaglecast' AND channel_id=?''',
                           (channel_id,)).fetchone()
        conn.close()
        if not row:
            return _eaglecast_verified_override(channel_id)
        # Provider maps are created from names, not a stable provider channel
        # ID.  Do not trust an old/over-broad match when the two canonical
        # names differ.  This specifically blocks the stale "SHOWTIME HD"
        # map that delivered V for Vendetta for a MobLand recording.
        if not _same_linear_channel_name(row[1], row[3]):
            return _eaglecast_verified_override(channel_id)
        return row[:3]
    except Exception:
        return _eaglecast_verified_override(channel_id)


STREAM_BLOCK_STRIKES = 2          # wrong-programme catches on one stream, inside the window, that block it
STREAM_BLOCK_WINDOW_DAYS = 14
STREAM_BLOCK_DAYS = 14            # a blocked stream gets another chance after this
_stream_block_cache = {'at': 0.0, 'blocked': set()}
_WRONG_PROGRAMME = re.compile(r'provider shows "(.*?)" but "(.*?)" was scheduled', re.S)


def _stream_block_conn():
    """The guide database with the two tables behind the automatic block (created when first needed)."""
    conn = sqlite3.connect(_guide_db_path(), timeout=10)
    conn.execute('PRAGMA busy_timeout=10000')
    conn.execute('CREATE TABLE IF NOT EXISTS stream_wrong_events (id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT, '
                 'stream_id TEXT, channel_id TEXT, channel TEXT, scheduled TEXT, seen TEXT, ts REAL, rec_id TEXT)')
    conn.execute('CREATE TABLE IF NOT EXISTS stream_blocks (provider TEXT, stream_id TEXT, channel_id TEXT, channel TEXT, '
                 'since_ts REAL, until_ts REAL, strikes INTEGER, action_json TEXT, PRIMARY KEY (provider, stream_id))')
    return conn


def _invalidate_stream_block_cache():
    _stream_block_cache.update({'at': 0.0, 'blocked': set()})


def _stream_auto_blocked(provider, stream_id):
    """True while a stream is blocked because it kept delivering the wrong programme.  Reads only, never raises."""
    now = time.time()
    if now - _stream_block_cache['at'] > 30:
        blocked = set()
        try:
            path = _guide_db_path()
            if os.path.exists(path):
                conn = sqlite3.connect(path, timeout=2)
                conn.execute('PRAGMA busy_timeout=2000')
                blocked = {(str(r[0]), str(r[1])) for r in
                           conn.execute('SELECT provider, stream_id FROM stream_blocks WHERE until_ts > ?', (now,))}
                conn.close()
        except sqlite3.Error:
            blocked = set()
        _stream_block_cache.update({'at': now, 'blocked': blocked})
    return (str(provider), str(stream_id)) in _stream_block_cache['blocked']


def _is_quarantined_eaglecast_stream(stream):
    """Return whether an Eaglecast mapping is unsafe for unattended capture.

    Stream 45503 was labelled ``US|SHOWTIME HD`` but delivered *V for
    Vendetta* for the Oct. 5, 2026 *MobLand* airing.  Do not trust it for a
    scheduled recording until the provider corrects the mapping.  The rule is
    tied to the stream ID rather than a broad Showtime label so other valid
    Eaglecast Showtime feeds remain usable.  Since v20261127a a stream is also blocked automatically for two weeks
    once it has been caught delivering the wrong programme twice (``_note_wrong_programme``).
    """
    if not stream:
        return False
    stream_id = str(stream[0] if not isinstance(stream, dict) else stream.get('stream_id', ''))
    return stream_id == '45503' or _stream_auto_blocked('eaglecast', stream_id)

def _is_quarantined_primestream_stream(stream_id):
    """Block a confirmed wrong PrimeStreams feed from play and recording.

    Stream 114269 is currently mapped to the Hollywood Suite 00s guide ID but
    played an unrelated Lucha Libre programme while *Lucky Number Slevin* was
    scheduled on Oct. 20, 2026.  Keep the guide listing, but do not allow this
    unverified stream to masquerade as that linear channel.  A stream is also blocked automatically for two weeks
    once it has been caught delivering the wrong programme twice.
    """
    return str(stream_id or '') in {'114269'} or _stream_auto_blocked('primestreams', stream_id)


def _note_wrong_programme(row, message):
    """Record that a stream delivered the wrong programme and block it when that keeps happening.

    ``row`` is the failed booking (dict with stream_provider, stream_id, channel_id, channel, title, rec_id) and
    ``message`` the recorder's "Wrong programme on stream: provider shows "X" but "Y" was scheduled".  The second catch
    inside ``STREAM_BLOCK_WINDOW_DAYS`` blocks the stream for ``STREAM_BLOCK_DAYS`` and re-sources what was booked on it.
    Returns ``{'strikes', 'blocked', 'action'}`` or None when the booking has no stream.
    """
    provider = str(row.get('stream_provider') or 'primestreams')
    stream_id = str(row.get('stream_id') or '')
    if not stream_id:
        return None
    found = _WRONG_PROGRAMME.search(str(message or ''))
    seen, scheduled = (found.group(1), found.group(2)) if found else ('', str(row.get('title') or ''))
    now = time.time()
    conn = _stream_block_conn()
    try:
        if row.get('rec_id') and conn.execute('SELECT 1 FROM stream_wrong_events WHERE rec_id=? AND provider=? AND stream_id=?',
                                              (row['rec_id'], provider, stream_id)).fetchone():
            strikes = conn.execute('SELECT COUNT(*) FROM stream_wrong_events WHERE provider=? AND stream_id=? AND ts>?',
                                   (provider, stream_id, now - STREAM_BLOCK_WINDOW_DAYS * 86400)).fetchone()[0]
            return {'strikes': strikes, 'blocked': _stream_auto_blocked(provider, stream_id), 'action': None}
        conn.execute('INSERT INTO stream_wrong_events (provider, stream_id, channel_id, channel, scheduled, seen, ts, rec_id) '
                     'VALUES (?,?,?,?,?,?,?,?)', (provider, stream_id, row.get('channel_id') or '', row.get('channel') or '',
                                                  scheduled[:200], seen[:200], now, row.get('rec_id') or ''))
        strikes = conn.execute('SELECT COUNT(*) FROM stream_wrong_events WHERE provider=? AND stream_id=? AND ts>?',
                               (provider, stream_id, now - STREAM_BLOCK_WINDOW_DAYS * 86400)).fetchone()[0]
        already = conn.execute('SELECT 1 FROM stream_blocks WHERE provider=? AND stream_id=? AND until_ts>?',
                               (provider, stream_id, now)).fetchone()
        newly = strikes >= STREAM_BLOCK_STRIKES and not already
        if newly:
            conn.execute('INSERT OR REPLACE INTO stream_blocks (provider, stream_id, channel_id, channel, since_ts, until_ts, '
                         'strikes, action_json) VALUES (?,?,?,?,?,?,?,?)',
                         (provider, stream_id, row.get('channel_id') or '', row.get('channel') or '', now,
                          now + STREAM_BLOCK_DAYS * 86400, strikes, '{}'))
        conn.commit()
    finally:
        conn.close()
    _invalidate_stream_block_cache()
    result = {'strikes': strikes, 'blocked': bool(newly or already), 'action': None}
    if newly:
        print(f'[stream-block] {provider} stream {stream_id} ({row.get("channel")}) blocked for {STREAM_BLOCK_DAYS} days '
              f'after {strikes} wrong-programme catches')
        try:
            result['action'] = _clear_blocked_stream_bookings(provider, stream_id)
        except Exception as exc:
            print(f'[stream-block] could not re-source the bookings on {provider} stream {stream_id}: {exc}')
        try:
            conn = _stream_block_conn()
            conn.execute('UPDATE stream_blocks SET action_json=? WHERE provider=? AND stream_id=?',
                         (json.dumps(result['action'] or {}), provider, stream_id))
            conn.commit()
            conn.close()
        except sqlite3.Error:
            pass
    return result


def _clear_blocked_stream_bookings(provider, stream_id):
    """Move what is booked on a newly blocked stream elsewhere; drop (and look for another airing of) what cannot move."""
    lead = time.time() + AUTO_WANTED_REPLACE_MIN_LEAD_SECONDS

    def queued():
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.execute('PRAGMA busy_timeout=10000')
        rows = conn.execute("SELECT rec_id, title, channel, start_ts, season_num, episode_num FROM recordings "
                            "WHERE status IN ('queued','scheduled') AND COALESCE(stream_provider,'primestreams')=? "
                            "AND stream_id=? AND start_ts>?", (provider, str(stream_id), lead)).fetchall()
        conn.close()
        return rows
    before = queued()
    if not before:
        return {'moved': 0, 'dropped': []}
    try:
        _rebalance_slots(True)           # to the other provider where it carries the channel (a blocked stream is skipped)
    except Exception as exc:
        print(f'[stream-block] could not rebalance: {exc}')
    still = queued()
    dropped = []
    if still:
        reason = 'Not recorded: its stream was blocked after it delivered the wrong programme'
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.execute('PRAGMA busy_timeout=10000')
        for rec_id, title, channel, start_ts, season, number in still:
            conn.execute("UPDATE recordings SET status='failed', failure_reason=? WHERE rec_id=? "
                         "AND status IN ('queued','scheduled')", (reason, rec_id))
            dropped.append({'id': rec_id, 'title': title, 'channel': channel, 'start_ts': start_ts,
                            'when': _local_dt(float(start_ts)).strftime('%a %-I:%M %p'),
                            'film': _is_film_booking({'season_num': season, 'episode_num': number}), 'reason': reason})
        conn.commit()
        conn.close()
        with _rec_lock:
            for item in dropped:
                rec = _recs.get(item['id'])
                if rec:
                    rec.update({'status': 'failed', 'failure_reason': reason})
        for item in dropped:
            _rebook_after_overlap(item, 'a blocked stream')
    return {'moved': len(before) - len(still), 'dropped': dropped}


def _stream_block_advice(block, other_carries):
    """Plain-words advice for one blocked stream."""
    name = 'Eaglecast' if block['provider'] == 'eaglecast' else 'PrimeStreams'
    other = 'PrimeStreams' if block['provider'] == 'eaglecast' else 'Eaglecast'
    seen = sorted({e['seen'] for e in block['events'] if e['seen']})
    scheduled = sorted({e['scheduled'] for e in block['events'] if e['scheduled']})
    why = (f'The {name} feed for "{block["channel"]}" showed '
           + (', '.join('"%s"' % t for t in seen) if seen else 'another programme')
           + ' when the guide said ' + (', '.join('"%s"' % t for t in scheduled) if scheduled else 'something else')
           + '. That usually means the provider\'s schedule or channel mapping for it is shifted (for example an East Coast '
             'feed listed under a Pacific channel).')
    done = f'It is blocked until {block["until"]}, so nothing new is booked on it.'
    action = block.get('action') or {}
    if action.get('moved') or action.get('dropped'):
        done += (f' {action.get("moved", 0)} booking(s) on it were moved to another source'
                 + (f' and {len(action["dropped"])} could not be placed (films get another airing looked up)' if action.get('dropped') else '')
                 + '.')
    todo = []
    if other_carries:
        todo.append(f'{other} also carries this channel, so new bookings use it automatically. Nothing is needed from you.')
    else:
        todo.append(f'{other} does not carry this channel, so nothing will be booked on it until the block ends. For a film '
                    'you want, look for another airing on a different channel in the programme window.')
    todo.append('If you know the provider has fixed it, press Release to try it again. If it delivers the wrong programme '
                f'{STREAM_BLOCK_STRIKES} more times it is blocked again for {STREAM_BLOCK_DAYS} days.')
    todo.append('If it keeps happening, tell the provider which channel it was and the titles above: they can correct the mapping.')
    return {'why': why, 'done': done, 'todo': todo}


STREAM_BLOCK_GENERAL_ADVICE = [
    'A stream is blocked after it delivers the wrong programme twice in 14 days. One catch only puts it on the watch list.',
    'The recorder checks a minute into each recording that the stream carries the scheduled film, so a wrong programme is '
    'caught early and never reaches Plex.',
    'A block ends by itself after 14 days and the stream gets another chance. Release it sooner only when the provider says '
    'it is fixed.',
    'Films booked on a blocked stream are moved to the other provider or another airing automatically. Episodes follow the '
    'series pass.',
    'Look at this list after a run of "wrong programme" failures in Recording Health: the same channel several times is a '
    'provider problem, not something wrong with your setup.',
]


def _stream_block_report():
    """Blocked streams (with what they showed, what was done and advice), streams on the watch list, general advice."""
    now = time.time()
    conn = _stream_block_conn()
    window = now - STREAM_BLOCK_WINDOW_DAYS * 86400
    events = conn.execute('SELECT provider, stream_id, channel, scheduled, seen, ts FROM stream_wrong_events WHERE ts>? '
                          'ORDER BY ts DESC', (window,)).fetchall()
    block_rows = conn.execute('SELECT provider, stream_id, channel_id, channel, since_ts, until_ts, strikes, action_json '
                              'FROM stream_blocks WHERE until_ts>? ORDER BY since_ts DESC', (now,)).fetchall()
    conn.close()

    def mine(provider, stream_id):
        return [{'when': _local_dt(r[5]).strftime('%a %b %-d, %-I:%M %p'), 'scheduled': r[3], 'seen': r[4]}
                for r in events if r[0] == provider and r[1] == stream_id]
    blocks = []
    for provider, stream_id, channel_id, channel, since, until, strikes, action_json in block_rows:
        try:
            action = json.loads(action_json or '{}')
        except ValueError:
            action = {}
        block = {'provider': provider, 'stream_id': stream_id, 'channel_id': channel_id, 'channel': channel,
                 'since': _local_dt(since).strftime('%a %b %-d, %-I:%M %p'), 'until': _local_dt(until).strftime('%a %b %-d'),
                 'days_left': max(0, int((until - now) // 86400) + 1), 'strikes': strikes, 'events': mine(provider, stream_id),
                 'action': action}
        try:
            if provider == 'eaglecast':
                other_carries = bool(_slot_source('primestreams', channel_id, None, None))
            else:
                other_carries = bool(_slot_source('eaglecast', channel_id, None, _eaglecast_expiry()[0]))
        except Exception:
            other_carries = False
        block['advice'] = _stream_block_advice(block, other_carries)
        blocks.append(block)
    blocked_keys = {(b['provider'], b['stream_id']) for b in blocks}
    watch, seen_keys = [], set()
    for provider, stream_id, channel, scheduled, seen, ts in events:
        key = (provider, stream_id)
        if key in blocked_keys or key in seen_keys:
            continue
        seen_keys.add(key)
        watch.append({'provider': provider, 'stream_id': stream_id, 'channel': channel, 'events': mine(provider, stream_id)})
    return {'strikes_to_block': STREAM_BLOCK_STRIKES, 'window_days': STREAM_BLOCK_WINDOW_DAYS, 'block_days': STREAM_BLOCK_DAYS,
            'blocks': blocks, 'watch': watch, 'advice': STREAM_BLOCK_GENERAL_ADVICE}


@app.route('/epg-web/api/stream-blocks')
def api_stream_blocks():
    """Read-only report of the streams blocked for delivering the wrong programme, with advice."""
    try:
        return jsonify(_stream_block_report())
    except sqlite3.Error as exc:
        return jsonify({'error': str(exc), 'blocks': [], 'watch': [], 'advice': STREAM_BLOCK_GENERAL_ADVICE}), 503


@app.route('/epg-web/api/stream-blocks/release', methods=['POST'])
def api_stream_blocks_release():
    """Lift a block (and forget that stream's wrong-programme history) so it is tried again."""
    body = request.json or {}
    provider, stream_id = str(body.get('provider', '')), str(body.get('stream_id', ''))
    if provider not in SLOT_PROVIDERS or not stream_id:
        return jsonify({'ok': False, 'error': 'provider and stream_id are needed'}), 400
    conn = _stream_block_conn()
    conn.execute('DELETE FROM stream_blocks WHERE provider=? AND stream_id=?', (provider, stream_id))
    conn.execute('DELETE FROM stream_wrong_events WHERE provider=? AND stream_id=?', (provider, stream_id))
    conn.commit()
    conn.close()
    _invalidate_stream_block_cache()
    return jsonify({'ok': True})


def _primestream_verified_override(channel_id):
    """Return a locally verified PrimeStreams correction, when one exists.

    The provider's Hollywood Suite labels are shifted: its stream 114269 is
    labelled/EPG-tagged as 00s but currently carries unrelated content, while
    114268 is the feed actually carrying the 00s schedule (verified against
    *Lucky Number Slevin* on Oct. 20, 2026).  This explicit correction wins
    over the provider's misleading metadata and survives its next refresh.
    """
    overrides = {
        'hollywoodsuite2000.ca': ('114268', 'HOLLYWOOD SUITE 00S'),
    }
    found = overrides.get(str(channel_id or ''))
    if found:
        return found
    # HBO 2 is now branded HBO Hits; the provider carries it under that name
    # but the guide ID does not match, so map it by the guide channel name.
    by_name = {
        'hbohits': ('95926', 'HBO HITS'),
        'hbohitswest': ('110774', 'HBO HITS (WEST)'),
    }
    try:
        conn = sqlite3.connect(_guide_db_path())
        names = [r[0] for r in conn.execute(
            'SELECT channel_name FROM guide_channels WHERE channel_id=?', (channel_id,)).fetchall()]
        conn.close()
    except Exception:
        names = []
    for name in names:
        hit = by_name.get(_channel_match_base(name))
        if hit:
            return hit
    return None

def _eaglecast_stream_url(stream_id, extension='ts'):
    """Build an internal-only Eaglecast stream URL for probes/local playback."""
    cfg = _load_eaglecast_test_config()
    if not all(cfg.get(key) for key in ('server_url', 'username', 'password')):
        return None
    from urllib.parse import quote
    return (f"{cfg['server_url'].rstrip('/')}/live/{quote(str(cfg['username']), safe='')}"
            f"/{quote(str(cfg['password']), safe='')}/{stream_id}.{str(extension or 'ts').lstrip('.')}")


def _strict_channel_identity(name):
    """Normalize a channel name for safe old-ID → current-ID reconciliation.

    Unlike the broad provider match key, this preserves meaningful branding:
    AMC+ remains distinct from AMC, and geographic wording remains distinct.
    Only routine formatting and quality suffixes are ignored.
    """
    value = re.sub(r'^\s*(?:US|USA)\s*[|:/-]\s*', '', str(name or ''), flags=re.I)
    value = value.replace('+', ' plus ')
    value = re.sub(r'\b(?:UHD|HD|SD)\b', ' ', value, flags=re.I)
    return re.sub(r'[^a-z0-9]+', '', value.lower())


def _reconcile_stale_eaglecast_channel_ids(db_path=None, *, now=None):
    """Move unambiguous old Eaglecast maps onto their current guide IDs.

    A previous XMLTV guide used domain-style IDs while Schedules Direct uses
    current station IDs.  Keep a mapping only when its old ID has no upcoming
    listings and exactly one same-identity current channel exists.  This is a
    mapping cleanup, not a history deletion: past guide and recording records
    remain available for diagnostics.
    """
    db_path = db_path or _guide_db_path()
    now = now or datetime.now(timezone.utc)
    start = now.strftime('%Y%m%d%H%M%S')
    horizon = (now + timedelta(days=14)).strftime('%Y%m%d%H%M%S')
    result = {'moved': 0, 'removed_alias': 0, 'ambiguous': 0, 'already_current': 0}
    conn = sqlite3.connect(db_path, timeout=15)
    try:
        conn.execute('PRAGMA busy_timeout=15000')
        active_ids = {row[0] for row in conn.execute(
            '''SELECT DISTINCT channel_id FROM guide
               WHERE end_utc > ? AND start_utc < ?''', (start, horizon)
        ).fetchall()}
        channels = conn.execute(
            'SELECT channel_id, channel_name FROM guide_channels'
        ).fetchall()
        active_by_identity = {}
        for channel_id, channel_name in channels:
            if channel_id in active_ids:
                active_by_identity.setdefault(_strict_channel_identity(channel_name), []).append(
                    (channel_id, channel_name)
                )
        maps = conn.execute('''SELECT channel_id, guide_channel_name,
                                      provider_channel_name, stream_id, stream_extension, mapped_at
                               FROM provider_streams WHERE provider=?''', ('eaglecast',)).fetchall()
        mapped_by_id = {row[0]: row for row in maps}
        for old_id, old_name, provider_name, stream_id, extension, mapped_at in maps:
            if old_id in active_ids:
                result['already_current'] += 1
                continue
            candidates = active_by_identity.get(_strict_channel_identity(old_name), [])
            if len(candidates) != 1:
                if candidates:
                    result['ambiguous'] += 1
                continue
            current_id, current_name = candidates[0]
            # Never overwrite another current mapping.  It may be a separate
            # verified feed, and requires an explicit review rather than a
            # name-based decision.
            existing = mapped_by_id.get(current_id)
            if existing:
                # If both entries already resolve to the identical provider
                # stream, the old row is only a duplicate alias.  Removing it
                # cannot change playback or recording behavior.
                if str(existing[3]) == str(stream_id):
                    conn.execute('DELETE FROM provider_streams WHERE provider=? AND channel_id=?',
                                 ('eaglecast', old_id))
                    mapped_by_id.pop(old_id, None)
                    result['removed_alias'] += 1
                else:
                    result['ambiguous'] += 1
                continue
            conn.execute('''INSERT INTO provider_streams
                            (provider, channel_id, guide_channel_name, provider_channel_name,
                             stream_id, stream_extension, mapped_at)
                            VALUES (?,?,?,?,?,?,?)''',
                         ('eaglecast', current_id, current_name, provider_name,
                          stream_id, extension or 'ts', mapped_at or time.time()))
            conn.execute('DELETE FROM provider_streams WHERE provider=? AND channel_id=?',
                         ('eaglecast', old_id))
            mapped_by_id.pop(old_id, None)
            mapped_by_id[current_id] = (
                current_id, current_name, provider_name, stream_id,
                extension or 'ts', mapped_at or time.time(),
            )
            result['moved'] += 1
        conn.commit()
    finally:
        conn.close()
    return result

def _map_eaglecast_streams():
    """Match US Eaglecast channels to existing guide rows, never import its guide."""
    cfg = _load_eaglecast_test_config()
    if not all(cfg.get(key) for key in ('server_url', 'username', 'password')):
        raise ValueError('Save and test Eaglecast on the private setup page first.')
    streams = _eaglecast_live_streams(cfg)
    # Only US-labeled live channels are eligible.  This keeps foreign feeds out
    # of the guide's recording choices as requested.
    us_streams = [item for item in streams if re.match(r'^\s*(?:US|USA)\s*[|:/-]',
                                                        str(item.get('name') or ''), re.I)]
    by_base = {}
    for item in us_streams:
        name = str(item.get('name') or '').strip()
        stream_id = str(item.get('stream_id') or '').strip()
        if not name or not stream_id:
            continue
        by_base.setdefault(_channel_match_base(name), []).append(item)
    conn = sqlite3.connect(_guide_db_path(), timeout=30)
    guide_rows = conn.execute('SELECT channel_id, channel_name FROM guide_channels').fetchall()
    if not guide_rows:
        guide_rows = conn.execute('SELECT DISTINCT channel_id, channel_name FROM guide').fetchall()
    matched = []
    for channel_id, guide_name in guide_rows:
        candidates = by_base.get(_channel_match_base(guide_name), [])
        if not candidates:
            continue
        wants_hd = bool(re.search(r'\b(?:UHD|HD)\b', guide_name or '', re.I))
        candidate = max(candidates, key=lambda item: (
            int(bool(re.search(r'\b(?:UHD|HD)\b', str(item.get('name') or ''), re.I)) == wants_hd),
            int('EAST' not in str(item.get('name') or '').upper()),
        ))
        matched.append((
            'eaglecast', channel_id, guide_name or '', str(candidate.get('name') or ''),
            str(candidate.get('stream_id')), str(candidate.get('container_extension') or 'ts').lstrip('.'),
            time.time(),
        ))
    conn.execute("DELETE FROM provider_streams WHERE provider='eaglecast'")
    conn.executemany('''INSERT INTO provider_streams
        (provider,channel_id,guide_channel_name,provider_channel_name,stream_id,stream_extension,mapped_at)
        VALUES (?,?,?,?,?,?,?)''', matched)
    conn.commit(); conn.close()
    return {'live_channels': len(us_streams), 'matched_channels': len(matched)}

def ensure_guide_db(db_path):
    """Create guide.db with schema if it doesn't exist."""
    conn = sqlite3.connect(db_path)
    # The web guide has many short reads while recording/agent jobs write
    # status updates.  WAL lets those coexist; the default rollback journal
    # was intermittently making programme details return no playable airing.
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
    except sqlite3.DatabaseError:
        # Keep compatibility with any unusual read-only/network database.
        pass
    conn.execute('''
        CREATE TABLE IF NOT EXISTS guide (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            channel_id TEXT,
            channel_name TEXT,
            start_utc TEXT,
            end_utc TEXT,
            desc TEXT,
            category TEXT
        )
    ''')
    conn.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS idx_guide_unique
        ON guide(channel_id, start_utc, title)
    ''')
    # Programme details frequently look up every future airing of one title.
    # The guide has millions of rows, so the expression index is essential:
    # ``lower(title)=lower(?)`` otherwise scans the entire guide and makes the
    # programme panel feel frozen.
    conn.execute('''
        CREATE INDEX IF NOT EXISTS idx_guide_title_ci_time
        ON guide(lower(title), start_utc, end_utc)
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS guide_channels (
            channel_id TEXT PRIMARY KEY,
            channel_name TEXT,
            icon TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS channel_languages (
            channel_id TEXT PRIMARY KEY,
            language TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS channel_favorites (
            channel_id TEXT PRIMARY KEY,
            favorite INTEGER NOT NULL DEFAULT 1
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS channel_stream_quality (
            channel_id TEXT PRIMARY KEY,
            width INTEGER, height INTEGER, fps REAL,
            video_codec TEXT, audio_codec TEXT, audio_channels INTEGER,
            bitrate INTEGER, sampled_at REAL, error TEXT
        )
    ''')
    # Mappings discovered from the provider itself.  These are local so an
    # incomplete legacy Movies.db cannot hide otherwise-recordable channels.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS discovered_streams (
            channel_id TEXT PRIMARY KEY,
            channel_name TEXT,
            stream_id TEXT NOT NULL,
            provider_name TEXT,
            discovered_at REAL NOT NULL
        )
    ''')
    # The provider's `epg_channel_id` is a stable identity for a stream.  Its
    # human-readable name is only a label and is sometimes wrong.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS provider_stream_authority (
            provider TEXT NOT NULL,
            stream_id TEXT NOT NULL,
            epg_channel_id TEXT NOT NULL,
            provider_name TEXT,
            checked_at REAL NOT NULL,
            PRIMARY KEY(provider, stream_id)
        )
    ''')
    # A second provider map is intentionally separate from PrimeStreams'
    # Movies.db.  It is populated only from the private Eaglecast setup page;
    # the normal guide remains the sole schedule source.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS provider_streams (
            provider TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            guide_channel_name TEXT,
            provider_channel_name TEXT,
            stream_id TEXT NOT NULL,
            stream_extension TEXT DEFAULT 'ts',
            mapped_at REAL NOT NULL,
            PRIMARY KEY(provider, channel_id)
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS series_recordings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT UNIQUE,
            created_at TEXT,
            active INTEGER DEFAULT 1
        )
    ''')
    # A weekly rule is deliberately separate from an episode/series rule.
    # Sports and news shows often have no episode numbers, yet the user may
    # want exactly one showing at the same weekly slot.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS weekly_recordings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            weekday INTEGER NOT NULL,
            minute_of_day INTEGER NOT NULL,
            created_at TEXT,
            active INTEGER DEFAULT 1,
            UNIQUE(title, channel_id, weekday, minute_of_day)
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS upgrade_opportunities (
            title TEXT NOT NULL, channel_id TEXT NOT NULL, channel_name TEXT,
            start_ts REAL NOT NULL, stop_ts REAL NOT NULL,
            existing_height INTEGER, incoming_height INTEGER, gain INTEGER,
            scanned_at REAL NOT NULL,
            PRIMARY KEY(title, channel_id, start_ts)
        )
    ''')
    # A local, searchable catalog of teams seen in the sports guide.  It lets
    # the web UI offer real names instead of making the user type each team.
    conn.execute('''
        CREATE TABLE IF NOT EXISTS sports_team_catalog (
            team_name TEXT PRIMARY KEY COLLATE NOCASE,
            league_hint TEXT,
            seen_count INTEGER NOT NULL DEFAULT 1,
            last_seen_utc TEXT NOT NULL
        )
    ''')
    conn.execute('''
        CREATE INDEX IF NOT EXISTS idx_sports_team_catalog_seen
        ON sports_team_catalog(seen_count DESC, team_name COLLATE NOCASE)
    ''')
    conn.commit()
    conn.close()

_TEAM_MATCHUP_RE = re.compile(r'^\s*(.+?)\s+(?:at|vs\.?|v\.)\s+(.+?)\s*$', re.I)
_SPORT_CATEGORY_WORDS = (
    'sport', 'football', 'basketball', 'baseball', 'hockey', 'soccer',
    'golf', 'tennis', 'cricket', 'racing', 'wrestling', 'boxing', 'mma',
    'lacrosse', 'volleyball', 'rugby', 'cycling',
)

def _is_sports_listing(category='', episode_title=''):
    """Whether a guide row is a sporting event, including provider sport labels."""
    category = str(category or '').casefold()
    return bool(_TEAM_MATCHUP_RE.match(str(episode_title or ''))) or any(
        word in category for word in _SPORT_CATEGORY_WORDS
    )

def _is_sports_guide_airing(channel_id, start_ts, title, db_path=None):
    """Classify the exact clicked guide airing without guessing by its title.

    Many games use generic titles such as ``NFL Football``.  The guide row's
    category and matchup are the reliable source for deciding whether a booking
    deserves overtime protection.
    """
    if not channel_id or not start_ts:
        return False
    try:
        start = datetime.fromtimestamp(float(start_ts), timezone.utc)
        lower = (start - timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
        upper = (start + timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
        conn = sqlite3.connect(db_path or _guide_db_path(), timeout=3)
        row = conn.execute('''SELECT category, episode_title FROM guide
                              WHERE channel_id=? AND lower(title)=lower(?)
                                AND start_utc BETWEEN ? AND ?
                              ORDER BY start_utc LIMIT 1''',
                           (channel_id, str(title or ''), lower, upper)).fetchone()
        conn.close()
        return bool(row and _is_sports_listing(row[0], row[1]))
    except Exception:
        return False
_TEAM_CATALOG_CATEGORIES = (
    'football', 'basketball', 'baseball', 'hockey', 'soccer', 'golf',
    'tennis', 'boxing', 'mixed martial arts', 'racing', 'sports',
)
# Some providers shorten college team names in matchup data.  Keep the guide's
# search term, but display the recognizable team name in the picker.
_TEAM_CATALOG_DISPLAY_ALIASES = {
    ('football', 'cincinnati'): 'Cincinnati Bearcats',
    ('football', 'kentucky'): 'Kentucky Wildcats',
}

def refresh_sports_team_catalog(db_path=None):
    """Learn team names from upcoming, explicitly sports-classified matchups."""
    db_path = db_path or _guide_db_path()
    ensure_guide_db(db_path)
    conn = sqlite3.connect(db_path, timeout=30)
    now_utc = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    marks = ','.join('?' * len(_TEAM_CATALOG_CATEGORIES))
    rows = conn.execute(f'''SELECT episode_title, category, end_utc FROM guide
                            WHERE end_utc > ? AND lower(category) IN ({marks})
                              AND episode_title IS NOT NULL AND length(trim(episode_title)) > 0''',
                        (now_utc, *_TEAM_CATALOG_CATEGORIES)).fetchall()
    found = {}
    for episode_title, category, end_utc in rows:
        match = _TEAM_MATCHUP_RE.match(episode_title or '')
        if not match:
            continue
        for team in match.groups():
            team = re.sub(r'\s+', ' ', team).strip(' -–—:;,')
            # A real team name has enough substance; this also avoids storing
            # generic programme fragments when a listing happens to use "at".
            if len(team) < 3 or len(team) > 80 or team.lower() in {'home', 'away', 'tba'}:
                continue
            team = _TEAM_CATALOG_DISPLAY_ALIASES.get(
                ((category or '').casefold(), team.casefold()), team
            )
            key = team.casefold()
            entry = found.setdefault(key, [team, category or '', 0, end_utc])
            entry[2] += 1
            entry[3] = max(entry[3], end_utc)
    # Replace provider-shortened college labels with their recognizable names.
    conn.execute("DELETE FROM sports_team_catalog WHERE team_name IN ('Cincinnati', 'Kentucky') AND lower(league_hint)='football'")
    conn.executemany('''INSERT INTO sports_team_catalog(team_name,league_hint,seen_count,last_seen_utc)
                        VALUES (?,?,?,?)
                        ON CONFLICT(team_name) DO UPDATE SET
                          league_hint=excluded.league_hint,
                          seen_count=sports_team_catalog.seen_count + excluded.seen_count,
                          last_seen_utc=MAX(sports_team_catalog.last_seen_utc, excluded.last_seen_utc)''',
                     list(found.values()))
    conn.commit(); conn.close()
    return len(found)

_bootstrap()

def import_xml_to_guide_db(xml_path, db_path):
    """Parse XMLTV and INSERT OR IGNORE into guide.db. Returns new rows inserted."""
    import xml.etree.ElementTree as ET
    ensure_guide_db(db_path)

    tree = ET.parse(xml_path)
    root = tree.getroot()

    channel_map = {}
    conn = sqlite3.connect(db_path)

    # Upsert channels
    for ch in root.findall('channel'):
        cid  = ch.get('id', '')
        nel  = ch.find('display-name')
        name = nel.text if nel is not None else cid
        icon_el = ch.find('icon')
        icon = icon_el.get('src','') if icon_el is not None else ''
        channel_map[cid] = name
        conn.execute('''
            INSERT OR REPLACE INTO guide_channels(channel_id, channel_name, icon)
            VALUES (?,?,?)
        ''', (cid, name, icon))

    inserted = 0
    for prog in root.findall('programme'):
        ss = prog.get('start',''); es = prog.get('stop','')
        ch_id = prog.get('channel','')
        tel   = prog.find('title')
        title = tel.text if tel is not None else ''
        if not ss or not title:
            continue
        try:
            su = _parse_dt(ss)
            eu = _parse_dt(es) if es else su + timedelta(hours=1)
        except Exception:
            continue
        start_utc = su.astimezone(timezone.utc).strftime('%Y%m%d%H%M%S')
        end_utc   = eu.astimezone(timezone.utc).strftime('%Y%m%d%H%M%S')
        del_el = prog.find('desc')
        desc = del_el.text[:300] if del_el is not None and del_el.text else ''
        cat_el = prog.find('category')
        cat = cat_el.text if cat_el is not None else ''
        cur = conn.execute('''
            INSERT OR IGNORE INTO guide(title, channel_id, channel_name, start_utc, end_utc, desc, category)
            VALUES (?,?,?,?,?,?,?)
        ''', (title, ch_id, channel_map.get(ch_id, ch_id), start_utc, end_utc, desc, cat))
        inserted += cur.rowcount

    conn.commit()
    conn.close()
    return inserted

def load_epg_from_db(db_path, tz_str='America/New_York', *,
                     window_start=None, window_hours=None, progress=None):
    """Load guide data from guide.db into memory.

    ``window_start``/``window_hours`` loads just the first visible guide
    window.  That gives the browser a complete grid immediately after a
    restart while the complete multi-week guide is loaded in the background.
    """
    from zoneinfo import ZoneInfo
    local_tz = ZoneInfo(tz_str)

    ensure_guide_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    channels = []
    channel_map = {}
    try:
        languages = {r[0]: r[1] or '' for r in conn.execute('SELECT channel_id, language FROM channel_languages')}
    except sqlite3.Error:
        languages = {}
    for row in conn.execute('SELECT channel_id, channel_name, icon FROM guide_channels ORDER BY channel_name'):
        cid, name, icon = row['channel_id'], row['channel_name'], row['icon'] or ''
        channels.append({'id': cid, 'name': name, 'icon': icon, 'language': languages.get(cid, '')})
        channel_map[cid] = name

    has_year = any(r[1] == 'year' for r in conn.execute('PRAGMA table_info(guide)'))
    query = ('SELECT title, channel_id, channel_name, start_utc, end_utc, desc, category, '
             'episode_title, season_num, episode_num, prog_type'
             + (', year' if has_year else '') + ' FROM guide')
    params = ()
    where = ''
    if window_start is not None and window_hours:
        window_end = window_start + timedelta(hours=window_hours)
        where = ' WHERE end_utc > ? AND start_utc < ?'
        params = (window_start.strftime('%Y%m%d%H%M%S'),
                  window_end.strftime('%Y%m%d%H%M%S'))
    else:
        # The full load keeps every future listing but only the last few days of the past.
        # The database holds months of history; loading all of it needed more than 8 GB.
        try:
            keep_days = float(load_config().get('guide_keep_past_days', 3))
        except (TypeError, ValueError):
            keep_days = 3.0
        if keep_days > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
            where = ' WHERE end_utc > ?'
            params = (cutoff.strftime('%Y%m%d%H%M%S'),)
    query += where + ' ORDER BY start_utc'
    total = 0
    if progress:
        total = conn.execute('SELECT COUNT(*) FROM guide' + where, params).fetchone()[0]
        progress('Reading guide listings', 0, total)

    programmes = []
    for row in conn.execute(query, params):
        try:
            su = datetime.strptime(row['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
            eu = datetime.strptime(row['end_utc'],   '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
        except Exception:
            continue
        sl = su.astimezone(local_tz)
        el = eu.astimezone(local_tz)
        programmes.append({
            'title':      row['title'],
            'channel_id': row['channel_id'],
            'channel':    row['channel_name'] or channel_map.get(row['channel_id'], row['channel_id']),
            'start_ts':   su.timestamp(),
            'stop_ts':    eu.timestamp(),
            'start_iso':  sl.isoformat(),
            'stop_iso':   el.isoformat(),
            'start_fmt':  sl.strftime('%Y-%m-%d %H:%M'),
            'stop_fmt':   el.strftime('%H:%M'),
            'desc':          row['desc'] or '',
            'category':      row['category'] or '',
            'episode_title': row['episode_title'] or '',
            'season_num':    row['season_num'],
            'episode_num':   row['episode_num'],
            'prog_type':     row['prog_type'] or '',
            'year':          (row['year'] or '') if has_year else '',
        })
        if progress and len(programmes) % 25000 == 0:
            progress('Reading guide listings', len(programmes), total)
        # The complete guide can contain several million rows.  Briefly yield
        # while it is being assembled so interactive requests (especially the
        # airings lookup behind a programme modal) are not starved after a
        # restart.
        if len(programmes) % 5000 == 0:
            time.sleep(0.002)

    conn.close()

    # Propagate prog_type + episode data from SD rows to XMLTV rows
    # SD rows have numeric channel_ids; XMLTV rows have domain-style channel_ids
    # Match by title (for prog_type) and title+start_ts±15min (for episode details)
    if progress:
        progress('Finishing programme details', len(programmes), len(programmes))
    title_pt   = {}   # title → prog_type
    # title → list of (start_ts, season_num, episode_num, episode_title)
    title_eps  = {}
    for p in programmes:
        if p['prog_type']:
            title_pt[p['title']] = p['prog_type']
        if p.get('season_num') is not None or p.get('episode_title'):
            title_eps.setdefault(p['title'], []).append({
                'ts':  p['start_ts'],
                'sn':  p.get('season_num'),
                'en':  p.get('episode_num'),
                'et':  p.get('episode_title', ''),
            })
    filled_pt = 0; filled_ep = 0
    TOLERANCE = 900  # 15 minutes in seconds
    # Each title's episode list was appended while iterating the guide in
    # start-time order.  Keep a parallel timestamp list so matching an XMLTV
    # row takes a tiny binary search, not a walk through every episode ever
    # broadcast under that title.  The old nested scan could monopolize the
    # server for minutes after startup and make Play/Record controls vanish.
    title_ep_times = {
        title: [ep['ts'] for ep in episodes]
        for title, episodes in title_eps.items()
    }
    for p in programmes:
        if not p['prog_type'] and p['title'] in title_pt:
            p['prog_type'] = title_pt[p['title']]
            filled_pt += 1
        if p.get('season_num') is None and not p.get('episode_title'):
            episodes = title_eps.get(p['title'], [])
            if episodes:
                times = title_ep_times[p['title']]
                pos = bisect_left(times, p['start_ts'])
                candidates = [i for i in (pos - 1, pos) if 0 <= i < len(episodes)]
                if candidates:
                    best_i = min(candidates, key=lambda i: abs(times[i] - p['start_ts']))
                    ep = episodes[best_i]
                    if abs(ep['ts'] - p['start_ts']) <= TOLERANCE:
                        p['season_num']    = ep['sn']
                        p['episode_num']   = ep['en']
                        p['episode_title'] = ep['et']
                        filled_ep += 1
    # A film's year is on the Schedules Direct listing only.  Give the same film's provider
    # listings that year too, matching by title and a start time within 15 minutes.  A West or
    # Pacific feed airs the same film three hours after the East listing, so a time shifted by
    # three hours matches too, but only when nothing matches at the same time.
    title_years = {}
    for p in programmes:
        if p.get('year'):
            title_years.setdefault(p['title'], []).append((p['start_ts'], p['year']))
    filled_year = 0
    for p in programmes:
        if p.get('year') or p['title'] not in title_years or p['prog_type'] not in ('MV', ''):
            continue
        years = set()
        for shifts in GUIDE_FEED_SHIFTS:
            years = {y for ts, y in title_years[p['title']]
                     if any(abs(ts + shift - p['start_ts']) <= TOLERANCE for shift in shifts)}
            if years:
                break
        if len(years) == 1:        # two years inside the window would be a guess: leave it blank
            p['year'] = years.pop()
            filled_year += 1
    print(f'[startup] Propagated prog_type={filled_pt}, episode info={filled_ep}, year={filled_year} XMLTV programmes')

    _epg['channels']    = channels
    _epg['channel_map'] = channel_map
    _epg['programmes']  = programmes
    _epg['programme_starts'] = [p['start_ts'] for p in programmes]
    _epg['loaded']      = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if progress:
        progress('Guide ready', len(programmes), len(programmes))
    return len(programmes)

def _decode_provider_epg_text(value):
    """Xtream's short-EPG API base64-encodes programme text."""
    if not value:
        return ''
    try:
        import base64
        return base64.b64decode(str(value)).decode('utf-8', 'replace').strip()
    except Exception:
        return str(value).strip()

def refresh_provider_live_epg(guide_db_path=None, *, limit=24):
    """Overlay current listings from the provider's live per-channel EPG.

    The bulk XMLTV file can lag even while the provider's streams and its
    player API are current.  Refresh the user's favourites from the same live
    API used by player apps, and only replace the time ranges returned there.
    """
    from urllib import parse as urlparse, request as urlreq

    cfg = load_config()
    base = str(cfg.get('epg_url') or '').rstrip('/')
    user = str(cfg.get('epg_user') or '')
    password = str(cfg.get('epg_pass') or '')
    movies_db = cfg.get('db_path', '/Volumes/EPG/Movies.db')
    guide_db_path = guide_db_path or cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    if not base or not user or not password:
        return {'updated': 0, 'channels': 0, 'skipped': 0, 'error': 'Provider credentials are not configured'}

    with _provider_live_epg_lock:
        try:
            api_base = base + '/player_api.php'
            auth = {'username': user, 'password': password}
            live_query = urlparse.urlencode({**auth, 'action': 'get_live_streams'})
            req = urlreq.Request(api_base + '?' + live_query, headers={'User-Agent': 'TiViMate/4.7.0'})
            with urlreq.urlopen(req, timeout=25) as resp:
                live_streams = json.loads(resp.read())
        except Exception as exc:
            return {'updated': 0, 'channels': 0, 'skipped': 0,
                    'error': f'Provider live-channel lookup failed: {exc}'}

        # Save the provider's authoritative channel identity before any name
        # matching happens.  This both repairs correct exact mappings and
        # removes older discovered mappings whose label merely looked similar.
        try:
            ensure_guide_db(guide_db_path)
            conn = sqlite3.connect(guide_db_path, timeout=30)
            guide_ids = {row[0] for row in conn.execute(
                'SELECT channel_id FROM guide_channels'
            ).fetchall()}
            authority_rows = [
                ('primestreams', str(stream.get('stream_id') or ''),
                 str(stream.get('epg_channel_id') or '').strip(),
                 str(stream.get('name') or '').strip(), time.time())
                for stream in live_streams
                if str(stream.get('stream_id') or '').strip()
                and str(stream.get('epg_channel_id') or '').strip()
            ]
            conn.executemany('''INSERT INTO provider_stream_authority
                              (provider,stream_id,epg_channel_id,provider_name,checked_at)
                              VALUES (?,?,?,?,?)
                              ON CONFLICT(provider,stream_id) DO UPDATE SET
                                epg_channel_id=excluded.epg_channel_id,
                                provider_name=excluded.provider_name,
                                checked_at=excluded.checked_at''', authority_rows)
            # A discovery is usable only when it agrees with that identity.
            conn.execute('''DELETE FROM discovered_streams
                            WHERE EXISTS (
                              SELECT 1 FROM provider_stream_authority authority
                              WHERE authority.provider='primestreams'
                                AND authority.stream_id=discovered_streams.stream_id
                                AND authority.epg_channel_id != discovered_streams.channel_id
                            )''')
            exact_rows = [
                (str(stream.get('epg_channel_id')).strip(),
                 str(stream.get('name') or '').strip(),
                 str(stream.get('stream_id') or '').strip(),
                 str(stream.get('name') or '').strip(), time.time())
                for stream in live_streams
                if str(stream.get('epg_channel_id') or '').strip() in guide_ids
            ]
            conn.executemany('''INSERT INTO discovered_streams
                              (channel_id,channel_name,stream_id,provider_name,discovered_at)
                              VALUES (?,?,?,?,?)
                              ON CONFLICT(channel_id) DO UPDATE SET
                                channel_name=excluded.channel_name,
                                stream_id=excluded.stream_id,
                                provider_name=excluded.provider_name,
                                discovered_at=excluded.discovered_at''', exact_rows)
            conn.commit(); conn.close()
            _invalidate_provider_stream_authority_cache()
        except Exception as exc:
            print(f'[provider-live-epg] authority map: {exc}')

        # The provider's own epg_channel_id is the authoritative mapping.  It
        # corrects legacy stream IDs (including channels whose names are too
        # similar for name matching) before the short EPG is requested.
        by_epg_id = {str(s.get('epg_channel_id') or '').strip(): s
                     for s in live_streams if str(s.get('epg_channel_id') or '').strip()}
        try:
            mconn = sqlite3.connect(movies_db)
            mconn.row_factory = sqlite3.Row
            favorites = mconn.execute('''SELECT channel_id, nickname, guide_channel, stream_id
                                         FROM channels
                                         WHERE favorite=1 AND stream_id IS NOT NULL
                                           AND guide_channel IS NOT NULL AND guide_channel != ''
                                           AND (is_bad=0 OR is_bad IS NULL)''').fetchall()
        except Exception as exc:
            return {'updated': 0, 'channels': 0, 'skipped': 0,
                    'error': f'Could not read favourite channels: {exc}'}

        targets = []
        for row in favorites:
            channel_id = str(row['guide_channel'])
            stream = by_epg_id.get(channel_id)
            # Do not use a legacy stream ID when the provider says it belongs
            # to a different XMLTV channel.  A missing verified stream is
            # safer than playing or recording the wrong programme.
            legacy_id = str(row['stream_id'] or '').strip()
            stream_id = str((stream or {}).get('stream_id') or '').strip()
            if not stream_id and _primestream_authoritative_channel(channel_id, legacy_id):
                stream_id = legacy_id
            if not stream_id:
                continue
            if stream and str(row['stream_id'] or '') != stream_id:
                mconn.execute('UPDATE channels SET stream_id=? WHERE channel_id=?',
                              (stream_id, row['channel_id']))
            targets.append((channel_id, str(row['nickname'] or channel_id), stream_id))
        mconn.commit()
        mconn.close()

        # Fetch each favourite's currently active/upcoming listing.  This is a
        # small bounded set (not the whole provider catalogue) and avoids the
        # known-stale bulk XMLTV file.
        listings_by_channel = {}
        skipped = 0
        for channel_id, channel_name, stream_id in targets:
            try:
                query = urlparse.urlencode({**auth, 'action': 'get_short_epg',
                                            'stream_id': stream_id, 'limit': str(limit)})
                req = urlreq.Request(api_base + '?' + query, headers={'User-Agent': 'TiViMate/4.7.0'})
                with urlreq.urlopen(req, timeout=15) as resp:
                    payload = json.loads(resp.read())
                rows = payload.get('epg_listings') if isinstance(payload, dict) else []
                parsed = []
                for item in rows or []:
                    try:
                        start = datetime.fromtimestamp(float(item['start_timestamp']), timezone.utc)
                        end = datetime.fromtimestamp(float(item['stop_timestamp']), timezone.utc)
                    except (KeyError, TypeError, ValueError, OSError):
                        continue
                    title = _decode_provider_epg_text(item.get('title'))
                    if title and end > start:
                        parsed.append((title, start.strftime('%Y%m%d%H%M%S'),
                                       end.strftime('%Y%m%d%H%M%S'),
                                       _decode_provider_epg_text(item.get('description'))[:300]))
                if parsed:
                    listings_by_channel[channel_id] = (channel_name, parsed)
                else:
                    skipped += 1
            except Exception as exc:
                print(f'[provider-live-epg] {channel_name}: {exc}')
                skipped += 1

        if not listings_by_channel:
            return {'updated': 0, 'channels': 0, 'skipped': skipped,
                    'error': 'Provider returned no current EPG listings for favourite channels'}

        conn = sqlite3.connect(guide_db_path, timeout=30)
        conn.execute('PRAGMA busy_timeout=30000')
        inserted = 0
        try:
            for channel_id, (channel_name, rows) in listings_by_channel.items():
                first_start = min(row[1] for row in rows)
                last_end = max(row[2] for row in rows)
                # Replace only the live API's window.  Longer Schedule Direct
                # data outside this period remains available in the guide.
                conn.execute('''DELETE FROM guide WHERE channel_id=?
                                AND start_utc >= ? AND start_utc < ?''',
                             (channel_id, first_start, last_end))
                old_channel = conn.execute('SELECT icon FROM guide_channels WHERE channel_id=?',
                                           (channel_id,)).fetchone()
                conn.execute('''INSERT OR REPLACE INTO guide_channels(channel_id, channel_name, icon)
                                VALUES (?,?,?)''',
                             (channel_id, channel_name, old_channel[0] if old_channel else ''))
                for title, start_utc, end_utc, desc in rows:
                    cur = conn.execute('''INSERT OR IGNORE INTO guide
                                        (title, channel_id, channel_name, start_utc, end_utc, desc, category)
                                        VALUES (?,?,?,?,?,?,?)''',
                                       (title, channel_id, channel_name, start_utc, end_utc, desc, ''))
                    inserted += cur.rowcount
            conn.commit()
        finally:
            conn.close()

        _ps_channel_cache['loaded_at'] = 0
        return {'updated': inserted, 'channels': len(listings_by_channel), 'skipped': skipped}

def load_epg(path, tz_str='America/New_York'):
    """Legacy XML-only load (kept for fallback). Prefers guide.db path."""
    import xml.etree.ElementTree as ET
    from zoneinfo import ZoneInfo
    local_tz = ZoneInfo(tz_str)

    tree = ET.parse(path)
    root = tree.getroot()

    channels = []
    channel_map = {}
    for ch in root.findall('channel'):
        cid  = ch.get('id', '')
        nel  = ch.find('display-name')
        name = nel.text if nel is not None else cid
        icon_el = ch.find('icon')
        icon = icon_el.get('src','') if icon_el is not None else ''
        channels.append({'id': cid, 'name': name, 'icon': icon})
        channel_map[cid] = name

    programmes = []
    for prog in root.findall('programme'):
        ss = prog.get('start',''); es = prog.get('stop','')
        ch_id = prog.get('channel','')
        tel   = prog.find('title')
        title = tel.text if tel is not None else ''
        if not ss or not title:
            continue
        try:
            su = _parse_dt(ss)
            eu = _parse_dt(es) if es else su + timedelta(hours=1)
        except Exception:
            continue
        sl = su.astimezone(local_tz)
        el = eu.astimezone(local_tz)
        del_el = prog.find('desc')
        desc = del_el.text[:300] if del_el is not None and del_el.text else ''
        cat_el = prog.find('category')
        cat = cat_el.text if cat_el is not None else ''
        programmes.append({
            'title':      title,
            'channel_id': ch_id,
            'channel':    channel_map.get(ch_id, ch_id),
            'start_ts':   su.timestamp(),
            'stop_ts':    eu.timestamp(),
            'start_iso':  sl.isoformat(),
            'stop_iso':   el.isoformat(),
            'start_fmt':  sl.strftime('%Y-%m-%d %H:%M'),
            'stop_fmt':   el.strftime('%H:%M'),
            'desc':       desc,
            'category':   cat,
        })

    programmes.sort(key=lambda p: p['start_ts'])
    _epg['channels']    = channels
    _epg['channel_map'] = channel_map
    _epg['programmes']  = programmes
    _epg['programme_starts'] = [p['start_ts'] for p in programmes]
    _epg['loaded']      = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    return len(programmes)

# ── Conversions ───────────────────────────────────────────────────────────────

_convs = {}   # conv_id -> {file, status, progress, log, pid}
_conv_lock = threading.Lock()
_plex_info_cache = {}  # norm_title -> ffprobe result dict
_stream_info_cache = {}  # channel_id -> (timestamp, safe ffprobe result)
_plex_episode_cache = {'root': '', 'loaded_at': 0, 'episodes': set()}
_tmdb_series_catalog_cache = {}
_provider_stream_authority_cache = {'path': '', 'loaded_at': 0, 'by_stream': {}}
_plex_series_scan_lock = threading.Lock()
_plex_series_scan = {
    'running': False, 'completed': 0, 'total': 0,
    'phase': '', 'result': None, 'error': '',
}
_plex_title_cache = {
    'roots': (), 'loaded_at': 0, 'movies': set(), 'movie_versions': set(),
    'unyearred_movies': set(), 'shows': set(),
}

def _run_conv(conv_id, inp, out):
    cmd = ['ffmpeg', '-y', '-i', inp,
           '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k',
           '-movflags', '+faststart', out]
    with _conv_lock:
        _convs[conv_id].update({'status': 'running', 'progress': 0, 'log': []})
    try:
        proc = subprocess.Popen(cmd, stderr=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, text=True)
        with _conv_lock:
            _convs[conv_id]['pid'] = proc.pid
        duration = None
        for line in proc.stderr:
            line = line.strip()
            with _conv_lock:
                _convs[conv_id]['log'].append(line)
                if len(_convs[conv_id]['log']) > 100:
                    _convs[conv_id]['log'] = _convs[conv_id]['log'][-50:]
            if not duration:
                m = re.search(r'Duration:\s*(\d+):(\d+):(\d+)', line)
                if m:
                    h, mn, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    duration = h*3600 + mn*60 + s
            if duration:
                m = re.search(r'time=(\d+):(\d+):(\d+)', line)
                if m:
                    h, mn, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    pct = min(99, int((h*3600+mn*60+s) / duration * 100))
                    with _conv_lock:
                        _convs[conv_id]['progress'] = pct
        proc.wait()
        with _conv_lock:
            if proc.returncode == 0:
                _convs[conv_id].update({'status': 'done', 'progress': 100})
            else:
                _convs[conv_id]['status'] = 'error'
    except Exception as e:
        with _conv_lock:
            _convs[conv_id].update({'status': 'error', 'error': str(e)})

# ── Recording Engine ──────────────────────────────────────────────────────────

_recs      = {}   # rec_id → {title, channel, start_ts, stop_ts, status, progress, log, pid, file}
_rec_lock  = threading.Lock()
_rec_cancel_events = {}  # rec_id → threading.Event

def _rec_status_base(status):
    """Normalize verbose states such as 'scheduled (12m away)'."""
    return (status or '').split('(', 1)[0].strip().lower()

def _rec_is_active(rec):
    return _rec_status_base(rec.get('status')) in {
        'queued', 'scheduled', 'agent_claimed', 'preflight', 'waiting',
        'recording', 'converting', 'awaiting_transfer', 'transferring', 'copying'
    }

def _recording_backend():
    backend = str(load_config().get('recording_backend', 'local')).strip().lower()
    return backend if backend in ('local', 'agent') else 'local'

def _guide_db_path():
    cfg = load_config()
    return cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))

def _init_recordings_table():
    """Create recordings table in guide.db if it doesn't exist."""
    try:
        conn = sqlite3.connect(_guide_db_path())
        conn.execute('''CREATE TABLE IF NOT EXISTS recordings (
            rec_id      TEXT PRIMARY KEY,
            title       TEXT,
            channel     TEXT,
            channel_id  TEXT,
            start_ts    REAL,
            stop_ts     REAL,
            start_time  TEXT,
            status      TEXT DEFAULT "queued",
            failure_reason TEXT,
            file        TEXT,
            created_at  TEXT
        )''')
        # Wanted films whose recordings are kept private (out of Plex).  Kept here, in the guide
        # database this server owns, not in the shared Movies database.
        conn.execute('CREATE TABLE IF NOT EXISTS private_titles (norm TEXT, year TEXT, PRIMARY KEY (norm, year))')
        migrations = [
            ('backend', "TEXT DEFAULT 'local'"),
            ('stream_id', 'TEXT'),
            ('agent_id', 'TEXT'),
            ('lease_until', 'REAL'),
            ('heartbeat_at', 'REAL'),
            ('updated_at', 'TEXT'),
            ('quality_decision', 'TEXT'),
            ('result_json', 'TEXT'),
            ('episode_title', 'TEXT'),
            ('season_num', 'INTEGER'),
            ('episode_num', 'INTEGER'),
            ('is_series', 'INTEGER DEFAULT 0'),
            ('auto_upgrade', 'INTEGER DEFAULT 0'),
            ('stream_provider', "TEXT DEFAULT 'primestreams'"),
            ('stream_extension', "TEXT DEFAULT 'ts'"),
            ('guide_stop_ts', 'REAL'),
            ('overtime_cushion_seconds', 'INTEGER DEFAULT 0'),
            ('year', 'TEXT'),
            ('private', 'INTEGER DEFAULT 0'),
        ]
        for column, typedef in migrations:
            try:
                conn.execute(f'ALTER TABLE recordings ADD COLUMN {column} {typedef}')
            except sqlite3.OperationalError as e:
                if 'duplicate column name' not in str(e).lower():
                    raise
        conn.execute('''CREATE TABLE IF NOT EXISTS filler_captures (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id TEXT, channel TEXT, stream_id TEXT, show TEXT,
            start_ts REAL, until_ts REAL, status TEXT, seconds INTEGER, drops INTEGER, episodes INTEGER,
            filed INTEGER, held INTEGER, file TEXT, note TEXT, finished_ts REAL)''')
        conn.commit()
        conn.close()
    except Exception as e:
        print(f'[recdb] init error: {e}')

def _db_upsert_rec(rec_id, rec):
    """Insert or update a recording row in guide.db."""
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.execute('PRAGMA busy_timeout=30000')
        conn.execute('''INSERT INTO recordings
            (rec_id, title, channel, channel_id, start_ts, stop_ts, start_time,
             status, failure_reason, file, created_at, backend, stream_id, updated_at,
             episode_title, season_num, episode_num, is_series, auto_upgrade, stream_provider, stream_extension,
             guide_stop_ts, overtime_cushion_seconds, year, private)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(rec_id) DO UPDATE SET
              status=excluded.status,
              failure_reason=excluded.failure_reason,
              file=excluded.file,
              backend=excluded.backend,
              stream_id=excluded.stream_id,
              updated_at=excluded.updated_at,
              episode_title=excluded.episode_title,
              season_num=excluded.season_num,
              episode_num=excluded.episode_num,
              is_series=excluded.is_series,
              auto_upgrade=excluded.auto_upgrade,
              stream_provider=excluded.stream_provider,
              stream_extension=excluded.stream_extension,
              guide_stop_ts=excluded.guide_stop_ts,
              overtime_cushion_seconds=excluded.overtime_cushion_seconds
        ''', (
            rec_id,
            rec.get('title',''),
            rec.get('channel', rec.get('channel_id','')),
            rec.get('channel_id',''),
            rec.get('start_ts', 0),
            rec.get('stop_ts', 0),
            datetime.fromtimestamp(rec.get('start_ts', 0)).strftime('%Y-%m-%d %H:%M:%S') if rec.get('start_ts') else '',
            rec.get('status','queued'),
            rec.get('failure_reason',''),
            rec.get('file',''),
            datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            rec.get('backend', 'local'),
            rec.get('stream_id', ''),
            datetime.now(timezone.utc).isoformat(),
            rec.get('episode_title', ''),
            rec.get('season_num'),
            rec.get('episode_num'),
            1 if rec.get('is_series') else 0,
            1 if rec.get('auto_upgrade') else 0,
            rec.get('stream_provider', 'primestreams'),
            rec.get('stream_extension', 'ts'),
            rec.get('guide_stop_ts', rec.get('stop_ts', 0)),
            rec.get('overtime_cushion_seconds', 0),
            rec.get('year', ''),
            1 if rec.get('private') else 0,
        ))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f'[recdb] upsert error: {e}')
        return False

def _db_update_rec_status(rec_id, status, failure_reason='', file=''):
    """Update just the status/file of a recording in guide.db."""
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.execute('PRAGMA busy_timeout=30000')
        conn.execute(
            'UPDATE recordings SET status=?, failure_reason=?, file=? WHERE rec_id=?',
            (status, failure_reason, file, rec_id)
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f'[recdb] status update error: {e}')
        return False

def _reliability_rank(reliability):
    """0 reliable (green dot), 1 no history yet, 2 some failures (yellow), 3 suspect (red): how a channel sorts."""
    level = (reliability or {}).get('level')
    return {'reliable': 0, 'warning': 2, 'suspect': 3}.get(level, 1)


def _sort_favorite_channels(channels):
    """Premium favorites first, then within each group the channels that record well, then the doubtful ones, then the
    ones that keep failing; by name within each step."""
    channels.sort(key=lambda channel: (
        not _is_premium_favorite_channel(channel['name']),
        _reliability_rank(channel.get('reliability')),
        channel['name'].lower()))
    return channels


def _channel_recording_reliability(days=30):
    """Summarize recent real recording outcomes by source channel.

    Skipped/cancelled jobs are intentional choices, so they are excluded.  A
    small sample gets a warning rather than a red label; red means a recurring
    problem or a clearly poor failure rate.
    """
    since = time.time() - days * 86400
    outcomes = {}
    try:
        # This is only a guide decoration.  During a guide rebuild it must not
        # hold up the programme window waiting for the writer's database lock.
        conn = sqlite3.connect(_guide_db_path(), timeout=1)
        conn.execute('PRAGMA busy_timeout=1000')
        conn.row_factory = sqlite3.Row
        rows = conn.execute('''SELECT channel_id,status,failure_reason,start_ts FROM recordings
                               WHERE start_ts >= ? AND channel_id IS NOT NULL
                                 AND TRIM(channel_id) != '' ''', (since,)).fetchall()
        conn.close()
    except Exception:
        return outcomes
    resets = _channel_resets()
    for row in rows:
        status = _rec_status_base(row['status'])
        if row['start_ts'] is not None and not _counts_after_reset(resets, str(row['channel_id']), row['start_ts'], row['failure_reason']):
            continue                      # before a reset on this channel: it no longer counts
        if status == 'done':
            key = row['channel_id']
            outcomes.setdefault(key, {'ok': 0, 'failed': 0, 'damaged': 0})['ok'] += 1
        elif status in {'failed', 'error', 'done_ts', 'stale', 'missed'}:
            key = row['channel_id']
            # A recording whose video came out damaged counts double: two of them make a channel
            # suspect, so unattended recording stops using a source that keeps corrupting video.
            damaged = 'damaged' in str(row['failure_reason'] or '').lower()
            stats = outcomes.setdefault(key, {'ok': 0, 'failed': 0, 'damaged': 0})
            stats['failed'] += 2 if damaged else 1
            stats['damaged'] += 1 if damaged else 0
    for stats in outcomes.values():
        total = stats['ok'] + stats['failed']
        rate = stats['failed'] / total if total else 0
        if stats['failed'] >= 3 or (total >= 3 and rate >= 0.40):
            level, label = 'suspect', 'Suspect'
        elif stats['failed']:
            level, label = 'warning', 'Some failures'
        else:
            level, label = 'reliable', 'Reliable'
        stats.update({'total': total, 'rate': rate, 'level': level, 'label': label})
    return outcomes

def _channel_history_warning(channel_id, reliability=None):
    """Stats to show before a recording from a channel with a poor recent record, or None.

    "Poor" is a suspect channel, or two or more bad recordings making up a quarter or more of its
    recent ones.  The counts are real recordings over the last 30 days (a damaged one is counted
    double in the reliability score, so it is taken back to one here).
    """
    stats = (reliability if reliability is not None else _channel_recording_reliability()).get(channel_id)
    if not stats:
        return None
    damaged = stats.get('damaged', 0)
    plain = stats['failed'] - 2 * damaged
    problems = plain + damaged
    total = stats['ok'] + problems
    if not (stats.get('level') == 'suspect' or (problems >= 2 and total and problems / total >= 0.25)):
        return None
    parts = []
    if plain:
        parts.append(f'{plain} failed or ended early')
    if damaged:
        parts.append(f'{damaged} came out with damaged video')
    return {'ok': stats['ok'], 'problems': problems, 'total': total, 'damaged': damaged,
            'level': stats.get('level', ''),
            'text': f'{problems} of {total} recent recordings from this channel went wrong ('
                    + ', '.join(parts) + ') in the last 30 days.'}


def _better_channel_airings(title, year, channel_id, limit=5):
    """Other upcoming airings of a film or show on commercial-free channels with a better record."""
    out = []
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        conn.row_factory = sqlite3.Row
        now = datetime.now(timezone.utc)
        # Narrow in SQL to titles that contain this one: folding every programme in the guide in
        # Python made the Record button wait for seconds.  (Sky listings carry "(2018)" after the
        # title, so the match is "contains", and the exact comparison follows.)
        plain = re.sub(r'\s*\(\d{4}\)\s*$', '', title or '').strip()
        like = '%' + plain.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        rows = conn.execute('''SELECT title, channel_id, channel_name, start_utc, COALESCE(year, '') AS year
                               FROM guide WHERE start_utc>? AND start_utc<? AND title LIKE ? ESCAPE '\\'
                               ORDER BY start_utc''',
                            (now.strftime('%Y%m%d%H%M%S'),
                             (now + timedelta(days=14)).strftime('%Y%m%d%H%M%S'), like)).fetchall()
        conn.close()
        wanted_year = _clean_year(year)
        reliability = _channel_recording_reliability()
        for row in rows:
            if row['channel_id'] == channel_id or fold_title(re.sub(r'\s*\(\d{4}\)\s*$', '', row['title'])) != fold_title(plain):
                continue
            row_year = _clean_year(row['year'])
            if wanted_year and row_year and abs(int(wanted_year) - int(row_year)) > 1:
                continue
            if not _is_rerecord_channel(row['channel_name']) or _channel_history_warning(row['channel_id'], reliability):
                continue
            stats = reliability.get(row['channel_id'])
            when = datetime.strptime(row['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
            out.append({'channel': row['channel_name'], 'start_ts': when.timestamp(),
                        'record': (f"{stats['ok']} recent recording(s) came out fine" if stats and stats.get('ok')
                                   else 'no recent recordings from this channel')})
            if len(out) >= limit:
                break
    except Exception:
        pass
    return out


def _recent_same_source_failure(title, channel_id, days=14, season=None, episode=None):
    """Avoid automatic retry loops for one title from one proven-bad source.

    For a numbered episode only a failure of THAT episode counts, so one bad episode does not stop the
    rest of the series from being booked on the channel.  A reset on the channel (the channel report's Reset
    button) ignores failures from before it.
    """
    try:
        cutoff = max(time.time() - days * 86400, _channel_resets().get(str(channel_id), 0))
        sql = '''SELECT 1 FROM recordings
                   WHERE lower(title)=lower(?) AND channel_id=? AND start_ts>=?
                     AND status IN ('failed','error','done_ts')'''
        params = [title, channel_id, cutoff]
        if season is not None and episode is not None:
            sql += ' AND season_num=? AND episode_num=?'
            params += [season, episode]
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        row = conn.execute(sql + ' LIMIT 1', params).fetchone()
        conn.close()
        return bool(row)
    except Exception:
        return False

def _user_cancelled_airings():
    """Airings (channel id, start second) the owner cancelled by hand, so automation does not book them again.

    A cancel is remembered while the airing is still on, and for an hour after it ends (not for an hour after it
    STARTED: a long show would be booked again while still airing).
    """
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        rows = conn.execute("""SELECT channel_id, start_ts FROM recordings
                               WHERE status='cancelled' AND failure_reason='Cancelled by user'
                                 AND stop_ts>?""", (time.time() - 3600,)).fetchall()
        conn.close()
        return {(str(cid), int(ts)) for cid, ts in rows if ts is not None}
    except Exception:
        return set()


def _is_cancelled_by_user(cancelled, channel_id, start_ts):
    """True when this airing (within a few seconds of the same start) is one the owner cancelled."""
    return any(cid == str(channel_id) and abs(ts - float(start_ts)) <= 5 for cid, ts in cancelled)


def _reconcile_stale_recordings():
    """Mark jobs that could not have survived a prior server stop."""
    try:
        now = time.time()
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.execute('PRAGMA busy_timeout=30000')
        conn.execute('''UPDATE recordings
                        SET status='queued', failure_reason='Resuming after server restart'
                        WHERE COALESCE(backend,'local')='local'
                        AND status='recording' AND stop_ts > ?''', (now,))
        conn.execute('''UPDATE recordings
                        SET status='failed', failure_reason='Recording interrupted by server stop'
                        WHERE COALESCE(backend,'local')='local'
                        AND status='recording' AND stop_ts <= ?''', (now,))
        conn.execute('''UPDATE recordings
                        SET status='skipped_too_short', failure_reason='Recording window passed while server was stopped'
                        WHERE COALESCE(backend,'local')='local'
                        AND status IN ('queued','scheduled') AND stop_ts <= ?''', (now,))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f'[recdb] stale reconciliation error: {e}')

def _protect_pending_sports_recordings():
    """Add overtime protection to sports bookings queued before this version."""
    try:
        db_path = _guide_db_path()
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        rows = conn.execute('''SELECT * FROM recordings
                               WHERE status IN ('queued','scheduled')
                                 AND stop_ts>? AND COALESCE(overtime_cushion_seconds,0)=0''',
                            (time.time(),)).fetchall()
        protected = 0
        for row in rows:
            guide_stop_ts = float(row['guide_stop_ts'] or row['stop_ts'] or 0)
            if not _is_sports_guide_airing(row['channel_id'], row['start_ts'], row['title'], db_path):
                continue
            padded_stop_ts = guide_stop_ts + SPORTS_OVERTIME_CUSHION_SECONDS
            _url, stream_error, debug = _resolve_recording_source(
                row['channel_id'], row['start_ts'], padded_stop_ts, row['rec_id']
            )
            # Keep a working previously-selected source when the source lookup
            # is temporarily unavailable; the padded window still protects the
            # capture itself and will be checked again by the recording agent.
            provider = row['stream_provider'] or 'primestreams'
            stream_id = row['stream_id'] or ''
            extension = row['stream_extension'] or 'ts'
            if not stream_error:
                provider = str(debug.get('provider') or provider)
                stream_id = str(debug.get('stream_id') or stream_id)
                extension = str(debug.get('stream_extension') or extension)
            conn.execute('''UPDATE recordings
                            SET stop_ts=?, guide_stop_ts=?, overtime_cushion_seconds=?,
                                stream_provider=?, stream_id=?, stream_extension=?
                            WHERE rec_id=?''',
                         (padded_stop_ts, guide_stop_ts, SPORTS_OVERTIME_CUSHION_SECONDS,
                          provider, stream_id, extension, row['rec_id']))
            protected += 1
        conn.commit()
        conn.close()
        if protected:
            print(f'[recdb] added overtime protection to {protected} pending sports recording(s)')
    except Exception as e:
        print(f'[recdb] overtime protection update error: {e}')

def _load_pending_recs():
    """On startup, reload queued/scheduled recs from guide.db that haven't aired yet."""
    _init_recordings_table()
    _protect_pending_sports_recordings()
    _reconcile_stale_recordings()
    try:                          # bookings the recorder never started while it (or the dashboard) was down
        closed = _expire_missed_bookings()
        if closed:
            print(f'[recdb] closed out {closed} booking(s) that never started')
    except Exception as exc:
        print(f'[recdb] missed-booking cleanup error: {exc}')
    try:
        conn = sqlite3.connect(_guide_db_path())
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM recordings
               WHERE status IN ('queued','scheduled') AND stop_ts > ?
               AND COALESCE(backend,'local')='local'""",
            (time.time() + 60,)
        ).fetchall()
        agent_rows = conn.execute(
            """SELECT * FROM recordings
               WHERE COALESCE(backend,'local')='agent'
               AND status NOT IN ('done','done_ts','cancelled','failed','error',
                                  'skipped_existing_better','skipped_too_short')
               AND stop_ts > ?""", (time.time(),)
        ).fetchall()
        conn.close()
        for r in rows:
            rec_id = r['rec_id']
            rec = {
                'title':      r['title'],
                'channel_id': r['channel_id'],
                'channel':    r['channel'],
                'start_ts':   r['start_ts'],
                'stop_ts':    r['stop_ts'],
                'guide_stop_ts': r['guide_stop_ts'] or r['stop_ts'],
                'overtime_cushion_seconds': r['overtime_cushion_seconds'] or 0,
                'status':     'queued',
                'progress':   0,
                'log':        [],
                'pid':        None,
                'file':       r['file'] or None,
                'backend':    'local',
                'stream_id':  r['stream_id'] or '',
                'stream_provider': r['stream_provider'] or 'primestreams',
                'stream_extension': r['stream_extension'] or 'ts',
                'episode_title': r['episode_title'] or '',
                'season_num': r['season_num'], 'episode_num': r['episode_num'],
                'is_series': bool(r['is_series']),
                'auto_upgrade': bool(r['auto_upgrade']),
            }
            with _rec_lock:
                _recs[rec_id] = rec
                _rec_cancel_events[rec_id] = threading.Event()
            t = threading.Thread(target=_run_recording, args=(rec_id,), daemon=True)
            t.start()
        for r in agent_rows:
            rec_id = r['rec_id']
            with _rec_lock:
                _recs[rec_id] = {
                    'title': r['title'], 'channel_id': r['channel_id'],
                    'channel': r['channel'], 'start_ts': r['start_ts'],
                    'stop_ts': r['stop_ts'], 'status': r['status'],
                    'guide_stop_ts': r['guide_stop_ts'] or r['stop_ts'],
                    'overtime_cushion_seconds': r['overtime_cushion_seconds'] or 0,
                    'progress': 0, 'log': [], 'pid': None,
                    'file': r['file'] or None, 'backend': 'agent',
                    'stream_id': r['stream_id'] or '',
                    'stream_provider': r['stream_provider'] or 'primestreams',
                    'stream_extension': r['stream_extension'] or 'ts',
                    'episode_title': r['episode_title'] or '',
                    'season_num': r['season_num'], 'episode_num': r['episode_num'],
                    'is_series': bool(r['is_series']),
                    'auto_upgrade': bool(r['auto_upgrade']),
                }
        if rows:
            print(f'[recdb] reloaded {len(rows)} pending recording(s)')
    except Exception as e:
        print(f'[recdb] load error: {e}')

def _is_bad_primestream_channel(channel_id):
    """Whether the owner has disabled this PrimeStreams guide channel.

    ``is_bad`` is set after a real-world check finds that a provider feed does
    not carry the advertised linear channel.  Provider auto-discovery may
    later rediscover the same feed, but must never silently overrule that
    explicit safety decision.
    """
    try:
        rows = db_rows(
            'SELECT 1 FROM channels WHERE guide_channel=? AND is_bad=1 LIMIT 1',
            (channel_id,)
        )
        return bool(rows)
    except Exception:
        return False

PRIMESTREAMS_OFF_MESSAGE = 'PrimeStreams is switched off in the dashboard, and Eaglecast cannot carry this channel or time.'


def _primestreams_enabled():
    """False while the owner has switched PrimeStreams off (config ``primestreams_enabled``)."""
    try:
        return load_config().get('primestreams_enabled', True) is not False
    except Exception:
        return True


def _stream_url(channel_id, preferred_provider=None):
    """Stream address for a channel, or an error while PrimeStreams is switched off and it would be the source.
    Returns (url, error, debug_info) where debug_info is a dict."""
    if preferred_provider == 'primestreams' and not _primestreams_enabled():
        return None, PRIMESTREAMS_OFF_MESSAGE, {'channel_id': channel_id, 'provider': 'primestreams'}
    url, error, debug = _stream_url_unchecked(channel_id, preferred_provider)
    if url and not error and (debug or {}).get('provider') != 'eaglecast' and not _primestreams_enabled():
        return None, PRIMESTREAMS_OFF_MESSAGE, debug
    return url, error, debug


def _stream_url_unchecked(channel_id, preferred_provider=None):
    """Look up stream_id from Movies.db and build the stream URL.
    Returns (url, error, debug_info) where debug_info is a dict."""
    import re as _re2
    cfg  = load_config()
    debug = {'channel_id': channel_id, 'matched_guide_channel': None, 'stream_id': None,
             'method': None, 'provider': None, 'stream_extension': 'ts'}
    verified_override = _primestream_verified_override(channel_id)
    if verified_override and preferred_provider != 'eaglecast':
        sid, mapped_name = verified_override
        debug.update({'method': 'verified PrimeStreams correction',
                      'matched_guide_channel': mapped_name, 'stream_id': sid,
                      'provider': 'primestreams'})
        return (f"{cfg['epg_url'].rstrip('/')}/live/{cfg['epg_user']}/"
                f"{cfg['epg_pass']}/{sid}.ts"), None, debug
    # Eaglecast is the preferred source once it has been explicitly mapped by
    # the owner.  PrimeStreams remains the automatic fallback.
    if preferred_provider in (None, 'eaglecast'):
        eaglecast = _eaglecast_stream_for_channel(channel_id)
        # A source that has once delivered the wrong programme must be blocked
        # for manual live playback as well as unattended recordings.
        if eaglecast and not _is_quarantined_eaglecast_stream(eaglecast):
            sid, mapped_name, extension = eaglecast
            debug.update({'method': 'Eaglecast map', 'matched_guide_channel': mapped_name or channel_id,
                          'stream_id': str(sid), 'provider': 'eaglecast',
                          'stream_extension': str(extension or 'ts')})
            url = _eaglecast_stream_url(sid, extension)
            return url, None if url else 'Eaglecast settings are incomplete', debug
    if _is_bad_primestream_channel(channel_id):
        return None, ('This PrimeStreams channel is disabled because it was '
                      'verified as the wrong feed.'), debug
    # A provider-discovered mapping is tied to this exact XMLTV channel ID and
    # avoids relying on the older NAS-side channel table.
    try:
        gconn = sqlite3.connect(_guide_db_path())
        discovered = gconn.execute(
            'SELECT stream_id, channel_name FROM discovered_streams WHERE channel_id=?',
            (channel_id,)
        ).fetchone()
        gconn.close()
        if (discovered and not _is_quarantined_primestream_stream(discovered[0])
                and _primestream_authoritative_channel(channel_id, discovered[0])):
            sid, mapped_name = discovered
            debug.update({'method': 'provider discovery',
                          'matched_guide_channel': mapped_name or channel_id,
                          'stream_id': str(sid), 'provider': 'primestreams'})
            url = f"{cfg['epg_url'].rstrip('/')}/live/{cfg['epg_user']}/{cfg['epg_pass']}/{sid}.ts"
            return url, None, debug
    except Exception as ex:
        debug['discovery_error'] = str(ex)
    rows = db_rows(
        'SELECT stream_id, guide_channel FROM channels WHERE guide_channel=? AND stream_id IS NOT NULL AND stream_id!="" LIMIT 1',
        (channel_id,)
    )
    if (rows and not _is_quarantined_primestream_stream(rows[0]['stream_id'])
            and _primestream_authoritative_channel(channel_id, rows[0]['stream_id'])):
        debug['method'] = 'direct'
        debug['matched_guide_channel'] = rows[0]['guide_channel']
    else:
        rows = []
        # Fallback: look up ALL channel_names for this channel_id from guide.db,
        # then try prefix-matching each against Movies.db guide_channel values.
        # Using all names matters — e.g. channel_id 18086 has both "SHOWX" (short,
        # won't match) and "Showtime Extreme" (long, matches "showtimeextreme.us").
        try:
            gdb_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
            gconn = sqlite3.connect(gdb_path)
            gnames = [r[0] for r in gconn.execute(
                'SELECT DISTINCT channel_name FROM guide WHERE channel_id=?', (channel_id,)
            ).fetchall()]
            gconn.close()
            debug['guide_names'] = gnames
            if gnames:
                mrows = db_rows('SELECT guide_channel, stream_id FROM channels WHERE stream_id IS NOT NULL AND stream_id!=""')
                mc = [(mr, _channel_match_base(mr['guide_channel'])) for mr in mrows]
                best_row = None
                best_diff = float('inf')
                best_name = None
                for name in sorted(gnames, key=len, reverse=True):
                    ch_norm = _channel_match_base(name)
                    if len(ch_norm) < 3:
                        continue
                    for mr, base in mc:
                        if (_is_quarantined_primestream_stream(mr['stream_id']) or
                                not _primestream_authoritative_channel(channel_id, mr['stream_id'], name)):
                            continue
                        if len(base) < 3:
                            continue
                        if (_same_linear_channel_name(name, mr['guide_channel']) or
                                base.startswith(ch_norm) or ch_norm.startswith(base)):
                            diff = abs(len(base) - len(ch_norm))
                            if diff < best_diff:
                                best_diff = diff
                                best_row = mr
                                best_name = name
                if best_row:
                    rows = [best_row]
                    debug['method'] = f'fuzzy ({best_name})'
                    debug['matched_guide_channel'] = best_row['guide_channel']
        except Exception as ex:
            debug['fuzzy_error'] = str(ex)
    if not rows:
        eaglecast = _eaglecast_stream_for_channel(channel_id) if preferred_provider != 'primestreams' else None
        if eaglecast:
            sid, mapped_name, extension = eaglecast
            debug.update({'method': 'Eaglecast fallback', 'matched_guide_channel': mapped_name or channel_id,
                          'stream_id': str(sid), 'provider': 'eaglecast',
                          'stream_extension': str(extension or 'ts')})
            url = _eaglecast_stream_url(sid, extension)
            return url, None if url else 'Eaglecast settings are incomplete', debug
        return None, 'No stream_id found for channel', debug
    sid = rows[0]['stream_id']
    if _is_quarantined_primestream_stream(sid):
        return None, 'This PrimeStreams feed is blocked because it delivered the wrong programme.', debug
    debug['stream_id'] = sid
    debug['provider'] = 'primestreams'
    url = f"{cfg['epg_url'].rstrip('/')}/live/{cfg['epg_user']}/{cfg['epg_pass']}/{sid}.ts"
    return url, None, debug

def _eaglecast_overlap(start_ts, stop_ts, exclude_rec_id=''):
    """Return one active/queued Eaglecast booking that overlaps this window."""
    active = ('queued', 'scheduled', 'agent_claimed', 'preflight', 'waiting',
              'recording', 'converting', 'awaiting_transfer', 'transferring')
    try:
        # Source selection is also used by the programme-detail panel.  A
        # temporary guide refresh must not make that panel appear frozen.
        conn = sqlite3.connect(_guide_db_path(), timeout=1)
        conn.execute('PRAGMA busy_timeout=1000')
        row = conn.execute('''SELECT title, channel, start_ts, stop_ts FROM recordings
                              WHERE COALESCE(stream_provider,'primestreams')='eaglecast'
                                AND status IN ({}) AND start_ts < ? AND stop_ts > ?
                                AND rec_id != ? ORDER BY start_ts LIMIT 1'''.format(
                                    ','.join('?' * len(active))),
                           list(active) + [stop_ts, start_ts, exclude_rec_id]).fetchone()
        conn.close()
        return row
    except Exception:
        return None

def _primestreams_conflict(start_ts, stop_ts, exclude_rec_id='', extra=()):
    """One booking that already holds the PrimeStreams account in this window, when it is full (else None).

    The account allows ``max_connections`` streams at once (one, for this account); a second stream makes the
    provider cut the new one after a few seconds.  Only bookings that stream from PrimeStreams count.  ``extra`` is a
    list of ``(start, stop)`` windows being placed in the same batch that are not in the database yet.
    """
    active = ('queued', 'scheduled', 'agent_claimed', 'preflight', 'waiting', 'recording')
    limit = _primestreams_max_connections()
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=1)
        conn.execute('PRAGMA busy_timeout=1000')
        rows = conn.execute('''SELECT title, channel, start_ts, stop_ts FROM recordings
                              WHERE COALESCE(stream_provider,'primestreams')='primestreams'
                                AND status IN ({}) AND start_ts < ? AND stop_ts > ?
                                AND rec_id != ? ORDER BY start_ts'''.format(','.join('?' * len(active))),
                            list(active) + [stop_ts, start_ts, exclude_rec_id]).fetchall()
        conn.close()
    except Exception:
        return None
    extras = [w for w in extra if float(w[0]) < float(stop_ts) and float(w[1]) > float(start_ts)]
    if len(rows) + len(extras) >= limit:
        return rows[0] if rows else ('another booking moved in the same batch', '', extras[0][0], extras[0][1])
    return None


def _primestreams_source(channel_id, start_ts, stop_ts, exclude_rec_id=''):
    """PrimeStreams as a recording source, unless its connection is already booked for an overlapping airing."""
    health = _primestreams_health()
    # Only a definite answer from the panel blocks a booking.  "No answer" is the dashboard's own view from the NAS,
    # which can differ from the recorder's, so it is shown but never blocks.
    if health.get('state') in ('inactive', 'refused'):
        return None, f"PrimeStreams is not working right now: {health.get('message', '')}", {}
    conflict = _primestreams_conflict(start_ts, stop_ts, exclude_rec_id)
    if conflict:
        return None, (f'PrimeStreams is already scheduled for overlapping "{conflict[0]}" '
                      f'and its account allows only that many streams at once.'), {}
    return _stream_url(channel_id, 'primestreams')


def _resolve_recording_source(channel_id, start_ts, stop_ts, exclude_rec_id='',
                              preferred_provider=None):
    """Resolve a recording source, honoring a source explicitly chosen in the UI."""
    if preferred_provider == 'primestreams':
        return _primestreams_source(channel_id, start_ts, stop_ts, exclude_rec_id)
    eaglecast_stream = _eaglecast_stream_for_channel(channel_id)
    eaglecast_exists = bool(eaglecast_stream)
    if eaglecast_exists:
        quarantined = _is_quarantined_eaglecast_stream(eaglecast_stream)
        conflict = _eaglecast_overlap(start_ts, stop_ts, exclude_rec_id)
        expiry, _source = _eaglecast_expiry()
        lapsed = bool(expiry and stop_ts and float(stop_ts) > expiry)    # the subscription ends before this airing does
        if not quarantined and not conflict and not lapsed:
            url, error, debug = _stream_url(channel_id, 'eaglecast')
            if not error:
                return url, None, debug
        # The single Eaglecast connection is occupied—or its provider mapping
        # has been quarantined after a verified wrong-program capture.
        # PrimeStreams becomes the safe fallback for this recording window.
        url, error, debug = _primestreams_source(channel_id, start_ts, stop_ts, exclude_rec_id)
        if not error:
            if lapsed:
                debug['fallback_reason'] = ('The Eaglecast subscription ends before this airing. '
                                            'Using PrimeStreams instead; quality may be lower.')
            elif quarantined:
                debug['fallback_reason'] = (
                    'Eaglecast stream mapping was quarantined after a verified '
                    'wrong-program capture. Using PrimeStreams instead; quality may be lower.'
                )
            else:
                conflict_title = conflict[0] if conflict else 'another recording'
                debug['fallback_reason'] = (
                    f'Eaglecast is already reserved for overlapping "{conflict_title}". '
                    'Using PrimeStreams instead; quality may be lower.'
                )
            return url, None, debug
        if lapsed:
            when = _local_dt(expiry).strftime('%b %-d')
            return None, (f'The Eaglecast subscription ends {when}, before this airing, '
                          'and PrimeStreams has no usable stream for this channel.'), {}
        if quarantined:
            return None, ('Eaglecast mapping is quarantined after a verified wrong-program '
                          'capture, and PrimeStreams has no usable stream for this channel.'), {}
        title = conflict[0] if conflict else 'another recording'
        if error and 'PrimeStreams is already scheduled' in str(error):
            return None, (f'Eaglecast is already scheduled for overlapping "{title}", '
                          f'and {error}'), {}
        return None, (f'Eaglecast is already scheduled for overlapping "{title}", '
                      'and PrimeStreams has no usable stream for this channel.'), {}
    return _primestreams_source(channel_id, start_ts, stop_ts, exclude_rec_id)

def _play_blocked_note(error):
    """Plain-words reason a live airing cannot be played or recorded right now."""
    error = str(error or '')
    if not error:
        return ''
    if error.startswith('PrimeStreams is already scheduled for overlapping'):
        parts = error.split('"')
        return f'PrimeStreams has one connection and it is busy with "{parts[1] if len(parts) >= 3 else "another recording"}"'
    if 'already scheduled for overlapping' in error:
        parts = error.split('"')
        title = parts[1] if len(parts) >= 3 else 'another recording'
        return f'Eaglecast has one connection and it is busy with "{title}"'
    if 'subscription ends' in error:
        return error.split(', and')[0]
    if 'quarantined' in error:
        return 'this Eaglecast feed is blocked after it delivered the wrong programme'
    if 'No stream_id found' in error:
        return 'no recording stream is mapped for this channel'
    return re.sub(r'https?://\S+', '<address>', error)[:160]

def _saved_stream_quality(channel_id):
    """Read a safe cached channel-quality record from guide.db."""
    try:
        conn = sqlite3.connect(_guide_db_path())
        conn.row_factory = sqlite3.Row
        row = conn.execute('''SELECT width,height,fps,video_codec,audio_codec,
                              audio_channels,bitrate,sampled_at
                              FROM channel_stream_quality WHERE channel_id=?''',
                           (channel_id,)).fetchone()
        conn.close()
        return dict(row) if row and row['height'] else None
    except Exception:
        return None

def _stream_scan_pause_reason():
    """Why channel sampling must wait, or ''.  Each probe opens a stream, and the provider accounts allow ONE, so a
    probe while a recording runs (or starts) made the recording see "1 of 1 connection open" or have its stream cut."""
    for provider in ('primestreams', 'eaglecast'):
        due = _recordings_due_on(provider, STREAM_SCAN_MARGIN_SECONDS)
        if due:
            return f'"{due[0][0]}" is recording or about to'
    if _relays_active():
        return 'someone is watching'
    if _filler_state.get('id') is not None:
        return 'a 24/7 capture is running'
    return ''


def _wait_for_quiet_connection(sleep=time.sleep, patience=STREAM_SCAN_PATIENCE_SECONDS, pause=30):
    """True once no recording, viewer or capture needs the connection; False if it stayed busy for ``patience``."""
    waited = 0
    while _stream_scan_pause_reason():
        if waited >= patience:
            return False
        sleep(pause)
        waited += pause
    return True


def _refresh_stream_quality_cache():
    """Sample recordable channels in the background after a guide refresh."""
    with _stream_quality_scan_lock:
        if _stream_quality_scan['running']:
            return
        if time.time() - float(_stream_quality_scan.get('last_done') or 0) < STREAM_SCAN_MIN_INTERVAL:
            return
        _stream_quality_scan.update({'running': True, 'completed': 0, 'total': 0})
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from recording_agent import probe_media
        cfg = load_config()
        guide_db = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
        movie_db = cfg.get('db_path', '/Volumes/EPG/Movies.db')
        channel_ids = list(get_ps_channel_ids(guide_db, movie_db))
        # Favorite channels are useful first; the rest follow in the same job.
        try:
            favorite_ids = {r['guide_channel'] for r in db_rows(
                'SELECT guide_channel FROM channels WHERE favorite=1 AND guide_channel IS NOT NULL')}
            channel_ids.sort(key=lambda cid: (cid not in favorite_ids, cid))
        except Exception:
            pass
        with _stream_quality_scan_lock:
            _stream_quality_scan['total'] = len(channel_ids)
        def sample(channel_id):
            if not _wait_for_quiet_connection():
                return channel_id, None
            url, error, _debug = _stream_url(channel_id)
            if error:
                return channel_id, None
            try:
                media = probe_media(url, ffprobe=cfg.get('ffprobe', 'ffprobe'), timeout=15)
                return channel_id, {
                    'width': media.get('width', 0), 'height': media.get('height', 0),
                    'fps': media.get('fps', 0), 'video_codec': (media.get('video_codec') or '').upper(),
                    'audio_codec': (media.get('audio_codec') or '').upper(),
                    'audio_channels': media.get('audio_channels', 0),
                    'bitrate': media.get('total_bitrate') or media.get('video_bitrate') or 0,
                }
            except Exception:
                return channel_id, None
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='epg-quality') as pool:   # one stream at a time
            futures = [pool.submit(sample, channel_id) for channel_id in channel_ids]
            for future in as_completed(futures):
                channel_id, quality = future.result()
                if quality and quality['height']:
                    try:
                        conn = sqlite3.connect(guide_db, timeout=30)
                        conn.execute('''INSERT INTO channel_stream_quality
                            (channel_id,width,height,fps,video_codec,audio_codec,audio_channels,bitrate,sampled_at,error)
                            VALUES (?,?,?,?,?,?,?,?,?,NULL)
                            ON CONFLICT(channel_id) DO UPDATE SET
                              width=excluded.width,height=excluded.height,fps=excluded.fps,
                              video_codec=excluded.video_codec,audio_codec=excluded.audio_codec,
                              audio_channels=excluded.audio_channels,bitrate=excluded.bitrate,
                              sampled_at=excluded.sampled_at,error=NULL''',
                            (channel_id, quality['width'], quality['height'], quality['fps'],
                             quality['video_codec'], quality['audio_codec'], quality['audio_channels'],
                             quality['bitrate'], time.time()))
                        conn.commit(); conn.close()
                    except Exception as exc:
                        print(f'[stream-quality] save error: {exc}')
                with _stream_quality_scan_lock:
                    _stream_quality_scan['completed'] += 1
        print(f'[stream-quality] refreshed {_stream_quality_scan["completed"]} channel(s)')
    except Exception as exc:
        print(f'[stream-quality] refresh error: {exc}')
    finally:
        with _stream_quality_scan_lock:
            _stream_quality_scan['running'] = False
            _stream_quality_scan['last_done'] = time.time()

def _safe_filename(title):
    return re.sub(r'[^\w\s-]', '', title).strip().replace(' ', '_')[:60]

def _run_recording(rec_id):
    with _rec_lock:
        rec = _recs.get(rec_id)
        if not rec:
            return
        cancel_event = _rec_cancel_events.setdefault(rec_id, threading.Event())
    cfg      = load_config()
    rec_dir  = cfg.get('rec_path', os.path.expanduser('~/Movies/Recordings'))
    plex_dir = cfg.get('plex_path', '/Volumes/Plex/Movies')
    os.makedirs(rec_dir, exist_ok=True)

    title    = rec['title']
    start_ts = rec['start_ts']
    stop_ts  = rec['stop_ts']
    ch_id    = rec['channel_id']

    # Wait until start time (with 5s buffer)
    wait = start_ts - time.time() - 5
    if wait > 0:
        with _rec_lock:
            _recs[rec_id]['status'] = f'scheduled ({int(wait//60)}m away)'
        _db_update_rec_status(rec_id, 'scheduled')
        if cancel_event.wait(wait):
            return

    if cancel_event.is_set():
        return

    # If stop_ts is already past (or less than 60s away), nothing useful to record
    if stop_ts - time.time() < 60:
        with _rec_lock:
            _recs[rec_id].update({'status': 'skipped_too_short',
                                  'log': ['Recording skipped — stop time already passed']})
        _db_update_rec_status(rec_id, 'skipped_too_short', 'Stop time already passed')
        return

    url, err, _dbg = _stream_url(ch_id, rec.get('stream_provider'))
    if err:
        with _rec_lock:
            _recs[rec_id].update({'status': 'error', 'log': [err]})
        _db_update_rec_status(rec_id, 'error', err)
        return

    # End 45 seconds after the scheduled guide stop.  This protects a slightly
    # late ending while keeping the amount of the following program minimal.
    duration = int(stop_ts - time.time()) + RECORDING_TAIL_SECONDS
    ts_file  = os.path.join(rec_dir, f'{_safe_filename(title)}_{int(start_ts)}.ts')
    mp4_file = ts_file.replace('.ts', '.mp4')

    with _rec_lock:
        _recs[rec_id].update({'status': 'recording', 'file': ts_file})
    _db_update_rec_status(rec_id, 'recording', file=ts_file)

    try:
        cmd = [
            'ffmpeg', '-y',
            '-i', url,
            '-t', str(duration),
            '-c', 'copy',
            ts_file
        ]
        proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True)
        with _rec_lock:
            _recs[rec_id]['pid'] = proc.pid
        for line in proc.stderr:
            with _rec_lock:
                _recs[rec_id].setdefault('log', []).append(line.strip())
                if len(_recs[rec_id]['log']) > 50:
                    _recs[rec_id]['log'] = _recs[rec_id]['log'][-30:]
        proc.wait()
        with _rec_lock:
            _recs[rec_id]['pid'] = None

        if cancel_event.is_set():
            _db_update_rec_status(rec_id, 'cancelled', 'Cancelled by user', file=ts_file)
            return

        if proc.returncode != 0:
            with _rec_lock:
                _recs[rec_id]['status'] = 'error'
            _db_update_rec_status(rec_id, 'error', 'ffmpeg non-zero exit')
            return

        with _rec_lock:
            _recs[rec_id]['status'] = 'converting'

        # Convert .ts → .mp4
        conv_cmd = [
            'ffmpeg', '-y', '-i', ts_file,
            '-c:v', 'copy', '-c:a', 'aac',
            mp4_file
        ]
        conv = subprocess.run(conv_cmd, capture_output=True, text=True)
        if conv.returncode == 0:
            os.remove(ts_file)
            with _rec_lock:
                _recs[rec_id].update({'status': 'copying', 'file': mp4_file})
            # Look up proper title + year via OMDB
            plex_title = title
            year = ''
            try:
                omdb_key = cfg.get('omdb_key', '')
                if omdb_key:
                    import urllib.request as _ur, urllib.parse as _up
                    q = _up.quote(title)
                    r = _ur.urlopen(f'http://www.omdbapi.com/?apikey={omdb_key}&t={q}&type=movie', timeout=8)
                    od = json.loads(r.read())
                    if (od.get('Response') == 'True' and
                            _metadata_title_matches(title, od.get('Title'))):
                        plex_title = od.get('Title', title)
                        year = od.get('Year', '')[:4]
            except Exception:
                pass
            folder_name = f'{plex_title} ({year})' if year else plex_title
            safe_folder = re.sub(r'[<>:"/\\|?*]', '', folder_name)
            # Copy to Plex with folder structure
            if os.path.isdir(plex_dir):
                import shutil
                movie_folder = os.path.join(plex_dir, safe_folder)
                os.makedirs(movie_folder, exist_ok=True)
                safe_title_only = re.sub(r'[<>:"/\\|?*]', '', plex_title)
                dest = os.path.join(movie_folder, f'{safe_title_only}.mp4')
                shutil.copy2(mp4_file, dest)
            with _rec_lock:
                _recs[rec_id].update({'status': 'done', 'file': mp4_file, 'plex_title': folder_name})
            _db_update_rec_status(rec_id, 'done', file=mp4_file)
        else:
            with _rec_lock:
                _recs[rec_id].update({'status': 'done_ts', 'file': ts_file})  # keep .ts if convert failed
            _db_update_rec_status(rec_id, 'done_ts', 'Convert failed — kept .ts', file=ts_file)

    except Exception as e:
        with _rec_lock:
            _recs[rec_id].update({'status': 'error', 'error': str(e)})
        _db_update_rec_status(rec_id, 'error', str(e))

# ── Routes ────────────────────────────────────────────────────────────────────

@app.route('/epg-web', strict_slashes=False)
def index():
    from flask import make_response
    resp = make_response(render_template_string(HTML, VERSION=VERSION))
    resp.headers['Cache-Control'] = 'no-store'
    return resp

@app.route('/epg-web/api/status')
def api_status():
    progs = _epg['programmes']
    extra = {}
    if progs:
        from zoneinfo import ZoneInfo
        cfg = load_config()
        ltz = ZoneInfo(cfg.get('timezone','America/New_York'))
        first = datetime.fromtimestamp(progs[0]['start_ts'], tz=ltz).strftime('%Y-%m-%d %H:%M')
        last  = datetime.fromtimestamp(progs[-1]['start_ts'], tz=ltz).strftime('%Y-%m-%d %H:%M')
        extra = {'range_first': first, 'range_last': last}
    return jsonify({'ok': True, 'time': datetime.now().strftime('%I:%M:%S %p'),
                    'loaded': _epg['loaded'], 'programmes': len(progs),
                    'starting': _startup_status['loading'],
                    'background_loading': _startup_status['background_loading'],
                    'guide_phase': _startup_status['phase'],
                    'guide_completed': _startup_status['completed'],
                    'guide_total': _startup_status['total'], **extra})

@app.route('/epg-web/api/disk')
def api_disk():
    cfg = load_config()
    # Built-in paths from config
    checks = [
        *([('NAS \u2013 recordings folder', cfg['rec_path'])] if 'rec_path' in cfg else []),
        ('NAS – Plex',       cfg.get('plex_path', '/Volumes/Plex/Movies')),
        ('NAS – EPG',        cfg.get('guide_path','/Volumes/EPG/guide/guide.xml')),
    ]
    # Add any custom monitored paths
    for cp in cfg.get('disk_custom_paths', []):
        checks.append((cp.get('label','Custom'), cp.get('path','')))
    warn_yellow = int(cfg.get('disk_warn_yellow', 75))
    warn_red    = int(cfg.get('disk_warn_red',    90))
    results = []
    seen = set()
    for label, path in checks:
        if not path:
            continue
        # For NAS paths (/Volumes/X/...) stop walking at /Volumes to avoid
        # falling back to the Mac's root drive when the NAS isn't mounted.
        # For local paths, walk all the way up normally.
        is_nas = path.startswith('/Volumes/')
        stop_at = {'/Volumes'} if is_nas else set()
        p = path
        while p and p not in ('/',) and p not in stop_at and not os.path.exists(p):
            p = os.path.dirname(p)
        if not p or p == '/' or p in stop_at or not os.path.exists(p):
            results.append({'label': label, 'error': 'Not mounted'})
            continue
        try:
            usage = shutil.disk_usage(p)
            df = subprocess.run(['df', p], capture_output=True, text=True)
            lines = df.stdout.strip().splitlines()
            fields = lines[-1].split() if len(lines) >= 2 else []
            mount = fields[-1] if fields else p
            if mount in seen:
                for r in results:
                    if r.get('mount') == mount:
                        r['label'] += f' / {label}'
                continue
            seen.add(mount)
            # macOS `statvfs` / shutil.disk_usage can return contradictory
            # quota values for SMB shares (for example more free space than
            # the reported volume size).  `df -k` is the server's own
            # capacity report, so prefer it whenever its normal columns exist.
            if len(fields) >= 5 and all(part.isdigit() for part in fields[1:4]):
                total = int(fields[1]) * 1024
                used = int(fields[2]) * 1024
                free = int(fields[3]) * 1024
            else:
                total, used, free = usage.total, usage.used, usage.free
            pct = round(used / total * 100, 1) if total else 0
            results.append({
                'label': label, 'mount': mount,
                'total': total, 'used': used, 'free': free,
                'pct': pct,
            })
        except Exception as e:
            results.append({'label': label, 'error': str(e)})
    # Every other volume of the NAS itself (QNAP names them /share/CACHEDEV1_DATA, CACHEDEV2_DATA ...): the settings name only
    # the ones holding the guide, recordings and Plex, so a volume nothing is configured on would never show.
    known = {r.get('mount') for r in results if r.get('mount')}
    for volume in sorted(glob.glob('/share/CACHEDEV*_DATA')):
        if volume in known or not os.path.isdir(volume):
            continue
        try:
            usage = shutil.disk_usage(volume)
        except OSError:
            continue
        if not usage.total:
            continue
        used = usage.total - usage.free
        results.append({'label': 'NAS volume ' + os.path.basename(volume).replace('_DATA', ''), 'mount': volume,
                        'total': usage.total, 'used': used, 'free': usage.free,
                        'pct': round(used / usage.total * 100, 1)})
    # The Mac mini's own disks: the dashboard runs on the QNAP and cannot read them, so the recorder reports them.
    seen_disks = dict(_agent_seen)
    fresh = seen_disks.get('disks') and time.time() - float(seen_disks.get('disks_at') or 0) <= RECORDER_STALE_SECONDS * 5
    if fresh:
        for disk in seen_disks['disks']:
            used = disk['total'] - disk['free']
            results.append({'label': disk['label'], 'mount': 'reported by the recorder', 'total': disk['total'],
                            'used': used, 'free': disk['free'], 'pct': round(used / disk['total'] * 100, 1)})
    else:
        results.append({'label': 'Mac mini disks', 'error': 'the recorder has not reported its disks (is it connected?)'})
    return jsonify({'ok': True, 'disks': results,
                    'warn_yellow': warn_yellow, 'warn_red': warn_red})

@app.route('/epg-web/api/config', methods=['GET'])
def api_get_config():
    cfg = load_config()
    secret_keys = ('sd_pass', 'epg_pass', 'omdb_key', 'tmdb_key',
                   'recording_agent_token')
    safe = {key: value for key, value in cfg.items() if key not in secret_keys}
    safe['secrets_configured'] = {
        key: bool(cfg.get(key)) for key in secret_keys
    }
    return jsonify(safe)

@app.route('/epg-web/api/config', methods=['POST'])
def api_post_config():
    # Partial updates preserve credentials and settings not represented by the UI.
    cfg = load_config()
    updates = request.json or {}
    updates.pop('secrets_configured', None)
    cfg.update(updates)
    save_config(cfg)
    return jsonify({'ok': True})

@app.route('/epg-web/api/fetch-sd', methods=['POST'])
def api_fetch_sd():
    """Pull fresh guide data from Schedules Direct (runs in background thread)."""
    cfg     = load_config()
    sd_user = cfg.get('sd_user','')
    sd_pass = cfg.get('sd_pass','')
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    tz_str  = cfg.get('timezone','America/New_York')
    # SD retains roughly three weeks of listings.  Keep that full useful
    # window so recurring rules can see more than the short provider feed.
    days    = int(request.json.get('days', 21) if request.json else 21)
    if not sd_user or not sd_pass:
        return jsonify({'error': 'SD credentials not configured'}), 400
    if _sd_status['running']:
        # A second fetch would fight the first for the database write lock.
        return jsonify({'ok': True, 'message': 'A Schedules Direct fetch is already running'})
    _sd_status['running'] = True
    _sd_status['log']     = []
    _sd_status['result']  = None
    _sd_status['error']   = None
    _sd_status['load']    = None
    def _run():
        try:
            from sd_guide import fetch_sd_guide
            def log(msg):
                print(f'[SD] {msg}')
                _sd_status['log'].append(msg)
            result = fetch_sd_guide(sd_user, sd_pass, db_path, days=days, log=log)
            # These two steps take minutes.  Say so, so the progress bar has something true to show.
            log('Loading the guide into memory…')
            def loading(label, done, total):
                _sd_status['load'] = {'label': label, 'done': int(done or 0), 'total': int(total or 0)}
            count = load_epg_from_db(db_path, tz_str, progress=loading)
            _sd_status['load'] = None
            log('Checking recurring recordings…')
            _schedule_active_series(db_path)
            _sd_status['result'] = {**result, 'total_loaded': count}
        except Exception as e:
            _sd_status['error'] = str(e)
        finally:
            _sd_status['load'] = None
            _sd_status['running'] = False
    threading.Thread(target=_run, daemon=True).start()
    return jsonify({'ok': True, 'message': f'Fetching {days} days from Schedules Direct…'})

@app.route('/epg-web/api/fetch-sd/status')
def api_fetch_sd_status():
    return jsonify(_sd_status)

_sd_status = {'running': False, 'log': [], 'result': None, 'error': None, 'load': None}

@app.route('/epg-web/api/load-guide', methods=['POST'])
def api_load_guide():
    cfg      = load_config()
    xml_path = cfg.get('guide_path', '/Volumes/EPG/guide/guide.xml')
    db_path  = cfg.get('guide_db_path', '/Volumes/EPG/guide/guide.db')
    tz_str   = cfg.get('timezone', 'America/New_York')
    if not os.path.exists(xml_path):
        return jsonify({'error': f'Not found: {xml_path}'}), 400
    try:
        new_rows = import_xml_to_guide_db(xml_path, db_path)
        count    = load_epg_from_db(db_path, tz_str)
        _ps_channel_cache['loaded_at'] = 0
        _schedule_active_series(db_path)
        threading.Thread(target=_auto_schedule_movie_upgrades,
                         name='epg-auto-upgrades', daemon=True).start()
        threading.Thread(target=_auto_schedule_abandoned_transfer_wanted,
                         name='epg-abandoned-transfer-retries', daemon=True).start()
        _start_auto_wanted_pass()
        return jsonify({'ok': True, 'count': count, 'new_rows': new_rows, 'loaded': _epg['loaded']})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/epg-web/api/refresh-guide', methods=['POST'])
def api_refresh_downloaded_guide():
    """Reimport the locally downloaded daily XML without contacting PrimeStreams."""
    cfg = load_config()
    xml_path = os.path.join(BASE_DIR, 'guide_fetched.xml')
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    tz_str = cfg.get('timezone', 'America/New_York')
    if not os.path.exists(xml_path):
        return jsonify({'error': 'No downloaded guide yet. The 3:00 AM guide download has not run.'}), 400
    try:
        new_rows = import_xml_to_guide_db(xml_path, db_path)
        count = load_epg_from_db(db_path, tz_str)
        _ps_channel_cache['loaded_at'] = 0
        _schedule_active_series(db_path)
        threading.Thread(target=_auto_schedule_movie_upgrades,
                         name='epg-auto-upgrades', daemon=True).start()
        threading.Thread(target=_auto_schedule_abandoned_transfer_wanted,
                         name='epg-abandoned-transfer-retries', daemon=True).start()
        _start_auto_wanted_pass()
        return jsonify({'ok': True, 'count': count, 'new_rows': new_rows,
                        'source': 'saved XML'})
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500

@app.route('/epg-web/api/fetch-guide', methods=['POST'])
def api_fetch_guide():
    """Daily job: download fresh XMLTV from PrimeStreams, then reimport it."""
    from urllib import request as urlreq
    cfg      = load_config()
    epg_url  = cfg.get('epg_url',  'http://primestreams.tv:826/').rstrip('/')
    epg_user = cfg.get('epg_user', '')
    epg_pass = cfg.get('epg_pass', '')
    xml_path = cfg.get('guide_path', '/Volumes/EPG/guide/guide.xml')
    db_path  = cfg.get('guide_db_path', '/Volumes/EPG/guide/guide.db')
    tz_str   = cfg.get('timezone', 'America/New_York')
    if not epg_user or not epg_pass:
        return jsonify({'error': 'epg_user / epg_pass not configured'}), 400
    # Save locally (NAS mount may be read-only); use local guide dir
    local_xml = os.path.join(BASE_DIR, 'guide_fetched.xml')
    xmltv_url = f'{epg_url}/xmltv.php?username={epg_user}&password={epg_pass}'
    try:
        # PrimeStreams occasionally answers a valid request with an empty
        # XMLTV shell.  Retry that transient provider hiccup before showing an
        # error or touching the last good local guide.
        data = b''
        starts = []
        last_fetch_error = None
        for attempt in range(1, 4):
            try:
                print(f'[fetch-guide] Downloading provider guide (attempt {attempt}/3)')
                req = urlreq.Request(xmltv_url, headers={'User-Agent': 'TiViMate/4.7.0 (Amazon AFTS; Android 9)'})
                with urlreq.urlopen(req, timeout=60) as resp:
                    candidate = resp.read()
                candidate_starts = re.findall(br'<programme\b[^>]*\bstart="(\d{14})', candidate)
                if candidate_starts:
                    data, starts = candidate, candidate_starts
                    break
                last_fetch_error = 'Provider guide contains no programme listings'
            except Exception as exc:
                last_fetch_error = str(exc)
            if attempt < 3:
                time.sleep(attempt * 2)
        if not starts:
            raise RuntimeError(last_fetch_error or 'Provider guide contains no programme listings')
        # A provider can return a syntactically valid XML file that is already
        # a day old.  Do not replace the last usable local copy with it; use
        # the provider's live per-channel EPG below instead.
        newest_stamp = max(starts).decode('ascii')
        from zoneinfo import ZoneInfo
        newest_local = datetime.strptime(newest_stamp, '%Y%m%d%H%M%S').replace(
            tzinfo=ZoneInfo(tz_str))
        guide_age = datetime.now(ZoneInfo(tz_str)) - newest_local
        xml_stale = guide_age > timedelta(hours=6)
        new_rows = 0
        if xml_stale:
            print('[fetch-guide] Bulk XML is stale; using live per-channel EPG for favourites')
        else:
            print(f'[fetch-guide] Got {len(data):,} bytes, saving to {local_xml}')
            with open(local_xml, 'wb') as f:
                f.write(data)
            xml_path = local_xml  # import from local copy
            new_rows = import_xml_to_guide_db(xml_path, db_path)
        live_epg = refresh_provider_live_epg(db_path)
        # A full guide contains millions of listings.  Do not make the
        # Refresh Guide button wait for all of them to be re-read before the
        # on-screen grid can return.  Load the current 12-hour window now,
        # then finish the catalog in the same background manner as startup.
        initial_start = datetime.now(timezone.utc).replace(
            minute=0, second=0, microsecond=0)
        count = load_epg_from_db(
            db_path, tz_str, window_start=initial_start, window_hours=12
        )
        _startup_status.update({
            'loading': False, 'background_loading': True,
            'phase': 'Starting complete guide load', 'completed': 0, 'total': 0,
        })

        def _load_complete_guide_after_refresh():
            def progress(phase, completed, total):
                _startup_status.update({
                    'phase': phase, 'completed': completed, 'total': total,
                })
            try:
                total = load_epg_from_db(db_path, tz_str, progress=progress)
                _schedule_active_series(db_path)
                print(f'[fetch-guide] Complete guide ready — {total} programmes loaded')
            except Exception as exc:
                print(f'[fetch-guide] complete guide load failed: {exc}')
            finally:
                _startup_status.update({
                    'background_loading': False, 'phase': '',
                    'completed': 0, 'total': 0,
                })
        threading.Thread(target=_load_complete_guide_after_refresh,
                         name='epg-complete-guide-refresh', daemon=True).start()
        _ps_channel_cache['loaded_at'] = 0
        _schedule_active_series(db_path)
        # Auto-upgrades use the already-saved stream-quality samples, so this
        # stays off the guide-fetch request and never delays the UI.
        threading.Thread(target=_auto_schedule_movie_upgrades,
                         name='epg-auto-upgrades', daemon=True).start()
        threading.Thread(target=_auto_schedule_abandoned_transfer_wanted,
                         name='epg-abandoned-transfer-retries', daemon=True).start()
        _start_auto_wanted_pass()
        threading.Thread(target=_refresh_stream_quality_cache,
                         name='epg-stream-quality', daemon=True).start()
        print(f'[fetch-guide] Visible guide ready: {count} programmes, {new_rows} XML rows, '
              f"{live_epg.get('updated', 0)} live rows")
        return jsonify({'ok': True, 'bytes': len(data), 'count': count, 'new_rows': new_rows,
                        'provider_xml_stale': xml_stale,
                        'provider_xml_newest': newest_local.isoformat(),
                        'live_epg': live_epg})
    except Exception as e:
        print(f'[fetch-guide] Error: {e}')
        return jsonify({'error': str(e)}), 500

def _local_dt(ts):
    """A timestamp as a datetime in the dashboard's own timezone (not the server machine's)."""
    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo(load_config().get('timezone', 'America/New_York'))
    except Exception:
        tz = ZoneInfo('America/New_York')
    return datetime.fromtimestamp(ts, tz)


def _expiry_text(expiry):
    return _local_dt(expiry).strftime('%Y-%m-%d') if expiry else ''


@app.route('/epg-web/api/eaglecast', methods=['GET', 'POST'])
def api_eaglecast_switch():
    """Read or set the Eaglecast switch and its subscription end date.

    POST {"enabled": false} switches it off; {"expires": "2026-11-22"} records when the subscription ends
    ("" clears it).  The dashboard then stops choosing Eaglecast for airings that run past that date and moves
    later bookings to PrimeStreams where it carries the channel.  Renew and send the new date (or let the
    provider account report it) and everything resumes.
    """
    if request.method == 'POST':
        body = request.json or {}
        cfg = load_config()
        if 'enabled' in body:
            if not isinstance(body['enabled'], bool):
                return jsonify({'error': 'send {"enabled": true} or {"enabled": false}'}), 400
            cfg['eaglecast_enabled'] = body['enabled']
        if 'expires' in body:
            text = str(body['expires'] or '').strip()
            if text:
                try:
                    datetime.strptime(text, '%Y-%m-%d')
                except ValueError:
                    return jsonify({'error': 'send the date as YYYY-MM-DD, for example 2026-11-22'}), 400
            cfg['eaglecast_expires'] = text
        save_config(cfg)
    expiry, source = _eaglecast_expiry()
    return jsonify({'enabled': _eaglecast_enabled(), 'expires': _expiry_text(expiry), 'expiry_from': source,
                    'days_left': round((expiry - time.time()) / 86400, 1) if expiry else None})


PRIMESTREAMS_HEALTH_SECONDS = 300
_ps_health = {'at': 0.0, 'result': None}
_ps_health_lock = threading.Lock()


def _check_primestreams():
    """Ask the PrimeStreams panel whether the saved login works: {state, message, status}.

    ``state`` is ok, inactive (the panel knows the login but the account is not active), refused (the panel did
    not accept the login), unreachable (no answer) or not_set_up (no address or login saved).  Neither the
    address nor the login ever appears in the result.
    """
    from urllib import request as urlreq
    cfg = load_config()
    base = str(cfg.get('epg_url', '') or '').rstrip('/')
    user, passwd = cfg.get('epg_user', ''), cfg.get('epg_pass', '')
    if not (base and user and passwd):
        return {'state': 'not_set_up', 'status': '', 'message': 'No PrimeStreams address or login is saved.'}
    try:
        from urllib.parse import quote
        url = f"{base}/player_api.php?username={quote(str(user), safe='')}&password={quote(str(passwd), safe='')}"
        with urlreq.urlopen(url, timeout=10) as reply:
            data = json.loads(reply.read())
    except Exception as exc:
        if getattr(exc, 'code', None) in (401, 403):
            # The panel answered and said no: a login it does not accept, not a missing server.
            return {'state': 'refused', 'status': '', 'detail': f'HTTP {exc.code}',
                    'message': 'PrimeStreams did not accept the saved login. Check the address, username and password.'}
        # Only the kind of failure, never its text (the text can contain the address).
        reason = getattr(exc, 'reason', None)
        kind = type(exc).__name__ + (f' / {type(reason).__name__}' if reason is not None else '')
        code = getattr(exc, 'code', None)
        return {'state': 'unreachable', 'status': '', 'detail': kind + (f' / HTTP {code}' if code else ''),
                'message': 'PrimeStreams did not answer this dashboard (the server may be down, the address changed, '
                           'or the NAS cannot reach it).'}
    info = data.get('user_info') if isinstance(data, dict) else None
    if not isinstance(info, dict) or str(info.get('auth', '')) != '1':
        return {'state': 'refused', 'status': '',
                'message': 'PrimeStreams did not accept the saved login. Check the address, username and password.'}
    status = str(info.get('status', '') or '')
    if status and status.lower() != 'active':
        return {'state': 'inactive', 'status': status,
                'message': 'PrimeStreams knows the login but the account is not active, so it will refuse streams.'}
    result = {'state': 'ok', 'status': status, 'message': 'PrimeStreams is working.'}
    try:
        result['max_connections'] = int(info.get('max_connections'))
    except (TypeError, ValueError):
        pass
    return result


def _primestreams_max_connections():
    """How many connections the PrimeStreams account allows (from the last check); 1 when it is not known."""
    try:
        value = int(_primestreams_health().get('max_connections') or 1)
    except Exception:
        value = 1
    return max(1, value)


def _primestreams_health(max_age=PRIMESTREAMS_HEALTH_SECONDS):
    """The last PrimeStreams check, repeated if it is older than ``max_age`` seconds."""
    with _ps_health_lock:
        if _ps_health['result'] is None or time.time() - _ps_health['at'] > max_age:
            _ps_health['result'] = _check_primestreams()
            _ps_health['at'] = time.time()
        return dict(_ps_health['result'], checked_at=_ps_health['at'])


@app.route('/epg-web/api/primestreams', methods=['GET', 'POST'])
def api_primestreams_switch():
    """Read or set the PrimeStreams switch, with a health check of the account.

    POST {"enabled": false} stops the dashboard choosing PrimeStreams.  GET ?fresh=1 repeats the check now
    instead of using the answer from the last five minutes.
    """
    if request.method == 'POST':
        body = request.json or {}
        if not isinstance(body.get('enabled'), bool):
            return jsonify({'error': 'send {"enabled": true} or {"enabled": false}'}), 400
        cfg = load_config()
        cfg['primestreams_enabled'] = body['enabled']
        save_config(cfg)
    fresh = request.method == 'GET' and request.args.get('fresh') == '1'
    return jsonify({'enabled': _primestreams_enabled(), 'health': _primestreams_health(0 if fresh else PRIMESTREAMS_HEALTH_SECONDS)})


def _move_primestreams_bookings(apply_it):
    """Move queued PrimeStreams bookings to Eaglecast where it carries the channel.

    Eaglecast allows one connection at a time, so bookings that overlap each other (or an Eaglecast booking
    already queued) cannot all move: the earlier one moves and the rest are listed in ``cannot_move`` with a reason.
    Nothing is moved unless ``apply_it``; anything that cannot move is left exactly as it is.
    """
    now = time.time()
    if not _eaglecast_enabled():
        return {'error': 'Eaglecast is switched off or has run out, so nothing can move to it.'}
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        rows = conn.execute(
            "SELECT rec_id, title, channel, channel_id, start_ts, stop_ts FROM recordings "
            "WHERE status IN ('queued','scheduled') AND COALESCE(stream_provider,'primestreams')='primestreams' "
            "AND start_ts>? ORDER BY start_ts", (now + AUTO_WANTED_REPLACE_MIN_LEAD_SECONDS,)).fetchall()
        conn.close()
    except sqlite3.Error as exc:
        return {'error': str(exc)}
    expiry, _source = _eaglecast_expiry()
    movable, stuck, taken = [], [], []
    for rec_id, title, channel, channel_id, start_ts, stop_ts in rows:
        entry = {'id': rec_id, 'title': title, 'channel': channel, 'start_ts': start_ts}
        stream = _eaglecast_stream_for_channel(channel_id)
        if not stream or _is_quarantined_eaglecast_stream(stream):
            entry['why'] = 'Eaglecast does not carry this channel'
            stuck.append(entry)
        elif expiry and stop_ts and float(stop_ts) > expiry:
            entry['why'] = 'runs past the Eaglecast end date'
            stuck.append(entry)
        elif _eaglecast_overlap(start_ts, stop_ts, rec_id) or any(
                float(start_ts) < b and float(stop_ts) > a for a, b in taken):
            entry['why'] = 'Eaglecast is busy with another recording at that time'
            stuck.append(entry)
        else:
            entry['stream_id'], entry['stream_extension'] = str(stream[0]), str(stream[2] or 'ts')
            movable.append(entry)
            taken.append((float(start_ts), float(stop_ts)))
    moved = 0
    if apply_it and movable:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.execute('PRAGMA busy_timeout=10000')
        for entry in movable:
            conn.execute("UPDATE recordings SET stream_provider='eaglecast', stream_id=?, stream_extension=? "
                         "WHERE rec_id=? AND status IN ('queued','scheduled')",
                         (entry['stream_id'], entry['stream_extension'], entry['id']))
            moved += 1
        conn.commit()
        conn.close()
        with _rec_lock:
            for entry in movable:
                rec = _recs.get(entry['id'])
                if rec:
                    rec.update({'stream_provider': 'eaglecast', 'stream_id': entry['stream_id'],
                                'stream_extension': entry['stream_extension']})
    keep = ('id', 'title', 'channel', 'start_ts', 'why')
    strip = lambda items: [{k: v for k, v in e.items() if k in keep} for e in items]
    return {'applied': bool(apply_it), 'moved': moved, 'can_move': strip(movable), 'cannot_move': strip(stuck)}


SLOT_PROVIDERS = ('eaglecast', 'primestreams')
SLOT_RUNNING = ('agent_claimed', 'preflight', 'waiting', 'recording')


def _is_film_booking(row):
    """A film (not an episode of a show): no season or episode number and not part of a series."""
    return not (row.get('is_series') or row.get('season_num') or row.get('episode_num'))


def _slot_source(provider, channel_id, stop_ts, expiry):
    """(stream_id, extension) when ``provider`` can carry this channel for this window, else None."""
    if provider == 'eaglecast':
        stream = _eaglecast_stream_for_channel(channel_id)
        if not stream or _is_quarantined_eaglecast_stream(stream):
            return None
        if expiry and stop_ts and float(stop_ts) > expiry:
            return None
        return str(stream[0]), str(stream[2] or 'ts')
    url, error, debug = _stream_url(channel_id, 'primestreams')
    if error or not url:
        return None
    return str((debug or {}).get('stream_id') or ''), str((debug or {}).get('stream_extension') or 'ts')


def _rebalance_slots(apply_it):
    """Give the scarce streaming connections to films first.

    Eaglecast carries one recording at a time, and PrimeStreams as many as its account allows (one).  Queued
    bookings are placed highest priority first (a film before an episode, then earlier first), each on Eaglecast
    if it can carry the channel and a connection is free, otherwise on PrimeStreams.  A booking that now sits on
    the other provider is switched.  An episode that cannot be placed because a film holds the connection it
    needed is not recorded (it is marked failed with that reason, so Recording Health offers a re-record); every
    other booking that cannot be placed is left exactly as it is and listed.  Nothing changes unless ``apply_it``.
    Bookings already recording, or about to start, are never touched.
    """
    now = time.time()
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT rec_id,title,channel,channel_id,start_ts,stop_ts,status,stream_provider,stream_id,"
            "stream_extension,season_num,episode_num,is_series FROM recordings "
            "WHERE stop_ts>? AND status IN ('queued','scheduled','agent_claimed','preflight','waiting','recording')",
            (now,)).fetchall()]
    except sqlite3.Error as exc:
        return {'error': str(exc)}
    expiry, _src = _eaglecast_expiry()
    health_state = _primestreams_health().get('state')
    available = {'eaglecast': _eaglecast_enabled(),
                 'primestreams': _primestreams_enabled() and health_state not in ('inactive', 'refused')}
    capacity = {'eaglecast': 1, 'primestreams': _primestreams_max_connections()}
    placed = {p: [] for p in SLOT_PROVIDERS}
    movable = []
    for row in rows:
        provider = row['stream_provider'] or 'primestreams'
        fixed = row['status'] in SLOT_RUNNING or float(row['start_ts']) <= now + AUTO_WANTED_REPLACE_MIN_LEAD_SECONDS
        if fixed and provider in placed:
            placed[provider].append((float(row['start_ts']), float(row['stop_ts']), row))
        elif not fixed:
            movable.append(row)

    def busy(provider, row):
        return sum(1 for a, b, _r in placed[provider]
                   if a < float(row['stop_ts']) and b > float(row['start_ts'])) >= capacity[provider]

    def blocked_by_film(row):
        """True when every provider that could carry this booking is held, in its window, by a film."""
        carriers = [p for p in SLOT_PROVIDERS
                    if available[p] and _slot_source(p, row['channel_id'], row['stop_ts'], expiry)]
        return bool(carriers) and all(
            any(a < float(row['stop_ts']) and b > float(row['start_ts']) and _is_film_booking(r)
                for a, b, r in placed[p]) for p in carriers)

    moves, bumps, unplaced = [], [], []
    for row in sorted(movable, key=lambda r: (0 if _is_film_booking(r) else 1, float(r['start_ts']))):
        chosen = None
        current = row['stream_provider'] or 'primestreams'
        # A film tries Eaglecast first; an episode stays where it is unless that connection is needed.
        order = SLOT_PROVIDERS if _is_film_booking(row) else (current,) + tuple(p for p in SLOT_PROVIDERS if p != current)
        for provider in order:
            if provider not in placed or not available[provider] or busy(provider, row):
                continue
            source = _slot_source(provider, row['channel_id'], row['stop_ts'], expiry)
            if source and source[0]:
                chosen = (provider, source)
                break
        entry = {'id': row['rec_id'], 'title': row['title'], 'channel': row['channel'], 'start_ts': row['start_ts']}
        if chosen:
            provider, (stream_id, extension) = chosen
            placed[provider].append((float(row['start_ts']), float(row['stop_ts']), row))
            if provider != (row['stream_provider'] or 'primestreams'):
                moves.append(dict(entry, to=provider, stream_id=stream_id, stream_extension=extension))
        else:
            # Keep it where it is, so later (lower priority) bookings see its connection as taken.
            provider = row['stream_provider'] or 'primestreams'
            if provider in placed:
                placed[provider].append((float(row['start_ts']), float(row['stop_ts']), row))
            if not _is_film_booking(row) and blocked_by_film(row):
                bumps.append(entry)
            else:
                unplaced.append(entry)
    if apply_it and (moves or bumps):
        for entry in moves:
            conn.execute("UPDATE recordings SET stream_provider=?, stream_id=?, stream_extension=? WHERE rec_id=? "
                         "AND status IN ('queued','scheduled')",
                         (entry['to'], entry['stream_id'], entry['stream_extension'], entry['id']))
        reason = 'Not recorded: a film needed the only free streaming connection at this time'
        for entry in bumps:
            conn.execute("UPDATE recordings SET status='failed', failure_reason=? WHERE rec_id=? "
                         "AND status IN ('queued','scheduled')", (reason, entry['id']))
        conn.commit()
        with _rec_lock:
            for entry in moves:
                rec = _recs.get(entry['id'])
                if rec:
                    rec.update({'stream_provider': entry['to'], 'stream_id': entry['stream_id'],
                                'stream_extension': entry['stream_extension']})
            for entry in bumps:
                rec = _recs.get(entry['id'])
                if rec:
                    rec.update({'status': 'failed', 'failure_reason': reason})
    conn.close()
    keep = ('id', 'title', 'channel', 'start_ts', 'to')
    strip = lambda items: [{k: v for k, v in e.items() if k in keep} for e in items]
    return {'applied': bool(apply_it), 'moves': strip(moves), 'not_recorded': strip(bumps), 'left_alone': strip(unplaced)}


@app.route('/epg-web/api/recording-slots/rebalance', methods=['POST'])
def api_rebalance_slots():
    """Report, or with {"apply": true} perform, the film-first placement of queued bookings."""
    result = _rebalance_slots((request.json or {}).get('apply') is True)
    return jsonify(result), (400 if 'error' in result else 200)


def _refresh_queued_stream_ids(apply_it):
    """Give queued PrimeStreams bookings the CURRENT stream number for their channel.

    A booking saves its stream number when it is made.  When the provider renumbers its channels (a new panel),
    the saved number would record the wrong channel, so each queued booking is looked up again.  A booking whose
    channel cannot be found any more is listed in ``unresolved`` and left exactly as it is.  Nothing changes unless
    ``apply_it``.
    """
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        rows = conn.execute(
            "SELECT rec_id, title, channel, channel_id, stream_id, stream_extension FROM recordings "
            "WHERE status IN ('queued','scheduled') AND COALESCE(stream_provider,'primestreams')='primestreams' "
            "AND stop_ts>?", (time.time(),)).fetchall()
    except sqlite3.Error as exc:
        return {'error': str(exc)}
    changes, unresolved = [], []
    for rec_id, title, channel, channel_id, old_id, old_ext in rows:
        url, error, debug = _stream_url(channel_id, 'primestreams')
        new_id = str((debug or {}).get('stream_id') or '')
        entry = {'id': rec_id, 'title': title, 'channel': channel}
        if error or not new_id:
            unresolved.append(entry)
        elif new_id != str(old_id or ''):
            entry['stream_id'] = new_id
            entry['stream_extension'] = str((debug or {}).get('stream_extension') or old_ext or 'ts')
            changes.append(entry)
    if apply_it and changes:
        for entry in changes:
            conn.execute("UPDATE recordings SET stream_id=?, stream_extension=? WHERE rec_id=? "
                         "AND status IN ('queued','scheduled')",
                         (entry['stream_id'], entry['stream_extension'], entry['id']))
        conn.commit()
        with _rec_lock:
            for entry in changes:
                rec = _recs.get(entry['id'])
                if rec:
                    rec.update({'stream_id': entry['stream_id'], 'stream_extension': entry['stream_extension']})
    conn.close()
    keep = ('id', 'title', 'channel')
    strip = lambda items: [{k: v for k, v in e.items() if k in keep} for e in items]
    return {'applied': bool(apply_it), 'changed': len(changes) if apply_it else 0,
            'would_change': strip(changes), 'unresolved': strip(unresolved)}


@app.route('/epg-web/api/primestreams/refresh-booking-streams', methods=['POST'])
def api_primestreams_refresh_booking_streams():
    """Report, or with {"apply": true} perform, the refresh of queued bookings' saved stream numbers."""
    result = _refresh_queued_stream_ids((request.json or {}).get('apply') is True)
    return jsonify(result), (400 if 'error' in result else 200)


# ── Automatic 24/7 capture ───────────────────────────────────────────────────
# When the PrimeStreams connection is idle (nothing booked soon, nobody watching) the recorder captures a 24/7
# channel the owner chose, then cuts it into episodes, identifies them and files the confident ones in Plex.
# A capture is the lowest priority of all: the dashboard ends it the moment a recording or a viewer needs the
# connection.
FILLER_DEFAULTS = {'filler_enabled': False, 'filler_channels': [], 'filler_min_minutes': 50,
                   'filler_max_minutes': 150, 'filler_margin_minutes': 8, 'filler_keep_days': 7}
FILLER_YIELD_WAIT_SECONDS = 20
FILLER_STALE_SECONDS = 600
FILLER_QUIET_SECONDS = 90
_filler_state = {'id': None, 'stop': False, 'max_until': 0.0, 'last_ask': 0.0, 'seen': 0.0, 'bytes': 0}
_filler_lock = threading.Lock()
RELAY_ALIVE_SECONDS = 30
_relays = {}                  # relay id -> when it last delivered video to its player
_relays_lock = threading.Lock()
_relay_counter = [0]


def _relays_active(now=None):
    """How many players are really watching: a relay that has delivered video in the last 30 seconds."""
    now = time.time() if now is None else now
    with _relays_lock:
        return sum(1 for last in _relays.values() if now - last < RELAY_ALIVE_SECONDS)


def _filler_config():
    cfg = load_config()
    out = {k: cfg.get(k, v) for k, v in FILLER_DEFAULTS.items()}
    out['filler_channels'] = [c for c in (out['filler_channels'] or []) if isinstance(c, dict) and c.get('channel_id')]
    return out


def _filler_preset(name):
    """Starting cut settings for a channel name (the owner can change them)."""
    low = str(name or '').lower()
    if 'raymond' in low:
        return {'show': 'Everybody Loves Raymond', 'skip_start': 36.0, 'keep_after': 28.0, 'min_minutes': 18, 'max_minutes': 26}
    if 'griffith' in low:
        return {'show': 'The Andy Griffith Show', 'skip_start': 0.0, 'keep_after': 0.0, 'min_minutes': 15, 'max_minutes': 45}
    if any(word in low for word in ('movie', 'cinema', 'film')):
        return {'show': str(name or '').title(), 'film': True, 'skip_start': 0.0, 'keep_after': 0.0, 'min_minutes': 70, 'max_minutes': 240}
    return {'show': str(name or '').title(), 'skip_start': 0.0, 'keep_after': 0.0, 'min_minutes': 15, 'max_minutes': 45}


def _filler_stream_id(channel_id):
    """The channel's CURRENT stream number (the provider renumbers its channels), or ''."""
    try:
        conn = sqlite3.connect(load_config().get('db_path', '/Volumes/EPG/Movies.db'), timeout=5)
        row = conn.execute('SELECT stream_id FROM channels WHERE channel_id=?', (channel_id,)).fetchone()
        conn.close()
        return str(row[0]) if row and row[0] else ''
    except sqlite3.Error:
        return ''


def _filler_window(now, fcfg, db_path=None):
    """The end of the opening that starts now (a time), or None when the PrimeStreams connection is not free.

    Not free: a PrimeStreams recording is running or starts within the margin.  Otherwise the opening lasts until
    the margin before the next PrimeStreams booking, at most ``filler_max_minutes``, and must be long enough to be
    worth a capture.
    """
    margin = float(fcfg['filler_margin_minutes']) * 60
    live = ('queued', 'scheduled', 'agent_claimed', 'preflight', 'waiting', 'recording')
    try:
        conn = sqlite3.connect(db_path or _guide_db_path(), timeout=3)
        rows = conn.execute(
            "SELECT start_ts FROM recordings WHERE COALESCE(stream_provider,'primestreams')='primestreams' "
            "AND status IN ({}) AND stop_ts>?".format(','.join('?' * len(live))), list(live) + [now]).fetchall()
        conn.close()
    except sqlite3.Error:
        return None
    starts = [float(r[0]) for r in rows]
    if any(a <= now + margin for a in starts):
        return None
    until = min([a - margin for a in starts] + [now + float(fcfg['filler_max_minutes']) * 60])
    return until if until - now >= float(fcfg['filler_min_minutes']) * 60 else None


def _filler_blocked_now():
    """A reason a capture cannot run at all right now, or ''."""
    if not _primestreams_enabled():
        return 'PrimeStreams is switched off'
    if _primestreams_health().get('state') in ('inactive', 'refused'):
        return 'PrimeStreams is not working'
    if _relays_active():
        return 'someone is watching'
    return ''


def _filler_explain(fcfg, now=None, db_path=None):
    """One plain sentence on what the automatic capture is doing, or why it is not capturing right now."""
    now = time.time() if now is None else now
    if not fcfg['filler_enabled']:
        return 'Off: tick the box to start capturing.'
    if not fcfg['filler_channels']:
        return 'No channel chosen yet: press the ⏺ on a channel tile (one at a time; choosing another replaces it).'
    with _filler_lock:
        running = _filler_state['id']
        last_ask = _filler_state.get('last_ask', 0.0)
    if running is not None:
        quiet = now - _filler_state.get('seen', 0.0)
        if _filler_state.get('seen') and quiet > FILLER_QUIET_SECONDS:
            return (f'A capture is marked as running, but the recorder has not reported for {int(quiet)} seconds: '
                    f'it may have stopped.')
        return 'Capturing now.'
    blocked = _filler_blocked_now()
    if blocked:
        return f'Waiting: {blocked}.'
    if not _filler_window(now, fcfg, db_path):
        return (f"No opening right now: a PrimeStreams recording is running or due within {int(fcfg['filler_margin_minutes'])} "
                f"minutes, or the free time before the next one is under {int(fcfg['filler_min_minutes'])} minutes.")
    if not last_ask or now - last_ask > 180:
        return 'There is an opening, but the recorder has not asked for it recently: restart the recorder so it runs the new version.'
    return 'There is an opening: the recorder will start a capture within a minute.'


def _filler_progress(now=None, db_path=None):
    """What the running capture is doing (channel, minutes done, size, when it stops, how long since the recorder
    reported), or None."""
    now = time.time() if now is None else now
    with _filler_lock:
        capture_id, seen, size, until = (_filler_state['id'], _filler_state.get('seen', 0.0),
                                         _filler_state.get('bytes', 0), _filler_state['max_until'])
    if capture_id is None:
        return None
    try:
        conn = sqlite3.connect(db_path or _guide_db_path(), timeout=3)
        row = conn.execute('SELECT channel, show, start_ts, until_ts FROM filler_captures WHERE id=?', (capture_id,)).fetchone()
        conn.close()
    except sqlite3.Error:
        row = None
    if not row:
        return None
    start = float(row[2] or now)
    stop_at = min(float(row[3] or until or now), until or float(row[3] or now))
    return {'channel': row[0] or '', 'show': row[1] or '', 'minutes_done': int(max(0, now - start) // 60),
            'minutes_planned': int(max(0, stop_at - start) // 60), 'megabytes': round(size / 1e6, 1),
            'stops_at': stop_at, 'heard_seconds_ago': int(now - seen) if seen else None}


def _filler_pick_channel(fcfg, db_path=None):
    """The chosen channel captured longest ago (never captured first), with its current stream number."""
    last = {}
    try:
        conn = sqlite3.connect(db_path or _guide_db_path(), timeout=3)
        for channel_id, started in conn.execute('SELECT channel_id, MAX(start_ts) FROM filler_captures GROUP BY channel_id'):
            last[channel_id] = float(started or 0)
        conn.close()
    except sqlite3.Error:
        pass
    for entry in sorted(fcfg['filler_channels'], key=lambda c: last.get(c['channel_id'], 0.0)):
        stream_id = _filler_stream_id(entry['channel_id'])
        if stream_id:
            return entry, stream_id
    return None, ''


@app.route('/epg-web/api/agent/filler/next', methods=['POST'])
def api_agent_filler_next():
    """The recorder asks, when it is idle, for an opening to capture a 24/7 channel in."""
    if not _agent_authorized():
        return _agent_auth_failure()
    fcfg = _filler_config()
    now = time.time()
    _filler_state['last_ask'] = now
    if not fcfg['filler_enabled'] or not fcfg['filler_channels'] or _filler_blocked_now():
        return jsonify({'ok': True, 'capture': None})
    with _filler_lock:
        if _filler_state['id'] is not None:
            if now - _filler_state.get('seen', 0.0) <= FILLER_QUIET_SECONDS:
                return jsonify({'ok': True, 'capture': None})
            # The recorder stopped reporting on that capture (it was restarted): it is dead, so let a new one start.
            _filler_state.update({'id': None, 'stop': False, 'max_until': 0.0, 'seen': 0.0, 'bytes': 0})
        until = _filler_window(now, fcfg)
        if not until:
            return jsonify({'ok': True, 'capture': None})
        entry, stream_id = _filler_pick_channel(fcfg)
        if not entry:
            return jsonify({'ok': True, 'capture': None})
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        # Only one capture runs at a time and none is running now, so any row still marked running was cut off
        # (a recorder restart, or the recorder stopped reporting).
        conn.execute("UPDATE filler_captures SET status='interrupted', finished_ts=?, "
                     "note='cut off: the recorder was restarted or stopped reporting' WHERE status='running'", (now,))
        cursor = conn.execute(
            "INSERT INTO filler_captures (channel_id, channel, stream_id, show, start_ts, until_ts, status) "
            "VALUES (?,?,?,?,?,?,'running')", (entry['channel_id'], entry.get('channel', ''), stream_id,
                                               entry.get('show', ''), now, until))
        capture_id = cursor.lastrowid
        conn.commit()
        conn.close()
        _filler_state.update({'id': capture_id, 'stop': False, 'max_until': until, 'seen': now, 'bytes': 0})
    profile = {k: entry.get(k) for k in ('skip_start', 'keep_after', 'min_minutes', 'max_minutes') if entry.get(k) is not None}
    return jsonify({'ok': True, 'capture': {
        'id': capture_id, 'channel': entry.get('channel', ''), 'show': entry.get('show', ''), 'stream_id': stream_id,
        'start_ts': now, 'until_ts': until, 'profile': profile, 'keep_days': fcfg['filler_keep_days'],
        'film': bool(entry.get('film'))}})


@app.route('/epg-web/api/agent/filler/<int:capture_id>/status', methods=['POST'])
def api_agent_filler_status(capture_id):
    """While capturing, the recorder asks every few seconds whether to stop, and when the opening now ends."""
    if not _agent_authorized():
        return _agent_auth_failure()
    fcfg = _filler_config()
    now = time.time()
    with _filler_lock:
        if _filler_state['id'] is None:
            # The dashboard was restarted (a deploy) while this capture was running: take it back up from the database.
            try:
                conn = sqlite3.connect(_guide_db_path(), timeout=3)
                row = conn.execute("SELECT until_ts FROM filler_captures WHERE id=? AND status='running'",
                                   (capture_id,)).fetchone()
                conn.close()
            except sqlite3.Error:
                row = None
            if row and row[0] and float(row[0]) > now:
                _filler_state.update({'id': capture_id, 'stop': False, 'max_until': float(row[0])})
        mine = _filler_state['id'] == capture_id
        if mine:
            _filler_state['seen'] = now
            try:
                _filler_state['bytes'] = int((request.json or {}).get('bytes') or _filler_state.get('bytes') or 0)
            except (TypeError, ValueError):
                pass
        stop = (not mine) or _filler_state['stop'] or not fcfg['filler_enabled']
        max_until = _filler_state['max_until']
    if not stop and _filler_blocked_now() in ('PrimeStreams is switched off', 'PrimeStreams is not working'):
        stop = True
    until = max_until
    if not stop:
        margin = float(fcfg['filler_margin_minutes']) * 60
        live = ('queued', 'scheduled', 'agent_claimed', 'preflight', 'waiting', 'recording')
        try:
            conn = sqlite3.connect(_guide_db_path(), timeout=3)
            starts = [float(r[0]) for r in conn.execute(
                "SELECT start_ts FROM recordings WHERE COALESCE(stream_provider,'primestreams')='primestreams' "
                "AND status IN ({}) AND stop_ts>?".format(','.join('?' * len(live))), list(live) + [now])]
            conn.close()
            until = min([max_until] + [a - margin for a in starts])
        except sqlite3.Error:
            pass
    return jsonify({'ok': True, 'stop': bool(stop), 'until_ts': until})


@app.route('/epg-web/api/agent/filler/<int:capture_id>/finish', methods=['POST'])
def api_agent_filler_finish(capture_id):
    """The recorder reports how a capture ended."""
    if not _agent_authorized():
        return _agent_auth_failure()
    body = request.json or {}
    conn = sqlite3.connect(_guide_db_path(), timeout=10)
    conn.execute("UPDATE filler_captures SET status=?, seconds=?, drops=?, episodes=?, filed=?, held=?, file=?, "
                 "note=?, finished_ts=? WHERE id=?",
                 (str(body.get('status') or 'done')[:20], int(body.get('seconds') or 0), int(body.get('drops') or 0),
                  int(body.get('episodes') or 0), int(body.get('filed') or 0), int(body.get('held') or 0),
                  str(body.get('file') or '')[:300], str(body.get('note') or '')[:300], time.time(), capture_id))
    conn.commit()
    conn.close()
    with _filler_lock:
        if _filler_state['id'] == capture_id:
            _filler_state.update({'id': None, 'stop': False, 'max_until': 0.0})
    return jsonify({'ok': True})


def _filler_yield_for_viewer():
    """Someone wants to watch PrimeStreams: have any automatic capture let go of the connection first."""
    with _filler_lock:
        if _filler_state['id'] is None:
            return
        _filler_state['stop'] = True
    deadline = time.time() + FILLER_YIELD_WAIT_SECONDS
    while time.time() < deadline:
        with _filler_lock:
            if _filler_state['id'] is None:
                break
        time.sleep(1)
    time.sleep(3)           # the provider takes a moment to release the connection


def _filler_yield_for_booking(start_ts, provider):
    """A PrimeStreams booking is made that starts now or within the capture margin: tell a running capture to stop at once.

    The capture also works this out for itself from the bookings on its next status poll, but only a few seconds after the
    fact; stopping it here means the recorder finds the connection already being handed back.  Does not wait.
    """
    if provider != 'primestreams':
        return False
    try:
        margin = float(_filler_config()['filler_margin_minutes']) * 60
        if float(start_ts) > time.time() + margin:
            return False
    except (TypeError, ValueError, KeyError):
        return False
    with _filler_lock:
        if _filler_state['id'] is None:
            return False
        _filler_state['stop'] = True
    return True


@app.route('/epg-web/api/filler', methods=['GET', 'POST'])
def api_filler_settings():
    """Read or change the automatic capture settings and see the last captures.

    POST: {"enabled": true}, {"add": {"channel_id": "...", "channel": "..."}} (cut settings start from a preset for
    known channels), {"remove": "channel_id"}, {"update": {"channel_id": "...", "show": "...", "skip_start": 36}},
    {"keep_days": 7}.
    """
    if request.method == 'POST':
        body = request.json or {}
        cfg = load_config()
        channels = list(cfg.get('filler_channels') or [])
        if 'enabled' in body:
            if not isinstance(body['enabled'], bool):
                return jsonify({'error': 'enabled must be true or false'}), 400
            cfg['filler_enabled'] = body['enabled']
        if 'keep_days' in body:
            try:
                cfg['filler_keep_days'] = max(0, int(body['keep_days']))
            except (TypeError, ValueError):
                return jsonify({'error': 'keep_days must be a number'}), 400
        add = body.get('add')
        if add:
            cid = str(add.get('channel_id') or '').strip()
            if not cid:
                return jsonify({'error': 'channel_id is required'}), 400
            if not any(c.get('channel_id') == cid for c in channels):
                entry = {'channel_id': cid, 'channel': str(add.get('channel') or cid)}
                entry.update(_filler_preset(entry['channel']))
                channels = [entry]          # one 24/7 title at a time: choosing a channel replaces the previous one
            elif len(channels) > 1:
                channels = [c for c in channels if c.get('channel_id') == cid]
        if body.get('remove'):
            channels = [c for c in channels if c.get('channel_id') != str(body['remove'])]
        update = body.get('update')
        if update:
            for entry in channels:
                if entry.get('channel_id') == str(update.get('channel_id')):
                    for key in ('show',):
                        if update.get(key):
                            entry[key] = str(update[key])[:100]
                    if 'film' in update:
                        entry['film'] = bool(update['film'])
                        if entry['film']:       # a film is far longer than an episode, and has no lead-in to skip
                            entry.update({'skip_start': 0.0, 'keep_after': 0.0, 'min_minutes': 70, 'max_minutes': 240})
                        else:                   # back to episode settings (a movie-named channel's preset is the film one)
                            preset = _filler_preset(entry.get('channel'))
                            if preset.pop('film', False):
                                preset.update({'min_minutes': 15, 'max_minutes': 45})
                            entry.update(preset)
                            entry['film'] = False
                    for key in ('skip_start', 'keep_after', 'min_minutes', 'max_minutes'):
                        if key in update:
                            try:
                                entry[key] = float(update[key])
                            except (TypeError, ValueError):
                                return jsonify({'error': f'{key} must be a number'}), 400
        cfg['filler_channels'] = channels
        save_config(cfg)
    fcfg = _filler_config()
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        conn.row_factory = sqlite3.Row
        history = [dict(r) for r in conn.execute(
            'SELECT id, channel, show, start_ts, status, seconds, drops, episodes, filed, held, note '
            'FROM filler_captures ORDER BY id DESC LIMIT 15')]
        conn.close()
    except sqlite3.Error:
        history = []
    with _filler_lock:
        running = _filler_state['id']
    return jsonify({'enabled': fcfg['filler_enabled'], 'channels': fcfg['filler_channels'],
                    'keep_days': fcfg['filler_keep_days'], 'running': running, 'history': history,
                    'explain': _filler_explain(fcfg), 'progress': _filler_progress()})


@app.route('/epg-web/api/primestreams/move-to-eaglecast', methods=['POST'])
def api_primestreams_move_to_eaglecast():
    """Report, or with {"apply": true} perform, the move of queued PrimeStreams bookings to Eaglecast."""
    result = _move_primestreams_bookings((request.json or {}).get('apply') is True)
    return jsonify(result), (400 if 'error' in result else 200)


# ── Adult-content lock ──────────────────────────────────────────────────────
# Adult channels are hidden by default.  If an adult password has been set, they can only be shown to a browser
# session that has entered it: the server checks a short-lived token on every guide and search request, so a
# changed page cannot skip the lock.  Only a salted hash of the password is ever stored.
ADULT_TOKEN_SECONDS = 2 * 3600
ADULT_MAX_FAILURES = 5
ADULT_LOCKOUT_SECONDS = 300
_adult_tokens = {}                                  # token -> expiry (seconds)
_adult_failures = {'count': 0, 'first': 0.0, 'locked_until': 0.0}
_adult_lock = threading.Lock()


def _hash_password(password, salt_hex=None):
    salt_hex = salt_hex or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', str(password).encode('utf-8'), bytes.fromhex(salt_hex), 200000).hex()
    return f'{salt_hex}${digest}'


def _password_matches(password, stored):
    try:
        salt_hex, _digest = str(stored).split('$', 1)
        return hmac.compare_digest(_hash_password(password, salt_hex), str(stored))
    except Exception:
        return False


def _adult_password_set():
    return bool(load_config().get('adult_password_hash'))


def _adult_token_valid(token):
    now = time.time()
    with _adult_lock:
        for key in [k for k, expiry in _adult_tokens.items() if expiry <= now]:
            del _adult_tokens[key]
        if token and token in _adult_tokens:
            _adult_tokens[token] = now + ADULT_TOKEN_SECONDS            # sliding: use keeps it open
            return True
    return False


def _adult_may_be_shown():
    """True when this request is allowed to see adult content (no password set, or a valid unlock token)."""
    return (not _adult_password_set()) or _adult_token_valid(request.headers.get('X-Adult-Token', ''))


def _hide_adult_for_request():
    """Adult content is hidden unless the page asked to show it AND the lock allows it."""
    wants_it_shown = request.args.get('hide_adult', '1') == '0'
    return not (wants_it_shown and _adult_may_be_shown())


def _adult_attempt_blocked():
    with _adult_lock:
        return _adult_failures['locked_until'] > time.time()


def _adult_record_failure():
    now = time.time()
    with _adult_lock:
        if now - _adult_failures['first'] > ADULT_LOCKOUT_SECONDS:
            _adult_failures.update({'count': 0, 'first': now})
        _adult_failures['count'] += 1
        if _adult_failures['count'] >= ADULT_MAX_FAILURES:
            _adult_failures['locked_until'] = now + ADULT_LOCKOUT_SECONDS
            _adult_failures.update({'count': 0, 'first': 0.0})


@app.route('/epg-web/api/adult', methods=['GET'])
def api_adult_status():
    return jsonify({'password_set': _adult_password_set(),
                    'unlocked': _adult_password_set() and _adult_token_valid(request.headers.get('X-Adult-Token', ''))})


@app.route('/epg-web/api/adult/unlock', methods=['POST'])
def api_adult_unlock():
    if _adult_attempt_blocked():
        return jsonify({'ok': False, 'error': 'Too many wrong tries. Wait a few minutes and try again.'}), 429
    stored = load_config().get('adult_password_hash', '')
    if not stored:
        return jsonify({'ok': True, 'token': '', 'seconds': 0})                 # nothing to unlock
    if not _password_matches((request.json or {}).get('password', ''), stored):
        _adult_record_failure()
        return jsonify({'ok': False, 'error': 'Wrong password.'}), 403
    token = secrets.token_urlsafe(24)
    with _adult_lock:
        _adult_tokens[token] = time.time() + ADULT_TOKEN_SECONDS
    return jsonify({'ok': True, 'token': token, 'seconds': ADULT_TOKEN_SECONDS})


@app.route('/epg-web/api/adult/lock', methods=['POST'])
def api_adult_lock():
    with _adult_lock:
        _adult_tokens.pop(request.headers.get('X-Adult-Token', ''), None)
    return jsonify({'ok': True})


@app.route('/epg-web/api/adult/password', methods=['POST'])
def api_adult_password():
    """Set, change or remove the adult password.  Changing or removing needs the current one."""
    body = request.json or {}
    cfg = load_config()
    stored = cfg.get('adult_password_hash', '')
    if stored:
        if _adult_attempt_blocked():
            return jsonify({'ok': False, 'error': 'Too many wrong tries. Wait a few minutes and try again.'}), 429
        if not _password_matches(body.get('current', ''), stored):
            _adult_record_failure()
            return jsonify({'ok': False, 'error': 'The current password is wrong.'}), 403
    new = str(body.get('new', ''))
    if new == '':
        if not stored:
            return jsonify({'ok': False, 'error': 'Choose a password.'}), 400
        cfg.pop('adult_password_hash', None)                                       # remove the protection
        with _adult_lock:
            _adult_tokens.clear()
    else:
        if len(new) < 4:
            return jsonify({'ok': False, 'error': 'Use at least 4 characters.'}), 400
        cfg['adult_password_hash'] = _hash_password(new)
        with _adult_lock:
            _adult_tokens.clear()                                                  # everyone must unlock again
    save_config(cfg)
    return jsonify({'ok': True, 'password_set': bool(cfg.get('adult_password_hash'))})


@app.route('/epg-web/api/provider-epg-probe')
def api_provider_epg_probe():
    """Read-only: what the provider's live listings contain for a channel (every field, decoded).

    ``?name=ANTENNA`` finds PrimeStreams channels whose name contains that text (at most three), or
    ``?stream_id=1234`` asks for one directly.  It exists to find out whether the provider sends season and
    episode numbers that the guide lacks.  The provider address and login are never included.
    """
    from urllib import parse as urlparse, request as urlreq
    cfg = load_config()
    base = str(cfg.get('epg_url') or '').rstrip('/')
    user, password = str(cfg.get('epg_user') or ''), str(cfg.get('epg_pass') or '')
    if not (base and user and password):
        return jsonify({'error': 'Provider credentials are not configured'}), 503
    limit = max(1, min(int(request.args.get('limit', 8) or 8), 24))
    targets = []
    if request.args.get('stream_id'):
        targets.append((str(request.args['stream_id']), ''))
    else:
        name = str(request.args.get('name', '')).strip().upper()
        if len(name) < 3:
            return jsonify({'error': 'give ?name= of at least 3 letters, or ?stream_id='}), 400
        try:
            conn = sqlite3.connect(_guide_db_path(), timeout=5)
            targets = [(str(r[0]), str(r[1] or '')) for r in conn.execute(
                "SELECT stream_id, provider_name FROM provider_stream_authority WHERE provider='primestreams' "
                "AND upper(provider_name) LIKE ? ORDER BY provider_name LIMIT 3", ('%' + name + '%',)).fetchall()]
            conn.close()
        except sqlite3.Error as exc:
            return jsonify({'error': str(exc)}), 500
    results = []
    for stream_id, provider_name in targets:
        entry = {'stream_id': stream_id, 'provider_name': provider_name}
        try:
            query = urlparse.urlencode({'username': user, 'password': password, 'action': 'get_short_epg',
                                        'stream_id': stream_id, 'limit': str(limit)})
            req = urlreq.Request(base + '/player_api.php?' + query, headers={'User-Agent': 'TiViMate/4.7.0'})
            with urlreq.urlopen(req, timeout=15) as response:
                payload = json.loads(response.read())
            items = payload.get('epg_listings') if isinstance(payload, dict) else []
            decoded = []
            for item in items or []:
                row = {}
                for key, value in item.items():
                    if key in ('title', 'description'):
                        row[key] = _decode_provider_epg_text(value)[:200]
                    else:
                        row[key] = value if isinstance(value, (int, float, bool)) or value is None else str(value)[:80]
                decoded.append(row)
            entry['keys'] = sorted({k for row in decoded for k in row})
            entry['items'] = decoded
        except Exception as exc:
            entry['error'] = f'{type(exc).__name__}'        # the message could carry the address
        results.append(entry)
    return jsonify({'results': results})


# How many days before an account ends the dashboard starts reminding.  Schedules Direct opens renewal
# 45 days ahead and does not bill by itself, so 30 days leaves time; Eaglecast is a short subscription.
REMINDER_WINDOWS = {'schedules_direct': ('Schedules Direct', 30), 'eaglecast': ('Eaglecast', 7)}


def _reminder_items():
    """The accounts whose end date is known: [{key, label, expires, days_left, due, message}]."""
    cfg = load_config()
    today = _local_dt(time.time()).date()
    dates = {}
    eaglecast_end, _source = _eaglecast_expiry()
    if eaglecast_end:
        dates['eaglecast'] = _local_dt(eaglecast_end).date()
    text = str(cfg.get('sd_expires', '') or '').strip()
    if text:
        try:
            dates['schedules_direct'] = datetime.strptime(text, '%Y-%m-%d').date()
        except ValueError:
            pass
    items = []
    for key, (label, window) in REMINDER_WINDOWS.items():
        end = dates.get(key)
        if not end:
            continue
        days = (end - today).days
        if days < 0:
            message = f'{label} ran out on {end.strftime("%b")} {end.day}'
        elif days == 0:
            message = f'{label} runs out today'
        else:
            message = f'{label} runs out in {days} day{"s" if days != 1 else ""} ({end.strftime("%b")} {end.day})'
        items.append({'key': key, 'label': label, 'expires': end.isoformat(), 'days_left': days,
                      'due': days <= window, 'message': message})
    return items


@app.route('/epg-web/api/reminders', methods=['GET', 'POST'])
def api_reminders():
    """Account end dates and which of them are close enough to show a reminder.

    POST {"key": "schedules_direct", "expires": "2027-05-05"} records a date ("" clears it).
    """
    if request.method == 'POST':
        body = request.json or {}
        key = str(body.get('key', ''))
        if key not in REMINDER_WINDOWS:
            return jsonify({'error': 'key must be schedules_direct or eaglecast'}), 400
        text = str(body.get('expires', '') or '').strip()
        if text:
            try:
                datetime.strptime(text, '%Y-%m-%d')
            except ValueError:
                return jsonify({'error': 'send the date as YYYY-MM-DD, for example 2027-05-05'}), 400
        cfg = load_config()
        cfg['sd_expires' if key == 'schedules_direct' else 'eaglecast_expires'] = text
        save_config(cfg)
    return jsonify({'reminders': _reminder_items()})


def _same_airing_elsewhere(title, channel_id, start_ts, rec_id, cfg, reliability, episode=None):
    """The same title on another channel PrimeStreams can carry, or None.

    First the same time (within 10 minutes).  Failing that, the SAME EPISODE (matched by season and number, or
    by episode title) on another channel within six hours, which is how an east and a west feed of one channel
    differ.  Poor, bad and foreign channels are never chosen, an airing or episode that already has an active
    booking is not booked twice, and a time too close to start is ignored.
    """
    plain = re.sub(r'\s*\(\d{4}\)\s*$', '', title or '').strip()
    stamp_of = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime('%Y%m%d%H%M%S')
    earliest = time.time() + AUTO_WANTED_REPLACE_MIN_LEAD_SECONDS
    season, number, ep_title = (episode or (None, None, ''))
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        conn.row_factory = sqlite3.Row
        if season is None and number is None and not ep_title:
            own = conn.execute(
                'SELECT episode_title, season_num, episode_num FROM guide WHERE channel_id=? '
                'AND lower(title) IN (lower(?), lower(?)) AND start_utc BETWEEN ? AND ? LIMIT 1',
                (channel_id, title, plain, stamp_of(float(start_ts) - 120), stamp_of(float(start_ts) + 120))).fetchone()
            if own:
                season, number, ep_title = own['season_num'], own['episode_num'], own['episode_title'] or ''
        same_time = conn.execute(
            'SELECT channel_id, channel_name, start_utc, end_utc FROM guide '
            'WHERE lower(title) IN (lower(?), lower(?)) AND start_utc BETWEEN ? AND ? AND channel_id!=?',
            (title, plain, stamp_of(float(start_ts) - 600), stamp_of(float(start_ts) + 600), channel_id)).fetchall()
        same_episode = []
        if season is not None and number is not None or ep_title:
            same_episode = [r for r in conn.execute(
                'SELECT channel_id, channel_name, start_utc, end_utc, episode_title, season_num, episode_num FROM guide '
                'WHERE lower(title) IN (lower(?), lower(?)) AND start_utc BETWEEN ? AND ? AND channel_id!=?',
                (title, plain, stamp_of(float(start_ts) - 6 * 3600), stamp_of(float(start_ts) + 6 * 3600), channel_id)).fetchall()
                if ((season is not None and number is not None and r['season_num'] == season and r['episode_num'] == number)
                    or (ep_title and str(r['episode_title'] or '').strip().lower() == ep_title.strip().lower()))]
        booked = conn.execute(
            "SELECT 1 FROM recordings WHERE lower(title) IN (lower(?), lower(?)) AND rec_id!=? "
            "AND status IN ('queued','scheduled','agent_claimed','preflight','waiting','recording') "
            "AND (start_ts BETWEEN ? AND ? OR (? IS NOT NULL AND ? IS NOT NULL AND season_num=? AND episode_num=?) "
            "     OR (?!='' AND lower(COALESCE(episode_title,''))=lower(?))) LIMIT 1",
            (title, plain, rec_id, float(start_ts) - 600, float(start_ts) + 600,
             season, number, season, number, ep_title or '', ep_title or '')).fetchone()
        conn.close()
    except sqlite3.Error:
        return None
    if booked:
        return None
    stamp = lambda text: datetime.strptime(text, '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc).timestamp()
    for candidates in (same_time, same_episode):
        options = []
        for row in candidates:
            name, cid = row['channel_name'], row['channel_id']
            if stamp(row['start_utc']) < earliest:
                continue
            if (_is_foreign_recording_feed(name) or _is_automatic_recording_quarantined_channel(name)
                    or _is_bad_channel(cfg, cid, name)
                    or reliability.get(cid, {}).get('level') == 'suspect'
                    or _channel_history_warning(cid, reliability)):
                continue
            url, error, debug = _stream_url(cid, 'primestreams')
            if not url or error or not debug.get('stream_id'):
                continue
            gap = abs(stamp(row['start_utc']) - float(start_ts))
            options.append((0 if 'HD' in str(name).upper() else 1, gap, dict(row), debug))
        if options:
            _hd, _gap, row, debug = min(options, key=lambda item: (item[0], item[1]))
            return {'channel_id': row['channel_id'], 'channel': row['channel_name'], 'start_ts': stamp(row['start_utc']),
                    'stream_id': str(debug.get('stream_id')),
                    'stream_extension': str(debug.get('stream_extension') or 'ts')}
    return None


def _move_eaglecast_bookings(apply_it, after_expiry_only=False):
    """Move queued Eaglecast bookings to PrimeStreams.

    A booking PrimeStreams carries on its own channel keeps its title, channel and times: only its stored
    source changes.  One it does not carry is switched to the same airing on another channel PrimeStreams
    does carry, when there is one (``via`` says which).  Anything else is left exactly as it is.  With
    ``after_expiry_only`` only bookings that run past the subscription end are considered.  Returns the
    lists and how many were moved (0 unless ``apply_it``).
    """
    now = time.time()
    expiry, _source = _eaglecast_expiry()
    if after_expiry_only and not expiry:
        return {'error': 'No Eaglecast end date is known. Set one first.'}
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        rows = conn.execute(
            "SELECT rec_id, title, channel, channel_id, start_ts, stop_ts, guide_stop_ts, "
            "season_num, episode_num, episode_title FROM recordings "
            "WHERE status IN ('queued','scheduled') AND stream_provider='eaglecast' AND start_ts>? "
            "ORDER BY start_ts", (now + AUTO_WANTED_REPLACE_MIN_LEAD_SECONDS,)).fetchall()
        conn.close()
    except sqlite3.Error as exc:
        return {'error': str(exc)}
    cfg = load_config()
    reliability = _channel_recording_reliability()
    movable, stuck = [], []
    taken = []          # windows already given to PrimeStreams in this run: the account allows few streams at once
    # Films first, then earlier first, so when they cannot all fit the ones that matter most get the connection.
    rows.sort(key=lambda r: (0 if _is_film_booking({'season_num': r[7], 'episode_num': r[8]}) else 1, float(r[4])))
    for rec_id, title, channel, channel_id, start_ts, stop_ts, guide_stop_ts, season, number, ep_title in rows:
        if after_expiry_only and not (stop_ts and float(stop_ts) > expiry):
            continue
        url, error, debug = _stream_url(channel_id, 'primestreams')
        entry = {'id': rec_id, 'title': title, 'channel': channel, 'start_ts': start_ts}
        if url and not error:
            clash = _primestreams_conflict(start_ts, stop_ts or start_ts, rec_id, extra=taken)
            if clash:
                stuck.append(dict(entry, why=f'PrimeStreams is already booked for "{clash[0]}" then'))
                continue
            entry['stream_id'] = str(debug.get('stream_id') or '')
            entry['stream_extension'] = str(debug.get('stream_extension') or 'ts')
            taken.append((float(start_ts), float(stop_ts or start_ts)))
            movable.append(entry)
            continue
        other = _same_airing_elsewhere(title, channel_id, start_ts, rec_id, cfg, reliability,
                                       (season, number, ep_title or ''))
        if other:
            shift = other['start_ts'] - float(start_ts)
            new_stop = (float(stop_ts) + shift) if stop_ts else None
            clash = _primestreams_conflict(other['start_ts'], new_stop or other['start_ts'], rec_id, extra=taken)
            if clash:
                stuck.append(dict(entry, why=f'PrimeStreams is already booked for "{clash[0]}" then'))
                continue
            entry.update({'stream_id': other['stream_id'], 'stream_extension': other['stream_extension'],
                          'via': other['channel'], 'new_channel_id': other['channel_id'],
                          'new_start_ts': other['start_ts'],
                          'new_stop_ts': new_stop,
                          'new_guide_stop_ts': (float(guide_stop_ts) + shift) if guide_stop_ts else None})
            taken.append((float(other['start_ts']), float(new_stop or other['start_ts'])))
            movable.append(entry)
        else:
            stuck.append(dict(entry, why='PrimeStreams does not carry this channel or airing'))
    moved = 0
    if apply_it and movable:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.execute('PRAGMA busy_timeout=10000')
        for entry in movable:
            if not entry['stream_id']:
                continue
            if entry.get('via'):
                conn.execute("UPDATE recordings SET channel=?, channel_id=?, start_ts=?, stop_ts=?, guide_stop_ts=?, "
                             "stream_provider='primestreams', stream_id=?, stream_extension=? "
                             "WHERE rec_id=? AND status IN ('queued','scheduled')",
                             (entry['via'], entry['new_channel_id'], entry['new_start_ts'], entry['new_stop_ts'],
                              entry['new_guide_stop_ts'], entry['stream_id'], entry['stream_extension'], entry['id']))
            else:
                conn.execute("UPDATE recordings SET stream_provider='primestreams', stream_id=?, stream_extension=? "
                             "WHERE rec_id=? AND status IN ('queued','scheduled')",
                             (entry['stream_id'], entry['stream_extension'], entry['id']))
            moved += 1
        conn.commit()
        conn.close()
        with _rec_lock:
            for entry in movable:
                rec = _recs.get(entry['id'])
                if rec and entry['stream_id']:
                    rec.update({'stream_provider': 'primestreams', 'stream_id': entry['stream_id'],
                                'stream_extension': entry['stream_extension']})
                    if entry.get('via'):
                        rec.update({'channel': entry['via'], 'channel_id': entry['new_channel_id'],
                                    'start_ts': entry['new_start_ts'], 'stop_ts': entry['new_stop_ts']})
    keep = ('id', 'title', 'channel', 'start_ts', 'via', 'why')
    strip = lambda items: [{k: v for k, v in e.items() if k in keep} for e in items]
    return {'applied': bool(apply_it), 'moved': moved, 'can_move': strip(movable), 'cannot_move': strip(stuck)}


@app.route('/epg-web/api/eaglecast/move-to-primestreams', methods=['POST'])
def api_eaglecast_move_to_primestreams():
    """Report, or with {"apply": true} perform, the move.  {"after_expiry_only": true} limits it to bookings past the end date."""
    body = request.json or {}
    result = _move_eaglecast_bookings(body.get('apply') is True, body.get('after_expiry_only') is True)
    return jsonify(result), (400 if 'error' in result else 200)


def _move_bookings_past_expiry():
    """Automatic: once an end date is known, move the bookings that would run past it (where PrimeStreams can)."""
    try:
        expiry, _source = _eaglecast_expiry()
        if not expiry:
            return
        result = _move_eaglecast_bookings(True, True)
        if result.get('moved') or result.get('cannot_move'):
            print(f"[eaglecast] subscription ends {_expiry_text(expiry)}: moved {result.get('moved', 0)} booking(s) to "
                  f"PrimeStreams, {len(result.get('cannot_move', []))} cannot move")
    except Exception as exc:
        print(f'[eaglecast] expiry check failed: {exc}')


@app.route('/epg-web/api/eaglecast-dependency')
def api_eaglecast_dependency():
    """Read-only: which recordings would still have a stream if Eaglecast were cancelled."""
    now = time.time()
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=3)
        upcoming = conn.execute(
            "SELECT title, channel, channel_id FROM recordings WHERE status IN ('queued','scheduled') "
            "AND stop_ts>? AND stream_provider='eaglecast' ORDER BY start_ts", (now,)).fetchall()
        recent = conn.execute(
            "SELECT channel, channel_id, COUNT(*) FROM recordings WHERE status IN ('done','done_ts') "
            "AND start_ts>? AND stream_provider='eaglecast' GROUP BY channel_id ORDER BY COUNT(*) DESC",
            (now - 60 * 86400,)).fetchall()
        conn.close()
    except sqlite3.Error as exc:
        return jsonify({'error': str(exc)}), 500
    covered = {}

    def has_primestreams(channel_id):
        if channel_id not in covered:
            url, error, _debug = _stream_url(channel_id, 'primestreams')
            covered[channel_id] = bool(url) and not error
        return covered[channel_id]
    result = {
        'upcoming': [{'title': t, 'channel': c, 'primestreams_has_it': has_primestreams(cid)}
                     for t, c, cid in upcoming],
        'recent_channels': [{'channel': c, 'recordings': n, 'primestreams_has_it': has_primestreams(cid)}
                            for c, cid, n in recent],
    }
    result['upcoming_would_break'] = sum(1 for r in result['upcoming'] if not r['primestreams_has_it'])
    return jsonify(result)


_tmdb_episode_cache = {}


# ── Probable episode for an airing the guide gave no episode number ───────────
try:
    import episode_match as _episode_match        # shared with mac/name_episodes.py; absent only if the file was not deployed
except ImportError:
    _episode_match = None
_SERIES_WARM_BACKGROUND = True
_series_warming = set()
_series_unknown = {}                              # series key -> when TMDb last said it has no such series
GUESS_SHOW_SCORE = 0.30                           # below this a match is not worth showing


def _series_episodes(title):
    """The series' episodes (TMDb numbering) with any cached OMDb plots added, or None if not fetched yet."""
    key = _norm_plex_show(_plex_title_and_year(title)[0])
    cached = _tmdb_episode_cache.get(key)
    if not cached or time.time() - cached['at'] > 86400 or _episode_match is None:
        return None
    episodes = cached['data'].get('episodes', [])
    omdb = _omdb_read_cache().get(key) or {}
    if omdb.get('episodes'):
        episodes = _episode_match.merge_episodes(episodes, omdb['episodes'])
    return episodes


def _warm_series(title):
    """Fetch a series' episode list (TMDb, then OMDb plots if its budget allows) in the background."""
    clean_title = _plex_title_and_year(title)[0]
    key = _norm_plex_show(clean_title)
    cfg = load_config()
    tmdb_key, omdb_key = str(cfg.get('tmdb_key', '') or ''), str(cfg.get('omdb_key', '') or '')
    if (not tmdb_key or key in _series_warming or _episode_match is None
            or time.time() - _series_unknown.get(key, 0) < 86400):
        return

    def work():
        try:
            data, error, _status = _fetch_tmdb_series(clean_title, tmdb_key)
            if error:
                _series_unknown[key] = time.time()
                return
            _tmdb_episode_cache[key] = {'at': time.time(), 'data': data}
            if omdb_key:
                _omdb_fetch_series(title, omdb_key)
        finally:
            _series_warming.discard(key)
    _series_warming.add(key)
    if _SERIES_WARM_BACKGROUND:
        threading.Thread(target=work, daemon=True).start()
    else:
        work()


def _guide_known_episode(conn, title, description):
    """The episode a description belongs to, when the SAME description is already on a numbered airing of this show.

    Descriptions come from one shared source, so one episode has the same text on every channel.  If a channel that
    does give season and episode (FETV, DTV323 ...) listed the same text, that is the episode, with no guessing.
    """
    text = str(description or '').strip()
    if len(text) < 20:                                  # too short to be telling
        return None
    plain = re.sub(r'\s*\(\d{4}\)\s*$', '', title or '').strip()
    rows = conn.execute(
        'SELECT season_num, episode_num, episode_title, COUNT(*) FROM guide WHERE lower(title) IN (lower(?), lower(?)) '
        "AND desc=? AND season_num IS NOT NULL AND episode_num IS NOT NULL AND prog_type='EP' "
        'GROUP BY season_num, episode_num, episode_title ORDER BY COUNT(*) DESC LIMIT 2', (title, plain, text)).fetchall()
    if len(rows) != 1:                                  # none, or the same text on two different episodes: not telling
        return None
    return {'season': int(rows[0][0]), 'number': int(rows[0][1]), 'name': rows[0][2] or '',
            'score': 1.0, 'confident': True, 'source': 'guide'}


def _exact_episode_for_airing(guide_db, channel_id, title, start_ts):
    """The exact-description episode for one specific airing (channel and time), or None."""
    if re.search(r'\(\d{4}\)\s*$', title or ''):
        return None
    plain = re.sub(r'\s*\(\d{4}\)\s*$', '', title or '').strip()
    try:
        low = datetime.fromtimestamp(float(start_ts) - 120, timezone.utc).strftime('%Y%m%d%H%M%S')
        high = datetime.fromtimestamp(float(start_ts) + 120, timezone.utc).strftime('%Y%m%d%H%M%S')
        conn = sqlite3.connect(guide_db, timeout=3)
        try:
            row = conn.execute(
                'SELECT desc, season_num FROM guide WHERE channel_id=? AND lower(title) IN (lower(?), lower(?)) '
                'AND start_utc BETWEEN ? AND ? LIMIT 1', (channel_id, title, plain, low, high)).fetchone()
            if not row or row[1] is not None:                       # no listing, or the guide already numbers it
                return None
            return _guide_known_episode(conn, title, row[0])
        finally:
            conn.close()
    except (sqlite3.Error, ValueError, TypeError):
        return None


def _guess_episode(episodes, description):
    """{season, number, name, score, confident} for the episode a description most likely belongs to, or None."""
    if not episodes or not description:
        return None
    episode, score, confident = _episode_match.pick(description, episodes)
    if not episode or score < GUESS_SHOW_SCORE:
        return None
    return {'season': int(episode['season']), 'number': int(episode['number']), 'name': episode.get('name') or '',
            'score': round(float(score), 2), 'confident': bool(confident)}


# ── OMDb episode plots ───────────────────────────────────────────────────────
# OMDb (IMDb data) gives one plot per episode request, so a series is fetched once in the background and saved
# to a file; later calls read the file.  It is a second wording of each episode's story, useful for matching a
# guide's one-line description when TMDb's summary is worded differently.  The key never leaves the server.
_OMDB_BACKGROUND = True
_omdb_lock = threading.Lock()
_omdb_jobs = {}                       # series key -> {'state': running|done|limit|error, 'done': n, 'total': n, 'error': str}


def _omdb_cache_path():
    return os.path.join(BASE_DIR, 'omdb_episodes_cache.json')


def _omdb_read_cache():
    try:
        with open(_omdb_cache_path(), encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _omdb_write_cache(cache):
    tmp = _omdb_cache_path() + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(cache, handle)
    os.replace(tmp, _omdb_cache_path())


OMDB_DAILY_BUDGET = 800                # OMDb's free key allows 1000 requests a day; leave room
_omdb_budget = {'day': '', 'used': 0}


def _omdb_get(params, key):
    from urllib import request as urlreq
    from urllib.parse import urlencode
    today = time.strftime('%Y-%m-%d')
    with _omdb_lock:
        if _omdb_budget['day'] != today:
            _omdb_budget.update({'day': today, 'used': 0})
        if _omdb_budget['used'] >= OMDB_DAILY_BUDGET:
            return {'Response': 'False', 'Error': 'Request limit reached! (daily budget)'}
        _omdb_budget['used'] += 1
    url = 'https://www.omdbapi.com/?' + urlencode(dict(params, apikey=key))
    with urlreq.urlopen(url, timeout=15) as response:
        return json.loads(response.read())


def _omdb_fetch_series(title, key):
    """Fetch (or finish fetching) one series' episode list and plots into the cache file."""
    cache_key = _norm_plex_show(_plex_title_and_year(title)[0])
    clean_title = _plex_title_and_year(title)[0]
    job = _omdb_jobs.setdefault(cache_key, {})
    job.update({'state': 'running', 'done': 0, 'total': 0, 'error': ''})
    try:
        with _omdb_lock:
            cache = _omdb_read_cache()
        entry = cache.get(cache_key) or {}
        if not entry.get('imdb_id'):
            found = _omdb_get({'t': clean_title, 'type': 'series'}, key)
            if str(found.get('Response')) != 'True':
                job.update({'state': 'limit' if 'limit' in str(found.get('Error', '')).lower() else 'error',
                            'error': str(found.get('Error', 'not found'))[:80]})
                return
            entry = {'imdb_id': found.get('imdbID', ''), 'title': found.get('Title', clean_title),
                     'premiered': str(found.get('Year', ''))[:4], 'seasons': int(found.get('totalSeasons') or 0),
                     'episodes': []}
        have = {(e['season'], e['number']): e for e in entry.get('episodes', [])}
        for season in range(1, entry['seasons'] + 1):                       # pass 1: the episode lists
            listing = _omdb_get({'i': entry['imdb_id'], 'Season': str(season)}, key)
            if str(listing.get('Response')) != 'True':
                job.update({'state': 'limit' if 'limit' in str(listing.get('Error', '')).lower() else 'error',
                            'error': str(listing.get('Error', ''))[:80]})
                break
            for ep in listing.get('Episodes', []):
                try:
                    number = int(ep.get('Episode'))
                except (TypeError, ValueError):
                    continue
                have.setdefault((season, number), {'season': season, 'number': number, 'name': ep.get('Title', ''),
                                                    'imdb_id': ep.get('imdbID', ''), 'summary': ''})
        episodes = sorted(have.values(), key=lambda e: (e['season'], e['number']))
        entry['episodes'] = episodes
        job['total'] = len(episodes)
        if job['state'] != 'running':                                       # the lists were cut short: keep what we have
            with _omdb_lock:
                cache = _omdb_read_cache(); cache[cache_key] = entry; _omdb_write_cache(cache)
            return
        for index, ep in enumerate(episodes, 1):                           # pass 2: each episode's plot
            job['done'] = index
            if ep.get('summary') or not ep.get('imdb_id'):
                continue
            detail = _omdb_get({'i': ep['imdb_id'], 'plot': 'full'}, key)
            if str(detail.get('Response')) != 'True':
                job.update({'state': 'limit' if 'limit' in str(detail.get('Error', '')).lower() else 'error',
                            'error': str(detail.get('Error', ''))[:80]})
                break
            plot = str(detail.get('Plot', '') or '')
            ep['summary'] = '' if plot == 'N/A' else plot
            if index % 10 == 0:
                with _omdb_lock:
                    cache = _omdb_read_cache(); cache[cache_key] = entry; _omdb_write_cache(cache)
        with _omdb_lock:
            cache = _omdb_read_cache(); cache[cache_key] = entry; _omdb_write_cache(cache)
        if job['state'] == 'running':
            job['state'] = 'done'
    except Exception as exc:
        job.update({'state': 'error', 'error': type(exc).__name__})          # a message could carry the key


@app.route('/epg-web/api/omdb-episodes')
def api_omdb_episodes():
    """A series' episodes with OMDb plots.  First call starts a background fetch; poll until status is done."""
    title = str(request.args.get('title', '') or '').strip()
    if not title:
        return jsonify({'error': 'title is required'}), 400
    key = str(load_config().get('omdb_key', '') or '')
    if not key:
        return jsonify({'error': 'No OMDb key is configured on the dashboard.'}), 503
    cache_key = _norm_plex_show(_plex_title_and_year(title)[0])
    job = _omdb_jobs.get(cache_key, {})
    cached = _omdb_read_cache().get(cache_key) or {}
    complete = bool(cached.get('episodes')) and all(e.get('summary') or not e.get('imdb_id') for e in cached['episodes'])
    if job.get('state') != 'running' and not complete and job.get('state') not in ('limit', 'error'):
        if _OMDB_BACKGROUND:
            threading.Thread(target=_omdb_fetch_series, args=(title, key), daemon=True).start()
            job = {'state': 'running', 'done': 0, 'total': 0}
        else:
            _omdb_fetch_series(title, key)
            job = _omdb_jobs.get(cache_key, {})
            cached = _omdb_read_cache().get(cache_key) or {}
    state = 'done' if complete else job.get('state', 'running')
    return jsonify({'status': state, 'done': job.get('done', 0), 'total': job.get('total', 0),
                    'error': job.get('error', ''), 'premiered': cached.get('premiered', ''),
                    'episodes': cached.get('episodes', [])})


def _fetch_tmdb_series(clean_title, tmdb_key):
    """(data, error, status) for a series' episodes from TMDb.  The key is in the URL, so errors name only the kind."""
    from urllib import request as urlreq
    from urllib.parse import quote
    cache_key = _norm_plex_show(clean_title)

    def get(url):
        with urlreq.urlopen(url, timeout=10) as response:
            return json.loads(response.read())
    try:
        results = get(f'https://api.themoviedb.org/3/search/tv?api_key={tmdb_key}&query={quote(clean_title)}').get('results', [])
        exact = next((item for item in results if _norm_plex_show(item.get('name', '')) == cache_key), None)
        if not exact or not exact.get('id'):
            return None, f'TMDb has no series named "{clean_title}".', 404
        details = get(f'https://api.themoviedb.org/3/tv/{exact["id"]}?api_key={tmdb_key}')
        episodes = []
        for season in details.get('seasons', []):
            number = int(season.get('season_number') or 0)
            if number <= 0:
                continue
            data = get(f'https://api.themoviedb.org/3/tv/{exact["id"]}/season/{number}?api_key={tmdb_key}')
            for episode in data.get('episodes', []):
                episodes.append({'season': number, 'number': episode.get('episode_number'),
                                 'name': episode.get('name') or '', 'summary': episode.get('overview') or ''})
    except Exception as exc:
        return None, f'TMDb lookup failed ({type(exc).__name__}).', 502
    return {'title': clean_title, 'premiered': str(details.get('first_air_date') or '')[:4], 'episodes': episodes}, '', 200


@app.route('/epg-web/api/tmdb-episodes')
def api_tmdb_episodes():
    """Every episode of a series (season, number, name, overview) from TMDb, using the server's key."""
    title = str(request.args.get('title', '') or '').strip()
    if not title:
        return jsonify({'error': 'title is required'}), 400
    tmdb_key = load_config().get('tmdb_key', '')
    if not tmdb_key:
        return jsonify({'error': 'No TMDb key is configured on the dashboard.'}), 503
    clean_title, _year = _plex_title_and_year(title)
    cache_key = _norm_plex_show(clean_title)
    cached = _tmdb_episode_cache.get(cache_key)
    if cached and time.time() - cached['at'] < 86400:
        return jsonify(cached['data'])
    data, error, status = _fetch_tmdb_series(clean_title, tmdb_key)
    if error:
        return jsonify({'error': error}), status
    _tmdb_episode_cache[cache_key] = {'at': time.time(), 'data': data}
    return jsonify(data)


@app.route('/epg-web/api/guide-descriptions')
def api_guide_descriptions():
    """Plot lines the guide holds for one title, so an episode can be identified by its summary."""
    title = str(request.args.get('title', '') or '').strip()
    if not title:
        return jsonify({'error': 'title is required'}), 400
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=3)
        rows = conn.execute(
            'SELECT start_utc, channel_name, desc FROM guide WHERE lower(title)=lower(?) '
            'AND desc IS NOT NULL AND desc != ? ORDER BY start_utc',
            (title, '')).fetchall()
        conn.close()
    except sqlite3.Error as exc:
        return jsonify({'error': str(exc)}), 500
    airings = []
    try:
        known_conn = sqlite3.connect(_guide_db_path(), timeout=3)
    except sqlite3.Error:
        known_conn = None
    for start_utc, channel, desc in rows:
        try:
            ts = datetime.strptime(start_utc, '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        item = {'start_ts': ts, 'channel': channel, 'desc': desc}
        known = _guide_known_episode(known_conn, title, desc) if known_conn else None
        if known:                                       # the same text is on a numbered airing elsewhere: no guessing needed
            item['episode'] = {'season': known['season'], 'number': known['number'], 'name': known['name']}
        airings.append(item)
    if known_conn:
        known_conn.close()
    return jsonify({'title': title, 'airings': airings})


def _favorite_rows_without_data(channels, present_ids, allowed_ids, ch_filter, ch_id_filter, hide_foreign, hide_adult):
    """Starred channels with nothing in the window, shown as empty "No guide data" rows so an expired one is visible.

    When the guide is focused on one channel (a click on its name, ``ch_id``) or searched by name, only that match
    may appear: the other starred channels must not come back as empty rows.
    """
    rows = []
    for c in channels:
        if c['id'] not in allowed_ids or c['id'] in present_ids:
            continue
        if ch_id_filter and c['id'].lower() != ch_id_filter:
            continue
        if hide_foreign and _is_non_english_channel(c.get('name', ''), c.get('language', '')):
            continue
        if hide_adult and _is_adult_channel(c.get('name', '')):
            continue
        if ch_filter and ch_filter not in c['name'].lower():
            continue
        rows.append(dict(c, no_data=True))
    return rows


PLEX_GAP_PROBES_PER_REQUEST = 12       # Plex files read per guide request when comparing quality; the answers are cached


def _plex_gap_airings(progs, plex_index, episode_keys, quality_by_id, specs_for):
    """The airings worth recording for Plex: not in Plex yet, or a film whose Plex copy is worse than this channel's picture.

    Returns ``(kept airings, how many Plex films could not be compared yet)``.  A numbered episode counts as in Plex when
    its season and episode are there; a film (or any airing without numbers) when a Plex folder has that title, and that
    year if the guide gives one.  An airing with no numbers of a show that is in Plex is left out (the episode is not
    known, so it cannot be called new).  A film that is in Plex is kept only when the channel's sampled picture is better
    by the same rule the recorder uses (``quality_decision``: resolution, then frame rate); ``specs_for(title, year)`` gives
    the Plex file's specs (None when not looked at yet), and a film whose picture is not known is left out.
    """
    from recording_agent import quality_decision
    movies, versions, shows = plex_index.get('movies', set()), plex_index.get('movie_versions', set()), plex_index.get('shows', set())
    kept, unchecked = [], 0
    for p in progs:
        key = _norm_plex_show(p.get('title', ''))
        if p.get('season_num') is not None and p.get('episode_num') is not None:
            if f"{key}|{int(p['season_num'])}|{int(p['episode_num'])}" not in episode_keys:
                kept.append(p)
            continue
        year = _clean_year(p.get('year', '')) or _plex_title_and_year(p.get('title', ''))[1]
        in_plex = ((key, year) in versions) if year else (key in movies)
        if not in_plex:
            if key not in shows:
                kept.append(p)               # not a film in Plex, and not a show we have: new
            continue
        sample = quality_by_id.get(p['channel_id']) or {}
        if not sample.get('height'):
            continue
        specs = specs_for(p.get('title', ''), year)
        if specs is None:
            unchecked += 1
            continue
        if not specs.get('found') or not specs.get('height'):
            continue
        existing = {'width': specs.get('width') or 0, 'height': specs.get('height') or 0,
                    'fps': float(specs.get('fps') or 0)}
        incoming = {'width': sample.get('width') or 0, 'height': sample.get('height') or 0,
                    'fps': float(sample.get('fps') or 0)}
        if quality_decision(existing, incoming)[0]:
            kept.append(p)
    return kept, unchecked


def _active_booking_windows():
    """Active bookings as dicts (channel_id, start_ts, stop_ts, provider), for deciding which airings would clash."""
    eaglecast_active = ('queued', 'scheduled', 'agent_claimed', 'preflight', 'waiting', 'recording', 'converting',
                        'awaiting_transfer', 'transferring')
    now = time.time()
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=2)
        conn.execute('PRAGMA busy_timeout=2000')
        rows = conn.execute("SELECT channel_id, start_ts, stop_ts, COALESCE(stream_provider,'primestreams'), status "
                            "FROM recordings WHERE stop_ts>? AND status IN ({})".format(','.join('?' * len(eaglecast_active))),
                            [now] + list(eaglecast_active)).fetchall()
        conn.close()
    except sqlite3.Error:
        return []
    return [{'channel_id': str(r[0] or ''), 'start_ts': float(r[1] or 0), 'stop_ts': float(r[2] or 0),
             'provider': r[3], 'status': r[4]} for r in rows]


def _free_airings(progs, bookings, eagle_channels, ps_channels, ps_limit=1, eagle_expiry=None, now=None,
                  eagle_usable=True, ps_usable=True):
    """The airings that could be recorded without a clash, as a list (the guide's "only what I can record" view).

    An airing is free when its channel is carried by a provider whose connection(s) are not all booked during the
    airing: Eaglecast (one connection, and only up to its end date) or PrimeStreams (``ps_limit`` connections).  An
    airing that already has a booking of its own stays in the list, since it is not a clash.  An airing that is over is
    left out.  ``bookings`` are the active ones from ``_active_booking_windows`` with channel ids already in the same
    form as the airings'.
    """
    now = time.time() if now is None else now
    eagle_busy = [(b['start_ts'], b['stop_ts']) for b in bookings if b['provider'] == 'eaglecast']
    ps_busy = [(b['start_ts'], b['stop_ts']) for b in bookings
               if b['provider'] != 'eaglecast' and b.get('status') in ('queued', 'scheduled', 'agent_claimed',
                                                                         'preflight', 'waiting', 'recording')]
    out = []
    for p in progs:
        start, stop, cid = float(p['start_ts']), float(p['stop_ts']), p['channel_id']
        if stop <= now:
            continue
        if any(b['channel_id'] == cid and b['start_ts'] < stop and b['stop_ts'] > start
               and abs(b['start_ts'] - start) <= 120 for b in bookings):
            out.append(p)               # already booked: not a clash
            continue
        eagle_ok = (eagle_usable and cid in eagle_channels and not (eagle_expiry and stop > eagle_expiry)
                    and not any(bs < stop and be > start for bs, be in eagle_busy))
        ps_ok = (ps_usable and cid in ps_channels
                 and sum(1 for bs, be in ps_busy if bs < stop and be > start) < max(1, ps_limit))
        if eagle_ok or ps_ok:
            out.append(p)
    return out


@app.route('/epg-web/api/guide')
def api_guide():
    """Return programmes in a time window for the grid."""
    if not _epg['programmes']:
        return jsonify({'error': 'Guide not loaded'}), 400
    cfg     = load_config()
    from zoneinfo import ZoneInfo
    local_tz = ZoneInfo(cfg.get('timezone','America/New_York'))

    # window_start = query param or now rounded to hour
    ws_param = request.args.get('start')
    if ws_param:
        try:
            ws = datetime.fromisoformat(ws_param).astimezone(timezone.utc)
        except Exception:
            ws = datetime.now(timezone.utc)
    else:
        now = datetime.now(local_tz)
        ws = now.replace(minute=0, second=0, microsecond=0).astimezone(timezone.utc)

    hours  = int(request.args.get('hours', 4))
    we     = ws + timedelta(hours=hours)
    ws_ts  = ws.timestamp()
    we_ts  = we.timestamp()

    ch_filter  = request.args.get('ch', '').lower()
    ch_id_filter = request.args.get('ch_id', '').lower()  # exact channel_id match from search
    fav_only   = request.args.get('fav', '0') == '1'
    movie_only = request.args.get('movie', '0') == '1'
    # ``ps`` is the legacy query name for the combined playable-source view:
    # PrimeStreams plus verified Eaglecast mappings.
    ps_only    = request.args.get('ps',  '0') == '1'
    eagle_only = request.args.get('eagle', '0') == '1'
    eagle_movie_only = request.args.get('eagle_movie', '0') == '1'
    content_filter = request.args.get('content', 'all').lower()
    valid_content_filters = {
        'all', 'sports', 'sports_football', 'sports_basketball', 'sports_baseball',
        'sports_golf', 'sports_hockey', 'sports_soccer', 'sports_tennis', 'sports_racing',
        'premium_movies', 'movies', 'news', 'tv', 'docs', 'reality', 'non_english', 'adult', 'local',
    }
    if content_filter not in valid_content_filters:
        content_filter = 'all'
    eagle_only = eagle_only or eagle_movie_only
    ps_episode_only = request.args.get('ps_episode', '0') == '1'
    sd_only    = request.args.get('sd',  '0') == '1'
    hide_sd_duplicates = request.args.get('hide_sd', '1') != '0'
    hide_foreign = request.args.get('hide_foreign', '0') == '1'
    free_only = request.args.get('free', '0') == '1'       # only airings that could be recorded without a clash
    plex_gap_only = request.args.get('plex_gap', '0') == '1'   # only airings not in Plex, or better than the Plex copy
    hide_adult = _hide_adult_for_request()
    ps_only = ps_only or ps_episode_only

    # Build allowed channel set from Movies.db if filtering
    allowed_ch_ids = None
    guide_db_path  = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    movies_db_path = cfg.get('db_path', '/Volumes/EPG/Movies.db')
    try:
        gconn = sqlite3.connect(guide_db_path)
        guide_favorites = {r[0] for r in gconn.execute(
            'SELECT channel_id FROM channel_favorites WHERE favorite=1'
        ).fetchall()}
        gconn.close()
    except Exception:
        guide_favorites = set()
    movie_favorites = set()
    if fav_only or movie_only or ps_only or eagle_only:
        if eagle_only:
            allowed_ch_ids = get_eaglecast_channel_ids(guide_db_path)
            if eagle_movie_only:
                # Do not rely on the broad provider category here: it has
                # incorrectly classified channels such as FOX Soccer Plus as
                # movie channels.  This is deliberately the clean premium
                # group only — commercial movie networks such as FXM belong
                # in Eaglecast All, not Eaglecast Premium Movies.
                guide_names = {str(c.get('id') or ''): str(c.get('name') or '')
                               for c in _epg.get('channels', [])}
                allowed_ch_ids = {
                    channel_id for channel_id in allowed_ch_ids
                    if _is_premium_movie_channel(guide_names.get(str(channel_id), ''))
                }
        elif ps_only and not fav_only and not movie_only:
            allowed_ch_ids = get_recordable_channel_ids(guide_db_path, movies_db_path)
        else:
            # Get the display names of favorite/movie channels from guide.db
            # by looking up what name each Movies.db guide_channel appears as
            where_parts = []
            if fav_only:   where_parts.append('favorite = 1')
            if movie_only: where_parts.append('is_movie_channel = 1')
            where = (' AND '.join(where_parts) + ' AND ' if where_parts else '') + \
                    'guide_channel IS NOT NULL AND guide_channel != ""'
            rows = db_rows(f'SELECT guide_channel, nickname, sd_station_id FROM channels WHERE {where}')
            direct_ids = {r['guide_channel'] for r in rows}
            if fav_only:
                # Schedule Direct uses numeric station IDs while the older
                # PrimeStreams guide used domain-style IDs (for example
                # ``cinemax.us``).  Prefer the current numeric SD IDs for a
                # favorite whenever the channel name matches; otherwise the
                # guide would show the retired ID as an empty "No guide data"
                # row even though Cinemax/HBO data is present right beside it.
                ids_by_name = {}
                for channel in _epg.get('channels', []):
                    ids_by_name.setdefault(_channel_match_base(channel.get('name', '')), []).append(channel['id'])
                known_guide_ids = {str(c['id']) for c in _epg.get('channels', [])}
                resolved_favorites = set()
                for row in rows:
                    # Prefer the concrete Schedules Direct station identity
                    # saved for this stream over a broad display-name match.
                    # Several unrelated sources can be labelled identically
                    # (notably HBO Hits), and treating every matching number
                    # as one favorite row overlays their different schedules.
                    station_id = re.sub(r'^sd\.', '', str(row.get('sd_station_id') or ''), flags=re.I)
                    if station_id and station_id in known_guide_ids:
                        resolved_favorites.add(station_id)
                        continue
                    key = _channel_match_base(row.get('nickname') or row['guide_channel'])
                    candidates = ids_by_name.get(key, [])
                    numeric = [channel_id for channel_id in candidates if str(channel_id).isdigit()]
                    resolved_favorites.update(numeric or candidates or [row['guide_channel']])
                movie_favorites = set(resolved_favorites)
                allowed_ch_ids = set(resolved_favorites) | guide_favorites
            else:
                allowed_ch_ids = set(direct_ids)
    elif guide_favorites:
        # Needed only to annotate normal guide rows with their star state.
        movie_favorites = set()

    if content_filter == 'premium_movies':
        # This is deliberately a channel group, rather than a title/category
        # search: it gives the familiar premium-movie-network view regardless
        # of a supplier's individual programme tag.
        premium_ids = {
            str(channel.get('id') or '') for channel in _epg.get('channels', [])
            if _is_premium_movie_channel(str(channel.get('name') or ''))
        }
        allowed_ch_ids = premium_ids if allowed_ch_ids is None else allowed_ch_ids & premium_ids

    if not movie_favorites:
        movie_favorites = {r['guide_channel'] for r in db_rows(
            'SELECT guide_channel FROM channels WHERE favorite=1 AND guide_channel IS NOT NULL'
        )}

    # For SD-only: channels NOT in Movies.db (no stream_id)
    excluded_ch_ids = None
    if sd_only:
        rows = db_rows('SELECT guide_channel FROM channels WHERE guide_channel IS NOT NULL AND guide_channel != ""')
        excluded_ch_ids = {r['guide_channel'] for r in rows}

    # Collect only the requested window.  The complete guide has millions of
    # rows; walking every programme on each browser refresh caused the grid to
    # remain blank while a sports/date filter was loading.  The listings are
    # ordered by start time, so a binary-search slice is enough.  Start one
    # day early to retain long live sports events that began before the window.
    all_programmes = _epg['programmes']
    starts = _epg.get('programme_starts') or []
    if len(starts) == len(all_programmes):
        lo = bisect_left(starts, ws_ts - 86400)
        hi = bisect_left(starts, we_ts)
        window_programmes = all_programmes[lo:hi]
    else:
        # Defensive fallback for an in-progress first load on an older cache.
        window_programmes = all_programmes

    # Collect channels present in window
    ch_set = set()
    progs_in_window = []
    for p in window_programmes:
        if p['stop_ts'] <= ws_ts or p['start_ts'] >= we_ts:
            continue
        if allowed_ch_ids is not None and p['channel_id'] not in allowed_ch_ids:
            continue
        if ps_episode_only and (p.get('season_num') is None or p.get('episode_num') is None):
            continue
        if excluded_ch_ids is not None and p['channel_id'] in excluded_ch_ids:
            continue
        if ch_id_filter and p['channel_id'].lower() != ch_id_filter:
            continue
        if not ch_id_filter and ch_filter and ch_filter not in p['channel'].lower():
            continue
        if not _guide_program_matches_content(p, content_filter):
            continue
        ch_set.add(p['channel_id'])
        progs_in_window.append({
            'title':         p['title'],
            'channel_id':    p['channel_id'],
            'channel':       p['channel'],
            'start_ts':      p['start_ts'],
            'stop_ts':       p['stop_ts'],
            'start_fmt':     p['start_fmt'],
            'stop_fmt':      p['stop_fmt'],
            'desc':          p['desc'],
            'category':      p['category'],
            'episode_title': p.get('episode_title', ''),
            'season_num':    p.get('season_num'),
            'episode_num':   p.get('episode_num'),
            'prog_type':     p.get('prog_type', ''),
            'year':          p.get('year', ''),
        })

    # Deduplicate channels with the same name — merge SD + primestreams rows into one
    # Prefer the primestreams XML channel_id (non-numeric) as canonical
    import re as _re5
    name_to_canonical = {}   # normalised name → canonical channel_id
    id_to_canonical   = {}   # any channel_id → canonical channel_id

    ordered_channels_raw = [c for c in _epg['channels'] if c['id'] in ch_set]
    if ch_id_filter:
        ordered_channels_raw = [c for c in ordered_channels_raw if c['id'].lower() == ch_id_filter]
    elif ch_filter:
        ordered_channels_raw = [c for c in ordered_channels_raw if ch_filter in c['name'].lower()]

    # How many channels each switch hides, for the counts beside the checkboxes.
    hidden_counts = {
        'non_english': sum(1 for c in ordered_channels_raw if _is_non_english_channel(c.get('name', ''), c.get('language', ''))),
        'adult': sum(1 for c in ordered_channels_raw if _is_adult_channel(c.get('name', ''))),
    }
    # The two "only" views show exactly what the switches hide, in the normal grid.
    if content_filter == 'local':
        local_zip = re.sub(r'\D', '', request.args.get('local_zip', '') or '')[:5] or DEFAULT_LOCAL_ZIP
        local_signs = _local_call_signs_for_zip(local_zip)
        if local_signs is None:
            return jsonify({'error': 'Could not find the local stations for ZIP ' + local_zip + '. Check the ZIP code, or try again.', 'local_failed': True})
        keep = {c['id'] for c in ordered_channels_raw if _is_local_channel(c.get('name', ''), local_signs, 'cincinnati' if local_zip == DEFAULT_LOCAL_ZIP else '')}
        ordered_channels_raw = [c for c in ordered_channels_raw if c['id'] in keep]
        progs_in_window = [p for p in progs_in_window if p['channel_id'] in keep]
    elif content_filter == 'non_english':
        hide_foreign = False
        keep = {c['id'] for c in ordered_channels_raw if _is_non_english_channel(c.get('name', ''), c.get('language', ''))}
        ordered_channels_raw = [c for c in ordered_channels_raw if c['id'] in keep]
        progs_in_window = [p for p in progs_in_window if p['channel_id'] in keep]
    elif content_filter == 'adult':
        if not _adult_may_be_shown():
            return jsonify({'error': 'Adult content is locked. Enter the adult password to see it.', 'adult_locked': True})
        hide_adult = False
        adult_named = {c['id'] for c in ordered_channels_raw if _is_adult_channel(c.get('name', ''))}
        progs_in_window = [p for p in progs_in_window
                           if p['channel_id'] in adult_named or _is_adult_programme(p.get('category'))]
        keep = adult_named | {p['channel_id'] for p in progs_in_window}
        ordered_channels_raw = [c for c in ordered_channels_raw if c['id'] in keep]
    # The Hide non-English switch drops clearly non-English channels and everything on them.
    if hide_foreign:
        foreign_ids = {c['id'] for c in ordered_channels_raw
                       if _is_non_english_channel(c.get('name', ''), c.get('language', ''))}
        if foreign_ids:
            ordered_channels_raw = [c for c in ordered_channels_raw if c['id'] not in foreign_ids]
            progs_in_window = [p for p in progs_in_window if p['channel_id'] not in foreign_ids]

    # Hide adult drops adult channels, and any programme tagged "Adults only" on other channels.
    if hide_adult:
        adult_ids = {c['id'] for c in ordered_channels_raw if _is_adult_channel(c.get('name', ''))}
        if adult_ids:
            ordered_channels_raw = [c for c in ordered_channels_raw if c['id'] not in adult_ids]
        progs_in_window = [p for p in progs_in_window
                           if p['channel_id'] not in adult_ids and not _is_adult_programme(p.get('category'))]

    # Keep just one quality-labelled duplicate (plain/HD/SD) while preserving
    # distinct geographic variants such as East, West, and Pacific.
    if hide_sd_duplicates and not sd_only:
        quality_by_base = {}
        hidden_quality_ids = set()
        for channel in ordered_channels_raw:
            base = _quality_duplicate_channel_key(channel['name'])
            is_quality_variant = _is_quality_variant_channel_name(channel['name'])
            if base in quality_by_base and (is_quality_variant or quality_by_base[base]):
                hidden_quality_ids.add(channel['id'])
            else:
                quality_by_base[base] = is_quality_variant
        if hidden_quality_ids:
            ordered_channels_raw = [c for c in ordered_channels_raw if c['id'] not in hidden_quality_ids]
            progs_in_window = [p for p in progs_in_window if p['channel_id'] not in hidden_quality_ids]

    # Source/channel views retain empty rows so an expired guide is visible.
    # A programme-content view (Sports, News, etc.) must not do that: an empty
    # premium movie row is not evidence that it carries sports, and was making
    # the filtered guide look broken while the background guide load ran.
    # Eaglecast All is a usable programme guide, not an inventory dump.  A
    # mapped live feed without a listing cannot be scheduled from this grid,
    # so keep it out of the normal view rather than filling the screen with
    # hundreds of "No guide data" rows.  Other filtered views retain their
    # empty rows to make an expired favourite/source visible.
    if (allowed_ch_ids is not None and not eagle_only
            and content_filter in {'all', 'premium_movies'}):
        ordered_channels_raw.extend(_favorite_rows_without_data(
            _epg['channels'], {c['id'] for c in ordered_channels_raw}, allowed_ch_ids,
            ch_filter, ch_id_filter, hide_foreign, hide_adult))

    # A legacy XMLTV ID (for example ``axstv.us``) can retain an old provider
    # map after its current Schedules Direct numeric counterpart has taken
    # over.  Never show that empty legacy row beside a live, scheduled row
    # with the same channel name; it is duplicate clutter, not a missing
    # channel or an unavailable Eaglecast source.
    active_channel_keys = {
        _channel_match_base(c.get('name', '')) for c in ordered_channels_raw
        if not c.get('no_data')
    }
    ordered_channels_raw = [
        c for c in ordered_channels_raw
        if not c.get('no_data')
        or _channel_match_base(c.get('name', '')) not in active_channel_keys
    ]

    if hide_sd_duplicates and not sd_only:
        quality_by_base = {}
        hidden_quality_ids = set()
        for channel in ordered_channels_raw:
            base = _quality_duplicate_channel_key(channel['name'])
            is_quality_variant = _is_quality_variant_channel_name(channel['name'])
            if base in quality_by_base and (is_quality_variant or quality_by_base[base]):
                hidden_quality_ids.add(channel['id'])
            else:
                quality_by_base[base] = is_quality_variant
        if hidden_quality_ids:
            ordered_channels_raw = [c for c in ordered_channels_raw if c['id'] not in hidden_quality_ids]
            progs_in_window = [p for p in progs_in_window if p['channel_id'] not in hidden_quality_ids]

    for c in ordered_channels_raw:
        norm = _re5.sub(r'[^a-z0-9]', '', c['name'].lower())
        if norm not in name_to_canonical:
            name_to_canonical[norm] = c['id']   # first seen becomes canonical
        # Prefer domain-style id (non-numeric) as canonical
        if c['id'].replace('.','').replace('_','').isalpha() or '.' in c['id']:
            name_to_canonical[norm] = c['id']
        id_to_canonical[c['id']] = name_to_canonical[norm]

    # Remap programme channel_ids to canonical and dedupe channel list
    for prog in progs_in_window:
        canon = id_to_canonical.get(prog['channel_id'], prog['channel_id'])
        prog['channel_id'] = canon

    reliability_by_id = _channel_recording_reliability()
    seen_ids = set()
    ordered_channels = []
    for c in ordered_channels_raw:
        canon = id_to_canonical.get(c['id'], c['id'])
        if canon in seen_ids:
            continue
        seen_ids.add(canon)
        reliability = (reliability_by_id.get(canon)
                       or reliability_by_id.get(c['id'])
                       or {})
        ordered_channels.append({
            'id': canon, 'name': c['name'], 'icon': c.get('icon',''),
            'no_data': c.get('no_data', False),
            'favorite': canon in guide_favorites or canon in movie_favorites,
            'reliability': reliability,
        })

    if fav_only:
        _sort_favorite_channels(ordered_channels)
        for channel in ordered_channels:
            channel['favorite_group'] = (
                'Premium favorites' if _is_premium_favorite_channel(channel['name'])
                else 'Other favorites'
            )

    if free_only:
        try:
            eagle_ids_now = {id_to_canonical.get(c, c) for c in get_eaglecast_channel_ids(guide_db_path)}
            ps_ids_now = {id_to_canonical.get(c, c) for c in get_ps_channel_ids(guide_db_path, movies_db_path)}
            bookings_now = [dict(b, channel_id=id_to_canonical.get(b['channel_id'], b['channel_id']))
                            for b in _active_booking_windows()]
            health = _primestreams_health()
            expiry_now = _eaglecast_expiry()[0]
            progs_in_window = _free_airings(
                [p for p in progs_in_window if not _is_foreign_recording_feed(p.get('channel', ''))],
                bookings_now, eagle_ids_now, ps_ids_now, _primestreams_max_connections(), expiry_now,
                eagle_usable=_eaglecast_enabled(),
                ps_usable=_primestreams_enabled() and health.get('state') not in ('inactive', 'refused'))
            left = {p['channel_id'] for p in progs_in_window}
            ordered_channels = [c for c in ordered_channels if c['id'] in left]      # no empty rows in this view
        except Exception as exc:
            print(f'[guide] could not work out which airings are free: {exc}')
    plex_unchecked = 0
    if plex_gap_only:
        try:
            quality_early = {}
            qconn = sqlite3.connect(guide_db_path)
            qconn.row_factory = sqlite3.Row
            for row in qconn.execute('SELECT channel_id,width,height,fps FROM channel_stream_quality WHERE height > 0'):
                quality_early[id_to_canonical.get(row['channel_id'], row['channel_id'])] = dict(row)
            qconn.close()
            budget = [PLEX_GAP_PROBES_PER_REQUEST]

            def specs_for(title, year):
                cached = _plex_copy_specs(title, year, probe=False)
                if cached is not None:
                    return cached
                if budget[0] <= 0:
                    return None
                budget[0] -= 1
                return _plex_copy_specs(title, year, probe=True)
            progs_in_window, plex_unchecked = _plex_gap_airings(
                progs_in_window, _plex_wanted_title_index(), _plex_episode_keys(_plex_tv_path(cfg)), quality_early, specs_for)
            left = {p['channel_id'] for p in progs_in_window}
            ordered_channels = [c for c in ordered_channels if c['id'] in left]      # no empty rows in this view
        except Exception as exc:
            print(f'[guide] could not work out which airings are missing from Plex: {exc}')
    ch_offset = int(request.args.get('ch_offset', 0))
    ch_cap    = 200
    total_ch  = len(ordered_channels)
    page_chs  = ordered_channels[ch_offset:ch_offset + ch_cap]
    # Mark channels that can be recorded, without exposing their stream URLs.
    eaglecast_display_ids = set()
    try:
        source_recordable = get_recordable_channel_ids(guide_db_path, movies_db_path)
        recordable_ids = {id_to_canonical.get(channel_id, channel_id)
                          for channel_id in source_recordable}
        eaglecast_ids = {id_to_canonical.get(channel_id, channel_id)
                         for channel_id in get_eaglecast_channel_ids(guide_db_path)}
        eaglecast_display_ids = set(eaglecast_ids)
        quality_by_id = {}
        try:
            qconn = sqlite3.connect(guide_db_path)
            qconn.row_factory = sqlite3.Row
            for row in qconn.execute('''SELECT channel_id,width,height,fps,video_codec,
                                        audio_codec,audio_channels,bitrate,sampled_at
                                        FROM channel_stream_quality WHERE height > 0'''):
                quality_by_id[id_to_canonical.get(row['channel_id'], row['channel_id'])] = dict(row)
            qconn.close()
        except Exception:
            pass
        for prog in progs_in_window:
            # Never offer a record action on an explicitly non-English feed.
            # The server below enforces the same rule so a stale browser cannot
            # bypass it.
            prog['can_record'] = (prog['channel_id'] in recordable_ids
                                  and not _is_foreign_recording_feed(prog.get('channel_name', '')))
            prog['can_play'] = prog['channel_id'] in recordable_ids
            prog['stream_provider'] = ('eaglecast' if prog['channel_id'] in eaglecast_ids
                                       else 'primestreams') if prog['can_record'] else ''
            if prog['can_record'] and prog['channel_id'] in quality_by_id:
                prog['stream_quality'] = quality_by_id[prog['channel_id']]
    except Exception:
        for prog in progs_in_window:
            prog['can_record'] = False
            prog['can_play'] = False

    return jsonify({
        'window_start': ws.astimezone(local_tz).isoformat(),
        'window_end':   we.astimezone(local_tz).isoformat(),
        'hidden_counts': hidden_counts,
        'window_start_ts': ws_ts,
        'window_end_ts':   we_ts,
        'hours':        hours,
        'channels':     page_chs,
        'total_channels': total_ch,
        'ch_offset':    ch_offset,
        'eaglecast_channel_ids': sorted(eaglecast_display_ids),
        'plex_unchecked': plex_unchecked,
        'programmes':   progs_in_window,
    })

@app.route('/epg-web/api/search')
def api_search():
    """Search channels and current/upcoming programs in guide.db."""
    q       = request.args.get('q', '').strip()
    ep_q    = request.args.get('episode', '').strip()  # optional episode title filter
    if len(q) < 2:
        return jsonify({'channels': [], 'programs': []})
    cfg      = load_config()
    db_path  = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    from zoneinfo import ZoneInfo
    local_tz = ZoneInfo(cfg.get('timezone', 'America/New_York'))
    now_utc  = datetime.now(timezone.utc)
    now_str  = now_utc.strftime('%Y%m%d%H%M%S')
    like      = f'%{q}%'          # substring match (for channels)
    like_word = [f'{q}%', f'% {q}%']  # word-boundary: starts title OR follows a space
    results  = {'channels': [], 'programs': []}
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row

        # Get channel_ids that have a PrimeStreams stream (uses name-based fallback matching)
        playable_ids = get_recordable_channel_ids(db_path, cfg.get('db_path', '/Volumes/EPG/Movies.db'))

        # Channel name matches (only channels with current/future programming AND a playable stream)
        ch_rows = conn.execute('''
            SELECT DISTINCT g.channel_id, g.channel_name
            FROM guide g
            WHERE g.channel_name LIKE ? AND g.end_utc > ?
            ORDER BY g.channel_name LIMIT 40
        ''', (like, now_str)).fetchall()
        ch_found = {r['channel_id']: {'id': r['channel_id'], 'name': r['channel_name'], 'fav': False}
                    for r in ch_rows if not playable_ids or r['channel_id'] in playable_ids}

        # Also search Movies.db guide_channel names and include favorite status
        try:
            mdb_path = cfg.get('db_path', '/Volumes/EPG/Movies.db')
            mconn = sqlite3.connect(mdb_path)
            mconn.row_factory = sqlite3.Row
            mrows = mconn.execute(
                '''SELECT guide_channel, nickname, favorite, type FROM channels
                   WHERE (guide_channel LIKE ? OR nickname LIKE ?)
                   AND guide_channel IS NOT NULL LIMIT 40''',
                (like, like)
            ).fetchall()
            for mr in mrows:
                gc = mr['guide_channel']
                fav = bool(mr['favorite'])
                nick = mr['nickname'] or ''
                ch_type = mr['type'] or ''
                if gc in ch_found:
                    ch_found[gc]['fav'] = fav
                elif ch_type == '247' and nick:
                    # 24/7 channels have no guide data — use nickname as display name
                    ch_found[gc] = {'id': gc, 'name': nick, 'fav': fav}
                else:
                    grows = conn.execute(
                        'SELECT DISTINCT channel_id, channel_name FROM guide WHERE channel_id=? AND end_utc > ? LIMIT 1',
                        (gc, now_str)
                    ).fetchall()
                    for gr in grows:
                        if gr['channel_id'] not in ch_found:
                            ch_found[gr['channel_id']] = {'id': gr['channel_id'], 'name': gr['channel_name'], 'fav': fav}
            mconn.close()
        except Exception:
            pass

        # Deduplicate by display name — keep favorite if available, else shortest channel_id
        deduped = {}
        for ch in ch_found.values():
            name = ch['name'].upper().strip()
            if name not in deduped or (ch['fav'] and not deduped[name]['fav']) or \
               (ch['fav'] == deduped[name]['fav'] and len(ch['id']) < len(deduped[name]['id'])):
                deduped[name] = ch
        results['channels'] = sorted(deduped.values(), key=lambda x: x['name'])[:20]

        # Program title matches — one row per channel airing it, current/upcoming only
        season_filter = request.args.get('season', '').strip()
        ep_filter     = request.args.get('ep', '').strip()

        extra_where = ''
        params = [like_word[0], like_word[1], like, like, now_str]
        if ep_q:
            extra_where += ' AND (episode_title LIKE ? OR episode_title IS NULL)'
            params.append(f'%{ep_q}%')
        if season_filter:
            extra_where += ' AND (season_num=? OR season_num IS NULL)'
            try: params.append(int(season_filter))
            except ValueError: pass
        if ep_filter:
            extra_where += ' AND (episode_num=? OR episode_num IS NULL)'
            try: params.append(int(ep_filter))
            except ValueError: pass

        prog_rows = conn.execute(f'''
            SELECT title, channel_id, channel_name, start_utc, end_utc, category,
                   episode_title, season_num, episode_num, desc
            FROM guide
            WHERE (title LIKE ? OR title LIKE ? OR episode_title LIKE ? OR desc LIKE ?)
              AND end_utc > ?{extra_where}
            ORDER BY start_utc
            LIMIT 40
        ''', params).fetchall()

        programs = []
        query_folded = q.casefold()
        for r in prog_rows:
            try:
                su = datetime.strptime(r['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
                eu = datetime.strptime(r['end_utc'],   '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
                sl = su.astimezone(local_tz)
                el = eu.astimezone(local_tz)
                on_now = su <= now_utc < eu
                episode_text = r['episode_title'] or ''
                # A team in an episode title is a real matchup; a team only in
                # the long description can be incidental pre-game context.
                matchup = query_folded in (str(r['title'] or '') + ' ' + episode_text).casefold()
                sports_event = _is_sports_listing(r['category'], episode_text)
                matchup_title = episode_text if _TEAM_MATCHUP_RE.match(episode_text) else ''
                programs.append({
                    'title':          r['title'],
                    'display_title':  matchup_title or r['title'],
                    'channel_id':     r['channel_id'],
                    'channel':        r['channel_name'],
                    'channel_name':   r['channel_name'],
                    'start_fmt':    ('ON NOW' if on_now else sl.strftime('%a %-I:%M %p')),
                    'stop_fmt':     el.strftime('%a %-I:%M %p'),
                    'start_ts':     su.timestamp(),
                    'stop_ts':      eu.timestamp(),
                    'category':     r['category'] or '',
                    'desc':         r['desc'] or '',
                    'on_now':       on_now,
                    'episode_title': r['episode_title'] or '',
                    'match_detail': (r['episode_title'] or r['desc'] or '')[:140],
                    'matchup':       matchup,
                    'sports_event':  sports_event,
                    'season_num':   r['season_num'],
                    'episode_num':  r['episode_num'],
                    'has_stream':   r['channel_id'] in playable_ids,
                    'can_play':     r['channel_id'] in playable_ids,
                    'can_record':   r['channel_id'] in playable_ids,
                })
            except Exception:
                continue
        # Deduplicate: one result per (start_utc, channel_name) — prefer PS-streamable
        seen = {}
        for p in programs:
            key = (p['start_ts'], p['channel_name'].upper().strip())
            if key not in seen or (p['has_stream'] and not seen[key]['has_stream']):
                seen[key] = p
        results['programs'] = sorted(seen.values(), key=lambda item: (
            not item.get('matchup', False), item['start_ts']))
        conn.close()
    except Exception as e:
        print(f'[search] {e}')
    if _hide_adult_for_request():
        results['channels'] = [c for c in results['channels'] if not _is_adult_channel(c.get('name', ''))]
        results['programs'] = [p for p in results['programs']
                               if not _is_adult_channel(p.get('channel_name', '')) and not _is_adult_programme(p.get('category'))]
    return jsonify(results)

@app.route('/epg-web/api/sports-teams')
def api_sports_teams():
    """Return the locally learned sports-team catalog for the picker."""
    q = request.args.get('q', '').strip()
    cfg = load_config()
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    try:
        ensure_guide_db(db_path)
        conn = sqlite3.connect(db_path, timeout=10)
        # Populate an older installation the first time the team picker is
        # opened.  Subsequent reads are a fast indexed catalog lookup.
        count = conn.execute('SELECT COUNT(*) FROM sports_team_catalog').fetchone()[0]
        conn.close()
        if not count:
            refresh_sports_team_catalog(db_path)
        conn = sqlite3.connect(db_path, timeout=10)
        if q:
            rows = conn.execute('''SELECT team_name, league_hint FROM sports_team_catalog
                                   WHERE team_name LIKE ?
                                   ORDER BY seen_count DESC, team_name COLLATE NOCASE LIMIT 80''',
                                (f'%{q}%',)).fetchall()
        else:
            rows = conn.execute('''SELECT team_name, league_hint FROM sports_team_catalog
                                   ORDER BY seen_count DESC, team_name COLLATE NOCASE LIMIT 250''').fetchall()
        conn.close()
        return jsonify({'teams': [{'name': r[0], 'sport': r[1] or ''} for r in rows]})
    except Exception as exc:
        print(f'[sports-teams] {exc}')
        return jsonify({'teams': []})

@app.route('/epg-web/api/channel/favorite', methods=['POST'])
def api_toggle_favorite():
    data = request.json or {}
    channel_id = str(data.get('channel_id', '')).strip()
    if not channel_id:
        return jsonify({'error': 'no channel_id'}), 400
    cfg = load_config()
    guide_db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    mdb_path = cfg.get('db_path', '/Volumes/EPG/Movies.db')
    try:
        ensure_guide_db(guide_db_path)
        gconn = sqlite3.connect(guide_db_path)
        row = gconn.execute(
            'SELECT favorite FROM channel_favorites WHERE channel_id=?', (channel_id,)
        ).fetchone()
        # Preserve the existing Movies.db favourite state when this is the
        # first time a legacy channel is toggled from the guide.
        legacy_fav = False
        try:
            mconn = sqlite3.connect(mdb_path)
            mrow = mconn.execute(
                'SELECT favorite FROM channels WHERE guide_channel=?', (channel_id,)
            ).fetchone()
            legacy_fav = bool(mrow and mrow[0])
            new_fav = 0 if (bool(row and row[0]) or (row is None and legacy_fav)) else 1
            if mrow is not None:
                mconn.execute('UPDATE channels SET favorite=? WHERE guide_channel=?', (new_fav, channel_id))
                mconn.commit()
            mconn.close()
        except Exception:
            new_fav = 0 if bool(row and row[0]) else 1
        gconn.execute(
            'INSERT INTO channel_favorites(channel_id, favorite) VALUES(?,?) '
            'ON CONFLICT(channel_id) DO UPDATE SET favorite=excluded.favorite',
            (channel_id, new_fav),
        )
        gconn.commit()
        gconn.close()
        _invalidate_provider_stream_authority_cache()
        return jsonify({'ok': True, 'favorite': bool(new_fav)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/epg-web/api/channel/hide', methods=['POST'])
def api_toggle_hide():
    data = request.json or {}
    channel_id = data.get('channel_id', '')
    hide = data.get('hide')  # True=hide, False=restore, None=toggle
    if not channel_id:
        return jsonify({'error': 'no channel_id'}), 400
    cfg = load_config()
    mdb_path = cfg.get('db_path', '/Volumes/EPG/Movies.db')
    try:
        mconn = sqlite3.connect(mdb_path)
        row = mconn.execute('SELECT is_bad FROM channels WHERE channel_id=?', (channel_id,)).fetchone()
        if row is None:
            mconn.close()
            return jsonify({'error': 'channel not found'}), 404
        new_bad = 1 if (hide if hide is not None else not bool(row[0])) else 0
        mconn.execute('UPDATE channels SET is_bad=? WHERE channel_id=?', (new_bad, channel_id))
        mconn.commit()
        mconn.close()
        return jsonify({'ok': True, 'hidden': bool(new_bad)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/epg-web/api/sync-streams', methods=['POST'])
def api_sync_streams():
    """Fetch current stream IDs from PrimeStreams and update Movies.db."""
    import re as _re
    from urllib import request as urlreq
    cfg      = load_config()
    base     = cfg['epg_url'].rstrip('/')
    user     = cfg.get('epg_user', '')
    passwd   = cfg.get('epg_pass', '')
    mdb_path = cfg.get('db_path', '/Volumes/EPG/Movies.db')

    def _norm(s):
        return _re.sub(r'[^a-z0-9]', '', s.lower())
    def _base(norm):
        for sfx in ('us','uk','za','ca','au','hd','sd','west','east','vip','uhd'):
            if norm.endswith(sfx):
                return norm[:-len(sfx)]
        return norm

    # 1. Fetch live streams from PrimeStreams
    try:
        api_url = f"{base}/player_api.php?username={user}&password={passwd}&action=get_live_streams"
        with urlreq.urlopen(api_url, timeout=15) as r:
            ps_streams = json.loads(r.read())
    except Exception as e:
        return jsonify({'error': f'PrimeStreams API error: {e}'}), 500
    if not isinstance(ps_streams, list):
        # A panel that refuses a login can answer with a normal-looking object (and no HTTP error) instead of
        # the channel list.  Say so, rather than failing on the first channel.
        info = ps_streams.get('user_info') if isinstance(ps_streams, dict) else None
        auth = info.get('auth') if isinstance(info, dict) else None
        return jsonify({'error': 'PrimeStreams did not accept the saved login (it answered without a channel list'
                                 + (f', auth={auth}' if auth is not None else '') + '). Check the username, password'
                                 ' and server address in the dashboard and in the recorder.'}), 502

    # Keep the provider's XMLTV identity separate from display-name matching.
    # Display labels can be inaccurate (e.g. a stream labelled Cinemax
    # Classics that identifies itself as 5StarMax).
    authoritative = {}
    authority_rows = []
    # Build normalized-name → (stream_id, name) only for streams which do not
    # supply an authoritative EPG channel ID.
    ps_map = {}
    for s in ps_streams:
        sid  = str(s.get('stream_id',''))
        name = s.get('name','').strip()
        epg_channel_id = str(s.get('epg_channel_id') or '').strip()
        if sid and epg_channel_id:
            authoritative[epg_channel_id] = (sid, name)
            authority_rows.append(('primestreams', sid, epg_channel_id, name, time.time()))
            continue
        # Strip prefixes like "UK: ", "UHD: "
        name = _re.sub(r'^(UK|UHD|HD|SD):\s*', '', name, flags=_re.IGNORECASE).strip()
        # Strip suffixes like "| VIP", "UHD/4K", "4K"
        name = _re.sub(r'\s*[\|]\s*VIP.*$', '', name).strip()
        name = _re.sub(r'\s*(UHD/4K|4K|UHD)$', '', name).strip()
        key  = _base(_norm(name))
        if key and key not in ps_map:
            ps_map[key] = (sid, name)

    # 2. Discover mappings for every XMLTV guide channel, including channels
    # that have never existed in the legacy Movies.db mapping table.
    guide_db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    try:
        ensure_guide_db(guide_db_path)
        gconn = sqlite3.connect(guide_db_path)
        gconn.executemany('''INSERT INTO provider_stream_authority
                          (provider,stream_id,epg_channel_id,provider_name,checked_at)
                          VALUES (?,?,?,?,?)
                          ON CONFLICT(provider,stream_id) DO UPDATE SET
                            epg_channel_id=excluded.epg_channel_id,
                            provider_name=excluded.provider_name,
                            checked_at=excluded.checked_at''', authority_rows)
        gconn.execute('''DELETE FROM discovered_streams
                         WHERE EXISTS (
                           SELECT 1 FROM provider_stream_authority authority
                           WHERE authority.provider='primestreams'
                             AND authority.stream_id=discovered_streams.stream_id
                             AND authority.epg_channel_id != discovered_streams.channel_id
                         )''')
        guide_rows = gconn.execute(
            'SELECT channel_id, channel_name FROM guide_channels'
        ).fetchall()
        discovered, unmatched_guide = [], []
        for channel_id, channel_name in guide_rows:
            match = authoritative.get(str(channel_id))
            key = _channel_match_base(channel_name)
            if not match:
                match = ps_map.get(key)
            if not match:
                candidates = [(abs(len(ps_key) - len(key)), value)
                              for ps_key, value in ps_map.items()
                              if len(key) >= 5 and len(ps_key) >= 5
                              and (key.startswith(ps_key) or ps_key.startswith(key))]
                if candidates:
                    _, match = min(candidates, key=lambda item: item[0])
            if match:
                sid, ps_name = match
                gconn.execute('''INSERT INTO discovered_streams
                                 (channel_id, channel_name, stream_id, provider_name, discovered_at)
                                 VALUES (?,?,?,?,?)
                                 ON CONFLICT(channel_id) DO UPDATE SET
                                   channel_name=excluded.channel_name,
                                   stream_id=excluded.stream_id,
                                   provider_name=excluded.provider_name,
                                   discovered_at=excluded.discovered_at''',
                              (channel_id, channel_name, sid, ps_name, time.time()))
                discovered.append({'channel': channel_name, 'provider_name': ps_name})
            else:
                unmatched_guide.append(channel_name)
        gconn.commit()
        gconn.close()
        _invalidate_provider_stream_authority_cache()
    except Exception as e:
        return jsonify({'error': f'Guide discovery error: {e}'}), 500

    # 3. Keep the older Movies.db mappings current as well.
    try:
        mconn = sqlite3.connect(mdb_path)
        mconn.row_factory = sqlite3.Row
        ch_rows = mconn.execute('SELECT guide_channel, stream_id FROM channels WHERE guide_channel IS NOT NULL').fetchall()
    except Exception as e:
        # The local discovery mapping is already complete and usable without
        # the NAS database; only the legacy-table refresh is unavailable.
        mconn = None
        ch_rows = []
        legacy_error = str(e)
    else:
        legacy_error = ''

    updated, not_found, unchanged = [], [], []
    for row in ch_rows:
        gc   = row['guide_channel']
        old  = str(row['stream_id'] or '')
        key  = _base(_norm(gc))
        match = authoritative.get(str(gc)) or ps_map.get(key)
        if not match:
            # Try prefix match
            for ps_key, (sid, pname) in ps_map.items():
                if len(key) >= 4 and len(ps_key) >= 4:
                    if key.startswith(ps_key) or ps_key.startswith(key):
                        match = (sid, pname)
                        break
        if match:
            new_sid, ps_name = match
            if new_sid != old:
                mconn.execute('UPDATE channels SET stream_id=? WHERE guide_channel=?', (new_sid, gc))
                updated.append({'channel': gc, 'old': old, 'new': new_sid, 'ps_name': ps_name})
            else:
                unchanged.append(gc)
        else:
            not_found.append(gc)

    if mconn:
        mconn.commit()
        mconn.close()
    _ps_channel_cache['loaded_at'] = 0
    # Bookings made before this refresh saved the old stream numbers: bring them up to date.
    restamp = _refresh_queued_stream_ids(True)
    return jsonify({'ok': True, 'updated': updated, 'unchanged': len(unchanged),
                    'not_found': len(not_found), 'discovered': discovered,
                    'unmatched_guide': len(unmatched_guide),
                    'bookings_restamped': restamp.get('changed', 0),
                    'legacy_error': legacy_error})

@app.route('/epg-web/api/247channels')
def api_247channels():
    q = request.args.get('q', '').lower().strip()
    fav_only = request.args.get('fav', '') == '1'
    try:
        cfg = load_config()
        mdb_path = cfg.get('db_path', '/Volumes/EPG/Movies.db')
        mconn = sqlite3.connect(mdb_path)
        mconn.row_factory = sqlite3.Row
        show_hidden = request.args.get('show_hidden', '') == '1'
        where = "type='247'" if show_hidden else "type='247' AND (is_bad=0 OR is_bad IS NULL)"
        rows = mconn.execute(
            f"SELECT channel_id, nickname, stream_id, favorite, is_bad, sd_station_id FROM channels WHERE {where} ORDER BY nickname"
        ).fetchall()
        mconn.close()
    except Exception as e:
        return jsonify({'error': str(e), 'channels': []})
    channels = []
    for r in rows:
        name = r['nickname'] or r['channel_id']
        if q and q not in name.lower():
            continue
        fav = bool(r['favorite'])
        if fav_only and not fav:
            continue
        display = re.sub(r'^24/7\s+', '', name, flags=re.IGNORECASE)
        subtype = r['sd_station_id'] or 'tv'
        channels.append({'id': r['channel_id'], 'name': display, 'stream_id': r['stream_id'],
                         'fav': fav, 'hidden': bool(r['is_bad']), 'subtype': subtype})
    channels.sort(key=lambda c: (not c['fav'], c['name']))
    return jsonify({'channels': channels, 'total': len(channels)})

@app.route('/epg-web/api/channels')
def api_channels():
    if not _epg['channels']:
        return jsonify({'error': 'Guide not loaded'}), 400
    q      = request.args.get('q','').lower()
    favonly= request.args.get('fav','') == '1'
    # Load favorites from DB
    fav_rows = db_rows('SELECT channel_id, nickname, firestick_no FROM channels WHERE favorite=1')
    fav_ids  = {r['channel_id'] for r in fav_rows}
    fav_nick = {r['channel_id']: r['nickname'] for r in fav_rows}
    fav_fs   = {r['channel_id']: r['firestick_no'] for r in fav_rows}

    chs = _epg['channels']
    # Annotate
    annotated = []
    for c in chs:
        if q and q not in c['name'].lower():
            continue
        is_fav = c['id'] in fav_ids
        if favonly and not is_fav:
            continue
        annotated.append({**c, 'favorite': is_fav,
                          'nickname': fav_nick.get(c['id'],''),
                          'firestick_no': fav_fs.get(c['id'],'')})
    # Favorites first
    annotated.sort(key=lambda c: (not c['favorite'], c['name']))
    return jsonify({'channels': annotated, 'total': len(annotated)})

@app.route('/epg-web/api/schedule', methods=['GET'])
def api_get_schedule():
    status_filter = request.args.get('status', '')
    # Legacy scheduled_recordings from Movies.db (NAS)
    if status_filter:
        legacy = db_rows('SELECT * FROM scheduled_recordings WHERE status=? ORDER BY start_time DESC LIMIT 500', (status_filter,))
    else:
        legacy = db_rows('SELECT * FROM scheduled_recordings ORDER BY start_time DESC LIMIT 500')
    # Local recordings from guide.db (survive restarts)
    try:
        conn = sqlite3.connect(_guide_db_path())
        conn.row_factory = sqlite3.Row
        if status_filter:
            local = [dict(r) for r in conn.execute(
                'SELECT * FROM recordings WHERE status=? ORDER BY start_ts DESC LIMIT 500', (status_filter,)
            ).fetchall()]
        else:
            local = [dict(r) for r in conn.execute(
                'SELECT * FROM recordings ORDER BY start_ts DESC LIMIT 500'
            ).fetchall()]
        conn.close()
    except Exception:
        local = []
    # Merge: local first (most recent/relevant), then legacy
    seen = {r.get('title','') + str(r.get('start_ts','')) for r in local}
    merged = local + [r for r in legacy if r.get('title','') + str(r.get('start_ts','')) not in seen]
    json_sched = load_schedule()
    return jsonify({'schedule': merged, 'pending': json_sched})

@app.route('/epg-web/api/schedule/programme')
def api_scheduled_programme():
    """Return the exact guide item behind a scheduled recording.

    Looking it up by channel and start time prevents a generic title such as
    ``NFL Football`` from opening details for a different game.
    """
    rec_id = request.args.get('rec_id', '').strip()
    channel_id = request.args.get('channel_id', '').strip()
    title = request.args.get('title', '').strip()
    try:
        start_ts = float(request.args.get('start_ts', 0) or 0)
    except (TypeError, ValueError):
        start_ts = 0
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=3)
        conn.row_factory = sqlite3.Row
        if rec_id:
            booking = conn.execute('''SELECT title, channel_id, start_ts
                                      FROM recordings WHERE rec_id=?''', (rec_id,)).fetchone()
            if booking:
                title, channel_id, start_ts = booking['title'], booking['channel_id'], booking['start_ts']
        if not channel_id or not title or not start_ts:
            conn.close()
            return jsonify({'error': 'This booking no longer has enough guide information.'}), 404
        start = datetime.fromtimestamp(start_ts, timezone.utc)
        lower = (start - timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
        upper = (start + timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
        row = conn.execute('''SELECT title, channel_id, channel_name, start_utc, end_utc,
                                      category, episode_title, season_num, episode_num, desc
                               FROM guide WHERE channel_id=? AND lower(title)=lower(?)
                                 AND start_utc BETWEEN ? AND ?
                               ORDER BY start_utc LIMIT 1''',
                           (channel_id, title, lower, upper)).fetchone()
        conn.close()
        if not row:
            return jsonify({'error': 'The guide listing for this recording has expired.'}), 404
        su = datetime.strptime(row['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
        eu = datetime.strptime(row['end_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
        from zoneinfo import ZoneInfo
        local_tz = ZoneInfo(load_config().get('timezone', 'America/New_York'))
        sports_event = _is_sports_listing(row['category'], row['episode_title'])
        _url, stream_error, stream_debug = _resolve_recording_source(
            row['channel_id'], su.timestamp(), eu.timestamp()
        )
        matchup = row['episode_title'] if _TEAM_MATCHUP_RE.match(row['episode_title'] or '') else ''
        return jsonify({'programme': {
            'title': row['title'],
            'display_title': matchup or row['title'],
            'channel_id': row['channel_id'],
            'channel': row['channel_name'],
            'channel_name': row['channel_name'],
            'start_ts': su.timestamp(), 'stop_ts': eu.timestamp(),
            'start_fmt': su.astimezone(local_tz).strftime('%a %b %-d, %-I:%M %p'),
            'stop_fmt': eu.astimezone(local_tz).strftime('%-I:%M %p'),
            'category': row['category'] or '', 'desc': row['desc'] or '',
            'episode_title': row['episode_title'] or '',
            'season_num': row['season_num'], 'episode_num': row['episode_num'],
            'sports_event': sports_event,
            'can_play': not stream_error and not _is_foreign_recording_feed(row['channel_name']),
            'can_record': not stream_error and not _is_foreign_recording_feed(row['channel_name']),
            'stream_provider': str(stream_debug.get('provider') or ''),
        }})
    except Exception as exc:
        return jsonify({'error': f'Could not open scheduled recording: {exc}'}), 500

def _daily_recording_summary(rows, now, hours=24):
    """Counts and the failures for recordings that started in the last ``hours`` hours.

    ``rows`` are dicts with title, channel, start_ts, status, failure_reason and stream_provider.
    """
    since = now - hours * 3600
    done = failed = skipped = minor = 0
    problems = []
    for row in rows:
        start = row.get('start_ts') or 0
        if not (since <= start <= now):
            continue
        status = _rec_status_base(row.get('status'))
        if status in ('done', 'done_ts'):
            done += 1
            if 'minor video errors' in str(row.get('quality_decision') or ''):
                minor += 1
        elif status in ('failed', 'error'):
            failed += 1
            reason = re.sub(r'https?://\S+', '<address>', str(row.get('failure_reason') or '')).strip()
            problems.append({'title': row.get('title') or '', 'channel': row.get('channel') or '',
                             'provider': row.get('stream_provider') or 'primestreams',
                             'reason': reason[:160], 'start_ts': start})
        elif status.startswith('skipped'):
            skipped += 1
    problems.sort(key=lambda p: p['start_ts'], reverse=True)
    return {'hours': hours, 'done': done, 'minor': minor, 'failed': failed, 'skipped': skipped, 'problems': problems}


def _failure_kind(reason):
    """A short plain-words kind for a failure reason, so a channel's problems can be counted."""
    text = str(reason or '').lower()
    if 'started late' in text and 'ended early' not in text:
        return 'late starts'
    if 'damaged' in text or 'decode error' in text:
        return 'damaged video'
    if 'ended early' in text or 'captured' in text:
        return 'streams that end early'
    if 'wrong programme' in text:
        return 'the wrong programme'
    if '403' in text or 'forbidden' in text or 'probe failed' in text or 'no stream' in text:
        return 'streams that will not open'
    return 'other failures'


STATS_SINCE_DEFAULT = '2026-11-25'     # the day the connection fixes landed; failures before it were mostly our own


def _stats_since_ts():
    """When the channel statistics start counting (0 = all history).  Setting ``stats_since`` (YYYY-MM-DD, '' for all)."""
    from zoneinfo import ZoneInfo
    cfg = load_config()
    text = str(cfg.get('stats_since', STATS_SINCE_DEFAULT) or '').strip()
    if not text:
        return 0.0
    try:
        try:
            tz = ZoneInfo(cfg.get('timezone', 'America/New_York'))
        except Exception:
            tz = ZoneInfo('America/New_York')
        return datetime.strptime(text, '%Y-%m-%d').replace(tzinfo=tz).timestamp()
    except ValueError:
        return 0.0


class _Resets(dict):
    """Per-channel reset times; ``get`` also honours the global stats-since date.  Always truthy."""
    since = 0.0

    def get(self, key, default=0):
        return max(super().get(key, default) or 0, self.since)

    def __bool__(self):
        return True


def _counts_after_reset(resets, channel_id, start, reason=''):
    """False when a recording is older than its channel's reset / the stats-since date and so no longer counts.

    A failure for the wrong programme stays counted: that is a real provider problem, not one of our own bugs.
    """
    if start >= (resets or {}).get(channel_id, 0):
        return True
    return 'wrong programme' in str(reason or '').lower()


def _channel_resets():
    """{channel_id: reset time}: after a reset only newer recordings count against a channel (and none before ``stats_since``)."""
    out = _Resets()
    out.since = _stats_since_ts()
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.execute('CREATE TABLE IF NOT EXISTS channel_report_resets (channel_id TEXT PRIMARY KEY, reset_ts REAL NOT NULL)')
        rows = conn.execute('SELECT channel_id, reset_ts FROM channel_report_resets').fetchall()
        conn.close()
        for r in rows:
            dict.__setitem__(out, str(r[0]), float(r[1]))
    except sqlite3.Error:
        pass
    return out


def _set_channel_reset(channel_id, when):
    """Reset a channel's history from ``when`` on, or clear its reset when ``when`` is None."""
    conn = sqlite3.connect(_guide_db_path(), timeout=30)
    conn.execute('CREATE TABLE IF NOT EXISTS channel_report_resets (channel_id TEXT PRIMARY KEY, reset_ts REAL NOT NULL)')
    if when is None:
        conn.execute('DELETE FROM channel_report_resets WHERE channel_id=?', (channel_id,))
    else:
        conn.execute('INSERT INTO channel_report_resets(channel_id, reset_ts) VALUES(?,?) '
                     'ON CONFLICT(channel_id) DO UPDATE SET reset_ts=excluded.reset_ts', (channel_id, float(when)))
    conn.commit()
    conn.close()


def _reset_all_channels(when):
    """Reset every channel that has any recording (``when`` a time), or clear every reset (``when`` None).  Returns how many."""
    conn = sqlite3.connect(_guide_db_path(), timeout=30)
    conn.execute('CREATE TABLE IF NOT EXISTS channel_report_resets (channel_id TEXT PRIMARY KEY, reset_ts REAL NOT NULL)')
    if when is None:
        count = conn.execute('SELECT COUNT(*) FROM channel_report_resets').fetchone()[0]
        conn.execute('DELETE FROM channel_report_resets')
    else:
        ids = [r[0] for r in conn.execute("SELECT DISTINCT channel_id FROM recordings WHERE channel_id IS NOT NULL AND channel_id != ''")]
        for cid in ids:
            conn.execute('INSERT INTO channel_report_resets(channel_id, reset_ts) VALUES(?,?) '
                         'ON CONFLICT(channel_id) DO UPDATE SET reset_ts=excluded.reset_ts', (cid, float(when)))
        count = len(ids)
    conn.commit()
    conn.close()
    return count


def _channel_reliability(rows, now, days=30, min_attempts=3, resets=None):
    """How often recordings on each channel worked, from finished recordings in the last ``days`` days.

    ``rows`` are dicts with channel_id, channel, start_ts, status and failure_reason.  The level is
    ``unknown`` below ``min_attempts`` finished recordings, then ``bad`` at half or more failing, ``warn`` at a
    quarter or more, otherwise ``good``.
    """
    since = now - days * 86400
    stats = {}
    for row in rows:
        start = row.get('start_ts') or 0
        cid = row.get('channel_id') or ''
        if not cid or not (since <= start <= now) or not _counts_after_reset(resets, cid, start, row.get('failure_reason')):
            continue
        status = _rec_status_base(row.get('status'))
        if status in ('done', 'done_ts'):
            kind = None
        elif status in ('failed', 'error'):
            kind = _failure_kind(row.get('failure_reason'))
        else:
            continue
        entry = stats.setdefault(cid, {'channel': row.get('channel') or cid, 'done': 0, 'failed': 0, 'kinds': {}})
        if kind is None:
            entry['done'] += 1
        else:
            entry['failed'] += 1
            entry['kinds'][kind] = entry['kinds'].get(kind, 0) + 1
    for entry in stats.values():
        attempts = entry['done'] + entry['failed']
        share = entry['failed'] / attempts if attempts else 0
        entry['level'] = ('unknown' if attempts < min_attempts else
                          'bad' if share >= 0.5 else 'warn' if share >= 0.25 else 'good')
        entry['top_reason'] = max(entry['kinds'], key=entry['kinds'].get) if entry['kinds'] else ''
    return stats


def _channel_report(rows, now, days=30, text='', resets=None, include_reset=False):
    """Channels with failed recordings in the last ``days`` days, worst first, with the reasons.

    ``rows`` are dicts with channel_id, channel, title, start_ts, status, failure_reason, quality_decision and
    stream_provider.  A failed recording is critical; a finished one with a few video errors is minor.
    """
    since = now - days * 86400
    needle = str(text or '').strip().lower()
    report = {}
    for row in sorted(rows, key=lambda r: r.get('start_ts') or 0):
        start = row.get('start_ts') or 0
        cid = row.get('channel_id') or ''
        name = row.get('channel') or cid
        if not cid or not (since <= start <= now) or (needle and needle not in str(name).lower()):
            continue
        status = _rec_status_base(row.get('status'))
        failed = status in ('failed', 'error')
        if not (failed or status in ('done', 'done_ts')):
            continue
        reset_ts = (resets or {}).get(cid, 0)
        entry = report.setdefault(cid, {'channel': name, 'channel_id': cid, 'providers': set(), 'done': 0,
                                        'minor': 0, 'failed': 0, 'reasons': {}, 'last_failure': None,
                                        'reset_at': '', 'before_reset': 0, 'last_result': '', 'last_when': '',
                                        'last_success': ''})
        if reset_ts:
            entry['reset_at'] = _local_dt(reset_ts).strftime('%Y-%m-%d')
        if not _counts_after_reset(resets, cid, start, row.get('failure_reason')):   # before the reset: it no longer counts
            entry['before_reset'] += 1 if failed else 0
            continue
        entry['providers'].add(row.get('stream_provider') or 'primestreams')
        when = _local_dt(start).strftime('%Y-%m-%d')
        entry['last_result'], entry['last_when'] = ('failed' if failed else 'recorded'), when
        if not failed:
            entry['last_success'] = when
        if failed:
            entry['failed'] += 1
            kind = _failure_kind(row.get('failure_reason'))
            entry['reasons'][kind] = entry['reasons'].get(kind, 0) + 1
            reason = re.sub(r'https?://\S+', '<address>', str(row.get('failure_reason') or '')).strip()
            entry['last_failure'] = {'title': row.get('title') or '', 'when': _local_dt(start).strftime('%Y-%m-%d %H:%M'),
                                     'reason': reason[:160]}
        else:
            entry['done'] += 1
            if 'minor video errors' in str(row.get('quality_decision') or ''):
                entry['minor'] += 1
    out = []
    for entry in report.values():
        if not entry['failed'] and not (include_reset and entry['reset_at']):
            continue
        total = entry['done'] + entry['failed']
        entry['providers'] = sorted(entry['providers'])
        entry['failure_pct'] = round(100 * entry['failed'] / total) if total else 0
        out.append(entry)
    out.sort(key=lambda e: (-e['failure_pct'], -e['failed'], e['channel']))
    return out


def _channel_recordings(rows, limit=300, reset_ts=0):
    """Every past recording on one channel, newest first, in plain words (cancelled ones are left out)."""
    labels = {'done': 'recorded', 'done_ts': 'kept as TS', 'failed': 'failed', 'error': 'failed',
              'skipped_existing_better': 'skipped (better copy already in Plex)', 'recording': 'recording now'}
    out = []
    for row in sorted(rows, key=lambda r: r.get('start_ts') or 0, reverse=True):
        status = _rec_status_base(row.get('status'))
        if status not in labels:
            continue
        failed = status in ('failed', 'error')
        decision = str(row.get('quality_decision') or '')
        severity = 'critical' if failed else ('minor' if 'minor video errors' in decision else '')
        reason = re.sub(r'https?://\S+', '<address>', str(row.get('failure_reason') or '')).strip()
        out.append({'title': row.get('title') or '', 'when': _local_dt(row['start_ts']).strftime('%Y-%m-%d %H:%M'),
                    'result': labels[status], 'severity': severity,
                    'before_reset': bool(reset_ts and (row.get('start_ts') or 0) < reset_ts),
                    'provider': row.get('stream_provider') or 'primestreams',
                    'detail': (reason if failed else decision)[:160]})
        if len(out) >= limit:
            break
    return out


@app.route('/epg-web/api/recording-health/channel-recordings')
def api_recording_health_channel_recordings():
    """Read-only: every past recording on one channel (``?channel_id=``), for the channel report's expanded row."""
    channel_id = request.args.get('channel_id', '').strip()
    if not channel_id:
        return jsonify({'error': 'give ?channel_id='}), 400
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute('''SELECT title, start_ts, status, failure_reason, quality_decision, stream_provider
                                                 FROM recordings WHERE channel_id=? AND start_ts <= ?''',
                                              (channel_id, time.time())).fetchall()]
        conn.close()
    except Exception as exc:
        return jsonify({'error': str(exc), 'recordings': []}), 500
    return jsonify({'channel_id': channel_id,
                    'recordings': _channel_recordings(rows, reset_ts=_channel_resets().get(channel_id, 0))})


@app.route('/epg-web/api/recording-health/channel-report')
def api_recording_health_channel_report():
    """Read-only report of channels with failed recordings and why: ``?days=30`` and ``?q=sky`` narrow it."""
    try:
        days = max(1, min(int(request.args.get('days', 30)), 365))
    except ValueError:
        days = 30
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute('''SELECT channel_id, channel, title, start_ts, status, failure_reason,
                                                        quality_decision, stream_provider
                                                 FROM recordings WHERE start_ts > ? AND start_ts <= ?''',
                                              (time.time() - days * 86400, time.time())).fetchall()]
        conn.close()
    except Exception as exc:
        return jsonify({'error': str(exc), 'channels': []}), 500
    return jsonify({'days': days, 'channels': _channel_report(
        rows, time.time(), days, request.args.get('q', ''), _channel_resets(),
        include_reset=request.args.get('include_reset') == '1')})


@app.route('/epg-web/api/recording-health/channel-reset', methods=['POST'])
def api_recording_health_channel_reset():
    """Reset a channel's history (only recordings from now on count against it), or clear that reset."""
    data = request.get_json(silent=True) or {}
    if data.get('action') in ('reset_all', 'clear_all'):
        try:
            count = _reset_all_channels(time.time() if data['action'] == 'reset_all' else None)
        except sqlite3.Error as exc:
            return jsonify({'ok': False, 'error': str(exc)}), 500
        return jsonify({'ok': True, 'channels': count})
    channel_id = str(data.get('channel_id') or '').strip()
    if not channel_id:
        return jsonify({'ok': False, 'error': 'channel_id is required'}), 400
    try:
        _set_channel_reset(channel_id, None if data.get('action') == 'clear' else time.time())
    except sqlite3.Error as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500
    return jsonify({'ok': True})


@app.route('/epg-web/api/recording-health/stats-since', methods=['GET', 'POST'])
def api_recording_health_stats_since():
    """The date the channel statistics start counting.  POST {"date": "YYYY-MM-DD"} sets it, {"date": ""} counts all history."""
    if request.method == 'POST':
        text = str((request.get_json(silent=True) or {}).get('date', '')).strip()
        if text:
            try:
                datetime.strptime(text, '%Y-%m-%d')
            except ValueError:
                return jsonify({'ok': False, 'error': 'date must look like 2026-11-25, or be empty for all history'}), 400
        cfg = load_config()
        cfg['stats_since'] = text
        save_config(cfg)
    since = _stats_since_ts()
    return jsonify({'ok': True, 'date': str(load_config().get('stats_since', STATS_SINCE_DEFAULT) or ''),
                    'since_ts': since, 'note': 'Failures before this date no longer count against a channel, except wrong-programme ones.'})


@app.route('/epg-web/api/recording-health/channels')
def api_recording_health_channels():
    """Per-channel recording success over the last 30 days, shown as a warning when picking a channel to record."""
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute('''SELECT channel_id, channel, start_ts, status, failure_reason
                                                 FROM recordings WHERE start_ts > ? AND start_ts <= ?''',
                                              (time.time() - 30 * 86400, time.time())).fetchall()]
        conn.close()
    except Exception as exc:
        return jsonify({'error': str(exc), 'channels': {}}), 500
    return jsonify({'days': 30, 'channels': _channel_reliability(rows, time.time(), resets=_channel_resets())})


@app.route('/epg-web/api/recording-health/daily')
def api_recording_health_daily():
    """One-glance summary of the last 24 hours, for the banner at the top of the dashboard."""
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute('''SELECT title, channel, start_ts, status, failure_reason, stream_provider, quality_decision
                                                 FROM recordings WHERE start_ts > ? AND start_ts <= ?''',
                                              (time.time() - 24 * 3600, time.time())).fetchall()]
        conn.close()
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500
    return jsonify(_daily_recording_summary(rows, time.time()))


@app.route('/epg-web/api/recording-health')
def api_recording_health():
    """Recent completed/failed recording reports, including archived FFmpeg tails."""
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        rows = conn.execute('''SELECT rec_id, title, channel, start_time, start_ts,
                                      stop_ts, status, failure_reason, quality_decision,
                                      result_json, updated_at
                               FROM recordings
                               WHERE result_json IS NOT NULL AND result_json != ''
                               ORDER BY start_ts DESC LIMIT 100''').fetchall()
        active_rows = conn.execute('''SELECT title, channel, start_ts FROM recordings
                                      WHERE start_ts > ? AND status IN
                                      ('queued','scheduled','agent_claimed','preflight','waiting','recording',
                                       'converting','awaiting_transfer','transferring')''',
                                   (time.time(),)).fetchall()
        conn.close()
    except Exception as exc:
        return jsonify({'error': str(exc), 'reports': []}), 500
    queued_retries = {str(row['title']).strip().lower(): dict(row) for row in active_rows}
    reports = []
    for row in rows:
        record = dict(row)
        try:
            result = json.loads(record.pop('result_json') or '{}')
        except (TypeError, ValueError):
            result = {}
        # Only return health fields; paths and any stream configuration stay local.
        result['transferred_to_plex'] = bool(result.get('plex_path'))
        for key in ('existing_path', 'plex_path'):
            result.pop(key, None)
        retry = queued_retries.get(str(record.get('title') or '').strip().lower())
        reports.append({**record, 'result': result, 'retry': retry})
    return jsonify({'reports': reports})


def _commercial_review_roots(cfg):
    """The only media locations the commercial reviewer may ever read."""
    roots = [cfg.get('plex_path', '/Volumes/Plex/Movies'), _plex_tv_path(cfg)]
    return [os.path.realpath(root) for root in roots if root and os.path.isdir(root)]


def _commercial_review_path_is_safe(path, cfg):
    """Keep analysis restricted to an existing file inside a Plex library."""
    if not path or not os.path.isfile(path):
        return False
    real_path = os.path.realpath(path)
    try:
        return any(os.path.commonpath([root, real_path]) == root
                   for root in _commercial_review_roots(cfg))
    except ValueError:
        return False


def _commercial_review_candidates():
    """Finished Plex TV recordings that can be analyzed without a browser path."""
    cfg = load_config()
    tv_root = os.path.realpath(_plex_tv_path(cfg))
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        rows = conn.execute('''SELECT rec_id, title, channel, start_ts, result_json
                               FROM recordings
                               WHERE result_json IS NOT NULL AND result_json != ''
                               ORDER BY start_ts DESC LIMIT 300''').fetchall()
        conn.close()
    except Exception:
        return []
    candidates, seen_paths = [], set()
    for row in rows:
        try:
            result = json.loads(row['result_json'] or '{}')
        except (TypeError, ValueError):
            continue
        media_path = result.get('plex_path')
        try:
            is_tv_episode = os.path.commonpath([tv_root, os.path.realpath(media_path or '')]) == tv_root
        except ValueError:
            is_tv_episode = False
        if (not is_tv_episode or not _commercial_review_path_is_safe(media_path, cfg)
                or media_path in seen_paths):
            continue
        seen_paths.add(media_path)
        try:
            stat = os.stat(media_path)
        except OSError:
            continue
        candidates.append({
            'rec_id': str(row['rec_id']), 'title': row['title'] or 'Untitled',
            'channel': row['channel'] or '', 'file_name': os.path.basename(media_path),
            'size': stat.st_size, 'start_ts': row['start_ts'] or 0,
        })
        if len(candidates) >= 80:
            break
    return candidates


def _find_commercial_review_candidate(rec_id):
    return next((item for item in _commercial_review_candidates()
                 if item['rec_id'] == str(rec_id)), None)


def _commercial_reviewer_binary(cfg):
    """Find an explicitly configured Comskip binary without downloading anything."""
    configured = str(cfg.get('comskip_path') or os.environ.get('COMSKIP_PATH') or '').strip()
    candidates = [configured] if configured else []
    candidates.extend([shutil.which('comskip') or '',
                       os.path.join(BASE_DIR, 'tools', 'comskip'),
                       '/opt/homebrew/bin/comskip', '/usr/local/bin/comskip'])
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return ''


def _commercial_breaks_from_report(report_path, fps):
    """Read Comskip's frame ranges; no media is changed by this parser."""
    breaks = []
    try:
        with open(report_path, encoding='utf-8', errors='replace') as report:
            for line in report:
                match = re.match(r'^\s*(\d+)\s+(\d+)\s*$', line)
                if not match:
                    continue
                start_frame, end_frame = int(match.group(1)), int(match.group(2))
                if end_frame <= start_frame:
                    continue
                start, end = start_frame / fps, end_frame / fps
                breaks.append({'start': round(start, 1), 'end': round(end, 1),
                               'duration': round(end - start, 1)})
    except OSError:
        pass
    return breaks


def _commercial_time(seconds):
    seconds = max(0, int(round(seconds)))
    return f'{seconds // 60}:{seconds % 60:02d}'


@app.route('/epg-web/api/recording-health/commercial-review')
def api_commercial_review_candidates():
    return jsonify({'candidates': _commercial_review_candidates(),
                    'analyzer_ready': bool(_commercial_reviewer_binary(load_config()))})


@app.route('/epg-web/api/recording-health/commercial-review/analyze', methods=['POST'])
def api_analyze_commercials():
    """Create a non-destructive commercial-break report for one known Plex recording."""
    rec_id = str((request.json or {}).get('rec_id') or '')
    candidate = _find_commercial_review_candidate(rec_id)
    if not candidate:
        return jsonify({'ok': False, 'error': 'That completed Plex recording is no longer available.'}), 404
    cfg = load_config()
    binary = _commercial_reviewer_binary(cfg)
    if not binary:
        return jsonify({'ok': False,
                        'error': 'Commercial analysis is not installed on this Mac yet.'}), 503
    with _commercial_review_lock:
        if rec_id in _commercial_review_running:
            return jsonify({'ok': False, 'error': 'That recording is already being analyzed.'}), 409
        _commercial_review_running.add(rec_id)
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        row = conn.execute('SELECT result_json FROM recordings WHERE rec_id=?', (rec_id,)).fetchone()
        conn.close()
        result = json.loads((row or [''])[0] or '{}')
        media_path = result.get('plex_path')
        if not _commercial_review_path_is_safe(media_path, cfg):
            return jsonify({'ok': False, 'error': 'The Plex file is unavailable or outside its library.'}), 409
        review_id = uuid.uuid4().hex[:12]
        output_dir = os.path.join(BASE_DIR, 'commercial_reviews', review_id)
        os.makedirs(output_dir, exist_ok=False)
        base_name = 'commercial-review'
        try:
            completed = subprocess.run(
                [binary, f'--output={output_dir}', f'--output-filename={base_name}', media_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=600,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return jsonify({'ok': False, 'error': 'Analysis timed out after 10 minutes. The recording was not changed.'}), 504
        if completed.returncode:
            detail = (completed.stderr or '').strip().splitlines()[-1:] or ['unknown analyzer error']
            return jsonify({'ok': False, 'error': f'Analysis could not finish: {detail[0]}'}), 500
        try:
            from recording_agent import probe_media
            probe = probe_media(media_path, cfg.get('ffprobe', 'ffprobe'), timeout=30)
            fps = float(probe.get('fps') or 0) or 29.97
        except Exception:
            fps = 29.97
        breaks = _commercial_breaks_from_report(os.path.join(output_dir, f'{base_name}.txt'), fps)
        total = round(sum(item['duration'] for item in breaks), 1)
        # Persist the exact source fingerprint and proposed ranges.  The copy
        # endpoint accepts only this server-created report, never a browser
        # path or browser-supplied cut list.
        manifest = {
                'rec_id': rec_id, 'title': candidate['title'], 'source_path': media_path,
                'source_size': os.path.getsize(media_path),
                'source_mtime': os.path.getmtime(media_path), 'breaks': breaks,
        }
        with open(os.path.join(output_dir, 'report.json'), 'w', encoding='utf-8') as report:
            json.dump(manifest, report)
        copy_job_id, copy_error = _queue_commercial_review_copy(manifest, cfg)
        return jsonify({'ok': True, 'review_id': review_id, 'title': candidate['title'],
                        'breaks': breaks, 'total_seconds': total, 'copy_job_id': copy_job_id,
                        'copy_error': copy_error,
                        'message': 'Report only — the Plex recording was not edited.'})
    finally:
        with _commercial_review_lock:
            _commercial_review_running.discard(rec_id)


def _commercial_review_output_dir(cfg):
    """A comparison-only folder outside Plex, so scans can never import it."""
    return os.path.realpath(os.path.expanduser(
        cfg.get('commercial_review_path', '~/Commercial Review')
    ))


def _commercial_review_output_is_safe(output_dir, cfg):
    """Refuse an output folder inside either Plex library."""
    try:
        return not any(os.path.commonpath([root, output_dir]) == root
                       for root in _commercial_review_roots(cfg))
    except ValueError:
        return False


def _commercial_review_manifest(review_id):
    if not re.fullmatch(r'[a-f0-9]{12}', str(review_id or '')):
        return None, ''
    report_path = os.path.join(BASE_DIR, 'commercial_reviews', review_id, 'report.json')
    try:
        with open(report_path, encoding='utf-8') as report:
            return json.load(report), report_path
    except (OSError, ValueError):
        return None, report_path


def _unique_review_copy_path(output_dir, source_path):
    """Keep the source name; the parent folder already identifies it as review media."""
    source_name = os.path.basename(source_path)
    stem, ext = os.path.splitext(source_name)
    destination = os.path.join(output_dir, source_name)
    suffix = 2
    while os.path.exists(destination):
        destination = os.path.join(output_dir, f'{stem} ({suffix}){ext}')
        suffix += 1
    return destination


def _queue_commercial_review_copy(manifest, cfg):
    """Queue one safe comparison copy and return its in-memory progress ID."""
    output_dir = _commercial_review_output_dir(cfg)
    if not _commercial_review_output_is_safe(output_dir, cfg):
        return '', 'Commercial Review cannot write inside a Plex library.'
    try:
        os.makedirs(output_dir, exist_ok=True)
    except OSError as exc:
        return '', f'Could not create the Commercial Review folder: {exc}'
    job_id = uuid.uuid4().hex[:12]
    destination = _unique_review_copy_path(output_dir, manifest['source_path'])
    _commercial_copy_jobs[job_id] = {'status': 'queued', 'progress': 0,
                                     'message': 'Preparing comparison copy…',
                                     'title': manifest.get('title', 'Untitled'),
                                     'destination': destination}
    threading.Thread(target=_start_commercial_review_copy,
                     args=(job_id, manifest, cfg), daemon=True).start()
    return job_id, ''


def _commercial_keep_segments(duration, breaks):
    """Return the wanted parts of a recording after proposed breaks are removed."""
    cursor, segments = 0.0, []
    for item in sorted(breaks, key=lambda entry: float(entry.get('start', 0))):
        start = min(duration, max(cursor, float(item.get('start', 0))))
        end = min(duration, max(start, float(item.get('end', 0))))
        if start - cursor >= 0.25:
            segments.append((cursor, start))
        cursor = max(cursor, end)
    if duration - cursor >= 0.25:
        segments.append((cursor, duration))
    return segments


def _start_commercial_review_copy(job_id, manifest, cfg):
    """Build a separate re-encoded comparison copy; never writes beside Plex media."""
    job = _commercial_copy_jobs[job_id]
    source = manifest['source_path']
    destination = job['destination']
    partial = destination + '.partial.mp4'
    try:
        from recording_agent import probe_media
        probe = probe_media(source, cfg.get('ffprobe', 'ffprobe'), timeout=30)
        duration = float(probe.get('duration') or 0)
        segments = _commercial_keep_segments(duration, manifest.get('breaks') or [])
        if duration <= 0 or not segments:
            raise RuntimeError('No playable video remains after the proposed break ranges.')
        filters, concat_inputs = [], []
        for index, (start, end) in enumerate(segments):
            filters.extend([
                f'[0:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS[v{index}]',
                f'[0:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS[a{index}]',
            ])
            concat_inputs.append(f'[v{index}][a{index}]')
        filters.append(f'{"".join(concat_inputs)}concat=n={len(segments)}:v=1:a=1[outv][outa]')
        ffmpeg = cfg.get('ffmpeg') or shutil.which('ffmpeg') or '/opt/homebrew/bin/ffmpeg'
        command = [ffmpeg, '-hide_banner', '-y', '-i', source, '-filter_complex', ';'.join(filters),
                   '-map', '[outv]', '-map', '[outa]', '-c:v', 'libx264', '-crf', '18', '-preset', 'medium',
                   '-c:a', 'aac', '-b:a', '192k', '-progress', 'pipe:1', '-nostats', partial]
        job.update({'status': 'creating', 'message': 'Creating comparison copy…', 'progress': 0})
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, bufsize=1)
        expected = sum(end - start for start, end in segments)
        for line in process.stdout or []:
            match = re.match(r'out_time_ms=(\d+)', line.strip())
            if match and expected:
                # FFmpeg reports microseconds despite the historic field name.
                job['progress'] = min(99, round(int(match.group(1)) / 1000000 / expected * 100))
        if process.wait() != 0:
            raise RuntimeError('FFmpeg could not create the comparison copy.')
        os.replace(partial, destination)
        job.update({'status': 'done', 'progress': 100, 'message': 'Comparison copy is ready.',
                    'file_name': os.path.basename(destination)})
    except Exception as exc:
        try:
            if os.path.isfile(partial):
                os.unlink(partial)
        except OSError:
            pass
        job.update({'status': 'failed', 'message': str(exc), 'progress': 0})


@app.route('/epg-web/api/recording-health/commercial-review/copy', methods=['POST'])
def api_create_commercial_review_copy():
    """Start a separate comparison copy from one completed server-side review."""
    review_id = str((request.json or {}).get('review_id') or '')
    manifest, _report_path = _commercial_review_manifest(review_id)
    cfg = load_config()
    source = (manifest or {}).get('source_path', '')
    if not manifest or not _commercial_review_path_is_safe(source, cfg):
        return jsonify({'ok': False, 'error': 'That commercial review is no longer available.'}), 404
    try:
        unchanged = (os.path.getsize(source) == int(manifest.get('source_size', -1))
                     and os.path.getmtime(source) == float(manifest.get('source_mtime', -2)))
    except OSError:
        unchanged = False
    if not unchanged:
        return jsonify({'ok': False,
                        'error': 'The Plex source changed after analysis. Analyze it again first.'}), 409
    job_id, error = _queue_commercial_review_copy(manifest, cfg)
    if error:
        return jsonify({'ok': False, 'error': error}), 400
    return jsonify({'ok': True, 'job_id': job_id})


@app.route('/epg-web/api/recording-health/commercial-review/copy/<job_id>')
def api_commercial_review_copy_status(job_id):
    job = _commercial_copy_jobs.get(job_id)
    if not job:
        return jsonify({'ok': False, 'error': 'That comparison-copy job is no longer available.'}), 404
    return jsonify({'ok': True, 'status': job.get('status'), 'progress': job.get('progress', 0),
                    'message': job.get('message', ''), 'file_name': job.get('file_name', '')})


def _incomplete_plex_copy_reports():
    """Find current Plex files that are materially shorter than their recording slot.

    We deliberately probe the file that exists now rather than trusting a stale
    historical result: a later re-record may have replaced the same Plex path.
    """
    cfg = load_config()
    plex_root = os.path.realpath(cfg.get('plex_path', '/Volumes/Plex/Movies'))
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        rows = conn.execute('''SELECT rec_id, title, channel, start_ts, stop_ts, result_json
                               FROM recordings
                               WHERE result_json IS NOT NULL AND result_json != ''
                               ORDER BY start_ts DESC LIMIT 150''').fetchall()
        conn.close()
    except Exception:
        return []

    # Keep the latest historical context for each actual Plex file.
    candidates = {}
    for row in rows:
        try:
            result = json.loads(row['result_json'] or '{}')
        except (TypeError, ValueError):
            continue
        saved_path = result.get('plex_path')
        expected = float(row['stop_ts'] or 0) - float(row['start_ts'] or 0)
        if not saved_path or expected < 900:
            continue
        path = os.path.realpath(saved_path)
        try:
            is_plex_file = os.path.commonpath([plex_root, path]) == plex_root
        except ValueError:
            is_plex_file = False
        if not is_plex_file or not os.path.isfile(path) or path in candidates:
            continue
        candidates[path] = {'rec_id': row['rec_id'], 'title': row['title'],
                            'channel': row['channel'], 'expected': expected}

    try:
        from recording_agent import probe_media
    except Exception:
        return []
    reports = []
    for path, item in candidates.items():
        try:
            probe = probe_media(path, cfg.get('ffprobe', 'ffprobe'), timeout=20)
            actual = float(probe.get('duration') or 0)
        except Exception:
            continue
        # A five-percent allowance avoids flagging normal guide padding while
        # still catching a clearly cut-off movie.
        if actual and actual < item['expected'] * 0.95:
            reports.append({**item, 'actual': actual, 'file_name': os.path.basename(path),
                            'height': probe.get('height') or 0})
    return reports


@app.route('/epg-web/api/recording-health/incomplete-plex')
def api_incomplete_plex_copies():
    return jsonify({'copies': _incomplete_plex_copy_reports()})


@app.route('/epg-web/api/recording-health/incomplete-plex/trash', methods=['POST'])
def api_trash_incomplete_plex_copy():
    """Move one currently verified incomplete Plex file to the user's Trash."""
    rec_id = str((request.json or {}).get('rec_id') or '')
    copy = next((item for item in _incomplete_plex_copy_reports()
                 if str(item['rec_id']) == rec_id), None)
    if not copy:
        return jsonify({'ok': False,
                        'error': 'That Plex copy is no longer flagged incomplete. Nothing was moved.'}), 409

    cfg = load_config()
    plex_root = os.path.realpath(cfg.get('plex_path', '/Volumes/Plex/Movies'))
    # Resolve the selected record's stored path only after it has passed the
    # current-duration check above; never accept a client-supplied path.
    conn = sqlite3.connect(_guide_db_path(), timeout=30)
    row = conn.execute('SELECT result_json FROM recordings WHERE rec_id=?', (rec_id,)).fetchone()
    conn.close()
    try:
        path = os.path.realpath(json.loads((row or [''])[0] or '{}').get('plex_path', ''))
        if os.path.commonpath([plex_root, path]) != plex_root or not os.path.isfile(path):
            raise ValueError('Plex file is unavailable')
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return jsonify({'ok': False, 'error': f'Could not safely locate the Plex file: {exc}'}), 400

    trash_dir = os.path.expanduser('~/.Trash')
    os.makedirs(trash_dir, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(path))
    destination = os.path.join(trash_dir, os.path.basename(path))
    suffix = 2
    while os.path.exists(destination):
        destination = os.path.join(trash_dir, f'{stem} ({suffix}){ext}')
        suffix += 1
    try:
        shutil.move(path, destination)
    except OSError as exc:
        return jsonify({'ok': False, 'error': f'Could not move file to Trash: {exc}'}), 500
    # Plex movies normally live in their own title folder. Clean up that folder
    # only when it contains nothing at all after the selected file was moved.
    # A folder containing artwork, subtitles, or another version is left alone.
    folder_removed = False
    parent = os.path.dirname(path)
    if parent != plex_root:
        try:
            if not os.listdir(parent):
                os.rmdir(parent)
                folder_removed = True
        except OSError:
            pass
    return jsonify({'ok': True, 'moved': copy['file_name'], 'folder_removed': folder_removed})


def _plex_transfer_debris():
    """Return abandoned legacy `.part.mp4` files in the Plex movie library.

    The current transfer code uses a different temporary suffix and renames it
    atomically.  These older `.part.mp4` files are failed-transfer leftovers,
    not playable Plex movies.  We intentionally do not include current
    `.partial` files, which could still be in an active transfer.
    """
    root = os.path.realpath(load_config().get('plex_path', '/Volumes/Plex/Movies'))
    if not os.path.isdir(root):
        return []
    debris = []
    try:
        for directory, _dirs, names in os.walk(root):
            for name in names:
                if not name.lower().endswith('.part.mp4'):
                    continue
                path = os.path.realpath(os.path.join(directory, name))
                try:
                    if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
                        continue
                    stat = os.stat(path)
                except (OSError, ValueError):
                    continue
                debris.append({
                    'relative_path': os.path.relpath(path, root),
                    'file_name': name,
                    # Legacy transfer names are the original movie title plus
                    # the temporary extension.  Keep it so the UI can offer a
                    # deliberate re-record before the leftover is discarded.
                    'title': name[:-len('.part.mp4')],
                    'size': stat.st_size,
                    'modified': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %I:%M %p'),
                })
    except OSError:
        pass
    # Surface a queued retry directly beside its abandoned predecessor.  This
    # prevents a second click from queuing the same movie again.
    if debris:
        try:
            conn = sqlite3.connect(_guide_db_path(), timeout=30)
            conn.row_factory = sqlite3.Row
            active = conn.execute('''SELECT title, channel, start_ts FROM recordings
                                     WHERE start_ts > ? AND status IN
                                     ('queued','scheduled','agent_claimed','preflight','waiting','recording',
                                      'converting','awaiting_transfer','transferring')''',
                                  (time.time(),)).fetchall()
            conn.close()
            queued = {str(row['title']).strip().lower(): dict(row) for row in active}
            for item in debris:
                retry = queued.get(str(item['title']).strip().lower())
                if retry:
                    item['retry_queued'] = True
                    item['retry_channel'] = retry.get('channel') or ''
                    item['retry_start_ts'] = retry.get('start_ts')
        except Exception:
            pass
    return sorted(debris, key=lambda item: item['modified'], reverse=True)


@app.route('/epg-web/api/recording-health/plex-transfer-debris')
def api_plex_transfer_debris():
    return jsonify({'files': _plex_transfer_debris()})


@app.route('/epg-web/api/recording-health/plex-transfer-debris/trash', methods=['POST'])
def api_trash_plex_transfer_debris():
    """Move one abandoned legacy partial file and its matching log to Trash."""
    requested = str((request.json or {}).get('relative_path') or '')
    permanent = bool((request.json or {}).get('permanent'))
    root = os.path.realpath(load_config().get('plex_path', '/Volumes/Plex/Movies'))
    path = os.path.realpath(os.path.join(root, requested))
    try:
        if (os.path.commonpath([root, path]) != root or not os.path.isfile(path)
                or not path.lower().endswith('.part.mp4')):
            raise ValueError('File is not a safe abandoned transfer item')
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400

    parent = os.path.dirname(path)
    base = os.path.basename(path)[:-len('.part.mp4')]
    # Only take logs with the exact same title stem; unrelated logs remain.
    related = [path]
    for suffix in ('.convert.ffmpeg.log', '.ffmpeg.log'):
        log = os.path.join(parent, base + suffix)
        if os.path.isfile(log):
            related.append(log)
    trash_dir = os.path.expanduser('~/.Trash')
    os.makedirs(trash_dir, exist_ok=True)
    moved, errors = [], []
    for source in related:
        if permanent:
            try:
                os.remove(source)
                moved.append(os.path.basename(source))
            except OSError as exc:
                errors.append(f'{os.path.basename(source)}: {exc}')
            continue
        stem, ext = os.path.splitext(os.path.basename(source))
        destination = os.path.join(trash_dir, os.path.basename(source))
        suffix = 2
        while os.path.exists(destination):
            destination = os.path.join(trash_dir, f'{stem} ({suffix}){ext}')
            suffix += 1
        try:
            shutil.move(source, destination)
            moved.append(os.path.basename(source))
        except OSError as exc:
            errors.append(f'{os.path.basename(source)}: {exc}')
    folder_removed = False
    if moved:
        try:
            if not os.listdir(parent):
                os.rmdir(parent)
                folder_removed = True
        except OSError:
            pass
    return jsonify({'ok': not errors, 'moved': moved, 'errors': errors,
                    'folder_removed': folder_removed})


@app.route('/epg-web/api/recording-health/plex-transfer-debris/rerecord', methods=['POST'])
def api_rerecord_plex_transfer_debris():
    """Queue one safe retry for a legacy failed transfer, if it is still in guide."""
    requested = str((request.json or {}).get('relative_path') or '')
    debris = next((item for item in _plex_transfer_debris()
                   if item['relative_path'] == requested), None)
    if not debris:
        return jsonify({'ok': False, 'error': 'That transfer leftover is no longer available.'}), 409
    candidate, detail = _best_incomplete_rerecord(debris['title'], 0)
    if detail.get('already_queued'):
        queued = detail['already_queued']
        return jsonify({'ok': True, 'duplicate': True, 'channel': queued['channel'],
                        'start_ts': queued['start_ts']})
    if not candidate:
        return jsonify({'ok': False, 'error': detail.get('error', 'No re-recording found')}), 404

    rec = _queue_best_retry(debris['title'], candidate, 're-recording abandoned Plex transfer')
    if not rec:
        return jsonify({'ok': False, 'error': 'Could not save the re-recording'}), 500
    return jsonify({'ok': True, 'channel': rec['channel'], 'start_ts': rec['start_ts']})


@app.route('/epg-web/api/recording-health/plex-transfer-debris/rerecord-all', methods=['POST'])
def api_rerecord_all_plex_transfer_debris():
    """Archive every old partial, queue current matches, watch the rest."""
    files = _plex_transfer_debris()
    scheduled = watching = cleaned = failed = 0
    for item in files:
        candidate, detail = _best_incomplete_rerecord(item['title'], 0)
        if candidate:
            rec = _queue_best_retry(item['title'], candidate, 're-recording abandoned Plex transfer')
            if rec:
                scheduled += 1
            else:
                _watch_abandoned_transfer(item['title']); watching += 1
        elif detail.get('already_queued'):
            scheduled += 1
        else:
            _watch_abandoned_transfer(item['title']); watching += 1
        # Reuse the same strict path validation and Trash behavior as one-file cleanup.
        with app.test_request_context('/epg-web/api/recording-health/plex-transfer-debris/trash',
                                      method='POST', json={'relative_path': item['relative_path'], 'permanent': True}):
            response = api_trash_plex_transfer_debris()
            payload = response[0].get_json() if isinstance(response, tuple) else response.get_json()
            if payload.get('ok'):
                cleaned += 1
            else:
                failed += 1
    return jsonify({'ok': True, 'total': len(files), 'scheduled': scheduled,
                    'watching': watching, 'cleaned': cleaned, 'failed': failed})


def _best_incomplete_rerecord(title, expected_seconds):
    """Choose one clean, reliable, recordable future airing for a retry."""
    cfg = load_config()
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    now = time.time()
    try:
        conn = sqlite3.connect(db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        # Do not stack retries for the same film. A user can cancel the queued
        # retry first if they intentionally want a different airing.
        queued = conn.execute('''SELECT title, channel, start_ts FROM recordings
                                 WHERE lower(title)=lower(?) AND start_ts > ?
                                   AND status IN ('queued','scheduled','agent_claimed','preflight',
                                                  'waiting','recording','converting','awaiting_transfer','transferring')
                                 ORDER BY start_ts LIMIT 1''', (title, now)).fetchone()
        if queued:
            conn.close()
            return None, {'already_queued': dict(queued)}
        rows = conn.execute('''SELECT channel_id, channel_name, start_utc, end_utc
                               FROM guide
                               WHERE lower(title)=lower(?) AND start_utc > ?
                               ORDER BY start_utc LIMIT 250''',
                            (title, datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S'))).fetchall()
        # Old transfer folders sometimes omit the year found in the guide.
        # Fall back to a narrow title-prefix search, then normalize before use.
        if not rows:
            base_title = re.sub(r'\s*\(\d{4}\)\s*$', '', str(title)).strip()
            rough = conn.execute('''SELECT title, channel_id, channel_name, start_utc, end_utc
                                    FROM guide WHERE lower(title) LIKE lower(?) AND start_utc > ?
                                    ORDER BY start_utc LIMIT 500''',
                                 (base_title + '%', datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S'))).fetchall()
            wanted_key = _norm_plex_show(base_title)
            rows = [row for row in rough if _norm_plex_show(row['title']) == wanted_key]
        conn.close()
    except Exception as exc:
        return None, {'error': str(exc)}

    reliability = _channel_recording_reliability()
    # A FILM is re-recorded only from a commercial-free English channel (a copy with ads is not wanted: Galaxy Quest on
    # BBC America was offered); an episode of a series keeps any channel, as TV shows normally air with ads.
    films_only_clean = not _title_is_series(title)
    skipped_ads = 0
    candidates = []
    for row in rows:
        try:
            start = datetime.strptime(row['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc).timestamp()
            stop = datetime.strptime(row['end_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc).timestamp()
        except (TypeError, ValueError):
            continue
        channel_id, channel = row['channel_id'], row['channel_name'] or row['channel_id']
        if (stop - start) < expected_seconds * 0.90:
            continue
        if films_only_clean and not _is_rerecord_channel(channel):
            skipped_ads += 1
            continue
        if (_is_foreign_recording_feed(channel)
                or _is_automatic_recording_quarantined_channel(channel)):
            continue
        _url, stream_error, stream_debug = _resolve_recording_source(channel_id, start, stop)
        if stream_error or _recent_same_source_failure(title, channel_id):
            continue
        quality = _saved_stream_quality(channel_id) or {}
        rel = reliability.get(channel_id, {})
        reliability_rank = {'reliable': 2, 'warning': 1, 'suspect': 0}.get(rel.get('level'), 1)
        candidates.append({
            'channel_id': channel_id, 'channel': channel, 'start_ts': start, 'stop_ts': stop,
            'stream_id': str(stream_debug.get('stream_id') or ''),
            'stream_provider': str(stream_debug.get('provider') or 'primestreams'),
            'stream_extension': str(stream_debug.get('stream_extension') or 'ts'),
            # A clean channel is more valuable than a marginal resolution or
            # bitrate gain.  A warning/suspect feed remains a last resort when
            # it is the only future airing, but never beats a reliable option.
            'score': (reliability_rank, int(quality.get('height') or 0),
                      float(quality.get('fps') or 0),
                      int(quality.get('total_bitrate') or quality.get('video_bitrate') or 0),
                      -start),
        })
    if not candidates:
        if skipped_ads:
            return None, {'error': 'Only airings on channels with commercials were found; none is commercial-free yet'}
        return None, {'error': 'No verified, recordable future airing was found yet'}
    return max(candidates, key=lambda item: item['score']), {}


def _queue_best_retry(title, candidate, decision):
    """Persist a retry selected by `_best_incomplete_rerecord`."""
    retry_id = str(uuid.uuid4())[:8]
    rec = {
        'title': title, 'channel_id': candidate['channel_id'],
        'channel': candidate['channel'], 'start_ts': candidate['start_ts'],
        'stop_ts': candidate['stop_ts'], 'status': 'queued', 'progress': 0,
        'log': [], 'pid': None, 'file': None, 'backend': _recording_backend(),
        'stream_id': candidate['stream_id'], 'episode_title': '', 'season_num': None,
        'stream_provider': candidate.get('stream_provider', 'primestreams'),
        'stream_extension': candidate.get('stream_extension', 'ts'),
        'episode_num': None, 'is_series': False, 'auto_upgrade': False,
    }
    if not _db_upsert_rec(retry_id, rec):
        return None
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.execute('UPDATE recordings SET quality_decision=? WHERE rec_id=?', (decision, retry_id))
        conn.commit(); conn.close()
    except Exception:
        pass
    with _rec_lock:
        _recs[retry_id] = rec
        _rec_cancel_events[retry_id] = threading.Event()
    if rec['backend'] == 'local':
        threading.Thread(target=_run_recording, args=(retry_id,), daemon=True).start()
    return rec


def _title_is_series(title):
    """True when a title is a TV series, not a film: it is on Wanted as a series, a guide listing of it carries episode
    information (an episode type, a season or an episode name), or one of its earlier bookings was numbered.

    Used before a failed booking's title is put on Wanted as a MOVIE: an episode of Leave It to Beaver was added that way.
    """
    clean = str(title or '').strip()
    if not clean:
        return False
    try:
        if db_rows("SELECT 1 FROM wanted_titles WHERE type='series' AND lower(title)=lower(?) LIMIT 1", (clean,)):
            return True
    except Exception:
        pass
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        try:
            if conn.execute("SELECT 1 FROM recordings WHERE lower(title)=lower(?) AND (season_num IS NOT NULL "
                            "OR episode_num IS NOT NULL OR COALESCE(is_series,0)=1) LIMIT 1", (clean,)).fetchone():
                return True
        except sqlite3.Error:
            pass                      # an older database without those columns
        try:
            return bool(conn.execute(
                "SELECT 1 FROM guide WHERE lower(title)=lower(?) AND (prog_type IN ('EP','SH') OR season_num IS NOT NULL "
                "OR COALESCE(episode_title,'')!='') LIMIT 1", (clean,)).fetchone())
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _watch_abandoned_transfer(title, source='abandoned_transfer', skip_series=False):
    """Remember a failed transfer so a later guide refresh can retry it.

    Returns True when the title was put on Wanted, False when it was left off: with ``skip_series`` a title that is a TV
    series is not added (as a movie it would be wrong; episodes are the series pass's job).
    """
    clean = str(title or '').strip()
    if not clean:
        return False
    if skip_series and _title_is_series(clean):
        return False
    try:
        db_run('''INSERT OR IGNORE INTO wanted_titles
                  (title,normalized_title,year,type,source,status,notes,created_at,updated_at)
                  VALUES (?,?,?,?,?,?,?,datetime("now"),datetime("now"))''',
               (clean, _norm_plex_show(clean), '', 'movie', source, 'wanted',
                'Re-record after abandoned Plex transfer'))
        return True
    except Exception as exc:
        print(f'[abandoned-transfer] Could not add {clean!r} to Wanted: {exc}')
        return False


def _auto_schedule_abandoned_transfer_wanted():
    """On a guide refresh, retry a small number of watched failed transfers."""
    try:
        watched = db_rows("SELECT id,title FROM wanted_titles WHERE source IN ('abandoned_transfer','recording_health') AND status='wanted' LIMIT 2")
        for item in watched:
            candidate, detail = _best_incomplete_rerecord(item['title'], 0)
            if not candidate or detail.get('already_queued'):
                continue
            rec = _queue_best_retry(item['title'], candidate, 're-recording abandoned Plex transfer')
            if rec:
                db_run("UPDATE wanted_titles SET status='scheduled',updated_at=datetime('now') WHERE id=?", (item['id'],))
                print(f"[abandoned-transfer] Scheduled watched retry: {item['title']}")
    except Exception as exc:
        print(f'[abandoned-transfer] Watch scan error: {exc}')


@app.route('/epg-web/api/recording-health/incomplete-plex/rerecord', methods=['POST'])
def api_rerecord_incomplete_plex_copy():
    """Queue the strongest safe retry for a currently incomplete Plex copy."""
    rec_id = str((request.json or {}).get('rec_id') or '')
    copy = next((item for item in _incomplete_plex_copy_reports()
                 if str(item['rec_id']) == rec_id), None)
    if not copy:
        return jsonify({'ok': False,
                        'error': 'That Plex copy is no longer flagged incomplete.'}), 409
    candidate, detail = _best_incomplete_rerecord(copy['title'], copy['expected'])
    if detail.get('already_queued'):
        queued = detail['already_queued']
        return jsonify({'ok': True, 'duplicate': True, 'channel': queued['channel'],
                        'start_ts': queued['start_ts']})
    if not candidate:
        return jsonify({'ok': False, 'error': detail.get('error', 'No re-recording found')}), 404

    retry_id = str(uuid.uuid4())[:8]
    rec = {
        'title': copy['title'], 'channel_id': candidate['channel_id'],
        'channel': candidate['channel'], 'start_ts': candidate['start_ts'],
        'stop_ts': candidate['stop_ts'], 'status': 'queued', 'progress': 0,
        'log': [], 'pid': None, 'file': None, 'backend': _recording_backend(),
        'stream_id': candidate['stream_id'], 'episode_title': '', 'season_num': None,
        'episode_num': None, 'is_series': False, 'auto_upgrade': False,
    }
    if not _db_upsert_rec(retry_id, rec):
        return jsonify({'ok': False, 'error': 'Could not save the re-recording'}), 500
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.execute('UPDATE recordings SET quality_decision=? WHERE rec_id=?',
                     ('re-recording incomplete Plex copy', retry_id))
        conn.commit(); conn.close()
    except Exception:
        pass
    with _rec_lock:
        _recs[retry_id] = rec
        _rec_cancel_events[retry_id] = threading.Event()
    if rec['backend'] == 'local':
        threading.Thread(target=_run_recording, args=(retry_id,), daemon=True).start()
    return jsonify({'ok': True, 'id': retry_id, 'channel': candidate['channel'],
                    'start_ts': candidate['start_ts']})


@app.route('/epg-web/api/recording-health/rerecord', methods=['POST'])
def api_rerecord_from_health():
    """Retry a failed/short recording even when it never reached Plex."""
    rec_id = str((request.json or {}).get('rec_id') or '')
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        row = conn.execute('''SELECT rec_id,title,start_ts,stop_ts,status FROM recordings
                              WHERE rec_id=?''', (rec_id,)).fetchone()
        conn.close()
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500
    if not row:
        return jsonify({'ok': False, 'error': 'That recording report no longer exists.'}), 404
    if str(row['status'] or '').lower() in ('recording','converting','awaiting_transfer','transferring'):
        return jsonify({'ok': False, 'error': 'That recording is still active.'}), 409
    expected = max(0, float(row['stop_ts'] or 0) - float(row['start_ts'] or 0))
    candidate, detail = _best_incomplete_rerecord(row['title'], expected)
    if detail.get('already_queued'):
        queued = detail['already_queued']
        return jsonify({'ok': True, 'duplicate': True, 'channel': queued['channel'],
                        'start_ts': queued['start_ts']})
    if not candidate:
        _watch_abandoned_transfer(row['title'], source='recording_health')
        return jsonify({'ok': True, 'watched': True,
                        'message': 'No clean future airing yet; added to Wanted.'})
    rec = _queue_best_retry(row['title'], candidate, 're-recording failed capture')
    if not rec:
        return jsonify({'ok': False, 'error': 'Could not save the re-recording'}), 500
    return jsonify({'ok': True, 'channel': rec['channel'], 'start_ts': rec['start_ts']})

def _recording_log_excerpt(path, max_chars=12000):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_chars))
            text = handle.read()
        return ('[Earlier FFmpeg output omitted]\n' if size > max_chars else '') + text.strip()
    except OSError:
        return ''

@app.route('/epg-web/api/recording-health/raw-logs')
def api_recording_health_raw_logs():
    rec_dir = os.path.expanduser(load_config().get('rec_path', '~/Movies/Recordings'))
    try:
        files = []
        for name in os.listdir(rec_dir):
            if not name.endswith('.ffmpeg.log'):
                continue
            path = os.path.join(rec_dir, name)
            stat = os.stat(path)
            files.append({'name': name, 'size': stat.st_size,
                          'modified': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %I:%M %p')})
        files.sort(key=lambda item: item['name'].lower())
        return jsonify({'ok': True, 'files': files, 'total': sum(item['size'] for item in files)})
    except OSError as exc:
        return jsonify({'ok': False, 'error': f'Cannot read recording folder: {exc}'}), 500

@app.route('/epg-web/api/recording-health/import-logs', methods=['POST'])
def api_import_prior_recording_logs():
    """One-time migration of older raw FFmpeg logs into recording result_json."""
    rec_dir = os.path.expanduser(load_config().get('rec_path', '~/Movies/Recordings'))
    try:
        entries = [name for name in os.listdir(rec_dir) if name.endswith('.ffmpeg.log')]
    except OSError as exc:
        return jsonify({'error': f'Cannot read recording folder: {exc}'}), 500
    conn = sqlite3.connect(_guide_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=30000')
    archived_paths, skipped = [], 0
    try:
        for name in entries:
            match = re.match(r'^(.*)_(\d+)\.ffmpeg\.log$', name)
            if not match:
                skipped += 1
                continue
            title_part, stamp = match.groups()
            rows = conn.execute(
                'SELECT rec_id, title, result_json FROM recordings WHERE CAST(start_ts AS INTEGER)=?',
                (int(stamp),),
            ).fetchall()
            normalized_file_title = re.sub(r'[^a-z0-9]', '', title_part.lower())
            row = next((candidate for candidate in rows if re.sub(
                r'[^a-z0-9]', '', str(candidate['title'] or '').lower()
            ) == normalized_file_title), None)
            if not row:
                skipped += 1
                continue
            try:
                result = json.loads(row['result_json'] or '{}')
            except (TypeError, ValueError):
                result = {}
            excerpt = _recording_log_excerpt(os.path.join(rec_dir, name))
            if not excerpt:
                skipped += 1
                continue
            result['log_excerpt'] = excerpt
            result['log_imported_at'] = datetime.now(timezone.utc).isoformat()
            conn.execute('UPDATE recordings SET result_json=?, updated_at=? WHERE rec_id=?', (
                json.dumps(result), datetime.now(timezone.utc).isoformat(), row['rec_id'],
            ))
            archived_paths.append(os.path.join(rec_dir, name))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    deleted = 0
    for path in archived_paths:
        try:
            os.remove(path)
            deleted += 1
        except OSError:
            pass
    return jsonify({'ok': True, 'imported': len(archived_paths), 'deleted': deleted,
                    'skipped': skipped})

@app.route('/epg-web/api/schedule', methods=['POST'])
def api_post_schedule():
    data = request.json or {}
    action = data.get('action')
    sched = load_schedule()

    if action == 'add':
        prog = data.get('programme', {})
        key = (prog.get('title',''), prog.get('channel_id',''), prog.get('start_fmt',''))
        if not any((r['title'], r['channel_id'], r['start_fmt']) == key for r in sched):
            sched.append({
                'title':      prog.get('title',''),
                'channel':    prog.get('channel',''),
                'channel_id': prog.get('channel_id',''),
                'start_fmt':  prog.get('start_fmt',''),
                'stop_fmt':   prog.get('stop_fmt',''),
                'desc':       prog.get('desc',''),
                'status':     'to_record',
                'added':      datetime.now().strftime('%Y-%m-%d %H:%M'),
            })
            save_schedule(sched)
        return jsonify({'ok': True})

    if action == 'update':
        idx = data.get('index'); status = data.get('status')
        if idx is not None and 0 <= idx < len(sched):
            sched[idx]['status'] = status
            save_schedule(sched)
        return jsonify({'ok': True})

    if action == 'remove':
        idx = data.get('index')
        if idx is not None and 0 <= idx < len(sched):
            sched.pop(idx)
            save_schedule(sched)
        return jsonify({'ok': True})

    return jsonify({'error': 'Unknown action'}), 400

def _upgrade_matches_plex(plex_index, title_key, airing_year):
    """Is this airing safely the same film as a Plex copy, for an automatic upgrade?

    With the airing's year known, only the Plex folder for that year is a match.  With no
    year, the title must be in Plex exactly once: if Plex holds it more than once (a
    remake, say) the airing cannot be matched to one film.
    """
    if airing_year:
        return (title_key, airing_year) in plex_index.get('movie_versions', set())
    return (title_key in plex_index.get('movies', set())
            and plex_index.get('movie_counts', {}).get(title_key, 0) == 1)


def _auto_schedule_movie_upgrades():
    """Queue a few clearly higher-resolution clean-airing Plex replacements.

    This deliberately considers resolution only: source FPS is not a reliable
    measure of a film's quality. It scans the next day and selects the two
    largest resolution jumps; the recording agent keeps the Plex original until
    a complete replacement has been byte-verified on the share.
    """
    try:
        from recording_agent import best_existing_copy, find_plex_candidates
        cfg = load_config()
        guide_db = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
        movie_root = cfg.get('plex_path', '/Volumes/Plex/Movies')
        if not os.path.isdir(movie_root):
            print('[auto-upgrade] Plex Movies is not mounted; skipping')
            return
        plex_index = _plex_wanted_title_index()
        plex_movies = plex_index.get('movies', set())
        if not plex_movies:
            return
        conn = sqlite3.connect(guide_db)
        conn.row_factory = sqlite3.Row
        now_key = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
        until_key = (datetime.now(timezone.utc) + timedelta(days=1)).strftime('%Y%m%d%H%M%S')
        rows = conn.execute('''SELECT title, channel_id, channel_name, start_utc, end_utc,
                COALESCE(year, '') AS year
            FROM guide WHERE prog_type='MV' AND start_utc>? AND start_utc<?
            ORDER BY start_utc''', (now_key, until_key)).fetchall()
        reliability = _channel_recording_reliability()
        candidates_by_title = {}
        for row in rows:
            title_key = _norm_plex_show(row['title'])
            # With the airing's year known, only the Plex folder for THAT year is a match.
            # With no year, the airing cannot be matched to one film if Plex holds the title
            # more than once (a remake, say), so such a title is left alone.
            row_year = _clean_year(row['year'])
            if (_upgrade_matches_plex(plex_index, title_key, row_year)
                    and _is_rerecord_channel(row['channel_name'])
                    and not _is_bad_channel(cfg, row['channel_id'], row['channel_name'])
                    and not _is_automatic_recording_quarantined_channel(row['channel_name'])
                    and reliability.get(row['channel_id'], {}).get('level') != 'suspect'
                    and not _recent_same_source_failure(row['title'], row['channel_id'])):
                candidates_by_title.setdefault((title_key, row_year), []).append(row)
        with _rec_lock:
            active_auto_upgrades = sum(
                1 for rec in _recs.values()
                if rec.get('auto_upgrade') and _rec_is_active(rec)
            )
        slots_remaining = max(0, 2 - active_auto_upgrades)
        upgrade_options = []
        for (title_key, row_year), airings in candidates_by_title.items():
            title = airings[0]['title']
            # Do not schedule a duplicate if this guide refresh is repeated.
            with _rec_lock:
                if any(_rec_is_active(r) and _norm_plex_show(r.get('title', '')) == _norm_plex_show(title)
                       for r in _recs.values()):
                    continue
            _existing_path, existing = best_existing_copy(
                find_plex_candidates(movie_root, title, row_year), cfg.get('ffprobe', 'ffprobe'))
            existing_year = row_year or _plex_title_and_year(os.path.basename(os.path.dirname(str(_existing_path or ''))))[1]
            if not existing:
                continue
            # A title can have several simultaneous guide listings: an SD
            # listing, an unmapped provider duplicate, and the recordable HD
            # source.  Do not discard the title just because the first one has
            # no cached source quality (the Quantum of Solace case).
            candidate = next((airing for airing in airings
                              if (quality := _saved_stream_quality(airing['channel_id'])) and
                              quality.get('height') and
                              int(quality.get('width', 0)) * int(quality.get('height', 0)) >
                              int(existing.get('width', 0)) * int(existing.get('height', 0))), None)
            if not candidate:
                continue
            incoming = _saved_stream_quality(candidate['channel_id'])
            start = datetime.strptime(candidate['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
            stop = datetime.strptime(candidate['end_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
            existing_pixels = int(existing.get('width', 0)) * int(existing.get('height', 0))
            incoming_pixels = int(incoming.get('width', 0)) * int(incoming.get('height', 0))
            upgrade_options.append({
                'title': title, 'candidate': candidate, 'start': start, 'stop': stop,
                'existing': existing, 'incoming': incoming, 'year': existing_year,
                'gain': incoming_pixels - existing_pixels,
            })

        conn.execute('DELETE FROM upgrade_opportunities')
        conn.executemany('''INSERT INTO upgrade_opportunities
            (title,channel_id,channel_name,start_ts,stop_ts,existing_height,incoming_height,gain,scanned_at)
            VALUES (?,?,?,?,?,?,?,?,?)''', [
                (item['title'], item['candidate']['channel_id'], item['candidate']['channel_name'],
                 item['start'].timestamp(), item['stop'].timestamp(),
                 item['existing'].get('height', 0), item['incoming'].get('height', 0),
                 item['gain'], time.time())
                for item in upgrade_options
            ])
        conn.commit()
        for option in sorted(upgrade_options, key=lambda item: item['gain'], reverse=True)[:slots_remaining]:
            # Reuse the normal queueing path so stream mapping, persistence,
            # deduplication, and the recording backend all behave identically.
            with app.test_request_context('/epg-web/api/record', method='POST', json={
                'title': option['title'], 'channel_id': option['candidate']['channel_id'],
                'channel_name': option['candidate']['channel_name'],
                'start_ts': option['start'].timestamp(), 'stop_ts': option['stop'].timestamp(),
                'auto_upgrade': True, 'year': option.get('year', ''), 'origin': 'upgrade',
            }):
                queued = api_record().get_json()
            if queued.get('ok') and not queued.get('dup'):
                print(f'[auto-upgrade] Scheduled {option["title"]}: '
                      f'{option["existing"].get("height", 0)}p → '
                      f'{option["incoming"].get("height", 0)}p')
        conn.close()
    except Exception as exc:
        print(f'[auto-upgrade] Error: {exc}')

_AUTO_WANTED_FAILED = {}          # (folded title, airing start) -> when a source last refused it
_AUTO_WANTED_REASONS = {}         # folded title -> {'reason', 'at'}: why the last pass did not schedule it
AUTO_WANTED_HORIZON_DAYS = 14
AUTO_WANTED_MIN_LEAD_SECONDS = 180
AUTO_WANTED_CHANNEL_CHOICE_DAYS = 7
AUTO_WANTED_REPLACE_WINDOW_DAYS = 3      # a better airing may start up to this long after the queued one
AUTO_WANTED_REPLACE_MIN_LEAD_SECONDS = 600
AUTO_WANTED_MAX_TRIES = 5              # airings of one film tried in a single pass
AUTO_WANTED_RETRY_SECONDS = 6 * 3600
_auto_wanted_lock = threading.Lock()


def _auto_record_wanted_movies(max_new=60):
    """Schedule the next commercial-free airing of every Wanted film that is not in Plex.

    A Wanted film should simply be recorded, with no Record button to press.  Only airings on
    commercial-free English channels are used (the same rule the Wanted list shows), only films
    that Plex does not already hold (the right year), and never a title that already has an active
    recording.  Soonest airings are placed first; one that does not fit the recording slots, or
    whose stream cannot be found, is left for the next pass.  A recording still waiting to start
    on a channel the recorder would not choose today (ads, or a poor record) is replaced when a
    commercial-free airing on a good channel starts no more than three days after it; one already
    started, or starting within ten minutes, is never touched.  Turn it off with
    ``"auto_record_wanted": false`` in the dashboard config.  Returns a small summary dict.
    """
    summary = {'scheduled': [], 'replaced': [], 'skipped': 0, 'disabled': False}
    if not _auto_wanted_lock.acquire(blocking=False):
        return summary                      # a pass is already running
    try:
        cfg = load_config()
        if cfg.get('auto_record_wanted', True) is False:
            summary['disabled'] = True
            return summary
        movie_root = cfg.get('plex_path', '/Volumes/Plex/Movies')
        if not os.path.isdir(movie_root):
            print('[auto-wanted] Plex Movies is not mounted; skipping')
            return summary
        wanted = [w for w in db_rows('SELECT * FROM wanted_titles') if w['type'] != 'series']
        if not wanted:
            return summary
        plex = _plex_wanted_title_index()
        guide_db = _guide_db_path()
        now = time.time()
        now_key = datetime.fromtimestamp(now + AUTO_WANTED_MIN_LEAD_SECONDS, timezone.utc).strftime('%Y%m%d%H%M%S')
        until_key = datetime.fromtimestamp(now + AUTO_WANTED_HORIZON_DAYS * 86400, timezone.utc).strftime('%Y%m%d%H%M%S')
        conn = sqlite3.connect(guide_db, timeout=10)
        conn.row_factory = sqlite3.Row
        rows = conn.execute('''SELECT title, channel_id, channel_name, start_utc, end_utc, COALESCE(year, '') AS year
                               FROM guide WHERE prog_type='MV' AND start_utc>? AND start_utc<?
                               ORDER BY start_utc''', (now_key, until_key)).fetchall()
        conn.close()
        plain = lambda text: re.sub(r'\s*\(\d{4}\)\s*$', '', text or '').strip()      # Sky listings end "(2018)"
        by_title = {}
        for row in rows:
            by_title.setdefault(fold_title(plain(row['title'])), []).append(row)
        reliability = _channel_recording_reliability()
        user_cancelled = _user_cancelled_airings()
        with _rec_lock:
            active = [(rec_id, r) for rec_id, r in _recs.items() if _rec_is_active(r)]
        busy = {fold_title(plain(r.get('title', ''))) for _rec_id, r in active}
        # Queued recordings, not yet started, on a channel the recorder would not choose today.
        replaceable = {}
        for rec_id, r in active:
            if (_rec_status_base(r.get('status')) in ('queued', 'scheduled')
                    and float(r.get('start_ts') or 0) > now + AUTO_WANTED_REPLACE_MIN_LEAD_SECONDS
                    and (not _is_rerecord_channel(r.get('channel'))
                         or _is_bad_channel(cfg, r.get('channel_id'), r.get('channel'))
                         or _channel_history_warning(r.get('channel_id'), reliability))):
                replaceable.setdefault(fold_title(plain(r.get('title', ''))), (rec_id, r))
        options = []
        reasons = {}
        rank_of = lambda channel_id: {'reliable': 0, 'warning': 2}.get(reliability.get(channel_id, {}).get('level'), 1)
        for w in wanted:
            key = fold_title(plain(w['title']))
            year = _clean_year(w['year'])
            title_key = _norm_plex_show(w['title'])
            owned = ((title_key in plex['movies']) if not year
                     else ((title_key, year) in plex.get('movie_versions', set())
                           or title_key in plex.get('unyearred_movies', set())))
            if owned or (key in busy and key not in replaceable):
                summary['skipped'] += 1
                continue
            usable = []
            rejected = []                    # (airing start, plain-words reason) for airings we would have used
            for row in by_title.get(key, []):
                row_year = _clean_year(row['year'])
                if year and row_year and abs(int(year) - int(row_year)) > 1:
                    continue
                if not _is_rerecord_channel(row['channel_name']):
                    continue
                channel = row['channel_name']
                warning = _channel_history_warning(row['channel_id'], reliability)
                why = None
                aired_ts = datetime.strptime(row['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc).timestamp()
                if (str(row['channel_id']), int(aired_ts)) in user_cancelled:
                    why = f'you cancelled the recording of this airing on {channel}'
                elif _is_automatic_recording_quarantined_channel(channel):
                    why = f'{channel} is excluded from automatic recording'
                elif _is_bad_channel(cfg, row['channel_id'], channel):
                    why = f'{channel} is on your bad-channels list'
                elif reliability.get(row['channel_id'], {}).get('level') == 'suspect' or warning:
                    why = (f"{channel} has a poor recording record ({warning['problems']} of {warning['total']} recent recordings went wrong)"
                           if warning else f'{channel} has a poor recording record')
                elif _recent_same_source_failure(row['title'], row['channel_id']):
                    why = f'a recording of this film from {channel} failed in the last 14 days'
                elif now - _AUTO_WANTED_FAILED.get((key, row['start_utc']), 0) < AUTO_WANTED_RETRY_SECONDS:
                    why = f'the last attempt from {channel} was refused (it is tried again later)'
                if why:
                    rejected.append((row['start_utc'], why))
                    continue
                usable.append(row)
            if not usable:
                if rejected:
                    reasons[key] = min(rejected)[1]
                continue
            # Pick the channel as well as the time: among the airings in the first week of what is
            # available, take the one on the channel with the best recent record (proven reliable,
            # then no history, then some failures), and the earliest of those.
            first = min(row['start_utc'] for row in usable)
            horizon = (datetime.strptime(first, '%Y%m%d%H%M%S')
                       + timedelta(days=AUTO_WANTED_CHANNEL_CHOICE_DAYS)).strftime('%Y%m%d%H%M%S')
            ordered = sorted((r for r in usable if r['start_utc'] <= horizon),
                             key=lambda r: (rank_of(r['channel_id']), r['start_utc']))
            ordered += sorted((r for r in usable if r['start_utc'] > horizon), key=lambda r: r['start_utc'])
            replace_id = None
            if key in replaceable:
                old_id, old_rec = replaceable[key]
                limit_ts = float(old_rec.get('start_ts') or 0) + AUTO_WANTED_REPLACE_WINDOW_DAYS * 86400
                ordered = [r for r in ordered if datetime.strptime(r['start_utc'], '%Y%m%d%H%M%S')
                           .replace(tzinfo=timezone.utc).timestamp() <= limit_ts]
                if not ordered:
                    continue                  # the better airings are much later: keep the queued one
                replace_id = old_id
            options.append((ordered[0]['start_utc'], w, ordered, year or _clean_year(ordered[0]['year']), key, replace_id))
        options.sort(key=lambda item: item[0])
        for start_key, w, candidates, year, key, replace_id in options[:max_new]:
            # Try the film's airings in order of preference until one can be queued: a channel with
            # no recording stream mapped, or one with no free slot, should not stop the next airing.
            first_problem = None
            for row in candidates[:AUTO_WANTED_MAX_TRIES]:
                start = datetime.strptime(row['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
                stop = datetime.strptime(row['end_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
                try:
                    with app.test_request_context('/epg-web/api/record', method='POST', json={
                            'title': row['title'], 'channel_id': row['channel_id'],
                            'channel_name': row['channel_name'], 'start_ts': start.timestamp(),
                            'stop_ts': stop.timestamp(), 'year': year, 'origin': 'wanted'}):
                        answer = api_record()
                    response = answer[0] if isinstance(answer, tuple) else answer
                    result = response.get_json() or {}
                except Exception as exc:
                    result = {'ok': False, 'error': str(exc)}
                if result.get('ok'):
                    first_problem = None
                    if result.get('dup'):
                        break
                    summary['scheduled'].append(f"{row['title']} ({year}) on {row['channel_name']}")
                    print(f"[auto-wanted] Scheduled {row['title']} ({year}) on {row['channel_name']} at {row['start_utc']}")
                    if replace_id:
                        # The better airing is queued, so the one on the weaker channel can go.
                        try:
                            with app.test_request_context('/epg-web/api/record/cancel', method='POST', json={'id': replace_id}):
                                api_rec_cancel()
                            summary['replaced'].append(f"{row['title']} ({year}): {replaceable[key][1].get('channel')} replaced by {row['channel_name']}")
                            print(f"[auto-wanted] Replaced the {replaceable[key][1].get('channel')} recording of {row['title']} with {row['channel_name']}")
                        except Exception as exc:
                            print(f"[auto-wanted] Could not cancel the earlier recording of {row['title']}: {exc}")
                    break
                if result.get('slot_full'):
                    problem = f"all recording slots are busy when it airs on {row['channel_name']}"
                else:
                    _AUTO_WANTED_FAILED[(key, row['start_utc'])] = now
                    error = str(result.get('error', 'refused'))
                    detail = str(result.get('detail', '') or '')
                    if 'not airing on any mapped provider channel' in error:
                        problem = (f"{row['channel_name']} cannot be recorded then: {detail}" if detail else
                                   f"no recording stream is mapped for {row['channel_name']}, so that airing cannot be recorded")
                    else:
                        problem = f'the dashboard refused it: {error}'
                    print(f"[auto-wanted] Could not schedule {row['title']} on {row['channel_name']}: {error}" + (f" -- {detail}" if detail else ""))
                first_problem = first_problem or problem
            if first_problem:
                reasons[key] = first_problem + (' (the next pass tries again)' if len(candidates) > 1 else '')
        _AUTO_WANTED_REASONS.clear()
        _AUTO_WANTED_REASONS.update({k: {'reason': v, 'at': now} for k, v in reasons.items()})
        return summary
    except Exception as exc:
        print(f'[auto-wanted] Error: {exc}')
        return summary
    finally:
        _auto_wanted_lock.release()


_auto_wanted_series_lock = threading.Lock()


def _auto_record_wanted_series():
    """Queue the missing episodes of every Wanted series, as an active series rule would.

    For each Wanted series this schedules the upcoming airings of episodes Plex does not already
    have (the same logic as a "Record series" rule), so a series on Wanted records itself.
    Returns how many airings were queued.
    """
    if not _auto_wanted_series_lock.acquire(blocking=False):
        return 0
    try:
        cfg = load_config()
        if cfg.get('auto_record_wanted', True) is False:
            return 0
        titles = [w['title'] for w in db_rows("SELECT title FROM wanted_titles WHERE type='series'")]
        total = 0
        for title in titles:
            total += _schedule_series_airings(
                title, _guide_db_path(), cfg.get('db_path', '/Volumes/EPG/Movies.db'),
                cfg.get('timezone', 'America/New_York'))
        if total:
            print(f'[auto-wanted] queued {total} airing(s) for Wanted series')
        return total
    except Exception as exc:
        print(f'[auto-wanted] series error: {exc}')
        return 0
    finally:
        _auto_wanted_series_lock.release()


def _auto_record_wanted():
    """One pass over everything on Wanted: films first, then series."""
    return {'movies': _auto_record_wanted_movies(), 'series': _auto_record_wanted_series()}


_AUTO_WANTED_BACKGROUND = True        # the tests turn this off so no stray pass runs during them


def _start_auto_wanted_pass():
    """Run one pass over Wanted in the background (after a guide refresh, or when a title is added)."""
    if _AUTO_WANTED_BACKGROUND:
        threading.Thread(target=_auto_record_wanted, name='epg-auto-wanted', daemon=True).start()


STALE_BOOKING_GRACE_SECONDS = 600       # a booking is closed out this long after its window ended without it ever running


def _expire_missed_bookings(now=None):
    """Close out bookings that were queued, whose time passed and that never ran; returns how many.

    The start-up tidy-up covers only recordings the dashboard runs itself, so a booking handed to the recorder that never
    started (the recorder was not running) stayed ``queued`` for ever: rows from August were still there on Nov 30.  They
    become ``skipped_too_short`` (the status the start-up tidy-up already uses for a window that passed), with a plain
    reason.  Nothing is deleted, and a booking still inside its window, or ended less than ``STALE_BOOKING_GRACE_SECONDS``
    ago, is left alone.
    """
    now = time.time() if now is None else now
    reason = 'Never started: its time passed before the recorder picked it up'
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.execute('PRAGMA busy_timeout=10000')
        ids = [r[0] for r in conn.execute("SELECT rec_id FROM recordings WHERE status IN ('queued','scheduled') AND stop_ts<=?",
                                          (now - STALE_BOOKING_GRACE_SECONDS,)).fetchall()]
        if ids:
            conn.execute("UPDATE recordings SET status='skipped_too_short', failure_reason=? "
                         "WHERE status IN ('queued','scheduled') AND stop_ts<=?", (reason, now - STALE_BOOKING_GRACE_SECONDS))
            conn.commit()
        conn.close()
    except sqlite3.Error as exc:
        print(f'[recdb] could not close out missed bookings: {exc}')
        return 0
    if ids:
        with _rec_lock:
            for rec_id in ids:
                rec = _recs.get(rec_id)
                if rec and _rec_status_base(rec.get('status')) in ('queued', 'scheduled'):
                    rec.update({'status': 'skipped_too_short', 'failure_reason': reason})
    return len(ids)


def _auto_record_wanted_loop():
    """Look for new Wanted airings every half hour, so a film added to Wanted is picked up soon."""
    time.sleep(90)
    while True:
        try:                      # first, and quick: the Eaglecast expiry check below can take a long time
            closed = _expire_missed_bookings()
            if closed:
                print(f'[recdb] closed out {closed} booking(s) that never started')
        except Exception as exc:
            print(f'[recdb] missed-booking cleanup error: {exc}')
        _move_bookings_past_expiry()
        try:
            _auto_record_wanted()
        except Exception as exc:
            print(f'[auto-wanted] loop error: {exc}')
        try:
            result = _rebalance_slots(True)
            if result.get('moves') or result.get('not_recorded'):
                print(f"[slots] moved {len(result['moves'])} booking(s), {len(result['not_recorded'])} not recorded "
                      f"because a film needed the connection")
        except Exception as exc:
            print(f'[slots] rebalance error: {exc}')
        try:                      # then whatever still overlaps on one connection: keep the best, drop the rest
            fixed = _fix_overlaps(True)
            for item in fixed['dropped']:
                print(f"[overlap-fix] not recording {item['title']!r} ({item['when']}, {item['provider']}): {item.get('reason', '')}")
        except Exception as exc:
            print(f'[overlap-fix] error: {exc}')
        time.sleep(1800)


@app.route('/epg-web/api/upgrade-opportunities')
def api_upgrade_opportunities():
    """Return the latest non-scheduled Plex resolution upgrades for review."""
    try:
        conn = sqlite3.connect(_guide_db_path())
        conn.row_factory = sqlite3.Row
        rows = conn.execute('''SELECT * FROM upgrade_opportunities
            WHERE stop_ts>? ORDER BY gain DESC, start_ts LIMIT 100''', (time.time(),)).fetchall()
        conn.close()
        with _rec_lock:
            active = {(r.get('title', '').lower(), round(r.get('start_ts', 0)))
                      for r in _recs.values() if _rec_is_active(r)}
        items = []
        for row in rows:
            item = dict(row)
            item['scheduled'] = (item['title'].lower(), round(item['start_ts'])) in active
            items.append(item)
        return jsonify({'opportunities': items})
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500

def _wanted_auto_reason(plain_title):
    """Why the last automatic pass did not schedule this Wanted film (only a recent answer counts)."""
    entry = _AUTO_WANTED_REASONS.get(fold_title(plain_title))
    return entry['reason'] if entry and time.time() - entry['at'] < 3 * 3600 else None


def _wanted_scheduled_summary(active_recs, plain_title):
    """The soonest active recording of a Wanted title, and how many there are: what the list shows."""
    key = fold_title(plain_title)
    matches = sorted((r for r in active_recs if fold_title(re.sub(r'\s*\(\d{4}\)\s*$', '', r.get('title', '') or '')) == key),
                     key=lambda r: r['start_ts'])
    if not matches:
        return None
    first = matches[0]
    return {'count': len(matches), 'channel': first.get('channel') or first.get('channel_id') or '',
            'start_ts': first['start_ts'], 'status': _rec_status_base(first.get('status')),
            'commercial_free': bool(_is_rerecord_channel(first.get('channel')))}


def _wanted_age(created_at, now=None):
    """(whole days since a wanted title was added, 'Nov 25, 2026') from the table's UTC time text; (None, '') if unknown."""
    now = time.time() if now is None else now
    try:
        added = datetime.strptime(str(created_at or '')[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None, ''
    return max(0, int((now - added) // 86400)), _local_dt(added).strftime('%b %-d, %Y')


@app.route('/epg-web/api/recommendations')
def api_recommendations():
    # Wanted titles from DB cross-referenced with guide
    wanted = db_rows('SELECT * FROM wanted_titles ORDER BY status, title')
    now_ts = datetime.now(timezone.utc).timestamp()

    # Build all future airings by title.  A commercial-supported channel is
    # still a valid source; only source-resolution decides whether it can be
    # recorded.
    future_airings = {}
    if _epg['programmes']:
        for p in _epg['programmes']:
            if p['stop_ts'] <= now_ts:
                continue
            t = p['title'].lower()
            future_airings.setdefault(t, []).append(p)
            bare = re.sub(r'\s*\(\d{4}\)\s*$', '', t).strip()
            if bare and bare != t:
                future_airings.setdefault(bare, []).append(p)       # "Bohemian Rhapsody (2018)" also counts as "Bohemian Rhapsody"

    plex_titles = _plex_wanted_title_index()
    private_set = _private_titles()
    auto_record = load_config().get('auto_record_wanted', True) is not False
    reliability = _channel_recording_reliability()
    strip_year = lambda text: re.sub(r'\s*\(\d{4}\)\s*$', '', text or '').strip()
    with _rec_lock:
        active_recs = [r for r in _recs.values() if _rec_is_active(r) and r.get('start_ts') is not None]
        active_upgrade_titles = {
            _norm_plex_show(r.get('title', '')) for r in _recs.values()
            if _rec_is_active(r)
        }
    result = []
    for w in wanted:
        candidates = (future_airings.get(w['title'].lower()) or
                      future_airings.get(w['normalized_title'].lower() if w['normalized_title'] else '') or [])
        is_series_wanted = w['type'] == 'series'
        wanted_year_now = _clean_year(w['year'])
        if wanted_year_now and not is_series_wanted:
            # An airing the guide says is another film (a remake) is not this film's airing.
            candidates = [a for a in candidates if not a.get('year') or a.get('year') == wanted_year_now]
        # A wanted film is offered only from a commercial-free English channel (HBO, Starz,
        # Showtime and the like): an ad-supported channel such as AMC is not suggested.  A series
        # is different: TV shows normally air on channels with ads.
        ad_supported_only = False
        if not is_series_wanted:
            clean_candidates = [a for a in candidates if _is_rerecord_channel(a.get('channel'))]
            ad_supported_only = bool(candidates) and not clean_candidates
            candidates = clean_candidates
        airing = next(iter(candidates), None)
        title_key = _norm_plex_show(w['title'])
        wanted_year = str(w['year'] or '').strip()
        # With a year, only a folder for THAT year counts.  A folder with no year in its
        # name could be a different film with the same title, so it is flagged, not assumed.
        in_movies = (title_key in plex_titles['movies'] if not wanted_year else
                     (title_key, wanted_year) in plex_titles.get('movie_versions', set()))
        year_unknown = bool(wanted_year and not in_movies and
                            title_key in plex_titles.get('unyearred_movies', set()))
        in_shows = title_key in plex_titles['shows']
        if is_series_wanted and wanted_year and in_shows:
            # A show folder for another year is a different show (a reboot).  While the
            # library is being renamed, a folder with no year still counts.
            in_shows = ((title_key, wanted_year) in plex_titles.get('show_versions', set()) or
                        title_key in plex_titles.get('unyearred_shows', set()))
        if in_movies and not is_series_wanted:
            # A film we already have is offered for recording again only from a
            # commercial-free English channel.
            airing = next((a for a in candidates if _is_rerecord_channel(a.get('channel'))), None)
        result.append({
            'id':         w['id'],
            'title':      w['title'],
            'year':       w['year'],
            'type':       w['type'],
            'commercial_free_only': False,
            'status':     w['status'],
            'notes':      w['notes'],
            'source':     w['source'],
            'imdb_id':    w['imdb_id'],
            'updated_at': w['updated_at'],
            'age_days':   _wanted_age(w.get('created_at'))[0],
            'added':      _wanted_age(w.get('created_at'))[1],
            'next_airing': airing,
            'auto_record': auto_record,
            'channel_poor': bool(airing and _channel_history_warning(airing.get('channel_id'), reliability)),
            'scheduled': _wanted_scheduled_summary(active_recs, strip_year(w['title'])),
            'auto_reason': _wanted_auto_reason(strip_year(w['title'])),
            'ad_supported_only': ad_supported_only,
            'in_plex': in_movies or in_shows,
            'private': (title_key, wanted_year) in private_set,
            'plex_year_unknown': year_unknown,
            'upgrade_scheduled': bool(in_movies and title_key in active_upgrade_titles),
            'plex_kind': ('Movie' if in_movies else '') + (' & TV' if in_movies and in_shows else 'TV' if in_shows else ''),
        })
    return jsonify({'recommendations': result,
                    'guide_loading': bool(_startup_status['loading'] or _startup_status['background_loading'])})


@app.route('/epg-web/api/recommendations/movie-upgrade')
def api_recommendation_movie_upgrade():
    """Compare the next clean movie airing against its existing Plex copy."""
    title = request.args.get('title', '').strip()
    year = request.args.get('year', '').strip()
    if not title:
        return jsonify({'error': 'title is required'}), 400
    cfg = load_config()
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    movie_root = cfg.get('plex_path', '/Volumes/Plex/Movies')
    clean_title = re.sub(r'\s*\(\d{4}\)\s*$', '', title).strip()
    try:
        from recording_agent import (best_existing_copy, find_plex_candidates,
                                     probe_media, quality_decision)
        plex_candidates = find_plex_candidates(movie_root, title)
        if re.fullmatch(r'\d{4}', year):
            plex_candidates = [path for path in plex_candidates if re.search(
                rf'\({re.escape(year)}\)$', os.path.basename(os.path.dirname(path))
            )]
        existing_path, existing = best_existing_copy(plex_candidates, cfg.get('ffprobe', 'ffprobe'))
        if not existing:
            return jsonify({'error': 'No Plex movie copy found'}), 404
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute('''SELECT channel_id, channel_name, start_utc, end_utc
            FROM guide WHERE (lower(title)=lower(?) OR lower(title)=lower(?))
            AND end_utc>? ORDER BY start_utc LIMIT 60''', (
                title, clean_title, datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
            )).fetchall()
        conn.close()
        # Recording a film we already have again: only from a commercial-free English channel.
        rows = [row for row in rows if _is_rerecord_channel(row['channel_name'])]
        candidate = next(iter(rows), None)
        if not candidate:
            return jsonify({'better': False, 'decision': 'No future airing found'})
        start = datetime.strptime(candidate['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
        stop = datetime.strptime(candidate['end_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
        url, stream_error, _debug = _resolve_recording_source(
            candidate['channel_id'], start.timestamp(), stop.timestamp()
        )
        if stream_error:
            return jsonify({'better': False, 'decision': 'The next airing is not recordable'})
        incoming = probe_media(url, ffprobe=cfg.get('ffprobe', 'ffprobe'), timeout=45)
        better, decision = quality_decision(existing, incoming)
        return jsonify({
            'better': better, 'decision': decision,
            'airing': {
                'channel_id': candidate['channel_id'],
                'channel_name': candidate['channel_name'],
                'start_ts': start.timestamp(), 'stop_ts': stop.timestamp(),
                'episode_title': '', 'season_num': None, 'episode_num': None,
            },
        })
    except Exception as exc:
        return jsonify({'error': f'Unable to compare: {exc}'}), 502


_PLEX_VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.m4v', '.avi', '.mov', '.ts', '.wmv', '.mpg', '.mpeg'}


def _folder_has_video(path, depth=2):
    """Does this library folder (or a folder inside it, ``depth`` levels down) hold a video file?

    An empty folder left behind after a film was deleted is not "in Plex".  If the folder
    cannot be read, assume it does: a real film must never be hidden by a read error.
    """
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.startswith('.'):
                    continue
                if entry.is_file() and os.path.splitext(entry.name)[1].lower() in _PLEX_VIDEO_EXTENSIONS:
                    return True
                if depth > 1 and entry.is_dir() and _folder_has_video(entry.path, depth - 1):
                    return True
    except OSError:
        return True
    return False


def _private_movies_path(cfg):
    """Folder, outside the Plex Movies library, where private films are kept."""
    configured = str(cfg.get('private_movies_path', '') or '').strip()
    if configured:
        return os.path.expanduser(configured)
    return os.path.join(os.path.dirname(os.path.abspath(cfg.get('plex_path', '/Volumes/Plex/Movies'))),
                        'Movies Private')


def _plex_wanted_title_index():
    """Cache top-level Plex movie/show names for the Wanted Titles badges."""
    cfg = load_config()
    movie_root = cfg.get('plex_path', '/Volumes/Plex/Movies')
    tv_root = _plex_tv_path(cfg)
    private_root = _private_movies_path(cfg)
    roots = (movie_root, tv_root, private_root)
    now = time.time()
    if (_plex_title_cache['roots'] == roots and now - _plex_title_cache['loaded_at'] < 300):
        return _plex_title_cache
    movies, movie_versions, unyearred_movies, shows = set(), set(), set(), set()
    movie_counts = {}
    show_versions, unyearred_shows = set(), set()
    # Private films live outside the Plex library but still count as films we have, so
    # they are never offered for recording again.
    for library in (movie_root, private_root):
        try:
            for entry in os.scandir(library):
                if entry.name.startswith('.'):
                    continue
                if entry.is_dir() and not _folder_has_video(entry.path):
                    continue            # an empty folder is not a film in Plex
                title = entry.name if entry.is_dir() else os.path.splitext(entry.name)[0]
                match = re.match(r'^(.*?)\s*\((\d{4})\)\s*$', title)
                year = match.group(2) if match else ''
                title = (match.group(1) if match else title).strip()
                if title:
                    key = _norm_plex_show(title)
                    movies.add(key)
                    movie_counts[key] = movie_counts.get(key, 0) + 1
                    if year:
                        movie_versions.add((key, year))
                    else:
                        unyearred_movies.add(key)
        except OSError:
            pass
    try:
        for entry in os.scandir(tv_root):
            if entry.is_dir() and not entry.name.startswith(('.', '_')):
                show_title, show_year = _plex_title_and_year(entry.name)
                shows.add(_norm_plex_show(show_title))
                if show_year:
                    show_versions.add((_norm_plex_show(show_title), show_year))
                else:
                    unyearred_shows.add(_norm_plex_show(show_title))
    except OSError:
        pass
    _plex_title_cache.update({
        'roots': roots, 'loaded_at': now, 'movies': movies,
        'movie_versions': movie_versions, 'unyearred_movies': unyearred_movies,
        'shows': shows, 'movie_counts': movie_counts,
        'show_versions': show_versions, 'unyearred_shows': unyearred_shows,
    })
    return _plex_title_cache

def _queued_bookings_for_title(title):
    """Ids of the bookings of a title that are queued and have not started (what removing a Wanted series leaves behind)."""
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        rows = conn.execute("SELECT rec_id FROM recordings WHERE lower(title)=lower(?) AND status IN ('queued','scheduled') "
                            "AND stop_ts>? ORDER BY start_ts", (str(title or '').strip(), time.time())).fetchall()
        conn.close()
    except sqlite3.Error:
        return []
    return [r[0] for r in rows]


@app.route('/epg-web/api/wanted', methods=['POST'])
def api_wanted():
    data = request.json or {}
    action = data.get('action')
    if action == 'add':
        title = data.get('title','').strip()
        year  = str(data.get('year','')).strip()
        imdb_id = str(data.get('imdb_id','')).strip()
        item_type = data.get('type','movie')
        if not title:
            return jsonify({'error': 'Choose a title first.'}), 400
        year = _clean_year(year)
        if not year:
            what = 'A series' if item_type == 'series' else 'A movie'
            return jsonify({'error': f'{what} needs a year. Pick it from the list so the right title is recorded.'}), 400
        norm  = title.lower().replace("'",'').replace('-',' ')
        # The chooser supplies OMDb's canonical title, year, and IMDb ID.
        # Preserve that provenance so a typed nickname never becomes the
        # identity used for future guide matching.
        db_run('''INSERT OR IGNORE INTO wanted_titles
                  (title,normalized_title,year,imdb_id,type,source,status,created_at,updated_at)
                  VALUES (?,?,?,?,?,?,?,datetime("now"),datetime("now"))''',
               (title, norm, year, imdb_id, item_type,
                'imdb' if imdb_id else 'manual', 'wanted'))
        _start_auto_wanted_pass()
        return jsonify({'ok': True})
    if action == 'remove':
        found = db_rows('SELECT title, type FROM wanted_titles WHERE id=?', (data.get('id'),))
        wanted = found[0] if found else None
        is_series = bool(wanted and wanted.get('type') == 'series')
        queued = _queued_bookings_for_title(wanted['title']) if is_series else []
        if data.get('preview') is True:          # how many queued recordings removing it would leave behind
            return jsonify({'ok': True, 'type': wanted.get('type') if wanted else '', 'queued': len(queued)})
        db_run('DELETE FROM wanted_titles WHERE id=?', (data.get('id'),))
        cancelled = 0
        if is_series and data.get('cancel_queued') is True:
            for rec_id in queued:
                with app.test_request_context('/epg-web/api/record/cancel', method='POST', json={'id': rec_id}):
                    response = api_rec_cancel()
                cancelled += 0 if isinstance(response, tuple) and response[1] != 200 else 1
        return jsonify({'ok': True, 'cancelled': cancelled})
    if action == 'update':
        db_run('UPDATE wanted_titles SET status=?,notes=?,updated_at=datetime("now") WHERE id=?',
               (data.get('status'), data.get('notes',''), data.get('id')))
        return jsonify({'ok': True})
    return jsonify({'error': 'Unknown action'}), 400


def _tmdb_wanted_matches(query, item_type, cfg):
    """Wanted-title choices from TMDb, in the same shape as the OMDb ones.

    Used when OMDb has nothing, is rate-limited, or cannot be reached.  Up to five candidates get
    a details request (running time, genres, cast, director, IMDb id), the rest the search card.
    """
    from urllib import request as urlreq
    from urllib.parse import quote
    tmdb_key = cfg.get('tmdb_key', '')
    if not tmdb_key:
        return []
    kind = 'tv' if item_type == 'series' else 'movie'
    with urlreq.urlopen(f'https://api.themoviedb.org/3/search/{kind}?api_key={tmdb_key}&query={quote(query)}',
                        timeout=8) as response:
        results = json.loads(response.read()).get('results', [])
    matches = []
    for index, hit in enumerate(results[:8]):
        detail = {}
        if index < 5:
            try:
                with urlreq.urlopen(f'https://api.themoviedb.org/3/{kind}/{hit["id"]}?api_key={tmdb_key}'
                                    '&append_to_response=credits,external_ids', timeout=6) as response:
                    detail = json.loads(response.read())
            except Exception:
                detail = {}
        credits = detail.get('credits') or {}
        directors = [c.get('name', '') for c in credits.get('crew', []) if c.get('job') == 'Director']
        creators = [c.get('name', '') for c in detail.get('created_by', [])]
        runtime = detail.get('runtime') or (detail.get('episode_run_time') or [0])[0]
        poster = hit.get('poster_path')
        matches.append({
            'title': hit.get('title') or hit.get('name') or '',
            'year': _clean_year((hit.get('release_date') or hit.get('first_air_date') or '')[:4]),
            'imdb_id': detail.get('imdb_id') or (detail.get('external_ids') or {}).get('imdb_id') or '',
            'poster': f'https://image.tmdb.org/t/p/w185{poster}' if poster else '',
            'runtime': f'{runtime} min' if runtime else '',
            'rated': '',
            'genre': ', '.join(g.get('name', '') for g in detail.get('genres', [])),
            'director': ', '.join((directors or creators)[:2]),
            'actors': ', '.join(c.get('name', '') for c in credits.get('cast', [])[:4]),
            'plot': hit.get('overview', ''),
            'imdb_rating': str(round(hit.get('vote_average') or 0, 1)) if hit.get('vote_average') else '',
        })
    return [m for m in matches if m['title'] and m['year']]


@app.route('/epg-web/api/wanted/movie-matches')
def api_wanted_movie_matches():
    """Return IMDb/OMDb candidates for a manual Wanted title choice.

    A title alone is not enough for a movie such as *Crash*, or for a series
    with remakes/reboots. Present the candidates before adding anything to
    Wanted, so a later guide match is tied to the selected title/year/IMDb ID.
    """
    from urllib import request as urlreq
    from urllib.parse import quote

    query = request.args.get('q', '').strip()
    item_type = request.args.get('type', 'movie').strip().lower()
    if item_type not in ('movie', 'series'):
        return jsonify({'error': 'Wanted titles must be a movie or series.'}), 400
    if not query:
        return jsonify({'error': f'Enter a {item_type} title.'}), 400
    # Some guide listings carry the year in the title ("Bohemian Rhapsody (2018)").  Search for the
    # plain title, and list the matches for that year first.
    year_hint = ''
    with_year = re.match(r'^(.*?)\s*\(((?:19|20)\d{2})\)\s*$', query)
    if with_year and with_year.group(1).strip():
        query, year_hint = with_year.group(1).strip(), with_year.group(2)

    def order_matches(rows):
        rows.sort(key=lambda row: (not _metadata_title_matches(query, row['title']),
                                   bool(year_hint) and str(row.get('year', ''))[:4] != year_hint))
        return rows
    cfg = load_config()
    omdb_key = cfg.get('omdb_key', '')
    if not omdb_key and not cfg.get('tmdb_key'):
        return jsonify({'error': 'IMDb lookup is not configured on this server.'}), 503

    def from_tmdb(reason):
        # OMDb has nothing (or is limited, or down): ask TMDb, which has its own generous limits.
        try:
            tmdb = _tmdb_wanted_matches(query, item_type, cfg)
        except Exception as exc:
            print(f'[wanted TMDb] {exc}')
            tmdb = []
        if tmdb:
            order_matches(tmdb)
            return jsonify({'matches': tmdb, 'type': item_type, 'source': 'tmdb'})
        return None
    if not omdb_key:
        found = from_tmdb('no OMDb key')
        return found or jsonify({'matches': [], 'message': f'No {item_type} matches found.'})
    try:
        with urlreq.urlopen(
            f'http://www.omdbapi.com/?s={quote(query)}&type={item_type}&apikey={omdb_key}',
            timeout=8,
        ) as response:
            search = json.loads(response.read())
        _log_omdb_error(search)
        if search.get('Response') != 'True':
            found = from_tmdb(search.get('Error', ''))
            return found or jsonify({'matches': [], 'message': search.get('Error', f'No {item_type} matches found.')})

        # OMDb search cards have only a title/year/poster.  Fetch the selected
        # set's details so the chooser has enough context to make a safe pick.
        matches = []
        for hit in search.get('Search', [])[:8]:
            imdb_id = hit.get('imdbID', '')
            if not imdb_id:
                continue
            try:
                with urlreq.urlopen(
                    f'http://www.omdbapi.com/?i={quote(imdb_id)}&apikey={omdb_key}',
                    timeout=6,
                ) as response:
                    detail = json.loads(response.read())
            except Exception:
                detail = hit
            if detail.get('Response') == 'False':
                detail = hit
            poster = detail.get('Poster', '')
            matches.append(_decode_info({
                'title': detail.get('Title') or hit.get('Title', ''),
                'year': detail.get('Year') or hit.get('Year', ''),
                'imdb_id': detail.get('imdbID') or imdb_id,
                'poster': '' if poster == 'N/A' else poster,
                'runtime': detail.get('Runtime', ''),
                'rated': detail.get('Rated', ''),
                'genre': detail.get('Genre', ''),
                'director': detail.get('Director', ''),
                'actors': detail.get('Actors', ''),
                'plot': detail.get('Plot', ''),
                'imdb_rating': detail.get('imdbRating', ''),
            }))
        # Exact title results first, while retaining alternate spellings and
        # similarly named films for a conscious user choice.
        order_matches(matches)
        return jsonify({'matches': matches, 'type': item_type})
    except Exception as exc:
        print(f'[wanted IMDb] {exc}')
        found = from_tmdb(str(exc))
        return found or (jsonify({'error': 'Could not reach IMDb details right now.'}), 502)

@app.route('/epg-web/api/library')
def api_library():
    q = request.args.get('q','').strip()
    if q:
        rows = db_rows('SELECT * FROM master_titles WHERE title LIKE ? OR genre LIKE ? OR actors LIKE ? ORDER BY title LIMIT 200',
                       (f'%{q}%', f'%{q}%', f'%{q}%'))
    else:
        rows = db_rows('SELECT * FROM master_titles ORDER BY title LIMIT 500')
    return jsonify({'library': rows, 'total': len(rows)})

@app.route('/epg-web/api/plex/titles')
def api_plex_titles():
    cfg = load_config()
    plex_dir = cfg.get('plex_path', '/Volumes/Plex-1/Movies')
    if not os.path.isdir(plex_dir):
        return jsonify({'titles': []})
    titles, movies = [], []
    for name in os.listdir(plex_dir):
        if os.path.isdir(os.path.join(plex_dir, name)) and _folder_has_video(os.path.join(plex_dir, name)):
            match = re.match(r'^(.*?)\s*\((\d{4})\)\s*$', name)
            clean = (match.group(1) if match else name).strip()
            if clean:
                titles.append(clean)
                movies.append({'title': clean, 'year': match.group(2) if match else ''})
    return jsonify({'titles': titles, 'movies': movies})

def _plex_tv_path(cfg):
    return cfg.get('plex_tv_path') or os.path.join(
        os.path.dirname(cfg.get('plex_path', '/Volumes/Plex/Movies')), 'TV Shows'
    )

def _norm_plex_show(value):
    """Title identity for matching: letters and digits only, a trailing (YYYY) ignored,
    so ``Bewitched`` and ``Bewitched (1964)`` are the same title.  The year is compared
    separately wherever it is known."""
    value = re.sub(r'\s*\((?:19|20)\d{2}\)\s*$', '', value or '')
    return fold_title(value)

def _wanted_series_year(title):
    """The first-air year of the Wanted series with this title, if there is exactly one."""
    key = _norm_plex_show(title)
    try:
        rows = db_rows("SELECT title, year FROM wanted_titles WHERE type='series'")
    except Exception:
        return ''
    years = {_clean_year(r['year']) for r in rows if _norm_plex_show(r['title']) == key}
    years.discard('')
    return years.pop() if len(years) == 1 else ''


def _plex_title_and_year(value):
    match = re.match(r'^(.*?)\s*\((\d{4})\)\s*$', (value or '').strip())
    return (match.group(1).strip(), match.group(2)) if match else ((value or '').strip(), '')

def _plex_episode_keys(tv_root):
    """Return cached show|season|episode keys from Plex's TV Shows layout."""
    now = time.time()
    if (_plex_episode_cache['root'] == tv_root and
            now - _plex_episode_cache['loaded_at'] < 300):
        return _plex_episode_cache['episodes']
    episodes = set()
    if os.path.isdir(tv_root):
        ep_re = re.compile(r'\bS(\d{1,2})E(\d{1,3})\b', re.I)
        try:
            for show in os.scandir(tv_root):
                if not show.is_dir() or show.name.startswith('.'):
                    continue
                show_key = _norm_plex_show(show.name)
                for root, _dirs, files in os.walk(show.path):
                    for filename in files:
                        if os.path.splitext(filename)[1].lower() not in {'.mp4', '.mkv', '.m4v'}:
                            continue
                        match = ep_re.search(filename)
                        if match:
                            episodes.add(f'{show_key}|{int(match.group(1))}|{int(match.group(2))}')
        except OSError:
            pass
    _plex_episode_cache.update({'root': tv_root, 'loaded_at': now, 'episodes': episodes})
    return episodes


def _tmdb_series_catalog(title, tmdb_key):
    """Return TMDb's season/episode totals for an exact series-title match."""
    clean_title, _year = _plex_title_and_year(title)
    cache_key = _norm_plex_show(clean_title)
    cached = _tmdb_series_catalog_cache.get(cache_key)
    if cached and time.time() - cached['checked_at'] < 86400:
        return cached['catalog']
    if not tmdb_key or not clean_title:
        return None
    try:
        from urllib import request as urlreq
        from urllib.parse import quote
        search_url = (f'https://api.themoviedb.org/3/search/tv?api_key={tmdb_key}'
                      f'&query={quote(clean_title)}')
        # This powers an interactive page.  A slow metadata service should
        # never make the Plex Series screen look frozen.
        with urlreq.urlopen(search_url, timeout=2) as response:
            results = json.loads(response.read()).get('results', [])
        exact = next((item for item in results
                      if _norm_plex_show(item.get('name', '')) == cache_key), None)
        if not exact or not exact.get('id'):
            _tmdb_series_catalog_cache[cache_key] = {'checked_at': time.time(), 'catalog': None}
            return None
        detail_url = f'https://api.themoviedb.org/3/tv/{exact["id"]}?api_key={tmdb_key}'
        with urlreq.urlopen(detail_url, timeout=2) as response:
            details = json.loads(response.read())
        catalog = {
            int(season.get('season_number')): int(season.get('episode_count') or 0)
            for season in details.get('seasons', [])
            if int(season.get('season_number', 0)) > 0 and int(season.get('episode_count') or 0) > 0
        }
        _tmdb_series_catalog_cache[cache_key] = {'checked_at': time.time(), 'catalog': catalog or None}
        return catalog or None
    except Exception as exc:
        print(f'[Plex series] TMDb catalog lookup failed for {title}: {exc}')
        # Cache failures too.  Retrying every show on every refresh is the
        # usual reason a disconnected TMDb lookup leaves the screen spinning.
        _tmdb_series_catalog_cache[cache_key] = {'checked_at': time.time(), 'catalog': None}
        return None


def _plex_series_inventory(tv_root, tracked_titles=(), tmdb_key='', progress_callback=None):
    """Read the Plex TV layout and compare it to exact TMDb show catalogues.

    The filename scan still supplies an internal-gap fallback, but an exact
    catalogue match also finds missing episodes after the last local file.
    """
    shows = []
    episode_re = re.compile(r'\bS(\d{1,2})E(\d{1,3})\b', re.I)
    if not os.path.isdir(tv_root):
        return shows
    try:
        folders = sorted(
            (entry for entry in os.scandir(tv_root)
             if entry.is_dir() and not entry.name.startswith('.')),
            key=lambda entry: entry.name.lower(),
        )
    except OSError:
        return shows
    for show in folders:
        seasons = {}
        try:
            for root, _dirs, files in os.walk(show.path):
                for filename in files:
                    if os.path.splitext(filename)[1].lower() not in {'.mp4', '.mkv', '.m4v'}:
                        continue
                    for match in episode_re.finditer(filename):
                        season, episode = int(match.group(1)), int(match.group(2))
                        seasons.setdefault(season, set()).add(episode)
        except OSError:
            continue
        if not seasons:
            continue
        season_rows, missing_total = [], 0
        for season, episodes in sorted(seasons.items()):
            ordered = sorted(episodes)
            missing = [number for number in range(ordered[0], ordered[-1] + 1)
                       if number not in episodes]
            missing_total += len(missing)
            season_rows.append({
                'season': season,
                'episodes': ordered,
                'missing': missing,
            })
        shows.append({
            'title': show.name,
            'seasons': season_rows,
            'episode_count': sum(len(values) for values in seasons.values()),
            'missing_count': missing_total,
            'tracked': False,
            'catalog_found': False,
        })

    # A recurring series may have no folder yet. Include it so the user can
    # see that every catalogued episode is still missing rather than silently
    # hiding the title until the first recording arrives.
    by_key = {_norm_plex_show(show['title']): show for show in shows}
    for title in tracked_titles:
        clean_title, _year = _plex_title_and_year(title)
        key = _norm_plex_show(clean_title)
        if not key:
            continue
        show = by_key.get(key)
        if not show:
            show = {
                'title': clean_title,
                'seasons': [],
                'episode_count': 0,
                'missing_count': 0,
                'tracked': True,
                'catalog_found': False,
            }
            shows.append(show)
            by_key[key] = show
        else:
            show['tracked'] = True

    # Use an exact TMDb match for every Plex show.  This identifies episodes
    # after the last local file (for example, having S01E01-E02 of a nine
    # episode season), which an internal filename-only gap scan cannot see.
    # Look up independent show catalogues concurrently.  On a cold cache this
    # turns a long sequence of network waits into one short bounded wait.
    catalogues = {}
    if tmdb_key and shows:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        if progress_callback:
            progress_callback(0, len(shows), 'Looking up episode catalogs')
        with ThreadPoolExecutor(max_workers=min(6, len(shows)), thread_name_prefix='plex-catalog') as pool:
            pending = {pool.submit(_tmdb_series_catalog, show['title'], tmdb_key): show
                       for show in shows}
            completed = 0
            for future in as_completed(pending):
                show = pending[future]
                try:
                    catalogues[_norm_plex_show(show['title'])] = future.result()
                except Exception:
                    catalogues[_norm_plex_show(show['title'])] = None
                completed += 1
                if progress_callback:
                    progress_callback(completed, len(shows), 'Looking up episode catalogs')
    for show in shows:
        catalog = catalogues.get(_norm_plex_show(show['title']))
        if not catalog:
            continue
        local = {row['season']: set(row['episodes']) for row in show['seasons']}
        show['seasons'] = [
            {
                'season': season,
                'episodes': sorted(local.get(season, set())),
                'missing': [episode for episode in range(1, total + 1)
                            if episode not in local.get(season, set())],
            }
            for season, total in sorted(catalog.items())
        ]
        show['missing_count'] = sum(len(row['missing']) for row in show['seasons'])
        show['catalog_found'] = True
    shows.sort(key=lambda show: show['title'].lower())
    return shows


def _add_missing_episode_guide_airings(shows, guide_db_path, tz_str='America/New_York'):
    """Attach the next guide airing and queued recording to every missing episode.

    This is deliberately informational: Plex Series tells the owner when an
    episode is next on the guide, while the existing recurring-series rule is
    still responsible for adding a recording only when the channel has a
    verified, safe stream mapping.
    """
    from zoneinfo import ZoneInfo
    now_utc = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    local_tz = ZoneInfo(tz_str)
    try:
        conn = sqlite3.connect(guide_db_path)
        conn.row_factory = sqlite3.Row
        for show in shows:
            clean_title, _year = _plex_title_and_year(show['title'])
            for season in show['seasons']:
                airings = {}
                for episode in season['missing']:
                    queued = conn.execute('''SELECT start_ts, channel, status
                        FROM recordings
                        WHERE lower(title)=lower(?) AND season_num=? AND episode_num=?
                          AND status NOT IN ('done','done_ts','cancelled','failed','error',
                                             'skipped_existing_better','skipped_too_short')
                        ORDER BY start_ts LIMIT 1''',
                        (clean_title, season['season'], episode)).fetchone()
                    row = conn.execute('''SELECT channel_id, channel_name, start_utc, end_utc
                        FROM guide
                        WHERE lower(title)=lower(?) AND season_num=? AND episode_num=?
                          AND end_utc > ?
                        ORDER BY start_utc LIMIT 1''',
                        (clean_title, season['season'], episode, now_utc)).fetchone()
                    item = {}
                    if row:
                        start = datetime.strptime(row['start_utc'], '%Y%m%d%H%M%S').replace(
                            tzinfo=timezone.utc)
                        item.update({
                            'next_start_ts': start.timestamp(),
                            'next_channel': row['channel_name'] or row['channel_id'],
                            'next_fmt': start.astimezone(local_tz).strftime('%a %b %-d, %-I:%M %p'),
                        })
                    if queued:
                        queued_start = datetime.fromtimestamp(float(queued['start_ts']), timezone.utc)
                        item.update({
                            'queued': True,
                            'queued_channel': queued['channel'] or '',
                            'queued_fmt': queued_start.astimezone(local_tz).strftime('%a %b %-d, %-I:%M %p'),
                        })
                    if item:
                        airings[str(episode)] = item
                season['missing_airings'] = airings
        conn.close()
    except Exception as exc:
        print(f'[Plex series] guide-airing lookup failed: {exc}')
    return shows

@app.route('/epg-web/api/plex/episodes')
def api_plex_episodes():
    cfg = load_config()
    return jsonify({'episodes': sorted(_plex_episode_keys(_plex_tv_path(cfg)))})


@app.route('/epg-web/api/plex/series-inventory')
def api_plex_series_inventory():
    cfg = load_config()
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    try:
        conn = sqlite3.connect(db_path)
        tracked_titles = [row[0] for row in conn.execute(
            'SELECT title FROM series_recordings WHERE active=1'
        ).fetchall()]
        conn.close()
    except Exception:
        tracked_titles = []
    shows = _plex_series_inventory(
        _plex_tv_path(cfg), tracked_titles, cfg.get('tmdb_key', '')
    )
    shows = _add_missing_episode_guide_airings(
        shows, db_path, cfg.get('timezone', 'America/New_York')
    )
    return jsonify({
        'series': shows,
        'series_count': len(shows),
        'missing_count': sum(show['missing_count'] for show in shows),
    })


def _run_plex_series_scan():
    """Build the Plex-series view in a worker so progress can be polled."""
    try:
        cfg = load_config()
        db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
        try:
            conn = sqlite3.connect(db_path)
            tracked_titles = [row[0] for row in conn.execute(
                'SELECT title FROM series_recordings WHERE active=1'
            ).fetchall()]
            conn.close()
        except Exception:
            tracked_titles = []

        def progress(completed, total, phase):
            with _plex_series_scan_lock:
                _plex_series_scan.update({
                    'completed': completed, 'total': total, 'phase': phase,
                })

        progress(0, 0, 'Reading Plex TV folders')
        shows = _plex_series_inventory(
            _plex_tv_path(cfg), tracked_titles, cfg.get('tmdb_key', ''), progress
        )
        progress(0, 0, 'Checking upcoming guide airings')
        shows = _add_missing_episode_guide_airings(
            shows, db_path, cfg.get('timezone', 'America/New_York')
        )
        result = {
            'series': shows,
            'series_count': len(shows),
            'missing_count': sum(show['missing_count'] for show in shows),
        }
        with _plex_series_scan_lock:
            _plex_series_scan.update({
                'running': False, 'completed': _plex_series_scan['total'],
                'phase': 'Scan complete', 'result': result, 'error': '',
            })
    except Exception as exc:
        with _plex_series_scan_lock:
            _plex_series_scan.update({
                'running': False, 'phase': 'Scan failed', 'error': str(exc),
            })


@app.route('/epg-web/api/plex/series-scan', methods=['POST', 'GET'])
def api_plex_series_scan():
    if request.method == 'POST':
        with _plex_series_scan_lock:
            if not _plex_series_scan['running']:
                _plex_series_scan.update({
                    'running': True, 'completed': 0, 'total': 0,
                    'phase': 'Starting scan', 'result': None, 'error': '',
                })
                threading.Thread(target=_run_plex_series_scan,
                                 name='plex-series-scan', daemon=True).start()
    with _plex_series_scan_lock:
        status = dict(_plex_series_scan)
    return jsonify(status)

def _plex_copy_specs(title, requested_year='', probe=True):
    """The Plex copy's file specs (size, resolution, frame rate, codecs) as a dict, cached.

    ``{'found': False}`` when there is no copy.  With ``probe=False`` only a cached answer is returned (None when the
    file has not been looked at yet), so a caller can bound how many files it reads.
    """
    def _norm(t):
        return fold_title(t)
    clean_title, year_in_title = _plex_title_and_year(title)
    requested_year = year_in_title or requested_year
    cache_key = _norm(clean_title) + '|' + requested_year
    if cache_key in _plex_info_cache:
        return _plex_info_cache[cache_key]
    if not probe:
        return None
    cfg = load_config()
    plex_dir = cfg.get('plex_path', '/Volumes/Plex-1/Movies')
    if not os.path.isdir(plex_dir):
        return {'found': False, 'error': 'plex not mounted'}
    norm_title = _norm(clean_title)
    matched_folder = None
    for name in os.listdir(plex_dir):
        fp = os.path.join(plex_dir, name)
        if not os.path.isdir(fp):
            continue
        folder_title, folder_year = _plex_title_and_year(name)
        if _norm(folder_title) != norm_title:
            continue
        # Same title, so the year decides: with a year asked for, only that year's folder.
        if requested_year and folder_year != requested_year:
            continue
        matched_folder = fp
        break
    if not matched_folder:
        return {'found': False}
    mp4_file = next((os.path.join(matched_folder, f)
                     for f in os.listdir(matched_folder) if f.endswith('.mp4')), None)
    if not mp4_file:
        return {'found': False}
    size_gb = os.path.getsize(mp4_file) / (1024**3)
    result = {'found': True, 'size': f'{size_gb:.2f} GB', 'file': os.path.basename(mp4_file)}
    try:
        import subprocess as _sp
        probe_run = _sp.run(
            ['ffprobe', '-v', 'quiet', '-print_format', 'json', '-show_streams', mp4_file],
            capture_output=True, text=True, timeout=10)
        if probe_run.returncode == 0:
            data = json.loads(probe_run.stdout)
            for s in data.get('streams', []):
                if s.get('codec_type') == 'video':
                    fps = ''
                    fs = s.get('avg_frame_rate') or s.get('r_frame_rate', '')
                    if fs and '/' in fs:
                        n, d = fs.split('/')
                        if int(d): fps = f'{int(n)/int(d):.3f}'.rstrip('0').rstrip('.')
                    result.update({'width': s.get('width'), 'height': s.get('height'),
                                   'video_codec': s.get('codec_name','').upper(), 'fps': fps})
                elif s.get('codec_type') == 'audio' and 'audio_codec' not in result:
                    result['audio_codec'] = s.get('codec_name','').upper()
                    result['channels'] = s.get('channels', '')
    except Exception as e:
        result['ffprobe_error'] = str(e)
    _plex_info_cache[cache_key] = result
    return result


@app.route('/epg-web/api/plex/info')
def api_plex_info():
    title = request.args.get('title', '').strip()
    if not title:
        return jsonify({'error': 'no title'}), 400
    return jsonify(_plex_copy_specs(title, _clean_year(request.args.get('year', ''))))

@app.route('/epg-web/api/stream-info')
def api_stream_info():
    """Return safe technical details for a recordable incoming channel.

    The stream address contains credentials, so it is intentionally never
    returned to the browser.  Results are cached briefly: opening several
    programme windows on the same channel should not repeatedly probe it.
    """
    channel_id = request.args.get('channel_id', '').strip()
    if not channel_id:
        return jsonify({'error': 'no channel_id'}), 400
    cached = _stream_info_cache.get(channel_id)
    if cached and time.time() - cached[0] < 300:
        return jsonify(cached[1])
    saved = _saved_stream_quality(channel_id)
    if saved:
        _stream_info_cache[channel_id] = (time.time(), saved)
        return jsonify(saved)
    url, error, _debug = _stream_url(channel_id)
    if error:
        return jsonify({'error': error}), 404
    try:
        from recording_agent import probe_media
        cfg = load_config()
        media = probe_media(url, ffprobe=cfg.get('ffprobe', cfg.get('ffprobe_path', 'ffprobe')), timeout=15)
        result = {
            'width': media.get('width', 0), 'height': media.get('height', 0),
            'fps': media.get('fps', 0),
            'video_codec': (media.get('video_codec') or '').upper(),
            'audio_codec': (media.get('audio_codec') or '').upper(),
            'audio_channels': media.get('audio_channels', 0),
            'bitrate': media.get('total_bitrate') or media.get('video_bitrate') or 0,
        }
    except Exception as exc:
        return jsonify({'error': 'Unable to inspect the incoming stream', 'detail': str(exc)}), 502
    _stream_info_cache[channel_id] = (time.time(), result)
    return jsonify(result)

@app.route('/epg-web/api/stream-quality/status')
def api_stream_quality_status():
    with _stream_quality_scan_lock:
        return jsonify(dict(_stream_quality_scan))

@app.route('/epg-web/api/plex/play', methods=['POST'])
def api_plex_play():
    title = (request.json or {}).get('title', '').strip()
    if not title:
        return jsonify({'error': 'no title'}), 400
    cfg = load_config()
    plex_dir = cfg.get('plex_path', '/Volumes/Plex/Movies')
    def _norm(t):
        return re.sub(r'[^a-z0-9 ]', '', t.lower()).strip()
    # The guide title may carry a year, "Title (1984)"; folders are matched without it.
    norm_title = _norm(re.sub(r'\s*\(\d{4}\)\s*$', '', title))
    mp4_file = None
    for name in os.listdir(plex_dir):
        fp = os.path.join(plex_dir, name)
        if not os.path.isdir(fp):
            continue
        folder_title = re.sub(r'\s*\(\d{4}\)\s*$', '', name).strip()
        if _norm(folder_title) == norm_title:
            for f in os.listdir(fp):
                if f.endswith('.mp4'):
                    mp4_file = os.path.join(fp, f)
                    break
            break
    if not mp4_file:
        return jsonify({'error': 'file not found in Plex'}), 404
    # translate QNAP plex path to Mac path for the play agent
    agent_plex = cfg.get('play_agent_plex_path', '').rstrip('/')
    qnap_plex  = cfg.get('plex_path', '').rstrip('/')
    agent_file = mp4_file
    if agent_plex and qnap_plex and mp4_file.startswith(qnap_plex):
        agent_file = agent_plex + mp4_file[len(qnap_plex):]
    agent_result = _forward_to_play_agent('/play-file', {'file': agent_file, 'title': title})
    if agent_result is not None:
        return jsonify(agent_result), (500 if 'error' in agent_result else 200)
    # fallback: local open (Mac only)
    try:
        subprocess.Popen(['open', '-a', 'VLC', mp4_file])
        return jsonify({'ok': True, 'file': mp4_file})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

def _find_plex_movie_folders(plex_dir, title, year=''):
    """Folders under ``plex_dir`` whose name (year removed) matches ``title``.

    When a year is given, a folder that names a different year is not a match.
    """
    clean, title_year = _plex_title_and_year(title)
    year = str(year or title_year or '')[:4]
    wanted = fold_title(clean)
    found = []
    for name in sorted(os.listdir(plex_dir)):
        path = os.path.join(plex_dir, name)
        if os.path.islink(path) or not os.path.isdir(path):
            continue
        folder_title, folder_year = _plex_title_and_year(name)
        if fold_title(folder_title) != wanted:
            continue
        if year and folder_year and folder_year != year:
            continue
        found.append(path)
    return found

@app.route('/epg-web/api/plex/replace', methods=['POST'])
def api_plex_replace():
    """Take a wrong or damaged Plex copy out of the library and record a fresh one.

    The movie's folder is moved to ``_wrong_movies`` beside the Movies folder, not
    deleted, so it can be put back.  The recorder skips a title Plex already has,
    so the bad copy has to go before a good one can be recorded.
    """
    data = request.json or {}
    title = str(data.get('title', '')).strip()
    if not title:
        return jsonify({'ok': False, 'error': 'no title'}), 400
    cfg = load_config()
    plex_dir = cfg.get('plex_path', '/Volumes/Plex/Movies')
    if not os.path.isdir(plex_dir):
        return jsonify({'ok': False, 'error': 'Plex folder is not available'}), 503
    folders = _find_plex_movie_folders(plex_dir, title, data.get('year', ''))
    if not folders:
        return jsonify({'ok': False, 'error': 'No matching movie folder in Plex'}), 404
    if len(folders) > 1:
        return jsonify({'ok': False,
                        'error': 'More than one folder matches; the year is needed to choose',
                        'folders': [os.path.basename(f) for f in folders]}), 409
    folder = folders[0]
    holding = os.path.join(os.path.dirname(os.path.abspath(plex_dir)), '_wrong_movies')
    os.makedirs(holding, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    destination = os.path.join(holding, f'{os.path.basename(folder)}__{stamp}')
    try:
        shutil.move(folder, destination)
    except OSError as exc:
        return jsonify({'ok': False, 'error': f'Could not move the folder: {exc}'}), 500
    _plex_info_cache.clear()
    clean_title, _y = _plex_title_and_year(title)
    queued, wanted, already = None, False, None
    candidate, detail = _best_incomplete_rerecord(clean_title, 3600)
    if candidate:
        rec = _queue_best_retry(clean_title, candidate, 'replacing a wrong Plex copy')
        if rec:
            queued = {'channel': rec['channel'], 'start_ts': rec['start_ts']}
    elif detail.get('already_queued'):
        already = detail['already_queued']
    else:
        _watch_abandoned_transfer(clean_title, source='wrong_plex_copy')
        wanted = True
    return jsonify({'ok': True, 'moved_to': destination, 'queued': queued,
                    'already_queued': already, 'added_to_wanted': wanted})

@app.route('/epg-web/api/plex/stream')
def api_plex_stream():
    from flask import send_file
    title = request.args.get('title', '').strip()
    if not title:
        return jsonify({'error': 'no title'}), 400
    cfg = load_config()
    plex_dir = cfg.get('plex_path', '/share/Plex/Movies')
    def _norm(t):
        import re as _re
        return _re.sub(r'[^a-z0-9 ]', '', t.lower()).strip()
    # The guide title may carry a year, "Title (1984)"; folders are matched without it.
    norm_title = _norm(re.sub(r'\s*\(\d{4}\)\s*$', '', title))
    mp4_file = None
    for name in os.listdir(plex_dir):
        fp = os.path.join(plex_dir, name)
        if not os.path.isdir(fp):
            continue
        folder_title = re.sub(r'\s*\(\d{4}\)\s*$', '', name).strip()
        if _norm(folder_title) == norm_title:
            for f in os.listdir(fp):
                if f.lower().endswith(('.mp4', '.m4v', '.mkv')):
                    mp4_file = os.path.join(fp, f)
                    break
            break
    if not mp4_file:
        return jsonify({'error': 'file not found in Plex'}), 404
    if request.args.get('transcode'):
        # Fallback for files the browser cannot decode: re-encode on the fly to
        # a fragmented MP4 (no seeking, but plays immediately).
        from flask import Response, stream_with_context
        ffmpeg = cfg.get('ffmpeg') or shutil.which('ffmpeg') or '/opt/homebrew/bin/ffmpeg'
        try:
            _enc = subprocess.run([ffmpeg, '-hide_banner', '-encoders'], capture_output=True,
                                  text=True, timeout=10).stdout
        except Exception:
            _enc = ''
        if 'h264_videotoolbox' in _enc:
            # Mac hardware encoder: far lighter than software x264.
            vcodec = ['-c:v', 'h264_videotoolbox', '-b:v', '5M', '-pix_fmt', 'yuv420p']
        else:
            vcodec = ['-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '26', '-pix_fmt', 'yuv420p']
        proc = subprocess.Popen(
            [ffmpeg, '-v', 'error', '-err_detect', 'ignore_err', '-fflags', '+discardcorrupt+genpts',
             '-i', mp4_file, '-map', '0:v:0', '-map', '0:a:0?'] + vcodec + [
             '-c:a', 'aac', '-b:a', '160k', '-ac', '2',
             '-movflags', 'frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', 'pipe:1'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

        def _relay():
            try:
                while True:
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    yield chunk
            finally:
                proc.kill()
                proc.wait()

        return Response(stream_with_context(_relay()), mimetype='video/mp4',
                        headers={'Cache-Control': 'no-store'})
    return send_file(mp4_file, conditional=True, mimetype='video/mp4')

# ── Conversion routes ─────────────────────────────────────────────────────────

@app.route('/epg-web/api/convert/list')
def api_conv_list():
    cfg = load_config()
    inp = cfg.get('ts_input', os.path.expanduser('~/Movies'))
    if not os.path.isdir(inp):
        return jsonify({'files': [], 'dir': inp})
    files = sorted([f for f in os.listdir(inp) if f.lower().endswith('.ts')])
    return jsonify({'files': files, 'dir': inp})

@app.route('/epg-web/api/convert/start', methods=['POST'])
def api_conv_start():
    cfg  = load_config()
    data = request.json or {}
    fname = data.get('file','')
    if not fname:
        return jsonify({'error': 'No file specified'}), 400
    inp = os.path.join(cfg.get('ts_input', os.path.expanduser('~/Movies')), fname)
    if not os.path.exists(inp):
        return jsonify({'error': f'File not found: {inp}'}), 400
    out_dir = cfg.get('ts_output', os.path.expanduser('~/Movies/Converted'))
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, os.path.splitext(fname)[0] + '.mp4')
    conv_id = str(uuid.uuid4())[:8]
    with _conv_lock:
        _convs[conv_id] = {'file': fname, 'output': out, 'status': 'starting',
                           'progress': 0, 'log': [], 'pid': None}
    t = threading.Thread(target=_run_conv, args=(conv_id, inp, out), daemon=True)
    t.start()
    return jsonify({'ok': True, 'id': conv_id})

@app.route('/epg-web/api/convert/status')
def api_conv_status():
    with _conv_lock:
        return jsonify({'conversions': dict(_convs)})

@app.route('/epg-web/api/convert/cancel', methods=['POST'])
def api_conv_cancel():
    conv_id = (request.json or {}).get('id','')
    with _conv_lock:
        c = _convs.get(conv_id)
        if c and c.get('pid') and c['status'] == 'running':
            try:
                import signal
                os.kill(c['pid'], signal.SIGTERM)
                c['status'] = 'cancelled'
            except Exception:
                pass
    return jsonify({'ok': True})

# ── Programme Info (OMDB/TMDB enrichment) ────────────────────────────────────

def _decode_entities(value):
    """OMDb returns some names with HTML entities (D&apos;Onofrio): turn them back into characters."""
    return _html.unescape(value) if isinstance(value, str) and '&' in value else value


def _decode_info(info):
    return {key: _decode_entities(value) for key, value in info.items()}


def _decode_response_text(view):
    """Route decorator: clean HTML entities out of the text fields of a JSON object answer."""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        result = view(*args, **kwargs)
        response, status = (result[0], result[1] if len(result) > 1 else None) if isinstance(result, tuple) else (result, None)
        data = response.get_json(silent=True) if hasattr(response, 'get_json') else None
        if not isinstance(data, dict):
            return result
        fixed = jsonify(_decode_info(data))
        fixed.status_code = status if isinstance(status, int) else response.status_code
        return fixed
    return wrapper


@app.route('/epg-web/api/prog-info')
@_decode_response_text
def api_prog_info():
    from urllib import request as urlreq
    from urllib.parse import quote
    title    = request.args.get('title', '').strip()
    year     = request.args.get('year', '').strip()
    desc     = request.args.get('desc', '').strip()
    category = request.args.get('category', '').strip().lower()
    content_type = request.args.get('content_type', '').strip().lower()
    try:
        expected_minutes = max(0, float(request.args.get('duration', 0) or 0) / 60)
    except (TypeError, ValueError):
        expected_minutes = 0
    try:
        guide_start_ts = float(request.args.get('start_ts', 0) or 0)
    except (TypeError, ValueError):
        guide_start_ts = 0
    guide_channel_id = request.args.get('channel_id', '').strip()
    if content_type not in ('movie', 'series'):
        content_type = ''
    # The guide normally labels films as "Movie", even when the browser did
    # not send an explicit type.  Preserve that useful hint so a short title
    # such as "Gravity" is not looked up as a TV series with a longer name.
    if not content_type:
        if 'movie' in category or 'film' in category:
            content_type = 'movie'
        elif 'series' in category or 'tv' in category:
            content_type = 'series'
        # Some provider movie channels omit the category entirely.  A long
        # one-off airing is a much safer movie signal than accepting a
        # same-title children's/TV series result (for example *Arthur*).
        elif expected_minutes >= 70:
            content_type = 'movie'
    if not title:
        return jsonify({'error': 'No title'}), 400

    # Skip OMDB/TMDB for non-enrichable categories
    _SKIP_CATS = {'news', 'sports', 'sport', 'sports event', 'sports talk',
                  'talk', 'talk show', 'game show', 'reality', 'live', 'music',
                  'weather', 'shopping', 'infomercial', 'documentary news'}
    _skip_enrichment = any(s in category for s in _SKIP_CATS) or _is_sports_listing(category)
    # Sports listings commonly reuse generic titles such as "NFL Football".
    # Local Plex/metadata rows for that generic title can describe an entirely
    # different game, so never substitute them for the guide's matchup.
    if _skip_enrichment:
        return jsonify({
            'source': 'guide', 'in_library': False, 'title': title,
            'year': '', 'genre': '', 'rated': '', 'plot': desc,
            'actors': '', 'director': '', 'poster': '', 'imdb_rating': '',
            'imdb_votes': '', 'imdb_id': '', 'media_type': '',
        })

    # Strip trailing (YYYY) from titles like "Batman Returns (1992)"
    import re as _re
    m = _re.match(r'^(.+?)\s*\((\d{4})\)\s*$', title)
    if m:
        title = m.group(1).strip()
        if not year:
            year = m.group(2)

    # Extract a release year only when the wording actually identifies one
    # (e.g. "Steve McQueen stars in this 1968 thriller").  A bare year in a
    # plot is often part of the story—RoboCop takes place in 2028—and must not
    # be treated as the film's release year.
    if not year and desc and content_type != 'series':
        ym = _re.search(
            r'\b(?:this|from|released(?:\s+in)?|made(?:\s+in)?|film\s+from)\s+'
            r'(19[3-9]\d|20[0-2]\d)\b', desc, _re.I)
        if ym:
            year = ym.group(1)

    cfg = load_config()
    omdb_key = cfg.get('omdb_key', '')
    tmdb_key = cfg.get('tmdb_key', '')

    # Do not rely solely on a browser-provided duration.  The guide row is the
    # authoritative duration for an open programme and makes same-title
    # matching safe even if an older browser has incomplete programme data.
    if guide_start_ts and guide_channel_id:
        try:
            guide_db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
            start = datetime.fromtimestamp(guide_start_ts, timezone.utc)
            lower = (start - timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
            upper = (start + timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
            gconn = sqlite3.connect(guide_db_path)
            row = gconn.execute('''SELECT start_utc,end_utc FROM guide
                                   WHERE channel_id=? AND lower(title)=lower(?)
                                     AND start_utc BETWEEN ? AND ?
                                   ORDER BY start_utc LIMIT 1''',
                                (guide_channel_id, title, lower, upper)).fetchone()
            gconn.close()
            if row:
                actual_start = datetime.strptime(row[0], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
                actual_end = datetime.strptime(row[1], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
                expected_minutes = max(0, (actual_end - actual_start).total_seconds() / 60)
        except Exception:
            pass

    # 1. Check master_titles — for in_library flag + local poster fallback
    lib_row = None
    rows = db_rows(
        'SELECT title, poster_url, actors, plot, imdb_rating, genre, year, director, rated FROM master_titles WHERE lower(title)=lower(?) LIMIT 1',
        (title,)
    )
    # Do not use a substring fallback here.  It turns a guide entry named
    # "Gravity" into "Gravity Falls" (or other longer, unrelated titles).
    # External providers below can still supply metadata when there is no
    # exact local-library title.
    if rows and (not year or str(rows[0].get('year') or '') == year):
        lib_row = rows[0]

    in_library  = lib_row is not None
    local_poster = lib_row['poster_url'] if lib_row and lib_row.get('poster_url') else ''

    # 2. OMDB lookup — if year known use direct ?t= ; otherwise search and score by actor match
    if omdb_key and not _skip_enrichment:
        try:
            q = quote(title)
            def _omdb_result(od):
                poster = od.get('Poster','')
                if poster == 'N/A': poster = ''
                # A Plex title match alone is not enough for remakes.  Do not
                # label the 1981 *Arthur* as available merely because the
                # library contains the 2011 film of the same name.
                matching_library_copy = (in_library and lib_row and
                                         (not lib_row.get('year') or not od.get('Year')
                                          or str(lib_row.get('year')) == str(od.get('Year'))))
                return {
                    'source':      'omdb',
                    'in_library':  matching_library_copy,
                    'title':       od.get('Title',''),
                    'year':        od.get('Year',''),
                    'genre':       od.get('Genre',''),
                    'rated':       od.get('Rated',''),
                    'plot':        od.get('Plot',''),
                    'actors':      od.get('Actors',''),
                    'director':    od.get('Director',''),
                    'poster':      poster or (local_poster if matching_library_copy else ''),
                    'imdb_rating': od.get('imdbRating',''),
                    'imdb_votes':  od.get('imdbVotes',''),
                    'imdb_id':     od.get('imdbID',''),
                    'media_type':  od.get('Type',''),
                }

            if content_type == 'series':
                url = f'http://www.omdbapi.com/?t={q}&type=series&apikey={omdb_key}'
                with urlreq.urlopen(url, timeout=5) as resp:
                    od = json.loads(resp.read())
                _log_omdb_error(od)
                if (od.get('Response') == 'True' and _metadata_title_matches(title, od.get('Title'))
                        and _metadata_runtime_is_plausible(expected_minutes, od.get('Runtime'))):
                    return jsonify(_omdb_result(od))
            elif year:
                # Year known — direct lookup is reliable
                url = f'http://www.omdbapi.com/?t={q}&y={year}&apikey={omdb_key}'
                with urlreq.urlopen(url, timeout=5) as resp:
                    od = json.loads(resp.read())
                if (od.get('Response') == 'True' and _metadata_title_matches(title, od.get('Title'))
                        and _metadata_runtime_is_plausible(expected_minutes, od.get('Runtime'))):
                    return jsonify(_omdb_result(od))
            else:
                # No year — search all exact-title versions.  When titles are
                # identical (Se7en is both a feature film and a short), the
                # guide's airing length is the strongest safe discriminator.
                kind = content_type or 'movie'
                url = f'http://www.omdbapi.com/?s={q}&type={kind}&apikey={omdb_key}'
                with urlreq.urlopen(url, timeout=5) as resp:
                    sr = json.loads(resp.read())
                _log_omdb_error(sr)
                hits = sr.get('Search', [])
                if not hits:
                    # No search results — fall back to direct title lookup
                    url = f'http://www.omdbapi.com/?t={q}&apikey={omdb_key}'
                    with urlreq.urlopen(url, timeout=5) as resp:
                        od = json.loads(resp.read())
                    if (od.get('Response') == 'True' and _metadata_title_matches(title, od.get('Title'))
                            and _metadata_runtime_is_plausible(expected_minutes, od.get('Runtime'))):
                        return jsonify(_omdb_result(od))
                else:
                    # Fetch only exact-title candidates.  Runtime comes first
                    # when the guide supplied a duration; descriptions break
                    # Compare the supplier synopsis as well as the duration.
                    # This disambiguates same-name remakes such as the two
                    # films called *Arthur*, whose runtimes are very close.
                    ignored_words = {'about', 'after', 'against', 'being', 'from', 'have',
                                     'into', 'only', 'that', 'their', 'there', 'these',
                                     'they', 'this', 'when', 'with', 'will', 'would'}
                    desc_words = ({word for word in _re.findall(r'[a-z]{4,}', desc.lower())
                                   if word not in ignored_words} if desc else set())
                    best_od, best_score = None, (-float('inf'), -1)
                    exact_hits = [hit for hit in hits
                                  if _metadata_title_matches(title, hit.get('Title'))]
                    for hit in exact_hits:
                        iid = hit.get('imdbID','')
                        if not iid: continue
                        with urlreq.urlopen(f'http://www.omdbapi.com/?i={iid}&apikey={omdb_key}', timeout=5) as r2:
                            od2 = json.loads(r2.read())
                        if (od2.get('Response') != 'True' or
                                not _metadata_title_matches(title, od2.get('Title'))):
                            continue
                        # Same-name films are best distinguished by named
                        # people in the provider synopsis.  Generic plot words
                        # such as "life" must not outweigh Ben Affleck /
                        # Charlize Theron and select a different Reindeer
                        # Games with a nearly identical runtime.
                        actor_words = set(_re.findall(r'[a-z]{4,}', od2.get('Actors','').lower()))
                        actor_score = len(desc_words & actor_words)
                        plot_words = {word for word in _re.findall(r'[a-z]{4,}', od2.get('Plot','').lower())
                                      if word not in ignored_words}
                        plot_score = len(desc_words & plot_words)
                        runtime = _metadata_runtime_minutes(od2.get('Runtime'))
                        if expected_minutes:
                            # Prefer the closest plausible running time.  A
                            # missing runtime stays eligible but never wins
                            # over a known close match.
                            runtime_score = -abs(runtime - expected_minutes) if runtime else -10000
                            score = (actor_score > 0, actor_score, plot_score, runtime_score)
                        else:
                            score = (actor_score > 0, actor_score, plot_score, 0)
                        if score > best_score:
                            best_score, best_od = score, od2
                    if (best_od and _metadata_runtime_is_plausible(
                            expected_minutes, best_od.get('Runtime'))):
                        return jsonify(_omdb_result(best_od))
        except Exception as e:
            print(f'[OMDB] {e}')

    # 3. TMDB fallback
    if tmdb_key and not _skip_enrichment:
        try:
            q   = quote(title)
            yr_param = f'&year={year}' if year else ''
            search_kind = ('movie' if content_type == 'movie' else
                           'tv' if content_type == 'series' else 'multi')
            url = f'https://api.themoviedb.org/3/search/{search_kind}?api_key={tmdb_key}&query={q}{yr_param}'
            with urlreq.urlopen(url, timeout=5) as resp:
                td = json.loads(resp.read())
            results = td.get('results', [])
            if results:
                # A provider search can rank a longer title above the exact
                # one.  Only use a normalized exact title match; showing no
                # metadata is much better than confidently showing the wrong
                # show, actors, poster, and Plex badge.
                wanted_title = fold_title(title)
                exact_results = [item for item in results
                                 if fold_title(item.get('title') or item.get('name') or '') == wanted_title]
                m = exact_results[0] if exact_results else None
                # Same-title films need the same duration check as OMDb.  TMDb
                # search results omit runtime, so fetch only the few exact
                # candidates before deciding.
                if expected_minutes and search_kind == 'movie' and exact_results:
                    scored = []
                    for candidate in exact_results[:5]:
                        try:
                            details_url = (f'https://api.themoviedb.org/3/movie/{candidate["id"]}'
                                           f'?api_key={tmdb_key}')
                            with urlreq.urlopen(details_url, timeout=5) as resp:
                                details = json.loads(resp.read())
                            runtime = _metadata_runtime_minutes(details.get('runtime'))
                            score = -abs(runtime - expected_minutes) if runtime else -10000
                            scored.append((score, {**candidate, **details}))
                        except Exception:
                            continue
                    if scored:
                        m = max(scored, key=lambda item: item[0])[1]
                        if not _metadata_runtime_is_plausible(expected_minutes, m.get('runtime')):
                            m = None
                if not m:
                    results = []
            if results:
                poster = f"https://image.tmdb.org/t/p/w300{m['poster_path']}" if m.get('poster_path') else ''
                media_kind = m.get('media_type') or ('tv' if content_type == 'series' else 'movie')
                cast, director = [], ''
                if m.get('id') and media_kind in ('movie', 'tv'):
                    # Search results deliberately omit credits. Fetch the small
                    # credits payload so fallback metadata is not poster/plot-only.
                    credits_url = (f'https://api.themoviedb.org/3/{media_kind}/{m["id"]}/credits'
                                   f'?api_key={tmdb_key}')
                    try:
                        with urlreq.urlopen(credits_url, timeout=5) as resp:
                            credits = json.loads(resp.read())
                    except Exception as credits_error:
                        # Cast and director are extras: losing them must not lose the year.
                        print(f'[TMDB] credits unavailable: {credits_error}')
                        credits = {}
                    cast = [person.get('name', '') for person in credits.get('cast', [])[:4]
                            if person.get('name')]
                    if media_kind == 'movie':
                        director = next((person.get('name', '') for person in credits.get('crew', [])
                                         if person.get('job') == 'Director' and person.get('name')), '')
                    else:
                        director = next((person.get('name', '') for person in credits.get('crew', [])
                                         if person.get('job') in ('Creator', 'Executive Producer') and person.get('name')), '')
                return jsonify({
                    'source':      'tmdb',
                    'in_library':  in_library,
                    'title':       m.get('title') or m.get('name',''),
                    'year':        (m.get('release_date') or m.get('first_air_date',''))[:4],
                    'genre':       '',
                    'rated':       '',
                    'plot':        m.get('overview',''),
                    'actors':      ', '.join(cast),
                    'director':    director,
                    'poster':      poster or local_poster,
                    'imdb_rating': str(round(m.get('vote_average',0),1)),
                    'imdb_votes':  '',
                })
        except Exception as e:
            print(f'[TMDB] {e}')

    # 4. Fall back to whatever we have locally
    if lib_row:
        return jsonify({
            'source':      'library',
            'in_library':  True,
            'title':       lib_row['title'],
            'year':        lib_row['year'] or '',
            'genre':       lib_row['genre'] or '',
            'rated':       lib_row['rated'] or '',
            'plot':        lib_row['plot'] or '',
            'actors':      lib_row['actors'] or '',
            'director':    lib_row['director'] or '',
            'poster':      local_poster,
            'imdb_rating': lib_row['imdb_rating'] or '',
            'imdb_votes':  '',
        })

    # 5. guide_listings
    gl = db_rows('SELECT title, plot, actors, director, year, star_rating, genre FROM guide_listings WHERE lower(title)=lower(?) LIMIT 1', (title,))
    if not gl:
        gl = db_rows('SELECT title, plot, actors, director, year, star_rating, genre FROM guide_listings WHERE lower(title) LIKE lower(?) LIMIT 1', (f'%{title}%',))
    if gl:
        g = gl[0]
        return jsonify({
            'source':      'guide',
            'in_library':  False,
            'title':       g['title'],
            'year':        g['year'] or '',
            'genre':       g['genre'] or '',
            'rated':       '',
            'plot':        g['plot'] or '',
            'actors':      g['actors'] or '',
            'director':    g['director'] or '',
            'poster':      '',
            'imdb_rating': g['star_rating'] or '',
            'imdb_votes':  '',
        })

    return jsonify({'error': 'Not found'}), 404

@app.route('/epg-web/api/airings')
def api_airings():
    """Return all future airings of a title from guide.db."""
    from zoneinfo import ZoneInfo
    title   = request.args.get('title','').strip()
    selected_channel_id = request.args.get('channel_id', '').strip()
    try:
        selected_start_ts = float(request.args.get('start_ts', 0) or 0)
    except (TypeError, ValueError):
        selected_start_ts = 0
    if not title:
        return jsonify({'airings': []})
    cfg     = load_config()
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    tz_str  = cfg.get('timezone','America/New_York')
    local_tz = ZoneInfo(tz_str)
    now_utc = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')

    # Strip trailing (YYYY) so "Batman Returns (1992)" also matches "Batman Returns"
    import re as _re2
    m2 = _re2.match(r'^(.+?)\s*\((\d{4})\)\s*$', title)
    clean_title = m2.group(1).strip() if m2 else title

    try:
        # The guide can be swapped while a refresh is in progress.  Return no
        # extra airings quickly in that brief window; the clicked programme
        # still opens and remains playable instead of a modal stuck loading.
        # A read must be allowed to wait briefly while a guide refresh
        # commits.  Returning an empty result here hid the Play button even
        # for a channel the grid had already verified as live.
        conn = sqlite3.connect(db_path, timeout=3)
        conn.execute('PRAGMA busy_timeout=3000')
        conn.row_factory = sqlite3.Row
        # Prefer the title exactly as it appeared in the guide.  Falling back
        # to a version without a year is useful for ordinary listings, but it
        # must not merge *Arthur (1981)* with the unrelated children's series
        # named *Arthur*.
        rows = conn.execute('''
            SELECT channel_id, channel_name, start_utc, end_utc, prog_type,
                   category, episode_title, season_num, episode_num, desc
            FROM guide
            WHERE lower(title) = lower(?)
            AND end_utc > ?
            ORDER BY start_utc
            LIMIT 30
        ''', (title, now_utc)).fetchall()
        if not rows and clean_title.lower() != title.lower():
            rows = conn.execute('''
                SELECT channel_id, channel_name, start_utc, end_utc, prog_type,
                       category, episode_title, season_num, episode_num, desc
                FROM guide
                WHERE lower(title) = lower(?)
                AND end_utc > ?
                ORDER BY start_utc
                LIMIT 30
            ''', (clean_title, now_utc)).fetchall()
        # A PrimeStreams/XMLTV listing can omit episode data while its matching
        # Schedules Direct row has it.  Carry that detail across by title and
        # nearby start time so the visible, recordable airing is correctly
        # labelled and can be filed in Plex as a TV episode.
        enriched_rows = []
        for row in rows:
            item = dict(row)
            if item['season_num'] is None or item['episode_num'] is None:
                airing_time = datetime.strptime(
                    item['start_utc'], '%Y%m%d%H%M%S'
                ).replace(tzinfo=timezone.utc)
                window_start = (airing_time - timedelta(minutes=15)).strftime('%Y%m%d%H%M%S')
                window_end = (airing_time + timedelta(minutes=15)).strftime('%Y%m%d%H%M%S')
                details = conn.execute('''
                    SELECT episode_title, season_num, episode_num, start_utc, prog_type
                    FROM guide
                    WHERE lower(title)=lower(?)
                      AND season_num IS NOT NULL AND episode_num IS NOT NULL
                      AND start_utc BETWEEN ? AND ?
                ''', (clean_title, window_start, window_end)).fetchall()
                detail = min(
                    details,
                    key=lambda candidate: abs(
                        datetime.strptime(candidate['start_utc'], '%Y%m%d%H%M%S')
                        .replace(tzinfo=timezone.utc).timestamp() - airing_time.timestamp()
                    ),
                    default=None,
                )
                if detail:
                    item['episode_title'] = detail['episode_title'] or item['episode_title']
                    item['season_num'] = detail['season_num']
                    item['episode_num'] = detail['episode_num']
                    item['prog_type'] = item['prog_type'] or detail['prog_type'] or ''
            enriched_rows.append(item)
        rows = enriched_rows
        # A generic title can still represent both a film and a TV series.
        # The clicked guide row is authoritative: do not let another channel's
        # same-named show change its artwork, episode controls, or airings.
        def _is_series_row(item):
            return (item['prog_type'] in ('EP', 'SH') or
                    item['season_num'] is not None or bool(item['episode_title']))
        if selected_channel_id and selected_start_ts:
            selected = min(
                (item for item in rows if item['channel_id'] == selected_channel_id),
                key=lambda item: abs(datetime.strptime(
                    item['start_utc'], '%Y%m%d%H%M%S'
                ).replace(tzinfo=timezone.utc).timestamp() - selected_start_ts),
                default=None,
            )
            if selected and abs(datetime.strptime(
                    selected['start_utc'], '%Y%m%d%H%M%S'
                ).replace(tzinfo=timezone.utc).timestamp() - selected_start_ts) <= 300:
                wanted_series = _is_series_row(selected)
                rows = [item for item in rows if _is_series_row(item) == wanted_series]
        conn.close()
    except Exception:
        return jsonify({'airings': []})

    airings = []
    reliability_by_channel = _channel_recording_reliability()
    for r in rows:
        try:
            su = datetime.strptime(r['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
            eu = datetime.strptime(r['end_utc'],   '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
            sl = su.astimezone(local_tz)
            el = eu.astimezone(local_tz)
            now_ts = datetime.now(timezone.utc).timestamp()
            # Resolve each listing with the same lookup used when recording. This
            # catches SD numeric rows such as "MGM+ Hits HD" that map to a
            # PrimeStreams channel named simply "MGM+ HITS".
            _url, stream_error, stream_debug = _resolve_recording_source(
                r['channel_id'], su.timestamp(), eu.timestamp()
            )
            stream_quality = _saved_stream_quality(r['channel_id']) or {}
            on_now = su.timestamp() <= now_ts < eu.timestamp()
            can_play, play_note = _airing_play_state(r['channel_id'], r['channel_name'], on_now, stream_error)
            airings.append({
                'channel_id':   r['channel_id'],
                'channel_name': r['channel_name'],
                'start_ts':     su.timestamp(),
                'stop_ts':      eu.timestamp(),
                'start_fmt':    sl.strftime('%a %b %-d, %-I:%M %p'),
                'stop_fmt':     el.strftime('%-I:%M %p'),
                'can_play':     can_play,
                'can_record':   not stream_error and not _is_foreign_recording_feed(r['channel_name']),
                # Plain words for why it cannot be recorded (the window hid such showings without a word)
                'record_note':  (_play_blocked_note(stream_error) if stream_error else
                                 ('automatic recording skips foreign-language channels'
                                  if _is_foreign_recording_feed(r['channel_name']) else '')),
                'stream_provider': str(stream_debug.get('provider') or ''),
                'stream_quality': {
                    'width': stream_quality.get('width', 0),
                    'height': stream_quality.get('height', 0),
                    'fps': stream_quality.get('fps', 0),
                    'bitrate': stream_quality.get('total_bitrate') or stream_quality.get('video_bitrate') or 0,
                },
                'reliability': reliability_by_channel.get(r['channel_id'], {}),
                'commercial_free': _is_commercial_free_channel(r['channel_name']),
                'stream_channel': stream_debug.get('matched_guide_channel') or '',
                'play_note':    play_note,
                'on_now':       on_now,
                'prog_type':    r['prog_type'] or '',
                'category':     r['category'] or '',
                'episode_title': r['episode_title'] or '',
                'season_num':   r['season_num'],
                'episode_num':  r['episode_num'],
                'desc':         (r['desc'] if 'desc' in r.keys() else '') or '',
            })
        except Exception:
            continue

    # An airing with no season/episode (ANTENNA TV's classic shows have none) is matched to its most likely
    # episode by description, so the window can show it before anything is recorded.
    guess_pending = False
    unnumbered = [a for a in airings if a['season_num'] is None and a['episode_num'] is None and not a['episode_title']]
    if unnumbered and not re.search(r'\(\d{4}\)\s*$', title) and not any(a['prog_type'] == 'MV' for a in airings):
        try:                                              # first: the same description on a numbered airing elsewhere
            exact_conn = sqlite3.connect(db_path, timeout=3)
            for a in unnumbered:
                known = _guide_known_episode(exact_conn, title, a.get('desc'))
                if known:
                    a['episode_guess'] = known
            exact_conn.close()
        except sqlite3.Error:
            pass
        remaining = [a for a in unnumbered if 'episode_guess' not in a]
        episodes = _series_episodes(title) if remaining else None
        if remaining and episodes is None:
            _warm_series(title)
            guess_pending = _episode_match is not None and bool(load_config().get('tmdb_key'))
        else:
            for a in remaining:
                guess = _guess_episode(episodes, a.get('desc'))
                if guess:
                    a['episode_guess'] = guess
                if request.args.get('debug_guess') == '1' and a.get('desc') and episodes:          # read-only aid for tuning the matcher
                    a['guess_debug'] = {'desc': a['desc'], 'nearest': [
                        {'season': int(ep['season']), 'number': int(ep['number']), 'name': ep.get('name') or '',
                         'score': round(float(score), 2)}
                        for score, ep in _episode_match.top_candidates(a['desc'], episodes, 3)]}
    for a in airings:
        a.pop('desc', None)

    # Collapse duplicate SD/XMLTV rows for the same channel family and time.
    # Prefer a playable row, then the HD-labelled guide row for display.
    def _family(name):
        return _channel_match_base(name)

    prog_type = next((a['prog_type'] for a in airings if a['prog_type']), '')
    is_series = (prog_type in ('EP', 'SH') or any(
        a['season_num'] is not None or a['episode_title'] or (a.get('episode_guess') or {}).get('confident')
        for a in airings
    ))
    deduped = {}
    for airing in airings:
        key = (airing['start_ts'], airing['stop_ts'], _family(airing['channel_name']))
        score = (1 if airing['can_record'] else 0,
                 1 if re.search(r'\b(?:UHD|HD)\b', airing['channel_name'], re.I) else 0)
        current = deduped.get(key)
        current_score = current and (
            1 if current['can_record'] else 0,
            1 if re.search(r'\b(?:UHD|HD)\b', current['channel_name'], re.I) else 0,
        )
        if current is None or score > current_score:
            deduped[key] = airing
    airings = sorted(deduped.values(), key=lambda item: item['start_ts'])
    return jsonify({
        'airings': airings, 'prog_type': prog_type, 'is_series': is_series, 'guess_pending': guess_pending,
        'commercial_free_only': False,
    })

# ── VLC Play ──────────────────────────────────────────────────────────────────

MAX_STREAMS = 6
# _vlc_streams: { channel_id: {'pid': int, 'ch_name': str, 'title': str} }
_vlc_streams = {}
_vlc_lock    = threading.Lock()
_eaglecast_sports_cache = {'at': 0, 'items': []}
_eaglecast_sports_lock = threading.Lock()

def _proc_dead(pid):
    """Return True if the process with this PID is no longer running."""
    try:
        os.kill(pid, 0)
        return False
    except (ProcessLookupError, OSError):
        return True

def _start_vlc_stream(channel_id, url, title='', ch_label='', ch_name=''):
    """Start one locally-authenticated stream in VLC and return its snapshot."""
    import signal as _sig
    with _vlc_lock:
        # Purge any VLC processes that have already exited
        dead = [cid for cid, v in _vlc_streams.items()
                if _proc_dead(v['pid'])]
        for cid in dead:
            del _vlc_streams[cid]
        # If already playing this channel, stop it first
        if channel_id in _vlc_streams:
            try: os.kill(_vlc_streams[channel_id]['pid'], _sig.SIGTERM)
            except Exception: pass
            del _vlc_streams[channel_id]
        # Enforce max streams
        if len(_vlc_streams) >= MAX_STREAMS:
            return None, f'Max {MAX_STREAMS} streams already playing'
        try:
            vlc_paths = [
                '/Applications/VLC.app/Contents/MacOS/VLC',
                '/usr/bin/vlc',
                'vlc',
            ]
            vlc_exe = next((p for p in vlc_paths if os.path.exists(p)), 'vlc')
            parts = [p for p in [title, ch_label] if p]
            display_title = '  —  '.join(parts) if parts else channel_id
            # Live MPEG-TS feeds can arrive with uneven timestamps.  Give VLC
            # a small, stable buffer and use the stream timestamps directly;
            # this prevents its adaptive clock from slowly drifting audio away
            # from video during live playback.  These flags are for playback
            # only and do not change the recording pipeline.
            cmd = [vlc_exe, url,
                   '--network-caching', '1500',
                   '--live-caching', '1500',
                   '--clock-jitter', '0',
                   '--clock-synchro', '0',
                   '--meta-title', display_title,
                   '--video-title', display_title,
                   '--video-title-timeout', '5000']
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _vlc_streams[channel_id] = {'pid': proc.pid, 'ch_name': ch_name, 'title': title}
            streams_snapshot = dict(_vlc_streams)
        except Exception as e:
            return None, str(e)
    return streams_snapshot, None

def _streams_payload(streams_snapshot):
    return {'ok': True, 'streams': [
        {'channel_id': cid, 'ch_name': v['ch_name'], 'title': v['title']}
        for cid, v in streams_snapshot.items()
    ]}

def _forward_to_play_agent(endpoint, payload):
    """Forward a play/stop request to the play agent running on the Mac."""
    import urllib.request as _ureq
    agent_url = load_config().get('play_agent_url', '').rstrip('/')
    if not agent_url:
        return None
    body = json.dumps(payload).encode()
    req = _ureq.Request(f"{agent_url}{endpoint}", data=body,
                        headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with _ureq.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        return {'error': str(exc)}

_CALL_SIGN_IN_NAME = re.compile(r'(?<![a-z0-9])([wk][a-z]{2,3})(?:[- ]?(?:dt|hd|tv|ld|cd|lp))?\d*(?![a-z0-9])')


def _no_feed_message(channel_id, ch_name):
    """Plain words for a listing with no live stream, naming another listing of the same station that has one."""
    label = str(ch_name or channel_id)
    found = _CALL_SIGN_IN_NAME.search(label.lower())
    better = []
    if found:
        sign = found.group(1)
        for c in list(_epg.get('channels', [])):
            other = str(c.get('name', ''))
            if c.get('id') == channel_id or other == label:
                continue
            m = _CALL_SIGN_IN_NAME.search(other.lower())
            if not m or m.group(1) != sign:
                continue
            try:
                url, error, _dbg = _stream_url(c['id'], 'primestreams')
            except Exception:
                continue
            if url and not error and other not in better:
                better.append(other)
            if len(better) >= 3:
                break
    if better:
        return (f'"{label}" is a guide listing with no live stream of its own. '
                'Play it from "' + '" or "'.join(better) + '" instead.')
    return f'"{label}" is a guide listing with no live stream, and no other listing of this station has one either.'


@app.route('/epg-web/api/play', methods=['POST'])
def api_play():
    data       = request.json or {}
    channel_id = data.get('channel_id', '')
    title      = data.get('title', '')
    ch_label   = data.get('ch_label', '')
    ch_name    = data.get('ch_name', channel_id)
    url, err, dbg = _live_stream_url(channel_id)
    if err:
        if 'No stream_id found' in str(err):
            err = _no_feed_message(channel_id, ch_name)
        return jsonify({'error': err, 'debug': dbg}), 400
    agent_result = _forward_to_play_agent('/play', {
        'channel_id': channel_id, 'url': url,
        'title': title, 'ch_label': ch_label, 'ch_name': ch_name,
    })
    if agent_result is not None:
        return jsonify(agent_result), (500 if 'error' in agent_result else 200)
    streams_snapshot, start_error = _start_vlc_stream(channel_id, url, title, ch_label, ch_name)
    if start_error:
        return jsonify({'error': start_error}), 500
    return jsonify(_streams_payload(streams_snapshot))

PLAY_CUTOFF_SECONDS = 120
PLAY_GUARD_CHECK_SECONDS = 5


def _recordings_due_on(provider, margin=None):
    """Recordings on this connection that are running now or start within the cutoff: [(title, start_ts)]."""
    margin = PLAY_CUTOFF_SECONDS if margin is None else margin
    now = time.time()
    statuses = ('queued', 'scheduled', 'agent_claimed', 'preflight', 'waiting', 'recording')
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=2)
        conn.execute('PRAGMA busy_timeout=2000')
        rows = conn.execute(
            "SELECT title, start_ts FROM recordings WHERE COALESCE(stream_provider,'primestreams')=? "
            "AND status IN ({}) AND start_ts<=? AND stop_ts>? ORDER BY start_ts".format(','.join('?' * len(statuses))),
            [provider] + list(statuses) + [now + margin, now]).fetchall()
        conn.close()
        return rows
    except sqlite3.Error:
        return []


def _viewing_blocked_by_recording(provider):
    """(title, start_ts) of a recording that needs this connection, when watching would take it from the recording.

    Watching is cut off, and refused, from two minutes before a recording starts on the same connection: a recording
    always wins.  A provider that allows more than one connection only blocks when its connections are all due.
    """
    if not provider:
        return None
    capacity = 1 if provider == 'eaglecast' else _primestreams_max_connections()
    due = _recordings_due_on(provider)
    return due[0] if len(due) >= capacity else None


def _recording_priority_message(blocked):
    title, start_ts = blocked
    if float(start_ts) <= time.time():
        return f'"{title}" is recording on this connection now, so it cannot be watched.'
    return (f'"{title}" starts recording at {_local_dt(float(start_ts)).strftime("%-I:%M %p")} on this connection, '
            f'so watching stops two minutes before then.')


def _play_target(channel_id):
    """(address for the player, error, debug) for watching a channel live.

    The player is given a relay through this dashboard instead of the provider's address, so the dashboard can end
    the viewing when a recording needs the connection, and the player never receives the provider address or login.
    ``play_relay: false`` in the dashboard config gives the provider's address directly, as before.
    """
    from urllib.parse import quote
    url, err, dbg = _live_stream_url(channel_id)
    if err:
        return None, err, dbg
    if not load_config().get('play_relay', True):
        return url, None, dbg
    blocked = _viewing_blocked_by_recording((dbg or {}).get('provider') or '')
    if blocked:
        return None, _recording_priority_message(blocked), dbg
    return request.host_url.rstrip('/') + '/epg-web/api/play/proxy?channel_id=' + quote(channel_id), None, dbg


def _relay_live_stream(url, provider=''):
    """Relay a provider live stream to the requesting player (same-origin).

    With a ``provider`` the relay ends by itself when a recording needs that connection.
    """
    import urllib.request as _ureq
    from flask import Response, stream_with_context
    blocked = _viewing_blocked_by_recording(provider)
    if blocked:
        return jsonify({"error": _recording_priority_message(blocked)}), 409
    if provider == 'primestreams':
        _filler_yield_for_viewer()          # an automatic 24/7 capture lets go of the connection first
    try:
        upstream = _ureq.urlopen(_ureq.Request(url, headers={"User-Agent": "VLC/3.0"}), timeout=15)
    except Exception:
        return jsonify({"error": "Could not open the live stream"}), 502

    def _relay():
        with _relays_lock:
            _relay_counter[0] += 1
            relay_id = _relay_counter[0]
            _relays[relay_id] = time.time()
        last_check = time.time()
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                with _relays_lock:
                    _relays[relay_id] = time.time()
                yield chunk
                if provider and time.time() - last_check >= PLAY_GUARD_CHECK_SECONDS:
                    last_check = time.time()
                    if _viewing_blocked_by_recording(provider):
                        break           # a recording needs this connection: let go of it
        finally:
            upstream.close()
            with _relays_lock:
                _relays.pop(relay_id, None)

    return Response(stream_with_context(_relay()), mimetype="video/mp2t",
                    headers={"Cache-Control": "no-store"})

@app.route("/epg-web/api/play/proxy")
def api_play_proxy():
    """Play a live channel on the requesting device.

    Browsers cannot open the provider's MPEG-TS URL directly (CORS, and the
    signed URL embeds credentials), so the stream is relayed same-origin and
    the credentials never reach the page.
    """
    url, err, dbg = _live_stream_url(request.args.get("channel_id", ""))
    if err:
        return jsonify({"error": err}), 400
    return _relay_live_stream(url, (dbg or {}).get('provider') or '')

@app.route("/epg-web/api/play/eaglecast-proxy")
def api_play_eaglecast_proxy():
    stream_id = str(request.args.get("stream_id") or "")
    # Only feeds from the live-sports catalogue may be relayed.
    item = next((e for e in _eaglecast_live_sports() if e["stream_id"] == stream_id), None)
    if not item:
        return jsonify({"error": "That Eaglecast sports feed is no longer available."}), 404
    url = _eaglecast_stream_url(item["stream_id"], item["extension"])
    if not url:
        return jsonify({"error": "Eaglecast playback is not configured on this Mac."}), 503
    return _relay_live_stream(url, 'eaglecast')

@app.route("/epg-web/api/play/playlist.m3u")
def api_play_playlist():
    """A one-entry playlist that opens in VLC (or any player set for .m3u files).

    Takes ``channel_id`` (a live channel), ``plex_title`` (a movie in the Plex
    folder, streamed from this server) or ``eaglecast_id`` (a live-sports feed).
    VLC reconnects through provider cuts that a browser player cannot, and plays
    any video format, so this is how a click hands the video to VLC.
    """
    from urllib.parse import quote
    from flask import Response
    channel_id = request.args.get("channel_id", "")
    plex_title = request.args.get("plex_title", "")
    eaglecast_id = request.args.get("eaglecast_id", "")
    title = re.sub(r'[\r\n]+', ' ', request.args.get("title", "") or channel_id or plex_title).strip()[:100]
    if plex_title:
        url = request.host_url.rstrip('/') + '/epg-web/api/plex/stream?title=' + quote(plex_title)
    elif eaglecast_id:
        # Only feeds in the live-sports catalogue may be handed out.
        item = next((e for e in _eaglecast_live_sports() if e["stream_id"] == str(eaglecast_id)), None)
        url = _eaglecast_stream_url(item["stream_id"], item["extension"]) if item else None
        if not url:
            return jsonify({"error": "That Eaglecast sports feed is not available."}), 404
    else:
        url, err, dbg = _play_target(channel_id)
        if err:
            return jsonify({"error": err}), 400
    body = f"#EXTM3U\n#EXTINF:-1,{title}\n{url}\n"
    return Response(body, mimetype="audio/x-mpegurl",
                    headers={"Content-Disposition": 'attachment; filename="epg-live.m3u"',
                             "Cache-Control": "no-store"})

# Eaglecast allows one connection at a time.  A job in these states holds it.
_PROVIDER_CONNECTION_STATES = {'recording', 'preflight'}

def _busy_eaglecast_titles(recs):
    """Titles of recordings that currently hold the single Eaglecast connection."""
    return sorted({str(r.get('title', '')) for r in recs
                   if (r.get('stream_provider') or 'primestreams') == 'eaglecast'
                   and _rec_status_base(r.get('status')) in _PROVIDER_CONNECTION_STATES})

def _airing_play_state(channel_id, channel_name, on_now, record_error):
    """(can_play, why not) for one airing in the programme window.

    An airing that is on NOW is played live, so it is judged like live viewing (a recording that is actually using
    the connection blocks it), not by the whole recording window: a booking later in the airing would otherwise hide
    Play although nothing is recording.  Other airings keep the recording check.
    """
    error = record_error
    if on_now:
        _url, error, _dbg = _live_stream_url(channel_id)
    return (not error and not _is_foreign_recording_feed(channel_name)), _play_blocked_note(error)


def _live_stream_url(channel_id):
    """Stream for watching a channel live now: Eaglecast first when it is mapped, but PrimeStreams when a recording
    holds Eaglecast's single connection and PrimeStreams carries the channel too."""
    url, err, dbg = _stream_url(channel_id)
    if (dbg or {}).get('provider') == 'eaglecast':
        with _rec_lock:
            busy = _busy_eaglecast_titles(list(_recs.values()))
        if busy:
            ps_url, ps_err, ps_dbg = _stream_url(channel_id, 'primestreams')
            if ps_url and not ps_err:
                return ps_url, None, ps_dbg
    return url, err, dbg

@app.route("/epg-web/api/play/provider")
def api_play_provider():
    """Which provider a live channel uses, and whether playing it would collide
    with a recording that already holds that provider's single connection."""
    channel_id = request.args.get("channel_id", "")
    _url, _err, dbg = _live_stream_url(channel_id)
    provider = (dbg or {}).get('provider') or 'primestreams'
    busy, why_not_primestreams = [], ''
    if provider == 'eaglecast':
        with _rec_lock:
            busy = _busy_eaglecast_titles(list(_recs.values()))
        if busy:
            # Eaglecast is taken and the live check stayed on it: PrimeStreams could not take over.  Say why.
            _pu, ps_err, _pd = _stream_url(channel_id, 'primestreams')
            why_not_primestreams = _play_blocked_note(ps_err) or 'it has no stream for this channel'
    return jsonify({'provider': provider, 'busy': bool(busy), 'busy_with': busy,
                    'primestreams_why_not': why_not_primestreams})

@app.route("/epg-web/api/play/check")
def api_play_check():
    """Would Play work right now?  {ok: true} or {ok: false, error: reason}, without opening the stream."""
    _url, err, _dbg = _play_target(request.args.get("channel_id", ""))
    return jsonify({"ok": not err, "error": str(err or "")})

@app.route("/epg-web/api/play/stream-url")
def api_play_stream_url():
    channel_id = request.args.get("channel_id", "")
    url, err, dbg = _play_target(channel_id)
    if err:
        return jsonify({"error": err, "debug": dbg}), 400
    return jsonify({"ok": True, "url": url})

def _eaglecast_sports_terms(value):
    return bool(re.search(
        r'\b(?:sport|nfl|nba|nhl|mlb|ncaa|espn|fox\s*soccer|golf|tennis|cricket|rugby|soccer|football|baseball|basketball|hockey|mma|ufc|boxing|wwe|wrestling|racing|motorsport|nascar|formula\s*1|fubo)\b',
        str(value or ''), re.I))

def _eaglecast_live_sports():
    """Extra US Eaglecast sports feeds, safe for live VLC playback only.

    These feeds deliberately do not become guide mappings or recording sources:
    a matching display name is not proof that an IPTV stream carries a guide
    station.  The short cache prevents opening the provider's large catalogue
    on every browser repaint.
    """
    now = time.time()
    with _eaglecast_sports_lock:
        if now - _eaglecast_sports_cache['at'] < 300:
            return list(_eaglecast_sports_cache['items'])
        cfg = _load_eaglecast_test_config()
        if not all(cfg.get(key) for key in ('server_url', 'username', 'password')):
            return []
        raw = _eaglecast_live_streams(cfg)
        seen, items = set(), []
        for stream in raw:
            name = str(stream.get('name') or '').strip()
            stream_id = str(stream.get('stream_id') or '').strip()
            # The full provider catalogue is international and enormous.  This
            # is the US/USA labelled sports portion the guide is intended for.
            if not re.match(r'^\s*(?:US|USA)\s*[|:/-]\s*', name, re.I):
                continue
            clean = re.sub(r'^\s*(?:US|USA)\s*[|:/-]\s*', '', name, flags=re.I).strip()
            if not stream_id or not _eaglecast_sports_terms(clean):
                continue
            # Provider returns exact duplicate aliases; retain real regional
            # variants but collapse identical feed names.
            key = _strict_channel_identity(clean)
            if not key or key in seen:
                continue
            seen.add(key)
            items.append({'stream_id': stream_id, 'name': clean,
                          'extension': str(stream.get('container_extension') or 'ts')})
        items.sort(key=lambda item: item['name'].lower())
        _eaglecast_sports_cache.update({'at': now, 'items': items})
        return list(items)

def _eaglecast_stream_is_playable(stream_url):
    """Confirm a live feed supplies video before opening an empty VLC window.

    IPTV catalogues can retain regional aliases after their underlying feed has
    stopped.  A short local ffprobe costs a few seconds only when the user
    presses Play, and prevents an optimistic UI from reporting a blank player
    as successful playback.  Do not include the signed URL in any response or
    log because it contains provider credentials.
    """
    try:
        probe = subprocess.run(
            ['ffprobe', '-v', 'error', '-rw_timeout', '8000000',
             '-show_entries', 'stream=codec_type', '-of', 'csv=p=0', stream_url],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            timeout=10)
        return probe.returncode == 0 and 'video' in (probe.stdout or '').lower()
    except (OSError, subprocess.TimeoutExpired):
        return False

@app.route('/epg-web/api/eaglecast/live-sports')
def api_eaglecast_live_sports():
    try:
        items = _eaglecast_live_sports()
        with _rec_lock:
            busy = _busy_eaglecast_titles(list(_recs.values()))
        return jsonify({'items': items, 'total': len(items), 'busy_with': busy})
    except Exception as exc:
        return jsonify({'error': f'Could not load Eaglecast live sports: {exc}'}), 502

@app.route('/epg-web/api/play/eaglecast-live', methods=['POST'])
def api_play_eaglecast_live():
    data = request.json or {}
    stream_id = str(data.get('stream_id') or '')
    # Never accept an arbitrary stream ID from a browser request.  It must be
    # one enumerated by the live-only sports catalogue in this server process.
    item = next((entry for entry in _eaglecast_live_sports()
                 if entry['stream_id'] == stream_id), None)
    if not item:
        return jsonify({'error': 'That Eaglecast sports feed is no longer available. Reload the catalog.'}), 404
    url = _eaglecast_stream_url(item['stream_id'], item['extension'])
    if not url:
        return jsonify({'error': 'Eaglecast playback is not configured on this Mac.'}), 503
    if not _eaglecast_stream_is_playable(url):
        return jsonify({'error': 'This Eaglecast feed is not responding with video right now. Choose another feed; VLC was not opened.'}), 503
    channel_id = 'eaglecast-live:' + item['stream_id']
    streams_snapshot, start_error = _start_vlc_stream(
        channel_id, url, data.get('title', ''), 'Eaglecast live-only', item['name'])
    if start_error:
        return jsonify({'error': start_error}), 500
    return jsonify(_streams_payload(streams_snapshot))

@app.route('/epg-web/api/play/stop', methods=['POST'])
def api_play_stop():
    import signal as _sig
    data       = request.json or {}
    channel_id = data.get('channel_id', '')
    agent_result = _forward_to_play_agent('/stop', {'channel_id': channel_id})
    if agent_result is not None:
        return jsonify(agent_result), (500 if 'error' in agent_result else 200)
    with _vlc_lock:
        if channel_id and channel_id in _vlc_streams:
            try: os.kill(_vlc_streams[channel_id]['pid'], _sig.SIGTERM)
            except Exception: pass
            del _vlc_streams[channel_id]
        elif not channel_id:
            # Stop all
            for v in _vlc_streams.values():
                try: os.kill(v['pid'], _sig.SIGTERM)
                except Exception: pass
            _vlc_streams.clear()
        streams_snapshot = dict(_vlc_streams)
    return jsonify({'ok': True, 'streams': [
        {'channel_id': cid, 'ch_name': v['ch_name'], 'title': v['title']}
        for cid, v in streams_snapshot.items()
    ]})

@app.route('/epg-web/api/play/status')
def api_play_status():
    with _vlc_lock:
        dead = [cid for cid, v in _vlc_streams.items() if _proc_dead(v['pid'])]
        for cid in dead:
            del _vlc_streams[cid]
        return jsonify({'streams': [
            {'channel_id': cid, 'ch_name': v['ch_name'], 'title': v['title']}
            for cid, v in _vlc_streams.items()
        ]})

# ── Recording Routes ──────────────────────────────────────────────────────────

# ── Series Recordings ────────────────────────────────────────────────────────

MAX_SERIES_UPGRADES_AT_ONCE = 3


def _ad_supported_episode_keys(guide_db_path, plain_title):
    """{(season, episode)} of this show whose recorded copies all came from ad-supported channels.

    Only episodes we recorded ourselves are known; an episode with no finished recording is not listed, and one
    that was ever recorded from a commercial-free channel is left out.
    """
    ad, free = set(), set()
    try:
        conn = sqlite3.connect(guide_db_path, timeout=10)
        rows = conn.execute("""SELECT title, channel, season_num, episode_num FROM recordings
                               WHERE status IN ('done','done_ts') AND season_num IS NOT NULL AND episode_num IS NOT NULL""").fetchall()
        conn.close()
    except sqlite3.Error:
        return set()
    for title, channel, season, episode in rows:
        if re.sub(r'\s*\(\d{4}\)\s*$', '', title or '').strip().lower() != plain_title:
            continue
        (free if _is_commercial_free_channel(channel or '') else ad).add((int(season), int(episode)))
    return ad - free


def _series_channel_rank(channel_name, quality):
    """Sort key for choosing which channel's airing of an episode to record: commercial-free first, then quality."""
    return (1 if _is_commercial_free_channel(channel_name) else 0, quality(channel_name))


def _schedule_series_airings(title, guide_db_path, movies_db_path, tz_str='America/New_York', explain=None, dry_run=False):
    """Queue recordings for all future primestreams airings of title. Returns count scheduled.

    With ``explain`` (a list) it also says, for each upcoming airing, why it was or was not booked; with
    ``dry_run`` nothing is booked at all (the "why wasn't this booked" check).
    """
    from zoneinfo import ZoneInfo
    import re as _re3
    local_tz  = ZoneInfo(tz_str)
    now_utc   = datetime.now(timezone.utc)
    now_str   = now_utc.strftime('%Y%m%d%H%M%S')
    clean     = _re3.match(r'^(.+?)\s*\(\d{4}\)\s*$', title)
    clean_title = clean.group(1).strip() if clean else title
    recordable = get_recordable_channel_ids(guide_db_path, movies_db_path)
    scheduled = 0

    def note(row, why):
        if explain is None:
            return
        try:
            when = _local_dt(datetime.strptime(row['start_utc'], '%Y%m%d%H%M%S').replace(
                tzinfo=timezone.utc).timestamp()).strftime('%a %b %d %H:%M')
        except Exception:
            when = str(row.get('start_utc', ''))
        sn, en = row.get('season_num'), row.get('episode_num')
        explain.append({'when': when, 'channel': row.get('channel_name') or row.get('channel_id'),
                        'episode': f'S{sn}E{en}' if sn is not None and en is not None else '', 'why': why})
    try:
        conn = sqlite3.connect(guide_db_path)
        conn.row_factory = sqlite3.Row
        rows = _query_in_chunks(
            conn,
            '''SELECT channel_id, channel_name, start_utc, end_utc,
                   episode_title, season_num, episode_num, desc
            FROM guide
            WHERE (lower(title)=lower(?) OR lower(title)=lower(?))
            AND start_utc > ? AND channel_id IN''',
            recordable,
            extra_params=[title, clean_title, now_str]
        )
        if explain is not None:
            for other in conn.execute('''SELECT channel_id, channel_name, start_utc, season_num, episode_num FROM guide
                                         WHERE (lower(title)=lower(?) OR lower(title)=lower(?)) AND start_utc > ?''',
                                      (title, clean_title, now_str)).fetchall():
                if other['channel_id'] not in recordable:
                    note(dict(other), 'no recording stream is set up for this channel')
        # Some provider rows omit episode details while a duplicate guide row
        # for the same airing contains them.  Match the closest such row so a
        # series recording gets a Plex-ready season/episode filename.
        enriched = []
        for row in rows:
            item = dict(row)
            if item['season_num'] is None or item['episode_num'] is None:
                airing_time = datetime.strptime(
                    item['start_utc'], '%Y%m%d%H%M%S'
                ).replace(tzinfo=timezone.utc)
                window_start = (airing_time - timedelta(minutes=15)).strftime('%Y%m%d%H%M%S')
                window_end = (airing_time + timedelta(minutes=15)).strftime('%Y%m%d%H%M%S')
                details = conn.execute('''
                    SELECT episode_title, season_num, episode_num
                           ,start_utc
                    FROM guide
                    WHERE lower(title)=lower(?)
                      AND season_num IS NOT NULL AND episode_num IS NOT NULL
                      AND start_utc BETWEEN ? AND ?
                ''', (clean_title, window_start, window_end)).fetchall()
                detail = min(
                    details,
                    key=lambda candidate: abs(
                        datetime.strptime(candidate['start_utc'], '%Y%m%d%H%M%S')
                        .replace(tzinfo=timezone.utc).timestamp() - airing_time.timestamp()
                    ),
                    default=None,
                )
                if detail:
                    item['episode_title'] = detail['episode_title'] or item['episode_title']
                    item['season_num'] = detail['season_num']
                    item['episode_num'] = detail['episode_num']
            if item['season_num'] is None or item['episode_num'] is None:
                # Still unnumbered: the same description on a numbered airing elsewhere names it exactly.
                known = _guide_known_episode(conn, title, item.get('desc'))
                if known:
                    item['season_num'], item['episode_num'] = known['season'], known['number']
                    item['episode_title'] = known['name'] or item.get('episode_title')
            enriched.append(item)
        rows = enriched
        conn.close()
    except Exception as e:
        print(f'[series] query error: {e}')
        return 0

    # Deduplicate: one best airing per unique episode.
    # Group by (season_num, episode_num) when available; prefer HD channels.
    def _ch_quality(name):
        n = (name or '').upper()
        if 'UHD' in n or '4K' in n: return 3
        if 'HD' in n:                return 2
        return 1

    # Do not automatically queue repeated attempts from a channel whose real
    # recording history marks it red/suspect.  A manual record remains allowed.
    reliability = _channel_recording_reliability()
    kept_rows = []
    for row in rows:
        if _is_foreign_recording_feed(row['channel_name']):
            note(row, 'a foreign-language feed')
        elif _is_automatic_recording_quarantined_channel(row['channel_name']):
            note(row, 'the channel is excluded from automatic recording')
        elif reliability.get(row['channel_id'], {}).get('level') == 'suspect':
            note(row, 'the channel has a poor recording record (reset it in the channel report if it is fixed)')
        elif _recent_same_source_failure(title, row['channel_id'], season=row.get('season_num'),
                                         episode=row.get('episode_num')):
            note(row, 'this episode failed on this channel in the last 14 days')
        else:
            kept_rows.append(row)
    rows = kept_rows
    ep_best = {}   # (sn, en) → row with best channel quality
    unknown_best = {}  # (channel, time) → unknown episode airing
    for r in rows:
        sn, en = r['season_num'], r['episode_num']
        if sn is not None and en is not None:
            key = (sn, en)
            # Any channel that carries the episode will do; a commercial-free one is preferred, then picture quality.
            if key not in ep_best or _series_channel_rank(r['channel_name'], _ch_quality) > _series_channel_rank(
                    ep_best[key]['channel_name'], _ch_quality):
                ep_best[key] = r
        else:
            # Keep unknown episodes distinct by the actual airing. They go to
            # the TV holding area on the recording Mac, never Movies.
            unknown_best[(r['channel_id'], r['start_utc'])] = r
    best_rows = list(ep_best.values()) + list(unknown_best.values())
    if explain is not None:
        chosen = {id(r) for r in best_rows}
        for r in rows:
            if id(r) not in chosen:
                note(r, 'the same episode is booked from a better channel')

    # A recurring rule means “get what is missing,” not “make another copy of
    # every episode Plex already owns.”  Episodes without S/E data remain
    # eligible because they cannot be matched safely to a Plex filename.
    plex_episode_keys = _plex_episode_keys(_plex_tv_path(load_config()))
    show_key = _norm_plex_show(clean_title)
    # An episode already in Plex that we recorded WITH commercials is recorded again when a commercial-free
    # airing is coming (a few at a time); the recorder then replaces the old copy.
    ad_only = _ad_supported_episode_keys(guide_db_path, re.sub(r'\s*\(\d{4}\)\s*$', '', title or '').strip().lower())
    with _rec_lock:
        upgrade_slots = max(0, MAX_SERIES_UPGRADES_AT_ONCE - sum(
            1 for rec in _recs.values()
            if rec.get('auto_upgrade') and rec.get('is_series') and _rec_is_active(rec)))
    not_in_plex = []
    for r in best_rows:
        if (r['season_num'] is None or r['episode_num'] is None or
                f"{show_key}|{int(r['season_num'])}|{int(r['episode_num'])}" not in plex_episode_keys):
            not_in_plex.append(r)
        elif ((int(r['season_num']), int(r['episode_num'])) in ad_only
              and _is_commercial_free_channel(r['channel_name']) and upgrade_slots > 0):
            r['_upgrade'] = True
            upgrade_slots -= 1
            not_in_plex.append(r)
        else:
            note(r, 'this episode is already in Plex')
    best_rows = not_in_plex

    plain_name = lambda text: re.sub(r'\s*\(\d{4}\)\s*$', '', text or '').strip().lower()
    mine = plain_name(title)
    booked = []          # (start, season, episode) of this title's active bookings, on any channel
    with _rec_lock:
        # _recs also contains a few transient UI/playback entries.  They are
        # active but are not recordings and have no guide channel or start
        # time.  Ignore them here rather than letting one abort a series run
        # after some episodes have already been queued.
        existing_keys = {
            (r['channel_id'], r['start_ts']) for r in _recs.values()
            if (_rec_is_active(r) and r.get('channel_id') is not None
                and r.get('start_ts') is not None)
        }
        booked.extend((float(r['start_ts']), r.get('season_num'), r.get('episode_num')) for r in _recs.values()
                      if (_rec_is_active(r) and r.get('start_ts') is not None
                          and plain_name(r.get('title')) == mine))
    # The in-memory list is empty during early startup, so also consult the
    # durable queue before adding work from an active series rule.
    try:
        conn = sqlite3.connect(guide_db_path)
        db_existing = conn.execute('''SELECT channel_id, start_ts FROM recordings
            WHERE status NOT IN ('done','done_ts','cancelled','failed','error',
                                 'skipped_existing_better','skipped_too_short')''').fetchall()
        booked.extend((float(row[0]), row[1], row[2]) for row in conn.execute(
            """SELECT start_ts, season_num, episode_num, title FROM recordings
               WHERE status NOT IN ('done','done_ts','cancelled','failed','error',
                                    'skipped_existing_better','skipped_too_short')""").fetchall()
            if plain_name(row[3]) == mine and row[0] is not None)
        # An airing the owner cancelled by hand is not booked again.
        db_cancelled = conn.execute("""SELECT channel_id, start_ts FROM recordings
            WHERE status='cancelled' AND failure_reason='Cancelled by user'
              AND stop_ts>?""", (time.time() - 3600,)).fetchall()
        conn.close()
        existing_keys.update((row[0], row[1]) for row in db_existing)
        existing_keys.update((row[0], row[1]) for row in db_cancelled)
    except Exception as exc:
        print(f'[series] queue dedupe lookup failed: {exc}')
    for r in best_rows:
        try:
            su = datetime.strptime(r['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
            eu = datetime.strptime(r['end_utc'],   '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
            key = (r['channel_id'], su.timestamp())
            if key in existing_keys:
                note(r, 'already queued, or cancelled by you')
                continue
            # The same airing or the same episode on another channel (an HD and a plain row, an east and a west
            # feed) is not booked again.  A row with no episode number still counts by its start time.
            if any(abs(start - su.timestamp()) <= 600
                   or (r.get('season_num') is not None and r.get('episode_num') is not None
                       and season == r.get('season_num') and number == r.get('episode_num'))
                   for start, season, number in booked):
                note(r, 'this time or this episode is already booked')
                continue
            rec_id = f"rec_{int(time.time()*1000)}_{r['channel_id'][:8]}"
            _url, stream_error, stream_debug = _resolve_recording_source(
                r['channel_id'], su.timestamp(), eu.timestamp()
            )
            if stream_error:
                note(r, 'no usable stream: ' + re.sub(r'https?://\S+', '<address>', str(stream_error))[:120])
                if not hasattr(_resolve_recording_source, '_no_stream_warned'):
                    _resolve_recording_source._no_stream_warned = set()
                if r['channel_id'] not in _resolve_recording_source._no_stream_warned:
                    print(f'[series] stream lookup failed for {r["channel_id"]}: {stream_error} (will not repeat)')
                    _resolve_recording_source._no_stream_warned.add(r['channel_id'])
                continue
            if dry_run:
                note(r, 'would replace a copy recorded with commercials' if r.get('_upgrade') else 'would be booked')
                continue
            backend = _recording_backend()
            rec = {
                'title': title, 'channel_id': r['channel_id'],
                'channel': r['channel_name'],
                'start_ts': su.timestamp(), 'stop_ts': eu.timestamp(),
                'status': 'queued', 'progress': 0, 'log': [], 'pid': None, 'file': None,
                'backend': backend, 'stream_id': str(stream_debug.get('stream_id') or ''),
                'stream_provider': str(stream_debug.get('provider') or 'primestreams'),
                'stream_extension': str(stream_debug.get('stream_extension') or 'ts'),
                'episode_title': r.get('episode_title') or '',
                'season_num': r.get('season_num'),
                'episode_num': r.get('episode_num'),
                'is_series': True,
                'auto_upgrade': bool(r.get('_upgrade')),
            }
            if not _db_upsert_rec(rec_id, rec):
                print(f'[series] could not persist recording {rec_id}; not scheduling')
                continue
            with _rec_lock:
                _recs[rec_id] = rec
                _rec_cancel_events[rec_id] = threading.Event()
                existing_keys.add(key)
                booked.append((su.timestamp(), r.get('season_num'), r.get('episode_num')))
            if backend == 'local':
                t = threading.Thread(target=_run_recording, args=(rec_id,), daemon=True)
                t.start()
            scheduled += 1
        except Exception as e:
            print(f'[series] airing error: {e}')
    return scheduled


@app.route('/epg-web/api/series-why')
def api_series_why():
    """Read-only: why each upcoming airing of a show was or was not booked by its series rule (``?title=``)."""
    title = request.args.get('title', '').strip()
    if not title:
        return jsonify({'error': 'give ?title='}), 400
    cfg = load_config()
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    rule = None
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        row = conn.execute('SELECT active FROM series_recordings WHERE lower(title)=lower(?)', (title,)).fetchone()
        conn.close()
        rule = None if row is None else bool(row[0])
    except sqlite3.Error:
        pass
    explain = []
    _schedule_series_airings(title, db_path, cfg.get('db_path', '/Volumes/EPG/Movies.db'),
                             cfg.get('timezone', 'America/New_York'), explain=explain, dry_run=True)
    return jsonify({'title': title, 'series_rule': ('none' if rule is None else 'on' if rule else 'paused'),
                    'airings': explain[:60]})


def _schedule_active_series(guide_db_path=None):
    """Queue newly available airings for every enabled series rule."""
    cfg = load_config()
    db_path = guide_db_path or cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    try:
        conn = sqlite3.connect(db_path)
        titles = [row[0] for row in conn.execute(
            'SELECT title FROM series_recordings WHERE active=1'
        ).fetchall()]
        conn.close()
    except Exception as exc:
        print(f'[series] active rule lookup failed: {exc}')
        return 0
    total = sum(_schedule_series_airings(
        title, db_path, cfg.get('db_path', '/Volumes/EPG/Movies.db'),
        cfg.get('timezone', 'America/New_York')
    ) for title in titles)
    if total:
        print(f'[series] queued {total} new airing(s) from active rules')
    total += _schedule_active_weekly_recordings(db_path)
    return total


def _weeks_cancelled_by_user(conn, title, channel_id, tz):
    """ISO weeks (year, week) in which the owner cancelled a booking of this rule's title on its channel.

    A weekly rule books one airing a week; once the owner has stopped that week's, a replay is not booked instead.
    """
    weeks = set()
    try:
        for (start_ts,) in conn.execute(
                "SELECT start_ts FROM recordings WHERE lower(title)=lower(?) AND channel_id=? AND status='cancelled' "
                "AND failure_reason='Cancelled by user' AND stop_ts>?", (title, channel_id, time.time() - 8 * 86400)):
            if start_ts:
                weeks.add(datetime.fromtimestamp(float(start_ts), tz).isocalendar()[:2])
    except sqlite3.Error:
        pass
    return weeks


def _schedule_active_weekly_recordings(guide_db_path=None):
    """Queue one matching guide airing per week for each weekly rule.

    Unlike a series rule, this is for a programme such as *NFL GameDay Final*
    which may not have episode numbers and may be replayed more than once.
    The selected channel, weekday and approximate time are all part of the
    rule, so it cannot quietly turn into a recording of every repeat.
    """
    cfg = load_config()
    db_path = guide_db_path or cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    try:
        tz = ZoneInfo(cfg.get('timezone', 'America/New_York'))
        now = time.time()
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rules = conn.execute('''SELECT title, channel_id, weekday, minute_of_day
                                FROM weekly_recordings WHERE active=1''').fetchall()
        queued = 0
        cancelled = _user_cancelled_airings()
        for rule in rules:
            rows = conn.execute('''SELECT title, channel_id, channel_name, start_utc, end_utc,
                                          episode_title, season_num, episode_num
                                   FROM guide
                                   WHERE lower(title)=lower(?) AND channel_id=?
                                     AND end_utc > ?
                                   ORDER BY start_utc''',
                                (rule['title'], rule['channel_id'],
                                 datetime.fromtimestamp(now, timezone.utc).strftime('%Y%m%d%H%M%S'))).fetchall()
            # Keep the closest listing to the original weekly clock time for
            # each calendar week.  A 90-minute guard accommodates normal
            # schedule shifts but rejects unrelated repeats on the same day.
            by_week = {}
            for row in rows:
                start = datetime.strptime(row['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
                local = start.astimezone(tz)
                if local.weekday() != int(rule['weekday']):
                    continue
                diff = abs((local.hour * 60 + local.minute) - int(rule['minute_of_day']))
                if diff > 90:
                    continue
                key = local.isocalendar()[:2]
                if key not in by_week or diff < by_week[key][0]:
                    by_week[key] = (diff, row, start)
            cancelled_weeks = _weeks_cancelled_by_user(conn, rule['title'], rule['channel_id'], tz)
            for week, (_diff, row, start) in by_week.items():
                if week in cancelled_weeks or _is_cancelled_by_user(cancelled, row['channel_id'], start.timestamp()):
                    continue            # the owner cancelled this week's airing: neither it nor a replay is booked
                end = datetime.strptime(row['end_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
                # Reuse the normal recording path: it resolves the verified
                # source, deduplicates, and applies sports overtime protection.
                with app.test_request_context('/epg-web/api/record', method='POST', json={
                    'title': row['title'], 'channel_id': row['channel_id'],
                    'channel_name': row['channel_name'], 'start_ts': start.timestamp(),
                    'stop_ts': end.timestamp(), 'episode_title': row['episode_title'] or '',
                    'season_num': row['season_num'], 'episode_num': row['episode_num'], 'origin': 'weekly',
                }):
                    response = api_record()
                if getattr(response, 'status_code', 500) < 300:
                    try:
                        booked = not (response.get_json() or {}).get('dup')
                    except Exception:
                        booked = True
                    queued += 1 if booked else 0
        conn.close()
        if queued:
            print(f'[weekly] queued {queued} weekly airing(s)')
        return queued
    except Exception as exc:
        print(f'[weekly] scheduling error: {exc}')
        return 0

@app.route('/epg-web/api/record/series', methods=['GET'])
def api_series_list():
    cfg = load_config()
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    now_str = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        series = conn.execute('SELECT id, title, created_at, active FROM series_recordings ORDER BY created_at DESC').fetchall()
        result = []
        for s in series:
            # Count upcoming primestreams airings
            recordable = get_recordable_channel_ids(db_path, cfg.get('db_path', '/Volumes/EPG/Movies.db'))
            cnt = 0
            if recordable:
                rows = _query_in_chunks(
                    conn,
                    'SELECT COUNT(*) FROM guide WHERE lower(title)=lower(?) AND start_utc>? AND channel_id IN',
                    recordable,
                    extra_params=[s['title'], now_str]
                )
                cnt = sum(r[0] for r in rows)
            result.append({'id': s['id'], 'title': s['title'], 'created_at': s['created_at'],
                           'active': s['active'], 'upcoming': cnt})
        conn.close()
        return jsonify({'series': result})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/epg-web/api/record/series', methods=['POST'])
def api_series_add():
    data  = request.json or {}
    title = data.get('title', '').strip()
    if not title:
        return jsonify({'error': 'No title'}), 400
    cfg = load_config()
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    ensure_guide_db(db_path)
    try:
        conn = sqlite3.connect(db_path)
        conn.execute(
            'INSERT OR REPLACE INTO series_recordings(title, created_at, active) VALUES(?,?,1)',
            (title, datetime.now(timezone.utc).isoformat())
        )
        conn.commit()
        conn.close()
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    scheduled = _schedule_series_airings(title, db_path,
                    cfg.get('db_path', '/Volumes/EPG/Movies.db'),
                    cfg.get('timezone', 'America/New_York'))
    return jsonify({'ok': True, 'scheduled': scheduled})

@app.route('/epg-web/api/record/series/cancel', methods=['POST'])
def api_series_cancel():
    data  = request.json or {}
    title = data.get('title', '').strip()
    if not title:
        return jsonify({'error': 'No title'}), 400
    cfg = load_config()
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    try:
        conn = sqlite3.connect(db_path)
        conn.execute('UPDATE series_recordings SET active=0 WHERE title=?', (title,))
        conn.commit()
        conn.close()
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    # Cancel any queued (not yet started) recordings for this title
    cancelled = 0
    cancelled_ids = []
    with _rec_lock:
        for rec_id, rec in _recs.items():
            if (rec.get('title','').lower() == title.lower() and
                    _rec_status_base(rec.get('status')) in ('queued', 'scheduled')):
                _rec_cancel_events.setdefault(rec_id, threading.Event()).set()
                rec['status'] = 'cancelled'
                cancelled += 1
                cancelled_ids.append(rec_id)
    for rec_id in cancelled_ids:
        _db_update_rec_status(rec_id, 'cancelled', 'Series recording cancelled by user')
    return jsonify({'ok': True, 'cancelled': cancelled})

@app.route('/epg-web/api/record/weekly', methods=['POST'])
def api_weekly_recording_add():
    """Remember this exact channel/time as a once-per-week recording."""
    data = request.json or {}
    title = str(data.get('title') or '').strip()
    channel_id = str(data.get('channel_id') or '').strip()
    try:
        start_ts = float(data.get('start_ts'))
        stop_ts = float(data.get('stop_ts'))
    except (TypeError, ValueError):
        return jsonify({'error': 'This airing has no usable time'}), 400
    if not title or not channel_id or stop_ts <= start_ts:
        return jsonify({'error': 'This airing cannot be made weekly'}), 400
    cfg = load_config()
    db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    ensure_guide_db(db_path)
    local = datetime.fromtimestamp(start_ts, ZoneInfo(cfg.get('timezone', 'America/New_York')))
    try:
        conn = sqlite3.connect(db_path)
        conn.execute('''INSERT OR REPLACE INTO weekly_recordings
                        (title, channel_id, weekday, minute_of_day, created_at, active)
                        VALUES(?,?,?,?,?,1)''',
                     (title, channel_id, local.weekday(), local.hour * 60 + local.minute,
                      datetime.now(timezone.utc).isoformat()))
        conn.commit()
        conn.close()
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500

    # When the button is used during a live showing, start saving the rest of
    # today’s programme too.  Future weeks are then discovered automatically
    # each time the guide refreshes.
    current_queued = False
    if start_ts <= time.time() < stop_ts:
        with app.test_request_context('/epg-web/api/record', method='POST', json={
            'title': title, 'channel_id': channel_id,
            'channel_name': data.get('channel_name') or channel_id,
            'start_ts': start_ts, 'stop_ts': stop_ts,
            'sports_event': bool(data.get('sports_event', False)),
        }):
            response = api_record()
        current_queued = getattr(response, 'status_code', 500) < 300
    future_queued = _schedule_active_weekly_recordings(db_path)
    return jsonify({
        'ok': True, 'current_queued': current_queued, 'scheduled': future_queued,
        'weekday': local.strftime('%A'), 'time': local.strftime('%-I:%M %p'),
    })

def _airing_already_attempted(channel_id, start_ts, title):
    """True when this exact airing (same channel and title, start within 5 s) already has a booking that has ended.

    Failed, finished, skipped and missed bookings are not "active", so the duplicate check let an automatic booker (the
    weekly rule above all) book the same airing again after each failure: on Nov 30 NFL GameDay Final at 6:00 AM was
    booked eight times, they started together and fought over the one PrimeStreams connection.  A cancelled booking is
    not counted here (``_is_cancelled_by_user`` decides about those).
    """
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=3)
        conn.execute('PRAGMA busy_timeout=3000')
        row = conn.execute("SELECT 1 FROM recordings WHERE channel_id=? AND lower(title)=lower(?) "
                           "AND start_ts>? AND start_ts<? AND status NOT IN "
                           "('cancelled','queued','scheduled','agent_claimed','preflight','waiting','recording') LIMIT 1",
                           (channel_id, str(title or ''), float(start_ts) - 5, float(start_ts) + 5)).fetchone()
        conn.close()
        return bool(row)
    except (sqlite3.Error, TypeError, ValueError):
        return False


def _find_duplicate_recording(recs, title, start_ts, channel_id='', stream_provider='', stream_id=''):
    """Return the id of an active job that already covers this airing, else None.

    Two guide listings can point at one provider stream (for example "NFL Network"
    and "NFL Network HD").  A job is a duplicate if it starts within 5 seconds and
    is on the same guide channel, the same provider stream, or has the same title
    (the output file is named from title and start time, so those would collide).
    ``recs`` is an iterable of (rec_id, rec) pairs.
    """
    wanted_title = _safe_filename(title).lower()
    for rec_id, rec in recs:
        if not _rec_is_active(rec) or abs(float(rec.get('start_ts') or 0) - start_ts) >= 5:
            continue
        same_channel = bool(channel_id) and rec.get('channel_id', '') == channel_id
        same_stream = (bool(stream_id) and str(rec.get('stream_id') or '') == str(stream_id)
                       and (rec.get('stream_provider') or 'primestreams') == (stream_provider or 'primestreams'))
        same_title = _safe_filename(rec.get('title', '')).lower() == wanted_title
        if same_channel or same_stream or same_title:
            return rec_id
    return None

DEFAULT_MAX_CONCURRENT_RECORDINGS = 6

def _recording_slot_conflicts(recs, start_ts, stop_ts, limit):
    """Return the overlapping jobs if a new recording would exceed ``limit``.

    ``recs`` is an iterable of recording dicts.  Only jobs whose window overlaps
    [start_ts, stop_ts) matter, and the peak number running at the same instant
    inside that window is what is compared with the limit.  Returns an empty
    list when there is room.
    """
    overlapping = [r for r in recs
                   if _rec_is_active(r)
                   and float(r.get('start_ts') or 0) < stop_ts
                   and float(r.get('stop_ts') or 0) > start_ts]
    points = {start_ts}
    points.update(max(float(r['start_ts']), start_ts) for r in overlapping)
    peak, busiest = 0, []
    for t in points:
        running = [r for r in overlapping
                   if float(r['start_ts']) <= t < float(r['stop_ts'])]
        if len(running) > peak:
            peak, busiest = len(running), running
    return busiest if peak >= limit else []

def _slot_conflict_items(recs, conflicts):
    """The jobs that fill the slots, with their ids so one can be removed: [{id, title, ...}].

    ``recs`` is an iterable of (rec_id, rec) pairs; ``conflicts`` the rec dicts that overlap.
    """
    wanted = {id(r) for r in conflicts}
    items = [{'id': rec_id, 'title': str(rec.get('title', '')),
              'channel': str(rec.get('channel') or rec.get('channel_id') or ''),
              'start_ts': float(rec.get('start_ts') or 0), 'stop_ts': float(rec.get('stop_ts') or 0),
              'status': _rec_status_base(rec.get('status')),
              'running': _rec_status_base(rec.get('status')) in ('recording', 'converting', 'awaiting_transfer',
                                                                  'transferring', 'copying')}
             for rec_id, rec in recs if id(rec) in wanted]
    return sorted(items, key=lambda i: (i['start_ts'], i['title'].lower()))

def _is_private_title(title, year):
    """Is this Wanted film marked private?  (A film is private by its title and year.)"""
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        try:
            row = conn.execute('SELECT 1 FROM private_titles WHERE norm=? AND year=?',
                               (fold_title(title), _clean_year(year))).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return bool(row)


def _private_titles():
    """{(folded title, year)} of every film marked private."""
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        try:
            return {(r[0], r[1]) for r in conn.execute('SELECT norm, year FROM private_titles')}
        finally:
            conn.close()
    except sqlite3.Error:
        return set()


@app.route('/epg-web/api/wanted/private', methods=['POST'])
def api_wanted_private():
    """Mark a film private (recordings go to the private folder, not Plex) or not."""
    data = request.json or {}
    title = str(data.get('title', '')).strip()
    year = _clean_year(data.get('year'))
    if not title or not year:
        return jsonify({'ok': False, 'error': 'A title and a year are needed.'}), 400
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        try:
            conn.execute('CREATE TABLE IF NOT EXISTS private_titles (norm TEXT, year TEXT, PRIMARY KEY (norm, year))')
            if data.get('private'):
                conn.execute('INSERT OR IGNORE INTO private_titles(norm, year) VALUES (?, ?)', (fold_title(title), year))
            else:
                conn.execute('DELETE FROM private_titles WHERE norm=? AND year=?', (fold_title(title), year))
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 503
    return jsonify({'ok': True, 'private': bool(data.get('private'))})


_film_year_cache = {}          # (folded title, length bucket) -> (year, looked up at)
FILM_YEAR_CACHE_SECONDS = 7 * 86400
FILM_YEAR_RETRY_SECONDS = 3600     # a lookup that found nothing is not repeated for an hour


def _film_candidates(title, cfg):
    """[(year, runtime minutes or 0, id)] of the films that have exactly this title.

    TMDb first (generous limits), OMDb if TMDb gave nothing.  Only an exact title counts, so
    a longer title that merely contains it is never taken.
    """
    from urllib import request as urlreq
    from urllib.parse import quote
    wanted = fold_title(title)
    found = []
    tmdb_key = cfg.get('tmdb_key', '')
    if tmdb_key:
        try:
            with urlreq.urlopen(f'https://api.themoviedb.org/3/search/movie?api_key={tmdb_key}'
                                f'&query={quote(title)}', timeout=5) as resp:
                results = json.loads(resp.read()).get('results', [])
            for item in results:
                if wanted in (fold_title(item.get('title')), fold_title(item.get('original_title'))):
                    year = _clean_year((item.get('release_date') or '')[:4])
                    if year:
                        found.append((year, 0, ('tmdb', item.get('id'))))
        except Exception as exc:
            print(f'[year-lookup] TMDb: {exc}')
    omdb_key = cfg.get('omdb_key', '')
    if not found and omdb_key:
        try:
            with urlreq.urlopen(f'http://www.omdbapi.com/?s={quote(title)}&type=movie&apikey={omdb_key}', timeout=5) as resp:
                answer = json.loads(resp.read())
            _log_omdb_error(answer)
            for item in answer.get('Search', []) or []:
                if fold_title(item.get('Title')) == wanted:
                    year = _clean_year(item.get('Year'))
                    if year:
                        found.append((year, 0, ('omdb', item.get('imdbID'))))
        except Exception as exc:
            print(f'[year-lookup] OMDb: {exc}')
    return found


def _candidate_runtime(candidate_id, cfg):
    """Running time in minutes of one candidate film, or 0 if it cannot be found."""
    from urllib import request as urlreq
    source, ident = candidate_id
    try:
        if source == 'tmdb':
            with urlreq.urlopen(f'https://api.themoviedb.org/3/movie/{ident}?api_key={cfg.get("tmdb_key", "")}', timeout=5) as resp:
                return _metadata_runtime_minutes(json.loads(resp.read()).get('runtime'))
        with urlreq.urlopen(f'http://www.omdbapi.com/?i={ident}&apikey={cfg.get("omdb_key", "")}', timeout=5) as resp:
            answer = json.loads(resp.read())
        _log_omdb_error(answer)
        return _metadata_runtime_minutes(answer.get('Runtime'))
    except Exception as exc:
        print(f'[year-lookup] runtime: {exc}')
        return 0


def _film_year_by_title(title, minutes=0):
    """The year of a film found by its title alone, or '' when that is not certain.

    One film has the title (one year among the exact matches): that year.  Several films
    share it (a remake): only if exactly one of them has about the airing's running time,
    otherwise blank.  A year is never guessed: it decides which copy in Plex is "the same".
    """
    key = (fold_title(title), int(float(minutes or 0) // 10))
    cached = _film_year_cache.get(key)
    if cached and time.time() - cached[1] < (FILM_YEAR_CACHE_SECONDS if cached[0] else FILM_YEAR_RETRY_SECONDS):
        return cached[0]
    cfg = load_config()
    year = ''
    try:
        candidates = _film_candidates(title, cfg)
        years = {c[0] for c in candidates}
        if len(years) == 1:
            year = years.pop()
        elif len(years) > 1 and minutes:
            tolerance = max(8.0, float(minutes) * 0.12)
            close = {}
            for candidate_year, _runtime, ident in candidates[:6]:
                runtime = _candidate_runtime(ident, cfg)
                if runtime and abs(runtime - float(minutes)) <= tolerance:
                    close[candidate_year] = runtime
            if len(close) == 1:
                year = next(iter(close))
    except Exception as exc:
        print(f'[year-lookup] {exc}')
    _film_year_cache[key] = (year, time.time())
    return year


_film_signals_cache = {}
_film_years_cache = {}


def _loose_title_match(wanted, result):
    """Is a search result's title close enough to the folder's folded title?  One contains the other
    and the shorter one has at least 5 letters, so very short titles never match loosely."""
    for candidate in (result.get('title'), result.get('original_title')):
        folded = fold_title(candidate)
        shorter, longer = sorted((wanted, folded), key=len)
        if len(shorter) >= 5 and shorter in longer:
            return True
    return False


@app.route('/epg-web/api/film-years')
def api_film_years():
    """Every film that has exactly this title, with its year (and running time if asked).

    Used by the year-check tool: a folder named with the wrong year can be matched to the
    right film by its title alone, and by the length of the file when several films share
    the title.  ``runtime=1`` adds each film's running time (one more request per film).
    """
    title = request.args.get('title', '').strip()
    want_runtime = request.args.get('runtime') == '1'
    if not title:
        return jsonify({'candidates': [], 'error': 'No title'}), 400
    key = (fold_title(title), want_runtime)
    cached = _film_years_cache.get(key)
    if cached and time.time() - cached[1] < FILM_YEAR_CACHE_SECONDS:
        return jsonify({'candidates': cached[0]})
    cfg = load_config()
    try:
        found = _film_candidates(title, cfg)
    except Exception as exc:
        return jsonify({'candidates': [], 'error': str(exc)}), 502
    by_year = {}
    for year, _runtime, ident in found:
        runtime = _candidate_runtime(ident, cfg) if want_runtime and len(by_year) < 6 and year not in by_year else 0
        by_year.setdefault(year, {'year': year, 'runtime': runtime, 'source': ident[0]})
    candidates = [by_year[y] for y in sorted(by_year)]
    _film_years_cache[key] = (candidates, time.time())
    return jsonify({'candidates': candidates})


@app.route('/epg-web/api/film-signals')
def api_film_signals():
    """What the film database says about a film's content: adult flag, rating, genres, keywords.

    Used by the private-movies tool to suggest films that may be adult.  The TMDb key stays
    on this server.  Only an exact title (and the year, if one is given) counts as a match.
    """
    from urllib import request as urlreq
    from urllib.parse import quote
    title = request.args.get('title', '').strip()
    year = _clean_year(request.args.get('year'))
    if not title:
        return jsonify({'found': False, 'error': 'No title'}), 400
    key = (fold_title(title), year)
    if key in _film_signals_cache:
        return jsonify(_film_signals_cache[key])
    tmdb_key = load_config().get('tmdb_key', '')
    if not tmdb_key:
        return jsonify({'found': False, 'error': 'No TMDb key is set on this server.'}), 503
    try:
        url = f'https://api.themoviedb.org/3/search/movie?api_key={tmdb_key}&query={quote(title)}'
        with urlreq.urlopen(url, timeout=8) as resp:
            results = json.loads(resp.read()).get('results', [])
        wanted = fold_title(title)
        exact = [r for r in results if wanted in (fold_title(r.get('title')), fold_title(r.get('original_title')))]
        if year:
            exact = [r for r in exact if _clean_year((r.get('release_date') or '')[:4]) == year]
        loose = False
        if not exact and year:
            # A closer-enough title in the same year (or one off): "Superman The Movie" is
            # "Superman" in the database.  Only for a title of 5+ letters, and only when the year
            # is known, so a short title cannot match just anything.
            exact = [r for r in results if _loose_title_match(wanted, r) and
                     abs(int(_clean_year((r.get('release_date') or '')[:4]) or 0) - int(year)) <= 1]
            loose = bool(exact)
        if not exact:
            return jsonify({'found': False})
        film = exact[0]
        url = (f'https://api.themoviedb.org/3/movie/{film["id"]}?api_key={tmdb_key}'
               '&append_to_response=release_dates,keywords')
        with urlreq.urlopen(url, timeout=8) as resp:
            details = json.loads(resp.read())
    except Exception as exc:
        return jsonify({'found': False, 'error': str(exc)}), 502
    certification = ''
    for country in (details.get('release_dates') or {}).get('results', []):
        if country.get('iso_3166_1') == 'US':
            certification = next((r.get('certification') for r in country.get('release_dates', [])
                                  if r.get('certification')), '')
            break
    answer = {
        'found': True, 'id': film['id'], 'title': details.get('title') or film.get('title'),
        'year': _clean_year((details.get('release_date') or '')[:4]),
        'match': 'loose' if loose else 'exact',
        'adult': bool(details.get('adult')), 'certification': certification,
        'genres': [g.get('name', '') for g in details.get('genres', [])],
        'keywords': [k.get('name', '') for k in (details.get('keywords') or {}).get('keywords', [])],
    }
    _film_signals_cache[key] = answer
    return jsonify(answer)


# Time shifts to try, in order, when matching one listing of a film to another: the same time,
# then three hours either way (East, West and Pacific feeds of one channel).
GUIDE_FEED_SHIFTS = ((0,), (10800, -10800))


def _guide_year_for_airing(guide_db, channel_id, title, start_ts):
    """The year the guide gives this airing, or '' if it gives none or is not sure.

    Looks at this channel first, then the same title on any channel starting within
    15 minutes (the year is on the Schedules Direct listing, the recording is usually
    made from a provider channel).  Two different years in that window means a guess,
    so the answer is blank.
    """
    try:
        centre = datetime.fromtimestamp(float(start_ts), timezone.utc)
        conn = sqlite3.connect(guide_db, timeout=10)
        try:
            for shifts in GUIDE_FEED_SHIFTS:
                rows = []
                for shift in shifts:
                    middle = centre + timedelta(seconds=shift)
                    lower = (middle - timedelta(minutes=15)).strftime('%Y%m%d%H%M%S')
                    upper = (middle + timedelta(minutes=15)).strftime('%Y%m%d%H%M%S')
                    rows += conn.execute('''SELECT year, channel_id FROM guide
                                            WHERE lower(title)=lower(?) AND start_utc BETWEEN ? AND ?
                                              AND year IS NOT NULL AND year != \'\'''',
                                         (title, lower, upper)).fetchall()
                if rows:
                    break
        finally:
            conn.close()
    except (sqlite3.Error, ValueError, TypeError):
        return ''
    here = {_clean_year(y) for y, cid in rows if str(cid) == str(channel_id)} - {''}
    if len(here) == 1:
        return here.pop()
    anywhere = {_clean_year(y) for y, _cid in rows} - {''}
    return anywhere.pop() if len(anywhere) == 1 else ''

@app.route('/epg-web/api/record', methods=['POST'])
def api_record():
    data       = request.json or {}
    title      = data.get('title', 'Unknown')
    channel_id = data.get('channel_id', '')
    start_ts   = float(data.get('start_ts', time.time()))
    stop_ts    = float(data.get('stop_ts', time.time() + 3600))
    episode_title = str(data.get('episode_title', '') or '').strip()
    season_num = data.get('season_num')
    episode_num = data.get('episode_num')
    try:
        season_num = int(season_num) if season_num is not None else None
        episode_num = int(episode_num) if episode_num is not None else None
    except (TypeError, ValueError):
        season_num = episode_num = None
    if season_num is None and episode_num is None and not episode_title:
        # An airing the guide did not number whose exact description is on a numbered airing elsewhere (ANTENNA TV
        # and FETV, say) is that episode: record it as such so it is filed and named like any numbered recording.
        known = _exact_episode_for_airing(_guide_db_path(), channel_id, title, start_ts)
        if known:
            season_num, episode_num, episode_title = known['season'], known['number'], known['name']
    # Automatic bookers (weekly rule, Wanted pass, upgrades) say so in ``origin`` and never book an airing the owner
    # cancelled by hand; a booking pressed by hand (no origin) always goes through.
    origin = str(data.get('origin') or 'manual')[:20]
    if origin != 'manual' and _is_cancelled_by_user(_user_cancelled_airings(), channel_id, start_ts):
        return jsonify({'ok': False, 'cancelled_by_user': True,
                        'error': 'You cancelled this airing, so automatic booking skips it.'}), 409
    # An automatic booker never books an airing again once a booking of it has ended (failed, finished, skipped): a failed
    # one is retried on ANOTHER airing by the retry search, not by booking the same one over and over.
    if origin != 'manual' and _airing_already_attempted(channel_id, start_ts, title):
        return jsonify({'ok': True, 'id': 'dup', 'dup': True, 'already_tried': True})
    rec_id     = str(uuid.uuid4())[:8]
    cfg2        = load_config()
    guide_db    = cfg2.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
    movies_db   = cfg2.get('db_path', '/Volumes/EPG/Movies.db')
    # Prefer the guide's classification below, but preserve the explicit flag
    # from a sports tile when a provider is temporarily refreshing its guide.
    is_sports_request = bool(data.get('sports_event', False))
    requested_provider = str(data.get('stream_provider', '') or '').strip().lower()
    if requested_provider not in ('primestreams', 'eaglecast'):
        requested_provider = None

    # The requested guide channel may be supplied by either provider.
    _requested_url, requested_error, _requested_debug = _resolve_recording_source(
        channel_id, start_ts, stop_ts, preferred_provider=requested_provider)
    has_stream = not requested_error

    # If no stream on this guide row, find the nearest upcoming airing supplied
    # by either provider.  The guide itself stays unchanged.
    if not has_stream:
        ps_channel_id = None
        ps_channel_name = None
        ps_start_ts = None
        ps_stop_ts = None
        try:
            recordable_ids = get_recordable_channel_ids(guide_db, movies_db)
            if recordable_ids:
                now_str = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
                gconn = sqlite3.connect(guide_db)
                gconn.row_factory = sqlite3.Row
                rows = _query_in_chunks(
                    gconn,
                    '''SELECT channel_id, channel_name, start_utc, end_utc FROM guide
                       WHERE lower(title)=lower(?) AND start_utc > ?
                       AND channel_id IN''',
                    recordable_ids,
                    extra_params=[title, now_str]
                )
                airing = rows[0] if rows else None
                gconn.close()
                if airing:
                    su = datetime.strptime(airing['start_utc'], '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
                    eu = datetime.strptime(airing['end_utc'],   '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
                    ps_channel_id   = airing['channel_id']
                    ps_channel_name = airing['channel_name']
                    ps_start_ts     = su.timestamp()
                    ps_stop_ts      = eu.timestamp()
        except Exception as e:
            print(f'[record] provider fallback error: {e}')

        if ps_channel_id:
            channel_id   = ps_channel_id
            channel_name = ps_channel_name
            start_ts     = ps_start_ts
            stop_ts      = ps_stop_ts
            print(f'[record] Remapped "{title}" → available channel {channel_id} at {start_ts}')
        else:
            return jsonify({'ok': False,
                            'error': f'"{title}" is not airing on any mapped provider channel soon',
                            'detail': str(requested_error or '')}), 200
    else:
        # Resolve the label for this exact airing.  A bare ``LIMIT 1`` by
        # channel id can pick a stale/unrelated guide row (for example,
        # PARSHOH instead of Paramount+ with Showtime) when providers reuse
        # an id across guide imports.
        channel_name = str(data.get('channel_name', '') or channel_id)
        try:
            start_utc = datetime.fromtimestamp(start_ts, timezone.utc)
            lower = (start_utc - timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
            upper = (start_utc + timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
            gconn = sqlite3.connect(guide_db)
            row = gconn.execute('''SELECT channel_name FROM guide
                                   WHERE channel_id=? AND lower(title)=lower(?)
                                     AND start_utc BETWEEN ? AND ?
                                   ORDER BY start_utc LIMIT 1''',
                                (channel_id, title, lower, upper)).fetchone()
            if row:
                channel_name = row[0]
            gconn.close()
        except Exception:
            pass

    # Enforce the same language rule used by the guide, detail modal, retries,
    # and series scheduling.  The browser never gets to override it.
    if _is_foreign_recording_feed(channel_name):
        return jsonify({'ok': False,
                        'error': f'{channel_name} is excluded because it is a non-English feed.'}), 400

    # Determine whether this will be filed as a movie or series.  Commercial
    # status is metadata, not a reason to deny a recording from a mapped,
    # verified channel: Flix and The Movie Channel remain legitimate sources.
    is_series_request = bool(data.get('is_series', False) or season_num is not None
                             or episode_num is not None)
    if not is_series_request:
        try:
            start_utc = datetime.fromtimestamp(start_ts, timezone.utc)
            lower = (start_utc - timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
            upper = (start_utc + timedelta(minutes=5)).strftime('%Y%m%d%H%M%S')
            gconn = sqlite3.connect(guide_db)
            guide_row = gconn.execute('''SELECT prog_type, season_num, episode_num
                                         FROM guide
                                         WHERE channel_id=? AND lower(title)=lower(?)
                                           AND start_utc BETWEEN ? AND ?
                                         ORDER BY start_utc LIMIT 1''',
                                      (channel_id, title, lower, upper)).fetchone()
            gconn.close()
            is_series_request = bool(guide_row and (
                guide_row[0] in ('EP', 'SH') or guide_row[1] is not None or guide_row[2] is not None
            ))
        except Exception:
            is_series_request = False

    # Protect a live sporting event from being cut off at the guide's nominal
    # finish.  Keep the cushion in ``stop_ts`` so an Eaglecast/PrimeStreams
    # source conflict is detected while the programme is still being queued.
    # (The usual 45-second end cushion is still added by the recorder itself.)
    is_sports_request = is_sports_request or _is_sports_guide_airing(
        channel_id, start_ts, title, guide_db
    )
    # The film's year: the one the caller chose, checked against the guide's own year for
    # this airing.  Two films can share a title, so a mismatch is refused, not guessed at.
    requested_year = _clean_year(data.get('year'))
    guide_year = _guide_year_for_airing(guide_db, channel_id, title, start_ts)
    # Sources often differ by a year for one film (a festival year and a release year), so a
    # difference of one year is the same film; the guide's year for this airing is the one used.
    if requested_year and guide_year and abs(int(requested_year) - int(guide_year)) > 1:
        return jsonify({
            'ok': False, 'year_mismatch': True, 'guide_year': guide_year,
            'error': (f'This airing of "{title}" is the {guide_year} film, not the {requested_year} one. '
                      'It was not scheduled.')}), 409
    # A film can be recorded privately (straight into the private folder, never into Plex):
    # because this recording was asked to be, or because the Wanted film is marked private.
    # Only films: TV episodes always go to the TV library.
    # No year from the caller or the guide (a provider channel with no Schedules Direct
    # listing): look the film up by title, but only if that gives one certain answer.
    lookup_year = ''
    if (not requested_year and not guide_year and not is_series_request and not is_sports_request
            and (stop_ts - start_ts) >= 60 * 60):
        lookup_year = _film_year_by_title(title, (stop_ts - start_ts) / 60)
    film_year = guide_year or requested_year or lookup_year
    wants_private = bool(data.get('private')) or (bool(film_year) and _is_private_title(title, film_year))
    guide_stop_ts = stop_ts
    overtime_cushion_seconds = SPORTS_OVERTIME_CUSHION_SECONDS if is_sports_request else 0
    if overtime_cushion_seconds:
        stop_ts += overtime_cushion_seconds

    # Dedup: reject if same channel+start_ts already queued/scheduled/recording
    with _rec_lock:
        if _find_duplicate_recording(_recs.items(), title, start_ts, channel_id):
            return jsonify({'ok': True, 'id': 'dup', 'dup': True})

    # A Record pressed in the browser asks first when the channel has a poor recent record, and shows
    # the stats and any better-channel airings, so the owner can wait for one.  Unattended scheduling
    # does not send ``ask_channel`` and is never held up here.
    if data.get('ask_channel') and not data.get('confirm_channel'):
        warning = _channel_history_warning(channel_id)
        if warning:
            return jsonify({
                'ok': False, 'channel_warning': True, 'channel': channel_name, 'title': title,
                'stats': warning, 'error': f'{channel_name} has a poor recent recording record.',
                'alternatives': _better_channel_airings(title, film_year, channel_id),
                # "Wait for a better channel" puts a film on Wanted, which then records from a good one.
                'year': film_year or '',
                'wanted_title': re.sub(r'\s*\(\d{4}\)\s*$', '', title).strip(),
                'can_wait_in_wanted': bool(film_year) and not is_series_request,
            }), 409

    # Refuse a recording when every recorder slot is already taken for that time.
    try:
        slot_limit = int(cfg2.get('max_concurrent_recordings') or DEFAULT_MAX_CONCURRENT_RECORDINGS)
    except (TypeError, ValueError):
        slot_limit = DEFAULT_MAX_CONCURRENT_RECORDINGS
    with _rec_lock:
        full_with = _recording_slot_conflicts(list(_recs.values()), start_ts, stop_ts, slot_limit)
        conflict_items = _slot_conflict_items(_recs.items(), full_with)
    if full_with:
        return jsonify({
            'ok': False, 'slot_full': True, 'max': slot_limit,
            'error': f'All {slot_limit} recording slots are already in use at that time.',
            'conflicts': sorted({str(r.get('title', '')) for r in full_with}),
            'conflict_items': conflict_items,
        }), 409

    rec = {
        'title':      title,
        'channel_id': channel_id,
        'channel':    channel_name,
        'start_ts':   start_ts,
        'stop_ts':    stop_ts,
        'guide_stop_ts': guide_stop_ts,
        'overtime_cushion_seconds': overtime_cushion_seconds,
        'status':     'queued',
        'progress':   0,
        'log':        [],
        'pid':        None,
        'file':       None,
        'backend':    _recording_backend(),
        'stream_id':  '',
        'stream_provider': 'primestreams',
        'stream_extension': 'ts',
        'episode_title': episode_title,
        'season_num': season_num,
        'episode_num': episode_num,
        'is_series': is_series_request,
        'auto_upgrade': bool(data.get('auto_upgrade', False)),
        'year': film_year or (_wanted_series_year(title) if is_series_request else ''),
        'private': bool(wants_private and not is_series_request),
    }
    _url, stream_error, stream_debug = _resolve_recording_source(
        channel_id, start_ts, stop_ts, preferred_provider=requested_provider)
    if stream_error:
        return jsonify({'ok': False, 'error': stream_error}), 400
    rec['stream_id'] = str(stream_debug.get('stream_id') or '')
    rec['stream_provider'] = str(stream_debug.get('provider') or 'primestreams')
    rec['stream_extension'] = str(stream_debug.get('stream_extension') or 'ts')
    # A different guide channel can resolve to a stream that is already scheduled.
    with _rec_lock:
        if _find_duplicate_recording(_recs.items(), title, start_ts, channel_id,
                                     rec['stream_provider'], rec['stream_id']):
            return jsonify({'ok': True, 'id': 'dup', 'dup': True})
    if not _db_upsert_rec(rec_id, rec):
        return jsonify({'ok': False, 'error': 'Could not save recording to guide database'}), 500
    with _rec_lock:
        _recs[rec_id] = rec
        _rec_cancel_events[rec_id] = threading.Event()
    stopped_capture = _filler_yield_for_booking(start_ts, rec['stream_provider'])      # a running 24/7 capture lets go now
    if origin != 'manual':
        print(f'[{origin}] booked "{title}" on {channel_name} for {_local_dt(start_ts).strftime("%a %-I:%M %p")}', flush=True)
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        conn.execute('UPDATE recordings SET origin=? WHERE rec_id=?', (origin, rec_id))
        conn.commit()
        conn.close()
    except sqlite3.Error:
        pass
    if rec['backend'] == 'local':
        t = threading.Thread(target=_run_recording, args=(rec_id,), daemon=True)
        t.start()
    return jsonify({'ok': True, 'id': rec_id, 'channel': channel_name, 'start_ts': start_ts,
                    'source': rec['stream_provider'],
                    'stopped_capture': bool(stopped_capture),
                    'overtime_cushion_minutes': overtime_cushion_seconds // 60,
                    'fallback_reason': stream_debug.get('fallback_reason', '')})

_RECORDING_NOW_STATES = {'recording', 'preflight'}
_RECORDING_FINISHING_STATES = {'converting', 'awaiting_transfer', 'transferring', 'copying'}
_RECORDING_UPCOMING_STATES = {'queued', 'scheduled', 'agent_claimed', 'waiting'}
_RECORDING_FINISHED_STATES = {'done', 'done_ts', 'failed', 'error', 'skipped_existing_better',
                              'skipped_too_short', 'cancelled'}

def _group_recordings(rows, now, upcoming_limit=20, recent_limit=8):
    """Sort recording rows into what is recording now, finishing, coming up and recent.

    A row stuck in "recording" long after it should have ended is not shown as running.
    """
    def item(row):
        return {'id': row['rec_id'], 'title': row['title'], 'channel': row['channel'] or '',
                'provider': row['stream_provider'] or 'primestreams',
                'start_ts': row['start_ts'], 'stop_ts': row['stop_ts'],
                'status': _rec_status_base(row['status']),
                'note': row['failure_reason'] or ''}
    recording, finishing, upcoming, recent = [], [], [], []
    for row in rows:
        entry = item(row)
        state = entry['status']
        stop = float(row['stop_ts'] or 0)
        if state in _RECORDING_NOW_STATES and stop > now - 3 * 3600:
            recording.append(entry)
        elif state in _RECORDING_FINISHING_STATES and stop > now - 6 * 3600:
            finishing.append(entry)
        elif state in _RECORDING_UPCOMING_STATES and stop > now:
            upcoming.append(entry)
        elif state in _RECORDING_FINISHED_STATES and now - 12 * 3600 <= stop <= now + 60:
            recent.append(entry)
    recording.sort(key=lambda e: e['start_ts'])
    finishing.sort(key=lambda e: e['stop_ts'])
    upcoming.sort(key=lambda e: e['start_ts'])
    recent.sort(key=lambda e: e['stop_ts'], reverse=True)
    return {'now': now, 'recording': recording, 'finishing': finishing,
            'upcoming': upcoming[:upcoming_limit], 'upcoming_total': len(upcoming),
            'recent': recent[:recent_limit]}

@app.route('/epg-web/api/recording-plan')
def api_recording_plan():
    """One day of recordings, for the planner grid: ?date=YYYY-MM-DD (default today, in the dashboard's time zone)."""
    cfg = load_config()
    zone = ZoneInfo(cfg.get('timezone', 'America/New_York'))
    text = str(request.args.get('date', '') or '').strip()
    try:
        day = datetime.strptime(text, '%Y-%m-%d').date() if text else datetime.now(zone).date()
    except ValueError:
        return jsonify({'ok': False, 'error': 'date must be YYYY-MM-DD'}), 400
    day_start = datetime(day.year, day.month, day.day, tzinfo=zone).timestamp()
    nxt = day + timedelta(days=1)
    day_end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=zone).timestamp()
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT rec_id,title,channel,start_ts,stop_ts,status,stream_provider,season_num,episode_num,is_series,"
            "failure_reason FROM recordings WHERE stop_ts>? AND start_ts<? AND status!='cancelled' "
            "ORDER BY start_ts", (day_start, day_end)).fetchall()
        conn.close()
    except sqlite3.Error as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 503
    live = ('queued', 'scheduled', 'agent_claimed', 'preflight', 'waiting', 'recording')
    planned = live + ('converting', 'awaiting_transfer', 'transferring')
    show_all = request.args.get('all') == '1'
    items = []
    for row in rows:
        r = dict(row)
        status = _rec_status_base(r['status'])
        if status in ('queued', 'scheduled') and float(r['stop_ts'] or 0) <= time.time():
            status = 'missed'       # its time came and went without it being recorded
        if not show_all and status not in planned:
            continue            # the planner shows what is planned; finished, failed and missed ones only on request
        items.append({'id': r['rec_id'], 'title': r['title'], 'channel': r['channel'],
                      'start_ts': r['start_ts'], 'stop_ts': r['stop_ts'], 'status': status,
                      'provider': r['stream_provider'] or 'primestreams', 'film': _is_film_booking(r),
                      'reason': r['failure_reason'] or ''})
    capacity = {'eaglecast': 1, 'primestreams': _primestreams_max_connections()}
    for item in items:
        item['conflict'] = False
        if item['status'] in live:
            overlapping = [o for o in items if o['status'] in live and o['provider'] == item['provider']
                           and o['start_ts'] < item['stop_ts'] and o['stop_ts'] > item['start_ts']]
            item['conflict'] = len(overlapping) > capacity.get(item['provider'], 1)
    return jsonify({'ok': True, 'date': day.isoformat(), 'day_start': day_start, 'day_end': day_end,
                    'capacity': capacity, 'items': items})


def _plan_booking(rec_id):
    """One recording row as a dict, or None."""
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT rec_id,title,channel,channel_id,start_ts,stop_ts,status,stream_provider,'
                           'season_num,episode_num FROM recordings WHERE rec_id=?', (rec_id,)).fetchone()
        conn.close()
        return dict(row) if row else None
    except sqlite3.Error:
        return None


@app.route('/epg-web/api/recording-plan/switch-source', methods=['POST'])
def api_plan_switch_source():
    """Move one queued booking to the other streaming connection, if it carries the channel and is free then."""
    body = request.json or {}
    rec_id, provider = str(body.get('id', '')), str(body.get('provider', ''))
    if provider not in SLOT_PROVIDERS:
        return jsonify({'ok': False, 'error': 'provider must be eaglecast or primestreams'}), 400
    row = _plan_booking(rec_id)
    if not row:
        return jsonify({'ok': False, 'error': 'That recording no longer exists.'}), 404
    if row['status'] not in ('queued', 'scheduled'):
        return jsonify({'ok': False, 'error': 'Only a queued recording can change source.'}), 409
    if float(row['start_ts']) <= time.time() + AUTO_WANTED_REPLACE_MIN_LEAD_SECONDS:
        return jsonify({'ok': False, 'error': 'It starts too soon to change.'}), 409
    name = 'Eaglecast' if provider == 'eaglecast' else 'PrimeStreams'
    if provider == 'eaglecast' and not _eaglecast_enabled():
        return jsonify({'ok': False, 'error': 'Eaglecast is switched off or has run out.'}), 409
    if provider == 'primestreams' and not _primestreams_enabled():
        return jsonify({'ok': False, 'error': 'PrimeStreams is switched off.'}), 409
    source = _slot_source(provider, row['channel_id'], row['stop_ts'], _eaglecast_expiry()[0])
    if not source or not source[0]:
        return jsonify({'ok': False, 'error': f'{name} does not carry this channel.'}), 409
    clash = (_eaglecast_overlap(row['start_ts'], row['stop_ts'], rec_id) if provider == 'eaglecast'
             else _primestreams_conflict(row['start_ts'], row['stop_ts'], rec_id))
    if clash:
        return jsonify({'ok': False, 'error': f'{name} is already booked for "{clash[0]}" at that time.'}), 409
    conn = sqlite3.connect(_guide_db_path(), timeout=10)
    conn.execute("UPDATE recordings SET stream_provider=?, stream_id=?, stream_extension=? WHERE rec_id=? "
                 "AND status IN ('queued','scheduled')", (provider, source[0], source[1], rec_id))
    conn.commit()
    conn.close()
    with _rec_lock:
        rec = _recs.get(rec_id)
        if rec:
            rec.update({'stream_provider': provider, 'stream_id': source[0], 'stream_extension': source[1]})
    return jsonify({'ok': True, 'provider': provider})


@app.route('/epg-web/api/recording-plan/cancel-copies', methods=['POST'])
def api_plan_cancel_copies():
    """The OTHER queued bookings of the same title (and episode): listed, or with {"apply": true} cancelled."""
    body = request.json or {}
    row = _plan_booking(str(body.get('id', '')))
    if not row:
        return jsonify({'ok': False, 'error': 'That recording no longer exists.'}), 404
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.row_factory = sqlite3.Row
        copies = [dict(r) for r in conn.execute(
            "SELECT rec_id,title,channel,start_ts FROM recordings WHERE title=? AND rec_id!=? "
            "AND status IN ('queued','scheduled') AND stop_ts>? AND COALESCE(season_num,'')=COALESCE(?,'') "
            "AND COALESCE(episode_num,'')=COALESCE(?,'') ORDER BY start_ts",
            (row['title'], row['rec_id'], time.time(), row['season_num'], row['episode_num'])).fetchall()]
        conn.close()
    except sqlite3.Error as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 503
    cancelled = 0
    if body.get('apply') is True:
        for copy in copies:
            with app.test_request_context('/epg-web/api/record/cancel', method='POST', json={'id': copy['rec_id']}):
                response = api_rec_cancel()
            status = response[1] if isinstance(response, tuple) else 200
            cancelled += 1 if status == 200 else 0
    return jsonify({'ok': True, 'applied': body.get('apply') is True, 'cancelled': cancelled,
                    'copies': [{'id': c['rec_id'], 'channel': c['channel'], 'start_ts': c['start_ts']} for c in copies]})


@app.route('/epg-web/api/recordings/overview')
def api_recordings_overview():
    """Everything the Recordings window needs in one call."""
    now = time.time()
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            'SELECT rec_id, title, channel, stream_provider, start_ts, stop_ts, status, failure_reason '
            'FROM recordings WHERE stop_ts > ?', (now - 12 * 3600,)).fetchall()
        conn.close()
    except sqlite3.Error as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 503
    data = _group_recordings(rows, now)
    data['ok'] = True
    seen = dict(_agent_seen)
    data['agent'] = ({'id': seen['id'], 'version': seen['version'],
                      'seconds_ago': max(0.0, now - seen['at'])} if seen['at'] else None)
    return jsonify(data)

@app.route('/epg-web/api/recordings/mark-finished', methods=['POST'])
def api_recordings_mark_finished():
    """Mark a failed recording as done, for when the file turned out to be fine."""
    rec_id = str((request.json or {}).get('id', '')).strip()
    if not rec_id:
        return jsonify({'ok': False, 'error': 'No recording id'}), 400
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=30)
        conn.execute('PRAGMA busy_timeout=30000')
        row = conn.execute('SELECT status FROM recordings WHERE rec_id=?', (rec_id,)).fetchone()
        if not row:
            conn.close()
            return jsonify({'ok': False, 'error': 'Recording not found'}), 404
        status = _rec_status_base(row[0])
        if status not in ('failed', 'error'):
            conn.close()
            return jsonify({'ok': False, 'error': f'Only failed recordings can be marked finished (this one is {status})'}), 409
        conn.execute("UPDATE recordings SET status='done', failure_reason='Marked finished by hand' WHERE rec_id=?",
                     (rec_id,))
        conn.commit()
        conn.close()
    except sqlite3.Error as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 503
    with _rec_lock:
        r = _recs.get(rec_id)
        if r and _rec_status_base(r.get('status')) in ('failed', 'error'):
            r['status'] = 'done'
            r.setdefault('log', []).append('Marked finished by hand')
    return jsonify({'ok': True})

@app.route('/epg-web/api/record/status')
def api_rec_status():
    with _rec_lock:
        return jsonify({'recordings': dict(_recs)})

@app.route('/epg-web/api/recordings/files')
def api_recordings_files():
    cfg = load_config()
    rec_dir = cfg.get('rec_path', os.path.expanduser('~/Movies/Recordings'))
    files = []
    if os.path.isdir(rec_dir):
        for fn in sorted(os.listdir(rec_dir)):
            fp = os.path.join(rec_dir, fn)
            if os.path.isfile(fp):
                stat = os.stat(fp)
                files.append({
                    'name':     fn,
                    'size':     stat.st_size,
                    'mtime':    stat.st_mtime,
                    'mtime_fmt': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M'),
                })
    files.sort(key=lambda x: x['mtime'], reverse=True)
    total = sum(f['size'] for f in files)
    return jsonify({'ok': True, 'dir': rec_dir, 'files': files, 'total': total})

@app.route('/epg-web/api/recordings/delete', methods=['POST'])
def api_recordings_delete():
    cfg = load_config()
    rec_dir = cfg.get('rec_path', os.path.expanduser('~/Movies/Recordings'))
    names = (request.json or {}).get('files', [])
    deleted = []
    errors  = []
    db_path = cfg.get('db_path', os.path.expanduser('~/Movies/guide.db'))
    for fn in names:
        # Safety: no path traversal
        fn = os.path.basename(fn)
        fp = os.path.join(rec_dir, fn)
        if os.path.isfile(fp):
            try:
                os.remove(fp)
                deleted.append(fn)
                # Also remove DB record matching this file path
                try:
                    import sqlite3 as _sq3
                    with _sq3.connect(db_path) as _db:
                        _db.execute("DELETE FROM recordings WHERE file LIKE ?", (f'%{fn}',))
                        _db.commit()
                except Exception:
                    pass  # DB cleanup is best-effort
            except Exception as e:
                errors.append(f'{fn}: {e}')
        else:
            errors.append(f'{fn}: not found')
    return jsonify({'ok': not errors, 'deleted': deleted, 'errors': errors})

@app.route('/epg-web/api/recordings/expired')
def api_recordings_expired():
    import time
    cfg = load_config()
    rec_dir = cfg.get('rec_path', os.path.expanduser('~/Movies/Recordings'))
    days = int(request.args.get('days', 14))
    cutoff = time.time() - days * 86400
    files = []
    if os.path.isdir(rec_dir):
        for fn in sorted(os.listdir(rec_dir)):
            fp = os.path.join(rec_dir, fn)
            if os.path.isfile(fp):
                stat = os.stat(fp)
                if stat.st_mtime < cutoff:
                    files.append({
                        'name':      fn,
                        'size':      stat.st_size,
                        'mtime':     stat.st_mtime,
                        'mtime_fmt': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M'),
                    })
    files.sort(key=lambda x: x['mtime'])
    total = sum(f['size'] for f in files)
    return jsonify({'ok': True, 'dir': rec_dir, 'days': days, 'files': files, 'total': total})

@app.route('/epg-web/api/record/cancel', methods=['POST'])
def api_rec_cancel():
    rec_id = (request.json or {}).get('id','')
    pid = None
    file_path = ''
    with _rec_lock:
        r = _recs.get(rec_id)
        if not r:
            # Not held in memory (an old or already-passed booking): cancel it straight in the database.
            row = _plan_booking(rec_id)
            if not row:
                return jsonify({'ok': False, 'error': 'Recording not found'}), 404
            status = _rec_status_base(row['status'])
            if status not in ('queued', 'scheduled', 'agent_claimed', 'preflight', 'waiting'):
                return jsonify({'ok': False, 'error': f'Recording cannot be cancelled while {status}'}), 409
            _db_update_rec_status(rec_id, 'cancelled', 'Cancelled by user')
            return jsonify({'ok': True, 'cancelled': True, 'id': rec_id})
        status = _rec_status_base(r.get('status'))
        if status not in ('queued', 'scheduled', 'agent_claimed', 'preflight',
                          'waiting', 'recording', 'awaiting_transfer', 'transferring'):
            return jsonify({'ok': False, 'error': f'Recording cannot be cancelled while {status}'}), 409
        cancel_event = _rec_cancel_events.setdefault(rec_id, threading.Event())
        cancel_event.set()
        pid = r.get('pid')
        file_path = r.get('file') or ''
        r['status'] = 'cancelled'
        r.setdefault('log', []).append('Cancelled by user')

    if pid:
        try:
            import signal
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception as e:
            return jsonify({'ok': False, 'error': f'Could not stop FFmpeg: {e}'}), 500

    _db_update_rec_status(rec_id, 'cancelled', 'Cancelled by user', file=file_path)
    return jsonify({'ok': True, 'cancelled': True, 'id': rec_id})

# ── Recording Agent API ──────────────────────────────────────────────────────

_AGENT_ACTIVE_STATES = {
    'agent_claimed', 'preflight', 'waiting', 'recording', 'converting',
    'awaiting_transfer', 'transferring'
}
_AGENT_TERMINAL_STATES = {
    'done', 'done_ts', 'cancelled', 'failed', 'error',
    'skipped_existing_better', 'skipped_too_short'
}

def _agent_authorized():
    cfg = load_config()
    expected = os.environ.get('EPG_AGENT_TOKEN') or cfg.get('recording_agent_token', '')
    supplied = request.headers.get('Authorization', '')
    if supplied.lower().startswith('bearer '):
        supplied = supplied[7:].strip()
    else:
        supplied = request.headers.get('X-EPG-Agent-Token', '')
    return bool(expected and supplied and hmac.compare_digest(str(expected), str(supplied)))

def _agent_auth_failure():
    return jsonify({'ok': False, 'error': 'Unauthorized recording agent'}), 401

def _clean_year(value):
    """A four-digit year (1900-2099) from user or database text, or '' if there is none.

    A film's year tells a remake from the original (two "Employee of the Month"
    films), so it travels with the recording to the recorder.
    """
    match = re.search(r'\b(19\d{2}|20\d{2})\b', str(value or ''))
    return match.group(1) if match else ''

def _agent_job_dict(row):
    return {
        'id': row['rec_id'], 'title': row['title'], 'channel': row['channel'],
        'channel_id': row['channel_id'], 'stream_id': row['stream_id'] or '',
        'stream_provider': row['stream_provider'] or 'primestreams',
        'stream_extension': row['stream_extension'] or 'ts',
        'start_ts': row['start_ts'], 'stop_ts': row['stop_ts'],
        'status': row['status'], 'agent_id': row['agent_id'],
        'lease_until': row['lease_until'],
        'episode_title': row['episode_title'] or '',
        'season_num': row['season_num'], 'episode_num': row['episode_num'],
        'is_series': bool(row['is_series']),
        'auto_upgrade': bool(row['auto_upgrade']),
        'year': _clean_year(row['year']),
        'private': bool(row['private']),
    }

@app.route('/epg-web/api/agent/health')
def api_agent_health():
    if not _agent_authorized():
        return _agent_auth_failure()
    return jsonify({'ok': True, 'server_time': time.time(),
                    'recording_backend': _recording_backend()})

# The recorder's last check-in (claim or heartbeat), so the dashboard can show which recorder
# version is running and whether it is connected.  Kept in memory: empty until the first
# check-in after the server starts, which is within seconds.
_agent_seen = {'id': '', 'version': '', 'at': 0.0, 'paused': '', 'disks': [], 'disks_at': 0.0}


def _clean_recorder_disks(value):
    """The disks a recorder reports as ``[{'label', 'total', 'free'}]`` (sizes in bytes), or None when it sent none."""
    if not isinstance(value, list):
        return None
    out = []
    for item in value[:4]:
        try:
            total, free = int(item['total']), int(item['free'])
            label = str(item['label']).strip()[:80]
        except (KeyError, TypeError, ValueError):
            continue
        if label and total > 0 and 0 <= free <= total:
            out.append({'label': label, 'total': total, 'free': free})
    return out

def _note_agent_seen(data):
    _agent_seen.update({'id': str(data.get('agent_id', '')).strip()[:100],
                        'version': str(data.get('agent_version', '')).strip()[:40],
                        'at': time.time(),
                        'paused': str(data.get('paused') or '')[:200]})      # why the recorder takes no job, or ''
    disks = _clean_recorder_disks(data.get('disks'))
    if disks is not None:
        _agent_seen.update({'disks': disks, 'disks_at': time.time()})

RECORDER_STALE_SECONDS = 120          # the recorder checks in about every 10 s; this long without a word is not connected
RECORDER_GRACE_SECONDS = 120          # after the dashboard itself starts, the recorder gets this long to check in
_dashboard_started_at = time.time()


def _recorder_status(now, seen, started_at, waiting):
    """Whether the recorder is connected, for the warning bar.

    ``seen`` is ``_agent_seen`` (its last check-in), ``started_at`` when this dashboard started and ``waiting`` how many
    queued bookings fall in the next 12 hours.  Not connected: no check-in for ``RECORDER_STALE_SECONDS`` (or none at all,
    once the dashboard has been up for ``RECORDER_GRACE_SECONDS``).  ``severity`` is red when bookings are waiting for it.
    """
    at = float(seen.get('at') or 0)
    if not at:
        if now - started_at < RECORDER_GRACE_SECONDS:
            return {'connected': True, 'starting': True, 'seconds_ago': None, 'version': '', 'waiting': waiting,
                    'severity': ''}
        return {'connected': False, 'starting': False, 'seconds_ago': None, 'version': '', 'waiting': waiting,
                'severity': 'red' if waiting else 'amber'}
    ago = max(0.0, now - at)
    connected = ago <= RECORDER_STALE_SECONDS
    paused = str(seen.get('paused') or '') if connected else ''
    return {'connected': connected, 'starting': False, 'seconds_ago': int(ago), 'version': seen.get('version', ''),
            'waiting': waiting, 'paused': paused,
            'severity': ('red' if waiting else 'amber') if (paused or not connected) else ''}


@app.route('/epg-web/api/recorder-status')
def api_recorder_status():
    """Is the Mac mini's recorder checking in?  Feeds the red warning bar at the top of the page."""
    now = time.time()
    waiting = 0
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=2)
        conn.execute('PRAGMA busy_timeout=2000')
        waiting = conn.execute("SELECT COUNT(*) FROM recordings WHERE status IN ('queued','scheduled') "
                               "AND start_ts>? AND start_ts<?", (now - 3600, now + 12 * 3600)).fetchone()[0]
        conn.close()
    except sqlite3.Error:
        pass
    return jsonify(_recorder_status(now, dict(_agent_seen), _dashboard_started_at, waiting))


@app.route('/epg-web/api/agent/jobs/claim', methods=['POST'])
def api_agent_claim():
    if not _agent_authorized():
        return _agent_auth_failure()
    data = request.json or {}
    agent_id = str(data.get('agent_id', '')).strip()[:100]
    if not agent_id:
        return jsonify({'ok': False, 'error': 'agent_id is required'}), 400
    _note_agent_seen(data)
    if data.get('paused'):
        return jsonify({'ok': True, 'job': None, 'paused': True})      # a check-in only: it takes no job and says why
    lease_seconds = max(30, min(int(data.get('lease_seconds', 90)), 300))
    claim_ahead = max(30, min(int(data.get('claim_ahead_seconds', 300)), 1800))
    now = time.time()
    # While PrimeStreams is switched off its bookings are left queued: the recorder is never handed one.
    skip_primestreams = "AND COALESCE(candidate.stream_provider,'primestreams') = 'eaglecast'" \
        if not _primestreams_enabled() else ''
    if _primestreams_max_connections() <= 1:
        # One PrimeStreams stream at a time: a PrimeStreams booking is not handed out while another is under way.
        skip_primestreams += """ AND (COALESCE(candidate.stream_provider,'primestreams') != 'primestreams'
                OR NOT EXISTS (SELECT 1 FROM recordings AS busy
                               WHERE busy.rec_id != candidate.rec_id
                                 AND COALESCE(busy.stream_provider,'primestreams')='primestreams'
                                 AND busy.status IN ('agent_claimed','preflight','waiting','recording')
                                 AND busy.start_ts < candidate.stop_ts AND busy.stop_ts > candidate.start_ts))"""
    conn = sqlite3.connect(_guide_db_path(), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA busy_timeout=30000')
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('''UPDATE recordings
                        SET status='queued', agent_id=NULL, lease_until=NULL,
                            failure_reason='Agent lease expired; job requeued'
                        WHERE COALESCE(backend,'local')='agent'
                        AND status IN ('agent_claimed','preflight','waiting')
                        AND lease_until IS NOT NULL AND lease_until < ?''', (now,))
        conn.execute('''UPDATE recordings
                        SET status='failed', lease_until=NULL,
                            failure_reason='Recording agent heartbeat expired'
                        WHERE COALESCE(backend,'local')='agent'
                        AND status IN ('recording','converting','awaiting_transfer','transferring')
                        AND lease_until IS NOT NULL AND lease_until < ?''', (now,))
        row = conn.execute('''SELECT * FROM recordings AS candidate
                              WHERE COALESCE(candidate.backend,'local')='agent'
                              AND candidate.status IN ('queued','scheduled')
                              AND candidate.stop_ts > ? AND candidate.start_ts <= ?
                              ''' + skip_primestreams + '''
                              AND (COALESCE(candidate.stream_provider,'primestreams') != 'eaglecast'
                                   OR NOT EXISTS (
                                      SELECT 1 FROM recordings AS other
                                      WHERE other.rec_id != candidate.rec_id
                                        AND COALESCE(other.stream_provider,'primestreams')='eaglecast'
                                        AND other.status IN ('queued','scheduled','agent_claimed','preflight','waiting','recording','converting','awaiting_transfer','transferring')
                                        AND other.start_ts < candidate.stop_ts
                                        AND other.stop_ts > candidate.start_ts
                                   ))
                              ORDER BY candidate.start_ts LIMIT 1''',
                           (now + 30, now + claim_ahead)).fetchone()
        if row:
            lease_until = now + lease_seconds
            conn.execute('''UPDATE recordings
                            SET status='agent_claimed', agent_id=?, lease_until=?,
                                heartbeat_at=?, updated_at=? WHERE rec_id=?''',
                         (agent_id, lease_until, now, datetime.now(timezone.utc).isoformat(),
                          row['rec_id']))
            row = conn.execute('SELECT * FROM recordings WHERE rec_id=?',
                               (row['rec_id'],)).fetchone()
        conn.execute('COMMIT')
    except Exception:
        try:
            conn.execute('ROLLBACK')
        except Exception:
            pass
        raise
    finally:
        conn.close()
    if not row:
        return jsonify({'ok': True, 'job': None, 'server_time': now})
    job = _agent_job_dict(row)
    with _rec_lock:
        rec = _recs.setdefault(row['rec_id'], {})
        rec.update({'title': row['title'], 'channel': row['channel'],
                    'channel_id': row['channel_id'], 'stream_id': row['stream_id'] or '',
                    'stream_provider': row['stream_provider'] or 'primestreams',
                    'stream_extension': row['stream_extension'] or 'ts',
                    'start_ts': row['start_ts'], 'stop_ts': row['stop_ts'],
                    'status': 'agent_claimed', 'backend': 'agent', 'pid': None,
                    'file': row['file'] or None, 'progress': 0, 'log': [],
                    'auto_upgrade': bool(row['auto_upgrade'])})
    return jsonify({'ok': True, 'job': job, 'server_time': now})

def _clean_stream_info(value):
    """The recorder's description of the incoming stream, with only the expected fields kept."""
    if not isinstance(value, dict):
        return {}
    clean = {}
    for key in ('width', 'height', 'audio_channels', 'total_bitrate'):
        try:
            number = int(value.get(key) or 0)
        except (TypeError, ValueError):
            number = 0
        if number > 0:
            clean[key] = number
    try:
        fps = round(float(value.get('fps') or 0), 3)
    except (TypeError, ValueError):
        fps = 0.0
    if fps > 0:
        clean['fps'] = fps
    for key in ('video_codec', 'audio_codec'):
        text = re.sub(r'[^A-Za-z0-9_.-]', '', str(value.get(key) or ''))[:20]
        if text:
            clean[key] = text
    return clean

def _run_in_background(fn, *args):
    """Run ``fn`` on a background thread (tests replace this with a direct call)."""
    threading.Thread(target=fn, args=args, daemon=True, name='epg-after-failed-report').start()


def _after_failed_report(row, failure_reason, reason_text):
    """What follows a recording that failed: count a wrong programme against its stream, then look for another airing."""
    if 'wrong programme' in reason_text:
        try:                      # count it against the stream first, so the retry below skips a stream that is now blocked
            _note_wrong_programme(row, failure_reason)
        except Exception as _e:
            print(f'[stream-block] could not note the wrong programme: {_e}')
    try:
        expected = (row['stop_ts'] - row['start_ts']) if row['stop_ts'] and row['start_ts'] else 0
        candidate, detail = _best_incomplete_rerecord(row['title'], expected)
        if candidate:
            _queue_best_retry(row['title'], candidate, 'auto-retry after stream drop')
            print(f'[auto-retry] Queued re-record of {row["title"]!r} after stream drop')
        elif detail.get('already_queued'):
            print(f'[auto-retry] {row["title"]!r} already has a retry queued, skipping')
        else:
            if _watch_abandoned_transfer(row['title'], source='stream_drop_auto_retry', skip_series=True):
                print(f'[auto-retry] No future airing found for {row["title"]!r}, added to Wanted')
            else:
                print(f'[auto-retry] No future airing found for {row["title"]!r}; it is a series, so it is left to the series pass')
    except Exception as _e:
        print(f'[auto-retry] Error during auto-retry for {row["title"]!r}: {_e}')


_repeat_terminal_logged = set()      # (rec_id, status) already logged as a repeated terminal report


@app.route('/epg-web/api/agent/jobs/<rec_id>/heartbeat', methods=['POST'])
def api_agent_heartbeat(rec_id):
    if not _agent_authorized():
        return _agent_auth_failure()
    data = request.json or {}
    agent_id = str(data.get('agent_id', '')).strip()[:100]
    _note_agent_seen(data)
    status = str(data.get('status', 'agent_claimed')).strip().lower()
    if status not in _AGENT_ACTIVE_STATES | _AGENT_TERMINAL_STATES:
        return jsonify({'ok': False, 'error': f'Invalid agent status: {status}'}), 400
    lease_seconds = max(30, min(int(data.get('lease_seconds', 90)), 300))
    now = time.time()
    conn = sqlite3.connect(_guide_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=30000')
    row = conn.execute('SELECT * FROM recordings WHERE rec_id=?', (rec_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'error': 'Recording job not found'}), 404
    if row['status'] == 'cancelled':
        conn.close()
        return jsonify({'ok': True, 'cancel_requested': True, 'status': 'cancelled'})
    if row['agent_id'] and row['agent_id'] != agent_id:
        conn.close()
        return jsonify({'ok': False, 'error': 'Job is leased to another agent'}), 409
    terminal = status in _AGENT_TERMINAL_STATES
    result = data.get('result') if isinstance(data.get('result'), dict) else {}
    file_path = str(data.get('file', row['file'] or ''))
    failure_reason = str(data.get('message', ''))[:1000]
    quality_decision = str(data.get('quality_decision', ''))[:1000]
    # The same terminal report arriving again (a recorder that resends it) must not run the side effects twice:
    # a repeated "wrong programme" would count as a new strike and a repeated failure would re-run the retry search.
    repeat_report = bool(terminal and row['status'] == status)
    conn.execute('''UPDATE recordings SET status=?, agent_id=?, lease_until=?,
                    heartbeat_at=?, updated_at=?, file=?, failure_reason=?,
                    quality_decision=?, result_json=? WHERE rec_id=?''',
                 (status, agent_id, None if terminal else now + lease_seconds,
                  now, datetime.now(timezone.utc).isoformat(), file_path,
                  failure_reason, quality_decision, json.dumps(result), rec_id))
    conn.commit()
    conn.close()
    # Auto-retry: if a recording ended early due to stream drop, queue the best future airing
    reason_text = failure_reason.lower()
    if repeat_report and status == 'failed':
        key = (rec_id, status)
        if key not in _repeat_terminal_logged:
            _repeat_terminal_logged.add(key)
            print(f'[heartbeat] {row["title"]!r} ({rec_id}) was reported {status} again; the retry search and stream '
                  f'strikes are not repeated for it')
        terminal_effects = False
    else:
        terminal_effects = True
    if terminal_effects and terminal and status == 'failed' and ('ended early' in reason_text or 'wrong programme' in reason_text):
        # The strike count and the search for another airing can take longer than the recorder will wait for its answer
        # (it then thinks the dashboard is down and sends the same report again, for up to two hours), so they run in
        # the background and the recorder gets its answer at once.
        _run_in_background(_after_failed_report, dict(row), failure_reason, reason_text)
    stream_info = _clean_stream_info(data.get('stream_info'))
    with _rec_lock:
        rec = _recs.setdefault(rec_id, {})
        rec.update({'status': status, 'file': file_path or None,
                    'progress': data.get('progress', rec.get('progress', 0)),
                    'backend': 'agent'})
        if stream_info:
            rec['stream_info'] = stream_info
        if failure_reason:
            rec.setdefault('log', []).append(failure_reason)
    return jsonify({'ok': True, 'cancel_requested': False, 'status': status,
                    'lease_until': None if terminal else now + lease_seconds})

# ── HTML ──────────────────────────────────────────────────────────────────────

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>EPG Manager Web</title>
<style>
*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
     background:#0d0d0d;color:#e2e8f0;min-height:100vh;}

/* Header */
header{background:#111;border-bottom:1px solid #222;padding:10px 20px;
       display:flex;align-items:center;gap:10px;flex-wrap:wrap;}
.brand{font-size:16px;font-weight:700;color:#4f8ef7;}
.brand span{font-weight:400;color:#555;}
.badge-live{background:#1a3a1a;color:#4ade80;border:1px solid #2d5a2d;
            border-radius:20px;padding:3px 10px;font-size:12px;font-weight:600;}
#clock{font-size:13px;color:#64748b;font-variant-numeric:tabular-nums;}
.spacer{flex:1;}
.btn{display:inline-flex;align-items:center;gap:5px;padding:6px 14px;
     border-radius:6px;font-size:13px;font-weight:500;cursor:pointer;
     border:none;transition:all .15s;white-space:nowrap;}
.btn:disabled{opacity:.4;cursor:default;}
.btn-sm{padding:4px 10px;font-size:12px;}
.btn-primary{background:#3b5bdb;color:#fff;}
.btn-primary:hover:not(:disabled){background:#2f4ac5;}
.btn-ghost{background:#1e1e1e;color:#94a3b8;border:1px solid #2d2d2d;}
.btn-ghost:hover:not(:disabled){background:#2a2a2a;color:#e2e8f0;}
.btn-success{background:#166534;color:#4ade80;}
.btn-success:hover:not(:disabled){background:#15803d;}
.btn-danger{background:#7f1d1d;color:#fca5a5;}
.btn-danger:hover:not(:disabled){background:#991b1b;}
.btn-warn{background:#78350f;color:#fcd34d;}

/* Tabs */
nav{background:#111;border-bottom:1px solid #1e1e1e;padding:0 20px;
    display:flex;gap:2px;overflow-x:auto;}
.tab{padding:10px 16px;font-size:13px;cursor:pointer;color:#555;white-space:nowrap;
     border-bottom:2px solid transparent;transition:all .15s;user-select:none;}
.tab:hover{color:#94a3b8;}
.tab.active{color:#4f8ef7;border-bottom-color:#4f8ef7;}

.pane{display:none;padding:20px;}
.pane.active{display:block;}

/* Guide grid */
.guide-toolbar{display:flex;gap:8px;align-items:center;margin-bottom:12px;flex-wrap:wrap;}
.guide-toolbar input{background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;
  color:#e2e8f0;padding:6px 10px;font-size:13px;width:220px;}
.guide-toolbar input[type=checkbox]{width:auto;padding:0;margin:0;flex:none;}
.guide-wrap{overflow:auto;max-height:calc(100vh - 180px);border:1px solid #1e1e1e;
            border-radius:8px;}
.guide-grid{display:grid;min-width:max-content;}
.time-header{display:flex;position:sticky;top:0;z-index:10;background:#111;
             border-bottom:1px solid #222;}
.ch-name-hdr{width:160px;flex-shrink:0;padding:6px 10px;font-size:11px;
              color:#555;border-right:1px solid #222;background:#111;}
.time-slot{width:240px;flex-shrink:0;padding:6px 8px;font-size:11px;color:#555;
           border-right:1px solid #1a1a1a;text-align:center;}
.guide-row{display:flex;border-bottom:1px solid #1a1a1a;}
.guide-row:hover{background:#141414;}
.ch-name{width:160px;flex-shrink:0;padding:8px 10px;font-size:12px;font-weight:500;
          color:#94a3b8;border-right:1px solid #1e1e1e;position:sticky;left:0;
          background:#0d0d0d;z-index:5;white-space:nowrap;overflow:hidden;
          text-overflow:ellipsis;}
.ch-name-label{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:pointer;flex:1;}
.ch-name-label:hover{color:#60a5fa;text-decoration:underline;}
.ch-name.reliability-reliable .ch-name-label{color:#86efac;}
.ch-name.reliability-warning .ch-name-label{color:#fbbf24;}
.ch-name.reliability-suspect .ch-name-label{color:#f87171;}
.guide-channel-reliability{font-size:10px;margin-left:4px;flex-shrink:0;}
.guide-channel-reliability.reliable{color:#4ade80;}
.guide-channel-reliability.warning{color:#fbbf24;}
.guide-channel-reliability.suspect{color:#f87171;}
.guide-ch-star{background:none;border:0;color:#475569;cursor:pointer;font-size:15px;line-height:1;padding:0 5px 0 0;}
.guide-ch-star.is-fav{color:#f59e0b;}
.prog-row{display:flex;flex:1;position:relative;height:42px;}
.prog-block{position:absolute;top:2px;bottom:2px;border-radius:4px;
            background:#1a2744;border:1px solid #243460;border-left:3px solid #243460;overflow:hidden;
            cursor:pointer;transition:background .1s;padding:0 6px;
            display:flex;flex-direction:column;justify-content:center;min-width:4px;}
.prog-block .prog-row-top{display:flex;align-items:center;width:100%;overflow:hidden;}
.prog-ep{font-size:9px;color:#64748b;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;width:100%;line-height:1.2;margin-top:1px;}
.prog-block:hover{background:#243460;border-color:#3b5bdb;}
.prog-block.now{background:#1a3a2a;border-color:#2d5a3d;}
.prog-block.in-plex{border-top:3px solid #a78bfa !important;box-shadow:inset 0 2px 0 #7c3aed44;}
/* Category colour bands — left border + subtle tint (use .prog-block.cat-* for specificity over .prog-block.now) */
.prog-block.cat-sports  {background:#0e1c35;border-left-color:#3b82f6;}
.prog-block.cat-news    {background:#2a1212;border-left-color:#ef4444;}
.prog-block.cat-kids    {background:#231f08;border-left-color:#f59e0b;}
.prog-block.cat-doc     {background:#170f2e;border-left-color:#8b5cf6;}
.prog-block.cat-reality {background:#25102a;border-left-color:#ec4899;}
.prog-block.cat-talk    {background:#231808;border-left-color:#f97316;}
.prog-block.cat-scripted{background:#0e2418;border-left-color:#22c55e;}
.cat-badge{font-size:8px;font-weight:700;letter-spacing:.02em;line-height:1.2;padding:1px 3px;border-radius:2px;
           margin-right:4px;flex-shrink:0;opacity:1;}
.prog-block.cat-sports  .cat-badge{background:#1d4ed8;color:#bfdbfe;}
.prog-block.cat-news    .cat-badge{background:#b91c1c;color:#fecaca;}
.prog-block.cat-kids    .cat-badge{background:#b45309;color:#fef3c7;}
.prog-block.cat-doc     .cat-badge{background:#6d28d9;color:#ede9fe;}
.prog-block.cat-reality .cat-badge{background:#be185d;color:#fce7f3;}
.prog-block.cat-talk    .cat-badge{background:#c2410c;color:#ffedd5;}
.prog-block.cat-scripted .cat-badge{background:#15803d;color:#dcfce7;}
.prog-block.cat-movie  {background:#1a1510;border-left-color:#f59e0b;}
.prog-block.cat-movie  .cat-badge{background:#b45309;color:#fef3c7;}
.prog-block.cat-series {background:#0f1e2e;border-left-color:#38bdf8;}
.prog-block.cat-series .cat-badge{background:#0369a1;color:#e0f2fe;}
.source-eagle{font-size:8px;font-weight:800;letter-spacing:.04em;line-height:1.25;padding:2px 4px;border-radius:3px;
  margin:0 4px 0 2px;flex:none;background:#6b4b08;color:#fde68a;border:1px solid #d97706;}
.plex-play-btn{font-size:9px;color:#a78bfa;background:#2d1f5e;border:1px solid #7c3aed;border-radius:3px;padding:0 4px;margin-right:3px;flex-shrink:0;cursor:pointer;line-height:14px;}
.plex-play-btn:hover{background:#7c3aed;color:#fff;}
.rec-dot{font-size:9px;color:#ef4444;margin-right:3px;flex-shrink:0;animation:pulse-rec 1s infinite;}
.sched-dot{font-size:9px;color:#f59e0b;margin-right:3px;flex-shrink:0;}
.rec-btn{font-size:9px;color:#ef4444;background:rgba(239,68,68,.15);border:1px solid #ef4444;border-radius:3px;padding:0 4px;margin-right:3px;flex-shrink:0;cursor:pointer;line-height:14px;}
.rec-btn:hover{background:#ef4444;color:#fff;}
.rec-btn.pending{color:#f59e0b;border-color:#f59e0b;background:rgba(245,158,11,.15);cursor:default;}
.plex-qual{font-size:9px;color:#7c3aed;margin-right:3px;flex-shrink:0;opacity:.8;}
.prog-stream-meta{font-size:9px;color:#67e8f9;margin-left:5px;white-space:nowrap;font-family:monospace;opacity:.9;flex-shrink:0;}
.prog-stream-meta.q-480{color:#facc15;}
.prog-stream-meta.q-720{color:#fb923c;}
.prog-stream-meta.q-1080{color:#4ade80;}
.prog-stream-meta.q-4k{color:#22c55e;font-weight:700;}
.upgrade-suggest{color:#86efac;font-size:9px;font-weight:700;white-space:nowrap;
  animation:upgrade-pulse 1.4s ease-in-out infinite;flex-shrink:0;}
@keyframes upgrade-pulse{0%,100%{opacity:1;}50%{opacity:.42;}}
.guide-legend{position:relative;}
.guide-legend summary{list-style:none;cursor:pointer;user-select:none;}
.guide-legend summary::-webkit-details-marker{display:none;}
.guide-legend-panel{position:absolute;top:calc(100% + 7px);left:0;z-index:50;width:310px;
  padding:11px 12px;background:#0f172a;border:1px solid #334155;border-radius:8px;
  box-shadow:0 10px 26px rgba(0,0,0,.55);font-size:11px;color:#cbd5e1;}
.guide-legend-title{font-size:10px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;
  color:#94a3b8;margin:2px 0 7px;}
.guide-legend-grid{display:grid;grid-template-columns:1fr 1fr;gap:5px 12px;}
.guide-legend-item{display:flex;align-items:center;gap:6px;white-space:nowrap;}
.guide-legend-swatch{width:18px;height:12px;border-radius:3px;border-left:3px solid #64748b;background:#1a2744;flex-shrink:0;}
.guide-legend-note{margin-top:9px;padding-top:8px;border-top:1px solid #1e293b;color:#94a3b8;line-height:1.45;}
.guide-legend-bar{display:flex;align-items:center;gap:8px 13px;flex-wrap:wrap;
  padding:6px 4px;margin-bottom:5px;border-bottom:1px solid #1e293b;color:#94a3b8;font-size:10px;}
.guide-legend-bar .guide-legend-title{margin:0;color:#64748b;}
@keyframes pulse-rec{0%,100%{opacity:1;}50%{opacity:.3;}}
.prog-title{font-size:11px;color:#c7d2e7;white-space:nowrap;overflow:hidden;
            text-overflow:ellipsis;min-width:0;flex:1;}
.now-line{position:absolute;top:0;bottom:0;width:2px;background:#ef4444;z-index:8;
          pointer-events:none;}

/* Cards */
.card{background:#111;border:1px solid #1e1e1e;border-radius:10px;
      padding:20px;margin-bottom:16px;}
.card h2{font-size:13px;font-weight:600;color:#555;text-transform:uppercase;
          letter-spacing:.05em;margin-bottom:14px;}

/* Tables */
table{width:100%;border-collapse:collapse;font-size:13px;}
th{color:#555;font-weight:500;text-align:left;padding:6px 10px;
   border-bottom:1px solid #1e1e1e;}
td{padding:8px 10px;border-bottom:1px solid #141414;vertical-align:top;}
tr:hover td{background:#141414;}
.title-cell{font-weight:500;color:#e2e8f0;}
.ch-cell{color:#64748b;}
.time-cell{color:#555;white-space:nowrap;font-size:12px;}
.act-cell{display:flex;gap:5px;flex-wrap:wrap;}

/* Badges */
.badge{display:inline-block;font-size:10px;font-weight:700;padding:2px 7px;
       border-radius:4px;text-transform:uppercase;}
.badge-record{background:#1e3a5f;color:#60a5fa;}
.badge-recorded{background:#14532d;color:#4ade80;}
.badge-skipped{background:#3d1515;color:#f87171;}
.badge-wl{background:#3b2a00;color:#fcd34d;}

/* Channels grid */
.ch-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:8px;}
.ch-card{background:#1a1a1a;border:1px solid #222;border-radius:8px;
         padding:10px 14px;display:flex;align-items:center;gap:10px;
         font-size:13px;color:#94a3b8;}
.ch-card .ch-num{color:#555;font-size:11px;min-width:24px;}

/* Conversions */
.conv-list{display:flex;flex-direction:column;gap:8px;}
.conv-item{background:#1a1a1a;border:1px solid #222;border-radius:8px;
           padding:12px 16px;display:flex;align-items:center;gap:12px;}
.conv-file{flex:1;font-size:13px;color:#94a3b8;word-break:break-all;}
.conv-bar-wrap{width:120px;height:6px;background:#2d2d2d;border-radius:3px;flex-shrink:0;}
.conv-bar{height:6px;background:#3b5bdb;border-radius:3px;transition:width .5s;}
.conv-bar.done{background:#166534;}
.conv-bar.error{background:#7f1d1d;}
.conv-pct{font-size:12px;color:#64748b;min-width:36px;text-align:right;}

/* Tooltip */
.tooltip{position:fixed;background:#1e293b;border:1px solid #334155;
         border-radius:8px;padding:10px 14px;font-size:12px;z-index:999;
         max-width:300px;pointer-events:none;display:none;}
.tooltip .tt-title{font-weight:600;color:#e2e8f0;margin-bottom:4px;}
.tooltip .tt-time{color:#64748b;margin-bottom:4px;}
.tooltip .tt-desc{color:#94a3b8;}

/* Modal */
#modal-overlay{display:none;position:fixed;inset:0;background:rgba(0,0,0,.7);
               z-index:200;align-items:center;justify-content:center;}
#modal-overlay.show{display:flex;}
.modal{background:#111;border:1px solid #2d2d2d;border-radius:12px;
       padding:24px;width:480px;max-width:95vw;}
.modal h3{font-size:16px;font-weight:600;margin-bottom:18px;}
.mrow{margin-bottom:12px;}
.mrow label{display:block;font-size:11px;color:#555;margin-bottom:4px;}
.mrow input{width:100%;background:#0d0d0d;border:1px solid #2d2d2d;border-radius:6px;
            color:#e2e8f0;padding:8px 10px;font-size:13px;}
.mrow input:focus{outline:none;border-color:#3b5bdb;}
.mfoot{display:flex;justify-content:flex-end;gap:8px;margin-top:18px;}

.spin{display:inline-block;width:12px;height:12px;border:2px solid rgba(255,255,255,.2);
      border-top-color:#fff;border-radius:50%;animation:spin .7s linear infinite;}
@keyframes spin{to{transform:rotate(360deg);}}
.status-msg{font-size:13px;color:#555;margin:8px 0;}
.status-msg.ok{color:#4ade80;} .status-msg.err{color:#f87171;}
.empty{color:#333;text-align:center;padding:40px;font-size:14px;}
.ch-fav{border-color:#4a3a00!important;background:#1a1500!important;}
.search-row{display:flex;gap:8px;margin-bottom:14px;}
.search-row input{flex:1;background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;
                  color:#e2e8f0;padding:7px 10px;font-size:13px;}
.search-row input:focus{outline:none;border-color:#3b5bdb;}

/* Small screens (iPhone, iPad portrait, foldables) */
#prog-modal-overlay{overflow-y:auto;-webkit-overflow-scrolling:touch;align-items:flex-start!important;
  padding:max(10px,env(safe-area-inset-top)) 10px max(24px,env(safe-area-inset-bottom));}
#prog-modal-overlay > div{margin:auto;}
@media (max-width:820px){
  header{padding:8px 10px;gap:6px;}
  nav{padding:0 6px;}
  .tab{padding:10px 12px;}
  .pane{padding:10px;}
  .card{padding:12px;}
  .btn{padding:8px 12px;}
  .btn-sm{padding:7px 10px;}
  .modal{width:96%;max-width:96vw;}
  #prog-modal-overlay > div{width:100%!important;}
  #pm-content > div:first-child{flex-direction:column!important;}
  #pm-poster-wrap{width:100%!important;display:flex;justify-content:center;}
  #pm-poster{height:180px!important;width:auto!important;max-width:100%;}
  #planner-grid{-webkit-overflow-scrolling:touch;}
}
@media (max-width:480px){
  .badge-live,#clock{display:none;}
  .brand{font-size:14px;}
}
</style>
</head>
<body>

<header>
  <span class="brand">📺 EPG Manager <span>Web</span></span>
  <span style="font-size:11px;color:#888;">{{ VERSION }}</span>
  <span class="badge-live" id="live-badge">● Server live</span>
  <span id="clock">--:-- --</span>
  <div class="spacer"></div>
  <button class="btn btn-ghost btn-sm" id="btn-refresh" onclick="loadGuide()">Refresh</button>
  <button class="btn btn-ghost btn-sm" id="btn-fetch-guide" onclick="fetchGuide()">↻ Refresh Guide</button>
  <button class="btn btn-ghost btn-sm" id="rec-window-btn" onclick="openRecWindow()" title="What is recording and what is coming up">⏺ Recordings</button>
  <button class="btn btn-ghost btn-sm" id="player-pref-btn" onclick="togglePlayerPref()" title="Where Play opens videos on this device">Player: VLC</button>
  <button class="btn btn-ghost btn-sm" id="admin-btn" onclick="onAdminButton()" style="opacity:.55;" title="Admin">Admin</button>
  <button class="btn btn-ghost btn-sm" onclick="openSettings()">⚙ Settings</button>
</header>
<div id="reminder-bar" style="display:none;background:#78350f;color:#fde68a;padding:6px 16px;font-size:13px;border-bottom:1px solid #b45309;">
  <span id="reminder-text"></span>
  <button class="btn btn-ghost btn-sm" style="margin-left:12px;" onclick="dismissReminders()">Dismiss for today</button>
</div>

<div id="recorder-bar" style="display:none;padding:6px 16px;font-size:13px;border-bottom:1px solid #2d2d2d;">
  <span id="recorder-text"></span>
</div>

<div id="ps-bar" style="display:none;background:#7f1d1d;color:#fecaca;padding:6px 16px;font-size:13px;border-bottom:1px solid #b91c1c;">
  <span id="ps-text"></span>
</div>

<div id="overlap-bar" style="display:none;padding:6px 16px;font-size:13px;border-bottom:1px solid #2d2d2d;background:#78350f;color:#fde68a;">
  <span id="overlap-text"></span>
  <button class="btn btn-ghost btn-sm" style="margin-left:12px;" onclick="switchTab('planner')">Open Planner</button>
</div>

<div id="health-bar" style="display:none;padding:6px 16px;font-size:13px;border-bottom:1px solid #2d2d2d;">
  <span id="health-text"></span>
  <button class="btn btn-ghost btn-sm" style="margin-left:12px;" onclick="switchTab('health')">Open Recording Health</button>
  <button class="btn btn-ghost btn-sm" onclick="dismissHealthBar()">Dismiss for today</button>
</div>

<nav>
  <div class="tab active" onclick="switchTab('guide')">📺 Guide</div>
  <div class="tab" onclick="switchTab('recommendations')">⭐ Recommendations</div>
  <div class="tab" onclick="switchTab('channels')">📡 Channels</div>
  <div class="tab" onclick="switchTab('247')">🔁 24/7</div>
  <div class="tab" onclick="switchTab('schedule')">📅 Schedule</div>
  <div class="tab" onclick="switchTab('plex-series')">📚 Plex Series</div>
  <div class="tab" onclick="switchTab('health')">🔎 Recording Health</div>
  <div class="tab" onclick="switchTab('conversions')">🔄 Conversions</div>
  <div class="tab" onclick="switchTab('storage')">💾 Storage</div>
  <div class="tab" onclick="switchTab('planner')">🗓 Planner</div>
</nav>

<!-- GUIDE -->
<div id="pane-guide" class="pane active">
  <div class="guide-toolbar">
    <button class="btn btn-ghost btn-sm" onclick="guideNav(-4)">◀ Earlier</button>
    <input id="guide-date" type="date" onchange="guideJumpDate(this.value)" aria-label="Choose guide date" style="position:absolute;opacity:0;pointer-events:none;width:1px;height:1px;">
    <button id="guide-date-btn" class="btn btn-ghost btn-sm" onclick="openGuideDatePicker()" title="Choose a day from the calendar">📅 Choose date</button>
    <span id="guide-window" style="font-size:13px;color:#94a3b8;white-space:nowrap;"></span>
    <button class="btn btn-ghost btn-sm" onclick="guideNav(4)">Later ▶</button>
    <button id="guide-now-btn" class="btn btn-ghost btn-sm" onclick="guideJumpNow()" style="color:#22c55e;" title="Jump to the current time in the guide">⬤ Now</button>
    <select id="favorite-team-select" onchange="chooseFavoriteTeam(this.value)" title="Search one of your favorite teams" style="display:none;background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#e2e8f0;padding:5px 10px;font-size:13px;"></select>
    <button id="favorite-team-manage" class="btn btn-ghost btn-sm" onclick="openFavoriteTeams()">🏆 My teams</button>
    <select id="guide-ch-mode" onchange="localStorage.setItem('epg_guide_mode',this.value);fetchAndRenderGuide()" style="background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#94a3b8;padding:5px 10px;font-size:13px;">
      <option value="all">All Channels</option>
      <option value="fav">★ Favorites</option>
      <option value="movie">🎬 Movie Channels</option>
      <option value="ps">▶ All playable · Prime + Eaglecast</option>
      <option value="eagle">🦅 Eaglecast All (mapped)</option>
      <option value="eagle_movie">🦅 Eaglecast Premium Movies</option>
      <option value="eagle_live_sports">🦅 Eaglecast Sports · live-only</option>
      <option value="ps_episode">📺 PS · S/E Ready</option>
      <option value="sd">📺 SD Only</option>
    </select>
    <select id="guide-content-filter" onchange="localStorage.setItem('epg_guide_content',this.value);_chOffset=0;fetchAndRenderGuide()" title="Choose the kind of programming to show" style="background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#94a3b8;padding:5px 10px;font-size:13px;">
      <option value="all">All programming</option>
      <option value="sports">🏆 Sports</option>
      <option value="sports_football">🏈 Football</option>
      <option value="sports_basketball">🏀 Basketball</option>
      <option value="sports_baseball">⚾ Baseball</option>
      <option value="sports_golf">⛳ Golf</option>
      <option value="sports_hockey">🏒 Hockey</option>
      <option value="sports_soccer">⚽ Soccer</option>
      <option value="sports_tennis">🎾 Tennis</option>
      <option value="sports_racing">🏎 Racing</option>
      <option value="premium_movies">⭐ Premium movies</option>
      <option value="movies">🎬 All movies</option>
      <option value="news">📰 News</option>
      <option value="tv">📺 TV & series</option>
      <option value="docs">🎓 Documentaries</option>
      <option value="reality">🎭 Reality & talk</option>
      <option value="local">📍 Local channels</option>
      <option value="non_english">🌐 Non-English only</option>
    </select>
    <span id="local-zip-wrap" style="display:none;font-size:12px;color:#94a3b8;white-space:nowrap;" title="Your ZIP code, used to find the local stations. Remembered in this browser.">
      ZIP <input id="local-zip" type="text" inputmode="numeric" maxlength="5" size="5" style="background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#e2e8f0;padding:4px 6px;font-size:13px;" onchange="localStorage.setItem('epg_local_zip',this.value.trim());_chOffset=0;fetchAndRenderGuide()">
    </span>
    <label style="display:flex;align-items:center;gap:5px;font-size:12px;color:#94a3b8;white-space:nowrap;cursor:pointer;" title="Hide redundant SD/HD channel-name duplicates; East, West, and Pacific stay visible">
      <input id="hide-sd-duplicates" type="checkbox" onchange="localStorage.setItem('epg_hide_sd_duplicates',this.checked ? '1' : '0');fetchAndRenderGuide()"> Hide quality duplicates
    </label>
    <label style="display:flex;align-items:center;gap:5px;font-size:12px;color:#94a3b8;white-space:nowrap;cursor:pointer;" title="Hide channels that are clearly not in English (Spanish, French, Filipino and so on)">
      <input id="hide-foreign" type="checkbox" checked onchange="localStorage.setItem('epg_hide_foreign',this.checked ? '1' : '0');fetchAndRenderGuide()"> Hide non-English <span id="hidden-count-foreign" style="color:#64748b;"></span>
    </label>
    <label style="display:flex;align-items:center;gap:6px;color:#cbd5e1;font-size:14px;cursor:pointer;" title="Show only airings that could be recorded now without clashing with another booking (a connection is free, and the channel is carried). Off shows everything.">
      <input id="free-only" type="checkbox" onchange="localStorage.setItem('epg_free_only',this.checked ? '1' : '0');fetchAndRenderGuide()"> Only what I can record
    </label>
    <label style="display:flex;align-items:center;gap:6px;color:#cbd5e1;font-size:14px;cursor:pointer;" title="Show only airings that are not in Plex yet, or films whose Plex copy is lower quality than this channel's picture. A show you already have, without episode numbers, is left out.">
      <input id="plex-gap" type="checkbox" onchange="localStorage.setItem('epg_plex_gap',this.checked ? '1' : '0');fetchAndRenderGuide()"> Not in Plex (or worse copy) <span id="plex-gap-note" style="color:#fbbf24;"></span>
    </label>
    <span id="adult-controls" style="display:none;">
      <label style="display:flex;align-items:center;gap:5px;font-size:12px;color:#94a3b8;white-space:nowrap;cursor:pointer;" title="Hide adult channels and programmes">
        <input id="hide-adult" type="checkbox" checked onchange="onAdultToggle(this)"> Hide adult <span id="hidden-count-adult" style="color:#64748b;"></span>
      </label>
    </span>
    <div style="position:relative;display:inline-block;">
      <input id="ch-filter" placeholder="🔍 Search channels & shows…" oninput="onSearchInput(this.value);updateSearchClear()" onkeydown="if(event.key==='Escape')clearSearch()" autocomplete="off" style="width:220px;padding-right:30px;">
      <button id="ch-filter-clear" type="button" onclick="clearSearch()" aria-label="Clear search" title="Clear search" style="display:none;position:absolute;right:5px;top:50%;transform:translateY(-50%);border:0;background:transparent;color:#94a3b8;font-size:19px;line-height:1;cursor:pointer;padding:1px 4px;">×</button>
      <div id="search-dropdown" style="display:none;position:absolute;top:100%;left:0;width:320px;background:#0f172a;border:1px solid #1e293b;border-radius:8px;z-index:500;max-height:320px;overflow-y:auto;box-shadow:0 8px 24px rgba(0,0,0,.5);margin-top:4px;"></div>
    </div>
    <button id="ch-page-prev" class="btn btn-ghost btn-sm" onclick="chPagePrev()" style="display:none;">◀ Prev 200</button>
    <span id="ch-page-info" style="font-size:12px;color:#64748b;"></span>
    <button id="ch-page-next" class="btn btn-ghost btn-sm" onclick="chPageNext()" style="display:none;">Next 200 ▶</button>
    <button class="btn btn-ghost btn-sm" onclick="fetchSD()" id="btn-sd" title="Pull 21 days from Schedules Direct">📡 Fetch SD</button>
  </div>
  <div class="guide-legend-bar" title="Program colors come from the guide's content classification">
    <span class="guide-legend-title">Guide colors</span>
    <span class="guide-legend-item"><i class="guide-legend-swatch"></i>General</span>
    <span class="guide-legend-item"><i class="guide-legend-swatch" style="background:#0f1e2e;border-left-color:#38bdf8;"></i>TV</span>
    <span class="guide-legend-item"><i class="guide-legend-swatch" style="background:#1a1510;border-left-color:#f59e0b;"></i>Movie</span>
    <span class="guide-legend-item"><i class="guide-legend-swatch" style="background:#0e2418;border-left-color:#22c55e;"></i>Scripted</span>
    <span class="guide-legend-item"><i class="guide-legend-swatch" style="background:#0e1c35;border-left-color:#3b82f6;"></i>Sports</span>
    <span class="guide-legend-item"><i class="guide-legend-swatch" style="background:#2a1212;border-left-color:#ef4444;"></i>News</span>
    <span class="guide-legend-item"><i class="guide-legend-swatch" style="background:#170f2e;border-left-color:#8b5cf6;"></i>Docs</span>
    <span class="guide-legend-item"><i class="guide-legend-swatch" style="background:#25102a;border-left-color:#ec4899;"></i>Reality</span>
    <span style="color:#a78bfa;">━━ Plex</span><span style="color:#ef4444;">● Recording</span><span style="color:#f59e0b;">◷ Scheduled</span>
  </div>
  <!-- Compact storage bar -->
  <div id="storage-bar" style="display:flex;gap:16px;align-items:center;flex-wrap:wrap;padding:6px 4px;font-size:12px;color:#64748b;border-bottom:1px solid #1e293b;margin-bottom:6px;"></div>
  <div id="now-playing-bar" style="display:none;gap:8px;align-items:center;flex-wrap:wrap;padding:6px 4px;border-bottom:1px solid #1e293b;margin-bottom:4px;"></div>
  <div id="guide-status" class="status-msg"></div>
  <div id="guide-progress" style="display:none;max-width:430px;margin:0 0 8px;">
    <div style="height:5px;background:#1e293b;border-radius:99px;overflow:hidden;"><div id="guide-progress-bar" style="height:100%;width:0;background:#38bdf8;transition:width .25s;"></div></div>
    <div id="guide-progress-text" style="font-size:11px;color:#94a3b8;margin-top:4px;"></div>
  </div>
  <div id="sd-status" class="status-msg" style="display:none;"></div>
  <div id="sd-progress" style="display:none;max-width:430px;margin:0 0 8px;">
    <div style="height:7px;background:#1e293b;border-radius:99px;overflow:hidden;"><div id="sd-progress-bar" style="height:100%;width:0;background:linear-gradient(90deg,#3b82f6,#38bdf8,#60a5fa);transition:width .4s ease;"></div></div>
    <div id="sd-progress-text" style="font-size:11px;color:#94a3b8;margin-top:5px;"></div>
  </div>
  <div class="guide-wrap" id="guide-wrap" style="display:none;">
    <div id="guide-inner"></div>
  </div>
  <div id="eagle-live-catalog" style="display:none;"></div>
  <!-- Recordings panel -->
  <div id="rec-panel" style="margin-top:16px;display:none;">
    <h3 id="section-head-recs" style="font-size:13px;color:#64748b;margin-bottom:8px;cursor:pointer;user-select:none;" onclick="toggleSection('recs')" title="Click to open or close"><span class="section-arrow">▾</span> 🔴 Active &amp; Upcoming Recordings <span id="recs-count" style="font-weight:400;"></span></h3>
    <div id="rec-list"></div>
  </div>
  <!-- Series Recordings panel -->
  <div style="margin-top:24px;">
    <h3 id="section-head-series" style="font-size:13px;color:#64748b;margin-bottom:8px;cursor:pointer;user-select:none;" onclick="toggleSection('series')" title="Click to open or close"><span class="section-arrow">▾</span> 📺 Recurring Recordings <span id="series-count" style="font-weight:400;"></span></h3>
    <div id="series-list" style="max-height:300px;overflow-y:auto;"></div>
  </div>
</div>

<!-- Programme detail modal -->
<div id="favorite-teams-overlay" onclick="if(event.target===this)closeFavoriteTeams()" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.75);z-index:1050;align-items:center;justify-content:center;">
  <div style="background:#111827;border:1px solid #334155;border-radius:14px;width:min(480px,92vw);box-shadow:0 24px 80px rgba(0,0,0,.7);padding:24px;">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
      <h3 style="margin:0;color:#f1f5f9;font-size:19px;">🏆 My favorite teams</h3>
      <button onclick="closeFavoriteTeams()" style="background:none;border:0;color:#94a3b8;font-size:24px;cursor:pointer;">✕</button>
    </div>
    <p style="margin:0 0 16px;color:#94a3b8;font-size:13px;">Add teams once, then choose one from the guide dropdown to find its upcoming games.</p>
    <div id="favorite-team-list" style="display:flex;gap:7px;flex-wrap:wrap;min-height:34px;margin-bottom:14px;"></div>
    <div style="display:flex;gap:8px;">
      <input id="favorite-team-new" list="favorite-team-suggestions" placeholder="Start typing a team, e.g. Kentucky" oninput="loadTeamSuggestions(this.value)" onkeydown="if(event.key==='Enter')addFavoriteTeam()" style="flex:1;background:#0f172a;border:1px solid #475569;border-radius:7px;color:#e2e8f0;padding:9px 10px;font-size:14px;">
      <datalist id="favorite-team-suggestions"></datalist>
      <button class="btn btn-primary btn-sm" onclick="addFavoriteTeam()">Add</button>
    </div>
    <div style="display:flex;justify-content:flex-end;margin-top:18px;"><button class="btn btn-ghost btn-sm" onclick="closeFavoriteTeams()">Done</button></div>
  </div>
</div>
<div id="adult-modal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.75);z-index:2000;align-items:center;justify-content:center;">
  <!-- A real form with a username and the right autocomplete hints, so the Passwords app (iCloud Keychain) can fill and save it. -->
  <form id="adult-form" autocomplete="on" onsubmit="submitAdultModal(); return false;" style="background:#0f172a;border:1px solid #334155;border-radius:10px;padding:20px 22px;width:340px;max-width:92vw;color:#e2e8f0;">
    <div id="adult-modal-title" style="font-weight:700;margin-bottom:6px;">Adult content</div>
    <div id="adult-modal-help" style="font-size:12px;color:#94a3b8;margin-bottom:12px;"></div>
    <input id="adult-username" name="username" type="text" autocomplete="username" value="EPG Manager admin" tabindex="-1" aria-hidden="true" style="position:absolute;left:-9999px;width:1px;height:1px;opacity:0;">
    <input id="adult-pw-current" name="current-password" type="password" autocomplete="current-password" placeholder="Current password" style="display:none;width:100%;box-sizing:border-box;margin-bottom:8px;padding:8px;border-radius:6px;border:1px solid #334155;background:#020617;color:#e2e8f0;">
    <input id="adult-pw-main" name="password" type="password" autocomplete="current-password" placeholder="Password" style="width:100%;box-sizing:border-box;margin-bottom:8px;padding:8px;border-radius:6px;border:1px solid #334155;background:#020617;color:#e2e8f0;">
    <input id="adult-pw-confirm" name="confirm-password" type="password" autocomplete="new-password" placeholder="Type it again" style="display:none;width:100%;box-sizing:border-box;margin-bottom:8px;padding:8px;border-radius:6px;border:1px solid #334155;background:#020617;color:#e2e8f0;">
    <div id="adult-modal-msg" style="font-size:12px;min-height:16px;margin-bottom:10px;color:#f87171;"></div>
    <div style="display:flex;gap:8px;justify-content:flex-end;">
      <button type="button" class="btn btn-ghost btn-sm" id="adult-remove-btn" style="display:none;margin-right:auto;" onclick="removeAdultPassword()">Remove password</button>
      <button type="button" class="btn btn-ghost btn-sm" id="admin-change-btn" style="display:none;" onclick="showAdultModal('set')">Change password</button>
      <button type="button" class="btn btn-ghost btn-sm" id="admin-lock-btn" style="display:none;" onclick="lockAdmin()">Lock admin</button>
      <button type="button" class="btn btn-ghost btn-sm" onclick="closeAdultModal()">Cancel</button>
      <button type="submit" class="btn btn-primary btn-sm">OK</button>
    </div>
  </form>
</div>
<div id="prog-modal-overlay" onclick="if(event.target===this)closeProg()" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.75);z-index:1000;align-items:center;justify-content:center;">
  <div style="background:#111827;border:1px solid #1e2d3d;border-radius:14px;width:90%;max-width:620px;box-shadow:0 24px 80px rgba(0,0,0,.7);overflow:hidden;position:relative;">
    <!-- Close -->
    <button onclick="closeProg()" aria-label="Close" style="position:absolute;top:4px;right:4px;z-index:20;min-width:44px;min-height:44px;background:none;border:none;color:#94a3b8;font-size:22px;cursor:pointer;line-height:1;touch-action:manipulation;">✕</button>
    <!-- Loading state -->
    <div id="pm-loading" style="padding:48px;text-align:center;color:#64748b;font-size:14px;">Loading…</div>
    <!-- Content -->
    <div id="pm-content" style="display:none;">
      <!-- Backdrop / poster row -->
      <div style="display:flex;gap:0;min-height:180px;">
        <div id="pm-poster-wrap" style="flex-shrink:0;width:130px;background:#0d1117;">
          <img id="pm-poster" src="" alt="" style="width:130px;height:195px;object-fit:cover;display:block;">
        </div>
        <div style="flex:1;padding:20px 20px 14px;overflow-y:auto;">
            <div style="display:flex;align-items:flex-start;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
              <h3 id="pm-title" style="font-size:18px;font-weight:700;color:#f1f5f9;margin:0;line-height:1.3;"></h3>
              <span id="pm-library-badge" style="display:none;background:#166534;color:#86efac;font-size:10px;font-weight:600;padding:2px 7px;border-radius:99px;white-space:nowrap;margin-top:3px;">IN LIBRARY</span>
            </div>
            <div id="pm-air" style="font-size:12px;color:#3b82f6;margin-bottom:4px;font-weight:500;"></div>
            <div id="pm-ep"  style="font-size:12px;color:#94a3b8;margin-bottom:8px;display:none;"></div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
              <span id="pm-year"  style="font-size:12px;color:#94a3b8;"></span>
              <span id="pm-rated" style="font-size:11px;background:#1e293b;color:#94a3b8;padding:1px 6px;border-radius:4px;"></span>
              <span id="pm-genre" style="font-size:12px;color:#94a3b8;"></span>
              <span id="pm-imdb"  style="font-size:12px;color:#fbbf24;font-weight:600;"></span>
              <a id="pm-imdb-link" href="#" target="_blank" style="font-size:11px;color:#3b82f6;display:none;">IMDb ↗</a>
            </div>
            <div id="pm-actors" style="font-size:12px;color:#94a3b8;margin-bottom:3px;"></div>
            <div id="pm-director" style="font-size:12px;color:#94a3b8;margin-bottom:10px;"></div>
            <p id="pm-plot" style="font-size:13px;color:#94a3b8;line-height:1.6;margin:0;"></p>
        </div>
      </div>
      <!-- Plex file info -->
      <div id="pm-plex-wrap" style="display:none;border-top:1px solid #2d1f5e;padding:9px 20px;background:#0d0d1f;">
        <span style="font-size:10px;font-weight:700;color:#7c3aed;text-transform:uppercase;letter-spacing:.07em;margin-right:10px;">▶ PLEX</span>
        <span id="pm-plex-info" style="font-size:12px;color:#a78bfa;font-family:monospace;"></span>
        <button id="pm-plex-play-btn" class="btn btn-ghost btn-sm" style="float:right;margin:0;border-color:#7c3aed;color:#c4b5fd;" onclick="playPlex(_currentProg.title)">▶ Play Plex copy</button>
        <button id="pm-plex-replace-btn" class="btn btn-ghost btn-sm" style="float:right;margin:0 8px 0 0;color:#fbbf24;border-color:#78350f;" onclick="replacePlexCopy()" title="Take this copy out of Plex and record a fresh one">Wrong movie? Replace</button>
      </div>
      <!-- Actual incoming stream quality, sampled from the recordable channel -->
      <div id="pm-stream-wrap" style="display:none;border-top:1px solid #17365d;padding:9px 20px;background:#0b1726;">
        <span style="font-size:10px;font-weight:700;color:#60a5fa;text-transform:uppercase;letter-spacing:.07em;margin-right:10px;">📡 RECORDING STREAM</span>
        <span id="pm-stream-info" style="font-size:12px;color:#93c5fd;font-family:monospace;"></span>
      </div>
      <!-- Why the showing that was clicked cannot be recorded (otherwise it is skipped without a word) -->
      <div id="pm-record-why" style="display:none;border-top:1px solid #1e293b;padding:10px 20px;background:#1f1a0b;color:#fbbf24;font-size:13px;"></div>
      <!-- Next usable provider airing (featured) -->
      <div id="pm-next-wrap" style="display:none;border-top:1px solid #1e293b;padding:14px 20px;background:#0f1923;">
        <div id="pm-next-heading" style="font-size:11px;font-weight:600;color:#3b82f6;text-transform:uppercase;letter-spacing:.05em;margin-bottom:8px;">📡 Next Available Stream</div>
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <div id="pm-next-info" style="flex:1;font-size:13px;color:#e2e8f0;"></div>
          <button id="pm-play-btn" class="btn btn-ghost" onclick="playStream()" style="border-color:#22c55e;color:#22c55e;">▶ Play</button>
          <span id="pm-play-busy" style="display:none;color:#fbbf24;font-size:13px;margin-left:8px;"></span>
          <button id="pm-rec-next-btn" class="btn btn-primary" onclick="recordNext()">⏱ Record</button>
          <button id="pm-weekly-btn" class="btn btn-ghost" onclick="recordMainSeriesButton()" title="Record every upcoming episode that is not in Plex yet, on any channel; commercial-free channels first" style="display:none;border-color:#f59e0b;color:#fbbf24;">📺 Record series</button>
        </div>
        <div id="pm-reliability" style="display:none;font-size:12px;margin-top:8px;"></div>
      </div>
      <!-- All future airings -->
      <div id="pm-airings-wrap" style="display:none;border-top:1px solid #1e293b;padding:14px 20px;">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;">
          <span id="pm-airings-heading" style="font-size:11px;font-weight:600;color:#64748b;text-transform:uppercase;letter-spacing:.05em;">📡 Available Airings</span>
          <label id="pm-private-wrap" title="Record this film into the private folder, never into Plex" style="display:flex;align-items:center;gap:4px;font-size:11px;color:#c4b5fd;cursor:pointer;white-space:nowrap;"><input id="pm-private" type="checkbox"> 🔒 Private (keep out of Plex)</label>
          <button id="pm-series-btn" class="btn btn-ghost btn-sm" onclick="recordSeries()" style="font-size:11px;padding:3px 10px;" title="Record every upcoming episode that is not in Plex yet, on any channel; commercial-free channels first">📺 Record all episodes</button>
          <button id="pm-unrecorded-btn" class="btn btn-ghost btn-sm" onclick="toggleUnrecorded()" style="font-size:11px;padding:3px 10px;display:none;">🔲 Unscheduled Only</button>
        </div>
        <div id="pm-airings-list" style="max-height:160px;overflow-y:auto;"></div>
      </div>
      <!-- Shown only when the guide has no later airing to record. -->
      <div id="pm-wanted-wrap" style="display:none;border-top:1px solid #1e293b;padding:12px 20px;background:#101827;">
        <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;">
          <span style="color:#94a3b8;font-size:12px;flex:1;">No future airings are currently in the guide.</span>
          <button id="pm-wanted-btn" class="btn btn-ghost btn-sm" onclick="addCurrentProgToWanted()" style="border-color:#fbbf24;color:#fcd34d;">☆ Add to Wanted</button>
        </div>
      </div>
      <!-- Footer -->
      <div style="padding:12px 20px;border-top:1px solid #1e293b;display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
        <button class="btn btn-ghost" onclick="closeProg()">Close</button>
        <div id="pm-status" class="status-msg" style="margin:0;flex:1;text-align:right;"></div>
      </div>
    </div>
  </div>
</div>

<!-- RECOMMENDATIONS -->
<div id="pane-recommendations" class="pane">
  <div id="wanted-toolbar" style="position:sticky;top:0;z-index:20;background:#0d0d0d;padding:8px 0 10px;margin-bottom:6px;border-bottom:1px solid #1e1e1e;display:flex;gap:9px;align-items:center;flex-wrap:wrap;">
    <button class="btn btn-primary" onclick="addWanted('movie')" style="font-weight:700;padding:8px 13px;">＋ Add Wanted Movie</button>
    <button class="btn btn-primary" onclick="addWanted('series')" style="font-weight:700;padding:8px 13px;">＋ Add Wanted Series</button>
    <button class="btn btn-ghost btn-sm" onclick="loadRecs()">Refresh</button>
    <span style="color:#94a3b8;font-size:12px;">EPG Manager watches the guide for what you add. The Age column shows how long each title has been waiting.</span>
  </div>
  <div class="card" style="margin-bottom:12px;">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
      <h2 id="upgrade-head" style="margin:0;cursor:pointer;user-select:none;" onclick="toggleWantedGroup('upgrade')" title="Click to open or close"><span class="wanted-arrow">▾</span> ↑ Upgrade Opportunities</h2>
      <button class="btn btn-ghost btn-sm" onclick="loadUpgradeOpportunities()">Refresh</button>
    </div>
    <div id="upgrade-status" class="status-msg"></div>
    <div id="upgrade-list" style="font-size:13px;"></div>
  </div>
  <div class="card">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:14px;margin-bottom:10px;flex-wrap:wrap;">
      <div>
        <h2 style="margin:0 0 4px;">Wanted Titles</h2>
        <div style="font-size:13px;color:#94a3b8;">Add something you want; EPG Manager will watch the guide for it.</div>
      </div>
    </div>
    <div id="rec-status" class="status-msg"></div>
    <div style="overflow-x:auto;">
      <table><thead><tr>
        <th onclick="sortWantedBy('title')" style="cursor:pointer;user-select:none;">Title <span class="wanted-sort" data-key="title"></span></th><th onclick="sortWantedBy('age')" style="cursor:pointer;user-select:none;">Age <span class="wanted-sort" data-key="age"></span></th><th onclick="sortWantedBy('channel')" style="cursor:pointer;user-select:none;">Next Airing on Guide <span class="wanted-sort" data-key="channel"></span></th><th onclick="sortWantedBy('airs')" style="cursor:pointer;user-select:none;">Airs <span class="wanted-sort" data-key="airs"></span></th><th>Recording</th>
      </tr></thead><tbody id="rec-body"></tbody></table>
    </div>
  </div>
</div>

<!-- PLEX SERIES -->
<div id="pane-plex-series" class="pane">
  <div class="card">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;margin-bottom:6px;">
      <div>
        <h2 style="margin:0 0 4px;">Plex Series</h2>
        <div style="font-size:13px;color:#94a3b8;">See what is in Plex and what is missing from series you are tracking.</div>
      </div>
      <button class="btn btn-ghost btn-sm" onclick="loadPlexSeries()">↻ Scan Plex TV</button>
    </div>
    <div class="search-row" style="max-width:440px;margin-top:14px;">
      <input id="plex-series-search" placeholder="Search your Plex series…" oninput="renderPlexSeries()">
    </div>
    <div id="plex-series-status" class="status-msg"></div>
    <div id="plex-series-progress" style="display:none;max-width:440px;margin:8px 0 4px;">
      <div style="height:7px;background:#1e293b;border-radius:99px;overflow:hidden;">
        <div id="plex-series-progress-bar" style="height:100%;width:0%;background:#3b82f6;transition:width .2s ease;"></div>
      </div>
      <div id="plex-series-progress-label" style="font-size:11px;color:#93c5fd;margin-top:4px;"></div>
    </div>
    <div id="plex-series-list" style="font-size:13px;"></div>
    <div style="font-size:11px;color:#64748b;margin-top:12px;">For a tracked series, missing episodes come from its episode catalog. Other Plex-only series show detected number gaps only (for example, E1 and E3 but not E2).</div>
  </div>
</div>

<!-- CHANNELS -->
<div id="pane-channels" class="pane">
  <div class="card">
    <h2 style="display:flex;align-items:center;justify-content:space-between;">All Channels
      <button class="btn btn-ghost btn-sm" onclick="syncStreams()" id="btn-sync-streams" style="font-size:12px;">🔄 Sync Streams</button>
    </h2>
    <div id="sync-status" style="display:none;font-size:12px;padding:6px 0;"></div>
    <div class="search-row">
      <input id="ch-search" placeholder="Search channels…" oninput="loadChannels()">
      <label style="display:flex;align-items:center;gap:6px;font-size:13px;color:#64748b;white-space:nowrap;cursor:pointer;">
        <input type="checkbox" id="ch-fav-only" onchange="loadChannels()"> ★ Favorites only
      </label>
    </div>
    <div id="ch-status" class="status-msg"></div>
    <div id="ch-grid" class="ch-grid"></div>
  </div>
</div>

<!-- 24/7 CHANNELS -->
<div id="pane-247" class="pane">
  <div class="card">
    <h2>🔁 24/7 Channels</h2>
    <div id="filler-card" style="background:#141414;border:1px solid #2d2d2d;border-radius:8px;padding:12px;margin-bottom:14px;">
      <label style="display:flex;align-items:center;gap:8px;font-size:13px;color:#e2e8f0;cursor:pointer;">
        <input type="checkbox" id="filler-enabled" onchange="fillerSetEnabled(this.checked)">
        <b>Capture the chosen channel automatically</b> when the PrimeStreams connection is free
      </label>
      <div style="font-size:12px;color:#64748b;margin:4px 0 8px 24px;">
        Pick channels with the ⏺ on a tile below. A capture ends the moment a recording or someone watching needs the connection.
        Each capture is cut into episodes, identified from what is said, and the confident ones are filed in Plex; the rest wait in
        TV Needing Episode Info.
      </div>
      <div id="filler-explain" style="font-size:12px;color:#fbbf24;margin:0 0 8px 24px;"></div>
      <div id="filler-channels"></div>
      <div id="filler-history" style="margin-top:10px;"></div>
    </div>
    <div class="search-row">
      <input id="c247-search" placeholder="Search 24/7 channels…" oninput="load247()">
      <label style="display:flex;align-items:center;gap:4px;font-size:13px;color:#f59e0b;white-space:nowrap;cursor:pointer;">
        <input type="checkbox" id="c247-show-fav" checked onchange="load247()"> ★ Favorites
      </label>
      <label style="display:flex;align-items:center;gap:4px;font-size:13px;color:#60a5fa;white-space:nowrap;cursor:pointer;">
        <input type="checkbox" id="c247-show-tv" checked onchange="load247()"> 📺 TV
      </label>
      <label style="display:flex;align-items:center;gap:4px;font-size:13px;color:#c084fc;white-space:nowrap;cursor:pointer;">
        <input type="checkbox" id="c247-show-movies" checked onchange="load247()"> 🎬 Movies
      </label>
      <label style="display:flex;align-items:center;gap:4px;font-size:13px;color:#34d399;white-space:nowrap;cursor:pointer;">
        <input type="checkbox" id="c247-show-kids" checked onchange="load247()"> 🧒 Kids
      </label>
      <label style="display:flex;align-items:center;gap:4px;font-size:13px;color:#fb923c;white-space:nowrap;cursor:pointer;">
        <input type="checkbox" id="c247-show-sports" checked onchange="load247()"> 🏆 Sports
      </label>
      <label style="display:flex;align-items:center;gap:4px;font-size:13px;color:#475569;white-space:nowrap;cursor:pointer;">
        <input type="checkbox" id="c247-show-hidden" onchange="load247()"> ✕ Hidden
      </label>
    </div>
    <div id="c247-status" class="status-msg"></div>
    <div id="c247-grid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:8px;margin-top:10px;"></div>
  </div>
</div>

<!-- SCHEDULE -->
<div id="pane-schedule" class="pane">
  <div class="card">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px;flex-wrap:wrap;">
      <div>
        <h2 style="margin:0;">Upcoming & Active Recordings</h2>
        <div style="font-size:12px;color:#64748b;margin-top:3px;">Completed, failed, and skipped recordings are in Recording Health.</div>
      </div>
      <input id="sched-search" type="search" placeholder="Search scheduled recordings…" oninput="filterSchedule()" style="width:230px;max-width:100%;background:#111827;border:1px solid #334155;border-radius:6px;color:#e2e8f0;padding:7px 10px;font-size:12px;" aria-label="Search scheduled recordings">
      <button class="btn btn-ghost btn-sm" style="margin-left:auto;" onclick="loadSchedule()">Refresh</button>
    </div>
    <div id="sched-empty" class="empty" style="display:none;">
      Nothing waiting to record<br><span style="font-size:12px;color:#333;margin-top:6px;display:block;">
      Add programs from the Guide or Recommendations tab.</span>
    </div>
    <div style="overflow-x:auto;">
      <table id="sched-table" style="display:none;">
        <thead><tr><th>Title</th><th>Channel</th><th>Time</th><th>Status</th><th>Actions</th></tr></thead>
        <tbody id="sched-body"></tbody>
      </table>
    </div>
  </div>
</div>

<!-- RECORDING HEALTH -->
<div id="pane-health" class="pane">
  <div class="card" style="margin-top:12px;">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px;">
      <div>
        <h2 style="margin:0;">🔎 Recording Health</h2>
        <div style="font-size:12px;color:#64748b;margin-top:3px;">Clear results first; expand a row only when you want the technical FFmpeg details.</div>
      </div>
      <select id="health-filter" onchange="loadRecordingHealth()" style="margin-left:auto;background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#cbd5e1;padding:5px 8px;font-size:12px;">
        <option value="attention">Needs attention</option><option value="complete">Completed</option><option value="all">All results</option>
      </select>
      <button class="btn btn-ghost btn-sm" onclick="loadRecordingHealth()">Refresh</button>
      <button class="btn btn-ghost btn-sm" onclick="importPriorRecordingLogs(this)">⇩ Import old FFmpeg logs</button>
    </div>
    <div id="recording-health-empty" style="display:none;color:#64748b;font-size:13px;">No completed recording reports yet. New recordings will appear here.</div>
    <div id="recording-health-list" style="max-height:460px;overflow-y:auto;"></div>
  </div>
  <div class="card" style="margin-top:12px;">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap;">
      <div>
        <h2 style="margin:0;">📉 Channel report</h2>
        <div style="font-size:12px;color:#64748b;margin-top:3px;">Channels with failed recordings and why, worst first. A failed recording is critical; a few video errors are minor.</div>
      </div>
      <select id="chreport-days" onchange="loadChannelReport()" style="margin-left:auto;background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#cbd5e1;padding:5px 8px;font-size:12px;">
        <option value="7">7 days</option><option value="30" selected>30 days</option><option value="90">90 days</option>
      </select>
      <label style="font-size:12px;color:#94a3b8;white-space:nowrap;cursor:pointer;"><input id="chreport-reset" type="checkbox" onchange="loadChannelReport()"> Show reset channels</label>
      <label style="font-size:12px;color:#94a3b8;white-space:nowrap;" title="Failures before this date no longer count against a channel (wrong-programme ones still do). Empty counts all history.">Stats since <input id="stats-since" type="date" onchange="saveStatsSince()" style="background:#111827;border:1px solid #334155;border-radius:6px;color:#e2e8f0;padding:4px 6px;font-size:12px;"></label>
      <button class="btn btn-ghost btn-sm" onclick="resetAllChannels('reset_all')" title="Start fresh: older recordings stop counting against every channel">Reset all</button>
      <button class="btn btn-ghost btn-sm" onclick="resetAllChannels('clear_all')" title="Bring back the history of every channel you reset">Undo all resets</button>
      <input id="chreport-q" type="search" placeholder="Channel contains…" onchange="loadChannelReport()" style="width:170px;background:#111827;border:1px solid #334155;border-radius:6px;color:#e2e8f0;padding:6px 9px;font-size:12px;">
      <button class="btn btn-ghost btn-sm" onclick="loadChannelReport()">Refresh</button>
    </div>
    <div id="chreport-list" style="max-height:420px;overflow-y:auto;font-size:13px;"></div>
  </div>
  <div class="card" style="margin-top:12px;">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap;">
      <div>
        <h2 style="margin:0;">🚫 Blocked feeds</h2>
        <div style="font-size:12px;color:#64748b;margin-top:3px;">Streams that kept delivering the wrong programme are blocked for a while so they stop costing you films. What was done and what to do is listed for each.</div>
      </div>
      <button class="btn btn-ghost btn-sm" style="margin-left:auto;" onclick="loadBlockedFeeds()">Refresh</button>
    </div>
    <div id="blocked-feeds-list" style="font-size:13px;"></div>
  </div>
  <div class="card" style="margin-top:12px;">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;">
      <div>
        <h2 style="margin:0;">✂️ Commercial Review</h2>
        <div style="font-size:12px;color:#64748b;margin-top:3px;">TV episodes only: analyze a completed Plex episode and inspect possible breaks first. This does not edit or replace the Plex file.</div>
      </div>
      <button class="btn btn-ghost btn-sm" style="margin-left:auto;" onclick="loadCommercialReview()">Refresh</button>
    </div>
    <div id="commercial-review-note" style="font-size:12px;color:#94a3b8;margin-bottom:8px;"></div>
    <div id="commercial-review-empty" style="display:none;color:#64748b;font-size:13px;">No completed Plex TV episodes are available to review yet.</div>
    <div id="commercial-review-list" style="max-height:320px;overflow-y:auto;"></div>
  </div>
  <div class="card" style="margin-top:12px;">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;">
      <div>
        <h2 style="margin:0;">⚠ Incomplete Plex Copies</h2>
        <div style="font-size:12px;color:#64748b;margin-top:3px;">Files that are still more than 5% shorter than the airing they were meant to capture.</div>
      </div>
      <button class="btn btn-ghost btn-sm" style="margin-left:auto;" onclick="loadIncompletePlexCopies()">Refresh</button>
    </div>
    <div id="incomplete-plex-empty" style="display:none;color:#64748b;font-size:13px;">No incomplete Plex copies are currently flagged.</div>
    <div id="incomplete-plex-list" style="max-height:260px;overflow-y:auto;"></div>
  </div>
  <div class="card" style="margin-top:12px;">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;">
      <div>
        <h2 style="margin:0;">🧹 Abandoned Plex Transfers</h2>
        <div style="font-size:12px;color:#64748b;margin-top:3px;">Old `.part.mp4` files are failed transfer leftovers, not movies Plex can use.</div>
      </div>
      <label style="font-size:12px;color:#94a3b8;cursor:pointer;white-space:nowrap;"><input type="checkbox" id="plex-debris-select-all" onchange="toggleAllPlexDebris(this.checked)"> Select all</label>
      <button class="btn btn-sm" style="background:#1d4ed8;color:#dbeafe;" onclick="rerecordAllPlexTransferDebris(this)">↻ Re-record all</button>
      <button class="btn btn-sm" style="background:#7f1d1d;color:#fecaca;" onclick="trashSelectedPlexTransferDebris()">🗑 Clean selected</button>
      <button class="btn btn-ghost btn-sm" onclick="loadPlexTransferDebris()">Refresh</button>
    </div>
    <div id="plex-debris-empty" style="display:none;color:#64748b;font-size:13px;">No abandoned Plex transfer files found.</div>
    <div id="plex-debris-list" style="max-height:260px;overflow-y:auto;"></div>
  </div>
  <div class="card" style="margin-top:12px;">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px;">
      <div><h2 style="margin:0;">🧾 Raw FFmpeg Log Cleanup</h2><div style="font-size:12px;color:#64748b;margin-top:3px;">These are old raw logs still using space. Import archives matched logs into the database, then removes them.</div></div>
      <button class="btn btn-ghost btn-sm" style="margin-left:auto;" onclick="loadRawLogFiles()">Refresh</button>
    </div>
    <div id="raw-log-empty" style="display:none;color:#64748b;font-size:13px;">No raw FFmpeg logs are waiting to be imported.</div>
    <div id="raw-log-list" style="max-height:260px;overflow-y:auto;"></div>
  </div>
  <div class="card" style="margin-top:12px;">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px;">
      <h2 style="margin:0;">🗑 Recordings Cleanup</h2>
      <span id="rec-files-total" style="font-size:12px;color:#64748b;"></span>
      <button class="btn btn-ghost btn-sm" style="margin-left:auto;" onclick="loadRecFiles()">Refresh</button>
      <button class="btn btn-sm" id="rec-delete-btn" style="background:#7f1d1d;color:#fca5a5;display:none;" onclick="deleteSelectedRecordings()">🗑 Delete Selected</button>
      <button class="btn btn-sm" id="rec-expired-btn" style="background:#7c2d12;color:#fdba74;margin-left:6px;" onclick="showExpiredRecordings()">Delete All Expired</button>
    </div>
    <!-- Expired recordings panel -->
    <div id="rec-expired-panel" style="display:none;margin-top:12px;padding:12px;background:#0f1a2e;border-radius:8px;border:1px solid #7c2d12;">
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;">
        <span style="font-size:13px;color:#fdba74;font-weight:600;">Recordings older than <select id="rec-expired-days" onchange="loadExpiredRecordings()" style="background:#1e293b;border:1px solid #334155;color:#e2e8f0;border-radius:4px;padding:2px 6px;font-size:12px;"><option value="14" selected>14 days</option><option value="7">7 days</option><option value="30">30 days</option></select></span>
        <span id="rec-expired-total" style="font-size:12px;color:#64748b;"></span>
        <button class="btn btn-ghost btn-sm" style="margin-left:auto;" onclick="loadExpiredRecordings()">Refresh</button>
        <button onclick="closeExpiredPanel()" style="background:none;border:none;color:#64748b;cursor:pointer;font-size:16px;">✕</button>
      </div>
      <div id="rec-expired-list" style="max-height:260px;overflow-y:auto;margin-bottom:10px;"></div>
      <button class="btn btn-sm" id="rec-expired-delete-btn" style="background:#7c2d12;color:#fdba74;display:none;" onclick="deleteExpiredRecordings()">Delete All Expired</button>
    </div>
    <div id="rec-files-empty" style="display:none;color:#64748b;font-size:13px;">No recording files found.</div>
    <div id="rec-files-list" style="max-height:320px;overflow-y:auto;"></div>
  </div>
</div>

<!-- CONVERSIONS -->
<div id="pane-conversions" class="pane">
  <div class="card">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;">
      <h2 style="margin:0;">TS → MP4 Converter</h2>
      <button class="btn btn-ghost btn-sm" onclick="loadTsFiles()">Refresh</button>
    </div>
    <div id="conv-dir" style="font-size:12px;color:#333;margin-bottom:12px;"></div>
    <div id="ts-list" class="conv-list"></div>
  </div>
  <div class="card" id="conv-jobs-card" style="display:none;">
    <h2>Active Conversions</h2>
    <div id="conv-jobs" class="conv-list"></div>
  </div>
</div>

<!-- Tooltip -->
<div class="tooltip" id="tooltip">
  <div class="tt-title" id="tt-title"></div>
  <div class="tt-time" id="tt-time"></div>
  <div class="tt-desc" id="tt-desc"></div>
  <div class="tt-imdb" id="tt-imdb" style="display:none;margin-top:4px;font-size:11px;color:#fbbf24;"></div>
  <div class="tt-plex" id="tt-plex" style="display:none;margin-top:5px;padding-top:5px;border-top:1px solid #2d1f5e;font-size:10px;color:#a78bfa;font-family:monospace;"></div>
</div>

<!-- STORAGE -->
<div id="pane-planner" class="pane">
  <div id="overlap-status" class="card" style="margin-bottom:12px;padding:10px 14px;font-size:13px;display:flex;align-items:center;gap:12px;flex-wrap:wrap;">
    <span id="overlap-status-text" style="flex:1;min-width:260px;color:#94a3b8;">Checking for overlapping bookings…</span>
    <button class="btn btn-ghost btn-sm" onclick="loadOverlapStatus()" title="Look at the bookings again now (this does not move anything)">Check now</button>
    <button id="overlap-fix-btn" class="btn btn-primary btn-sm" style="display:none;" onclick="fixOverlapsNow(this)" title="Move overlapping bookings to the other connection where possible, and stop recording the ones that cannot be placed">Fix overlaps…</button>
  </div>
  <div class="card">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:12px;flex-wrap:wrap;">
      <h2 style="margin:0;">Recording planner</h2>
      <button class="btn btn-ghost btn-sm" onclick="plannerMove(-1)">◀ Day</button>
      <button class="btn btn-ghost btn-sm" onclick="plannerToday()">Today</button>
      <button class="btn btn-ghost btn-sm" onclick="plannerMove(1)">Day ▶</button>
      <input type="date" id="planner-date" onchange="loadPlanner()" style="background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#e2e8f0;padding:5px 8px;font-size:13px;">
      <label style="font-size:12px;color:#94a3b8;"><input type="checkbox" id="planner-all" onchange="loadPlanner()"> Show finished and failed too</label>
      <span id="planner-note" style="font-size:12px;color:#64748b;"></span>
    </div>
    <div id="planner-grid" style="overflow-x:auto;"></div>
    <div id="planner-detail" style="display:none;margin-top:12px;padding:12px;background:#141414;border:1px solid #2d2d2d;border-radius:8px;font-size:13px;"></div>
    <div style="font-size:11px;color:#64748b;margin-top:10px;">
      Each row is one streaming connection. Gold = film, blue = episode or other; green = recording now, grey = done, red = failed.
      A red outline means two recordings want the same connection at the same time. Click a block for details.
    </div>
  </div>
</div>

<div id="pane-storage" class="pane">
  <div class="card">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px;">
      <h2 style="margin:0;">💾 Storage</h2>
      <button class="btn btn-ghost btn-sm" style="margin-left:auto;" onclick="loadStorageTab()">Refresh</button>
    </div>
    <div id="storage-tab-list"></div>
  </div>
  <div class="card" style="margin-top:12px;">
    <h2 style="margin:0 0 14px;">⚠ Warning Thresholds</h2>
    <p style="font-size:13px;color:#64748b;margin:0 0 16px;">Set the % used at which the storage bar turns yellow or red.</p>
    <div style="display:flex;gap:24px;align-items:flex-end;flex-wrap:wrap;">
      <div>
        <label style="display:block;font-size:12px;color:#94a3b8;margin-bottom:4px;">🟡 Yellow warning at</label>
        <div style="display:flex;align-items:center;gap:6px;">
          <input id="thresh-yellow" type="number" min="1" max="99" style="width:70px;padding:6px 8px;background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#e2e8f0;font-size:14px;">
          <span style="color:#64748b;font-size:13px;">%</span>
        </div>
      </div>
      <div>
        <label style="display:block;font-size:12px;color:#94a3b8;margin-bottom:4px;">🔴 Red warning at</label>
        <div style="display:flex;align-items:center;gap:6px;">
          <input id="thresh-red" type="number" min="1" max="99" style="width:70px;padding:6px 8px;background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#e2e8f0;font-size:14px;">
          <span style="color:#64748b;font-size:13px;">%</span>
        </div>
      </div>
      <button class="btn btn-primary" onclick="saveThresholds()">Save Thresholds</button>
    </div>
    <div id="thresh-status" class="status-msg" style="margin-top:10px;"></div>
  </div>
  <div class="card" style="margin-top:12px;">
    <h2 style="margin:0 0 14px;">📁 Monitored Paths</h2>
    <p style="font-size:13px;color:#64748b;margin:0 0 16px;">These paths are read from Settings. Change them there to monitor different volumes.</p>
    <div id="storage-paths-list"></div>
    <div style="margin-top:14px;padding-top:14px;border-top:1px solid #1e293b;">
      <label style="display:block;font-size:12px;color:#94a3b8;margin-bottom:8px;">Add custom path to monitor</label>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <input id="custom-path-label" placeholder="Label (e.g. Downloads)" style="width:160px;padding:6px 8px;background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#e2e8f0;font-size:13px;">
        <input id="custom-path-val" placeholder="/path/to/folder" style="flex:1;min-width:200px;padding:6px 8px;background:#1a1a1a;border:1px solid #2d2d2d;border-radius:6px;color:#e2e8f0;font-size:13px;">
        <button class="btn btn-ghost btn-sm" onclick="addCustomPath()">+ Add</button>
      </div>
    </div>
  </div>
</div>

<!-- Settings modal -->
<div id="modal-overlay" onclick="if(event.target===this)closeSettings()">
  <div class="modal">
    <h3>⚙ Settings</h3>
    <div class="mrow"><label>Guide XML path</label>
      <input id="s-path" placeholder="/Volumes/EPG/guide/guide.xml"></div>
    <div class="mrow"><label>Guide DB path (accumulates data over time)</label>
      <input id="s-guidedb" placeholder="/Volumes/EPG/guide/guide.db"></div>
    <div class="mrow"><label>Movies.db path</label>
      <input id="s-db" placeholder="/Volumes/EPG/Movies.db"></div>
    <div class="mrow"><label>Timezone</label>
      <input id="s-tz" placeholder="America/New_York"></div>
    <div class="mrow"><label>TS input folder (source .ts files)</label>
      <input id="s-tsin" placeholder="~/Movies"></div>
    <div class="mrow"><label>MP4 output folder (Plex library)</label>
      <input id="s-tsout" placeholder="~/Movies/Converted"></div>
    <div class="mfoot">
      <button class="btn btn-ghost" onclick="closeSettings()">Cancel</button>
      <button class="btn btn-primary" onclick="saveSettings()">Save</button>
    </div>
  </div>
</div>

<script>
// ── State ─────────────────────────────────────────────────────────────────────
let _guideData = null;
let _guideWindowStart = null;   // ISO string
let _guideHours = 4;
let _chOffset = 0;
const PX_PER_MIN = 4;           // 1 min = 4px → 30min = 120px, 1hr = 240px
const CH_NAME_W  = 160;         // channel label column width in px

function _calcGuideHours() {
  // Fill available width at PX_PER_MIN; minimum 4h, maximum 12h, snap to whole hours
  const avail = window.innerWidth - CH_NAME_W - 20; // 20 for scrollbar/padding
  return Math.min(12, Math.max(4, Math.floor(avail / (PX_PER_MIN * 60))));
}
_guideHours = _calcGuideHours();

// Refetch when window is resized to a different hour count
let _lastGuideHours = _guideHours;
window.addEventListener('resize', () => {
  const h = _calcGuideHours();
  if (h !== _lastGuideHours) { _lastGuideHours = h; _guideHours = h; fetchAndRenderGuide(); }
});

// ── Clock + live status ───────────────────────────────────────────────────────
function tickClock() {
  document.getElementById('clock').textContent =
    new Date().toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', second:'2-digit'});
}
setInterval(tickClock, 1000);
tickClock();

async function refreshStatus() {
  try {
    const d = await (await fetch('/epg-web/api/status')).json();
    if (d.starting) {
      document.getElementById('live-badge').textContent = '● Server live · preparing guide…';
      return;
    }
    if (d.programmes) {
      document.getElementById('live-badge').textContent =
        d.background_loading
          ? '● Server live · current guide ready'
          : `● Server live · ${d.programmes.toLocaleString()} prog`;
    }
    if (d.background_loading) pollCompleteGuide();
  } catch(e) {}
}
setInterval(refreshStatus, 30000);
refreshStatus();

// Auto-render guide on page load; if SD is running, poll until done then render
async function autoLoad() {
  try {
    const s = await (await fetch('/epg-web/api/status')).json();
    if (s.programmes > 0) {
      await fetchAndRenderGuide();
      if (s.background_loading) pollCompleteGuide();
    } else if (s.starting) {
      setGS('Preparing the guide after restart…', '');
      setTimeout(autoLoad, 1200);
      return;
    }
  } catch(e) { console.warn('[autoLoad] status fetch failed:', e.message); return; }
  let sd;
  try {
    sd = await (await fetch('/epg-web/api/fetch-sd/status')).json();
  } catch(e) { console.warn('[autoLoad] fetch-sd/status failed:', e.message); return; }
  if (sd.running) {
    const sdEl = document.getElementById('sd-status');
    sdEl.style.display = '';
    sdEl.textContent = '📡 Fetching from Schedules Direct…';
    setSDProgress(6, 'Checking the 21-day guide refresh…');
    pollSD();
  }
}
// Restore saved guide mode before first render
(function() {
  const saved = localStorage.getItem('epg_guide_mode');
  if (saved) { const el = document.getElementById('guide-ch-mode'); if (el) el.value = saved; }
  const savedContent = localStorage.getItem('epg_guide_content');
  if (savedContent && savedContent !== 'adult') { const el = document.getElementById('guide-content-filter'); if (el) el.value = savedContent; }   // the adult view is never reopened by itself
  const hideSd = document.getElementById('hide-sd-duplicates');
  if (hideSd) hideSd.checked = localStorage.getItem('epg_hide_sd_duplicates') !== '0';
  const hideForeign = document.getElementById('hide-foreign');
  if (hideForeign) hideForeign.checked = localStorage.getItem('epg_hide_foreign') !== '0';   // on unless you switched it off
  const freeOnly = document.getElementById('free-only');
  if (freeOnly) freeOnly.checked = localStorage.getItem('epg_free_only') === '1';   // off unless you switched it on
  const plexGap = document.getElementById('plex-gap');
  if (plexGap) plexGap.checked = localStorage.getItem('epg_plex_gap') === '1';   // off unless you switched it on
  const hideAdult = document.getElementById('hide-adult');
  if (hideAdult) hideAdult.checked = localStorage.getItem('epg_hide_adult') !== '0';   // on unless you unlocked it
  renderFavoriteTeams();
})();
autoLoad();
loadStorageBar();
setInterval(loadStorageBar, 5 * 60 * 1000); // refresh every 5 min

// ── Tabs ──────────────────────────────────────────────────────────────────────
function switchTab(name) {
  const names = ['guide','recommendations','channels','247','schedule','plex-series','health','conversions','storage','planner'];
  document.querySelectorAll('.tab').forEach((t,i) =>
    t.classList.toggle('active', names[i] === name));
  document.querySelectorAll('.pane').forEach(p => p.classList.remove('active'));
  document.getElementById('pane-'+name).classList.add('active');
  if (name === 'recommendations') loadRecs();
  if (name === 'channels') loadChannels();
  if (name === '247') load247();
  if (name === 'schedule') { loadSchedule(); loadSeriesRecordings(); }
  if (name === 'plex-series') loadPlexSeries();
  if (name === 'health') { loadRecordingHealth(); loadStatsSince(); loadChannelReport(); loadBlockedFeeds(); loadCommercialReview(); loadIncompletePlexCopies(); loadPlexTransferDebris(); loadRawLogFiles(); loadRecFiles(); }
  if (name === 'conversions') { loadTsFiles(); pollConversions(); }
  if (name === 'storage') loadStorageTab();
  if (name === 'planner') loadPlanner();
}

// ── Settings ──────────────────────────────────────────────────────────────────
async function openSettings() {
  const cfg = await (await fetch('/epg-web/api/config')).json();
  document.getElementById('s-path').value    = cfg.guide_path    || '';
  document.getElementById('s-guidedb').value = cfg.guide_db_path || '';
  document.getElementById('s-db').value      = cfg.db_path       || '';
  document.getElementById('s-tz').value    = cfg.timezone   || 'America/New_York';
  document.getElementById('s-tsin').value  = cfg.ts_input   || '';
  document.getElementById('s-tsout').value = cfg.ts_output  || '';
  document.getElementById('modal-overlay').classList.add('show');
}
function closeSettings() { document.getElementById('modal-overlay').classList.remove('show'); }
async function saveSettings() {
  await post('/epg-web/api/config', {
    guide_path:    document.getElementById('s-path').value.trim(),
    guide_db_path: document.getElementById('s-guidedb').value.trim(),
    db_path:       document.getElementById('s-db').value.trim(),
    timezone:   document.getElementById('s-tz').value.trim() || 'America/New_York',
    ts_input:   document.getElementById('s-tsin').value.trim(),
    ts_output:  document.getElementById('s-tsout').value.trim(),
  });
  closeSettings();
}

// ── Guide ─────────────────────────────────────────────────────────────────────
let _qualityPoll = null;
let _completeGuidePoll = null;
function setGuideProgress(pct, text, show=true) {
  const wrap = document.getElementById('guide-progress');
  wrap.style.display = show ? '' : 'none';
  document.getElementById('guide-progress-bar').style.width = `${Math.max(0, Math.min(100, pct))}%`;
  document.getElementById('guide-progress-text').textContent = text || '';
}
async function pollCompleteGuide() {
  if (_completeGuidePoll) return;
  const check = async () => {
    try {
      const d = await (await fetch('/epg-web/api/status')).json();
      if (!d.background_loading) {
        _completeGuidePoll = null;
        setGuideProgress(100, 'Complete guide is ready.');
        setTimeout(() => { if (!_qualityPoll) setGuideProgress(0, '', false); }, 3500);
        return;
      }
      const total = Number(d.guide_total || 0);
      const done = Number(d.guide_completed || 0);
      const pct = total ? Math.max(3, Math.min(99, Math.round(done / total * 100))) : 3;
      const count = total ? ` ${done.toLocaleString()} of ${total.toLocaleString()}` : '';
      setGuideProgress(pct, `Guide is usable now — ${d.guide_phase || 'loading the rest in background'}${count}.`);
      _completeGuidePoll = setTimeout(() => { _completeGuidePoll = null; pollCompleteGuide(); }, 1200);
    } catch (e) {
      _completeGuidePoll = setTimeout(() => { _completeGuidePoll = null; pollCompleteGuide(); }, 2000);
    }
  };
  _completeGuidePoll = true;
  await check();
}
async function pollStreamQuality() {
  try {
    const status = await (await fetch('/epg-web/api/stream-quality/status')).json();
    const total = status.total || 0;
    const done = status.completed || 0;
    if (status.running || total) {
      const pct = total ? Math.round(done / total * 100) : 8;
      setGuideProgress(pct, total ? `Saving channel quality: ${done} of ${total}` : 'Starting channel-quality scan…');
    }
    if (status.running) {
      _qualityPoll = setTimeout(pollStreamQuality, 1500);
    } else if (total) {
      setGuideProgress(100, `Channel quality saved: ${done} of ${total}`);
      _qualityPoll = null;
    }
  } catch (e) { /* The guide fetch itself remains usable if status polling fails. */ }
}
async function fetchGuide() {
  const btn = document.getElementById('btn-fetch-guide');
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span> Refreshing…';
  if (_qualityPoll) { clearTimeout(_qualityPoll); _qualityPoll = null; }
  setGuideProgress(12, 'Downloading a fresh provider guide…');
  setGS('Downloading and importing the current provider guide…');
  try {
    const r = await fetch('/epg-web/api/fetch-guide', {method:'POST'});
    const d = await r.json();
    if (d.error) {
      if (d.error === 'epg_user / epg_pass not configured') { setGS('Provider guide credentials not configured on this instance.', 'info'); } else { setGS('Refresh could not get a new provider guide — the current guide is still available. '+d.error, 'err'); }
      setGuideProgress(0, '', false);
      return;
    }
    const newInfo = d.new_rows > 0 ? ` (+${d.new_rows.toLocaleString()} new)` : ' (no new rows)';
    const live = d.live_epg || {};
    const liveInfo = live.channels ? ` · ${live.channels} favourite channels refreshed live` : '';
    const source = d.provider_xml_stale ? 'Live provider listings refreshed' : 'Fresh provider guide downloaded and imported';
    setGS(`${source}: ${d.count.toLocaleString()} programmes${newInfo}${liveInfo}`, 'ok');
    setGuideProgress(100, d.provider_xml_stale
      ? 'Bulk guide was stale; current favourite-channel listings came from the live provider API.'
      : 'Fresh provider guide downloaded and imported.');
    await fetchAndRenderGuide();
    // The current on-screen window is ready now; the rest of the large guide
    // continues without pinning this Refresh button or looking like a loop.
    pollCompleteGuide();
  } catch(e) { setGS('Fetch failed: '+e.message,'err'); setGuideProgress(0, '', false); }
  finally { btn.disabled=false; btn.textContent='↻ Refresh Guide'; }
}
function setGS(msg,cls='') {
  const el=document.getElementById('guide-status');
  el.textContent=msg; el.className='status-msg '+(cls||'');
}

let _sdPoll = null;
function setSDProgress(pct, text, show=true) {
  const wrap = document.getElementById('sd-progress');
  wrap.style.display = show ? '' : 'none';
  document.getElementById('sd-progress-bar').style.width = `${Math.max(0, Math.min(100, pct))}%`;
  document.getElementById('sd-progress-text').textContent = text || '';
}
function sdProgressFromLog(log, load) {
  // Each real step of the fetch has its own place on the bar, and the long steps move it as they go.
  const text = String(log || 'Preparing the Schedule Direct fetch…');
  const lower = text.toLowerCase();
  const steps = lower.match(/(\\d+)\\s*\\/\\s*(\\d+)/);
  if (lower.startsWith('fetching program details') && steps) return 40 + Math.round(40 * (+steps[1] / Math.max(1, +steps[2])));
  if (lower.startsWith('loading the guide')) {
    return (load && load.total) ? 90 + Math.min(6, Math.round(6 * load.done / load.total)) : 90;
  }
  if (lower.startsWith('checking recurring')) return 97;
  if (lower.startsWith('done')) return 88;
  if (lower.startsWith('removed')) return 85;
  if (lower.startsWith('writing')) return 82;
  if (lower.startsWith('unique programs') || lower.startsWith('fetching program details')) return 40;
  if (lower.startsWith('fetching schedules')) return 30;
  if (lower.startsWith('total stations') || lower.startsWith('getting stations')) return 22;
  if (lower.startsWith('found') || lower.startsWith('fetching lineups')) return 14;
  if (lower.startsWith('authenticating')) return 8;
  return 18;
}
function showSDResult(s, btn) {
  const sdEl = document.getElementById('sd-status');
  if (s.running) {
    const last = s.log.length ? s.log[s.log.length - 1] : 'Preparing the Schedule Direct fetch…';
    let shown = last;
    if (s.load && s.load.total && last.toLowerCase().startsWith('loading the guide')) {
      shown = 'Loading the guide into memory: ' + s.load.done.toLocaleString() + ' of ' + s.load.total.toLocaleString() + ' listings';
    }
    sdEl.textContent = '📡 ' + shown;
    setSDProgress(sdProgressFromLog(last, s.load), shown);
    return true;
  }
  if (s.error) {
    sdEl.textContent = '❌ ' + s.error;
    sdEl.className = 'status-msg err';
    setSDProgress(0, 'Schedule Direct fetch did not finish.', false);
  } else if (s.result) {
    const r = s.result;
    sdEl.innerHTML = `✅ SD ready — ${r.inserted} new, ${r.total_loaded.toLocaleString()} total`;
    sdEl.className = 'status-msg ok';
    setSDProgress(100, 'Guide and recurring recordings are up to date.');
    fetchAndRenderGuide();
  }
  if (btn) { btn.disabled = false; btn.textContent = '📡 Fetch SD'; }
  return false;
}
function pollSD(btn=null) {
  if (_sdPoll) clearInterval(_sdPoll);
  _sdPoll = setInterval(async () => {
    try {
      const s = await (await fetch('/epg-web/api/fetch-sd/status')).json();
      if (!showSDResult(s, btn)) { clearInterval(_sdPoll); _sdPoll = null; }
    } catch (e) {
      const sdEl = document.getElementById('sd-status');
      sdEl.textContent = '❌ Could not check Schedule Direct progress: ' + e.message;
      sdEl.className = 'status-msg err';
      if (btn) { btn.disabled = false; btn.textContent = '📡 Fetch SD'; }
      clearInterval(_sdPoll); _sdPoll = null;
    }
  }, 1200);
}
async function fetchSD() {
  const btn = document.getElementById('btn-sd');
  const sdEl = document.getElementById('sd-status');
  btn.disabled = true;
  sdEl.style.display = '';
  sdEl.className = 'status-msg';
  sdEl.textContent = '📡 Starting 21-day Schedule Direct fetch…';
  setSDProgress(6, 'Contacting Schedules Direct…');
  try {
    const r = await post('/epg-web/api/fetch-sd', {days: 21});
    if (!r.ok) throw new Error(r.error || 'Could not start Schedule Direct fetch');
    pollSD(btn);
  } catch (e) {
    sdEl.textContent = '❌ ' + e.message;
    sdEl.className = 'status-msg err';
    setSDProgress(0, '', false);
    btn.disabled = false; btn.textContent = '📡 Fetch SD';
  }
}
function guideNav(hours) {
  if (!_guideWindowStart) return;
  const d = new Date(_guideWindowStart);
  d.setHours(d.getHours() + hours);
  _guideWindowStart = d.toISOString();
  fetchAndRenderGuide();
}
function guideJumpNow() {
  const btn = document.getElementById('guide-now-btn');
  if (btn && btn.disabled) return;
  if (btn) {
    btn.disabled = true;
    btn.setAttribute('aria-busy', 'true');
    btn.textContent = '⌛ Loading…';
    btn.style.color = '#fbbf24';
  }
  _guideWindowStart = new Date().toISOString();
  fetchAndRenderGuide().finally(() => {
    if (!btn) return;
    btn.disabled = false;
    btn.removeAttribute('aria-busy');
    btn.textContent = '⬤ Now';
    btn.style.color = '#22c55e';
  });
}
function guideJumpDate(value) {
  if (!value) return;
  // Constructing an explicit local midnight avoids JavaScript treating the
  // YYYY-MM-DD picker value as UTC and landing on the prior evening.
  _guideWindowStart = new Date(value + 'T00:00:00').toISOString();
  updateGuideDateButton(new Date(value + 'T00:00:00'));
  fetchAndRenderGuide();
}
function updateGuideDateButton(date) {
  const picker = document.getElementById('guide-date');
  const button = document.getElementById('guide-date-btn');
  if (picker) picker.value = date.getFullYear() + '-' + String(date.getMonth()+1).padStart(2,'0') + '-' + String(date.getDate()).padStart(2,'0');
  if (button) button.textContent = '📅 ' + date.toLocaleDateString([], {weekday:'short', month:'short', day:'numeric'});
}
function openGuideDatePicker() {
  const picker = document.getElementById('guide-date');
  if (!picker) return;
  // Chrome's native calendar is much easier to use than treating the date as text.
  if (typeof picker.showPicker === 'function') picker.showPicker();
  else { picker.style.position = 'static'; picker.style.opacity = '1'; picker.style.pointerEvents = 'auto'; picker.focus(); picker.click(); }
}
function guideJumpSaturday() {
  const current = _guideWindowStart ? new Date(_guideWindowStart) : new Date();
  const daysUntilSaturday = (6 - current.getDay() + 7) % 7 || 7;
  current.setDate(current.getDate() + daysUntilSaturday);
  current.setHours(0, 0, 0, 0);
  _guideWindowStart = current.toISOString();
  updateGuideDateButton(current);
  fetchAndRenderGuide();
}
function getFavoriteTeams() {
  try { return JSON.parse(localStorage.getItem('epg_favorite_teams') || '[]'); }
  catch (_) { return []; }
}
function renderFavoriteTeams() {
  const teams = getFavoriteTeams();
  const select = document.getElementById('favorite-team-select');
  const manage = document.getElementById('favorite-team-manage');
  if (select) {
    select.innerHTML = `<option value="">🏆 My teams</option>${teams.map(t => `<option value="${esc(t).replace(/\"/g,'&quot;')}">${esc(t)}</option>`).join('')}<option value="__manage__">Manage teams…</option>`;
    select.style.display = 'inline-block';
  }
  if (manage) manage.style.display = teams.length ? 'none' : 'inline-block';
}
function chooseFavoriteTeam(value) {
  const select = document.getElementById('favorite-team-select');
  if (select) select.value = '';
  if (value === '__manage__') return openFavoriteTeams();
  if (value) searchFavoriteTeam(value);
}
function openFavoriteTeams() {
  renderFavoriteTeamEditor();
  const overlay = document.getElementById('favorite-teams-overlay');
  overlay.style.display = 'flex';
  loadTeamSuggestions('');
  setTimeout(() => document.getElementById('favorite-team-new')?.focus(), 0);
}
function closeFavoriteTeams() { document.getElementById('favorite-teams-overlay').style.display = 'none'; }
function renderFavoriteTeamEditor() {
  const target = document.getElementById('favorite-team-list');
  if (!target) return;
  const teams = getFavoriteTeams();
  target.innerHTML = teams.length ? teams.map((team, i) => `<span style="display:inline-flex;align-items:center;gap:6px;background:#1e3a5f;color:#dbeafe;border-radius:999px;padding:5px 8px 5px 10px;font-size:13px;">${esc(team)} <button onclick="removeFavoriteTeam(${i})" title="Remove ${esc(team)}" style="background:none;border:0;color:#93c5fd;cursor:pointer;font-size:16px;line-height:1;padding:0;">×</button></span>`).join('') : '<span style="color:#64748b;font-size:13px;">No teams added yet.</span>';
}
function addFavoriteTeam() {
  const input = document.getElementById('favorite-team-new');
  const value = input?.value.trim();
  if (!value) return;
  const teams = getFavoriteTeams();
  if (!teams.some(t => t.toLowerCase() === value.toLowerCase())) teams.push(value);
  localStorage.setItem('epg_favorite_teams', JSON.stringify(teams.slice(0, 20)));
  input.value = '';
  renderFavoriteTeams(); renderFavoriteTeamEditor(); input.focus();
}
function removeFavoriteTeam(index) {
  const teams = getFavoriteTeams(); teams.splice(index, 1);
  localStorage.setItem('epg_favorite_teams', JSON.stringify(teams));
  renderFavoriteTeams(); renderFavoriteTeamEditor();
}
let _teamSuggestionTimer = null;
async function loadTeamSuggestions(query) {
  clearTimeout(_teamSuggestionTimer);
  _teamSuggestionTimer = setTimeout(async () => {
    try {
      const data = await (await fetch('/epg-web/api/sports-teams?q=' + encodeURIComponent(query || ''))).json();
      const choices = document.getElementById('favorite-team-suggestions');
      if (!choices) return;
      choices.innerHTML = (data.teams || []).map(team =>
        `<option value="${esc(team.name).replace(/\"/g,'&quot;')}">${esc(team.sport || '')}</option>`).join('');
    } catch (_) { /* The add field remains usable if the catalog is unavailable. */ }
  }, query ? 160 : 0);
}
function searchFavoriteTeam(team) {
  const input = document.getElementById('ch-filter');
  if (!input) return;
  // The provider shortens a few college teams in its matchup text.
  const guideSearch = {
    'cincinnati bearcats': 'Cincinnati',
    'kentucky wildcats': 'Kentucky',
  }[String(team).toLowerCase()] || team;
  input.value = guideSearch;
  updateSearchClear();
  onSearchInput(guideSearch);
  input.focus();
}
let _searchTimer = null, _searchSeq = 0;
function onSearchInput(val) {
  clearTimeout(_searchTimer);
  _chIdFilter = '';  // clear exact-id filter when user is typing a new search
  const dd = document.getElementById('search-dropdown');
  if (val.length < 2) { dd.style.display = 'none'; fetchAndRenderGuide(); return; }
  const seq = ++_searchSeq;
  dd.innerHTML = '<div style="padding:12px 14px;color:#94a3b8;font-size:13px;display:flex;align-items:center;gap:8px;"><span class="spin"></span> Searching the guide…</div>';
  dd.style.display = 'block';
  _searchTimer = setTimeout(async () => {
    let d;
    try {
      const r = await fetch('/epg-web/api/search?q=' + encodeURIComponent(val) + adultQuery(), {headers: adultHeaders()});
      d = await r.json();
    } catch (e) {
      if (seq === _searchSeq) dd.innerHTML = '<div style="padding:12px 14px;color:#f87171;font-size:13px;">Search could not finish. Please try again.</div>';
      return;
    }
    if (seq !== _searchSeq) return; // stale response — a newer search is in flight
    let html = '';
    if (d.channels && d.channels.length) {
      html += '<div style="padding:6px 12px;font-size:11px;color:#3b82f6;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">📺 Channels</div>';
      html += d.channels.map(c =>
        `<div class="sr" style="padding:8px 14px;cursor:pointer;font-size:13px;color:#e2e8f0;border-bottom:1px solid #1e293b;display:flex;align-items:center;justify-content:space-between;">
          <span onclick='jumpToChannel(${JSON.stringify(c.id).replace(/'/g,"\\'")},"${c.name.replace(/"/g,'&quot;')}")'style="flex:1">${esc(c.name)}</span>
          <span onclick='toggleFav(${JSON.stringify(c.id).replace(/'/g,"\\'")},this)' title="Toggle favorite" style="padding:0 4px;color:${c.fav?'#f59e0b':'#475569'};font-size:16px;">${c.fav?'★':'☆'}</span>
        </div>`
      ).join('');
    }
    if (d.programs && d.programs.length) {
      // Keep the exact search rows: a title may air simultaneously on several
      // channels, and clicking one must not reopen the first same-title row.
      window._searchProgramRows = d.programs;
      html += '<div style="padding:6px 12px;font-size:11px;color:#f59e0b;font-weight:600;text-transform:uppercase;letter-spacing:.05em;margin-top:4px;">🎬 On Now / Upcoming</div>';
      html += d.programs.map((p, index) =>
        `<div class="sr" onclick="openProg(window._searchProgramRows[${index}])" style="padding:8px 14px;cursor:pointer;border-bottom:1px solid #1e293b;display:flex;align-items:center;gap:10px;">
          <span style="font-size:12px;min-width:70px;color:${p.on_now?'#22c55e':'#94a3b8'};font-weight:${p.on_now?'600':'400'};">${esc(p.start_fmt)}</span>
          <span style="flex:1;min-width:0;font-size:13px;color:#e2e8f0;"><span>${p.matchup ? '<b style="color:#fbbf24;font-size:10px;margin-right:5px;">MATCHUP</b>' : ''}${esc(p.display_title || p.title)}</span>${p.match_detail && p.match_detail !== p.display_title ? `<small style="display:block;color:#94a3b8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px;">${esc(p.match_detail)}</small>` : ''}</span>
          <span style="font-size:11px;color:#64748b;text-align:right;">${p.has_stream ? '📡 ' : ''}${esc(p.channel_name)}</span>
        </div>`
      ).join('');
    }
    if (!html) html = '<div style="padding:12px 14px;color:#64748b;font-size:13px;">No results</div>';
    dd.innerHTML = html;
    dd.style.display = 'block';
    // hover highlight
    dd.querySelectorAll('.sr').forEach(el => {
      el.onmouseenter = () => el.style.background = '#1e293b';
      el.onmouseleave = () => el.style.background = '';
    });
  }, 250);
}
function clearSearch() {
  document.getElementById('ch-filter').value = '';
  updateSearchClear();
  document.getElementById('search-dropdown').style.display = 'none';
  _chIdFilter = '';
  _chOffset = 0; fetchAndRenderGuide();
}
function updateSearchClear() {
  const input = document.getElementById('ch-filter');
  const button = document.getElementById('ch-filter-clear');
  if (input && button) button.style.display = input.value ? '' : 'none';
}
function jumpToChannel(id, name) {
  document.getElementById('search-dropdown').style.display = 'none';
  document.getElementById('ch-filter').value = name;
  updateSearchClear();
  _chIdFilter = id;
  _chOffset = 0; fetchAndRenderGuide();
}
async function syncStreams() {
  const btn = document.getElementById('btn-sync-streams');
  const status = document.getElementById('sync-status');
  btn.disabled = true; btn.textContent = '⏳ Syncing…';
  status.style.display = ''; status.style.color = '#94a3b8';
  status.textContent = 'Fetching latest stream IDs from PrimeStreams…';
  try {
    const r = await fetch('/epg-web/api/sync-streams', {method:'POST'});
    const d = await r.json();
    if (d.error) { status.style.color='#ef4444'; status.textContent = '❌ ' + d.error; }
    else {
      const lines = d.updated.map(u => `${u.channel}: ${u.old} → ${u.new} (${u.ps_name})`);
      status.style.color = '#22c55e';
      status.innerHTML = `✅ Mapped ${d.discovered?.length || 0} guide channels directly from PrimeStreams; updated ${d.updated.length} older IDs.` +
        (d.unmatched_guide ? ` ${d.unmatched_guide} guide channels were not found at PrimeStreams.` : '') +
        (lines.length ? '<br><small style="color:#94a3b8">' + lines.join('<br>') + '</small>' : '');
    }
  } catch(e) { status.style.color='#ef4444'; status.textContent = '❌ ' + e.message; }
  btn.disabled = false; btn.textContent = '🔄 Sync Streams';
}
async function toggleFav(channelId, starEl) {
  const r = await fetch('/epg-web/api/channel/favorite', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({channel_id: channelId})});
  const d = await r.json();
  if (d.ok) {
    starEl.textContent = d.favorite ? '★' : '☆';
    starEl.style.color = d.favorite ? '#f59e0b' : '#475569';
  }
}
async function toggleGuideFav(event, channelId) {
  event.stopPropagation();
  const r = await fetch('/epg-web/api/channel/favorite', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({channel_id: channelId})
  });
  const d = await r.json();
  if (d.ok && _guideData) {
    const ch = (_guideData.channels || []).find(c => c.id === channelId);
    if (ch) ch.favorite = d.favorite;
    renderGuide();
  }
}
function focusGuideChannel(channelId, channelName) {
  _chIdFilter = channelId;
  document.getElementById('ch-filter').value = channelName;
  _chOffset = 0;
  fetchAndRenderGuide();
}
async function searchOpenProg(title, episodeTitle, seasonNum, episodeNum) {
  // Strip year suffix e.g. "Minority Report (2002)" → "Minority Report"
  const baseTitle = title.replace(/\s*\(\d{4}\)\s*$/, '').trim();
  // Build query — include episode title if available
  let url = '/epg-web/api/search?q=' + encodeURIComponent(baseTitle) + adultQuery();
  if (episodeTitle) url += '&episode=' + encodeURIComponent(episodeTitle);
  if (seasonNum)    url += '&season='  + encodeURIComponent(seasonNum);
  if (episodeNum)   url += '&ep='      + encodeURIComponent(episodeNum);
  try {
    const r = await fetch(url, {headers: adultHeaders()});
    const d = await r.json();
    const progs = (d.programs || []).filter(p => p.start_ts && p.stop_ts);
    if (progs.length) {
      // If episode info given, prefer exact episode match; fall back to first result
      let match = progs[0];
      if (episodeTitle) {
        const epNorm = episodeTitle.toLowerCase();
        const exact = progs.find(p => (p.episode_title||'').toLowerCase() === epNorm);
        if (exact) match = exact;
      }
      openProg(match);
      if (episodeTitle && !(progs.find(p => (p.episode_title||'').toLowerCase() === episodeTitle.toLowerCase()))) {
        // Warn that exact episode wasn't found — showing next available airing instead
        document.getElementById('pm-status').textContent =
          `⚠ Exact episode not found — showing next airing of "${baseTitle}"`;
        document.getElementById('pm-status').className = 'status-msg';
        document.getElementById('pm-status').style.display = '';
      }
      return;
    }
  } catch(e) {}
  // Fallback: switch to Guide tab, trigger the search dropdown
  switchTab('guide');
  const el = document.getElementById('ch-filter');
  if (el) { el.value = baseTitle; el.focus(); onSearchInput(baseTitle); }
}
// Close dropdown when clicking outside (but not when interacting with the prog modal)
document.addEventListener('click', e => {
  if (!e.target.closest('#ch-filter') &&
      !e.target.closest('#search-dropdown') &&
      !e.target.closest('#prog-modal-overlay'))
    document.getElementById('search-dropdown').style.display = 'none';
});

let _plexTitles = new Set();
let _plexEpisodes = new Set();
function _normTitle(t) {
  return (t||'').toLowerCase().replace(/[^a-z0-9 ]/g, '').replace(/\s+/g, ' ').trim();
}
// Strip trailing (YYYY) before normalizing — Plex folders have year stripped already
function _plexNorm(t) { return _normTitle((t||'').replace(/\s*\(\d{4}\)\s*$/,'')); }
let _plexYears = {};   // normalized title -> Set of the years of its Plex folders
// True when a Plex folder matches the title and, if the year is known, one folder has that year.
// The folder list is what is really on disk; this does not need the master_titles table.
function _plexHasMovie(title, year) {
  const k = _plexNorm(title);
  if (!_plexTitles.has(k)) return false;
  const years = _plexYears[k];
  const y = String(year || '').slice(0, 4);
  if (!y || !years || years.size === 0) return true;
  return years.has(y);   // a folder with no year is not assumed to be this film
}
// The title is in Plex only under a folder with no year in its name, so it may be a different film.
function _plexYearUnknown(title, year) {
  const years = _plexYears[_plexNorm(title)];
  const y = String(year || '').slice(0, 4);
  return !!(y && years && years.has('') && !years.has(y));
}
let _plexTitlesReady = false;
let _plexTitlesPromise = null;
async function loadPlexTitles() {
  try {
    const r = await fetch('/epg-web/api/plex/titles');
    const d = await r.json();
    _plexTitles = new Set((d.titles||[]).map(_normTitle));
    _plexYears = {};
    (d.movies || []).forEach(m => {
      const k = _normTitle(m.title);
      (_plexYears[k] = _plexYears[k] || new Set()).add(String(m.year || ''));
    });
    _plexTitlesReady = true;
  } catch(e) { _plexTitlesReady = true; }
}
_plexTitlesPromise = loadPlexTitles();
async function loadPlexEpisodes() {
  try {
    const r = await fetch('/epg-web/api/plex/episodes');
    const d = await r.json();
    _plexEpisodes = new Set(d.episodes || []);
  } catch(e) {}
}
const _plexEpisodesPromise = loadPlexEpisodes();

// key: channel_id+'|'+start_ts → recording status plus scheduling details
let _guideRecMap = {};
let _guideRecTitleMap = {};
async function refreshGuideRecMap() {
  try {
    const d = await (await fetch('/epg-web/api/record/status')).json();
    const m = {};
    const byTitle = {};
    for (const r of Object.values(d.recordings || {})) {
      const k = (r.channel_id||'') + '|' + Math.round(r.start_ts);
      const info = {status:(r.status||'').toLowerCase(), autoUpgrade:!!r.auto_upgrade};
      m[k] = info;
      // Provider and XMLTV channel IDs can differ for the identical airing.
      // The title/time fallback keeps its guide status visible in that case.
      byTitle[_normTitle(r.title) + '|' + Math.round(r.start_ts)] = info;
    }
    _guideRecMap = m;
    _guideRecTitleMap = byTitle;
  } catch(e) {}
}

let _progMap = {};

function showChannelWarningModal(d, proceed) {
  const old = document.getElementById('channel-warning-modal');
  if (old) old.remove();
  const o = document.createElement('div');
  o.id = 'channel-warning-modal';
  o.style.cssText = 'position:fixed;inset:0;z-index:100001;background:rgba(0,0,0,.75);display:flex;align-items:center;justify-content:center;padding:16px;';
  const when = ts => new Date(ts * 1000).toLocaleString([], {weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'});
  const alts = (d.alternatives || []).map(a => '<div style="padding:6px 0;border-bottom:1px solid #1e293b;"><div>' + esc(a.channel) + ' · ' + esc(when(a.start_ts)) + '</div>'
    + '<div style="font-size:12px;color:#94a3b8;">' + esc(a.record) + '</div></div>').join('');
  o.innerHTML = '<div style="background:#111827;border:1px solid #334155;border-radius:12px;max-width:480px;width:100%;padding:22px;color:#e2e8f0;">'
    + '<h3 style="margin:0 0 10px;color:#fcd34d;">' + esc(d.channel || 'This channel') + ' has a poor recording record</h3>'
    + '<p style="margin:0 0 10px;">' + esc((d.stats && d.stats.text) || d.error || '') + '</p>'
    + '<p style="margin:0 0 6px;color:#94a3b8;">' + esc(d.title || 'This programme') + (alts ? ' also airs on these channels with a better record:' : ': no other upcoming airing on a commercial-free channel was found.') + '</p>'
    + (alts ? '<div style="margin:0 0 14px;">' + alts + '</div>' : '<div style="margin:0 0 14px;"></div>')
    + '<div style="display:flex;gap:10px;justify-content:flex-end;">'
    + '<button class="btn btn-ghost" id="cw-wait" style="margin:0;">' + (d.can_wait_in_wanted ? 'Wait for a better channel (add to Wanted)' : 'Wait for a better channel') + '</button>'
    + '<button class="btn btn-primary" id="cw-go" style="margin:0;">Record anyway</button></div></div>';
  o.querySelector('#cw-wait').onclick = async () => {
    o.remove();
    if (!d.can_wait_in_wanted) return;
    // Waiting for a better channel means putting the film on Wanted: it records itself later, from
    // a channel with a good record.
    try {
      const r = await post('/epg-web/api/wanted', {action: 'add', title: d.wanted_title || d.title, year: d.year, type: 'movie'});
      if (r && !r.error) reportRecordResult('⭐ "' + (d.wanted_title || d.title) + '" is on Wanted. It will record from a channel with a good record.', 'ok');
      else reportRecordResult('❌ ' + ((r && r.error) || 'Could not add it to Wanted'), 'err');
    } catch (e) { reportRecordResult('❌ Could not add it to Wanted: ' + e.message, 'err'); }
  };
  o.querySelector('#cw-go').onclick = () => { o.remove(); if (typeof proceed === 'function') proceed(); };
  o.onclick = e => { if (e.target === o) o.remove(); };
  document.body.appendChild(o);
}

function showSlotFullModal(d, retry) {
  const old = document.getElementById('slot-full-modal');
  if (old) old.remove();
  const o = document.createElement('div');
  o.id = 'slot-full-modal';
  o.style.cssText = 'position:fixed;inset:0;z-index:100001;background:rgba(0,0,0,.75);display:flex;align-items:center;justify-content:center;padding:16px;';
  const items = d.conflict_items || [];
  const when = ts => new Date(ts * 1000).toLocaleString([], {weekday: 'short', hour: 'numeric', minute: '2-digit'});
  const rows = items.map((it, i) => '<div style="display:flex;justify-content:space-between;align-items:center;gap:10px;padding:7px 0;border-bottom:1px solid #1e293b;">'
    + '<div><div>' + esc(it.title) + '</div><div style="font-size:12px;color:#94a3b8;">' + esc(it.channel) + ' · ' + esc(when(it.start_ts)) + (it.running ? ' · recording now' : '') + '</div></div>'
    + '<button class="btn btn-ghost btn-sm" data-i="' + i + '" style="margin:0;white-space:nowrap;">' + (it.running ? '■ Stop' : '✕ Remove') + '</button></div>').join('');
  const list = (d.conflicts || []).map(t => '<li>' + esc(t) + '</li>').join('');
  o.innerHTML = '<div style="background:#111827;border:1px solid #334155;border-radius:12px;max-width:480px;width:100%;padding:22px;color:#e2e8f0;">'
    + '<h3 style="margin:0 0 10px;color:#fca5a5;">Cannot schedule this recording</h3>'
    + '<p style="margin:0 0 10px;">All ' + esc(d.max) + ' recording slots are already in use at that time.</p>'
    + (items.length ? '<p style="margin:0 0 4px;color:#94a3b8;">Remove one to make room, and this recording is scheduled for you:</p><div style="margin:0 0 14px;">' + rows + '</div>'
       : (list ? '<p style="margin:0 0 4px;color:#94a3b8;">Already recording or scheduled:</p><ul style="margin:0 0 14px;padding-left:20px;">' + list + '</ul>' : ''))
    + '<div id="slot-full-msg" style="margin:0 0 10px;color:#fca5a5;font-size:13px;"></div>'
    + '<button class="btn btn-primary" id="slot-full-ok" style="margin:0;">OK</button></div>';
  o.querySelector('#slot-full-ok').onclick = () => o.remove();
  o.querySelectorAll('button[data-i]').forEach(btn => {
    btn.onclick = async () => {
      const it = items[Number(btn.dataset.i)];
      const question = it.running
        ? 'Stop the recording of "' + it.title + '" that is in progress? It will not be finished.'
        : 'Remove "' + it.title + '" from the schedule?';
      if (!confirm(question)) return;
      btn.disabled = true;
      const msg = o.querySelector('#slot-full-msg');
      try {
        const r = await post('/epg-web/api/record/cancel', {id: it.id});
        if (!r.ok) { btn.disabled = false; msg.textContent = r.error || 'Could not remove it'; return; }
      } catch (e) { btn.disabled = false; msg.textContent = 'Could not remove it: ' + e.message; return; }
      o.remove();
      if (typeof refreshRecBadge === 'function') refreshRecBadge();
      if (typeof retry === 'function') retry();
    };
  });
  o.onclick = e => { if (e.target === o) o.remove(); };
  document.body.appendChild(o);
}

async function quickRecord(key, btnEl, confirmChannel=false) {
  const p = _progMap[key];
  if (!p) return;
  btnEl.textContent = '⏱';
  btnEl.className = 'rec-btn pending';
  btnEl.onclick = null;  // prevent double-click immediately
  try {
    const r = await fetch('/epg-web/api/record', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({title: p.title, channel_id: p.channel_id, channel_name: p.channel,
                            start_ts: p.start_ts, stop_ts: p.stop_ts,
                            episode_title: p.episode_title || '',
                            season_num: p.season_num, episode_num: p.episode_num,
                            ask_channel: true, confirm_channel: confirmChannel || undefined,
                            year: String(p.year || '').slice(0, 4)})
    });
    const d = await r.json();
    if (d.ok && !d.error) {
      btnEl.textContent = '⏱';
      btnEl.title = d.stopped_capture ? 'Queued. The 24/7 capture was using PrimeStreams and is being stopped to make room.' : 'Queued';
      _guideRecMap[key] = {status:'queued', autoUpgrade:false};
      refreshGuideForFilters();
    } else {
      btnEl.textContent = '⏺';
      btnEl.className = 'rec-btn';
      btnEl.onclick = e => { e.stopPropagation(); quickRecord(key, btnEl); };
      if (d.slot_full) showSlotFullModal(d, () => quickRecord(key, btnEl));
      else if (d.channel_warning) showChannelWarningModal(d, () => quickRecord(key, btnEl, true));
      else if (d.error) alert(d.error);
    }
  } catch(e) {
    btnEl.textContent = '⏺';
    btnEl.className = 'rec-btn';
    btnEl.onclick = ev => { ev.stopPropagation(); quickRecord(key, btnEl); };
  }
}

// Take a wrong or damaged Plex copy out of the library and queue a fresh recording.
async function replacePlexCopy() {
  const p = _currentProg;
  if (!p || !p.title) return;
  const year = String((p.year || _currentInfoYear || '')).slice(0, 4);
  const ok = confirm('Move the Plex copy of "' + p.title + '" aside and record a fresh one?\\n\\n'
    + 'The files are moved to a _wrong_movies folder, not deleted.');
  if (!ok) return;
  const status = document.getElementById('pm-status');
  status.className = 'status-msg';
  status.textContent = 'Moving the Plex copy aside…';
  try {
    const r = await post('/epg-web/api/plex/replace', {title: p.title, year});
    if (!r.ok) { status.className = 'status-msg err'; status.textContent = '❌ ' + (r.error || 'Failed'); return; }
    let note = 'Plex copy moved aside. ';
    if (r.queued) note += 'Recording queued on ' + r.queued.channel + ' at '
      + new Date(r.queued.start_ts * 1000).toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'}) + '.';
    else if (r.already_queued) note += 'A recording is already queued for it.';
    else if (r.added_to_wanted) note += 'No airing yet; added to your Wanted list.';
    status.className = 'status-msg ok';
    status.textContent = '✅ ' + note;
    document.getElementById('pm-plex-wrap').style.display = 'none';
    document.getElementById('pm-library-badge').style.display = 'none';
    await loadPlexTitles();
  } catch (e) { status.className = 'status-msg err'; status.textContent = '❌ ' + e.message; }
}
let _currentInfoYear = '';

async function playPlex(title) {
  const isIOS = isAppleMobile();
  if (isIOS) {
    const streamUrl = location.origin + '/epg-web/api/plex/stream?title=' + encodeURIComponent(title);
    window.location.href = 'vlc://' + streamUrl.replace(/^https?:\/\//, '');
    return;
  }
  if (playerPref() === 'vlc') { openInVlc({plex_title: title, title}); return; }
  // Play on this device, in the browser, not on the Mac mini.
  openBrowserPlayer({title, src: '/epg-web/api/plex/stream?title=' + encodeURIComponent(title), live: false});
}

// Which player the Play buttons use on this device: VLC (default) or the in-page player.
function playerPref() { return localStorage.getItem('epg_player_pref') || 'vlc'; }
function updatePlayerPrefBtn() {
  const b = document.getElementById('player-pref-btn');
  if (b) b.textContent = 'Player: ' + (playerPref() === 'vlc' ? 'VLC' : 'Browser');
}
function togglePlayerPref() {
  localStorage.setItem('epg_player_pref', playerPref() === 'vlc' ? 'browser' : 'vlc');
  updatePlayerPrefBtn();
}
// Hand a video to VLC through the EPG VLC helper app on the viewing Mac, which registers the
// epgvlc:// link type.  The server builds the address (credentials stay server-side until now).
// iPhone/iPad (including iPads whose Safari reports itself as a Mac) open VLC through vlc://;
// a Mac uses the EPG VLC helper app's epgvlc:// link.
function isAppleMobile() {
  return /iPad|iPhone|iPod/.test(navigator.userAgent)
    || (/Mac/.test(navigator.platform || navigator.userAgent) && navigator.maxTouchPoints > 1);
}
function vlcLaunchUrl(mediaUrl) {
  // VLC for iPhone/iPad: its documented "stream" action takes the address as an encoded parameter.
  return isAppleMobile() ? 'vlc-x-callback://x-callback-url/stream?url=' + encodeURIComponent(mediaUrl)
                         : 'epgvlc://play/' + encodeURIComponent(mediaUrl);
}
let _vlcNavigate = u => { window.location.href = u; };
function relayUrl(channelId) {
  return window.location.origin + '/epg-web/api/play/proxy?channel_id=' + encodeURIComponent(channelId);
}
async function openInVlc(params) {
  // On an iPhone or iPad the app must be opened straight from the tap (Chrome ignores it after a network wait),
  // and from the address this browser is already using.
  if (isAppleMobile() && params.channel_id) { _vlcNavigate(vlcLaunchUrl(relayUrl(params.channel_id))); return; }
  try {
    const r = await fetch('/epg-web/api/play/playlist.m3u?' + new URLSearchParams(params).toString());
    const text = await r.text();
    if (!r.ok) {
      let msg = 'Could not get the video address';
      try { msg = JSON.parse(text).error || msg; } catch (e) {}
      alert(msg);
      return;
    }
    const mediaUrl = text.split('\\n').map(l => l.trim()).find(l => l && l[0] !== '#');
    if (!mediaUrl) { alert('Could not get the video address'); return; }
    _vlcNavigate(vlcLaunchUrl(mediaUrl));
  } catch (e) { alert('Could not open VLC: ' + e.message); }
}
document.addEventListener('DOMContentLoaded', updatePlayerPrefBtn);

// Recording planner: one day, one row per streaming connection, blocks placed by time.
function plannerDate() {
  const el = document.getElementById('planner-date');
  if (!el.value) el.value = new Date().toLocaleDateString('en-CA');
  return el.value;
}
function plannerToday() { document.getElementById('planner-date').value = new Date().toLocaleDateString('en-CA'); loadPlanner(); }
function plannerMove(days) {
  const d = new Date(plannerDate() + 'T12:00:00');
  d.setDate(d.getDate() + days);
  document.getElementById('planner-date').value = d.toLocaleDateString('en-CA');
  loadPlanner();
}
function plannerColor(it) {
  if (it.status === 'failed' || it.status === 'error') return '#7f1d1d';
  if (it.status === 'missed') return '#52525b';
  if (it.status === 'done' || it.status === 'done_ts') return '#374151';
  if (['recording', 'converting', 'awaiting_transfer', 'transferring'].indexOf(it.status) >= 0) return '#166534';
  return it.film ? '#92400e' : '#1e3a8a';
}
function plannerPack(items) {
  const rows = [];
  items.forEach(it => {
    let r = 0;
    while (rows[r] && rows[r] > it.start_ts) r++;
    rows[r] = it.stop_ts;
    it.row = r;
  });
  return Math.max(1, rows.length);
}
let plannerItems = [];
let plannerCurrent = null;
async function plannerCall(url, body) {
  const r = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  overlapBarSoon(url);
  return r.json();
}
function plannerWhen(it) {
  const o = {weekday: 'short', hour: 'numeric', minute: '2-digit'};
  return new Date(it.start_ts * 1000).toLocaleString([], o);
}
async function plannerSelect(id) {
  const box = document.getElementById('planner-detail');
  const it = plannerItems.find(x => x.id === id);
  plannerCurrent = it || null;
  if (!it) { box.style.display = 'none'; return; }
  const queued = it.status === 'queued' || it.status === 'scheduled';
  const failed = it.status === 'failed' || it.status === 'error' || it.status === 'missed';
  const here = it.provider === 'eaglecast' ? 'Eaglecast' : 'PrimeStreams';
  const there = it.provider === 'eaglecast' ? 'PrimeStreams' : 'Eaglecast';
  let h = '<div style="font-size:15px;font-weight:700;">' + esc(it.title) + '</div>';
  h += '<div style="color:#94a3b8;margin:3px 0 8px;">' + esc(it.channel) + ' · ' + esc(plannerWhen(it)) + ' · on ' + here + ' · ' + esc(it.status) + '</div>';
  if (it.conflict) h += '<div style="color:#f87171;margin-bottom:8px;">This clashes with another recording on the same connection.</div>';
  if (it.reason) h += '<div style="color:#fca5a5;margin-bottom:8px;">' + esc(it.reason) + '</div>';
  h += '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">';
  if (queued) {
    h += '<button class="btn btn-sm" style="background:#7f1d1d;color:#fecaca;" onclick="plannerCancel()">Cancel this recording</button>';
    h += '<button class="btn btn-ghost btn-sm" onclick="plannerSwitch()">Move to ' + there + '</button>';
    h += '<button class="btn btn-ghost btn-sm" id="planner-copies-btn" style="display:none;" onclick="plannerCancelCopies()"></button>';
  }
  if (failed) h += '<button class="btn btn-sm" style="background:#1d4ed8;color:#dbeafe;" onclick="plannerRerecord()">Find re-record</button>';
  h += '<button class="btn btn-ghost btn-sm" onclick="plannerClose()">Close</button></div>';
  box.innerHTML = h;
  box.style.display = '';
  if (queued) {
    try {
      const d = await plannerCall('/epg-web/api/recording-plan/cancel-copies', {id: it.id});
      const btn = document.getElementById('planner-copies-btn');
      if (btn && plannerCurrent && plannerCurrent.id === it.id && d.ok && d.copies.length) {
        btn.textContent = 'Cancel the other ' + d.copies.length + ' booking' + (d.copies.length === 1 ? '' : 's') + ' of this';
        btn.style.display = '';
      }
    } catch (e) { /* the button just stays hidden */ }
  }
}
function plannerClose() { plannerCurrent = null; document.getElementById('planner-detail').style.display = 'none'; }
async function plannerCancel() {
  const it = plannerCurrent;
  if (!it || !confirm('Cancel "' + it.title + '" on ' + it.channel + ' (' + plannerWhen(it) + ')?')) return;
  const d = await plannerCall('/epg-web/api/record/cancel', {id: it.id});
  if (!d.ok) alert(d.error || 'Could not cancel it.');
  plannerClose();
  loadPlanner();
}
async function plannerSwitch() {
  const it = plannerCurrent;
  if (!it) return;
  const d = await plannerCall('/epg-web/api/recording-plan/switch-source', {id: it.id, provider: it.provider === 'eaglecast' ? 'primestreams' : 'eaglecast'});
  if (!d.ok) { alert(d.error || 'Could not move it.'); return; }
  plannerClose();
  loadPlanner();
}
async function plannerCancelCopies() {
  const it = plannerCurrent;
  if (!it) return;
  const d = await plannerCall('/epg-web/api/recording-plan/cancel-copies', {id: it.id});
  if (!d.ok || !d.copies.length) { alert(d.error || 'There are no other bookings of this.'); return; }
  const list = d.copies.map(c => c.channel + ' ' + new Date(c.start_ts * 1000).toLocaleString([], {weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'})).join(' | ');
  if (!confirm('Cancel ' + d.copies.length + ' other booking(s) of "' + it.title + '" and keep this one?  ' + list)) return;
  const done = await plannerCall('/epg-web/api/recording-plan/cancel-copies', {id: it.id, apply: true});
  alert('Cancelled ' + done.cancelled + '.');
  plannerClose();
  loadPlanner();
}
async function plannerRerecord() {
  const it = plannerCurrent;
  if (!it) return;
  const d = await plannerCall('/epg-web/api/recording-health/rerecord', {rec_id: it.id});
  alert(d.message || (d.ok ? 'Re-recording scheduled.' : (d.error || 'Could not find one.')));
  plannerClose();
  loadPlanner();
}

// The nightly overlap check: when it last ran and what it found, the bookings that overlap right now, and when it runs next.
async function loadOverlapStatus() {
  const text = document.getElementById('overlap-status-text');
  const card = document.getElementById('overlap-status');
  if (!text) return;
  try {
    const d = await (await fetch('/epg-web/api/recording-overlaps')).json();
    const last = d.last_check;
    const parts = [];
    if (!d.enabled) parts.push('The nightly overlap check is switched off.');
    else if (!last) parts.push('The nightly overlap check has not run yet.');
    else if (last.error) parts.push('Nightly overlap check (' + last.when + ') could not finish: ' + last.error);
    else parts.push('Nightly overlap check ran ' + last.when + ': ' + (last.overlap_count ? last.overlap_count + ' overlap' + (last.overlap_count > 1 ? 's' : '') + ' left' : 'no overlaps') + (last.moved ? ', moved ' + last.moved + ' booking' + (last.moved > 1 ? 's' : '') + ' to the other connection' : '') + ((last.dropped && last.dropped.length) ? ', not recording ' + last.dropped.map(x => x.title).join(', ') + ' (they overlapped)' : '') + '.');
    if (d.enabled) parts.push('Next: ' + d.next_check + '.');
    const now = d.overlaps || [];
    const span = d.hours >= 48 ? Math.round(d.hours / 24) + ' days' : d.hours + ' hours';
    if (now.length) {
      const first = now[0];
      parts.push('Right now ' + now.length + ' overlap' + (now.length > 1 ? 's' : '') + ' in the bookings of the next ' + span + ', the first at ' + first.when + ': ' + first.bookings.map(b => b.title).join(' and ') + ' on ' + first.provider + '.');
    } else if (d.enabled || last) {
      parts.push('No bookings overlap in the next ' + span + '.');
    }
    text.textContent = parts.join(' ');
    text.style.color = now.length ? '#fde68a' : '#94a3b8';
    card.style.borderColor = now.length ? '#b45309' : '';
    const fix = document.getElementById('overlap-fix-btn');
    if (fix) fix.style.display = now.length ? '' : 'none';
  } catch (e) { text.textContent = 'Could not read the overlap check: ' + e.message; }
}
// Fix overlapping bookings: show what would be dropped, then do it once you agree.
async function fixOverlapsNow(btn) {
  btn.disabled = true;
  try {
    const post = (body) => fetch('/epg-web/api/recording-overlaps/fix', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}).then(r => r.json());
    const report = await post({});
    const list = (report.dropped || []).map(d => d.title + ' (' + d.when + ', ' + d.provider + ')').join(String.fromCharCode(10));
    const text = report.dropped && report.dropped.length
      ? 'The bookings that overlap are first moved to the other connection where possible. If these still cannot be placed they will not be recorded, and another airing is looked for:' + String.fromCharCode(10, 10) + list + String.fromCharCode(10, 10) + 'Go ahead?'
      : 'Nothing has to be dropped. Try moving the overlapping bookings to the other connection?';
    if (!confirm(text)) return;
    const done = await post({apply: true});
    const names = (done.dropped || []).map(d => d.title).join(', ');
    alert('Moved ' + (done.moved || 0) + ' booking(s) to the other connection.' + (names ? String.fromCharCode(10) + 'Not recording: ' + names : ''));
  } catch (e) { alert('Could not fix the overlaps: ' + e.message); }
  btn.disabled = false;
  loadOverlapStatus();
  loadPlanner();
}
async function loadPlanner() {
  loadOverlapStatus();
  const box = document.getElementById('planner-grid');
  box.innerHTML = '<div class="empty">Loading…</div>';
  try {
    const d = await (await fetch('/epg-web/api/recording-plan?date=' + plannerDate() + (document.getElementById('planner-all').checked ? '&all=1' : ''))).json();
    plannerItems = d.items || [];
    if (!d.ok) { box.innerHTML = '<div class="empty">' + esc(d.error || 'Could not load') + '</div>'; return; }
    const span = d.day_end - d.day_start;
    const lanes = [['eaglecast', 'Eaglecast'], ['primestreams', 'PrimeStreams']];
    let head = '<div style="display:flex;margin-left:120px;min-width:1100px;">';
    for (let h = 0; h < 24; h++) head += '<div style="flex:1;font-size:10px;color:#64748b;border-left:1px solid #2d2d2d;padding-left:2px;">' + (h % 12 === 0 ? 12 : h % 12) + (h < 12 ? 'a' : 'p') + '</div>';
    head += '</div>';
    let html = head;
    let conflicts = 0;
    lanes.forEach(lane => {
      const items = d.items.filter(i => i.provider === lane[0]);
      const rows = plannerPack(items);
      html += '<div style="display:flex;align-items:stretch;margin-top:6px;min-width:1220px;">';
      html += '<div style="width:120px;flex:none;font-size:12px;color:#cbd5e1;padding-top:4px;">' + lane[1] + '<div style="font-size:10px;color:#64748b;">' + d.capacity[lane[0]] + ' at a time</div></div>';
      html += '<div style="position:relative;flex:1;min-width:1100px;height:' + (rows * 42 + 4) + 'px;background:#141414;border:1px solid #2d2d2d;border-radius:6px;">';
      for (let h = 1; h < 24; h++) html += '<div style="position:absolute;top:0;bottom:0;left:' + (h * 100 / 24) + '%;border-left:1px solid #1f1f1f;"></div>';
      items.forEach(it => {
        const a = Math.max(it.start_ts, d.day_start), b = Math.min(it.stop_ts, d.day_end);
        const left = (a - d.day_start) / span * 100, width = Math.max(0.4, (b - a) / span * 100);
        const t0 = new Date(it.start_ts * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
        const t1 = new Date(it.stop_ts * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
        if (it.conflict) conflicts++;
        const tip = it.title + ' · ' + it.channel + ' · ' + t0 + ' to ' + t1 + ' · ' + it.status + (it.reason ? ' · ' + it.reason : '');
        html += '<div title="' + esc(tip) + '" data-id="' + esc(it.id) + '" style="position:absolute;top:' + (2 + it.row * 42) + 'px;height:38px;left:' + left + '%;width:' + width + '%;overflow:hidden;box-sizing:border-box;'
          + 'background:' + plannerColor(it) + ';cursor:pointer;border:' + (it.conflict ? '2px solid #f87171' : '1px solid #00000066') + ';border-radius:4px;padding:2px 4px;font-size:10px;line-height:1.25;color:#f1f5f9;white-space:nowrap;cursor:default;">'
          + '<b>' + esc(it.title) + '</b><br>' + esc(it.channel) + ' ' + t0 + '</div>';
      });
      html += '</div></div>';
    });
    box.innerHTML = html;
    box.onclick = function (e) {
      const el = e.target.closest('[data-id]');
      if (el) plannerSelect(el.getAttribute('data-id'));
    };
    document.getElementById('planner-note').textContent = d.items.length + ' planned recording' + (d.items.length === 1 ? '' : 's') + (conflicts ? ' · ' + conflicts + ' clash' + (conflicts === 1 ? '' : 'es') : '');
  } catch (e) { box.innerHTML = '<div class="empty">Could not load the planner.</div>'; }
}

// Account end-date reminder (Schedules Direct, Eaglecast): shown only when one is close, hidden for the rest of the day once dismissed.
async function loadReminders() {
  try {
    const d = await (await fetch('/epg-web/api/reminders')).json();
    const due = (d.reminders || []).filter(r => r.due);
    const bar = document.getElementById('reminder-bar');
    const today = new Date().toISOString().slice(0, 10);
    if (!due.length || localStorage.getItem('epg_reminder_dismissed') === today) { bar.style.display = 'none'; return; }
    document.getElementById('reminder-text').textContent = '⏰ ' + due.map(r => r.message).join('  ·  ') + '. Renew soon.';
    bar.style.display = '';
  } catch (e) { /* a reminder is never worth an error */ }
}
function dismissReminders() {
  localStorage.setItem('epg_reminder_dismissed', new Date().toISOString().slice(0, 10));
  document.getElementById('reminder-bar').style.display = 'none';
}
document.addEventListener('DOMContentLoaded', loadReminders);

// The recorder on the Mac mini: a bar while it is not checking in (it stopped for 20 hours on Nov 29 with no sign on screen).
async function loadRecorderBar() {
  try {
    const d = await (await fetch('/epg-web/api/recorder-status')).json();
    const bar = document.getElementById('recorder-bar');
    if (d.connected && !d.paused) { bar.style.display = 'none'; return; }
    const red = d.severity === 'red';
    bar.style.background = red ? '#7f1d1d' : '#78350f';
    bar.style.color = red ? '#fecaca' : '#fde68a';
    bar.style.borderBottomColor = red ? '#b91c1c' : '#b45309';
    const heard = d.seconds_ago == null ? 'not heard from since the dashboard started'
      : 'last heard from ' + (d.seconds_ago >= 120 ? Math.round(d.seconds_ago / 60) + ' minutes' : d.seconds_ago + ' seconds') + ' ago';
    if (d.paused) {
      bar.style.background = red ? '#7f1d1d' : '#78350f'; bar.style.color = red ? '#fecaca' : '#fde68a';
      bar.style.borderBottomColor = red ? '#b91c1c' : '#b45309';
      document.getElementById('recorder-text').textContent = '⚠ The recorder is paused: ' + d.paused + '.'
        + (d.waiting ? ' ' + d.waiting + ' booking' + (d.waiting === 1 ? '' : 's') + ' in the next 12 hours will not record until it is back.' : '')
        + ' Check that the drive is connected and mounted on the Mac mini.';
      bar.style.display = '';
      return;
    }
    document.getElementById('recorder-text').textContent = '⚠ The recorder is not connected (' + heard + ').'
      + (d.waiting ? ' ' + d.waiting + ' booking' + (d.waiting === 1 ? '' : 's') + ' in the next 12 hours will not record until it is back.' : '')
      + ' Check the Mac mini: is it unlocked after a restart, and is the recorder running?';
    bar.style.display = '';
  } catch (e) { /* a status bar is never worth an error */ }
}
document.addEventListener('DOMContentLoaded', loadRecorderBar);
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadRecorderBar(); });
setInterval(loadRecorderBar, 30000);

// PrimeStreams check: a red bar while it is not working, an amber one when it works but is switched off.
async function loadPrimeStreamsBar() {
  try {
    const d = await (await fetch('/epg-web/api/primestreams')).json();
    const bar = document.getElementById('ps-bar');
    const h = d.health || {};
    if (h.state === 'ok' && d.enabled) { bar.style.display = 'none'; return; }
    if (h.state === 'ok') {
      bar.style.background = '#78350f'; bar.style.color = '#fde68a'; bar.style.borderBottomColor = '#b45309';
      document.getElementById('ps-text').textContent = 'PrimeStreams is working again but is switched off in the dashboard.';
    } else {
      bar.style.background = '#7f1d1d'; bar.style.color = '#fecaca'; bar.style.borderBottomColor = '#b91c1c';
      document.getElementById('ps-text').textContent = '⚠ ' + (h.message || 'PrimeStreams is not working.') + (d.enabled ? '' : ' (It is switched off in the dashboard.)');
    }
    bar.style.display = '';
  } catch (e) { /* a status bar is never worth an error */ }
}
document.addEventListener('DOMContentLoaded', loadPrimeStreamsBar);
setInterval(loadPrimeStreamsBar, 600000);

// Daily recording check: the last 24 hours at a glance.  Hidden for the rest of the day once dismissed, unless more recordings have failed since.
async function loadHealthBar() {
  try {
    const d = await (await fetch('/epg-web/api/recording-health/daily')).json();
    if (d.error) return;
    const bar = document.getElementById('health-bar');
    const today = new Date().toISOString().slice(0, 10);
    if (localStorage.getItem('epg_health_dismissed') === today + ':' + d.failed) { bar.style.display = 'none'; return; }
    const text = document.getElementById('health-text');
    if (d.failed) {
      const names = d.problems.slice(0, 3).map(p => p.title + ' (' + p.channel + ')').join(', ');
      text.textContent = '🔎 Last 24 hours: ' + d.done + ' recorded' + (d.minor ? ' (' + d.minor + ' with minor blips)' : '') + ', ' + d.failed + ' critical: ' + names + (d.failed > 3 ? ' and ' + (d.failed - 3) + ' more' : '');
      bar.style.background = '#7f1d1d'; bar.style.color = '#fecaca';
    } else {
      text.textContent = '🔎 Last 24 hours: ' + d.done + ' recorded' + (d.minor ? ' (' + d.minor + ' with minor blips)' : '') + ', none critical.';
      bar.style.background = '#14532d'; bar.style.color = '#bbf7d0';
    }
    bar.style.display = '';
  } catch (e) { /* a status line is never worth an error */ }
}
async function dismissHealthBar() {
  try {
    const d = await (await fetch('/epg-web/api/recording-health/daily')).json();
    localStorage.setItem('epg_health_dismissed', new Date().toISOString().slice(0, 10) + ':' + d.failed);
  } catch (e) {}
  document.getElementById('health-bar').style.display = 'none';
}
document.addEventListener('DOMContentLoaded', loadHealthBar);

// Bookings that want the same streaming connection at the same time in the next day and a half.
async function loadOverlapBar() {
  try {
    const d = await (await fetch('/epg-web/api/recording-overlaps')).json();
    const bar = document.getElementById('overlap-bar');
    const list = d.overlaps || [];
    if (!list.length) { bar.style.display = 'none'; return; }
    const first = list[0];
    const names = first.bookings.slice(0, 3).map(b => b.title).join(', ');
    document.getElementById('overlap-text').textContent = '⚠ ' + list.length + ' overlap' + (list.length > 1 ? 's' : '')
      + ' coming up: ' + first.bookings.length + ' bookings want the same ' + first.provider + ' connection at once ('
      + first.when + '): ' + names + '. Only one can record.';
    bar.style.display = '';
  } catch (e) { /* a status line is never worth an error */ }
}
document.addEventListener('DOMContentLoaded', loadOverlapBar);
// Keep the bar in step with what you do: look again right after anything that books, cancels or moves a recording,
// when you come back to this tab, and every minute (it used to be every 10, so a cancelled booking kept showing).
function overlapBarSoon(url) {
  if (/record/.test(String(url || ''))) { setTimeout(loadOverlapBar, 1500); refreshGuideForFilters(); }
}
// With Only what I can record (or Not in Plex) ticked, the grid is filtered by the server, so a booking, a cancel or a
// move changes which airings qualify: fetch the guide again a moment after one (once for a burst), when you come back
// to the tab, and every five minutes while you look at it.  Nothing happens when neither box is ticked.
let _guideFilterTimer = null;
function guideFiltersOn() {
  const free = document.getElementById('free-only'), gap = document.getElementById('plex-gap');
  return !!((free && free.checked) || (gap && gap.checked));
}
function guideTabVisible() {
  const pane = document.getElementById('pane-guide');
  return !!pane && pane.offsetParent !== null && !document.hidden;
}
function refreshGuideForFilters() {
  if (!guideFiltersOn()) return;
  clearTimeout(_guideFilterTimer);
  _guideFilterTimer = setTimeout(() => { if (guideFiltersOn() && guideTabVisible()) fetchAndRenderGuide(); }, 1500);
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshGuideForFilters(); });
setInterval(() => { if (guideFiltersOn() && guideTabVisible()) fetchAndRenderGuide(); }, 300000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadOverlapBar(); });
setInterval(loadOverlapBar, 60000);

// How often recordings on each channel worked over the last 30 days: a warning beside a channel when you pick it to record.
window._chReliability = {};
async function loadChannelReliability() {
  try {
    const d = await (await fetch('/epg-web/api/recording-health/channels')).json();
    window._chReliability = d.channels || {};
  } catch (e) { /* the warning is optional */ }
}
function reliabilityText(s) {
  const total = s.done + s.failed;
  if (s.level === 'good') return '✓ ' + s.done + ' of ' + total + ' recordings worked (30 days)';
  return '⚠ Only ' + s.done + ' of ' + total + ' recordings worked (30 days)' + (s.top_reason ? ', mostly ' + s.top_reason : '');
}
function reliabilityColor(s) { return s.level === 'bad' ? '#f87171' : s.level === 'warn' ? '#fbbf24' : '#4ade80'; }
function reliabilityBadge(channelId) {
  const s = window._chReliability[channelId];
  if (!s || s.level === 'unknown') return '';
  return ' <span style="color:' + reliabilityColor(s) + ';font-size:11px;">' + esc(reliabilityText(s)) + '</span>';
}
function showReliability(channelId) {
  const el = document.getElementById('pm-reliability');
  if (!el) return;
  const s = window._chReliability[channelId];
  if (!s || s.level === 'unknown') { el.style.display = 'none'; return; }
  el.style.color = reliabilityColor(s);
  el.textContent = reliabilityText(s) + (s.level === 'good' ? '' : '. A failed recording never goes into Plex and stays on Wanted to be tried again.');
  el.style.display = '';
}
document.addEventListener('DOMContentLoaded', loadChannelReliability);
setInterval(loadChannelReliability, 10 * 60 * 1000);
setInterval(loadHealthBar, 30 * 60 * 1000);

// Adult-content lock.  The server decides; this only collects the password and carries the token it hands back.
let _adultMode = 'unlock';
function adultToken() { return sessionStorage.getItem('epg_adult_token') || ''; }
function adultHeaders() { const t = adultToken(); return t ? {'X-Adult-Token': t} : {}; }
function adultQuery() { return document.getElementById('hide-adult').checked ? '' : '&hide_adult=0'; }
async function onAdultToggle(box) {
  if (box.checked) {                                   // hide again: forget the unlock
    try { await fetch('/epg-web/api/adult/lock', {method: 'POST', headers: adultHeaders()}); } catch (e) {}
    sessionStorage.removeItem('epg_adult_token');
    localStorage.setItem('epg_hide_adult', '1');
    fetchAndRenderGuide();
    return;
  }
  let st = {password_set: false, unlocked: false};
  try { st = await (await fetch('/epg-web/api/adult', {headers: adultHeaders()})).json(); } catch (e) {}
  if (!st.password_set || st.unlocked) {
    localStorage.setItem('epg_hide_adult', '0');
    fetchAndRenderGuide();
    return;
  }
  box.checked = true;                                  // stay hidden until the password is right
  showAdultModal('unlock');
}
function showAdultModal(mode) {
  _adultMode = mode;
  const has = (id) => document.getElementById(id);
  has('adult-modal-msg').textContent = '';
  ['adult-pw-current', 'adult-pw-main', 'adult-pw-confirm'].forEach(id => { has(id).value = ''; });
  has('adult-pw-current').style.display = 'none';
  has('adult-pw-confirm').style.display = 'none';
  has('adult-remove-btn').style.display = 'none';
  has('admin-change-btn').style.display = 'none';
  has('admin-lock-btn').style.display = 'none';
  has('adult-pw-main').style.display = '';
  // Tell the Passwords app whether this is the existing password to fill, or a new one to suggest and save.
  has('adult-pw-main').setAttribute('autocomplete', mode === 'unlock' ? 'current-password' : 'new-password');
  if (mode === 'menu') {
    has('adult-modal-title').textContent = 'Admin';
    has('adult-modal-help').textContent = 'Admin is unlocked in this browser tab. It locks again when you close the tab, press Lock admin, or the dashboard restarts.';
    has('adult-pw-main').style.display = 'none';
    has('admin-change-btn').style.display = '';
    has('admin-lock-btn').style.display = '';
    has('adult-modal').style.display = 'flex';
    return;
  }
  if (mode === 'unlock') {
    has('adult-modal-title').textContent = 'Admin';
    has('adult-modal-help').textContent = 'Enter the admin password. Admin stays unlocked in this browser tab until you press Lock admin or close the tab.';
    has('adult-pw-main').placeholder = 'Password';
    has('adult-modal').style.display = 'flex';
    has('adult-pw-main').focus();
    return;
  }
  fetch('/epg-web/api/adult', {headers: adultHeaders()}).then(r => r.json()).then(st => {
    const set = !!st.password_set;
    has('adult-modal-title').textContent = set ? 'Change the admin password' : 'Set an admin password';
    has('adult-modal-help').textContent = set
      ? 'Enter the current password and a new one.'
      : 'Admin keeps the adult controls out of sight and locked. Choose a password of at least 4 characters.';
    has('adult-pw-main').placeholder = 'New password';
    has('adult-pw-confirm').style.display = '';
    has('adult-pw-current').style.display = set ? '' : 'none';
    has('adult-remove-btn').style.display = set ? '' : 'none';
    has('adult-modal').style.display = 'flex';
    (set ? has('adult-pw-current') : has('adult-pw-main')).focus();
  });
}
// Admin mode: the adult controls exist in the page only while this tab has an admin session.
function setAdminMode(on) {
  const controls = document.getElementById('adult-controls');
  if (controls) controls.style.display = on ? '' : 'none';
  const btn = document.getElementById('admin-btn');
  if (btn) { btn.textContent = on ? 'Admin ✓' : 'Admin'; btn.style.opacity = on ? '1' : '.55'; }
  const view = document.getElementById('guide-content-filter');
  if (!view) return;
  const existing = Array.from(view.options).find(o => o.value === 'adult');
  if (on && !existing) {
    const option = document.createElement('option');
    option.value = 'adult';
    option.textContent = '🔞 Adult only';
    view.appendChild(option);
  }
  if (!on && existing) {
    if (view.value === 'adult') { view.value = 'all'; localStorage.setItem('epg_guide_content', 'all'); }
    existing.remove();
  }
}
async function onAdminButton() {
  let st = {password_set: false, unlocked: false};
  try { st = await (await fetch('/epg-web/api/adult', {headers: adultHeaders()})).json(); } catch (e) {}
  if (st.unlocked) { showAdultModal('menu'); return; }
  showAdultModal(st.password_set ? 'unlock' : 'set');
}
async function lockAdmin() {
  try { await fetch('/epg-web/api/adult/lock', {method: 'POST', headers: adultHeaders()}); } catch (e) {}
  sessionStorage.removeItem('epg_adult_token');
  document.getElementById('hide-adult').checked = true;
  localStorage.setItem('epg_hide_adult', '1');
  setAdminMode(false);
  closeAdultModal();
  fetchAndRenderGuide();
}
function setHiddenCounts(counts) {
  const c = counts || {};
  const put = (id, n) => { const el = document.getElementById(id); if (el) el.textContent = n ? '(' + n + ')' : ''; };
  put('hidden-count-foreign', c.non_english);
  put('hidden-count-adult', c.adult);
}
function closeAdultModal() {
  document.getElementById('adult-modal').style.display = 'none';
  const view = document.getElementById('guide-content-filter');
  if (view && view.value === 'adult' && !adultToken()) {          // cancelled out of the password box: leave the adult view
    view.value = 'all';
    localStorage.setItem('epg_guide_content', 'all');
    fetchAndRenderGuide();
  }
  ['adult-pw-current', 'adult-pw-main', 'adult-pw-confirm'].forEach(id => { document.getElementById(id).value = ''; });
}
async function adultPost(path, body) {
  const r = await fetch('/epg-web/api/adult' + path, {method: 'POST', headers: Object.assign({'Content-Type': 'application/json'}, adultHeaders()), body: JSON.stringify(body)});
  let d = {};
  try { d = await r.json(); } catch (e) {}
  return d;
}
async function submitAdultModal() {
  const msg = document.getElementById('adult-modal-msg');
  const main = document.getElementById('adult-pw-main').value;
  if (_adultMode === 'unlock') {
    const d = await adultPost('/unlock', {password: main});
    if (!d.ok) { msg.textContent = d.error || 'That did not work.'; return; }
    if (d.token) sessionStorage.setItem('epg_adult_token', d.token);
    setAdminMode(true);                                 // the adult controls appear; adult itself stays hidden until you untick it
    closeAdultModal();
    fetchAndRenderGuide();
    return;
  }
  if (main !== document.getElementById('adult-pw-confirm').value) { msg.textContent = 'The two passwords do not match.'; return; }
  const first = document.getElementById('adult-pw-current').style.display === 'none';     // no password existed yet
  const d = await adultPost('/password', {current: document.getElementById('adult-pw-current').value, new: main});
  if (!d.ok) { msg.textContent = d.error || 'That did not work.'; return; }
  sessionStorage.removeItem('epg_adult_token');
  document.getElementById('hide-adult').checked = true;
  localStorage.setItem('epg_hide_adult', '1');
  setAdminMode(false);
  if (first) {                                           // a brand new password: sign this tab straight in
    const u = await adultPost('/unlock', {password: main});
    if (u.ok && u.token) { sessionStorage.setItem('epg_adult_token', u.token); setAdminMode(true); }
  }
  closeAdultModal();
  fetchAndRenderGuide();
}
async function removeAdultPassword() {
  const msg = document.getElementById('adult-modal-msg');
  const d = await adultPost('/password', {current: document.getElementById('adult-pw-current').value, new: ''});
  if (!d.ok) { msg.textContent = d.error || 'Enter the current password first.'; return; }
  sessionStorage.removeItem('epg_adult_token');
  setAdminMode(false);
  closeAdultModal();
}
(async function initAdultSwitch() {                    // a password is set and this tab has not unlocked it: stay hidden
  try {
    const st = await (await fetch('/epg-web/api/adult', {headers: adultHeaders()})).json();
    if (st.password_set && !st.unlocked) {
      document.getElementById('hide-adult').checked = true;
      localStorage.setItem('epg_hide_adult', '1');
    }
    setAdminMode(!!st.unlocked);                         // controls are in the page only for an unlocked admin tab
  } catch (e) {}
})();
setInterval(loadReminders, 30 * 60 * 1000);
updatePlayerPrefBtn();

// In-browser player overlay: plays on whichever device the browser is on.
function closeBrowserPlayer() {
  const o = document.getElementById('browser-player');
  if (!o) return;
  const v = o.querySelector('video');
  if (o._mpegts) { try { o._mpegts.destroy(); } catch (e) {} }
  if (v) { v.pause(); v.removeAttribute('src'); v.load(); }
  o.remove();
}
function _loadMpegts() {
  if (window.mpegts) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = 'https://cdn.jsdelivr.net/npm/mpegts.js@1.7.3/dist/mpegts.js';
    s.onload = resolve;
    s.onerror = () => reject(new Error('Could not load the player library'));
    document.head.appendChild(s);
  });
}
async function openBrowserPlayer({title, src, live, vlcChannelId}) {
  closeBrowserPlayer();
  const o = document.createElement('div');
  o.id = 'browser-player';
  o.style.cssText = 'position:fixed;inset:0;z-index:100000;background:rgba(0,0,0,.92);display:flex;flex-direction:column;align-items:center;justify-content:center;padding:12px;';
  o.innerHTML = '<div style="width:100%;max-width:1100px;display:flex;justify-content:space-between;align-items:center;color:#e2e8f0;margin-bottom:8px;">'
    + '<strong></strong><span><button class="btn btn-ghost btn-sm bp-m3u" style="margin:0 8px 0 0;display:none;">Open in VLC</button>'
    + '<button class="btn btn-ghost btn-sm bp-vlc" style="margin:0 8px 0 0;display:none;">Copy address</button>'
    + '<button class="btn btn-ghost btn-sm bp-close" style="margin:0;">✕ Close</button></span></div>'
    + '<video controls autoplay playsinline style="width:100%;max-width:1100px;max-height:80vh;background:#000;"></video>'
    + '<div class="bp-msg" style="color:#fca5a5;margin-top:8px;"></div>';
  o.querySelector('strong').textContent = title || '';
  o.querySelector('.bp-close').onclick = closeBrowserPlayer;
  const msg = o.querySelector('.bp-msg');
  if (vlcChannelId) {
    // VLC on this device reconnects through provider hiccups that stop the in-page player.
    const vlcBtn = o.querySelector('.bp-vlc');
    vlcBtn.style.display = '';
    vlcBtn.textContent = 'Copy address';
    const m3uBtn = o.querySelector('.bp-m3u');
    m3uBtn.style.display = '';
    m3uBtn.onclick = () => {
      const v3 = o.querySelector('video');
      if (v3) v3.pause();
      openInVlc({channel_id: vlcChannelId, title: title || ''});
      msg.style.color = '#86efac';
      msg.textContent = 'Opening in VLC… (needs the EPG VLC helper app installed on this Mac)';
    };
    vlcBtn.onclick = async () => {
      try {
        const r = await fetch('/epg-web/api/play/stream-url?channel_id=' + encodeURIComponent(vlcChannelId));
        const d = await r.json();
        if (!d.ok) { msg.textContent = d.error || 'Could not get the stream address'; return; }
        const v2 = o.querySelector('video');
        if (v2) v2.pause();
        let box = o.querySelector('.bp-addr');
        if (!box) {
          box = document.createElement('input');
          box.className = 'bp-addr';
          box.readOnly = true;
          box.style.cssText = 'width:100%;max-width:1100px;margin-top:8px;padding:6px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;';
          o.appendChild(box);
        }
        box.value = d.url;
        box.select();
        let copied = false;
        try { copied = document.execCommand('copy'); } catch (e) {}
        msg.style.color = '#86efac';
        msg.textContent = (copied ? 'Address copied. ' : 'Copy the address above. ')
          + 'In VLC press Cmd+N (File, Open Network), paste it, then click Open.';
      } catch (e) { msg.textContent = 'Could not get the stream address: ' + e.message; }
    };
  }
  document.body.appendChild(o);
  const v = o.querySelector('video');
  let retried = false;
  v.onerror = () => {
    if (!live && !retried && src.indexOf('/plex/stream') >= 0) {
      // The file will not decode as-is; ask the server to re-encode it.
      retried = true;
      msg.style.color = '#fcd34d';
      msg.textContent = 'Converting for this browser… playback starts in a few seconds.';
      v.src = src + '&transcode=1';
      v.play().catch(() => {});
      return;
    }
    msg.style.color = '#fca5a5';
    msg.textContent = 'This browser cannot play this video format.';
  };
  if (!live) { v.src = src; return; }
  try {
    await _loadMpegts();
    if (!mpegts.getFeatureList().mseLivePlayback) throw new Error('This browser cannot play live streams');
    const player = mpegts.createPlayer({type: 'mpegts', isLive: true, url: src});
    o._mpegts = player;
    player.attachMediaElement(v);
    player.load();
    player.on(mpegts.Events.ERROR, () => { msg.textContent = 'Live stream failed to play in this browser.'; });
    v.play().catch(() => {});
  } catch (e) { msg.textContent = e.message; }
}

let _chIdFilter = '';
let _guideFetchId = 0;
async function fetchAndRenderGuide() {
  const requestId = ++_guideFetchId;
  const params = new URLSearchParams();
  if (_guideWindowStart) params.set('start', _guideWindowStart);
  params.set('hours', _guideHours);
  const ch = document.getElementById('ch-filter').value.trim();
  if (_chIdFilter) params.set('ch_id', _chIdFilter);
  else if (ch) params.set('ch', ch);
  const mode = document.getElementById('guide-ch-mode').value;
  const content = document.getElementById('guide-content-filter').value;
  if (mode === 'eagle_live_sports') {
    fetchAndRenderEaglecastLiveSports(requestId);
    return;
  }
  document.getElementById('eagle-live-catalog').style.display = 'none';
  if (mode === 'fav')   params.set('fav',   '1');
  if (mode === 'movie') params.set('movie', '1');
  if (mode === 'ps')    params.set('ps',    '1');
  if (mode === 'eagle') params.set('eagle', '1');
  if (mode === 'eagle_movie') params.set('eagle_movie', '1');
  if (mode === 'ps_episode') params.set('ps_episode', '1');
  if (mode === 'sd')    params.set('sd',    '1');
  if (content !== 'all') params.set('content', content);
  const zipWrap = document.getElementById('local-zip-wrap');
  if (zipWrap) zipWrap.style.display = content === 'local' ? 'inline' : 'none';
  if (content === 'local') {
    const zipBox = document.getElementById('local-zip');
    if (zipBox && !zipBox.value) zipBox.value = localStorage.getItem('epg_local_zip') || '45202';
    if (zipBox) params.set('local_zip', zipBox.value.trim());
  }
  if (!document.getElementById('hide-sd-duplicates').checked) params.set('hide_sd', '0');
  if (document.getElementById('hide-foreign').checked) params.set('hide_foreign', '1');
  if (document.getElementById('free-only') && document.getElementById('free-only').checked) params.set('free', '1');
  if (document.getElementById('plex-gap') && document.getElementById('plex-gap').checked) params.set('plex_gap', '1');
  if (!document.getElementById('hide-adult').checked) params.set('hide_adult', '0');
  params.set('ch_offset', _chOffset);
  try {
    // Draw the guide as soon as its own response arrives.  Plex badges and
    // recording dots are useful extras, but a NAS lookup must never hold the
    // visible programme grid hostage.
    const r = await fetch('/epg-web/api/guide?' + params, {headers: adultHeaders()});
    const d = await r.json();
    if (d.adult_locked) { showAdultModal('unlock'); return; }
    if (d.error) { setGS(d.error,'err'); return; }
    if (requestId !== _guideFetchId) return;
    setHiddenCounts(d.hidden_counts);
    const gapNote = document.getElementById('plex-gap-note');
    if (gapNote) gapNote.textContent = (document.getElementById('plex-gap') && document.getElementById('plex-gap').checked && d.plex_unchecked)
      ? '(' + d.plex_unchecked + ' film' + (d.plex_unchecked === 1 ? '' : 's') + ' in Plex still being compared; refresh in a moment)' : '';
    _guideData = d;
    if (!_guideWindowStart) _guideWindowStart = d.window_start;
    renderGuide();
    // Update channel page nav
    const total = d.total_channels || 0;
    const offset = d.ch_offset || 0;
    const cap = 200;
    const pageEl = document.getElementById('ch-page-info');
    const prevEl = document.getElementById('ch-page-prev');
    const nextEl = document.getElementById('ch-page-next');
    if (pageEl) {
      const from = total ? offset + 1 : 0;
      const to   = Math.min(offset + cap, total);
      pageEl.textContent = total > cap ? `Channels ${from}–${to} of ${total}` : '';
      prevEl.style.display = offset > 0 ? '' : 'none';
      nextEl.style.display = offset + cap < total ? '' : 'none';
    }

    // Complete the small optional indexes after the grid is already visible,
    // then repaint only if this is still the guide window the user is viewing.
    const plexWork = (!_plexTitlesReady && _plexTitlesPromise)
      ? _plexTitlesPromise : loadPlexTitles();
    Promise.all([plexWork, _plexEpisodesPromise || Promise.resolve()]).then(() => {
      if (requestId !== _guideFetchId) return;
      renderGuide();
      updatePlexQuality();
    }).catch(() => {});
    refreshGuideRecMap().then(() => {
      if (requestId === _guideFetchId) renderGuide();
    });
  } catch(e) { setGS('Failed: '+e.message,'err'); }
}

async function fetchAndRenderEaglecastLiveSports(requestId) {
  const catalog = document.getElementById('eagle-live-catalog');
  const wrap = document.getElementById('guide-wrap');
  catalog.style.display = 'none';
  wrap.style.display = 'block';
  document.getElementById('guide-window').textContent = 'Live Eaglecast sports — all feeds';
  updateGuideDateButton(new Date());
  document.getElementById('guide-inner').innerHTML = '<div style="padding:24px;color:#94a3b8;">Loading Eaglecast sports feeds…</div>';
  try {
    const r = await fetch('/epg-web/api/eaglecast/live-sports');
    const d = await r.json();
    if (requestId !== _guideFetchId) return;
    if (!r.ok || d.error) throw new Error(d.error || 'Could not load live sports');
    const query = document.getElementById('ch-filter').value.trim().toLowerCase();
    const items = (d.items || []).filter(item => !query || item.name.toLowerCase().includes(query));
    const now = Date.now() / 1000;
    const hours = _guideHours || 4;
    const wsTs = Math.floor(now / 1800) * 1800;
    const weTs = wsTs + hours * 3600;
    const totalPx = hours * 60 * PX_PER_MIN;
    let timeHTML = `<div class="time-header"><div class="ch-name-hdr"></div>`;
    for (let t = wsTs; t < weTs; t += 1800) {
      timeHTML += `<div class="time-slot" style="width:${30*PX_PER_MIN}px;">${new Date(t*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'})}</div>`;
    }
    timeHTML += '</div>';
    const rows = items.map(item => {
      const channelId = 'eaglecast-live:' + item.stream_id;
      const playing = !!_activeStreams[channelId];
      const eagleBusy = (d.busy_with || []).length > 0;
      const action = playing
        ? `<button class="btn btn-ghost btn-sm" onclick="event.stopPropagation();stopStream('${channelId}')">■ Stop</button>`
        : eagleBusy
          ? `<span style="color:#fbbf24;font-size:12px;" title="${esc((d.busy_with || []).join(', '))}">🦅 Eaglecast — in use by a recording</span>`
          : `<button class="btn btn-primary btn-sm" onclick="event.stopPropagation();playEaglecastLiveSport('${item.stream_id}')">▶ Play</button>`;
      return `<div class="guide-row">
        <div class="ch-name" title="${esc(item.name)} — Eaglecast live-only" style="display:flex;align-items:center;">🦅&nbsp;<span class="ch-name-label">${esc(item.name)}</span></div>
        <div class="prog-row" style="width:${totalPx}px;">
          <div class="now-line" style="left:0;"></div>
          <div class="prog-block now cat-sports" style="left:0;width:${totalPx-2}px;cursor:default;">
            <div class="prog-row-top"><span class="cat-badge">LIVE</span><span class="prog-title">${esc(item.name)}</span><span style="margin-left:8px;color:#94a3b8;font-size:11px;">Live-only · no guide schedule</span><span style="margin-left:auto;padding-right:6px;">${action}</span></div>
          </div>
        </div>
      </div>`;
    }).join('');
    document.getElementById('guide-inner').innerHTML = rows
      ? timeHTML + rows
      : '<div style="padding:18px;color:#94a3b8;">No live sports feeds match that search.</div>';
  } catch (e) {
    if (requestId === _guideFetchId) document.getElementById('guide-inner').innerHTML = `<div class="status-msg err">❌ ${esc(e.message)}</div>`;
  }
}

function playEaglecastLiveSport(streamId, name) {
  if (playerPref() === 'vlc') { openInVlc({eaglecast_id: streamId, title: name || 'Eaglecast live'}); return; }
  openBrowserPlayer({
    title: name || 'Eaglecast live',
    src: '/epg-web/api/play/eaglecast-proxy?stream_id=' + encodeURIComponent(streamId),
    live: true
  });
}
function chPagePrev() { _chOffset = Math.max(0, _chOffset - 200); fetchAndRenderGuide(); }
function chPageNext() { _chOffset += 200; fetchAndRenderGuide(); }
function renderGuide() {
  if (!_guideData) return;
  _progMap = {};
  const d = _guideData;
  const guideMode = document.getElementById('guide-ch-mode').value;
  // In either Eaglecast-only view the source is already obvious from the
  // filter, so repeating an EC badge on every programme only adds clutter.
  const showEagleBadges = guideMode !== 'eagle' && guideMode !== 'eagle_movie';
  const wsTs = d.window_start_ts;
  const weTs = d.window_end_ts;
  const totalMins = (weTs - wsTs) / 60;
  const totalPx   = totalMins * PX_PER_MIN;
  const nowTs     = Date.now() / 1000;

  // Window label
  const ws = new Date(d.window_start);
  const we = new Date(d.window_end);
  document.getElementById('guide-window').textContent =
    ws.toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'})
    + ' – ' + we.toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'});
  updateGuideDateButton(ws);

  // Channels already filtered server-side
  const channels = d.channels;
  // The server supplies a separate source list as well as a per-program field.
  // Using the list makes the Eagle marker robust across duplicate XMLTV rows.
  const eaglecastChannels = new Set(d.eaglecast_channel_ids || []);

  // Build time header
  let timeHTML = `<div class="time-header"><div class="ch-name-hdr"></div>`;
  for (let t = wsTs; t < weTs; t += 1800) {
    const lbl = new Date(t*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
    timeHTML += `<div class="time-slot" style="width:${30*PX_PER_MIN}px;">${lbl}</div>`;
  }
  timeHTML += '</div>';

  // Now-line offset
  const nowOffPx = Math.max(0, Math.min(totalPx, (nowTs - wsTs)/60 * PX_PER_MIN));

  // Build rows
  let rowsHTML = '';
  let favoriteGroup = '';
  for (const ch of channels) {
    const reliability = ch.reliability || {};
    const reliabilityLevel = reliability.level || '';
    const reliabilityText = reliabilityLevel
      ? `${reliability.label}: ${reliability.ok || 0} completed, ${reliability.failed || 0} failed in the last 30 days`
      : 'No recent recording history for this channel';
    const reliabilityIcon = reliabilityLevel === 'reliable' ? '●'
      : reliabilityLevel === 'warning' ? '●' : reliabilityLevel === 'suspect' ? '●' : '';
    if (ch.favorite_group && ch.favorite_group !== favoriteGroup) {
      favoriteGroup = ch.favorite_group;
      rowsHTML += `<div class="guide-row" style="background:#111827;border-top:1px solid #334155;">
        <div class="ch-name" style="width:160px;color:#fbbf24;font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;">${esc(favoriteGroup)}</div>
        <div style="width:${totalPx}px;"></div>
      </div>`;
    }
    const chProgs = d.programmes.filter(p => p.channel_id === ch.id);
    let progHTML = `<div class="prog-row" style="width:${totalPx}px;">`;
    // now line
    if (nowTs > wsTs && nowTs < weTs) {
      progHTML += `<div class="now-line" style="left:${nowOffPx}px;"></div>`;
    }
    if (ch.no_data && chProgs.length === 0) {
      progHTML += `<div class="prog-block" style="left:0;width:${totalPx - 2}px;opacity:0.35;font-style:italic;cursor:default;background:#555;">No guide data</div>`;
    }
    for (const p of chProgs) {
      const pStart = Math.max(p.start_ts, wsTs);
      const pEnd   = Math.min(p.stop_ts,  weTs);
      const left   = (pStart - wsTs) / 60 * PX_PER_MIN;
      const width  = Math.max(2, (pEnd - pStart) / 60 * PX_PER_MIN - 2);
      const isNow  = p.start_ts <= nowTs && p.stop_ts > nowTs;
      const pd = JSON.stringify(p).replace(/'/g, "\\'");
      // With the airing's year known, only a Plex copy of that year counts.
      const hasPlex   = p.year ? _plexHasMovie(p.title, p.year) : _plexTitles.has(_plexNorm(p.title));
      const plexEpisodeKey = (p.season_num != null && p.episode_num != null)
        ? `${_normTitle(p.title).replace(/\s/g,'')}|${p.season_num}|${p.episode_num}` : '';
      const hasPlexEpisode = !!plexEpisodeKey && _plexEpisodes.has(plexEpisodeKey);
      const recKey    = (p.channel_id||'') + '|' + Math.round(p.start_ts);
      const recInfo   = _guideRecMap[recKey] ||
                        _guideRecTitleMap[_normTitle(p.title) + '|' + Math.round(p.start_ts)] || {};
      const recSt     = recInfo.status || '';
      const isRecording = recSt === 'recording';
      const isScheduled = recSt === 'queued' || recSt === 'scheduled' || recSt === 'to_record';
      const recKey2   = (p.channel_id||'') + '|' + Math.round(p.start_ts);
      _progMap[recKey2] = p;
      const normKey   = _normTitle(p.title);
      const cachedQ   = hasPlex && _plexInfoCache[normKey] ? _resLabel(_plexInfoCache[normKey]) : '';
      const plexBtn   = hasPlex ? `<span class="plex-play-btn" title="Play in VLC" data-ptitle="${esc(p.title)}" onclick="event.stopPropagation();playPlex(this.dataset.ptitle)">▶</span><span class="plex-qual" data-qtitle="${esc(p.title)}" id="pq-${normKey.replace(/[^a-z0-9]/g,'')}">${cachedQ}</span>` : '';
      const recBtnEl  = (!hasPlex && !isRecording && !isScheduled)
                        ? `<span class="rec-btn" title="${hasPlexEpisode?'Re-record this Plex episode':'Record'}" data-rkey="${esc(recKey2)}" onclick="event.stopPropagation();quickRecord(this.dataset.rkey,this)">${hasPlexEpisode?'↻':'⏺'}</span>` : '';
      const isMovie  = p.prog_type === 'MV' || (!p.prog_type && /\(\d{4}\)\s*$/.test(p.title));
      const isSeries = !isMovie && (p.prog_type === 'EP' || p.prog_type === 'SH' || p.season_num != null || (p.episode_title && p.episode_title.length > 0));
      const catI    = isMovie  ? {cls:'cat-movie',  badge:'MOV', title:'Movie'}
                    : isSeries ? {cls:'cat-series', badge:'TV', title:'Series'}
                    : _catInfo(p.category || '');
      const catBadge = catI.badge ? `<span class="cat-badge" title="${catI.title || catI.badge}">${catI.badge}</span>` : '';
      const sourceBadge = showEagleBadges && (p.stream_provider === 'eaglecast' || eaglecastChannels.has(p.channel_id))
        ? '<span class="source-eagle" title="Eaglecast is the selected recording source">🦅 EC</span>' : '';
      const sq = p.stream_quality || null;
      const qualityClass = !sq || !sq.height ? ''
        : sq.height >= 2160 ? 'q-4k'
        : sq.height >= 1080 ? 'q-1080'
        : sq.height >= 720 ? 'q-720' : 'q-480';
      const streamMeta = sq && sq.height
        ? `<span class="prog-stream-meta ${qualityClass}" title="Incoming recording stream: ${sq.width}×${sq.height}${sq.fps ? ' at '+sq.fps+' fps' : ''}">· ${sq.height >= 2160 ? '4K' : sq.height+'p'}${sq.fps ? ' · '+sq.fps+'fps' : ''}</span>`
        : '';
      const badges    = (hasPlexEpisode ? '<span class="plex-qual" title="Episode already in Plex" style="color:#a78bfa;">IN PLEX</span>' : '')
                      + (isRecording ? '<span class="rec-dot" title="Recording now">⏺</span>' : '')
                      + (isScheduled ? `<span class="sched-dot" title="${recInfo.autoUpgrade ? 'Automatic higher-resolution Plex replacement' : 'Scheduled to record'}">⏱</span>` : '')
                      + plexBtn + recBtnEl;
      const epParts = [];
      if (p.season_num != null) epParts.push(`S${p.season_num}${p.episode_num != null ? 'E'+p.episode_num : ''}`);
      if (p.episode_title) epParts.push(p.episode_title);
      const epLine = epParts.join(' · ');
      progHTML += `<div class="prog-block${isNow?' now':''}${(hasPlex || hasPlexEpisode)?' in-plex':''}${catI.cls?' '+catI.cls:''}"
        style="left:${left}px;width:${width}px;"
        onmouseenter="showTip(event,${pd.replace(/"/g,'&quot;')})"
        onmouseleave="hideTip()"
        onclick="openProg(${pd.replace(/"/g,'&quot;')})">
        <div class="prog-row-top">${badges}${catBadge}${sourceBadge}<span class="prog-title">${esc(p.title)}</span>${recInfo.autoUpgrade ? '<span class="upgrade-suggest" title="Automatic higher-resolution Plex replacement">↑ UPGRADE</span>' : ''}${streamMeta}</div>
        ${epLine ? `<span class="prog-ep">${esc(epLine)}</span>` : ''}
      </div>`;
    }
    progHTML += '</div>';
    rowsHTML += `<div class="guide-row">
      <div class="ch-name${reliabilityLevel ? ' reliability-'+reliabilityLevel : ''}" title="${esc(ch.name)} — ${esc(reliabilityText)}" style="display:flex;align-items:center;">
        <button class="guide-ch-star${ch.favorite?' is-fav':''}" title="${ch.favorite?'Remove from favorites':'Add to favorites'}" onclick="toggleGuideFav(event,${JSON.stringify(ch.id).replace(/"/g,'&quot;')})">${ch.favorite?'★':'☆'}</button>
        <span class="ch-name-label" onclick="focusGuideChannel(${JSON.stringify(ch.id).replace(/"/g,'&quot;')},${JSON.stringify(ch.name).replace(/"/g,'&quot;')})">${esc(ch.name)}</span>
        ${reliabilityIcon ? `<span class="guide-channel-reliability ${reliabilityLevel}" title="${esc(reliabilityText)}">${reliabilityIcon}</span>` : ''}
      </div>
      ${progHTML}
    </div>`;
  }

  document.getElementById('guide-inner').innerHTML = timeHTML + rowsHTML;
  document.getElementById('guide-wrap').style.display = 'block';
}

function _catInfo(cat) {
  if (!cat) return {cls:'', badge:''};
  const c = cat.toLowerCase();
  const sports = ['baseball','basketball','football','soccer','hockey','golf','tennis','boxing','wrestling','motor','cycling','swimming','track','racing','volleyball','martial','lacrosse','rugby','cricket','skiing','curling','softball','sport'];
  const news   = ['news','newsmagazine','public affairs','weather'];
  const kids   = ['animated','children','kids'];
  const talk   = ['talk','game show','variety','cooking','consumer','home shopping','infomercial'];
  const scripted = ['drama','sitcom','comedy','crime','thriller','mystery','romance','sci-fi','horror','adventure','fantasy','western','action'];
  if (sports.some(s => c.includes(s)))   return {cls:'cat-sports',   badge:'SPORT'};
  if (news.some(s => c.includes(s)))     return {cls:'cat-news',     badge:'NEWS'};
  if (kids.some(s => c.includes(s)))     return {cls:'cat-kids',     badge:'KIDS'};
  if (c.includes('documentary'))         return {cls:'cat-doc',      badge:'DOC'};
  if (c.includes('reality'))             return {cls:'cat-reality',  badge:'REAL'};
  if (talk.some(s => c.includes(s)))     return {cls:'cat-talk',     badge:'TALK'};
  if (scripted.some(s => c.includes(s))) return {cls:'cat-scripted', badge:'SERIES'};
  return {cls:'', badge:''};
}

function _resLabel(infoStr) {
  if (!infoStr) return '';
  const m = (infoStr||'').match(/(\d+)×(\d+)/);
  if (!m) return '';
  const h = parseInt(m[2]);
  if (h >= 2160) return '4K';
  if (h >= 1080) return '1080p';
  if (h >= 720)  return '720p';
  return h + 'p';
}

async function updatePlexQuality() {
  // Do not launch an ffprobe request for every Plex title in a large guide.
  // The modal supplies the full details on demand; these compact labels are
  // merely a convenience and must never crowd out an interactive click.
  const spans = [...document.querySelectorAll('.plex-qual[data-qtitle]')].slice(0, 10);
  const seen = new Set();
  for (let offset = 0; offset < spans.length; offset += 2) {
    await Promise.all(spans.slice(offset, offset + 2).map(async span => {
    const title = span.dataset.qtitle;
    if (!title || seen.has(title)) { if (seen.has(title) && _plexInfoCache[_normTitle(title)]) span.textContent = _resLabel(_plexInfoCache[_normTitle(title)]); return; }
    seen.add(title);
    const key = _normTitle(title);
    if (_plexInfoCache[key]) { span.textContent = _resLabel(_plexInfoCache[key]); return; }
    try {
      const r = await fetch(`/epg-web/api/plex/info?title=${encodeURIComponent(title)}`);
      const pi = await r.json();
        if (!pi.found) return;
        const parts = [];
        if (pi.width && pi.height) parts.push(`${pi.width}×${pi.height}`);
        if (pi.fps)         parts.push(`${pi.fps} fps`);
        if (pi.video_codec) parts.push(pi.video_codec);
        if (pi.audio_codec) parts.push(pi.audio_codec + (pi.channels ? ` ${pi.channels}ch` : ''));
        if (pi.size)        parts.push(pi.size);
        _plexInfoCache[key] = parts.join(' · ');
        document.querySelectorAll(`.plex-qual[data-qtitle="${title.replace(/"/g,'\\"')}"]`)
          .forEach(el => el.textContent = _resLabel(_plexInfoCache[key]));
    } catch (_) {}
    }));
  }
}

async function updateGuideStreamQuality() {
  // Probe a modest number of distinct channels at a time.  The result is the
  // actual incoming stream quality, not a provider label, and is cached by
  // channel for the rest of the browser session.
  const spans = [...document.querySelectorAll('.stream-qual[data-stream-channel]')];
  const channels = [...new Set(spans.map(s => s.dataset.streamChannel).filter(Boolean))].slice(0, 12);
  async function probeChannel(channelId) {
    let info = _streamInfoCache[channelId];
    if (info === undefined) {
      try {
        const response = await fetch(`/epg-web/api/stream-info?channel_id=${encodeURIComponent(channelId)}`);
        info = response.ok ? await response.json() : null;
      } catch (e) { info = null; }
      _streamInfoCache[channelId] = info;
    }
    if (!info || !info.height) return;
    const label = `${info.height >= 2160 ? '4K' : info.height + 'p'}${info.fps ? ' · ' + info.fps + 'fps' : ''}`;
    document.querySelectorAll('.stream-qual[data-stream-channel]').forEach(el => {
      if (el.dataset.streamChannel === channelId) {
        el.textContent = label;
        el.classList.add('ready');
        el.title = `Incoming recording stream: ${info.width}×${info.height}${info.fps ? ' at ' + info.fps + ' fps' : ''}`;
      }
    });
  }
  // Four parallel probes make the badges appear promptly, while keeping the
  // incoming-stream checks gentle on PrimeStreams and on this Flask process.
  for (let offset = 0; offset < channels.length; offset += 4) {
    await Promise.all(channels.slice(offset, offset + 4).map(probeChannel));
  }
}

// Tooltip
const _plexInfoCache = {};
const _streamInfoCache = {};
const _imdbCache     = {};
function showTip(e, p) {
  // On a touch device the first tap counts as a hover; showing the tooltip then makes iOS hold back the click that
  // opens the programme window (so Play needed a second tap).  Touch devices open the window at once instead.
  if (isAppleMobile() || (window.matchMedia && window.matchMedia('(hover: none)').matches)) return;
  const tt      = document.getElementById('tooltip');
  const ttPlex  = document.getElementById('tt-plex');
  const ttImdb  = document.getElementById('tt-imdb');
  document.getElementById('tt-title').textContent = p.title;
  document.getElementById('tt-time').textContent  = p.start_fmt + ' – ' + p.stop_fmt;
  document.getElementById('tt-desc').textContent  = p.desc || p.category || '';
  ttPlex.style.display = 'none';
  ttImdb.style.display = 'none';
  tt.style.display = 'block';
  tt.style.left    = Math.min(e.clientX + 12, window.innerWidth - 320) + 'px';
  tt.style.top     = Math.min(e.clientY + 12, window.innerHeight - 150) + 'px';

  const key = _normTitle(p.title);

  // IMDb info (all titles)
  if (_imdbCache[key] !== undefined) {
    if (_imdbCache[key]) { ttImdb.textContent = _imdbCache[key]; ttImdb.style.display = 'block'; }
  } else {
    _imdbCache[key] = '';
    fetch(`/epg-web/api/prog-info?title=${encodeURIComponent(p.title)}&desc=${encodeURIComponent(p.desc||'')}&duration=${encodeURIComponent(Math.max(0, (p.stop_ts||0) - (p.start_ts||0)))}&start_ts=${encodeURIComponent(p.start_ts||'')}&channel_id=${encodeURIComponent(p.channel_id||'')}`)
      .then(r => r.json()).then(info => {
        const parts = [];
        if (info.imdb_rating) parts.push(`★ ${info.imdb_rating}`);
        if (info.year)        parts.push(info.year);
        if (info.genre)       parts.push(info.genre.split(',')[0].trim());
        if (info.rated && info.rated !== 'N/A') parts.push(info.rated);
        const txt = parts.join(' · ');
        _imdbCache[key] = txt;
        if (tt.style.display !== 'none' && txt) {
          ttImdb.textContent = txt; ttImdb.style.display = 'block';
        }
      }).catch(()=>{});
  }

  // Plex file specs (Plex titles only)
  const plexKey = _plexNorm(p.title);
  if (_plexTitles.has(plexKey)) {
    if (_plexInfoCache[plexKey]) {
      ttPlex.textContent = _plexInfoCache[plexKey]; ttPlex.style.display = 'block';
    } else {
      fetch(`/epg-web/api/plex/info?title=${encodeURIComponent(p.title)}`)
        .then(r => r.json()).then(pi => {
          if (!pi.found) return;
          const parts = [];
          if (pi.width && pi.height) parts.push(`${pi.width}×${pi.height}`);
          if (pi.fps)         parts.push(`${pi.fps} fps`);
          if (pi.video_codec) parts.push(pi.video_codec);
          if (pi.audio_codec) parts.push(pi.audio_codec + (pi.channels ? ` ${pi.channels}ch` : ''));
          if (pi.size)        parts.push(pi.size);
          const txt = parts.join(' · ');
          _plexInfoCache[plexKey] = txt;
          if (tt.style.display !== 'none' && txt) {
            ttPlex.textContent = txt; ttPlex.style.display = 'block';
          }
        }).catch(()=>{});
    }
  }
}
function hideTip() { document.getElementById('tooltip').style.display='none'; }

// ── Programme modal + recording ───────────────────────────────────────────────
let _currentProg = null;
let _modalGeneration = 0;
async function fetchJsonWithin(url, milliseconds=6000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), milliseconds);
  try {
    const response = await fetch(url, {signal: controller.signal});
    return response.ok ? await response.json() : null;
  } finally { clearTimeout(timer); }
}
async function openProg(p) {
  hideTip();
  _modalGeneration += 1;
  _currentProg = p;
  _nextAiring = null;
  { const privateBox = document.getElementById('pm-private'); if (privateBox) privateBox.checked = false; }
  { const busyLbl = document.getElementById('pm-play-busy'); if (busyLbl) busyLbl.style.display = 'none'; }
  { const rel = document.getElementById('pm-reliability'); if (rel) rel.style.display = 'none'; }
  // Show overlay in loading state
  const overlay = document.getElementById('prog-modal-overlay');
  overlay.style.display = 'flex';
  document.getElementById('pm-loading').style.display = 'block';
  document.getElementById('pm-content').style.display = 'none';
  document.getElementById('pm-status').textContent = '';
  document.getElementById('pm-status').className = 'status-msg';
  document.getElementById('pm-wanted-wrap').style.display = 'none';

  // Opening a guide tile must be immediate.  Render what the guide already
  // knows before asking OMDb, Plex, or the future-airings endpoint for any
  // optional extras.  This also leaves a working Play control available while
  // the guide database is being refreshed.
  const now = Date.now() / 1000;
  const sportsEvent = !!p.sports_event;
  const weeklyBtn = document.getElementById('pm-weekly-btn');
  // A weekly rule is meaningful for sports and recurring shows, never for a
  // feature film.  Unknown programme types stay hidden until the airings
  // lookup confirms that this is a series.
  weeklyBtn.style.display = (sportsEvent || p.prog_type === 'EP' ||
    p.prog_type === 'SH' || p.season_num != null || p.episode_num != null) ? '' : 'none';
  // A sports event repeats weekly at one slot; any other series is recorded episode by episode, on any channel.
  weeklyBtn.disabled = false;
  weeklyBtn.textContent = sportsEvent ? '📅 Record weekly' : '📺 Record series';
  const displayTitle = p.display_title || p.title || '';
  document.getElementById('pm-title').textContent = displayTitle;
  document.getElementById('pm-air').textContent =
    (p.channel || p.channel_name || p.channel_id || '') + '  ·  ' +
    (p.start_fmt || '') + ' – ' + (p.stop_fmt || '');
  document.getElementById('pm-plot').textContent = p.desc || p.category || '';
  ['pm-year','pm-rated','pm-genre','pm-imdb','pm-actors','pm-director'].forEach(id => {
    document.getElementById(id).textContent = '';
  });
  document.getElementById('pm-imdb-link').style.display = 'none';
  document.getElementById('pm-poster-wrap').style.display = 'none';
  const quickEpParts = [];
  if (p.season_num != null) quickEpParts.push(`S${p.season_num}${p.episode_num != null ? 'E'+p.episode_num : ''}`);
  if (p.episode_title) quickEpParts.push(p.episode_title);
  const quickEp = document.getElementById('pm-ep');
  quickEp.textContent = quickEpParts.join(' · ');
  quickEp.style.display = quickEpParts.length ? '' : 'none';
  document.getElementById('pm-loading').style.display = 'none';
  document.getElementById('pm-content').style.display = 'block';

  const initiallyLive = p.can_play && Number(p.start_ts || 0) <= now && Number(p.stop_ts || 0) > now;
  if (initiallyLive && p.channel_id) {
    _nextAiring = {
      channel_id: p.channel_id,
      channel_name: p.channel || p.channel_name || p.channel_id,
      start_ts: p.start_ts, stop_ts: p.stop_ts, stop_fmt: p.stop_fmt || '',
      on_now: true, _title: p.title
    };
    document.getElementById('pm-next-heading').textContent = '📡 Live now';
    document.getElementById('pm-next-info').textContent =
      `ON NOW  ·  ${_nextAiring.channel_name}${p.stop_fmt ? `  (until ${p.stop_fmt})` : ''}`;
    const quickPlay = document.getElementById('pm-play-btn');
    const alreadyPlaying = !!_activeStreams[p.channel_id];
    quickPlay.style.display = '';
    quickPlay.textContent = alreadyPlaying ? '■ Stop' : '▶ Play';
    quickPlay.onclick = alreadyPlaying ? () => stopStream(p.channel_id) : playStream;
    refreshPlayBusy(p.channel_id);
    showReliability(p.channel_id);
    const quickRecord = document.getElementById('pm-rec-next-btn');
    quickRecord.textContent = '● Record remaining';
    quickRecord.disabled = false;
    quickRecord.style.display = '';
    quickRecord.onclick = () => recordAiring(_nextAiring, p.title, quickRecord, true);
    document.getElementById('pm-next-wrap').style.display = 'block';
  } else if (p.can_record && p.channel_id) {
    // A verified future grid row is already enough to schedule.  Keep this
    // control available even if the optional all-airings lookup is busy while
    // the full guide continues loading in the background.
    _nextAiring = {
      channel_id: p.channel_id,
      channel_name: p.channel || p.channel_name || p.channel_id,
      start_ts: p.start_ts, stop_ts: p.stop_ts, stop_fmt: p.stop_fmt || '',
      on_now: false, _title: p.title
    };
    document.getElementById('pm-next-heading').textContent = p.stream_provider === 'eaglecast'
      ? '🦅 Next on Eaglecast' : '📡 Next on PrimeStreams';
    document.getElementById('pm-next-info').textContent =
      `${p.start_fmt || ''} – ${p.stop_fmt || ''}  ·  ${_nextAiring.channel_name}`;
    document.getElementById('pm-play-btn').style.display = 'none';
    showReliability(p.channel_id);
    const quickRecord = document.getElementById('pm-rec-next-btn');
    quickRecord.textContent = '⏱ Record';
    quickRecord.disabled = false;
    quickRecord.style.display = '';
    quickRecord.onclick = () => recordAiring(_nextAiring, p.title, quickRecord);
    document.getElementById('pm-next-wrap').style.display = 'block';
  } else if (p.channel_id) {
    // The grid knows this exact guide channel and time even when a large
    // background guide load temporarily delays its stream check.  Keep a
    // deliberate Record action available; the server still performs the
    // authoritative source validation (and can remap to a verified feed).
    const isLive = Number(p.start_ts || 0) <= now && Number(p.stop_ts || 0) > now;
    _nextAiring = {
      channel_id: p.channel_id,
      channel_name: p.channel || p.channel_name || p.channel_id,
      start_ts: p.start_ts, stop_ts: p.stop_ts, stop_fmt: p.stop_fmt || '',
      on_now: isLive, _title: p.title, directFallback: true,
    };
    document.getElementById('pm-next-heading').textContent = isLive ? '📡 Live now' : '📡 Guide airing';
    document.getElementById('pm-next-info').textContent = isLive
      ? `ON NOW  ·  ${_nextAiring.channel_name}${p.stop_fmt ? `  (until ${p.stop_fmt})` : ''}`
      : `${p.start_fmt || ''} – ${p.stop_fmt || ''}  ·  ${_nextAiring.channel_name}`;
    // A live programme always offers Play.  If the channel has no feed, the server says so in plain words.
    const directPlay = document.getElementById('pm-play-btn');
    if (isLive) {
      const alreadyPlaying = !!_activeStreams[p.channel_id];
      directPlay.style.display = '';
      directPlay.textContent = alreadyPlaying ? '■ Stop' : '▶ Play';
      directPlay.onclick = alreadyPlaying ? () => stopStream(p.channel_id) : playStream;
      refreshPlayBusy(p.channel_id);
    } else {
      directPlay.style.display = 'none';
    }
    showReliability(p.channel_id);
    const quickRecord = document.getElementById('pm-rec-next-btn');
    quickRecord.textContent = isLive ? '● Record remaining' : '⏱ Record';
    quickRecord.disabled = false;
    quickRecord.style.display = '';
    quickRecord.onclick = () => recordAiring(_nextAiring, p.title, quickRecord, isLive);
    document.getElementById('pm-next-wrap').style.display = 'block';
  }

  // Fetch these independent pieces together.  Waiting for metadata before the
  // recording state made a live programme window feel slow to open.
  const recStatusPromise = fetchJsonWithin('/epg-web/api/record/status');
  let infoPromise = Promise.resolve({});
  try {
    const params = new URLSearchParams({title: p.title});
    if (p.desc)     params.set('desc', p.desc);
    if (p.year)     params.set('year', p.year);
    if (p.category) params.set('category', p.category);
    if (p.stop_ts && p.start_ts) params.set('duration', Math.max(0, p.stop_ts - p.start_ts));
    if (p.start_ts) params.set('start_ts', p.start_ts);
    if (p.channel_id) params.set('channel_id', p.channel_id);
    if (!sportsEvent) infoPromise = fetchJsonWithin(`/epg-web/api/prog-info?${params}`);
  } catch(e) {}
  // The panel itself is useful even if an optional background lookup is
  // briefly blocked by a guide refresh.  Never leave the user at “Loading…”.
  const [recStatusData, infoData] = await Promise.all([
    recStatusPromise.catch(() => null),
    infoPromise.catch(() => null)
  ]);
  const recStatus = recStatusData || {recordings:{}};
  const alreadyRec = Object.values(recStatus.recordings || {}).some(r =>
    r.title === p.title && r.channel_id === p.channel_id &&
    Math.abs(r.start_ts - p.start_ts) < 60 &&
    ['queued','scheduled','recording'].includes(r.status)
  );

  // Metadata is optional: a guide title is enough to open the controls.
  let info = infoData || {};

  // Populate modal
  document.getElementById('pm-title').textContent = sportsEvent ? displayTitle : (info.title || p.title);
  document.getElementById('pm-air').textContent   = (p.channel || p.channel_id) + '  ·  ' + p.start_fmt + ' – ' + p.stop_fmt;
  const epEl = document.getElementById('pm-ep');
  const epParts = [];
  if (p.season_num != null) epParts.push(`S${p.season_num}${p.episode_num != null ? 'E'+p.episode_num : ''}`);
  if (p.episode_title) epParts.push(p.episode_title);
  if (epParts.length) { epEl.textContent = epParts.join(' · '); epEl.style.display = ''; }
  else { epEl.style.display = 'none'; }
  document.getElementById('pm-plot').textContent  = info.plot || p.desc || p.category || '';
  document.getElementById('pm-year').textContent  = info.year || '';
  document.getElementById('pm-rated').textContent = info.rated || '';
  document.getElementById('pm-genre').textContent = info.genre || '';
  document.getElementById('pm-imdb').textContent  = info.imdb_rating ? '★ ' + info.imdb_rating : '';
  document.getElementById('pm-actors').textContent   = info.actors  ? '🎭 ' + info.actors  : '';
  document.getElementById('pm-director').textContent = info.director ? '🎬 ' + info.director : '';
  const imdbLink = document.getElementById('pm-imdb-link');
  if (info.imdb_id) {
    imdbLink.href = 'https://www.imdb.com/title/' + info.imdb_id + '/';
    imdbLink.style.display = '';
  } else { imdbLink.style.display = 'none'; }

  const libBadge = document.getElementById('pm-library-badge');
  if (_plexHasMovie(p.title, p.year || info.year)) {
    libBadge.textContent = '▶ IN PLEX';
    libBadge.style.background = '#2d1f5e'; libBadge.style.color = '#a78bfa';
    libBadge.style.display = '';
  } else if (_plexYearUnknown(p.title, p.year || info.year)) {
    libBadge.textContent = '▶ Plex has this title, year not in its folder name';
    libBadge.style.background = '#3a3a3a'; libBadge.style.color = '#cbd5e1';
    libBadge.style.display = '';
  } else { libBadge.style.display = 'none'; }

  const posterEl = document.getElementById('pm-poster');
  const posterWrap = document.getElementById('pm-poster-wrap');
  if (info.poster) {
    posterEl.src = info.poster;
    posterEl.style.display = 'block';
    posterWrap.style.display = 'block';
  } else {
    posterEl.style.display = 'none';
    posterWrap.style.display = 'none';
  }

  document.getElementById('pm-loading').style.display = 'none';
  document.getElementById('pm-content').style.display = 'block';

  // A programme that is live in the grid gets an immediate Play action.  The
  // fuller airings lookup below refines this later, but it must never be the
  // reason a known-live programme has no button while the guide is busy.
  const clickedIsLive = p.can_play && Number(p.start_ts || 0) <= now && Number(p.stop_ts || 0) > now;
  if (clickedIsLive && p.channel_id) {
    _nextAiring = {
      channel_id: p.channel_id,
      channel_name: p.channel || p.channel_name || p.channel_id,
      start_ts: p.start_ts,
      stop_ts: p.stop_ts,
      stop_fmt: p.stop_fmt || '',
      on_now: true,
      _title: p.title
    };
    document.getElementById('pm-next-heading').textContent = '📡 Live now';
    document.getElementById('pm-next-info').textContent =
      `ON NOW  ·  ${_nextAiring.channel_name}${p.stop_fmt ? `  (until ${p.stop_fmt})` : ''}`;
    const pBtn = document.getElementById('pm-play-btn');
    const alreadyPlaying = !!_activeStreams[p.channel_id];
    pBtn.style.display = '';
    pBtn.textContent = alreadyPlaying ? '■ Stop' : '▶ Play';
    pBtn.onclick = alreadyPlaying ? () => stopStream(p.channel_id) : playStream;
    refreshPlayBusy(p.channel_id);
    const immediateRecord = document.getElementById('pm-rec-next-btn');
    immediateRecord.textContent = '● Record remaining';
    immediateRecord.disabled = false;
    immediateRecord.style.display = '';
    immediateRecord.onclick = () => recordAiring(_nextAiring, p.title, immediateRecord, true);
    document.getElementById('pm-next-wrap').style.display = 'block';
  }

  // Plex file info
  const plexWrap = document.getElementById('pm-plex-wrap');
  plexWrap.style.display = 'none';
  _currentInfoYear = p.year || info.year || '';
  if (_plexHasMovie(p.title, p.year || info.year)) {
    plexWrap.style.display = 'block';
    document.getElementById('pm-plex-info').textContent = 'Plex copy found';
    // File probing can take several seconds on the NAS.  It is display-only,
    // so do not hold up the live Play/Record controls for it.
    fetch(`/epg-web/api/plex/info?title=${encodeURIComponent(p.title)}&year=${encodeURIComponent(String(p.year || info.year || '').slice(0, 4))}`).then(async pr => {
      const pi = await pr.json();
      if (pi.found) {
        const parts = [];
        if (pi.width && pi.height) parts.push(`${pi.width}×${pi.height}`);
        if (pi.fps)         parts.push(`${pi.fps} fps`);
        if (pi.video_codec) parts.push(pi.video_codec);
        if (pi.audio_codec) parts.push(pi.audio_codec + (pi.channels ? ` ${pi.channels}ch` : ''));
        if (pi.size)        parts.push(pi.size);
        document.getElementById('pm-plex-info').textContent = parts.join(' · ') || pi.file;
        plexWrap.style.display = 'block';
      }
    }).catch(() => {});
  }

  // This is not the guide's quality hint: it is a brief ffprobe of the exact
  // PrimeStreams channel which FFmpeg will record.  It is deliberately
  // asynchronous so opening programme details remains instant.
  const streamWrap = document.getElementById('pm-stream-wrap');
  streamWrap.style.display = 'none';
  const modalTitle = p.title;
  async function showIncomingStreamInfo(channelId) {
    try {
      const response = await fetch(`/epg-web/api/stream-info?channel_id=${encodeURIComponent(channelId)}`);
      if (!response.ok || _currentProg?.title !== modalTitle) return;
      const si = await response.json();
      const parts = [];
      if (si.width && si.height) parts.push(`${si.width}×${si.height}`);
      if (si.fps) parts.push(`${si.fps} fps`);
      if (si.video_codec) parts.push(si.video_codec);
      if (si.audio_codec) parts.push(si.audio_codec + (si.audio_channels ? ` ${si.audio_channels}ch` : ''));
      if (si.bitrate) parts.push(`${(si.bitrate / 1000000).toFixed(1)} Mbps`);
      if (parts.length) {
        document.getElementById('pm-stream-info').textContent = parts.join(' · ');
        streamWrap.style.display = 'block';
      }
    } catch (e) { /* Quality information is optional; recording still works. */ }
  }

  // Fetch future airings.  This lookup only adds alternatives; it must never
  // take away the valid action that was already established from the exact
  // guide row the user clicked.  Otherwise a slow/failed lookup makes a
  // Record button disappear after the modal has already shown it.
  const keepImmediateAction = !!_nextAiring;
  if (!keepImmediateAction) document.getElementById('pm-next-wrap').style.display = 'none';
  document.getElementById('pm-airings-wrap').style.display = 'none';
  document.getElementById('pm-record-why').style.display = 'none';
  // Wanted must not depend on the optional airing lookup succeeding.  It is
  // especially useful for an on-now programme with no later guide listing.
  const showWantedAction = (isSeries = p.season_num != null) => {
    window._currentProgWantedType = isSeries ? 'series' : 'movie';
    const wantedBtn = document.getElementById('pm-wanted-btn');
    wantedBtn.textContent = isSeries ? '☆ Add series to Wanted' : '☆ Add movie to Wanted';
    wantedBtn.disabled = false;
    document.getElementById('pm-wanted-wrap').style.display = 'block';
  };
  // Do not turn a generic listing such as "NFL Football" into a different
  // game by searching every future NFL Football programme.  The clicked guide
  // row is the only trustworthy matchup; its direct Play/Record control above
  // remains available when that particular channel has a verified stream.
  if (sportsEvent) {
    document.getElementById('pm-airings-wrap').style.display = 'none';
    document.getElementById('pm-wanted-wrap').style.display = 'none';
    if (!p.can_play && !p.can_record) {
      const status = document.getElementById('pm-status');
      status.textContent = 'This guide listing has no verified playback source yet.';
      status.className = 'status-msg';
    }
    return;
  }
  try {
    // Future-airing discovery can involve a guide database that is actively
    // refreshing.  It is secondary to opening/playing this programme, so
    // time out rather than leaving the detail panel in an indeterminate state.
    const airingParams = new URLSearchParams({title: p.title});
    if (p.channel_id) airingParams.set('channel_id', p.channel_id);
    if (p.start_ts)   airingParams.set('start_ts', p.start_ts);
    // A full guide refresh can briefly contend for the database.  Give the
    // recording-source lookup enough time to return rather than falling back
    // to a misleading "no future airings" panel with no Record button.
    const ar = await fetchJsonWithin(`/epg-web/api/airings?${airingParams}`, 12000);
    if (!ar) throw new Error('Airings lookup timed out');
    if (ar.guess_pending && window._guessRetriedFor !== p.title) {          // the show's episode list is still being fetched
      window._guessRetriedFor = p.title;
      setTimeout(() => { if (_currentProg === p) openProg(p); }, 8000);
    }
    if (ar.airings && ar.airings.length > 0) {
      const isSeries = !!ar.is_series;
      window._currentProgWantedType = isSeries ? 'series' : 'movie';
      // A title can be both a movie and a TV series (for example Bewitched).
      // Once the guide confirms this is a series, refresh the artwork/details
      // explicitly as a series instead of leaving a same-named movie selected.
      if (isSeries && info.media_type !== 'series') {
        try {
          const seriesParams = new URLSearchParams({title: p.title, content_type: 'series'});
          const seriesResponse = await fetch(`/epg-web/api/prog-info?${seriesParams}`);
          if (seriesResponse.ok) {
            info = await seriesResponse.json();
            document.getElementById('pm-title').textContent = info.title || p.title;
            document.getElementById('pm-plot').textContent = info.plot || p.desc || p.category || '';
            document.getElementById('pm-year').textContent = info.year || '';
            document.getElementById('pm-rated').textContent = info.rated || '';
            document.getElementById('pm-genre').textContent = info.genre || '';
            document.getElementById('pm-imdb').textContent = info.imdb_rating ? '★ ' + info.imdb_rating : '';
            document.getElementById('pm-actors').textContent = info.actors ? '🎭 ' + info.actors : '';
            document.getElementById('pm-director').textContent = info.director ? '🎬 ' + info.director : '';
            if (info.imdb_id) { imdbLink.href = 'https://www.imdb.com/title/' + info.imdb_id + '/'; imdbLink.style.display = ''; }
            if (info.poster) { posterEl.src = info.poster; posterEl.style.display = 'block'; posterWrap.style.display = 'block'; }
          }
        } catch(e) {}
      }
      if (isSeries && !epParts.length) {
        epEl.textContent = 'Episode detail not provided for this airing';
        epEl.style.display = '';
      }
      const batchBtn = document.getElementById('pm-series-btn');
      batchBtn.style.display = isSeries ? '' : 'none';
      batchBtn.disabled = false;
      batchBtn.textContent = '📺 Record Identified Episodes';
      weeklyBtn.style.display = (sportsEvent || isSeries) ? '' : 'none';
      const recMap = {};
      Object.values(recStatus.recordings || {}).forEach(r => {
        if (['queued','scheduled','recording'].includes(r.status))
          recMap[r.channel_id + '|' + r.start_ts] = true;
      });

      // Keep the exact row the user clicked when it is present.  A title can
      // air on Sundance and Sky Cinema at the same time; the click must not
      // silently switch the modal to the first other channel returned.
      const selectedAiring = ar.airings.find(a =>
        a.channel_id === p.channel_id && Math.abs((a.start_ts || 0) - (p.start_ts || 0)) < 60
      );
      // Otherwise find currently-airing primestreams show (for Play), then
      // the next future one (for Record).
      const livePS   = ar.airings.find(a => (a.can_play || a.can_record) && a.on_now);
      const futurePS = ar.airings.find(a => a.can_record && !a.on_now);
      // Do not preserve a clicked guide-only row simply because it was
      // clicked: it may not have a verified stream.  A Play button must never
      // promise a channel that the server will later reject.
      // A future airing needs recording permission, not merely a live stream.
      // Otherwise a commercial movie feed such as Flix gets a Record button
      // even though the server must reject it.  Keep a clicked stream only
      // when it is recordable, or when it is on now and can be played.
      const selectedUsable = selectedAiring && (selectedAiring.can_record ||
        (selectedAiring.on_now && selectedAiring.can_play));
      const featPS = selectedUsable
        ? selectedAiring : livePS || futurePS;
      if (featPS) {
        _nextAiring = featPS;
        _nextAiring._title = p.title;
        showIncomingStreamInfo(featPS.channel_id);
        const label = featPS.on_now
          ? `ON NOW  ·  ${featPS.channel_name}  (until ${featPS.stop_fmt})`
          : `${featPS.start_fmt} – ${featPS.stop_fmt}  ·  ${featPS.channel_name}`;
        document.getElementById('pm-next-info').textContent = label;
        showReliability(featPS.channel_id);
        document.getElementById('pm-next-heading').textContent = featPS.stream_provider === 'eaglecast'
          ? '🦅 Next on Eaglecast' : '📡 Next on PrimeStreams';

        // Play button: only when currently airing; reflect current playing state
        const pBtn = document.getElementById('pm-play-btn');
        pBtn.style.display = featPS.on_now ? '' : 'none';
        if (featPS.on_now) {
          const alreadyPlaying = !!_activeStreams[featPS.channel_id];
          pBtn.textContent = alreadyPlaying ? '■ Stop' : '▶ Play';
          pBtn.onclick     = alreadyPlaying ? () => stopStream(featPS.channel_id) : playStream;
          refreshPlayBusy(featPS.channel_id);
        }

        // A live programme can be captured from this point forward.  Keep
        // automatic future movie recordings conservative, but do not hide a
        // deliberate "Record remaining" action for the programme the user
        // is already watching.
        const rBtn = document.getElementById('pm-rec-next-btn');
        const key = featPS.channel_id + '|' + featPS.start_ts;
        if (featPS.on_now) {
          if (recMap[key]) {
            rBtn.textContent = '● Recording'; rBtn.disabled = true; rBtn.style.display = '';
          } else if (featPS.can_play) {
            rBtn.textContent = '● Record remaining'; rBtn.disabled = false; rBtn.style.display = '';
            rBtn.onclick = () => recordAiring(featPS, p.title, rBtn, true);
          } else {
            rBtn.style.display = 'none';
          }
        } else if (recMap[key]) {
          rBtn.textContent = '✅ Scheduled'; rBtn.disabled = true; rBtn.style.display = '';
        } else if (featPS.can_record) {
          rBtn.textContent = '⏱ Record'; rBtn.disabled = false; rBtn.style.display = '';
        } else {
          rBtn.style.display = 'none';
        }
        document.getElementById('pm-next-wrap').style.display = 'block';
      }

      // The showing that was clicked is not recordable (for example its only connection is booked then): say why,
      // instead of quietly offering a later one.
      if (selectedAiring && !selectedAiring.on_now && !selectedAiring.can_record && selectedAiring.record_note) {
        const whyRec = document.getElementById('pm-record-why');
        whyRec.textContent = '⏱ This showing (' + selectedAiring.start_fmt + ', ' + selectedAiring.channel_name + ') cannot be recorded: ' + selectedAiring.record_note + '.';
        whyRec.style.display = 'block';
      }

      // The airing that was opened is live but cannot be played: say why
      // instead of leaving the Play button silently missing.
      if (selectedAiring && selectedAiring.on_now && !selectedAiring.can_play && selectedAiring.play_note) {
        const whyLbl = document.getElementById('pm-play-busy');
        document.getElementById('pm-play-btn').style.display = 'none';
        whyLbl.textContent = '▶ Play unavailable: ' + selectedAiring.play_note;
        whyLbl.style.display = '';
        document.getElementById('pm-next-wrap').style.display = 'block';
      }

      // Full airings list
      // The modal is for recording, so omit guide-only channels with no
      // PrimeStreams stream instead of showing unusable rows.
      window._allAirings = ar.airings.filter(a => a.can_record || (a.can_play && a.on_now));
      document.getElementById('pm-airings-heading').textContent = '📡 Available Airings';
      window._airingsRecMap = recMap;
      window._showUnrecordedOnly = false;
      const unrecBtn = document.getElementById('pm-unrecorded-btn');
      const hasUnrecorded = window._allAirings.some(a => !recMap[a.channel_id+'|'+a.start_ts] && !a.on_now);
      unrecBtn.style.display = hasUnrecorded ? '' : 'none';
      // “Best available” must mean a verified stream-quality improvement,
      // never merely a channel-name/HD-label tie breaker.
      const qualityLead = (a, b) => {
        const aq = a.stream_quality || {}, bq = b.stream_quality || {};
        const ap = Number(aq.width || 0) * Number(aq.height || 0);
        const bp = Number(bq.width || 0) * Number(bq.height || 0);
        if (!ap || !bp) return 0; // Unknown data: do not make a claim.
        if (ap !== bp) return ap > bp ? 1 : -1;
        const af = Number(aq.fps || 0), bf = Number(bq.fps || 0);
        if (Math.abs(af - bf) >= 0.5) return af > bf ? 1 : -1;
        const ab = Number(aq.bitrate || 0), bb = Number(bq.bitrate || 0);
        if (ab && bb && Math.max(ab, bb) / Math.min(ab, bb) >= 1.15)
          return ab > bb ? 1 : -1;
        return 0;
      };
      const scoreAiring = a => {
        const q = a.stream_quality || {};
        const pixels = Number(q.width || 0) * Number(q.height || 0);
        const fps = Number(q.fps || 0);
        const bitrate = Number(q.bitrate || 0);
        const reliability = (a.reliability || {}).level || '';
        const reliabilityPenalty = reliability === 'suspect' ? -1000000000000 : reliability === 'warning' ? -100000000 : 0;
        return reliabilityPenalty + pixels * 1000 + fps * 100 + bitrate / 1000;
      };
      const bestCandidates = window._allAirings.filter(a =>
        !a.on_now && !recMap[a.channel_id+'|'+a.start_ts]
      );
      const bestAiring = (() => {
        const candidates = bestCandidates.length ? bestCandidates : window._allAirings;
        if (candidates.length < 2) return null;
        const winner = candidates.reduce((best, airing) =>
          !best || scoreAiring(airing) > scoreAiring(best) ? airing : best, null);
        // A winner must beat every other option by a real, cached stream
        // difference. Equal quality (or missing metrics) means no star.
        return candidates.every(a => a === winner || qualityLead(winner, a) > 0)
          ? winner : null;
      })();
      const bestAiringKey = bestAiring ? bestAiring.channel_id + '|' + bestAiring.start_ts : '';
      function renderAiringsList() {
        const list = window._showUnrecordedOnly
          ? window._allAirings.filter(a => !window._airingsRecMap[a.channel_id+'|'+a.start_ts] && !a.on_now)
          : window._allAirings;
        const renderRows = (items, unidentified=false) => items.map(a => {
          const key = a.channel_id + '|' + a.start_ts;
          const scheduled = window._airingsRecMap[key];
          const best = key === bestAiringKey;
          const epInfo = (a.season_num != null ? `S${a.season_num}${a.episode_num != null ? 'E'+a.episode_num : ''}` : '') +
                         (a.episode_title ? (a.season_num != null ? ' · ' : '') + a.episode_title : '');
          const episodeKey = (a.season_num != null && a.episode_num != null)
            ? `${_normTitle(p.title).replace(/\s/g,'')}|${a.season_num}|${a.episode_num}` : '';
          const inPlex = !!episodeKey && _plexEpisodes.has(episodeKey);
          return `<div style="display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid #1a2332;font-size:12px;${best ? 'background:#2b2208;border-left:3px solid #fbbf24;padding-left:7px;' : ''}">
            <span style="color:#94a3b8;min-width:170px;">${esc(a.start_fmt)} – ${esc(a.stop_fmt)}</span>
            <span style="color:#64748b;flex:1;">${best ? '<span style="color:#fbbf24;font-weight:700;animation:pulse-rec 1.6s ease-in-out infinite;">★ BEST AVAILABLE</span> ' : ''}${a.stream_provider === 'eaglecast' ? '<span style="color:#fde68a;background:#6b4b08;border:1px solid #d97706;border-radius:3px;padding:1px 3px;font-weight:700;" title="Eaglecast recording source">🦅 EC</span> ' : ''}${esc(a.channel_name)}${reliabilityBadge(a.channel_id)}${epInfo ? '<br><span style="color:#475569;font-size:11px;">'+esc(epInfo)+'</span>' : (a.episode_guess ? '<br><span style="color:'+(a.episode_guess.confident ? '#d9a441' : '#64748b')+';font-size:11px;" title="'+(a.episode_guess.source === 'guide' ? 'The same description is on a numbered airing of this show on another channel.' : 'Matched from the description wording. The guide itself gives no episode number.')+'">'+esc((a.episode_guess.confident ? '≈ ' : 'maybe ')+'S'+a.episode_guess.season+'E'+a.episode_guess.number+' · '+a.episode_guess.name+' ('+Math.round(a.episode_guess.score*100)+'%)')+'</span>' : (unidentified ? '<br><span style="color:#64748b;font-size:11px;">No S/E data · one-off only</span>' : ''))}</span>
            ${scheduled
              ? `<span style="color:#22c55e;font-size:11px;">✅</span>`
              : (a.can_record && !a.on_now)
                ? `<button class="btn btn-primary btn-sm" title="${inPlex?'Re-record this Plex episode':'Record'}" onclick="recordAiring(${JSON.stringify(a).replace(/"/g,'&quot;')},${JSON.stringify(p.title).replace(/"/g,'&quot;')})">${inPlex?'↻ Re-record':'⏱'}</button>`
                : ``
            }
          </div>`;
        }).join('');
        if (!list.length) {
          document.getElementById('pm-airings-list').innerHTML = '<div style="color:#64748b;font-size:12px;padding:8px 0;">No airings match</div>';
          return;
        }
        if (!isSeries) {
          document.getElementById('pm-airings-list').innerHTML = renderRows(list);
          return;
        }
        const identified = list.filter(a => a.season_num != null && a.episode_num != null);
        const unidentified = list.filter(a => !(a.season_num != null && a.episode_num != null));
        const heading = label => `<div style="padding:10px 0 4px;color:#94a3b8;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;">${label}</div>`;
        document.getElementById('pm-airings-list').innerHTML =
          (identified.length ? heading('Episodes with S/E data') + renderRows(identified) : '') +
          (unidentified.length ? heading('Airings without S/E data') + renderRows(unidentified, true) : '');
      }
      window.toggleUnrecorded = function() {
        window._showUnrecordedOnly = !window._showUnrecordedOnly;
        unrecBtn.textContent = window._showUnrecordedOnly ? '📋 Show All' : '🔲 Unscheduled Only';
        renderAiringsList();
      };
      renderAiringsList();
      document.getElementById('pm-airings-wrap').style.display = 'block';

      // The current airing is useful, but it is not a future chance to catch
      // the programme.  Offer Wanted only when nothing later is in the guide.
      const hasFutureAiring = ar.airings.some(a => Number(a.start_ts || 0) > now + 60);
      if (!hasFutureAiring) {
        showWantedAction(isSeries);
      }
    } else {
      showWantedAction();
    }
  } catch(e) {
    // A temporary guide refresh must not take away the user's ability to add
    // something to Wanted for a later automatic match.
    showWantedAction();
  }
}

let _nextAiring = null;
let _activeStreams = {};  // { channel_id: {ch_name, title} }

function _updateNowPlaying(streams) {
  _activeStreams = {};
  (streams || []).forEach(s => { _activeStreams[s.channel_id] = s; });
  const bar = document.getElementById('now-playing-bar');
  if (!streams || !streams.length) {
    bar.style.display = 'none'; bar.innerHTML = ''; return;
  }
  bar.style.display = 'flex';
  bar.innerHTML = '<span style="font-size:11px;color:#64748b;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">▶ Now Playing:</span>'
    + streams.map(s => `
    <span style="display:inline-flex;align-items:center;gap:6px;background:#0f2037;border:1px solid #22c55e44;border-radius:20px;padding:3px 10px;font-size:12px;color:#e2e8f0;">
      <span style="color:#22c55e;">▶</span>
      <span>${esc(s.ch_name)}${s.title ? " &middot; " + esc(s.title) : ""}</span>
      <button onclick="stopStream('${s.channel_id}')" style="background:none;border:none;color:#64748b;cursor:pointer;font-size:13px;padding:0 0 0 4px;line-height:1;" title="Stop">✕</button>
    </span>`).join('');
  // Update play button state in open modal
  const pBtn = document.getElementById('pm-play-btn');
  if (pBtn && _nextAiring) {
    const playing = !!_activeStreams[_nextAiring.channel_id];
    pBtn.textContent = playing ? '■ Stop' : '▶ Play';
    pBtn.onclick     = playing ? () => stopStream(_nextAiring.channel_id) : playStream;
  }
}

// Swap the Play button for an Eaglecast label while a recording holds its one connection.
async function refreshPlayBusy(channelId) {
  const pBtn = document.getElementById('pm-play-btn');
  const lbl = document.getElementById('pm-play-busy');
  if (!pBtn || !lbl || !channelId) return;
  lbl.style.display = 'none';
  try {
    const d = await (await fetch('/epg-web/api/play/provider?channel_id=' + encodeURIComponent(channelId))).json();
    if (!_nextAiring || _nextAiring.channel_id !== channelId) return;   // the modal moved on
    if (d.busy && pBtn.style.display !== 'none' && pBtn.textContent.indexOf('Stop') < 0) {
      pBtn.style.display = 'none';
      lbl.textContent = '🦅 Eaglecast — in use by a recording' + (d.busy_with && d.busy_with.length ? ' (' + d.busy_with.join(', ') + ')' : '')
        + (d.primestreams_why_not ? '. PrimeStreams cannot take over: ' + d.primestreams_why_not : '');
      lbl.style.display = '';
    }
  } catch (e) { /* if the check fails, leave the Play button as it is */ }
}

async function playStream() {
  document.getElementById('pm-status').textContent = '';
  document.getElementById('pm-status').className = 'status-msg';
  const isIOS = isAppleMobile();
  if (isIOS && _nextAiring) {
    // Check in step with the tap (the page is backgrounded once VLC opens) and say why when the stream is refused.
    fetch('/epg-web/api/play/check?channel_id=' + encodeURIComponent(_nextAiring.channel_id))
      .then(r => r.json())
      .then(d => {
        if (!d.ok) {
          document.getElementById('pm-status').textContent = '❌ ' + (d.error || 'Could not start the stream');
          document.getElementById('pm-status').className = 'status-msg err';
        }
      }).catch(() => {});
    window.location.href = vlcLaunchUrl(relayUrl(_nextAiring.channel_id));      // straight from the tap
    return;
  }
  if (!_nextAiring) return;
  if (!isIOS && playerPref() === 'vlc') {
    openInVlc({channel_id: _nextAiring.channel_id,
               title: ((_currentProg && _currentProg.title) || '') + ' — ' + (_nextAiring.channel_name || _nextAiring.channel_id)});
    return;
  }
  if (!isIOS) {
    // Play on this device, in the browser, not on the Mac mini.
    openBrowserPlayer({
      title: ((_currentProg && _currentProg.title) || '') + ' — ' + (_nextAiring.channel_name || _nextAiring.channel_id),
      src: '/epg-web/api/play/proxy?channel_id=' + encodeURIComponent(_nextAiring.channel_id),
      live: true,
      vlcChannelId: _nextAiring.channel_id
    });
    return;
  }
  const btn = document.getElementById('pm-play-btn');
  if (Object.keys(_activeStreams).length >= 6) {
    document.getElementById('pm-status').textContent = '❌ Max 6 streams already playing';
    document.getElementById('pm-status').className = 'status-msg err';
    return;
  }
  btn.disabled = true; btn.textContent = '▶ Playing…';
  try {
    const chLabel  = document.getElementById('pm-next-info').textContent || '';
    const progTitle = (_currentProg && _currentProg.title) || '';
    const r = await post('/epg-web/api/play', {
      channel_id: _nextAiring.channel_id,
      ch_name:    _nextAiring.channel_name || _nextAiring.channel_id,
      title:      progTitle,
      ch_label:   chLabel
    });
    btn.disabled = false;
    if (r.ok) {
      _updateNowPlaying(r.streams);
      btn.textContent = '■ Stop';
      btn.onclick = () => stopStream(_nextAiring.channel_id);
    } else {
      btn.textContent = '▶ Play';
      document.getElementById('pm-status').textContent = '❌ ' + (r.error || 'VLC failed');
      document.getElementById('pm-status').className = 'status-msg err';
    }
  } catch(e) {
    btn.disabled = false; btn.textContent = '▶ Play';
    document.getElementById('pm-status').textContent = '❌ ' + e.message;
    document.getElementById('pm-status').className = 'status-msg err';
  }
}

async function stopStream(channelId) {
  const cid = channelId || (_nextAiring && _nextAiring.channel_id) || '';
  const r = await post('/epg-web/api/play/stop', {channel_id: cid});
  if (r.ok) _updateNowPlaying(r.streams);
  // Reset modal play button if stopped channel matches open modal
  if (_nextAiring && cid === _nextAiring.channel_id) {
    const btn = document.getElementById('pm-play-btn');
    if (btn) { btn.textContent = '▶ Play'; btn.disabled = false; btn.onclick = playStream; }
  }
}

async function recordNext() {
  if (!_nextAiring) return;
  await recordAiring(_nextAiring, _nextAiring._title);
}

function recordMainSeriesButton() {
  if (_currentProg && _currentProg.sports_event) return recordWeekly();
  return recordSeries('pm-weekly-btn');
}

async function recordWeekly() {
  if (!_nextAiring || !_currentProg) return;
  const btn = document.getElementById('pm-weekly-btn');
  btn.disabled = true; btn.textContent = '⏳ Saving…';
  try {
    const r = await post('/epg-web/api/record/weekly', {
      title: _currentProg.title,
      channel_id: _nextAiring.channel_id,
      channel_name: _nextAiring.channel_name || _nextAiring.channel || _nextAiring.channel_id,
      start_ts: _nextAiring.start_ts,
      stop_ts: _nextAiring.stop_ts,
      sports_event: !!_currentProg.sports_event,
    });
    if (!r.ok) throw Error(r.error || 'Could not save weekly recording');
    btn.textContent = '✅ Recording series';
    document.getElementById('pm-status').textContent =
      `✅ "${_currentProg.title}" will record every ${r.weekday} around ${r.time} on ${_nextAiring.channel_name || _nextAiring.channel_id}` +
      (r.current_queued ? ' — today’s remaining time is recording too' : '');
    document.getElementById('pm-status').className = 'status-msg ok';
    startRecPoll();
  } catch (e) {
    btn.disabled = false; btn.textContent = '📅 Record series';
    document.getElementById('pm-status').textContent = '❌ ' + e.message;
    document.getElementById('pm-status').className = 'status-msg err';
  }
}

async function recordSeries(buttonId) {
  const title = _currentProg && _currentProg.title;
  if (!title) return;
  const btn = document.getElementById(buttonId || 'pm-series-btn');
  const idleLabel = btn.id === 'pm-weekly-btn' ? '📺 Record series' : '📺 Record all episodes';
  btn.disabled = true; btn.textContent = '⏳ Scheduling…';
  try {
    const r = await post('/epg-web/api/record/series', {title});
    if (r.ok) {
      btn.textContent = btn.id === 'pm-weekly-btn' ? `✅ Recording series (${r.scheduled})` : `✅ Episodes (${r.scheduled})`;
      document.getElementById('pm-status').textContent = r.scheduled
        ? `📺 Recurring recording set for "${title}" — ${r.scheduled} missing episode${r.scheduled === 1 ? '' : 's'} queued`
        : `📺 Recurring recording set for "${title}" — no new missing episodes are in the guide yet; future ones will be added automatically`;
      document.getElementById('pm-status').className = 'status-msg ok';
      loadSeriesRecordings();
    } else {
      btn.disabled = false; btn.textContent = idleLabel;
      document.getElementById('pm-status').textContent = '❌ ' + (r.error || 'Failed');
      document.getElementById('pm-status').className = 'status-msg err';
    }
  } catch (e) {
    btn.disabled = false; btn.textContent = idleLabel;
    document.getElementById('pm-status').textContent = '❌ Scheduling failed: ' + e.message;
    document.getElementById('pm-status').className = 'status-msg err';
  }
}

async function cancelSeries(title) {
  if (!confirm(`Stop recording series "${title}"?`)) return;
  const r = await post('/epg-web/api/record/series/cancel', {title});
  if (r.ok) loadSeriesRecordings();
}

async function loadSeriesRecordings() {
  try {
    const d = await (await fetch('/epg-web/api/record/series')).json();
    const el = document.getElementById('series-list');
    if (!el) return;
    const active = (d.series || []).filter(s => s.active);
    const inactive = (d.series || []).filter(s => !s.active);
    const seriesCount = document.getElementById('series-count');
    if (seriesCount) seriesCount.textContent = '(' + active.length + ')';
    applySections();
    if (!d.series || !d.series.length) {
      el.innerHTML = '<div style="color:#64748b;font-size:13px;">No recurring recordings set up.</div>';
      return;
    }
    const renderRow = (s) => `
      <div style="display:flex;align-items:center;gap:12px;padding:8px 0;border-bottom:1px solid #1e293b;">
        <span style="flex:1;font-size:13px;color:${s.active?'#e2e8f0':'#64748b'};">${esc(s.title)}</span>
        <span style="font-size:11px;color:#94a3b8;min-width:90px;">${s.upcoming} upcoming</span>
        ${s.active
          ? `<button class="btn btn-ghost btn-sm" onclick="cancelSeries(${JSON.stringify(s.title).replace(/"/g,'&quot;')})" style="font-size:11px;color:#ef4444;border-color:#ef4444;">❌ Cancel</button>`
          : `<span style="font-size:11px;color:#64748b;">Cancelled</span>`
        }
      </div>`;
    el.innerHTML =
      (active.length ? '<div style="font-size:11px;color:#3b82f6;font-weight:600;margin-bottom:6px;">ACTIVE</div>' + active.map(renderRow).join('') : '') +
      (inactive.length ? '<div style="font-size:11px;color:#64748b;font-weight:600;margin:12px 0 6px;">CANCELLED</div>' + inactive.map(renderRow).join('') : '');
  } catch(e) {}
}

function fmtSize(bytes) {
  if (bytes >= 1e9) return (bytes/1e9).toFixed(2) + ' GB';
  if (bytes >= 1e6) return (bytes/1e6).toFixed(1) + ' MB';
  return (bytes/1e3).toFixed(0) + ' KB';
}

async function loadRecFiles() {
  const list  = document.getElementById('rec-files-list');
  const empty = document.getElementById('rec-files-empty');
  const total = document.getElementById('rec-files-total');
  const delbtn = document.getElementById('rec-delete-btn');
  if (!list) return;
  list.innerHTML = '<div style="color:#64748b;font-size:13px;">Loading...</div>';
  try {
    const d = await (await fetch('/epg-web/api/recordings/files')).json();
    if (!d.ok || !d.files.length) {
      list.innerHTML = ''; empty.style.display = '';
      total.textContent = ''; delbtn.style.display = 'none';
      return;
    }
    empty.style.display = 'none';
    total.textContent = `${d.files.length} files - ${fmtSize(d.total)}`;
    list.innerHTML = d.files.map(f => `
      <div style="display:flex;align-items:center;gap:10px;padding:7px 0;border-bottom:1px solid #1e293b;">
        <input type="checkbox" class="rec-file-chk" data-name="${esc(f.name)}"
               onchange="updateRecDeleteBtn()" style="flex-shrink:0;">
        <span style="flex:1;font-size:12px;color:#e2e8f0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(f.name)}">${esc(f.name)}</span>
        <span style="font-size:11px;color:#64748b;white-space:nowrap;">${fmtSize(f.size)}</span>
        <span style="font-size:11px;color:#475569;white-space:nowrap;">${esc(f.mtime_fmt)}</span>
      </div>`).join('');
    delbtn.style.display = 'none';
  } catch(e) { list.innerHTML = '<div style="color:#ef4444;">Error loading files.</div>'; }
}

function updateRecDeleteBtn() {
  const checked = document.querySelectorAll('.rec-file-chk:checked').length;
  const btn = document.getElementById('rec-delete-btn');
  if (!btn) return;
  btn.style.display = checked > 0 ? '' : 'none';
  btn.textContent = `\\u{1F5D1} Delete Selected (${checked})`;
}

async function deleteSelectedRecordings() {
  const checked = [...document.querySelectorAll('.rec-file-chk:checked')].map(c => c.dataset.name);
  if (!checked.length) return;
  if (!confirm(`Delete ${checked.length} file(s)? This cannot be undone.`)) return;
  const btn = document.getElementById('rec-delete-btn');
  btn.disabled = true; btn.textContent = 'Deleting...';
  const r = await post('/epg-web/api/recordings/delete', {files: checked});
  if (r.errors && r.errors.length) alert('Errors:\\n' + r.errors.join('\\n'));
  await loadRecFiles();
  loadDiskUsage();
}

function closeExpiredPanel() {
  const p = document.getElementById('rec-expired-panel');
  if (p) p.style.display = 'none';
}

async function showExpiredRecordings() {
  const panel = document.getElementById('rec-expired-panel');
  if (!panel) return;
  panel.style.display = '';
  await loadExpiredRecordings();
}

async function loadExpiredRecordings() {
  const list  = document.getElementById('rec-expired-list');
  const total = document.getElementById('rec-expired-total');
  const delbtn = document.getElementById('rec-expired-delete-btn');
  const days  = document.getElementById('rec-expired-days')?.value || 14;
  if (!list) return;
  list.innerHTML = '<div style="color:#64748b;font-size:13px;">Loading...</div>';
  try {
    const d = await (await fetch(`/epg-web/api/recordings/expired?days=${days}`)).json();
    if (!d.ok || !d.files.length) {
      list.innerHTML = '<div style="color:#64748b;font-size:13px;">No expired recordings found.</div>';
      total.textContent = '';
      delbtn.style.display = 'none';
      return;
    }
    total.textContent = `${d.files.length} files - ${fmtSize(d.total)}`;
    list.innerHTML = d.files.map(f => `
      <div style="display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid #1e293b;">
        <span style="flex:1;font-size:12px;color:#e2e8f0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(f.name)}">${esc(f.name)}</span>
        <span style="font-size:11px;color:#64748b;white-space:nowrap;">${fmtSize(f.size)}</span>
        <span style="font-size:11px;color:#475569;white-space:nowrap;">${esc(f.mtime_fmt)}</span>
      </div>`).join('');
    delbtn.style.display = '';
    delbtn.textContent = `Delete All Expired (${d.files.length})`;
    delbtn.dataset.files = JSON.stringify(d.files.map(f => f.name));
  } catch(e) { list.innerHTML = '<div style="color:#ef4444;">Error loading expired files.</div>'; }
}

async function deleteExpiredRecordings() {
  const delbtn = document.getElementById('rec-expired-delete-btn');
  const files = JSON.parse(delbtn.dataset.files || '[]');
  if (!files.length) return;
  if (!confirm(`Permanently delete ${files.length} expired recording(s) and their DB records?`)) return;
  delbtn.disabled = true; delbtn.textContent = 'Deleting...';
  const r = await post('/epg-web/api/recordings/delete', {files});
  if (r.errors && r.errors.length) alert('Errors:\\n' + r.errors.join('\\n'));
  await loadExpiredRecordings();
  await loadRecFiles();
  loadDiskUsage();
}

let _diskWarnYellow = 75;
let _diskWarnRed    = 90;

function _diskColor(pct) {
  return pct >= _diskWarnRed ? '#ef4444' : pct >= _diskWarnYellow ? '#f59e0b' : '#22c55e';
}

async function loadStorageBar() {
  const bar = document.getElementById('storage-bar');
  if (!bar) return;
  try {
    const d = await (await fetch('/epg-web/api/disk')).json();
    if (!d.ok || !d.disks.length) { bar.innerHTML = ''; return; }
    _diskWarnYellow = d.warn_yellow || 75;
    _diskWarnRed    = d.warn_red    || 90;
    bar.innerHTML = d.disks.map(disk => {
      if (disk.error) return `<span style="color:#64748b;">💾 ${esc(disk.label)}: <span style="color:#ef4444;">${disk.error === 'Not mounted' ? 'not mounted' : 'not reporting'}</span></span>`;
      const color = _diskColor(disk.pct);
      const freeGB = (disk.free / 1e9).toFixed(1);
      return `<span title="${esc(disk.mount)}" style="display:flex;align-items:center;gap:6px;">
        <span style="color:#94a3b8;">💾 ${esc(disk.label)}</span>
        <span style="display:inline-block;width:60px;height:5px;background:#1e293b;border-radius:3px;overflow:hidden;">
          <span style="display:block;height:100%;width:${disk.pct}%;background:${color};border-radius:3px;"></span>
        </span>
        <span style="color:${color};font-weight:600;">${freeGB} GB free</span>
        <span style="color:#475569;">(${disk.pct}% used)</span>
      </span>`;
    }).join('<span style="color:#1e293b;">│</span>');
  } catch(e) { bar.innerHTML = ''; }
}

function loadDiskUsage() { loadStorageTab(); }  // legacy alias

async function loadStorageTab() {
  const el = document.getElementById('storage-tab-list');
  if (!el) return;
  el.innerHTML = '<div style="color:#64748b;font-size:13px;">Checking…</div>';
  try {
    const d = await (await fetch('/epg-web/api/disk')).json();
    _diskWarnYellow = d.warn_yellow || 75;
    _diskWarnRed    = d.warn_red    || 90;
    // Populate threshold inputs
    const yi = document.getElementById('thresh-yellow');
    const ri = document.getElementById('thresh-red');
    if (yi) yi.value = _diskWarnYellow;
    if (ri) ri.value = _diskWarnRed;
    // Populate paths list
    const cfg2 = await (await fetch('/epg-web/api/config')).json();
    const pl = document.getElementById('storage-paths-list');
    if (pl) {
      const builtIn = [
        {label: 'NAS – recordings folder', key: 'rec_path',  val: cfg2.rec_path  || ''},
        {label: 'NAS – Plex',       key: 'plex_path', val: cfg2.plex_path || ''},
        {label: 'NAS – EPG',        key: 'guide_path',val: cfg2.guide_path|| ''},
        {label: 'Mac mini disks',    key: 'recorder',  val: 'reported by the recorder: its recordings drive and its internal disk'},
      ];
      const custom = cfg2.disk_custom_paths || [];
      pl.innerHTML = builtIn.map(b => `
        <div style="display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid #1e293b;font-size:13px;">
          <span style="min-width:140px;color:#94a3b8;">${esc(b.label)}</span>
          <span style="color:#64748b;flex:1;">${esc(b.val)}</span>
          <span style="font-size:11px;color:#475569;">from Settings</span>
        </div>`).join('')
        + custom.map((c,i) => `
        <div style="display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid #1e293b;font-size:13px;">
          <span style="min-width:140px;color:#e2e8f0;">${esc(c.label)}</span>
          <span style="color:#64748b;flex:1;">${esc(c.path)}</span>
          <button class="btn btn-ghost btn-sm" style="color:#ef4444;" onclick="removeCustomPath(${i})">✕ Remove</button>
        </div>`).join('');
    }
    if (!d.ok || !d.disks.length) { el.innerHTML = '<div style="color:#64748b;">No volumes found.</div>'; return; }
    el.innerHTML = d.disks.map(disk => {
      if (disk.error) return `
        <div style="display:flex;align-items:center;gap:12px;padding:10px 0;border-bottom:1px solid #1e293b;">
          <span style="min-width:140px;font-size:13px;color:#94a3b8;">${esc(disk.label)}</span>
          <span style="font-size:12px;color:#ef4444;">⚠ ${esc(disk.error)}</span>
        </div>`;
      const color = _diskColor(disk.pct);
      const freeGB  = (disk.free  / 1e9).toFixed(1);
      const totalGB = (disk.total / 1e9).toFixed(1);
      return `
        <div style="padding:10px 0;border-bottom:1px solid #1e293b;">
          <div style="display:flex;align-items:center;gap:10px;margin-bottom:6px;">
            <span style="min-width:140px;font-size:13px;color:#e2e8f0;font-weight:500;">${esc(disk.label)}</span>
            <span style="font-size:12px;color:#64748b;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(disk.mount)}</span>
            <span style="font-size:13px;font-weight:600;color:${color};">${disk.pct}%</span>
            <span style="font-size:12px;color:#64748b;">${freeGB} GB free of ${totalGB} GB</span>
          </div>
          <div style="height:8px;background:#1e293b;border-radius:4px;overflow:hidden;">
            <div style="height:100%;width:${disk.pct}%;background:${color};border-radius:4px;transition:width .4s;"></div>
          </div>
        </div>`;
    }).join('');
  } catch(e) { el.innerHTML = '<div style="color:#ef4444;">Error loading disk info.</div>'; }
}

async function saveThresholds() {
  const y = parseInt(document.getElementById('thresh-yellow').value);
  const r = parseInt(document.getElementById('thresh-red').value);
  const st = document.getElementById('thresh-status');
  if (isNaN(y) || isNaN(r) || y <= 0 || r <= 0 || y >= r) {
    st.textContent = '❌ Yellow must be less than Red, both between 1-99';
    st.className = 'status-msg err'; return;
  }
  const cfg = await (await fetch('/epg-web/api/config')).json();
  cfg.disk_warn_yellow = y;
  cfg.disk_warn_red    = r;
  await post('/epg-web/api/config', cfg);
  _diskWarnYellow = y; _diskWarnRed = r;
  st.textContent = '✅ Saved — storage bar will update on next refresh';
  st.className = 'status-msg ok';
  loadStorageBar();
}

async function addCustomPath() {
  const label = document.getElementById('custom-path-label').value.trim();
  const path  = document.getElementById('custom-path-val').value.trim();
  if (!label || !path) return;
  const cfg = await (await fetch('/epg-web/api/config')).json();
  cfg.disk_custom_paths = cfg.disk_custom_paths || [];
  cfg.disk_custom_paths.push({label, path});
  await post('/epg-web/api/config', cfg);
  document.getElementById('custom-path-label').value = '';
  document.getElementById('custom-path-val').value   = '';
  loadStorageTab();
}

async function removeCustomPath(idx) {
  const cfg = await (await fetch('/epg-web/api/config')).json();
  (cfg.disk_custom_paths || []).splice(idx, 1);
  await post('/epg-web/api/config', cfg);
  loadStorageTab();
}

function closeProg() {
  document.getElementById('prog-modal-overlay').style.display = 'none';
  // reset play button for next open (VLC keeps running)
  const btn = document.getElementById('pm-play-btn');
  btn.textContent = '▶ Play'; btn.disabled = false;
  btn.onclick = playStream;
}
async function togglePrivateWanted(title, year, makePrivate) {
  const r = await post('/epg-web/api/wanted/private', {title, year, private: makePrivate});
  if (!r.ok) { alert(r.error || 'Could not change it'); return; }
  loadRecs();
}
async function recordAiring(airing, title, button, allowCommercialMovie=false, year='', confirmChannel=false) {
  const modalGeneration = _modalGeneration;
  const btn = button || event.target;
  btn.disabled = true; btn.textContent = '…';
  let r;
  try { r = await post('/epg-web/api/record', {
    title:      title,
    channel_id: airing.channel_id,
    channel_name: airing.channel_name || airing.channel || airing.channel_id,
    stream_provider: airing.stream_provider || '',
    start_ts:   airing.start_ts,
    stop_ts:    airing.stop_ts,
    episode_title: airing.episode_title || '',
    season_num: airing.season_num,
    episode_num: airing.episode_num,
    sports_event: !!(airing.sports_event || (_currentProg && _currentProg.sports_event)),
    allow_commercial_movie: allowCommercialMovie,
    ask_channel: true, confirm_channel: confirmChannel || undefined,
    // Private is asked for only while the window shows THIS film.  A Wanted film marked private
    // is private anyway: the server knows.
    private: ((_currentProg && _currentProg.title === title && (document.getElementById('pm-private') || {}).checked) ? true : undefined),
    // The year must belong to THIS title: the programme window's year only counts while
    // that window shows the same title (it can be left over from a different film).
    year: String(year || airing.year || ((_currentProg && _currentProg.title === title) ? _currentInfoYear : '') || '').slice(0, 4),
  }); } catch (e) { r = {ok: false, error: 'Could not reach the dashboard: ' + e.message}; }
  if (r.ok) {
    btn.textContent = '✅ Scheduled';
    btn.style.background = '#166534';
    const sourceText = r.source === 'eaglecast' ? 'on Eaglecast'
      : r.fallback_reason ? `on PrimeStreams — ${r.fallback_reason}`
      : 'on PrimeStreams';
    if (modalGeneration === _modalGeneration) {
      const overtime = Number(r.overtime_cushion_minutes || 0);
      reportRecordResult(r.dup ? `✅ "${title}" is already scheduled`
        : `✅ "${title}" queued ${sourceText}` + (overtime ? ` — includes ${overtime} minutes for overtime` : '')
          + (r.stopped_capture ? ' — the 24/7 capture was using PrimeStreams and is being stopped to make room' : ''), 'ok');
    }
    startRecPoll();
    refreshGuideRecMap().then(() => renderGuide());
    refreshGuideForFilters();
  } else {
    btn.disabled = false; btn.textContent = allowCommercialMovie ? '● Record remaining' : '⏱ Record';
    if (r.slot_full) showSlotFullModal(r, () => recordAiring(airing, title, btn, allowCommercialMovie, year));
    else if (r.channel_warning) showChannelWarningModal(r, () => recordAiring(airing, title, btn, allowCommercialMovie, year, true));
    // Shown in the programme window and in the Wanted list's status line: a Record pressed in the
    // Wanted list has no programme window open, so a message only there would be invisible.
    reportRecordResult('❌ ' + (r.error || 'Failed'), 'err');
  }
}
function reportRecordResult(text, cls) {
  ['pm-status', 'rec-status'].forEach(id => {
    const e = document.getElementById(id);
    if (e) { e.textContent = text; e.className = 'status-msg ' + cls; }
  });
}

// ── Recordings panel ──────────────────────────────────────────────────────────
let _recPoll = null;
function startRecPoll() {
  if (_recPoll) return;
  _recPoll = setInterval(updateRecPanel, 3000);
  updateRecPanel();
}
// ── Recordings window: recording now, coming up, recently finished ──────────
let _recWindowTimer = null;
function _recClock(ts) {
  return new Date(ts * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
}
function _recDay(ts, now) {
  const d = new Date(ts * 1000), today = new Date(now * 1000);
  const days = Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate())
    - new Date(today.getFullYear(), today.getMonth(), today.getDate())) / 86400000);
  if (days === 0) return 'Today';
  if (days === 1) return 'Tomorrow';
  return d.toLocaleDateString([], {weekday: 'short', month: 'short', day: 'numeric'});
}
function _recIn(seconds) {
  const m = Math.max(0, Math.round(seconds / 60));
  if (m < 60) return m + ' min';
  const h = Math.floor(m / 60);
  return h + ' h' + (m % 60 ? ' ' + (m % 60) + ' min' : '');
}
function _recStreamText(s) {
  if (!s) return '';
  const parts = [];
  if (s.width && s.height) parts.push(s.width + '×' + s.height);
  if (s.fps) parts.push(String(Math.round(s.fps * 100) / 100) + ' fps');
  if (s.video_codec) parts.push(String(s.video_codec).toUpperCase());
  if (s.audio_codec) parts.push(String(s.audio_codec).toUpperCase() + (s.audio_channels ? ' ' + s.audio_channels + 'ch' : ''));
  if (s.total_bitrate) parts.push((s.total_bitrate / 1000000).toFixed(1) + ' Mbps');
  return parts.join(' · ');
}
function _recBadge(provider) {
  return provider === 'eaglecast'
    ? '<span style="color:#fbbf24;font-size:11px;">🦅 EC</span>'
    : '<span style="color:#60a5fa;font-size:11px;">PS</span>';
}
function renderRecWindow(d) {
  const now = d.now;
  const row = (inner) => '<div style="padding:8px 0;border-bottom:1px solid #1e293b;">' + inner + '</div>';
  let html = '';
  html += '<h4 style="margin:0 0 6px;color:#fca5a5;">🔴 Recording now</h4>';
  if (!d.recording.length && !d.finishing.length) html += '<div style="color:#64748b;padding:6px 0;">Nothing is recording.</div>';
  d.recording.forEach(r => {
    const total = Math.max(1, r.stop_ts - r.start_ts);
    const pct = Math.max(0, Math.min(100, Math.round((now - r.start_ts) / total * 100)));
    html += row('<div style="display:flex;gap:8px;align-items:center;"><strong style="flex:1;">' + esc(r.title) + '</strong>'
      + _recBadge(r.provider) + '<button class="btn btn-danger btn-sm" style="margin:0;" data-id="' + esc(r.id) + '" onclick="cancelRecFromWindow(this.dataset.id)">■ Stop</button></div>'
      + '<div style="color:#94a3b8;font-size:12px;margin:3px 0;">' + esc(r.channel) + ' · started ' + _recClock(r.start_ts)
      + ' · ends ' + _recClock(r.stop_ts) + ' · ' + _recIn(Math.max(0, r.stop_ts - now)) + ' left</div>'
      + '<div style="background:#1e293b;border-radius:4px;height:6px;"><div style="background:#ef4444;width:' + pct + '%;height:6px;border-radius:4px;"></div></div>');
  });
  d.finishing.forEach(r => {
    html += row('<strong>' + esc(r.title) + '</strong> <span style="color:#94a3b8;font-size:12px;">· ' + esc(r.status.replace('_', ' ')) + '</span>');
  });
  html += '<h4 style="margin:14px 0 6px;color:#93c5fd;">⏱ Coming up' + (d.upcoming_total ? ' (' + d.upcoming_total + ')' : '') + '</h4>';
  if (!d.upcoming.length) html += '<div style="color:#64748b;padding:6px 0;">Nothing scheduled.</div>';
  d.upcoming.forEach(r => {
    html += row('<div style="display:flex;gap:8px;align-items:center;"><span style="width:130px;color:#cbd5e1;">' + _recDay(r.start_ts, now) + ' ' + _recClock(r.start_ts) + '</span>'
      + '<strong style="flex:1;">' + esc(r.title) + '</strong>' + _recBadge(r.provider) + '</div>'
      + '<div style="color:#94a3b8;font-size:12px;margin-left:138px;">' + esc(r.channel) + ' · in ' + _recIn(Math.max(0, r.start_ts - now)) + '</div>');
  });
  html += '<h4 style="margin:14px 0 6px;color:#86efac;">✔ Recently finished</h4>';
  if (!d.recent.length) html += '<div style="color:#64748b;padding:6px 0;">Nothing in the last 12 hours.</div>';
  d.recent.forEach(r => {
    const good = r.status === 'done' || r.status === 'done_ts';
    html += row('<div style="display:flex;gap:8px;"><span style="width:130px;color:#94a3b8;">' + _recDay(r.stop_ts, now) + ' ' + _recClock(r.stop_ts) + '</span>'
      + '<strong style="flex:1;">' + esc(r.title) + '</strong><span style="color:' + (good ? '#86efac' : '#fca5a5') + ';font-size:12px;">'
      + esc(r.status.replace(/_/g, ' ')) + '</span>'
      + ((r.status === 'failed' || r.status === 'error') ? '<button class="btn btn-ghost btn-sm" style="margin:0;" title="The file is fine - show this as done" data-id="' + esc(r.id) + '" onclick="markRecFinished(this.dataset.id)">Mark finished</button>' : '')
      + '</div>'
      + (!good && r.note ? '<div style="color:#94a3b8;font-size:12px;margin-left:138px;">' + esc(r.note.slice(0, 140)) + '</div>' : ''));
  });
  // The recorder's version and whether it is checking in.
  let tone = '#94a3b8', text = 'Recorder: no check-in since the server started';
  if (d.agent) {
    const secs = Math.round(d.agent.seconds_ago);
    tone = secs < 60 ? '#86efac' : (secs < 300 ? '#fbbf24' : '#fca5a5');
    text = 'Recorder ' + esc(d.agent.version || 'version unknown') + ' · last check-in '
      + (secs < 90 ? secs + ' s' : _recIn(secs)) + ' ago';
  }
  html += '<div style="margin-top:14px;padding-top:8px;border-top:1px solid #1e293b;font-size:12px;color:' + tone + ';">' + text + '</div>';
  return html;
}
async function _fetchRecOverview() {
  const r = await fetch('/epg-web/api/recordings/overview');
  return r.json();
}
async function refreshRecBadge() {
  const btn = document.getElementById('rec-window-btn');
  if (!btn) return;
  try {
    const d = await _fetchRecOverview();
    if (!d.ok) return;
    const n = d.recording.length;
    const next = d.upcoming[0];
    btn.textContent = '⏺ ' + (n ? n + ' recording' : 'Recordings') + (next ? ' · next ' + _recClock(next.start_ts) : '');
    btn.style.color = n ? '#fca5a5' : '';
  } catch (e) { /* leave the label as it is */ }
}
async function refreshRecWindow() {
  const body = document.getElementById('rec-window-body');
  if (!body) return;
  try {
    const d = await _fetchRecOverview();
    body.innerHTML = d.ok ? renderRecWindow(d) : '<div style="color:#fca5a5;">Could not load recordings: ' + esc(d.error || '') + '</div>';
  } catch (e) { body.innerHTML = '<div style="color:#fca5a5;">Could not load recordings: ' + esc(e.message) + '</div>'; }
}
async function refreshRecWindowNow() {
  const b = document.getElementById('rec-window-refresh');
  if (b) { b.disabled = true; b.textContent = '↻ Refreshing…'; }
  try { await refreshRecWindow(); refreshRecBadge(); }
  finally {
    const again = document.getElementById('rec-window-refresh');
    if (again) { again.disabled = false; again.textContent = '↻ Refresh'; }
  }
}
function closeRecWindow() {
  const o = document.getElementById('rec-window');
  if (o) o.remove();
  if (_recWindowTimer) { clearInterval(_recWindowTimer); _recWindowTimer = null; }
}
function openRecWindow() {
  closeRecWindow();
  const o = document.createElement('div');
  o.id = 'rec-window';
  o.style.cssText = 'position:fixed;inset:0;z-index:100002;background:rgba(0,0,0,.7);display:flex;align-items:flex-start;justify-content:center;padding:40px 12px;overflow:auto;';
  o.innerHTML = '<div style="background:#111827;border:1px solid #334155;border-radius:12px;max-width:760px;width:100%;padding:18px 22px;color:#e2e8f0;">'
    + '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;"><h3 style="margin:0;">Recordings</h3>'
    + '<div style="display:flex;gap:8px;"><button id="rec-window-refresh" class="btn btn-ghost btn-sm" style="margin:0;" onclick="refreshRecWindowNow()" title="Reload this list now (it also updates by itself every 10 seconds)">↻ Refresh</button>'
    + '<button class="btn btn-ghost btn-sm" style="margin:0;" onclick="closeRecWindow()">✕ Close</button></div></div>'
    + '<div id="rec-window-body" style="font-size:13px;">Loading…</div></div>';
  o.onclick = e => { if (e.target === o) closeRecWindow(); };
  document.body.appendChild(o);
  refreshRecWindow();
  _recWindowTimer = setInterval(refreshRecWindow, 10000);
}
async function cancelRecFromWindow(id) {
  if (!confirm('Stop this recording?')) return;
  await post('/epg-web/api/record/cancel', {id});
  await refreshRecWindow();
  refreshRecBadge();
}
async function markRecFinished(id) {
  if (!confirm('Show this recording as finished? Only do this if you have checked the file is complete.')) return;
  const r = await (await post('/epg-web/api/recordings/mark-finished', {id})).json();
  if (!r.ok) alert(r.error || 'Could not mark it finished');
  await refreshRecWindow();
}
setInterval(refreshRecBadge, 30000);
refreshRecBadge();
// Show the Active Recordings panel as soon as the page opens, not only after a recording is
// scheduled or stopped here; it hides itself and stops polling when nothing is active.
startRecPoll();

async function updateRecPanel() {
  const d = await (await fetch('/epg-web/api/record/status')).json();
  const recs = Object.entries(d.recordings || {});
  if (recs.length === 0) {
    document.getElementById('rec-panel').style.display = 'none';
    return;
  }
  document.getElementById('rec-panel').style.display = 'block';
  const countEl = document.getElementById('recs-count');
  if (countEl) countEl.textContent = '(' + recs.length + ')';
  applySections();
  const statusIcons = {
    queued:'⏳', scheduled:'⏱', recording:'🔴', converting:'⚙️',
    agent_claimed:'🤝', preflight:'🔎', waiting:'⏳',
    awaiting_transfer:'💾', transferring:'📤', copying:'📤',
    done:'✅', done_ts:'✅', skipped_existing_better:'⏭️',
    error:'❌', failed:'❌', cancelled:'🚫'
  };
  const now = Date.now() / 1000;
  const activeStates = ['queued','scheduled','agent_claimed','preflight','waiting',
                        'recording','awaiting_transfer','transferring','copying'];
  const startStates = ['queued','scheduled','agent_claimed','preflight','waiting'];
  const baseOf = r => (r.status||'').split('(')[0].trim();
  recs.sort((x, y) => {
    const ax = activeStates.includes(baseOf(x[1])) ? 0 : 1, ay = activeStates.includes(baseOf(y[1])) ? 0 : 1;
    if (ax !== ay) return ax - ay;
    return (x[1].start_ts || 0) - (y[1].start_ts || 0);
  });
  document.getElementById('rec-list').innerHTML = recs.map(([id, r]) => {
    const baseStatus = baseOf(r);
    const icon = statusIcons[baseStatus] || '•';
    const active = activeStates.includes(baseStatus);
    const ep = (r.season_num != null && r.episode_num != null)
      ? ' · S' + String(r.season_num).padStart(2, '0') + 'E' + String(r.episode_num).padStart(2, '0') + (r.episode_title ? ' ' + r.episode_title : '')
      : (r.episode_title ? ' · ' + r.episode_title : '');
    const bits = [];
    if (r.channel) bits.push(esc(r.channel));
    bits.push(_recBadge(r.stream_provider));
    if (r.start_ts && r.stop_ts) {
      bits.push(esc(_recDay(r.start_ts, now) + ' ' + _recClock(r.start_ts) + ' – ' + _recClock(r.stop_ts)));
      if (startStates.includes(baseStatus) && r.start_ts > now) bits.push('starts in ' + esc(_recIn(r.start_ts - now)));
      if (baseStatus === 'recording' && r.stop_ts > now) bits.push(esc(_recIn(r.stop_ts - now)) + ' left');
    }
    const stream = _recStreamText(r.stream_info);
    const pct = (baseStatus === 'recording' && r.start_ts && r.stop_ts && r.stop_ts > r.start_ts)
      ? Math.max(0, Math.min(100, (now - r.start_ts) / (r.stop_ts - r.start_ts) * 100)) : null;
    return `<div style="padding:7px 0;border-bottom:1px solid #1e1e1e;font-size:13px;">
      <div style="display:flex;align-items:center;gap:10px;">
        <span style="font-size:16px;">${icon}</span>
        <span style="flex:1;color:#c7d2e7;">${esc(r.title)}<span style="color:#94a3b8;">${esc(ep)}</span></span>
        <span style="color:#64748b;font-size:11px;">${esc(r.status)}</span>
        ${active ? `<button class="btn btn-danger btn-sm" onclick="cancelRec('${id}')">■</button>` : ''}
      </div>
      <div style="margin:3px 0 0 26px;color:#64748b;font-size:11px;">${bits.join(' · ')}</div>
      ${stream ? `<div style="margin:2px 0 0 26px;color:#475569;font-size:11px;font-family:monospace;">${esc(stream)}</div>` : ''}
      ${pct !== null ? `<div style="margin:5px 0 0 26px;height:3px;background:#1e293b;border-radius:2px;"><div style="width:${pct.toFixed(1)}%;height:3px;background:#ef4444;border-radius:2px;"></div></div>` : ''}
    </div>`;
  }).join('');
  // Stop polling when nothing active
  const anyActive = recs.some(([,r]) => {
    const s = (r.status||'').split('(')[0].trim();
    return ['queued','scheduled','agent_claimed','preflight','waiting','recording',
            'converting','awaiting_transfer','transferring','copying'].includes(s);
  });
  if (!anyActive) { clearInterval(_recPoll); _recPoll = null; }
}
async function cancelRec(id, refreshSchedule=false) {
  const result = await post('/epg-web/api/record/cancel', {id});
  await updateRecPanel();
  if (refreshSchedule) await loadSchedule();
  if (!result.ok && result.error) setGS(result.error, 'err');
  return result;
}

// ── Plex Series ──────────────────────────────────────────────────────────────
let _plexSeries = [];
let _plexSeriesPoll = null;
async function loadPlexSeries() {
  const status = document.getElementById('plex-series-status');
  const list = document.getElementById('plex-series-list');
  if (_plexSeriesPoll) clearTimeout(_plexSeriesPoll);
  status.textContent = 'Starting Plex Series scan…';
  list.innerHTML = '';
  try {
    await post('/epg-web/api/plex/series-scan', {});
    pollPlexSeriesScan();
  } catch (e) {
    setEl('plex-series-status', 'Could not scan Plex TV: ' + e.message, 'err');
  }
}
function updatePlexSeriesProgress(scan) {
  const wrap = document.getElementById('plex-series-progress');
  const bar = document.getElementById('plex-series-progress-bar');
  const label = document.getElementById('plex-series-progress-label');
  const total = Number(scan.total || 0), completed = Number(scan.completed || 0);
  const percent = total ? Math.min(100, Math.round(completed * 100 / total)) : (scan.running ? 8 : 100);
  wrap.style.display = 'block';
  bar.style.width = percent + '%';
  label.textContent = total ? `${scan.phase || 'Scanning'} — ${completed} of ${total} series` : (scan.phase || 'Scanning');
}
async function pollPlexSeriesScan() {
  try {
    const d = await (await fetch('/epg-web/api/plex/series-scan')).json();
    updatePlexSeriesProgress(d);
    if (d.running) {
      _plexSeriesPoll = setTimeout(pollPlexSeriesScan, 350);
      return;
    }
    _plexSeriesPoll = null;
    if (d.error) { setEl('plex-series-status', d.error, 'err'); return; }
    const result = d.result || {};
    _plexSeries = result.series || [];
    setEl('plex-series-status', `${result.series_count || 0} series · ${result.missing_count || 0} episode gap${result.missing_count === 1 ? '' : 's'} detected`, result.missing_count ? 'err' : 'ok');
    renderPlexSeries();
  } catch (e) {
    _plexSeriesPoll = null;
    setEl('plex-series-status', 'Could not scan Plex TV: ' + e.message, 'err');
  }
}
function renderPlexSeries() {
  const list = document.getElementById('plex-series-list');
  const query = (document.getElementById('plex-series-search').value || '').trim().toLowerCase();
  const shows = _plexSeries.filter(show => !query || show.title.toLowerCase().includes(query));
  if (!shows.length) {
    list.innerHTML = _plexSeries.length
      ? '<div style="color:#64748b;padding:8px 0;">No series match that search.</div>'
      : '<div style="color:#64748b;padding:8px 0;">No Plex series were found yet.</div>';
    return;
  }
  list.innerHTML = shows.map(show => {
    const seasons = show.seasons.map(season => {
      const have = season.episodes.length ? season.episodes.map(number => 'E' + number).join(', ') : 'No episodes in Plex';
      const missing = season.missing.length ? (() => {
        const details = season.missing.map(number => {
          const airing = (season.missing_airings || {})[String(number)] || {};
          const label = `E${number}`;
          if (airing.queued) return `<div style="color:#86efac;">${label} · ✓ Queued to record ${esc(airing.queued_fmt)}${airing.queued_channel ? ' · ' + esc(airing.queued_channel) : ''}</div>`;
          if (airing.next_fmt) return `<div style="color:#93c5fd;">${label} · Next guide airing: ${esc(airing.next_fmt)} · ${esc(airing.next_channel || '')}</div>`;
          return `<div style="color:#fca5a5;">${label} · Not currently in the guide</div>`;
        }).join('');
        return `<span style="color:#fca5a5;font-weight:600;">Missing episodes</span><div style="padding:3px 0 0 10px;font-weight:400;">${details}</div>`;
      })() : '<span style="color:#86efac;">No gaps detected</span>';
      return `<div style="padding:5px 0 5px 14px;color:#94a3b8;line-height:1.45;">
        <span style="color:#e2e8f0;font-weight:600;">Season ${season.season}</span> · ${have}<br>${missing}
      </div>`;
    }).join('');
    return `<details style="border-bottom:1px solid #1e293b;padding:10px 0;" ${show.missing_count ? 'open' : ''}>
      <summary style="cursor:pointer;display:flex;align-items:center;gap:10px;">
        <span style="font-weight:650;color:#e2e8f0;flex:1;">${esc(show.title)}${show.tracked ? ' <span style="font-size:10px;color:#60a5fa;border:1px solid #2563eb;border-radius:3px;padding:1px 4px;">TRACKING</span>' : ''}</span>
        <span style="color:#94a3b8;font-size:12px;">${show.episode_count} episode${show.episode_count === 1 ? '' : 's'}</span>
        <span style="font-size:12px;color:${show.missing_count ? '#fca5a5' : '#86efac'};">${show.missing_count ? show.missing_count + ' missing' : (show.catalog_found ? 'Complete' : 'No gaps')}</span>
      </summary>
      <div style="padding-top:7px;">${seasons}</div>
    </details>`;
  }).join('');
}

// ── Recommendations ───────────────────────────────────────────────────────────
async function loadUpgradeOpportunities() {
  const status = document.getElementById('upgrade-status');
  const list = document.getElementById('upgrade-list');
  status.textContent = 'Loading…';
  try {
    const d = await (await fetch('/epg-web/api/upgrade-opportunities')).json();
    if (d.error) { setEl('upgrade-status', d.error, 'err'); return; }
    const rows = d.opportunities || [];
    status.textContent = rows.length
      ? `${rows.length} better-resolution opportunit${rows.length === 1 ? 'y' : 'ies'} found in the current guide scan`
      : 'No unscheduled upgrades found. Refresh Guide to run a new scan.';
    list.innerHTML = rows.map(r => {
      const start = new Date(r.start_ts * 1000).toLocaleString([], {weekday:'short',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});
      const airing = JSON.stringify({channel_id:r.channel_id,channel_name:r.channel_name,start_ts:r.start_ts,stop_ts:r.stop_ts}).replace(/"/g,'&quot;');
      const title = JSON.stringify(r.title).replace(/"/g,'&quot;');
      return `<div style="display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid #1e293b;">
        <span style="flex:1;font-weight:600;">${esc(r.title)} <span style="color:#94a3b8;font-size:11px;font-weight:400;">Plex ${r.existing_height}p → ${r.incoming_height}p · ${esc(r.channel_name)} · ${start}</span></span>
        ${r.scheduled ? '<span class="badge badge-record">Scheduled</span>' : `<button class="btn btn-primary btn-sm" onclick="recordUpgradeOpportunity(this,${airing},${title})">⏱ Record upgrade</button>`}
      </div>`;
    }).join('');
  } catch(e) { setEl('upgrade-status', 'Could not load upgrades: '+e.message, 'err'); }
}
async function recordUpgradeOpportunity(button, airing, title) {
  await recordAiring(airing, title, button);
  await loadUpgradeOpportunities();
}
function wantedAutoStatus(r, a, airingArg, titleArg, yearArg) {
  // A Wanted film records itself.  The list says what is happening instead of offering a Record button
  // (the button comes back only if automatic recording is turned off).
  if (!r.auto_record) {
    return a ? `<button class="btn btn-success btn-sm" onclick="recordAiring(${airingArg},${titleArg},undefined,false,${yearArg})">⏱ Record</button>` : '';
  }
  if (r.scheduled) {
    const when = r.scheduled.start_ts ? new Date(r.scheduled.start_ts * 1000).toLocaleString([], {weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'}) : '';
    return '<span class="badge badge-record" title="' + esc('Scheduled on ' + (r.scheduled.channel || '') + (when ? ', ' + when : '')) + '">⏱ Scheduled</span> '
      + '<span style="color:#94a3b8;font-size:11px;">' + esc((r.scheduled.channel || '') + (when ? ' · ' + when : '')) + '</span>'
      + (r.scheduled.commercial_free === false ? ' <span style="color:#fbbf24;font-size:11px;" title="This airing has commercials. A commercial-free airing on a good channel replaces it automatically when one is found.">⚠ ads</span>' : '');
  }
  if (a && r.auto_reason) return '<span style="color:#fbbf24;font-size:12px;" title="' + esc('Not scheduled: ' + r.auto_reason) + '">Waiting: ' + esc(r.auto_reason) + '</span>';
  if (a && r.channel_poor) return '<span style="color:#fbbf24;font-size:12px;" title="This channel has a poor recording record. It will record from a channel with a better one.">Waiting for a better channel</span>';
  if (a) return '<span style="color:#94a3b8;font-size:12px;" title="Wanted films are scheduled automatically (checked every 30 minutes)">Will record automatically</span>';
  return '';
}
// Draw the wanted titles: three groups, each sorted by the column you picked (if any) and open or closed as you left it.
function renderWantedTable() {
  const recs = window._wantedData || [];
    const tbody = document.getElementById('rec-body');
    const renderRow = (r, groupClass, hidden) => {
      const a = r.next_airing;
      const isSeries = r.type === 'series';
      const titleArg = JSON.stringify(r.title).replace(/"/g,'&quot;');
      const airingArg = a ? JSON.stringify(a).replace(/"/g,'&quot;') : '';
      const yearArg = JSON.stringify(r.year || '').replace(/"/g,'&quot;');
      const action = isSeries
        ? (r.scheduled ? `<span class="badge badge-record" title="Missing episodes are recorded automatically. Next: ${esc(r.scheduled.channel)}">⏱ ${r.scheduled.count} scheduled</span> ` : (r.auto_record ? '<span style="color:#94a3b8;font-size:12px;" title="Missing episodes are recorded automatically when they air">Auto-recording</span> ' : ''))
          + (a ? `<button class="btn btn-primary btn-sm" onclick="openWantedSeries(${titleArg},${airingArg})">📺 Episodes</button>` : '')
        : r.in_plex
          ? (r.upgrade_scheduled
              ? `<span class="badge badge-record" title="A better commercial-free airing was found and scheduled automatically">✓ Upgrade scheduled</span>`
              : (a ? `<button class="btn btn-ghost btn-sm" title="Next commercial-free English airing: ${esc(a.channel || '')}" onclick="checkWantedMovieUpgrade(this,${titleArg},${yearArg})">Check upgrade</button>` : ''))
          : wantedAutoStatus(r, a, airingArg, titleArg, yearArg);
      // The title opens its IMDb page (a search when the title was added without an IMDb id), in a new tab.
      const imdbHref = /^tt[0-9]+$/.test(r.imdb_id || '') ? 'https://www.imdb.com/title/' + r.imdb_id + '/'
        : 'https://www.imdb.com/find/?q=' + encodeURIComponent(r.title + (r.year ? ' ' + r.year : ''));
      return `<tr class="${groupClass || ''}" style="${hidden ? 'display:none;' : ''}">
        <td class="title-cell"><a href="${imdbHref}" target="_blank" rel="noopener noreferrer" title="Open on IMDb" style="color:inherit;text-decoration:none;border-bottom:1px dotted #64748b;">${esc(r.title)}</a> ${r.year?'<span style="color:#555;font-size:11px;">('+r.year+')</span>':''}
          ${r.in_plex?`<span class="badge badge-recorded" title="Found in Plex (${esc(r.plex_kind)})" style="margin-left:5px;">▶ IN PLEX</span>`:''}
          ${(!isSeries && r.year)?`<button class="btn btn-ghost btn-sm" style="margin:0 0 0 5px;padding:1px 6px;${r.private?'color:#c4b5fd;border-color:#7c3aed;':''}" title="${r.private?'Private: recordings go to the private folder, not Plex. Click to make it public.':'Click to record this film privately, outside Plex.'}" onclick="togglePrivateWanted(${titleArg},${yearArg},${r.private?'false':'true'})">${r.private?'🔒 Private':'🔓'}</button>`:''}
          ${(!r.in_plex && r.plex_year_unknown)?`<span class="badge" title="Plex has a folder with this title but no year in its name, so it may be a different film. Rename the folder to Title (Year)." style="margin-left:5px;background:#3a3a3a;color:#cbd5e1;">Plex copy: year unknown</span>`:''}
          <span style="color:#64748b;font-size:10px;margin-left:5px;text-transform:uppercase;">${isSeries ? 'Series · episode tracking' : 'Movie'}</span>
        </td>
        <td class="time-cell" title="${r.added ? 'Added ' + esc(r.added) : ''}" style="white-space:nowrap;${(!r.in_plex && !isSeries && r.age_days >= 30) ? 'color:#fbbf24;' : ''}">${wantedAgeText(r.age_days)}</td>
        <td class="ch-cell">${a ? esc(a.channel) : (r.ad_supported_only ? '<span style="color:#64748b" title="It airs only on channels with ads, which are not offered">Only on channels with ads</span>' : (window._wantedGuideLoading ? '<span style="color:#fbbf24">Guide still loading…</span>' : '<span style="color:#333">Not in guide</span>'))}</td>
        <td class="time-cell">${a ? esc(a.start_fmt) : ''}</td>
        <td class="act-cell">${action}<button class="btn btn-danger btn-sm" onclick='removeWanted(${r.id}, ${isSeries ? 1 : 0})'>✕</button></td>
      </tr>`;
    };
    // Each group can be closed; what you closed is remembered in this browser.
    const shut = wantedCollapsedState();
    const groups = [
      ['movies', 'MOVIES', recs.filter(r => r.type !== 'series' && !r.in_plex)],
      ['in-plex', 'MOVIES — IN PLEX', recs.filter(r => r.type !== 'series' && r.in_plex)],
      ['series', 'SERIES — EPISODE TRACKING', recs.filter(r => r.type === 'series')],
    ];
    tbody.innerHTML = groups.filter(([, , rows]) => rows.length).map(([key, label, rows]) =>
      `<tr id="wanted-head-${key}" onclick="toggleWantedGroup('${key}')" style="cursor:pointer;user-select:none;" title="Click to open or close">`
      + `<td colspan="5" style="padding:14px 0 5px;color:#94a3b8;font-size:11px;font-weight:700;letter-spacing:.1em;"><span class="wanted-arrow">${shut[key] ? '▸' : '▾'}</span> ${label} <span style="color:#64748b;font-weight:500;letter-spacing:0;">(${rows.length})</span></td></tr>`
      + wantedSorted(rows).map(r => renderRow(r, 'wanted-grp-' + key, !!shut[key])).join('')
    ).join('');
    applyWantedCollapse();
  updateWantedSortArrows();
}
// Sorting by a column header: click once to sort, again to reverse.  Age starts with the oldest title.
function wantedSortState() {
  try { return JSON.parse(localStorage.getItem('epg_wanted_sort') || '{}') || {}; } catch (e) { return {}; }
}
function wantedSortValue(r, key) {
  if (key === 'title') return String(r.title || '').toLowerCase();
  if (key === 'age') return (r.age_days === null || r.age_days === undefined) ? -1 : r.age_days;
  if (key === 'channel') return r.next_airing ? String(r.next_airing.channel || '').toLowerCase() : '';
  if (key === 'airs') return (r.next_airing && r.next_airing.start_ts) ? r.next_airing.start_ts : 0;
  return 0;
}
function wantedSorted(rows) {
  const state = wantedSortState();
  if (!state.key) return rows;
  const sign = state.dir === 'desc' ? -1 : 1;
  const empty = r => (state.key === 'channel' && !r.next_airing) || (state.key === 'airs' && !(r.next_airing && r.next_airing.start_ts));
  return rows.slice().sort((a, b) => {
    if (empty(a) !== empty(b)) return empty(a) ? 1 : -1;          // titles with no airing always go last
    const x = wantedSortValue(a, state.key), y = wantedSortValue(b, state.key);
    if (x < y) return -sign;
    if (x > y) return sign;
    return String(a.title || '').toLowerCase() < String(b.title || '').toLowerCase() ? -1 : 1;
  });
}
function sortWantedBy(key) {
  const state = wantedSortState();
  const first = key === 'age' ? 'desc' : 'asc';
  const dir = state.key === key ? (state.dir === 'asc' ? 'desc' : 'asc') : first;
  try { localStorage.setItem('epg_wanted_sort', JSON.stringify({key: key, dir: dir})); } catch (e) { /* not remembered */ }
  renderWantedTable();
}
function updateWantedSortArrows() {
  const state = wantedSortState();
  document.querySelectorAll('.wanted-sort').forEach(span => {
    span.textContent = span.dataset.key === state.key ? (state.dir === 'desc' ? '▼' : '▲') : '';
  });
}
// Open or close a block on the Guide tab (active and upcoming recordings, recurring recordings); remembered in this browser.
const SECTION_BODIES = {recs: ['rec-list'], series: ['series-list']};
function sectionState() {
  try { return JSON.parse(localStorage.getItem('epg_sections_closed') || '{}') || {}; } catch (e) { return {}; }
}
function applySections() {
  const state = sectionState();
  Object.keys(SECTION_BODIES).forEach(key => {
    SECTION_BODIES[key].forEach(id => { const el = document.getElementById(id); if (el) el.style.display = state[key] ? 'none' : ''; });
    const head = document.getElementById('section-head-' + key);
    const arrow = head && head.querySelector('.section-arrow');
    if (arrow) arrow.textContent = state[key] ? '▸' : '▾';
  });
}
function toggleSection(key) {
  const state = sectionState();
  state[key] = !state[key];
  try { localStorage.setItem('epg_sections_closed', JSON.stringify(state)); } catch (e) { /* not remembered */ }
  applySections();
}
document.addEventListener('DOMContentLoaded', applySections);
// Every card on the Recording Health tab opens and closes by clicking its heading (remembered in the browser as epg_health_closed).
function healthClosedState() {
  try { return JSON.parse(localStorage.getItem('epg_health_closed') || '{}') || {}; } catch (e) { return {}; }
}
function setupHealthCards() {
  const pane = document.getElementById('pane-health');
  if (!pane) return;
  if (!document.getElementById('health-collapse-style')) {
    const css = document.createElement('style');
    css.id = 'health-collapse-style';
    css.textContent = '#pane-health .card.health-collapsed > *:not(.health-head) { display: none !important; }';
    document.head.appendChild(css);
  }
  const state = healthClosedState();
  pane.querySelectorAll(':scope > .card').forEach(card => {
    const title = card.querySelector('h2');
    if (!title || title.getAttribute('data-collapsible')) return;
    title.setAttribute('data-collapsible', '1');
    let head = title;
    while (head.parentElement && head.parentElement !== card) head = head.parentElement;
    head.classList.add('health-head');
    const key = title.textContent.trim();
    const arrow = document.createElement('span');
    arrow.className = 'health-arrow';
    arrow.style.cssText = 'display:inline-block;width:16px;';
    title.insertBefore(arrow, title.firstChild);
    title.style.cursor = 'pointer';
    title.style.userSelect = 'none';
    title.title = 'Click to open or close';
    const apply = () => {
      const closed = !!healthClosedState()[key];
      card.classList.toggle('health-collapsed', closed);
      arrow.textContent = closed ? '▸' : '▾';
    };
    title.addEventListener('click', () => {
      const now = healthClosedState();
      now[key] = !now[key];
      try { localStorage.setItem('epg_health_closed', JSON.stringify(now)); } catch (e) { /* not remembered */ }
      apply();
    });
    card.classList.toggle('health-collapsed', !!state[key]);
    arrow.textContent = state[key] ? '▸' : '▾';
  });
}
document.addEventListener('DOMContentLoaded', setupHealthCards);

// Open or close a block on the Recommendations tab (the upgrade card and the three groups of wanted titles).
function wantedCollapsedState() {
  try { return JSON.parse(localStorage.getItem('epg_wanted_collapsed') || '{}') || {}; } catch (e) { return {}; }
}
function applyWantedCollapse() {
  const state = wantedCollapsedState();
  ['upgrade', 'movies', 'in-plex', 'series'].forEach(key => {
    // setEl() rewrites the upgrade message's class, so the upgrade parts are found by id
    const parts = key === 'upgrade' ? ['upgrade-status', 'upgrade-list'].map(id => document.getElementById(id)).filter(Boolean)
                                    : Array.from(document.querySelectorAll('.wanted-grp-' + key));
    parts.forEach(row => { row.style.display = state[key] ? 'none' : ''; });
    const head = document.getElementById(key === 'upgrade' ? 'upgrade-head' : 'wanted-head-' + key);
    const arrow = head && head.querySelector('.wanted-arrow');
    if (arrow) arrow.textContent = state[key] ? '▸' : '▾';
  });
}
function toggleWantedGroup(key) {
  const state = wantedCollapsedState();
  state[key] = !state[key];
  try { localStorage.setItem('epg_wanted_collapsed', JSON.stringify(state)); } catch (e) { /* private browsing: it just will not be remembered */ }
  applyWantedCollapse();
}
// How long a wanted title has been waiting: a quick way to see what is taking its time.
function wantedAgeText(days) {
  if (days === null || days === undefined) return '—';
  if (days < 1) return 'today';
  if (days === 1) return '1 day';
  if (days < 60) return days + ' days';
  return Math.floor(days / 30) + ' months';
}
async function loadRecs() {
  loadUpgradeOpportunities();
  document.getElementById('rec-status').textContent = 'Loading…';
  try {
    const d = await (await fetch('/epg-web/api/recommendations')).json();
    if (d.error) { setEl('rec-status',d.error,'err'); return; }
    const recs = d.recommendations || [];
    setEl('rec-status', recs.length + ' wanted titles' + (d.guide_loading ? ' — the guide is still loading, so airings are not all shown yet' : ''),'');
    // While the complete guide loads after a restart, look again every 20 seconds.
    if (d.guide_loading && !window._wantedReloadTimer) {
      window._wantedReloadTimer = setTimeout(() => { window._wantedReloadTimer = null; loadRecs(); }, 20000);
    }
    window._wantedGuideLoading = !!d.guide_loading;
    window._wantedData = recs;
    renderWantedTable();
  } catch(e) { setEl('rec-status','Failed: '+e.message,'err'); }
}
async function checkWantedMovieUpgrade(btn, title, year) {
  btn.disabled = true; btn.textContent = 'Checking…';
  try {
    const params = new URLSearchParams({title, year: year || ''});
    const d = await (await fetch(`/epg-web/api/recommendations/movie-upgrade?${params}`)).json();
    if (d.better && d.airing) {
      btn.disabled = false; btn.textContent = '⏱ Record upgrade';
      btn.title = d.decision || 'A better commercial-free copy is available';
      btn.onclick = () => recordAiring(d.airing, title, btn);
    } else {
      btn.textContent = d.decision || d.error || 'Plex copy is best';
      btn.title = btn.textContent;
    }
  } catch (e) { btn.textContent = 'Could not compare'; btn.title = e.message; }
}
function openWantedSeries(title, airing) {
  openProg({...airing, title, desc:'', year:'', category:''});
}
async function removeWanted(id, isSeries) {
  if (!confirm('Remove from wanted list?')) return;
  let cancelQueued = false;
  if (isSeries) {
    // Removing a series stops new bookings; offer to cancel the episodes already queued too.
    try {
      const d = await post('/epg-web/api/wanted', {action:'remove', id, preview:true});
      if (d && d.queued > 0) cancelQueued = confirm('It has ' + d.queued + ' queued recording' + (d.queued === 1 ? '' : 's') + '. Also cancel them? (OK = cancel them, Cancel = keep them queued. One already recording is not touched.)');
    } catch (e) { /* just remove it */ }
  }
  const r = await post('/epg-web/api/wanted', {action:'remove', id, cancel_queued: cancelQueued});
  if (r && r.cancelled) alert('Cancelled ' + r.cancelled + ' queued recording' + (r.cancelled === 1 ? '' : 's') + '.');
  loadRecs();
}
async function addWanted(type) {
  const title = prompt(type === 'series' ? 'Series title:' : 'Movie title:');
  if (!title) return;
  return findWantedTitle(title.trim(), type);
}

// A guide title can carry a possessive credit that IMDb leaves out ("John Grisham's The Rainmaker" is The Rainmaker on IMDb).
// Search the title as given and without that credit, then show exact title matches first.
function wantedTitleVariants(query) {
  const variants = [query];
  const quotes = [String.fromCharCode(39), String.fromCharCode(8217)];
  for (const q of quotes) {
    const marker = q + 's ';
    const at = query.indexOf(marker);
    if (at <= 0) continue;
    const words = query.slice(0, at).split(' ').filter(w => w);
    const rest = query.slice(at + marker.length).trim();
    const capitalised = words.length >= 1 && words.length <= 3 && words.every(w => w[0] === w[0].toUpperCase());
    if (capitalised && rest.length > 1 && !variants.includes(rest)) variants.push(rest);
  }
  return variants;
}
function wantedKey(text) { return String(text || '').toLowerCase().replace(/[^a-z0-9]/g, ''); }

async function findWantedTitle(query, type, statusId='rec-status', year='') {
  const kind = type === 'series' ? 'series' : 'movie';
  setEl(statusId, `Looking up IMDb ${kind} choices…`, '');
  try {
    const variants = wantedTitleVariants(query);
    const yearText = /^(19|20)[0-9]{2}$/.test(String(year || '')) ? ' (' + year + ')' : '';
    const replies = await Promise.all(variants.map(v =>
      fetch(`/epg-web/api/wanted/movie-matches?q=${encodeURIComponent(v + yearText)}&type=${kind}`).then(r => r.json()).catch(() => ({}))));
    const failed = replies.find(d => d.error);
    const seen = new Set();
    const exact = [], others = [];
    replies.forEach((d, i) => {
      (d.matches || []).forEach(m => {
        if (seen.has(m.imdb_id)) return;
        seen.add(m.imdb_id);
        (variants.some(v => wantedKey(v) === wantedKey(m.title)) ? exact : others).push(m);
      });
    });
    const matches = exact.concat(others);
    if (!matches.length) {
      if (failed) { setEl(statusId, failed.error, 'err'); return; }
      const first = replies[0] || {};
      setEl(statusId, first.message || `No IMDb ${kind} choices found for “${query}”. Nothing was added.`, 'err');
      return;
    }
    showWantedTitlePicker(query, matches, kind, statusId);
  } catch (e) {
    setEl(statusId, 'Could not look up movie choices: ' + e.message, 'err');
  }
}

function addCurrentProgToWanted() {
  const title = (_currentProg && _currentProg.title || '').trim();
  if (!title) return;
  const type = window._currentProgWantedType === 'series' ? 'series' : 'movie';
  return findWantedTitle(title, type, 'pm-status', _currentProg.year || '');
}

function showWantedTitlePicker(query, matches, type, statusId='rec-status') {
  const old = document.getElementById('wanted-movie-picker');
  if (old) old.remove();
  window._wantedMovieMatches = matches;
  window._wantedTitleType = type;
  window._wantedStatusId = statusId;
  const cards = matches.map((m, index) => {
    const poster = m.poster
      ? `<img src="${esc(m.poster)}" alt="" style="width:72px;height:108px;object-fit:cover;background:#0d1117;border-radius:5px;">`
      : `<div style="width:72px;height:108px;background:#0d1117;border-radius:5px;display:flex;align-items:center;justify-content:center;color:#475569;font-size:10px;">No poster</div>`;
    const rating = m.imdb_rating && m.imdb_rating !== 'N/A' ? `★ ${esc(m.imdb_rating)} · ` : '';
    const facts = [m.runtime, m.rated, m.genre].filter(v => v && v !== 'N/A').map(esc).join(' · ');
    const people = [m.director && m.director !== 'N/A' ? `🎬 ${m.director}` : '', m.actors && m.actors !== 'N/A' ? `🎭 ${m.actors}` : ''].filter(Boolean).map(esc).join('<br>');
    return `<button onclick="chooseWantedMovie(${index})" style="width:100%;display:flex;gap:13px;text-align:left;padding:12px;border:1px solid #263449;border-radius:9px;background:#101827;color:#e5e7eb;cursor:pointer;margin-bottom:9px;">
      ${poster}
      <span style="min-width:0;flex:1;">
        <span style="display:block;font-size:16px;font-weight:700;margin-bottom:4px;">${esc(m.title)} <span style="color:#94a3b8;font-weight:500;">(${esc(m.year)})</span></span>
        <span style="display:block;color:#fbbf24;font-size:12px;margin-bottom:4px;">${rating}IMDb</span>
        <span style="display:block;color:#a5b4c7;font-size:12px;margin-bottom:5px;">${facts}</span>
        <span style="display:block;color:#a5b4c7;font-size:12px;line-height:1.45;margin-bottom:5px;">${people}</span>
        <span style="display:block;color:#94a3b8;font-size:12px;line-height:1.45;">${esc(m.plot && m.plot !== 'N/A' ? m.plot : '')}</span>
      </span>
    </button>`;
  }).join('');
  const overlay = document.createElement('div');
  overlay.id = 'wanted-movie-picker';
  overlay.style.cssText = 'position:fixed;inset:0;z-index:1500;background:rgba(0,0,0,.78);display:flex;align-items:center;justify-content:center;padding:20px;';
  overlay.onclick = event => { if (event.target === overlay) overlay.remove(); };
  overlay.innerHTML = `<div style="width:min(760px,100%);max-height:88vh;overflow:auto;background:#111827;border:1px solid #334155;border-radius:14px;padding:20px;box-shadow:0 25px 80px #000;">
    <div style="display:flex;justify-content:space-between;gap:16px;align-items:flex-start;margin-bottom:8px;">
      <div><h2 style="margin:0 0 5px;font-size:20px;">Choose the right ${type === 'series' ? 'series' : 'movie'}</h2><div style="color:#94a3b8;font-size:13px;">IMDb results for “${esc(query)}” — select one to add it to Wanted.</div></div>
      <button class="btn btn-ghost btn-sm" onclick="document.getElementById('wanted-movie-picker').remove()">Close</button>
    </div>
    <div style="color:#64748b;font-size:12px;margin:12px 0;">The year and IMDb identity you choose will be saved with the wanted title.</div>
    ${cards}
  </div>`;
  document.body.appendChild(overlay);
  setEl(statusId, `Choose the correct ${type === 'series' ? 'series' : 'movie'} from IMDb.`, '');
}

async function chooseWantedMovie(index) {
  const movie = (window._wantedMovieMatches || [])[index];
  const type = window._wantedTitleType === 'series' ? 'series' : 'movie';
  const statusId = window._wantedStatusId || 'rec-status';
  if (!movie) return;
  const picker = document.getElementById('wanted-movie-picker');
  if (picker) picker.remove();
  const response = await post('/epg-web/api/wanted', {
    action:'add', title:movie.title, year:movie.year, imdb_id:movie.imdb_id, type
  });
  if (response && response.error) { setEl(statusId, response.error, 'err'); return; }
  setEl(statusId, `Added ${type === 'series' ? 'series' : 'movie'} “${movie.title}” (${movie.year}) to Wanted.`, 'ok');
  if (statusId === 'pm-status') document.getElementById('pm-wanted-wrap').style.display = 'none';
  loadRecs();
}

// ── Channels ──────────────────────────────────────────────────────────────────
async function loadChannels() {
  const q    = document.getElementById('ch-search').value.trim();
  const fav  = document.getElementById('ch-fav-only').checked ? '1' : '0';
  try {
    const d = await (await fetch(`/epg-web/api/channels?q=${encodeURIComponent(q)}&fav=${fav}`)).json();
    if (d.error) { setEl('ch-status',d.error,'err'); return; }
    setEl('ch-status',`${d.total} channels`,'');
    document.getElementById('ch-grid').innerHTML = d.channels.map((c,i) =>
      `<div class="ch-card ${c.favorite?'ch-fav':''}">
        <span class="ch-num">${c.firestick_no||i+1}</span>
        ${c.favorite?'<span style="color:#fcd34d;margin-right:4px;">★</span>':''}
        ${esc(c.nickname||c.name)}
      </div>`
    ).join('');
  } catch(e) { setEl('ch-status','Failed','err'); }
}

// ── 24/7 Channels ─────────────────────────────────────────────────────────────
// Automatic 24/7 capture: the card at the top of the 24/7 tab.
let fillerChosen = {};
async function fillerPost(body) {
  const r = await fetch('/epg-web/api/filler', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  return r.json();
}
function fillerWhen(ts) {
  return new Date(ts * 1000).toLocaleString([], {weekday: 'short', hour: 'numeric', minute: '2-digit'});
}
function fillerRender(d) {
  fillerChosen = {};
  (d.channels || []).forEach(c => { fillerChosen[c.channel_id] = true; });
  document.getElementById('filler-enabled').checked = !!d.enabled;
  let live = d.explain || '';
  if (d.progress) {
    const g = d.progress;
    live += ' ' + (g.show || g.channel) + ': ' + g.minutes_done + ' of ' + g.minutes_planned + ' min'
      + (g.megabytes ? ', ' + g.megabytes + ' MB' : '')
      + ', stops about ' + new Date(g.stops_at * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'})
      + (g.heard_seconds_ago != null ? ' (recorder reported ' + g.heard_seconds_ago + ' s ago)' : '');
  }
  document.getElementById('filler-explain').textContent = live;
  const box = document.getElementById('filler-channels');
  const num = 'width:60px;background:#1a1a1a;border:1px solid #2d2d2d;border-radius:4px;color:#e2e8f0;padding:2px 4px;font-size:12px;';
  box.innerHTML = (d.channels || []).map(c => {
    const id = esc(c.channel_id);
    return '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:4px 0;font-size:12px;color:#94a3b8;">'
      + '<b style="color:#e2e8f0;">' + esc(c.channel) + '</b> filed as'
      + '<input value="' + esc(c.show || '') + '" style="width:200px;background:#1a1a1a;border:1px solid #2d2d2d;border-radius:4px;color:#e2e8f0;padding:2px 4px;font-size:12px;" data-cid="' + id + '" data-field="show" onchange="fillerField(this)">'
      + ' <label title="A channel of films: each cut is one film, named from the provider guide, and filed in Movies only when it is the right length for the film. Anything uncertain is held in Films Needing Review."><input type="checkbox" ' + (c.film ? 'checked ' : '') + 'data-cid="' + id + '" data-field="film" onchange="fillerField(this)"> films</label>'
      + ' skip <input value="' + esc(c.skip_start) + '" style="' + num + '" data-cid="' + id + '" data-field="skip_start" onchange="fillerField(this)">s'
      + ' keep <input value="' + esc(c.keep_after) + '" style="' + num + '" data-cid="' + id + '" data-field="keep_after" onchange="fillerField(this)">s after'
      + ' longest <input value="' + esc(c.max_minutes) + '" style="' + num + '" data-cid="' + id + '" data-field="max_minutes" onchange="fillerField(this)">min'
      + ' <span style="cursor:pointer;color:#f87171;" data-cid="' + id + '" onclick="fillerRemove(this.getAttribute(' + "'" + 'data-cid' + "'" + '))">remove</span></div>';
  }).join('') || '<div style="font-size:12px;color:#64748b;">No channels chosen yet.</div>';
  const hist = (d.history || []);
  document.getElementById('filler-history').innerHTML = hist.length
    ? '<div style="font-size:11px;color:#64748b;margin-bottom:3px;">Recent automatic captures' + (d.running ? ' (one is running now)' : '') + '</div>'
      + hist.map(h => '<div style="font-size:11px;color:#94a3b8;">' + esc(fillerWhen(h.start_ts)) + ' · ' + esc(h.channel || '') + ' · ' + esc(h.status || '')
        + (h.seconds ? ' · ' + Math.round(h.seconds / 60) + ' min' : '') + (h.drops ? ' · ' + h.drops + ' drop(s)' : '')
        + (h.episodes ? ' · ' + h.episodes + ' episode(s): ' + (h.filed || 0) + ' in Plex, ' + (h.held || 0) + ' held' : '')
        + (h.note ? ' · ' + esc(h.note) : '') + '</div>').join('')
    : '';
}
setInterval(function () {
  const pane = document.getElementById('pane-247');
  if (pane && pane.classList.contains('active') && !document.hidden) loadFiller();
}, 15000);
async function loadFiller() {
  try { fillerRender(await (await fetch('/epg-web/api/filler')).json()); } catch (e) { /* the card just stays empty */ }
}
async function fillerSetEnabled(on) { fillerRender(await fillerPost({enabled: on})); }
async function fillerToggle(channelId, name) {
  fillerRender(await fillerPost(fillerChosen[channelId] ? {remove: channelId} : {add: {channel_id: channelId, channel: name}}));
  load247();
}
async function fillerRemove(channelId) { fillerRender(await fillerPost({remove: channelId})); load247(); }
async function fillerField(el) {
  const update = {channel_id: el.getAttribute('data-cid')};
  update[el.getAttribute('data-field')] = el.type === 'checkbox' ? el.checked : el.value;
  const d = await fillerPost({update: update});
  if (d.error) alert(d.error); else fillerRender(d);
}

async function load247() {
  await loadFiller();
  const q          = document.getElementById('c247-search').value.trim();
  const showFav    = document.getElementById('c247-show-fav').checked;
  const showTV     = document.getElementById('c247-show-tv').checked;
  const showMovies = document.getElementById('c247-show-movies').checked;
  const showKids   = document.getElementById('c247-show-kids').checked;
  const showSports = document.getElementById('c247-show-sports').checked;
  const showHidden = document.getElementById('c247-show-hidden').checked;
  try {
    const d = await (await fetch(`/epg-web/api/247channels?q=${encodeURIComponent(q)}&show_hidden=${showHidden?'1':'0'}`)).json();
    if (d.error) { setEl('c247-status', d.error, 'err'); return; }
    const visible = d.channels.filter(c => {
      if (c.hidden) return showHidden;
      if (c.fav)    return showFav;
      if (c.subtype === 'movies')  return showMovies;
      if (c.subtype === 'kids')    return showKids;
      if (c.subtype === 'sports')  return showSports;
      return showTV;
    });
    setEl('c247-status', `${visible.length} of ${d.total} channels`, '');
    document.getElementById('c247-grid').innerHTML = visible.map(c => `
      <div style="${fillerChosen[c.id] ? 'outline:2px solid #ef4444;' : ''}background:${c.hidden?'#0f172a':'#1e293b'};border-radius:8px;padding:10px 12px;display:flex;align-items:center;gap:8px;${c.hidden?'opacity:0.45;':''}cursor:pointer;"
           onclick='${c.hidden ? '' : `play247(${JSON.stringify(c.id)},${JSON.stringify(c.name)})`}'>
        <span style="flex:1;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"
              title="${esc(c.name)}">${esc(c.name)}</span>
        ${c.hidden
          ? `<span onclick='event.stopPropagation();hide247(${JSON.stringify(c.id)},false,this)' title="Restore" style="font-size:13px;cursor:pointer;color:#22c55e;flex-shrink:0;">↩</span>`
          : `<span onclick='event.stopPropagation();toggle247Fav(${JSON.stringify(c.id)},this)' title="Toggle favorite" style="font-size:16px;cursor:pointer;color:${c.fav?'#f59e0b':'#475569'};flex-shrink:0;">${c.fav?'★':'☆'}</span>
             <span onclick='event.stopPropagation();hide247(${JSON.stringify(c.id)},true,this)' title="Hide" style="font-size:13px;cursor:pointer;color:#475569;flex-shrink:0;">✕</span>
             <span onclick='event.stopPropagation();fillerToggle(${JSON.stringify(c.id)},${JSON.stringify(c.name)})' title="Capture this channel automatically" style="font-size:15px;cursor:pointer;flex-shrink:0;color:${fillerChosen[c.id] ? '#ef4444' : '#475569'};">⏺</span>
             <span style="font-size:18px;flex-shrink:0;" title="Play">▶</span>`
        }
      </div>`).join('');
  } catch(e) { setEl('c247-status', 'Failed', 'err'); }
}
async function play247(channelId, name) {
  try {
    const pv = await (await fetch('/epg-web/api/play/provider?channel_id=' + encodeURIComponent(channelId))).json();
    if (pv.busy) { setEl('c247-status', '🦅 Eaglecast — in use by a recording', 'err'); return; }
  } catch (e) { /* if the check fails, just play */ }
  if (playerPref() === 'vlc') { openInVlc({channel_id: channelId, title: name || 'Live'}); return; }
  openBrowserPlayer({
    title: name || 'Live',
    src: '/epg-web/api/play/proxy?channel_id=' + encodeURIComponent(channelId),
    live: true,
    vlcChannelId: channelId
  });
}
async function hide247(channelId, hide, el) {
  const r = await fetch('/epg-web/api/channel/hide', {method:'POST',
    headers:{'Content-Type':'application/json'}, body: JSON.stringify({channel_id: channelId, hide})});
  const d = await r.json();
  if (d.ok) load247();
}
async function toggle247Fav(channelId, starEl) {
  const r = await fetch('/epg-web/api/channel/favorite', {method:'POST',
    headers:{'Content-Type':'application/json'}, body: JSON.stringify({channel_id: channelId})});
  const d = await r.json();
  if (d.ok) {
    starEl.textContent = d.favorite ? '★' : '☆';
    starEl.style.color = d.favorite ? '#f59e0b' : '#475569';
  }
}

// ── Schedule ──────────────────────────────────────────────────────────────────
async function addToSchedule(prog) {
  await post('/epg-web/api/schedule', {action:'add', programme:prog});
  const msg = `"${prog.title}" added to schedule.`;
  setGS(msg,'ok');
}
async function openScheduledRecording(rec) {
  const params = new URLSearchParams({
    rec_id: rec.rec_id || rec._id || '',
    channel_id: rec.channel_id || '',
    title: rec.title || '',
    start_ts: rec.start_ts || '',
  });
  try {
    const response = await fetch(`/epg-web/api/schedule/programme?${params}`);
    const data = await response.json();
    if (!response.ok || !data.programme) throw new Error(data.error || 'Programme details are no longer available.');
    openProg(data.programme);
  } catch (error) {
    setGS(`Could not open this scheduled recording: ${error.message}`, 'err');
  }
}
async function loadSchedule() {
  const [d, recD] = await Promise.all([
    (await fetch('/epg-web/api/schedule')).json(),
    (await fetch('/epg-web/api/record/status')).json(),
  ]);
  // Convert in-memory _recs to schedule row format and prepend
  const memRecs = Object.entries(recD.recordings || {}).map(([id, r]) => ({
    title:      r.title || '',
    channel:    r.channel || r.channel_id || '',
    channel_id: r.channel_id || '',
    start_ts:   r.start_ts || 0,
    stop_ts:    r.stop_ts || 0,
    overtime_cushion_seconds: r.overtime_cushion_seconds || 0,
    start_time: r.start_ts ? new Date(r.start_ts * 1000).toLocaleString() : '',
    status:     (r.status||'queued').split('(')[0].trim(),  // strip "(Xm away)" verbose part
    _mem:       true,
    _id:        id,
  }));
  const memIds = new Set(memRecs.map(r => r._id));
  const activeStates = ['scheduled','to_record','queued','agent_claimed','preflight','waiting',
                        'recording','converting','awaiting_transfer','transferring','copying'];
  const dbRows = (d.schedule || []).filter(r => !r.rec_id || !memIds.has(r.rec_id))
    .filter(r => activeStates.includes((r.status || '').toLowerCase()));
  const all = [...memRecs, ...dbRows];
  const tbl   = document.getElementById('sched-table');
  const emp   = document.getElementById('sched-empty');

  const SB = {
    scheduled:'badge-record',  to_record:'badge-record',   queued:'badge-record',
    agent_claimed:'badge-record', preflight:'badge-record', waiting:'badge-record',
    recording:'badge-wl', converting:'badge-wl', awaiting_transfer:'badge-wl',
    transferring:'badge-wl', copying:'badge-wl',
    completed:'badge-recorded', recorded:'badge-recorded', complete:'badge-recorded',
    done:'badge-recorded', done_ts:'badge-recorded',
    failed:'badge-skipped',    timeout:'badge-skipped',
    cancelled:'badge-skipped', skipped:'badge-skipped', skipped_existing_better:'badge-skipped'
  };

  const now = Date.now();
  const allScheduled = all.filter(r => activeStates.includes((r.status || '').toLowerCase()));
  const query = (document.getElementById('sched-search')?.value || '').trim().toLowerCase();
  const sched = query ? allScheduled.filter(r =>
    [r.title, r.channel, r.episode_title, r.season_number, r.episode_number]
      .some(value => String(value || '').toLowerCase().includes(query))
  ) : allScheduled;

  if (!sched.length) {
    tbl.style.display='none'; emp.style.display='block';
    emp.innerHTML = query
      ? `No scheduled recordings match “${esc(query)}”.`
      : `Nothing waiting to record<br><span style="font-size:12px;color:#333;margin-top:6px;display:block;">Add programs from the Guide or Recommendations tab.</span>`;
    return;
  }
  tbl.style.display='table'; emp.style.display='none';

  window._scheduleRows = sched;
  document.getElementById('sched-body').innerHTML = sched.map((r,i) => {
    const s = (r.status||'').toLowerCase();
    const isFailed  = s === 'failed' || s === 'timeout' || s === 'error';
    const startMs   = r.start_time ? new Date(r.start_time).getTime() : 0;
    const isPast    = startMs > 0 && startMs < now;
    const isMissed  = (s === 'scheduled' || s === 'to_record' || s === 'queued') && isPast;
    // A live in-memory recording naturally has a start time in the past.
    // Only a database-only recording can be stale after a server restart.
    const isStale   = !r._mem && s === 'recording' && isPast;
    const isSkipped = !isMissed && !isStale && s.startsWith('skipped');
    const badge     = (isMissed || isStale || isSkipped) ? 'badge-skipped' : (SB[s] || SB[r.status] || '');
    const rawLabel  = (r.status||'').replace(/_/g,' ').toUpperCase();
    const label     = isMissed ? 'MISSED' : isStale ? 'STALE' : isSkipped ? rawLabel : rawLabel;
    const overtime  = Number(r.overtime_cushion_seconds || 0);
    return `<tr>
      <td class="title-cell"><button type="button" onclick="openScheduledRecording(window._scheduleRows[${i}])" title="Open programme details" style="padding:0;border:0;background:none;color:#e2e8f0;font:inherit;font-weight:inherit;cursor:pointer;text-align:left;text-decoration:underline;text-decoration-color:#334155;text-underline-offset:3px;">${esc(r.title)}</button>
        ${r.episode_title?`<br><span style="font-size:11px;color:#555;">S${r.season_number||'?'}E${r.episode_number||'?'} ${esc(r.episode_title)}</span>`:''}
      </td>
      <td class="ch-cell">${esc(r.channel)}</td>
      <td class="time-cell">${esc(r.start_time||r.start_fmt||'')}${overtime ? `<br><span style="font-size:10px;color:#fbbf24;">+${Math.round(overtime/60)} min overtime protection</span>` : ''}</td>
      <td><span class="badge ${badge}">${esc(label)}</span></td>
      <td style="font-size:11px;color:#64748b;max-width:200px;">${esc(r.failure_reason||'')}
        ${(isFailed || isMissed || isStale || isSkipped) ? `<button class="btn btn-ghost btn-sm" style="margin-left:6px;font-size:11px;" onclick='searchOpenProg(${JSON.stringify(r.title)},${JSON.stringify(r.episode_title||"")},${JSON.stringify(r.season_number||"")},${JSON.stringify(r.episode_number||"")})'>🔄 Re-record</button>` : ''}
        ${(r._mem && r._id && ['queued','scheduled','agent_claimed','preflight','waiting',
          'recording','awaiting_transfer','transferring'].includes(s)) ? `<button class="btn btn-danger btn-sm" style="margin-left:6px;font-size:11px;" onclick="cancelRec('${r._id}',true)">✕ Cancel</button>` : ''}
      </td>
    </tr>`;
  }).join('');
}

function filterSchedule() {
  // Refresh the current queued/active snapshot and apply the text filter.
  loadSchedule();
}

function healthSize(bytes) {
  const n = Number(bytes || 0);
  if (!n) return '';
  const units = ['B','KB','MB','GB','TB'];
  const i = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
  return `${(n / Math.pow(1024, i)).toFixed(i >= 3 ? 2 : 0)} ${units[i]}`;
}
function healthDuration(seconds) {
  const n = Number(seconds || 0);
  return n ? `${Math.round(n / 60)} min` : '';
}
function healthVideo(probe) {
  if (!probe || typeof probe !== 'object') return '';
  const height = Number(probe.height || 0);
  const bits = [];
  if (height) bits.push(`${height}p`);
  if (probe.fps) bits.push(`${Number(probe.fps).toFixed(2).replace(/\.00$/, '')} fps`);
  if (probe.video_codec) bits.push(String(probe.video_codec).toUpperCase());
  if (probe.audio_codec) bits.push(String(probe.audio_codec).toUpperCase());
  if (probe.audio_channels) bits.push(`${probe.audio_channels}ch`);
  if (probe.size) bits.push(healthSize(probe.size));
  return bits.join(' · ');
}
function recordingLogPenalty(logText) {
  const log = String(logText || '').toLowerCase();
  if (!log) return {points:0, detail:''};
  const severe = (log.match(/corrupt|invalid data|error while|decoding error|continuity check failed|packet corrupt|bad frame|dropped frame/g) || []).length;
  const warnings = (log.match(/non-monotonous|timestamp discontinuity|past duration|invalid timestamp/g) || []).length;
  const points = Math.min(35, severe * 3) + Math.min(10, warnings);
  if (!points) return {points:0, detail:''};
  const parts = [];
  if (severe) parts.push(`${severe} stream error${severe === 1 ? '' : 's'}`);
  if (warnings) parts.push(`${warnings} timestamp warning${warnings === 1 ? '' : 's'}`);
  return {points, detail: `Log penalty −${points}: ${parts.join(', ')}`};
}
function recordingQualityScore(probe, scheduledSeconds, actualSeconds, inPlex, logText) {
  if (!inPlex) return null;
  const expected = Number(scheduledSeconds || 0);
  const actual = Number(actualSeconds || 0);
  if (!probe || typeof probe !== 'object' || !Number(probe.height || 0)) return null;
  // 40 completion + 35 picture + 15 bitrate + 5 motion + 5 audio = 100.
  const completion = expected && actual ? Math.round(40 * Math.min(1, actual / expected)) : 40;
  const height = Number(probe.height || 0);
  const resolution = height >= 2160 ? 35 : height >= 1080 ? 30 : height >= 720 ? 23 : height >= 540 ? 15 : 8;
  const bitrate = Number(probe.video_bitrate || probe.total_bitrate || 0);
  const targetRate = height >= 2160 ? 16000000 : height >= 1080 ? 6000000 : height >= 720 ? 3000000 : 1500000;
  const bitrateScore = bitrate ? Math.round(15 * Math.min(1, bitrate / targetRate)) : 0;
  const fps = Number(probe.fps || 0);
  const motion = fps >= 50 ? 5 : fps >= 24 ? 4 : fps > 0 ? 2 : 0;
  const audio = Number(probe.audio_channels || 0) >= 6 ? 5 : Number(probe.audio_channels || 0) >= 2 ? 3 : 0;
  // A short recording should never look excellent just because its stream was sharp.
  const logPenalty = recordingLogPenalty(logText);
  const rawScore = completion + resolution + bitrateScore + motion + audio - logPenalty.points;
  const incomplete = expected && actual && actual / expected < 0.95;
  const score = Math.max(0, Math.min(incomplete ? 59 : 100, rawScore));
  const color = score >= 90 ? '#4ade80' : score >= 75 ? '#a3e635' : score >= 60 ? '#facc15' : '#fb923c';
  const detail = `Completion ${completion}/40 · Resolution ${resolution}/35 · Bitrate ${bitrateScore}/15 · Motion ${motion}/5 · Audio ${audio}/5${logPenalty.detail ? ' · ' + logPenalty.detail : ''}${incomplete ? ' · Incomplete capture capped below 60' : ''}`;
  return {score, color, detail};
}
async function loadStatsSince() {
  try {
    const d = await (await fetch('/epg-web/api/recording-health/stats-since')).json();
    const box = document.getElementById('stats-since');
    if (box) box.value = d.date || '';
  } catch (e) {}
}
async function saveStatsSince() {
  const box = document.getElementById('stats-since');
  await fetch('/epg-web/api/recording-health/stats-since', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({date: box.value})});
  loadChannelReport();
  if (typeof loadChannelReliability === 'function') loadChannelReliability();
}
async function resetAllChannels(action) {
  const text = action === 'reset_all'
    ? 'Reset ALL channels? Recordings before now will stop counting against every channel, in this report and in the warning when you pick a channel to record. The old recordings stay listed under each channel.'
    : 'Undo every reset? Every channel goes back to counting its full history.';
  if (!confirm(text)) return;
  try {
    const r = await fetch('/epg-web/api/recording-health/channel-reset', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action: action})});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'failed');
    loadChannelReport();
    loadChannelReliability();
  } catch (e) { alert('Could not save the reset: ' + e.message); }
}

async function resetChannel(button) {
  const clear = button.dataset.action === 'clear';
  if (!clear && !confirm('Reset ' + (button.dataset.name || 'this channel') + '? Recordings before now will stop counting against it, in this report and in the warning when you pick it to record. They stay listed under the channel.')) return;
  try {
    const r = await fetch('/epg-web/api/recording-health/channel-reset', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({channel_id: button.dataset.cid, action: clear ? 'clear' : 'reset'})});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'failed');
    loadChannelReport();
    loadChannelReliability();
  } catch (e) { alert('Could not save the reset: ' + e.message); }
}

async function toggleChannelRecordings(head) {
  const detail = head.parentNode.querySelector('.chrec-detail');
  if (!detail) return;
  if (detail.style.display !== 'none') { detail.style.display = 'none'; head.firstChild.textContent = '▸'; return; }
  head.firstChild.textContent = '▾';
  detail.style.display = '';
  detail.textContent = 'Loading…';
  try {
    const d = await (await fetch('/epg-web/api/recording-health/channel-recordings?channel_id=' + encodeURIComponent(head.dataset.cid))).json();
    if (d.error) throw new Error(d.error);
    if (!d.recordings.length) { detail.textContent = 'No past recordings on this channel.'; return; }
    detail.innerHTML = '<div style="color:#64748b;font-size:12px;margin-bottom:4px;">' + d.recordings.length + ' recording(s), newest first</div>'
      + d.recordings.map(r => {
        const color = r.severity === 'critical' ? '#f87171' : r.severity === 'minor' ? '#fbbf24' : '#4ade80';
        const tag = r.severity === 'critical' ? 'CRITICAL · ' : r.severity === 'minor' ? 'minor blips · ' : '';
        return '<div style="font-size:12px;padding:3px 0;border-bottom:1px solid #172033;">'
          + '<span style="color:#94a3b8;">' + esc(r.when) + '</span> ' + (r.before_reset ? '<span style="color:#a78bfa;">(before reset)</span> ' : '')
          + '<span style="color:#e2e8f0;">' + esc(r.title) + '</span> '
          + '<span style="color:' + color + ';">' + tag + esc(r.result) + '</span> '
          + '<span style="color:#64748b;">(' + esc(r.provider) + ')</span>'
          + (r.detail ? '<div style="color:#64748b;">' + esc(r.detail) + '</div>' : '') + '</div>';
      }).join('');
  } catch (e) { detail.textContent = 'Could not load the recordings: ' + e.message; }
}

async function loadChannelReport() {
  const list = document.getElementById('chreport-list');
  if (!list) return;
  list.textContent = 'Loading…';
  try {
    const days = document.getElementById('chreport-days').value;
    const q = document.getElementById('chreport-q').value.trim();
    const showReset = document.getElementById('chreport-reset').checked ? '&include_reset=1' : '';
    const d = await (await fetch('/epg-web/api/recording-health/channel-report?days=' + days + '&q=' + encodeURIComponent(q) + showReset)).json();
    if (d.error) throw new Error(d.error);
    if (!d.channels.length) { list.innerHTML = '<div style="color:#64748b;padding:6px 0;">No channels with failed recordings in this period.</div>'; return; }
    list.innerHTML = d.channels.map(c => {
      const reasons = Object.keys(c.reasons).map(k => c.reasons[k] + ' x ' + k).join(', ');
      const color = c.failure_pct >= 50 ? '#f87171' : c.failure_pct >= 25 ? '#fbbf24' : '#94a3b8';
      const latest = c.last_result
        ? '<div style="color:' + (c.last_result === 'recorded' ? '#4ade80' : '#f87171') + ';font-size:12px;">Latest recording: '
          + (c.last_result === 'recorded' ? 'worked' : 'failed') + ' (' + esc(c.last_when) + ')'
          + (c.last_result === 'failed' && c.last_success ? ' · last success ' + esc(c.last_success) : '') + '</div>' : '';
      const resetTag = c.reset_at ? ' <span style="color:#a78bfa;font-size:12px;">reset ' + esc(c.reset_at) + '</span>' : '';
      const resetBtn = c.reset_at
        ? '<button class="btn btn-ghost btn-sm" style="margin-left:8px;" data-cid="' + esc(c.channel_id) + '" data-action="clear" onclick="event.stopPropagation();resetChannel(this)">Undo reset</button>'
        : '<button class="btn btn-ghost btn-sm" style="margin-left:8px;" data-cid="' + esc(c.channel_id) + '" data-name="' + esc(c.channel) + '" data-action="reset" onclick="event.stopPropagation();resetChannel(this)" title="Old failures stop counting against this channel from now on">Reset</button>';
      const last = c.last_failure ? '<div style="color:#64748b;font-size:12px;">Last failure: ' + esc(c.last_failure.title) + ' (' + esc(c.last_failure.when) + '): ' + esc(c.last_failure.reason) + '</div>' : '';
      return '<div style="padding:8px 0;border-bottom:1px solid #1e293b;">'
        + '<div data-cid="' + esc(c.channel_id) + '" onclick="toggleChannelRecordings(this)" style="cursor:pointer;" title="Click to see every recording on this channel"><span style="color:#64748b;">▸</span> <span style="color:#e2e8f0;font-weight:600;">' + esc(c.channel) + '</span> '
        + '<span style="color:' + color + ';">' + c.failure_pct + '% failed (' + c.failed + ' of ' + (c.done + c.failed) + ')</span> '
        + '<span style="color:#64748b;font-size:12px;">' + esc(c.providers.join(', ')) + (c.minor ? ' · ' + c.minor + ' with minor blips' : '') + '</span>' + resetTag + resetBtn + '</div>' + latest
        + '<div style="color:#94a3b8;font-size:12px;">' + esc(reasons) + '</div>' + last
        + '<div class="chrec-detail" style="display:none;margin:8px 0 0 14px;"></div></div>';
    }).join('');
  } catch (e) { list.textContent = 'Could not load the channel report: ' + e.message; }
}

// The streams blocked for delivering the wrong programme: why, what was done, what to do, and a way to release them.
async function loadBlockedFeeds() {
  const box = document.getElementById('blocked-feeds-list');
  if (!box) return;
  try {
    const d = await (await fetch('/epg-web/api/stream-blocks')).json();
    const name = p => p === 'eaglecast' ? 'Eaglecast' : 'PrimeStreams';
    const events = list => '<div style="color:#94a3b8;font-size:12px;margin:3px 0 0 14px;">' + list.map(e => esc(e.when) + ': the guide said "' + esc(e.scheduled) + '"' + (e.seen ? ', the stream showed "' + esc(e.seen) + '"' : '')).join('<br>') + '</div>';
    let html = '';
    (d.blocks || []).forEach(b => {
      html += '<div style="border:1px solid #7f1d1d;background:#1c0f12;border-radius:8px;padding:10px 12px;margin-bottom:10px;">'
        + '<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;"><b>' + esc(b.channel) + '</b> <span style="color:#94a3b8;">' + name(b.provider) + '</span>'
        + '<span style="color:#fca5a5;">blocked since ' + esc(b.since) + ', until ' + esc(b.until) + ' (' + b.days_left + ' day' + (b.days_left === 1 ? '' : 's') + ' left)</span>'
        + '<button class="btn btn-ghost btn-sm" style="margin-left:auto;" onclick="releaseBlockedFeed(' + "'" + esc(b.provider) + "','" + esc(b.stream_id) + "'" + ')">Release</button></div>'
        + events(b.events || [])
        + '<div style="margin-top:8px;color:#cbd5e1;">' + esc(b.advice.why) + '</div>'
        + '<div style="margin-top:6px;color:#fde68a;">' + esc(b.advice.done) + '</div>'
        + '<ul style="margin:6px 0 0 18px;padding:0;color:#94a3b8;">' + b.advice.todo.map(t => '<li>' + esc(t) + '</li>').join('') + '</ul></div>';
    });
    if (!(d.blocks || []).length) html += '<div style="color:#86efac;margin-bottom:10px;">No feed is blocked.</div>';
    if ((d.watch || []).length) {
      html += '<div style="color:#fbbf24;font-weight:600;margin:6px 0 4px;">On the watch list (one more catch within ' + d.window_days + ' days blocks it)</div>'
        + d.watch.map(w => '<div style="margin-bottom:6px;"><b>' + esc(w.channel) + '</b> <span style="color:#94a3b8;">' + name(w.provider) + '</span>' + events(w.events || []) + '</div>').join('');
    }
    html += '<details style="margin-top:10px;"><summary style="cursor:pointer;color:#93c5fd;">How to handle this going forward</summary><ul style="margin:6px 0 0 18px;padding:0;color:#94a3b8;">'
      + (d.advice || []).map(t => '<li style="margin-bottom:4px;">' + esc(t) + '</li>').join('') + '</ul></details>';
    box.innerHTML = html;
  } catch (e) { box.textContent = 'Could not load the blocked feeds: ' + e.message; }
}
async function releaseBlockedFeed(provider, streamId) {
  if (!confirm('Try this feed again? It is blocked again for two weeks if it delivers the wrong programme twice more.')) return;
  await post('/epg-web/api/stream-blocks/release', {provider: provider, stream_id: streamId});
  loadBlockedFeeds();
}
async function loadRecordingHealth() {
  const list = document.getElementById('recording-health-list');
  const empty = document.getElementById('recording-health-empty');
  if (!list || !empty) return;
  list.innerHTML = '<div style="color:#64748b;font-size:13px;padding:6px 0;">Loading recording reports…</div>';
  try {
    const d = await (await fetch('/epg-web/api/recording-health')).json();
    if (d.error) throw new Error(d.error);
    const filter = document.getElementById('health-filter')?.value || 'attention';
    // A recording you stopped yourself is not a failure: it is shown quietly and is not in "Needs attention".
    const cancelledByUser = r => (r.status || '').toLowerCase() === 'cancelled' || String(r.failure_reason || '') === 'Cancelled by user';
    const reports = (d.reports || []).filter(r => {
      const complete = ['done', 'skipped_existing_better'].includes((r.status || '').toLowerCase());
      if (filter === 'all') return true;
      if (filter === 'complete') return complete;
      return !complete && !cancelledByUser(r);
    });
    if (!reports.length) { list.innerHTML = ''; empty.style.display = 'block'; return; }
    empty.style.display = 'none';
    const rows = reports.map(r => {
      const result = r.result || {};
      const retry = r.retry || null;
      const recorded = result.recorded || {};
      const scheduled = Math.max(0, Number(r.stop_ts || 0) - Number(r.start_ts || 0));
      const actual = Number(recorded.duration || 0);
      const isGood = ['done','skipped_existing_better'].includes((r.status || '').toLowerCase());
      const isActive = ['recording','converting','awaiting_transfer','transferring'].includes((r.status || '').toLowerCase());
      const isCancelled = !isGood && cancelledByUser(r);
      const color = isGood ? '#4ade80' : (isCancelled ? '#94a3b8' : '#f87171');
      const label = isGood ? 'Complete' : (r.failure_reason || r.quality_decision || String(r.status || 'Result').replace(/_/g, ' '));
      const timing = actual ? `${healthDuration(actual)} captured${scheduled ? ` / ${healthDuration(scheduled)} scheduled` : ''}` : '';
      const video = healthVideo(recorded) || healthVideo(result.incoming);
      const technical = result.log_excerpt || '';
      const when = r.start_time || (r.start_ts ? new Date(Number(r.start_ts) * 1000).toLocaleString() : '');
      const score = recordingQualityScore(recorded, scheduled, actual, result.transferred_to_plex, result.log_excerpt);
      const minorBlips = isGood && String(r.quality_decision || '').includes('minor video errors');
      const compactResult = isGood ? (minorBlips ? 'Complete · minor blips' : 'Complete')
        : (isCancelled ? 'Cancelled by you' : (isActive ? (timing || label) : 'CRITICAL · ' + (timing || label)));
      const action = !isGood && !isActive && !isCancelled ? (retry
        ? `<span style="color:#86efac;font-size:11px;font-weight:700;white-space:nowrap;">✓ Re-record queued</span>`
        : `<button class="btn btn-sm" style="background:#1d4ed8;color:#dbeafe;white-space:nowrap;" onclick="rerecordFromHealth('${String(r.rec_id || '').replace(/[^a-zA-Z0-9-]/g,'')}',this)">↻ Find re-record</button>`) : '';
      return `<tr>
        <td class="title-cell">${esc(r.title || 'Untitled')}${r.episode_title ? `<br><span style="font-size:11px;color:#64748b;font-weight:400;">S${esc(r.season_num || '?')}E${esc(r.episode_num || '?')} · ${esc(r.episode_title)}</span>` : ''}</td>
        <td class="ch-cell">${esc(r.channel || '')}</td>
        <td class="time-cell">${esc(when)}</td>
        <td style="font-size:12px;color:${color};font-weight:700;white-space:nowrap;">${esc(compactResult)}${score ? `<span title="${esc(score.detail)}" style="display:inline-block;background:${score.color};color:#101010;border-radius:4px;padding:2px 5px;margin-left:5px;font-size:10px;">${score.score}</span>` : ''}</td>
        <td class="act-cell">${action}${technical ? `<details><summary style="cursor:pointer;color:#93c5fd;font-size:11px;white-space:nowrap;">Log</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere;max-height:220px;overflow:auto;margin-top:7px;padding:9px;background:#111827;border:1px solid #263247;border-radius:5px;color:#cbd5e1;font-size:11px;line-height:1.35;min-width:360px;">${esc(technical)}</pre></details>` : ''}</td>
      </tr>`;
    }).join('');
    list.innerHTML = `<div style="overflow-x:auto;"><table><thead><tr><th>Recording</th><th>Channel</th><th>When</th><th>Result</th><th>Actions</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  } catch (err) {
    list.innerHTML = `<div style="color:#f87171;font-size:13px;">Could not load recording health: ${esc(err.message || String(err))}</div>`;
  }
}
function commercialClock(seconds) {
  const n = Math.max(0, Math.round(Number(seconds || 0)));
  return `${Math.floor(n / 60)}:${String(n % 60).padStart(2, '0')}`;
}
async function loadCommercialReview() {
  const list = document.getElementById('commercial-review-list');
  const empty = document.getElementById('commercial-review-empty');
  const note = document.getElementById('commercial-review-note');
  if (!list || !empty || !note) return;
  list.innerHTML = '<div style="color:#64748b;font-size:13px;padding:6px 0;">Finding completed Plex TV episodes…</div>';
  try {
    const d = await (await fetch('/epg-web/api/recording-health/commercial-review')).json();
    note.textContent = d.analyzer_ready
      ? 'Review mode is on. Results are suggestions only; no video will be edited.'
      : 'The review screen is ready, but the commercial analyzer still needs to be installed on this Mac.';
    note.style.color = d.analyzer_ready ? '#86efac' : '#fbbf24';
    const files = d.candidates || [];
    if (!files.length) { list.innerHTML = ''; empty.style.display = 'block'; return; }
    empty.style.display = 'none';
    list.innerHTML = files.map(f => `<div id="commercial-review-${esc(String(f.rec_id || ''))}" style="display:flex;align-items:center;gap:10px;padding:10px 2px;border-bottom:1px solid #222;flex-wrap:wrap;">
      <div style="flex:1;min-width:230px;">
        <strong style="font-size:14px;">${esc(f.title || 'Untitled')}</strong>
        <div style="font-size:12px;color:#94a3b8;margin-top:4px;">${esc(f.channel || '')}${f.file_name ? ` · ${esc(f.file_name)}` : ''}${f.size ? ` · ${esc(healthSize(f.size))}` : ''}</div>
      </div>
      <button class="btn btn-sm" ${d.analyzer_ready ? '' : 'disabled'} style="background:#1d4ed8;color:#dbeafe;" onclick="analyzeCommercials('${String(f.rec_id || '').replace(/[^a-zA-Z0-9_-]/g,'')}',this)">✂ Analyze breaks</button>
    </div>`).join('');
  } catch (err) {
    list.innerHTML = `<div style="color:#f87171;font-size:13px;">Could not load commercial review: ${esc(err.message || String(err))}</div>`;
  }
}
async function analyzeCommercials(recId, button) {
  if (!confirm('Analyze this episode and automatically create a separate commercial-cut comparison copy outside Plex? The Plex original will not be changed.')) return;
  const original = button.textContent;
  let copyStarted = false;
  button.disabled = true; button.textContent = 'Analyzing…';
  try {
    const d = await post('/epg-web/api/recording-health/commercial-review/analyze', {rec_id: recId});
    if (!d.ok) throw new Error(d.error || 'Could not analyze this recording.');
    const target = document.getElementById(`commercial-review-${recId}`);
    const breaks = d.breaks || [];
    const detail = breaks.length
      ? breaks.map(b => `${commercialClock(b.start)}–${commercialClock(b.end)} (${Math.round(b.duration)} sec)`).join(' · ')
      : 'No likely commercial blocks found.';
    if (target) target.insertAdjacentHTML('beforeend', `<div style="width:100%;padding:8px 10px;background:#111827;border:1px solid #334155;border-radius:5px;font-size:12px;color:#cbd5e1;">${esc(detail)}${breaks.length ? `<div style="margin-top:4px;color:#fbbf24;font-weight:700;">${Math.round(d.total_seconds || 0)} sec proposed for review — creating comparison copy.</div><div class="commercial-copy-status" style="margin-top:6px;color:#94a3b8;"></div>` : ''}</div>`);
    const status = target?.querySelector('.commercial-copy-status');
    if (breaks.length && d.copy_job_id) {
      copyStarted = true; button.textContent = 'Creating copy…';
      trackCommercialReviewCopy(d.copy_job_id, status, button);
    }
    if (breaks.length && d.copy_error && status) status.textContent = `Could not start comparison copy: ${d.copy_error}`;
  } catch (err) {
    alert(err.message || String(err));
  } finally {
    if (!copyStarted) { button.disabled = false; button.textContent = original; }
  }
}
async function trackCommercialReviewCopy(jobId, status, button) {
  try {
    const progress = await (await fetch(`/epg-web/api/recording-health/commercial-review/copy/${encodeURIComponent(jobId)}`)).json();
    if (!progress.ok) throw new Error(progress.error || 'Could not check copy progress.');
    if (status) status.textContent = progress.status === 'done'
      ? `✓ ${progress.message} ${progress.file_name || ''}`
      : `${progress.message} ${progress.progress ? `(${progress.progress}%)` : ''}`;
    if (progress.status === 'done') { button.textContent = '✓ Copy ready'; return; }
    if (progress.status === 'failed') throw new Error(progress.message || 'Copy failed.');
    setTimeout(() => trackCommercialReviewCopy(jobId, status, button), 1000);
  } catch (err) {
    if (status) status.textContent = `Could not create copy: ${err.message || err}`;
    button.disabled = false; button.textContent = '✂ Analyze breaks';
  }
}
async function rerecordFromHealth(recId, button) {
  const original = button.textContent;
  button.disabled = true; button.textContent = 'Finding…';
  try {
    const d = await post('/epg-web/api/recording-health/rerecord', {rec_id: recId});
    if (!d.ok) throw new Error(d.error || 'Could not find a re-recording.');
    if (d.message) alert(d.message);
    else {
      const when = d.start_ts ? new Date(Number(d.start_ts) * 1000).toLocaleString() : '';
      alert(d.duplicate
        ? `A re-recording is already queued on ${d.channel || 'a channel'}${when ? ` for ${when}` : ''}.`
        : `Re-recording scheduled on ${d.channel || 'a channel'}${when ? ` for ${when}` : ''}.`);
    }
    await loadRecordingHealth(); loadSchedule(); loadRecs();
  } catch (err) {
    alert(err.message || String(err));
  } finally {
    button.disabled = false; button.textContent = original;
  }
}
async function loadIncompletePlexCopies() {
  const list = document.getElementById('incomplete-plex-list');
  const empty = document.getElementById('incomplete-plex-empty');
  if (!list || !empty) return;
  list.innerHTML = '<div style="color:#64748b;font-size:13px;padding:6px 0;">Checking current Plex files…</div>';
  try {
    const d = await (await fetch('/epg-web/api/recording-health/incomplete-plex')).json();
    const copies = d.copies || [];
    if (!copies.length) { list.innerHTML = ''; empty.style.display = 'block'; return; }
    empty.style.display = 'none';
    list.innerHTML = copies.map(c => {
      const actual = healthDuration(c.actual);
      const expected = healthDuration(c.expected);
      const detail = `${actual} captured / ${expected} expected`;
      return `<div style="display:flex;align-items:center;gap:10px;padding:10px 2px;border-bottom:1px solid #222;flex-wrap:wrap;">
        <div style="flex:1;min-width:230px;">
          <strong style="font-size:14px;">${esc(c.title || 'Untitled')}</strong>
          <span style="margin-left:7px;background:#7f1d1d;color:#fecaca;border-radius:4px;padding:2px 6px;font-size:11px;font-weight:800;">INCOMPLETE</span>
          <div style="font-size:12px;color:#fbbf24;margin-top:5px;">${esc(detail)}${c.height ? ` · ${esc(c.height)}p` : ''}</div>
          <div style="font-size:11px;color:#64748b;margin-top:3px;">${esc(c.channel || '')} · ${esc(c.file_name || '')}</div>
        </div>
        <button class="btn btn-sm" style="background:#1d4ed8;color:#dbeafe;" onclick="scheduleIncompleteRerecord('${String(c.rec_id || '').replace(/[^a-zA-Z0-9-]/g,'')}',this)">↻ Schedule best re-record</button>
        <button class="btn btn-sm" style="background:#7f1d1d;color:#fecaca;" onclick="trashIncompletePlexCopy('${String(c.rec_id || '').replace(/[^a-zA-Z0-9-]/g,'')}')">🗑 Move to Trash</button>
      </div>`;
    }).join('');
  } catch (err) {
    list.innerHTML = `<div style="color:#f87171;font-size:13px;">Could not check Plex copies: ${esc(err.message || String(err))}</div>`;
  }
}
async function trashIncompletePlexCopy(recId) {
  if (!confirm('Move this incomplete Plex copy to Trash? You can restore it from Trash if needed.')) return;
  const d = await post('/epg-web/api/recording-health/incomplete-plex/trash', {rec_id: recId});
  if (!d.ok) { alert(d.error || 'Could not move the Plex copy to Trash.'); return; }
  await loadIncompletePlexCopies();
  loadStorageBar();
}
async function scheduleIncompleteRerecord(recId, button) {
  const original = button.textContent;
  button.disabled = true; button.textContent = 'Finding re-record…';
  try {
    const d = await post('/epg-web/api/recording-health/incomplete-plex/rerecord', {rec_id: recId});
    if (!d.ok) throw new Error(d.error || 'Could not schedule a re-recording.');
    const when = d.start_ts ? new Date(Number(d.start_ts) * 1000).toLocaleString() : '';
    alert(d.duplicate ? `A re-recording is already queued on ${d.channel || 'a channel'}${when ? ` for ${when}` : ''}.`
                      : `Re-recording scheduled on ${d.channel || 'a channel'}${when ? ` for ${when}` : ''}.`);
    await loadIncompletePlexCopies();
    loadSchedule();
  } catch (err) {
    alert(err.message || String(err));
  } finally {
    button.disabled = false; button.textContent = original;
  }
}
async function loadPlexTransferDebris() {
  const list = document.getElementById('plex-debris-list');
  const empty = document.getElementById('plex-debris-empty');
  if (!list || !empty) return;
  list.innerHTML = '<div style="color:#64748b;font-size:13px;padding:6px 0;">Checking Plex transfer leftovers…</div>';
  try {
    const d = await (await fetch('/epg-web/api/recording-health/plex-transfer-debris')).json();
    const files = d.files || [];
    if (!files.length) { list.innerHTML = ''; empty.style.display = 'block'; return; }
    empty.style.display = 'none';
    list.innerHTML = files.map(f => {
      const retry = f.retry_queued ? `<div style="font-size:12px;color:#86efac;margin-top:5px;font-weight:700;">✓ Re-record queued${f.retry_start_ts ? ` · ${new Date(Number(f.retry_start_ts) * 1000).toLocaleString()}` : ''}${f.retry_channel ? ` · ${esc(f.retry_channel)}` : ''}</div>` : '';
      const action = f.retry_queued
        ? '<span style="font-size:12px;color:#86efac;white-space:nowrap;">Re-record queued</span>'
        : `<button class="btn btn-sm" style="background:#1d4ed8;color:#dbeafe;" onclick="schedulePlexTransferRerecord(this.dataset.path,this)" data-path="${encodeURIComponent(f.relative_path || '')}">↻ Re-record</button>`;
      return `<div style="display:flex;align-items:center;gap:10px;padding:10px 2px;border-bottom:1px solid #222;flex-wrap:wrap;">
      <input class="plex-debris-choice" type="checkbox" data-path="${encodeURIComponent(f.relative_path || '')}" aria-label="Select ${esc(f.title || f.file_name || '')}">
      <div style="flex:1;min-width:230px;">
        <strong style="font-size:13px;color:#fecaca;">${esc(f.title || f.file_name || '')}</strong>
        <span style="margin-left:6px;font-size:11px;color:#64748b;">abandoned transfer</span>
        <div style="font-size:12px;color:#94a3b8;margin-top:4px;">${esc(fmtSize(f.size))} · ${esc(f.modified || '')}</div>
        <div style="font-size:11px;color:#64748b;margin-top:3px;">${esc(f.relative_path || '')}</div>
        ${retry}
      </div>
      ${action}
      <button class="btn btn-sm" style="background:#7f1d1d;color:#fecaca;" onclick="trashPlexTransferDebris(this.dataset.path,this)" data-path="${encodeURIComponent(f.relative_path || '')}">🗑 Clean up</button>
    </div>`;
    }).join('');
  } catch (err) {
    list.innerHTML = `<div style="color:#f87171;font-size:13px;">Could not check transfer leftovers: ${esc(err.message || String(err))}</div>`;
  }
}
function toggleAllPlexDebris(checked) {
  document.querySelectorAll('.plex-debris-choice').forEach(box => { box.checked = checked; });
}
async function rerecordAllPlexTransferDebris(button) {
  if (!confirm('For every abandoned transfer: queue the best clean future airing if one exists, otherwise add it to Wanted so future guide refreshes can schedule it. The old .part files and matching logs will then be permanently deleted to free Plex space. Continue?')) return;
  const original = button.textContent;
  button.disabled = true; button.textContent = 'Checking all…';
  try {
    const d = await post('/epg-web/api/recording-health/plex-transfer-debris/rerecord-all', {});
    if (!d.ok) throw new Error(d.error || 'Could not process abandoned transfers.');
    alert(`Processed ${d.total} abandoned transfer${d.total === 1 ? '' : 's'}: ${d.scheduled} queued or already queued, ${d.watching} added to Wanted for a future airing, ${d.cleaned} permanently deleted from Plex.${d.failed ? ` ${d.failed} were kept because cleanup failed.` : ''}`);
    await loadPlexTransferDebris();
    loadSchedule(); loadRecs(); loadStorageBar();
  } catch (err) {
    alert(err.message || String(err));
  } finally {
    button.disabled = false; button.textContent = original;
  }
}
async function trashSelectedPlexTransferDebris() {
  const selected = [...document.querySelectorAll('.plex-debris-choice:checked')]
    .map(box => decodeURIComponent(box.dataset.path || '')).filter(Boolean);
  if (!selected.length) { alert('Select one or more abandoned transfers first.'); return; }
  if (!confirm(`Move ${selected.length} abandoned transfer${selected.length === 1 ? '' : 's'} to Trash? Matching conversion logs will also be moved. This does not touch active recordings.`)) return;
  const selectAll = document.getElementById('plex-debris-select-all');
  if (selectAll) { selectAll.disabled = true; selectAll.checked = false; }
  let moved = 0, failed = 0;
  for (const relativePath of selected) {
    try {
      const d = await post('/epg-web/api/recording-health/plex-transfer-debris/trash', {relative_path: relativePath});
      if (d.ok) moved++; else failed++;
    } catch (_) { failed++; }
  }
  if (selectAll) selectAll.disabled = false;
  await loadPlexTransferDebris();
  loadStorageBar();
  alert(`Moved ${moved} transfer${moved === 1 ? '' : 's'} to Trash.${failed ? ` ${failed} could not be moved and remain listed.` : ''}`);
}
async function trashPlexTransferDebris(encodedPath, button) {
  const relativePath = decodeURIComponent(encodedPath || '');
  if (!relativePath || !confirm('Move this abandoned transfer file and its matching conversion log to Trash?')) return;
  const original = button.textContent;
  button.disabled = true; button.textContent = 'Cleaning…';
  try {
    const d = await post('/epg-web/api/recording-health/plex-transfer-debris/trash', {relative_path: relativePath});
    if (!d.ok) throw new Error((d.errors || []).join('\\n') || d.error || 'Cleanup failed.');
    await loadPlexTransferDebris();
    loadStorageBar();
  } catch (err) {
    alert(err.message || String(err));
  } finally {
    button.disabled = false; button.textContent = original;
  }
}
async function schedulePlexTransferRerecord(encodedPath, button) {
  const relativePath = decodeURIComponent(encodedPath || '');
  if (!relativePath) return;
  const original = button.textContent;
  button.disabled = true; button.textContent = 'Finding…';
  try {
    const d = await post('/epg-web/api/recording-health/plex-transfer-debris/rerecord', {relative_path: relativePath});
    if (!d.ok) throw new Error(d.error || 'No re-recording found.');
    const when = d.start_ts ? new Date(Number(d.start_ts) * 1000).toLocaleString() : '';
    alert(d.duplicate ? `A re-recording is already queued on ${d.channel || 'a channel'}${when ? ` for ${when}` : ''}.`
                      : `Re-recording scheduled on ${d.channel || 'a channel'}${when ? ` for ${when}` : ''}.`);
    await loadPlexTransferDebris();
    loadSchedule();
  } catch (err) {
    alert(err.message || String(err));
  } finally {
    button.disabled = false; button.textContent = original;
  }
}
async function importPriorRecordingLogs(button) {
  if (!confirm('Import the old raw FFmpeg logs into Recording Health? Successfully imported logs will then be removed from the recording drive.')) return;
  const original = button.textContent;
  button.disabled = true;
  button.textContent = 'Importing…';
  try {
    const d = await post('/epg-web/api/recording-health/import-logs', {});
    if (!d.ok) throw new Error(d.error || 'Import failed');
    alert(`Imported ${d.imported} log${d.imported === 1 ? '' : 's'} into Recording Health and removed ${d.deleted} raw file${d.deleted === 1 ? '' : 's'}. ${d.skipped ? `${d.skipped} file${d.skipped === 1 ? '' : 's'} could not be matched and were kept.` : ''}`);
    await loadRecordingHealth();
    await loadRawLogFiles();
  } catch (err) {
    alert(`Could not import old logs: ${err.message || err}`);
  } finally {
    button.disabled = false;
    button.textContent = original;
  }
}
async function loadRawLogFiles() {
  const list = document.getElementById('raw-log-list');
  const empty = document.getElementById('raw-log-empty');
  if (!list || !empty) return;
  list.innerHTML = '<div style="color:#64748b;font-size:13px;">Loading raw logs…</div>';
  try {
    const d = await (await fetch('/epg-web/api/recording-health/raw-logs')).json();
    if (!d.ok) throw new Error(d.error || 'Could not load logs');
    if (!d.files.length) { list.innerHTML = ''; empty.style.display = ''; return; }
    empty.style.display = 'none';
    list.innerHTML = `<div style="font-size:12px;color:#94a3b8;margin-bottom:8px;">${d.files.length} file${d.files.length === 1 ? '' : 's'} · ${fmtSize(d.total)}</div>` + d.files.map(f =>
      `<div style="display:flex;gap:12px;padding:7px 0;border-bottom:1px solid #1e293b;font-size:12px;"><span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(f.name)}">${esc(f.name)}</span><span style="color:#94a3b8;white-space:nowrap;">${fmtSize(f.size)}</span><span style="color:#64748b;white-space:nowrap;">${esc(f.modified)}</span></div>`
    ).join('');
  } catch (err) {
    list.innerHTML = `<div style="color:#f87171;font-size:13px;">Could not load raw logs: ${esc(err.message || String(err))}</div>`;
  }
}
async function schedUpdate(i,s){await post('/epg-web/api/schedule',{action:'update',index:i,status:s});loadSchedule();}
async function schedRemove(i){await post('/epg-web/api/schedule',{action:'remove',index:i});loadSchedule();}

// ── Conversions ───────────────────────────────────────────────────────────────
async function loadTsFiles() {
  const d = await (await fetch('/epg-web/api/convert/list')).json();
  document.getElementById('conv-dir').textContent = 'Source: ' + (d.dir||'');
  const el = document.getElementById('ts-list');
  if (!d.files || !d.files.length) {
    el.innerHTML = '<div class="empty">No .ts files found in source folder.</div>';
    return;
  }
  el.innerHTML = d.files.map(f => `
    <div class="conv-item">
      <span class="conv-file">${esc(f)}</span>
      <button class="btn btn-primary btn-sm" onclick="startConv(${JSON.stringify(f)})">▶ Convert</button>
    </div>`).join('');
}
async function startConv(file) {
  const d = await post('/epg-web/api/convert/start', {file});
  if (d.error) { alert('Error: '+d.error); return; }
  pollConversions();
}
let _pollTimer = null;
function pollConversions() {
  if (_pollTimer) clearInterval(_pollTimer);
  _pollTimer = setInterval(async () => {
    const d = await (await fetch('/epg-web/api/convert/status')).json();
    const convs = d.conversions || {};
    const ids = Object.keys(convs);
    const card = document.getElementById('conv-jobs-card');
    if (!ids.length) { card.style.display='none'; return; }
    card.style.display='block';
    const running = ids.some(id => convs[id].status === 'running' || convs[id].status === 'starting');
    if (!running) { clearInterval(_pollTimer); _pollTimer=null; }
    document.getElementById('conv-jobs').innerHTML = ids.map(id => {
      const c = convs[id];
      const barCls = c.status==='done'?'done':c.status==='error'?'error':'';
      const statusText = c.status==='done'?'✅ Done':c.status==='error'?'❌ Error':
                         c.status==='cancelled'?'⛔ Cancelled':`${c.progress||0}%`;
      return `<div class="conv-item">
        <span class="conv-file">${esc(c.file)}</span>
        <div class="conv-bar-wrap"><div class="conv-bar ${barCls}" style="width:${c.progress||0}%"></div></div>
        <span class="conv-pct">${statusText}</span>
        ${c.status==='running'?`<button class="btn btn-danger btn-sm" onclick="cancelConv('${id}')">■</button>`:''}
      </div>`;
    }).join('');
  }, 1500);
}
async function cancelConv(id) { await post('/epg-web/api/convert/cancel',{id}); }

// ── Helpers ───────────────────────────────────────────────────────────────────
async function post(url,body) {
  const r = await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  overlapBarSoon(url);
  return r.json();
}
function esc(s){return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function setEl(id,msg,cls){const e=document.getElementById(id);e.textContent=msg;e.className='status-msg '+(cls||'');}

// ── Init handled by autoLoad() above ──────────────────────────────────────────
</script>
</body>
</html>"""

# ── Isolated Eaglecast / Xtream test page ────────────────────────────────────
# This deliberately has its own config file and routes.  It does not feed the
# primary guide, channel mapping, or recording agent until its provider has
# been tested and intentionally integrated.
EAGLECAST_TEST_CONFIG = os.path.join(BASE_DIR, 'eaglecast_test_config.json')
EAGLECAST_TEST_DIR = os.path.expanduser('~/Movies/Recordings/Eaglecast Test')
_eaglecast_recording_lock = threading.Lock()
_eaglecast_recording = {'status': 'idle', 'pid': None, 'channel': '', 'file': '', 'message': ''}

def _eaglecast_local_request():
    """Keep Xtream credentials off the public DuckDNS endpoint."""
    host = (request.host or '').split(':', 1)[0].lower()
    return request.remote_addr in ('127.0.0.1', '::1') and host in ('localhost', '127.0.0.1', '::1')

def _load_eaglecast_test_config():
    try:
        with open(EAGLECAST_TEST_CONFIG) as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def _eaglecast_test_public_config():
    cfg = _load_eaglecast_test_config()
    return {
        'server_url': cfg.get('server_url', ''),
        'username_set': bool(cfg.get('username')),
        'password_set': bool(cfg.get('password')),
        'configured': bool(cfg.get('server_url') and cfg.get('username') and cfg.get('password')),
    }

def _save_eaglecast_test_config(data):
    os.makedirs(BASE_DIR, exist_ok=True)
    tmp_path = EAGLECAST_TEST_CONFIG + '.tmp'
    with open(tmp_path, 'w') as handle:
        json.dump(data, handle, indent=2)
    os.replace(tmp_path, EAGLECAST_TEST_CONFIG)

def _eaglecast_live_streams(cfg):
    """Return the provider's live stream metadata without exposing credentials."""
    from urllib import request as urlreq
    from urllib.parse import urlencode
    query = urlencode({'username': cfg['username'], 'password': cfg['password'],
                       'action': 'get_live_streams'})
    req = urlreq.Request(f"{cfg['server_url']}/player_api.php?{query}",
                         headers={'User-Agent': 'EPG-Manager Eaglecast Test'})
    with urlreq.urlopen(req, timeout=30) as response:
        payload = json.loads(response.read().decode('utf-8'))
    return payload if isinstance(payload, list) else []

@app.route('/epg-web/api/eaglecast-epg-probe')
def api_eaglecast_epg_probe():
    """Read-only: what Eaglecast says is airing on a stream, beside what the guide says is airing on the channel mapped to it.

    ``?stream_id=176929``.  A different title on the two sides means the stream carries a different feed (a Canadian or
    other-region schedule) than the guide channel it is mapped to.  The provider address and login are never included.
    """
    from urllib import parse as urlparse, request as urlreq
    stream_id = re.sub(r'\D', '', request.args.get('stream_id', ''))
    if not stream_id:
        return jsonify({'error': 'give ?stream_id='}), 400
    cfg = _load_eaglecast_test_config()
    if not all(cfg.get(key) for key in ('server_url', 'username', 'password')):
        return jsonify({'error': 'Eaglecast is not set up'}), 503
    out = {'stream_id': stream_id, 'guide_channel': '', 'guide_now': [], 'provider_now': []}
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        row = conn.execute("SELECT channel_id, provider_channel_name FROM provider_streams "
                           "WHERE provider='eaglecast' AND stream_id=?", (stream_id,)).fetchone()
        conn.close()
    except sqlite3.Error:
        row = None
    if row:
        out['guide_channel'] = str(row[0])
        out['provider_name'] = str(row[1] or '')
        out['guide_now'] = _guide_now_titles(row[0], time.time())
    try:
        query = urlparse.urlencode({'username': cfg['username'], 'password': cfg['password'],
                                    'action': 'get_short_epg', 'stream_id': stream_id, 'limit': '4'})
        req = urlreq.Request(cfg['server_url'].rstrip('/') + '/player_api.php?' + query,
                             headers={'User-Agent': 'EPG-Manager Eaglecast Test'})
        with urlreq.urlopen(req, timeout=15) as response:
            payload = json.loads(response.read())
        for item in (payload.get('epg_listings') if isinstance(payload, dict) else None) or []:
            out['provider_now'].append({
                'title': _decode_provider_epg_text(item.get('title'))[:120],
                'start': str(item.get('start', ''))[:25], 'end': str(item.get('end', ''))[:25]})
    except Exception as exc:
        out['provider_error'] = type(exc).__name__          # the message could carry the address
    return jsonify(out)


def _guide_now_titles(channel_id, now, count=3):
    """The guide's programme on a channel now, then the next ones: [{title, start, stop}] (local times)."""
    rows = []
    for p in _epg.get('programmes', []):
        if p.get('channel_id') == channel_id and (p.get('stop_ts') or 0) > now:
            rows.append(p)
    rows.sort(key=lambda p: p.get('start_ts') or 0)
    return [{'title': str(p.get('title') or '')[:120],
             'start': _local_dt(p['start_ts']).strftime('%a %H:%M'),
             'stop': _local_dt(p['stop_ts']).strftime('%H:%M')} for p in rows[:count]]


def _eaglecast_public_recording_status():
    with _eaglecast_recording_lock:
        data = dict(_eaglecast_recording)
    data.pop('pid', None)
    return data

def _run_eaglecast_recording_test(channel, stream_url, output_file):
    """A deliberately short, standalone capture.  It never goes to Plex."""
    try:
        cmd = ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
               '-i', stream_url, '-t', '60', '-c', 'copy', output_file]
        process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, text=True)
        with _eaglecast_recording_lock:
            _eaglecast_recording.update({'status': 'recording', 'pid': process.pid,
                                         'channel': channel, 'file': output_file,
                                         'message': 'Recording one minute…'})
        stderr = process.communicate()[1] or ''
        if process.returncode:
            message = (stderr.strip().splitlines()[-1] if stderr.strip()
                       else f'FFmpeg stopped with code {process.returncode}.')
            status = 'failed'
        elif not os.path.exists(output_file) or os.path.getsize(output_file) < 1024 * 1024:
            status, message = 'failed', 'The test finished but produced an unexpectedly small file.'
        else:
            status, message = 'passed', 'One-minute recording completed. It is in the Eaglecast Test folder, not Plex.'
        with _eaglecast_recording_lock:
            _eaglecast_recording.update({'status': status, 'pid': None, 'message': message})
    except Exception as exc:
        with _eaglecast_recording_lock:
            _eaglecast_recording.update({'status': 'failed', 'pid': None,
                                         'message': f'Recording test failed: {exc}'})

@app.route('/eaglecast-test')
def eaglecast_test_page():
    if not _eaglecast_local_request():
        return ('This private setup page is available only on the Mac at '
                'http://localhost:5001/eaglecast-test.', 403)
    return EAGLECAST_TEST_HTML

@app.route('/eaglecast-test/api/config', methods=['GET', 'POST'])
def eaglecast_test_config():
    if not _eaglecast_local_request():
        return jsonify({'ok': False, 'error': 'This private setup page is local-only.'}), 403
    if request.method == 'GET':
        return jsonify({'ok': True, **_eaglecast_test_public_config()})
    data = request.json or {}
    server_url = str(data.get('server_url') or '').strip().rstrip('/')
    username = str(data.get('username') or '').strip()
    password = str(data.get('password') or '')
    parsed = __import__('urllib.parse', fromlist=['urlparse']).urlparse(server_url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password:
        return jsonify({'ok': False, 'error': 'Enter a normal server URL such as https://provider.example:8443 — no username or password in the URL.'}), 400
    if not username or not password:
        return jsonify({'ok': False, 'error': 'Username and password are required.'}), 400
    _save_eaglecast_test_config({'server_url': server_url, 'username': username, 'password': password})
    return jsonify({'ok': True, **_eaglecast_test_public_config()})

@app.route('/eaglecast-test/api/test', methods=['POST'])
def eaglecast_test_connection():
    if not _eaglecast_local_request():
        return jsonify({'ok': False, 'error': 'This private setup page is local-only.'}), 403
    cfg = _load_eaglecast_test_config()
    if not all(cfg.get(key) for key in ('server_url', 'username', 'password')):
        return jsonify({'ok': False, 'error': 'Save the server URL, username, and password first.'}), 400
    from urllib import request as urlreq
    from urllib.parse import urlencode
    try:
        query = urlencode({'username': cfg['username'], 'password': cfg['password']})
        url = f"{cfg['server_url']}/player_api.php?{query}"
        req = urlreq.Request(url, headers={'User-Agent': 'EPG-Manager Eaglecast Test'})
        with urlreq.urlopen(req, timeout=20) as response:
            payload = json.loads(response.read().decode('utf-8'))
        user = payload.get('user_info') or {}
        if str(user.get('auth', '0')) != '1':
            return jsonify({'ok': False, 'error': 'The server responded, but rejected the Xtream login.'}), 401
        return jsonify({
            'ok': True,
            'status': user.get('status') or 'Active',
            'max_connections': user.get('max_connections') or 'not reported',
            'active_connections': user.get('active_cons') or 0,
            'expires_at': user.get('exp_date') or '',
        })
    except Exception as exc:
        return jsonify({'ok': False, 'error': f'Could not connect: {exc}'}), 502

@app.route('/eaglecast-test/api/channels', methods=['POST'])
def eaglecast_test_channels():
    if not _eaglecast_local_request():
        return jsonify({'ok': False, 'error': 'This private setup page is local-only.'}), 403
    cfg = _load_eaglecast_test_config()
    if not all(cfg.get(key) for key in ('server_url', 'username', 'password')):
        return jsonify({'ok': False, 'error': 'Save the provider settings first.'}), 400
    try:
        streams = _eaglecast_live_streams(cfg)
        names = [str(item.get('name') or '').strip() for item in streams if item.get('name')]
        return jsonify({'ok': True, 'total': len(names), 'sample': names[:100]})
    except Exception as exc:
        return jsonify({'ok': False, 'error': f'Could not load channels: {exc}'}), 502

@app.route('/eaglecast-test/api/integrate', methods=['POST'])
def eaglecast_test_integrate():
    if not _eaglecast_local_request():
        return jsonify({'ok': False, 'error': 'This private setup page is local-only.'}), 403
    try:
        result = _map_eaglecast_streams()
        return jsonify({'ok': True, **result})
    except Exception as exc:
        return jsonify({'ok': False, 'error': f'Could not map Eaglecast to the guide: {exc}'}), 502

@app.route('/eaglecast-test/api/recording/status')
def eaglecast_test_recording_status():
    if not _eaglecast_local_request():
        return jsonify({'ok': False, 'error': 'This private setup page is local-only.'}), 403
    return jsonify({'ok': True, **_eaglecast_public_recording_status()})

@app.route('/eaglecast-test/api/recording/start', methods=['POST'])
def eaglecast_test_recording_start():
    """Start a one-minute capture in a quarantine folder, never Plex."""
    if not _eaglecast_local_request():
        return jsonify({'ok': False, 'error': 'This private setup page is local-only.'}), 403
    cfg = _load_eaglecast_test_config()
    if not all(cfg.get(key) for key in ('server_url', 'username', 'password')):
        return jsonify({'ok': False, 'error': 'Save the provider settings first.'}), 400
    requested_name = str((request.json or {}).get('channel_name') or '').strip()
    if not requested_name or len(requested_name) > 160:
        return jsonify({'ok': False, 'error': 'Enter a channel name from the sample above.'}), 400
    with _eaglecast_recording_lock:
        if _eaglecast_recording['status'] in ('starting', 'recording'):
            return jsonify({'ok': False, 'error': 'An Eaglecast test recording is already running.'}), 409
        _eaglecast_recording.update({'status': 'starting', 'pid': None, 'channel': '',
                                     'file': '', 'message': 'Finding the requested channel…'})
    try:
        streams = _eaglecast_live_streams(cfg)
        normalized = requested_name.casefold()
        match = next((item for item in streams
                      if str(item.get('name') or '').strip().casefold() == normalized), None)
        if not match:
            match = next((item for item in streams
                          if normalized in str(item.get('name') or '').strip().casefold()), None)
        stream_id = str((match or {}).get('stream_id') or '').strip()
        if not stream_id:
            with _eaglecast_recording_lock:
                _eaglecast_recording.update({'status': 'idle', 'message': ''})
            return jsonify({'ok': False, 'error': 'No matching live channel was found. Copy a name exactly from the sample.'}), 404
        channel_name = str(match.get('name') or requested_name).strip()
        extension = str(match.get('container_extension') or 'ts').strip().lstrip('.')
        from urllib.parse import quote
        stream_url = (f"{cfg['server_url']}/live/{quote(str(cfg['username']), safe='')}"
                      f"/{quote(str(cfg['password']), safe='')}/{stream_id}.{extension}")
        os.makedirs(EAGLECAST_TEST_DIR, exist_ok=True)
        filename = f"{_safe_filename(channel_name)}_{int(time.time())}_eaglecast-test.ts"
        output_file = os.path.join(EAGLECAST_TEST_DIR, filename)
        thread = threading.Thread(target=_run_eaglecast_recording_test,
                                  args=(channel_name, stream_url, output_file), daemon=True)
        thread.start()
        return jsonify({'ok': True, 'channel': channel_name,
                        'message': 'Starting a one-minute test recording. Do not watch Eaglecast during this test; your plan allows one stream.'})
    except Exception as exc:
        with _eaglecast_recording_lock:
            _eaglecast_recording.update({'status': 'failed', 'pid': None,
                                         'message': f'Could not start test: {exc}'})
        return jsonify({'ok': False, 'error': f'Could not start recording test: {exc}'}), 502

EAGLECAST_TEST_HTML = r'''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Eaglecast Test</title><style>
body{margin:0;background:#090d16;color:#dbe5f5;font:16px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}main{max-width:760px;margin:42px auto;padding:0 22px}.card{background:#101827;border:1px solid #263247;border-radius:12px;padding:22px;margin:16px 0}h1{margin:0 0 8px;color:#60a5fa}h2{font-size:16px;margin:0 0 14px;color:#cbd5e1}p,.hint{color:#94a3b8;line-height:1.45}.warning{color:#fbbf24}label{display:block;margin:13px 0 5px;color:#cbd5e1;font-size:13px}input{box-sizing:border-box;width:100%;padding:10px;border:1px solid #334155;border-radius:6px;background:#0b1220;color:#e2e8f0}button{margin:12px 8px 0 0;padding:9px 12px;border:0;border-radius:6px;background:#2563eb;color:white;font-weight:650;cursor:pointer}button:disabled{opacity:.55;cursor:wait}.secondary{background:#334155}.result{margin-top:14px;padding:12px;border-radius:6px;background:#0b1220;white-space:pre-wrap}.ok{color:#86efac}.bad{color:#fca5a5}ul{max-height:260px;overflow:auto;padding-left:22px;color:#cbd5e1}</style></head>
<body><main><h1>🧪 Eaglecast Test</h1><p>Private setup sandbox. It is separate from PrimeStreams and cannot change your guide or recordings.</p>
<div class="card"><h2>1. Xtream connection</h2><p class="warning">Open this page only on the Mac: <b>http://localhost:5001/eaglecast-test</b>. Your password stays in a separate local Mac configuration file and is never displayed here.</p>
<label>Server URL</label><input id="url" placeholder="https://provider.example:8443">
<label>Username</label><input id="user" autocomplete="off" placeholder="Xtream username">
<label>Password</label><input id="pass" type="password" autocomplete="new-password" placeholder="Xtream password">
<button id="save" onclick="save()">Save private settings</button><button class="secondary" id="test" onclick="test()">Test connection</button><div id="result" class="result hint">Enter the three Xtream fields, save them, then test the connection.</div></div>
<div class="card"><h2>2. Channel check</h2><p>After a successful connection test, confirm Eaglecast actually returns a live-channel list.</p><button class="secondary" id="channels" onclick="channels()">Load channel sample</button><div id="channelResult" class="result hint">No channel test yet.</div><ul id="list"></ul></div>
<div class="card"><h2>3. Add Eaglecast to EPG Manager</h2><p>Matches <b>US</b> Eaglecast live channels to your existing guide. It does not download or show Eaglecast’s guide. PrimeStreams stays preferred whenever it already has the channel; Eaglecast fills in channels PrimeStreams does not have.</p><button class="secondary" id="integrate" onclick="integrate()">Map Eaglecast channels to my guide</button><div id="integrateResult" class="result hint">Not added to the main guide yet.</div></div>
<div class="card"><h2>4. One-minute recording test</h2><p>This captures exactly one minute on the Mac, to <b>Movies/Recordings/Eaglecast Test</b>. It does not enter Plex, the guide, or your normal recording schedule.</p><p class="warning">Your Eaglecast plan has one connection. Do not watch Eaglecast while this test is running.</p><label>Channel to test</label><input id="recordChannel" placeholder="Copy a channel name from the sample, e.g. US| COZI"><button id="record" onclick="recordTest()">Record one-minute test</button><div id="recordResult" class="result hint">No recording test yet.</div></div>
</main><script>
const result=document.getElementById('result'), channelResult=document.getElementById('channelResult'), integrateResult=document.getElementById('integrateResult'), recordResult=document.getElementById('recordResult');
function show(el,msg,ok){el.textContent=msg;el.className='result '+(ok?'ok':'bad')}
async function api(path,body){const r=await fetch(path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined});return r.json()}
async function setup(){const d=await api('/eaglecast-test/api/config');if(!d.ok){show(result,d.error,false);return}document.getElementById('url').value=d.server_url||'';if(d.configured)show(result,'Private Eaglecast settings are saved. Re-enter username and password only if you need to change them.',true)}
async function save(){const b=document.getElementById('save');b.disabled=true;try{const d=await api('/eaglecast-test/api/config',{server_url:url.value.trim(),username:user.value.trim(),password:pass.value});if(!d.ok)throw Error(d.error);pass.value='';show(result,'Saved locally on this Mac. Now click Test connection.',true)}catch(e){show(result,e.message,false)}finally{b.disabled=false}}
async function test(){const b=document.getElementById('test');b.disabled=true;show(result,'Connecting…',true);try{const d=await api('/eaglecast-test/api/test',{});if(!d.ok)throw Error(d.error);show(result,`Connected: ${d.status}\nActive connections: ${d.active_connections}\nPlan maximum: ${d.max_connections}\nExpiry reported: ${d.expires_at||'not reported'}`,true)}catch(e){show(result,e.message,false)}finally{b.disabled=false}}
async function channels(){const b=document.getElementById('channels');b.disabled=true;try{const d=await api('/eaglecast-test/api/channels',{});if(!d.ok)throw Error(d.error);show(channelResult,`${d.total} live channels returned. First 100 shown below.`,true);list.innerHTML=d.sample.map(n=>`<li>${String(n).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}</li>`).join('')}catch(e){show(channelResult,e.message,false)}finally{b.disabled=false}}
async function integrate(){const b=document.getElementById('integrate');b.disabled=true;show(integrateResult,'Matching Eaglecast to your existing guide…',true);try{const d=await api('/eaglecast-test/api/integrate',{});if(!d.ok)throw Error(d.error);show(integrateResult,`Added ${d.matched_channels} mapped guide channels from ${d.live_channels} US Eaglecast live channels. Reload the normal EPG Manager page to use them.`,true)}catch(e){show(integrateResult,e.message,false)}finally{b.disabled=false}}
let recordTimer=null;
async function recordingStatus(){try{const d=await api('/eaglecast-test/api/recording/status');if(!d.ok)throw Error(d.error);const active=['starting','recording'].includes(d.status);show(recordResult,`${d.status==='idle'?'No recording test yet.':d.message}${d.channel?`\nChannel: ${d.channel}`:''}${d.file?`\nFile: ${d.file}`:''}`,d.status!=='failed');document.getElementById('record').disabled=active;if(active&&!recordTimer)recordTimer=setInterval(recordingStatus,1500);if(!active&&recordTimer){clearInterval(recordTimer);recordTimer=null}}catch(e){show(recordResult,e.message,false)}}
async function recordTest(){const channel=document.getElementById('recordChannel').value.trim();if(!channel){show(recordResult,'Copy a channel name from the sample first.',false);return}const b=document.getElementById('record');b.disabled=true;show(recordResult,'Starting…',true);try{const d=await api('/eaglecast-test/api/recording/start',{channel_name:channel});if(!d.ok)throw Error(d.error);show(recordResult,d.message+'\nChannel: '+d.channel,true);recordTimer=setInterval(recordingStatus,1500)}catch(e){show(recordResult,e.message,false);b.disabled=false}}
setup();</script></body></html>'''

# ── Startup auto-load ────────────────────────────────────────────────────────

def _startup_load():
    try:
        cfg     = load_config()
        db_path = cfg.get('guide_db_path', os.path.join(BASE_DIR, 'guide.db'))
        tz_str  = cfg.get('timezone', 'America/New_York')
        sd_user = cfg.get('sd_user', '')
        sd_pass = cfg.get('sd_pass', '')

        # Load the first visible 12-hour window before anything else.  The
        # browser can render its complete on-screen grid from this small slice;
        # loading every saved programme is deliberately deferred below.
        if os.path.exists(db_path):
            try:
                reconciliation = _reconcile_stale_eaglecast_channel_ids(db_path)
                if (reconciliation['moved'] or reconciliation['removed_alias']
                        or reconciliation['ambiguous']):
                    print('[eaglecast] reconciled stale channel IDs: '
                          f"moved={reconciliation['moved']} "
                          f"removed_aliases={reconciliation['removed_alias']} "
                          f"needs_review={reconciliation['ambiguous']}")
                initial_start = datetime.now(timezone.utc).replace(
                    minute=0, second=0, microsecond=0)
                count = load_epg_from_db(
                    db_path, tz_str, window_start=initial_start, window_hours=12
                )
                _schedule_active_series(db_path)
                print(f'[startup] Loaded {count} programmes for the first guide window')

                # Make the usable first grid visible before reading the full
                # database.  Status polling reports real progress underneath
                # the guide while this worker completes.
                _startup_status.update({
                    'loading': False, 'background_loading': True,
                    'phase': 'Starting complete guide load', 'completed': 0, 'total': 0,
                })

                def _load_complete_guide():
                    def progress(phase, completed, total):
                        _startup_status.update({
                            'phase': phase, 'completed': completed, 'total': total,
                        })
                    try:
                        total = load_epg_from_db(db_path, tz_str, progress=progress)
                        _schedule_active_series(db_path)
                        print(f'[startup] Complete guide ready — {total} programmes loaded')
                    except Exception as exc:
                        print(f'[startup] complete guide load failed: {exc}')
                    finally:
                        _startup_status.update({
                            'background_loading': False, 'phase': '',
                            'completed': 0, 'total': 0,
                        })
                threading.Thread(target=_load_complete_guide,
                                 name='epg-complete-guide-load', daemon=True).start()

                # Build the team picker independently of the visible guide.
                # It scans only upcoming, sports-classified matchup listings.
                def _refresh_team_catalog():
                    try:
                        count = refresh_sports_team_catalog(db_path)
                        print(f'[startup] Sports team catalog refreshed: {count} teams')
                    except Exception as exc:
                        print(f'[startup] sports team catalog refresh failed: {exc}')
                threading.Thread(target=_refresh_team_catalog,
                                 name='epg-sports-team-catalog', daemon=True).start()

                # The provider's bulk XML can lag while the live player API is
                # current.  Refresh favourite-channel windows in the
                # background so a normal restart repairs those gaps without
                # delaying the web server becoming available.
                def _refresh_live_favourites():
                    try:
                        result = refresh_provider_live_epg(db_path)
                        if result.get('updated'):
                            total = load_epg_from_db(db_path, tz_str)
                            _schedule_active_series(db_path)
                            print(f'[startup] Refreshed {result["channels"]} live provider channels; {total} programmes loaded')
                        elif result.get('error'):
                            print(f'[startup] live provider EPG: {result["error"]}')
                    except Exception as exc:
                        print(f'[startup] live provider EPG refresh failed: {exc}')
                threading.Thread(target=_refresh_live_favourites,
                                 name='epg-live-provider-favourites', daemon=True).start()
            except Exception as e:
                print(f'[startup] guide.db load failed: {e}')

        # If SD credentials exist and guide is empty or stale (last entry < 24h
        # from now), auto-fetch.  Check the database rather than the initial
        # on-screen slice, which intentionally only reaches 12 hours ahead.
        if sd_user and sd_pass:
            stale = True
            try:
                conn = sqlite3.connect(db_path)
                last = conn.execute('SELECT MAX(end_utc) FROM guide').fetchone()[0]
                conn.close()
                if last:
                    last_ts = datetime.strptime(last, '%Y%m%d%H%M%S').replace(
                        tzinfo=timezone.utc).timestamp()
                    stale = last_ts < (time.time() + 86400)
            except Exception:
                pass
            if stale:
                print('[startup] Guide stale — auto-fetching from Schedules Direct…')
                _sd_status['running'] = True
                _sd_status['log']     = []
                _sd_status['result']  = None
                _sd_status['error']   = None
                def _run():
                    try:
                        from sd_guide import fetch_sd_guide
                        def log(msg):
                            print(f'[SD] {msg}')
                            _sd_status['log'].append(msg)
                        result = fetch_sd_guide(sd_user, sd_pass, db_path, days=21, log=log)
                        count  = load_epg_from_db(db_path, tz_str)
                        _sd_status['result'] = {**result, 'total_loaded': count}
                        print(f'[startup] SD fetch complete — {count} programmes loaded')
                    except Exception as e:
                        _sd_status['error'] = str(e)
                        print(f'[startup] SD fetch error: {e}')
                    finally:
                        _sd_status['running'] = False
                threading.Thread(target=_run, daemon=True).start()
    finally:
        _startup_status['loading'] = False

# ── Daily guide refresh ───────────────────────────────────────────────────────
# Replaces the 3:00 AM job that used to run on another computer and call this server.

DAILY_REFRESH_MARKER = 'daily_guide_refresh.json'

def _daily_refresh_due(now, last_run_date, hour=3, enabled=True, window_hours=3):
    """True when the daily refresh should start now.

    It runs once per local day, inside the window that opens at ``hour``, so a restart
    during the window catches a missed run and a restart later in the day does not
    trigger a surprise refresh.
    """
    if not enabled or last_run_date == now.date().isoformat():
        return False
    return hour <= now.hour < hour + window_hours

def _read_daily_refresh_marker():
    try:
        with open(os.path.join(BASE_DIR, DAILY_REFRESH_MARKER), encoding='utf-8') as handle:
            return str(json.load(handle).get('date', ''))
    except (OSError, ValueError, AttributeError):
        return ''

def _write_daily_refresh_marker(day):
    try:
        with open(os.path.join(BASE_DIR, DAILY_REFRESH_MARKER), 'w', encoding='utf-8') as handle:
            json.dump({'date': day}, handle)
    except OSError as exc:
        print(f'[daily-guide] could not save the run marker: {exc}')

def _wait_for_guide_load(timeout=1800):
    """Wait for any guide load already in progress, so two full loads never overlap."""
    deadline = time.time() + timeout
    while time.time() < deadline and (_startup_status['loading'] or _startup_status['background_loading']):
        time.sleep(15)

def _run_daily_guide_refresh():
    """The provider guide first, then 21 days from Schedules Direct, as the old job did."""
    def status_of(resp):
        return resp[1] if isinstance(resp, tuple) else getattr(resp, 'status_code', 200)
    try:
        with app.test_request_context('/epg-web/api/fetch-guide', method='POST'):
            print(f'[daily-guide] provider guide: HTTP {status_of(api_fetch_guide())}')
    except Exception as exc:
        print(f'[daily-guide] provider guide failed: {exc}')
    _wait_for_guide_load()
    try:
        with app.test_request_context('/epg-web/api/fetch-sd', method='POST', json={'days': 21}):
            print(f'[daily-guide] Schedules Direct: HTTP {status_of(api_fetch_sd())}')
    except Exception as exc:
        print(f'[daily-guide] Schedules Direct failed: {exc}')

OVERLAP_LOOKAHEAD_DAYS = 60          # every booking ahead: the guide runs about 3 weeks, series rules can book further
OVERLAP_LOOKAHEAD_HOURS = OVERLAP_LOOKAHEAD_DAYS * 24


def _booking_overlaps(hours=OVERLAP_LOOKAHEAD_HOURS, now=None):
    """Bookings that want one streaming connection at the same time, more of them than it allows.

    Looks at everything running or booked to start in the next ``hours`` hours.  Returns a list, earliest first, of
    ``{'provider', 'capacity', 'start_ts', 'when', 'bookings': [{'id', 'title', 'channel', 'start_ts', 'stop_ts'}]}``.
    """
    now = time.time() if now is None else now
    live = ('queued', 'scheduled', 'agent_claimed', 'preflight', 'waiting', 'recording')
    try:
        conn = sqlite3.connect(_guide_db_path(), timeout=5)
        conn.execute('PRAGMA busy_timeout=5000')
        conn.row_factory = sqlite3.Row
        have = {r[1] for r in conn.execute('PRAGMA table_info(recordings)')}
        extra_cols = ''.join(', ' + c for c in ('season_num', 'episode_num', 'is_series', 'origin') if c in have)
        rows = [dict(r) for r in conn.execute(
            "SELECT rec_id, title, channel, start_ts, stop_ts, status, COALESCE(stream_provider,'primestreams') AS provider"
            + extra_cols +
            " FROM recordings WHERE status IN ({}) AND start_ts < ? AND stop_ts > ? ORDER BY start_ts".format(
                ','.join('?' * len(live))), list(live) + [now + hours * 3600, now]).fetchall()]
        conn.close()
    except sqlite3.Error:
        return []
    capacity = {'eaglecast': 1, 'primestreams': _primestreams_max_connections()}
    found = []
    for provider in ('primestreams', 'eaglecast'):
        mine = [r for r in rows if r['provider'] == provider]
        allowed = capacity.get(provider, 1)
        clusters, current, reach = [], [], 0.0
        for row in mine:                                   # runs of bookings that overlap one another
            if current and float(row['start_ts']) >= reach:
                clusters.append(current)
                current, reach = [], 0.0
            current.append(row)
            reach = max(reach, float(row['stop_ts']))
        if current:
            clusters.append(current)
        for cluster in clusters:
            peak = max(sum(1 for other in cluster if other['start_ts'] <= row['start_ts'] < other['stop_ts'])
                       for row in cluster)
            if peak > allowed:
                start = float(cluster[0]['start_ts'])
                found.append({'provider': provider, 'capacity': allowed, 'start_ts': start,
                              'when': _local_dt(start).strftime('%a %-I:%M %p'),
                              'bookings': [{'id': r['rec_id'], 'title': r['title'], 'channel': r['channel'],
                                            'start_ts': r['start_ts'], 'stop_ts': r['stop_ts'], 'status': r['status'],
                                            'film': _is_film_booking(r), 'origin': r.get('origin') or ''}
                                           for r in cluster]})
    found.sort(key=lambda item: item['start_ts'])
    return found


@app.route('/epg-web/api/recording-overlaps')
def api_recording_overlaps():
    """Read-only: bookings in the next day and a half that want the same connection together, plus the nightly check's
    last result and when it runs next (shown at the top of the Planner)."""
    cfg = load_config()
    enabled = bool(cfg.get('overlap_check', True))
    hour = int(cfg.get('overlap_check_hour', 21))
    zone = ZoneInfo(cfg.get('timezone', 'America/New_York'))
    state = _read_overlap_state()
    return jsonify({'hours': OVERLAP_LOOKAHEAD_HOURS, 'overlaps': _booking_overlaps(),
                    'enabled': enabled, 'hour': hour, 'last_check': state.get('last_check'),
                    'next_check': _overlap_next_check_text(datetime.now(zone), state.get('date', ''), hour, enabled)})


def _peak_concurrency(windows):
    """The most of these (start, stop) windows that are open at the same moment."""
    return max((sum(1 for a, b in windows if a <= start < b) for start, _stop in windows), default=0)


def _fix_overlaps(apply_it, hours=OVERLAP_LOOKAHEAD_HOURS):
    """Scan the future bookings for ones that overlap on a connection and keep the best, not recorded the rest.

    Within each overlapping run a booking that is already recording, or starts within ten minutes, is never touched.
    The others are kept in priority order (a film before an episode, one you booked by hand before an automatic one,
    then the earlier one) for as long as the connection has room; the rest are marked failed with the reason, so the
    Wanted and series passes look for another airing and Recording Health offers a re-record.  Nothing changes unless
    ``apply_it``.  Returns ``{'applied', 'dropped': [...], 'kept': n}``.
    """
    now = time.time()
    lead = now + AUTO_WANTED_REPLACE_MIN_LEAD_SECONDS
    dropped, kept_total = [], 0
    for cluster in _booking_overlaps(hours, now):
        allowed = int(cluster['capacity'])
        everyone = cluster['bookings']
        fixed = [b for b in everyone if b['status'] not in ('queued', 'scheduled') or float(b['start_ts']) <= lead]
        free = [b for b in everyone if b not in fixed]
        free.sort(key=lambda b: (0 if b.get('film') else 1, 0 if b.get('origin') == 'manual' else 1, float(b['start_ts'])))
        kept = list(fixed)
        for booking in free:
            windows = [(float(k['start_ts']), float(k['stop_ts'])) for k in kept] + [(float(booking['start_ts']), float(booking['stop_ts']))]
            if _peak_concurrency(windows) > allowed:
                holder = next((k for k in kept if float(k['start_ts']) < float(booking['stop_ts'])
                               and float(k['stop_ts']) > float(booking['start_ts'])), kept[0] if kept else None)
                dropped.append({'id': booking['id'], 'title': booking['title'], 'channel': booking['channel'],
                                'start_ts': booking['start_ts'], 'provider': cluster['provider'],
                                'film': bool(booking.get('film')),
                                'when': _local_dt(float(booking['start_ts'])).strftime('%a %-I:%M %p'),
                                'because': holder['title'] if holder else ''})
            else:
                kept.append(booking)
        kept_total += len(kept)
    if apply_it and dropped:
        conn = sqlite3.connect(_guide_db_path(), timeout=10)
        conn.execute('PRAGMA busy_timeout=10000')
        for item in dropped:
            reason = (f'Not recorded: it overlapped "{item["because"]}" on the only {item["provider"]} connection'
                      if item['because'] else 'Not recorded: it overlapped another booking on the only streaming connection')
            item['reason'] = reason
            conn.execute("UPDATE recordings SET status='failed', failure_reason=? WHERE rec_id=? "
                         "AND status IN ('queued','scheduled')", (reason, item['id']))
        conn.commit()
        conn.close()
        with _rec_lock:
            for item in dropped:
                rec = _recs.get(item['id'])
                if rec:
                    rec.update({'status': 'failed', 'failure_reason': item['reason']})
        for item in dropped:                 # look for another airing now, rather than at the next Wanted pass
            _rebook_after_overlap(item)
    return {'applied': bool(apply_it), 'dropped': dropped, 'kept': kept_total}


def _rebook_after_overlap(item, why='an overlap'):
    """Best effort: queue the best future airing of a FILM that had to be dropped.  Never raises.

    An episode is left to the series and Wanted passes, which know which episode it was; this looks a film up by
    title.  The airing it offers has already been checked against the connections, so it cannot overlap again.
    """
    if not item.get('film'):
        return
    try:
        candidate, detail = _best_incomplete_rerecord(item['title'], 0)
        if candidate:
            _queue_best_retry(item['title'], candidate, f'auto-retry after {why}')
            item['rebooked'] = True
            print(f'[overlap-fix] queued another airing of {item["title"]!r}')
        elif detail.get('already_queued'):
            item['rebooked'] = True
        else:
            _watch_abandoned_transfer(item['title'], source='overlap_auto_retry', skip_series=True)
            item['on_wanted'] = True
    except Exception as exc:
        print(f'[overlap-fix] could not look for another airing of {item.get("title")!r}: {exc}')


@app.route('/epg-web/api/recording-overlaps/fix', methods=['POST'])
def api_fix_overlaps():
    """Scan the next day and a half for overlapping bookings: ``{}`` reports what would be dropped, ``{"apply": true}``
    first gives the films-first placement a go (moving bookings to the other connection) and then drops what is left."""
    apply_it = (request.json or {}).get('apply') is True
    moved = 0
    if apply_it:
        try:
            moved = len(_rebalance_slots(True).get('moves') or [])
        except Exception as exc:
            print(f'[overlap-fix] could not rebalance: {exc}')
    result = _fix_overlaps(apply_it)
    result['moved'] = moved
    return jsonify(result)


OVERLAP_STATE_FILE = 'overlap_check.json'


def _read_overlap_state():
    """The nightly check's memory: the day it last ran and what it found.  Kept in a file so a deploy does not forget it."""
    try:
        with open(os.path.join(BASE_DIR, OVERLAP_STATE_FILE), encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_overlap_state(day, last_check):
    try:
        with open(os.path.join(BASE_DIR, OVERLAP_STATE_FILE), 'w', encoding='utf-8') as handle:
            json.dump({'date': day, 'last_check': last_check}, handle)
    except OSError as exc:
        print(f'[overlap-check] could not save its result: {exc}')


def _overlap_next_check_text(now, last_date, hour=21, enabled=True, window_hours=3):
    """When the nightly check runs next, in words: 'off', 'due now', 'tonight 9:00 PM', 'tomorrow 9:00 PM'."""
    if not enabled:
        return 'off'
    clock = datetime(2000, 1, 1, hour).strftime('%-I:%M %p')
    ran_today = last_date == now.date().isoformat()
    if not ran_today and hour <= now.hour < hour + window_hours:
        return 'due now'
    if not ran_today and now.hour < hour:
        return f'tonight {clock}'
    return f'tomorrow {clock}'


def _overlap_check_due(now, last_date, hour=21, enabled=True, window_hours=3):
    """True once per local day, in the window that opens at ``hour`` (a restart in the window catches a missed run)."""
    if not enabled or last_date == now.date().isoformat():
        return False
    return hour <= now.hour < hour + window_hours


def _run_overlap_check():
    """Give the films-first placement one more go, then report what still overlaps.  Returns the overlaps.

    What it found is saved (``overlap_check.json``) for the Planner to show.
    """
    moved = 0
    try:
        result = _rebalance_slots(True)
        moved = len(result.get('moves') or [])
        if moved:
            print(f'[overlap-check] moved {moved} booking(s) to the other connection')
    except Exception as exc:
        print(f'[overlap-check] could not rebalance: {exc}')
    dropped = []
    try:
        dropped = _fix_overlaps(True)['dropped']
        for item in dropped:
            print(f"[overlap-check] not recording {item['title']!r} ({item['when']}, {item['provider']}): {item.get('reason', '')}")
    except Exception as exc:
        print(f'[overlap-check] could not fix overlaps: {exc}')
    overlaps = _booking_overlaps()
    if not overlaps:
        print('[overlap-check] no bookings overlap in the next %d days' % OVERLAP_LOOKAHEAD_DAYS)
    for item in overlaps:
        names = '; '.join('"%s"' % b['title'] for b in item['bookings'])
        print(f"[overlap-check] {item['provider']} (allows {item['capacity']}) at {item['when']}: {names}")
    now = time.time()
    _write_overlap_state(_overlap_state_day(now), {
        'ran_at': now, 'when': _local_dt(now).strftime('%a %-I:%M %p'), 'moved': moved, 'overlap_count': len(overlaps),
        'dropped': [{'title': d['title'], 'when': d['when']} for d in dropped],
        'overlaps': [{'provider': i['provider'], 'when': i['when'], 'titles': [b['title'] for b in i['bookings']]}
                     for i in overlaps]})
    return overlaps


def _overlap_state_day(now_ts):
    return _local_dt(now_ts).date().isoformat()


def _overlap_check_loop():
    while True:
        try:
            cfg = load_config()
            now = datetime.now(ZoneInfo(cfg.get('timezone', 'America/New_York')))
            if _overlap_check_due(now, _read_overlap_state().get('date', ''), int(cfg.get('overlap_check_hour', 21)),
                                  bool(cfg.get('overlap_check', True))):
                try:
                    _run_overlap_check()
                except Exception as exc:
                    print(f'[overlap-check] failed: {exc}')
                    _write_overlap_state(now.date().isoformat(), {'error': str(exc)[:120], 'when': now.strftime('%a %-I:%M %p'),
                                                                  'moved': 0, 'overlap_count': 0, 'overlaps': []})
        except Exception as exc:
            print(f'[overlap-check] error: {exc}')
        time.sleep(60)


def _daily_guide_loop():
    while True:
        try:
            cfg = load_config()
            now = datetime.now(ZoneInfo(cfg.get('timezone', 'America/New_York')))
            busy = _startup_status['loading'] or _startup_status['background_loading']
            if not busy and _daily_refresh_due(
                    now, _read_daily_refresh_marker(),
                    int(cfg.get('daily_guide_refresh_hour', 3)),
                    bool(cfg.get('daily_guide_refresh', True))):
                _write_daily_refresh_marker(now.date().isoformat())
                print('[daily-guide] starting the daily guide refresh')
                _run_daily_guide_refresh()
        except Exception as exc:
            print(f'[daily-guide] scheduler error: {exc}')
        time.sleep(60)

# Bind the web server immediately, then prepare the large guide in the
# background.  The browser displays a clear preparation message meanwhile.
_startup_status['loading'] = True
threading.Thread(target=_startup_load, daemon=True).start()

# ── Main ──────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    import webbrowser
    _load_pending_recs()
    threading.Thread(target=_daily_guide_loop, name='epg-daily-guide', daemon=True).start()
    threading.Thread(target=_auto_record_wanted_loop, name='epg-auto-wanted-loop', daemon=True).start()
    threading.Thread(target=_overlap_check_loop, name='epg-overlap-check', daemon=True).start()
    print(f'\n  EPG Manager Web {VERSION}')
    print(  '  ──────────────────────')
    print(  '  Open: http://localhost:5001/epg-web\n')
    app.run(host='0.0.0.0', port=5001, debug=False, threaded=True)
