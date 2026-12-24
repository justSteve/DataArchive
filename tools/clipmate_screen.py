#!/usr/bin/env python3
"""ClipMate reader, Phase 5a: flag clips that look like passwords, keys or tokens. [da-u5m]

Runs on the local store (data/clipmate/clipmate.db); reads nothing else and sends
nothing anywhere. Writes table screen(guid, rules): one row per flagged clip with the
names of the rules it hit, never the matched text.

Scope (Steve, 2026-12-24): clips dated before 2019 are old enough not to worry about,
so only clips with timestamp >= --since (default 2019-01-01) are screened. A clip with no
TEXT format (a screenshot) cannot be screened here; those are counted.

    python3 tools/clipmate_screen.py [--store data/clipmate] [--since 2019-01-01] [--json-output]

Rules, strongest first:
  collection     the clip sits in a collection named Creds or Safe
  creator        copied out of a password manager
  private-key    a PEM/OpenSSH/PuTTY private key block
  token          a credential with a known shape (API keys, PATs, JWTs, SAS, AWS, Slack ...)
  conn-string    a connection string or URL carrying a password
  assignment     password/secret/token/api key followed by a value
  card-or-ssn    a card number that passes the Luhn check, or an SSN
  lone-token     the whole clip is one word that looks generated (weak: also catches ids)
"""
import argparse
import collections
import json
import os
import re
import sqlite3
import sys

MANAGERS = re.compile(r'keepass|bitwarden|1password|lastpass|dashlane|roboform|passwordsafe|keeper', re.I)
RULES = [
    ('private-key', re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY|PuTTY-User-Key-File|BEGIN PGP PRIVATE')),
    ('token', re.compile(
        r'\bsk-ant-[\w-]{20,}|\bsk-[A-Za-z0-9_-]{32,}|\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_\w{30,}'
        r'|\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[\w-]{10,}|\bAIza[\w-]{35}\b|\bSG\.[\w-]{16,}\.[\w-]{16,}'
        r'|\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}|\bAccountKey=[A-Za-z0-9+/=]{40,}'
        r'|[?&]sig=[A-Za-z0-9%+/=]{30,}|SharedAccessKey=[A-Za-z0-9+/=]{20,}'
        r'|\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{20,}|\bglpat-[\w-]{20,}|\bnpm_[A-Za-z0-9]{36}\b'
        r'|\bBearer\s+[A-Za-z0-9._~+/-]{25,}|\bAPCA-|\bhf_[A-Za-z0-9]{30,}')),
    ('conn-string', re.compile(
        r'(?:password|pwd)\s*=\s*[^;\s"\']{3,}\s*(?:;|$|")|[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s:@]{3,}@', re.I | re.M)),
    ('assignment', re.compile(
        r'(?:pass(?:word|wd|phrase)?|pwd|secret|api[ _-]?key|access[ _-]?key|client[ _-]?secret|auth[ _-]?token|token)'
        r'["\']?\s*[:=]\s*["\']?(?!\s*(?:null|none|true|false|""|\'\'|\*+|<|\{|\$|%|string|your))[^\s"\',;]{6,}', re.I)),
]
CARD = re.compile(r'(?<![\d.])(?:\d[ -]?){13,16}(?![\d.])')
SSN = re.compile(r'(?<![\d-])\d{3}-\d{2}-\d{4}(?![\d-])')
GUID = re.compile(r'^\{?[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\}?$')
MAX_SCAN = 2_000_000    # bytes of one clip looked at; a longer clip is cut and noted


def luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def lone_token(text: str) -> bool:
    t = text.strip()
    if not 10 <= len(t) <= 80 or re.search(r'\s', t) or GUID.match(t):
        return False
    if re.match(r'^(?:[a-z]+://|\\\\|[A-Za-z]:\\|/|www\.)', t) or re.fullmatch(r'[\w.+-]+@[\w.-]+', t):
        return False
    if re.fullmatch(r'[0-9a-fA-F]+', t) or re.fullmatch(r'[\d.,:/-]+', t):
        return False            # hashes, numbers, dates, versions
    classes = sum(bool(re.search(p, t)) for p in (r'[a-z]', r'[A-Z]', r'\d', r'[^\w]'))
    if classes < 3:
        return False
    return not re.fullmatch(r'[A-Za-z]+(?:[._-][A-Za-z0-9]+)+', t)   # file.names, dotted.identifiers


def screen(text: str) -> list[str]:
    hits = [name for name, rx in RULES if rx.search(text)]
    if SSN.search(text) or any(luhn(re.sub(r'\D', '', m.group())) and not re.fullmatch(r'0+', re.sub(r'\D', '', m.group()))
                               for m in CARD.finditer(text) if len(re.sub(r'\D', '', m.group())) in (13, 15, 16)):
        hits.append('card-or-ssn')
    if lone_token(text):
        hits.append('lone-token')
    return hits


def main() -> int:
    ap = argparse.ArgumentParser(description='Flag ClipMate clips that look like secrets (local only)')
    ap.add_argument('--store', default='data/clipmate')
    ap.add_argument('--since', default='2019-01-01')
    ap.add_argument('--json-output', action='store_true')
    args = ap.parse_args()
    path = os.path.join(args.store, 'clipmate.db')
    if not os.path.exists(path):
        print(f'ERROR: no store at {path}; run tools/clipmate_merge.py', file=sys.stderr)
        return 2
    db = sqlite3.connect(path)
    db.execute('DROP TABLE IF EXISTS screen')
    db.execute('CREATE TABLE screen (guid TEXT PRIMARY KEY, rules TEXT)')
    by_rule = collections.Counter()
    by_year = collections.Counter()
    screened = no_text = cut = flagged = 0
    rows = db.execute("SELECT guid, timestamp, collection, creator, title, text FROM clips WHERE timestamp >= ?",
                      (args.since,)).fetchall()
    for guid, ts, coll, creator, title, text in rows:
        hits = []
        if (coll or '').lower() in ('creds', 'safe'):
            hits.append('collection')
        if creator and MANAGERS.search(creator):
            hits.append('creator')
        if text is None:
            no_text += 1
        else:
            screened += 1
            if len(text) > MAX_SCAN:
                text, cut = text[:MAX_SCAN], cut + 1
            hits += screen(text)
        if hits:
            flagged += 1
            by_year[ts[:4]] += 1
            for h in hits:
                by_rule[h] += 1
            db.execute('INSERT INTO screen VALUES (?, ?)', (guid, ','.join(hits)))
    db.execute("INSERT OR REPLACE INTO meta VALUES ('screened_since', ?)", (args.since,))
    db.commit()
    strong = db.execute("SELECT count(*) FROM screen WHERE rules != 'lone-token'").fetchone()[0]
    out = {'since': args.since, 'clips_in_scope': len(rows), 'screened_text': screened,
           'no_text_format': no_text, 'cut_at_2MB': cut, 'flagged': flagged,
           'flagged_other_than_lone_token_only': strong, 'by_rule': dict(by_rule.most_common()),
           'by_year': dict(sorted(by_year.items())),
           'clips_before_since_not_screened': db.execute(
               "SELECT count(*) FROM clips WHERE timestamp < ? OR timestamp IS NULL", (args.since,)).fetchone()[0]}
    db.close()
    print(json.dumps(out) if args.json_output else json.dumps(out, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
