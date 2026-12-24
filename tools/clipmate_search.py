#!/usr/bin/env python3
"""ClipMate reader, Phase 5b: search the merged clip store. [da-u5m]

    python3 tools/clipmate_search.py "azure b2c"                 # words, all must match
    python3 tools/clipmate_search.py '"connection string" OR dsn' --year 2017 --limit 40
    python3 tools/clipmate_search.py --build                     # (re)build the index only
    python3 tools/clipmate_search.py --guid '{...}'              # one clip in full

Full-text index (SQLite FTS5) over title, text, source URL and creator, built on first
use and after every merge. A clip flagged by tools/clipmate_screen.py is listed with its
title and text withheld unless --show-flagged is given. Local only.
"""
import argparse
import json
import os
import sqlite3
import sys


def build(db: sqlite3.Connection) -> int:
    db.execute('DROP TABLE IF EXISTS clips_fts')
    db.execute("CREATE VIRTUAL TABLE clips_fts USING fts5(guid UNINDEXED, title, text, sourceurl, creator, "
               "tokenize='unicode61 remove_diacritics 2')")
    db.execute("INSERT INTO clips_fts SELECT guid, title, text, sourceurl, creator FROM clips")
    built = db.execute("SELECT value FROM meta WHERE key='built'").fetchone()
    db.execute("INSERT OR REPLACE INTO meta VALUES ('fts_for_build', ?)", (built[0] if built else '',))
    db.commit()
    return db.execute('SELECT count(*) FROM clips_fts').fetchone()[0]


def index_is_current(db: sqlite3.Connection) -> bool:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='clips_fts'").fetchone():
        return False
    meta = dict(db.execute("SELECT key, value FROM meta WHERE key IN ('built', 'fts_for_build')"))
    return meta.get('built') == meta.get('fts_for_build')


def main() -> int:
    ap = argparse.ArgumentParser(description='Search the merged ClipMate store')
    ap.add_argument('query', nargs='?')
    ap.add_argument('--store', default='data/clipmate')
    ap.add_argument('--year', help='only clips whose timestamp starts with this, e.g. 2017 or 2017-06')
    ap.add_argument('--limit', type=int, default=20)
    ap.add_argument('--guid', help='print one clip in full')
    ap.add_argument('--build', action='store_true', help='rebuild the index')
    ap.add_argument('--show-flagged', action='store_true', help='show clips the secrets screen flagged')
    ap.add_argument('--json-output', action='store_true')
    args = ap.parse_args()
    path = os.path.join(args.store, 'clipmate.db')
    if not os.path.exists(path):
        print(f'ERROR: no store at {path}', file=sys.stderr)
        return 2
    db = sqlite3.connect(path)
    has_screen = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='screen'").fetchone())
    flag_join = 'LEFT JOIN screen s ON s.guid = c.guid' if has_screen else ''
    flag_col = 's.rules' if has_screen else 'NULL'
    if args.build or not index_is_current(db):
        n = build(db)
        if not args.json_output:
            print(f'index built over {n:,} clips', file=sys.stderr)
    if args.guid:
        row = db.execute(f"SELECT c.timestamp, c.lastmodified, c.collection, c.creator, c.sourceurl, c.title, "
                         f"c.text, c.kept_from, c.backups, c.in_trash, {flag_col} FROM clips c {flag_join} "
                         f"WHERE c.guid = ?", (args.guid,)).fetchone()
        if not row:
            print('no such clip', file=sys.stderr)
            return 1
        keys = ('timestamp', 'lastmodified', 'collection', 'creator', 'sourceurl', 'title', 'text',
                'kept_from', 'backups', 'in_trash', 'flagged')
        clip = dict(zip(keys, row))
        if clip['flagged'] and not args.show_flagged:
            clip['title'] = clip['text'] = '[withheld: flagged ' + clip['flagged'] + ']'
        clip['formats'] = [dict(zip(('name', 'kind', 'size', 'sha256'), f)) for f in db.execute(
            "SELECT name, kind, size, sha256 FROM formats WHERE guid = ?", (args.guid,))]
        print(json.dumps(clip, indent=None if args.json_output else 2))
        return 0
    if not args.query:
        return 0
    where, params = ['clips_fts MATCH ?'], [args.query]
    if args.year:
        where.append('c.timestamp LIKE ?')
        params.append(args.year + '%')
    try:
        rows = db.execute(
            f"SELECT c.guid, c.timestamp, c.collection, c.creator, c.title, "
            f"snippet(clips_fts, 2, '[', ']', ' … ', 14), c.in_trash, {flag_col} "
            f"FROM clips_fts JOIN clips c ON c.guid = clips_fts.guid {flag_join} "
            f"WHERE {' AND '.join(where)} ORDER BY rank LIMIT ?", params + [args.limit]).fetchall()
    except sqlite3.OperationalError as e:
        print(f'ERROR: bad query ({e}); quote phrases, use AND/OR/NOT', file=sys.stderr)
        return 2
    out = []
    for guid, ts, coll, creator, title, snip, trash, flagged in rows:
        if flagged and not args.show_flagged:
            title, snip = f'[withheld: flagged {flagged}]', ''
        out.append({'guid': guid, 'timestamp': ts, 'collection': coll, 'creator': creator,
                    'title': title, 'snippet': snip, 'in_trash': bool(trash), 'flagged': flagged})
    if args.json_output:
        print(json.dumps(out))
    else:
        for r in out:
            print(f"{(r['timestamp'] or '')[:16]}  {r['creator'] or '':<14.14} {r['guid']}\n"
                  f"    {(r['title'] or '')[:100]}\n    {' '.join((r['snippet'] or '').split())[:160]}")
        print(f'{len(out)} shown', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
