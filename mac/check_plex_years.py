#!/usr/bin/env python3
"""Read-only: list Plex films whose folder year disagrees with the guide.

Run ON THE QNAP (it has to read the guide database there):
  /share/CACHEDEV1_DATA/.qpkg/Python3/opt/python3/bin/python3.12 /share/CACHEDEV1_DATA/EPG-Manager/check_plex_years.py

It changes nothing.  Plex's film list comes from the dashboard on this machine
(/epg-web/api/plex/titles); the guide's years from guide.db opened read-only.
A film is listed when the guide knows the title with a year but none of those
years is within 1 of the folder's year.  Remakes share titles (Crash 1996 and
2004), so a listed film is something to LOOK AT, not proof of a wrong year.
"""
import json
import sqlite3
import sys
import urllib.request

GUIDE_DB = sys.argv[1] if len(sys.argv) > 1 else '/share/EPG/guide.db'
API = sys.argv[2] if len(sys.argv) > 2 else 'http://127.0.0.1:5001/epg-web/api/plex/titles'


def main():
    with urllib.request.urlopen(API, timeout=60) as resp:
        movies = json.load(resp).get('movies', [])
    conn = sqlite3.connect('file:%s?mode=ro' % GUIDE_DB, uri=True, timeout=30)
    years = {}
    for title, year in conn.execute(
            "SELECT lower(title), year FROM guide WHERE year IS NOT NULL AND year != '' GROUP BY lower(title), year"):
        try:
            years.setdefault(title, set()).add(int(str(year)[:4]))
        except ValueError:
            pass
    conn.close()
    odd = []
    for m in movies:
        title, year = m.get('title', ''), m.get('year', '')
        guide_years = years.get(title.lower())
        if not year or not guide_years:
            continue
        if not any(abs(int(year) - g) <= 1 for g in guide_years):
            odd.append((title, year, sorted(guide_years)))
    print('%d Plex films checked; the guide knows %d of them with a year; %d to look at'
          % (len(movies), sum(1 for m in movies if years.get(m.get('title', '').lower())), len(odd)))
    for title, year, guide_years in sorted(odd):
        print('%s | Plex folder %s | guide says %s' % (title, year, ', '.join(map(str, guide_years))))


if __name__ == '__main__':
    main()
