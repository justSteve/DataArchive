#!/usr/bin/env python3
"""Move map for reorganizing Z:\\Harvest from drive-label folders into content folders [da-plp].

Reads the location ledger (data/harvest-ledger.db, one row per file under Z:\\Harvest) and
the rules in Harvester/configs/reorg-rules.json, and writes a move map: for every file,
where it is and where it would go. Nothing on Z is read or changed; this is the dry run
that Steve reviews before any rename.

Rules classify by FOLDER, in order, first match wins:

    {"from": "NASR\\OldNAS\\Public\\Shared Pictures", "to": "Photos\\NAS Shared Pictures"}
    {"from": "*\\Users\\*\\Pictures\\Camera Roll",    "to": "Photos\\Phones\\Camera Roll ({label})"}

  from   a folder under Z:\\Harvest. '*' stands for one whole folder name (or part of one,
         'steve*'); '**' for any number of folders. Case is ignored. A file matches when
         its folder is that folder or anything beneath it.
  to     the destination folder under Z:\\Harvest. The rest of the file's path (below the
         matched folder) is kept beneath it. {label} is the source drive label; {1}, {2}
         are what the first, second '*' or '**' stood for. Folders that a '*' or '**'
         stood for are not kept unless "to" names them: {"from": "**", "files": ["*.ost"],
         "to": "Mail\\{label}"} puts every .ost flat in Mail\\<LABEL>.
  files  optional list of file-name patterns ('*.ost'); the rule then claims only those.
  stay   true: the files keep their place (already final, e.g. ClipMate).
  out    instead of "to", for files that get no place in the new tree; "why" is required
         and is the heading they are listed under:
           "drop"    not kept (program files, caches, Docker).
           "unpack"  a container (disk image, backup set, archive): its contents are
                     harvested first, then the container itself is not kept.
           "review"  Steve looks at it; it stays where it is until he rules.

Verdicts (Harvester/configs/reorg-verdicts.jsonl, written by tools/reorg_inspect.py) settle
single files that a folder rule cannot: {"path", "out": keep|drop|unpack|review, "why"}.
A verdict other than keep overrides whatever rule claimed the file.
Rulings (Harvester/configs/reorg-rulings.jsonl, same format, written by hand from what Steve
decides on files listed for review) override verdicts; the inspector never rewrites them.

A file no rule claims goes to _Unsorted\\<its current path>, so nothing is forced into a
wrong home and the label folders still empty out.

Two files headed for the same destination path:
  same content (hash and size)  the first keeps the place; the others go to
                                _Duplicates\\<current path>. Nothing is deleted: folding
                                duplicates is a later step that needs Steve's approval.
  different content             the later one gets ' (LABEL)' before its extension
                                (' (LABEL 2)' if that is taken too).
"First" is rule order, then path order, so a rerun gives the same map.

    python3 python/reorg_plan.py [--rules Harvester/configs/reorg-rules.json]
        [--ledger data/harvest-ledger.db] [--out <move-map.jsonl>] [--report <summary.md>]
        [--unclaimed 40] [--json-output]

The map is one JSON object per line: {"from", "to", "action", "rule", "label", "size", "hash"}
with action one of stay | move | move-renamed | duplicate | unsorted | drop | unpack | review
("to" is null for the last three, and "why" says what they are).

Nothing is deleted by this map or by a drop: removing files from Z is a later step that
needs Steve's approval of the map.
"""
import argparse
import collections
import datetime
import json
import os
import re
import sqlite3
import sys

HARVESTER = os.environ.get('DA_HARVEST_DATA', '/mnt/c/Tools/DataArchive/Harvester')
ROOT_PREFIX = 'Z:\\Harvest\\'
MAX_PATH = 259          # longest path classic Windows programs open
UNSORTED = '_Unsorted'
DUPLICATES = '_Duplicates'
OUTS = ('drop', 'unpack', 'review')


class RuleError(ValueError):
    pass


def _component_regex(comp):
    """One folder-name pattern -> regex for that component; True if it captures."""
    if comp == '**':
        return r'(.+)', True          # one or more folders
    if comp == '*':
        return r'([^\\]+)', True
    if '*' in comp:
        return ''.join(r'[^\\]*' if ch == '*' else re.escape(ch) for ch in comp), False
    return re.escape(comp), False


def compile_rule(rule, index):
    frm = (rule.get('from') or '').strip('\\')
    if not frm:
        raise RuleError(f'rule {index}: "from" is empty')
    out = rule.get('out')
    if out is not None:
        if out not in OUTS:
            raise RuleError(f'rule {index} ({frm}): "out" is one of {", ".join(OUTS)}')
        if rule.get('to') or rule.get('stay'):
            raise RuleError(f'rule {index} ({frm}): "out" goes without "to" or "stay"')
        if not (rule.get('why') or '').strip():
            raise RuleError(f'rule {index} ({frm}): "out" needs a "why"')
    elif not rule.get('stay') and not rule.get('to'):
        raise RuleError(f'rule {index} ({frm}): needs "to", "stay" or "out"')
    parts, ncap = [], 0
    for comp in frm.split('\\'):
        rx, cap = _component_regex(comp)
        ncap += cap
        parts.append(rx)
    # the folder itself, then either the end of the folder path or a deeper folder
    regex = re.compile('^' + r'\\'.join(parts) + r'(?:\\(?P<rest>.*))?$', re.IGNORECASE)
    to = (rule.get('to') or '').strip('\\')
    for m in re.finditer(r'\{(\w+)\}', to):
        key = m.group(1)
        if key != 'label' and not (key.isdigit() and 1 <= int(key) <= ncap):
            raise RuleError(f'rule {index} ({frm}): {{{key}}} in "to" has nothing to stand for')
    files = [re.compile('^' + ''.join('.*' if ch == '*' else re.escape(ch) for ch in pat) + '$',
                        re.IGNORECASE) for pat in rule.get('files', [])]
    return {'index': index, 'from': frm, 'to': to, 'regex': regex, 'files': files,
            'stay': bool(rule.get('stay')), 'out': out, 'why': rule.get('why', '')}


def load_rules(path):
    with open(path, encoding='utf-8') as fh:
        doc = json.load(fh)
    return [compile_rule(r, i) for i, r in enumerate(doc['rules'], 1)]


def classify(rel_path, label, rules):
    """-> (rule or None, destination rel_path). rel_path is the path under Z:\\Harvest."""
    folder, _, name = rel_path.rpartition('\\')
    for rule in rules:
        m = rule['regex'].match(folder)
        if not m:
            continue
        if rule['files'] and not any(f.match(name) for f in rule['files']):
            continue
        if rule['stay'] or rule['out']:
            return rule, rel_path
        to = rule['to'].replace('{label}', label or '')
        for i, cap in enumerate(m.groups()[:-1] if 'rest' in m.groupdict() else m.groups(), 1):
            to = to.replace('{%d}' % i, cap or '')
        rest = m.group('rest')
        return rule, '\\'.join(p for p in (to, rest, name) if p)
    return None, UNSORTED + '\\' + rel_path


def _with_suffix(path, suffix):
    folder, _, name = path.rpartition('\\')
    stem, ext = os.path.splitext(name)
    return (folder + '\\' if folder else '') + f'{stem} ({suffix}){ext}'


def load_verdicts(path):
    """-> {rel_path lower: (out, why)} from a verdicts file; {} when there is none."""
    verdicts = {}
    if not path or not os.path.exists(path):
        return verdicts
    with open(path, encoding='utf-8') as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            v = json.loads(line)
            if v.get('out') not in OUTS + ('keep',) or not v.get('path') or not v.get('why'):
                raise RuleError(f'{path} line {n}: needs "path", "out" (keep|drop|unpack|review) and "why"')
            verdicts[v['path'].lower()] = (v['out'], v['why'])
    return verdicts


def build_map(rows, rules, verdicts=None):
    """rows: iterable of (rel_path, label, size, hash). -> list of move-map records."""
    verdicts = verdicts or {}
    staged = []
    for rel_path, label, size, hsh in rows:
        rule, dest = classify(rel_path, label, rules)
        staged.append((rule['index'] if rule else 10 ** 9, rel_path.lower(), rel_path, label,
                       size, hsh, rule, dest))
    staged.sort(key=lambda s: (s[0], s[1]))

    taken = {}      # destination (lower) -> (hash, size) of the file that holds it
    out = []
    for _, _, rel_path, label, size, hsh, rule, dest in staged:
        out_as, why = (rule['out'], rule['why']) if rule and rule['out'] else (None, None)
        v = verdicts.get(rel_path.lower())
        if v and v[0] != 'keep' and not (rule and rule['stay']):
            out_as, why = v
        if out_as:
            out.append({'from': rel_path, 'to': None, 'action': out_as, 'why': why,
                        'rule': rule['index'] if rule else None, 'label': label,
                        'size': size, 'hash': hsh})
            continue
        if rule and rule['stay']:
            action = 'stay'
        elif rule is None:
            action = 'unsorted'
        else:
            action = 'move'
            holder = taken.get(dest.lower())
            if holder is not None:
                if hsh and holder == (hsh.lower(), size):
                    action, dest = 'duplicate', DUPLICATES + '\\' + rel_path
                else:
                    action, n = 'move-renamed', 1
                    base = dest
                    while True:
                        dest = _with_suffix(base, label if n == 1 else f'{label} {n}')
                        if dest.lower() not in taken:
                            break
                        n += 1
        taken[dest.lower()] = ((hsh or '').lower(), size)
        out.append({'from': rel_path, 'to': dest, 'action': action,
                    'rule': rule['index'] if rule else None, 'label': label,
                    'size': size, 'hash': hsh})
    return out


def _gb(n):
    return f'{n / 1e9:,.1f} GB'


def summarize(records, rules, unclaimed_top=40):
    by_action = collections.Counter()
    bytes_action = collections.Counter()
    by_top = collections.defaultdict(lambda: [0, 0])
    by_second = collections.defaultdict(lambda: [0, 0])
    by_rule = collections.defaultdict(lambda: [0, 0])
    unclaimed = collections.defaultdict(lambda: [0, 0])
    by_why = collections.defaultdict(lambda: [0, 0, []])
    too_long = []
    for r in records:
        by_action[r['action']] += 1
        bytes_action[r['action']] += r['size']
        if r['rule'] is not None:
            x = by_rule[r['rule']]
            x[0] += 1
            x[1] += r['size']
        if r['to'] is None:
            g = by_why[(r['action'], r['why'])]
            g[0] += 1
            g[1] += r['size']
            g[2].append((r['size'], r['from']))
            continue
        parts = r['to'].split('\\')
        t = by_top[parts[0]]
        t[0] += 1
        t[1] += r['size']
        if len(parts) > 2:
            s = by_second['\\'.join(parts[:2])]
            s[0] += 1
            s[1] += r['size']
        if r['rule'] is None:
            src = r['from'].split('\\')[:-1]
            for depth in range(1, min(len(src), 6) + 1):
                u = unclaimed['\\'.join(src[:depth])]
                u[0] += 1
                u[1] += r['size']
        if len(ROOT_PREFIX) + len(r['to']) > MAX_PATH:
            too_long.append(r)
    # unclaimed: walk down from each label, opening a folder while it is big and one
    # level of detail says more than its name does
    children = collections.defaultdict(list)
    for folder in unclaimed:
        children[folder.rpartition('\\')[0]].append(folder)
    leaves = []

    def walk(folder):
        n, size = unclaimed[folder]
        kids = [k for k in children.get(folder, []) if unclaimed[k][1] >= 0.2e9]
        if size >= 1.5e9 and kids:
            shown = 0
            for k in kids:
                walk(k)
                shown += unclaimed[k][1]
            if size - shown >= 0.2e9:
                leaves.append((size - shown, n - sum(unclaimed[k][0] for k in kids), folder + '\\(the rest)'))
        else:
            leaves.append((size, n, folder))

    for top in children.get('', []):
        walk(top)
    leaves.sort(reverse=True)
    return {
        'files': len(records),
        'bytes': sum(r['size'] for r in records),
        'by_action': {a: {'files': by_action[a], 'bytes': bytes_action[a]} for a in by_action},
        'by_top': {k: {'files': v[0], 'bytes': v[1]} for k, v in by_top.items()},
        'by_second': {k: {'files': v[0], 'bytes': v[1]} for k, v in by_second.items()},
        'by_rule': {k: {'files': v[0], 'bytes': v[1]} for k, v in by_rule.items()},
        'rules_unused': [r['index'] for r in rules if r['index'] not in by_rule],
        'unclaimed_folders': [{'folder': f, 'files': n, 'bytes': s} for s, n, f in leaves[:unclaimed_top]],
        'not_kept': [{'action': a, 'why': w, 'files': v[0], 'bytes': v[1],
                      'largest': [f for _, f in sorted(v[2], reverse=True)[:8]],
                      'paths': sorted(f for _, f in v[2]) if a == 'review' else None}
                     for (a, w), v in sorted(by_why.items(), key=lambda kv: (OUTS.index(kv[0][0]), -kv[1][1]))],
        'too_long': len(too_long),
        'too_long_examples': [r['to'] for r in too_long[:5]],
    }


def render_report(summary, rules, rules_path, when):
    L = []
    L.append(f'# Z:\\Harvest reorganization: move map {when}')
    L.append('')
    L.append(f'Dry run. Nothing on Z was read or changed. Rules: `{rules_path}` ({len(rules)} rules).')
    L.append('')
    L.append(f"{summary['files']:,} files, {_gb(summary['bytes'])}.")
    L.append('')
    L.append('| What happens | Files | Size |')
    L.append('|---|---:|---:|')
    names = {'move': 'Moved to a content folder', 'move-renamed': 'Moved, renamed (name taken by a different file)',
             'duplicate': 'Set aside in _Duplicates (same content already at that place)',
             'unsorted': 'No rule: to _Unsorted', 'stay': 'Stays where it is',
             'unpack': 'Container: contents to be harvested, container not kept',
             'drop': 'Not kept', 'review': 'For Steve to look at'}
    for a in ('move', 'move-renamed', 'duplicate', 'unsorted', 'stay', 'unpack', 'drop', 'review'):
        v = summary['by_action'].get(a)
        if v:
            L.append(f"| {names[a]} | {v['files']:,} | {_gb(v['bytes'])} |")
    L.append('')
    L.append('## The new tree')
    L.append('')
    L.append('| Folder | Files | Size |')
    L.append('|---|---:|---:|')
    for top, v in sorted(summary['by_top'].items(), key=lambda kv: -kv[1]['bytes']):
        L.append(f"| **{top}** | {v['files']:,} | {_gb(v['bytes'])} |")
        subs = [(k, s) for k, s in summary['by_second'].items() if k.startswith(top + '\\')]
        for k, s in sorted(subs, key=lambda kv: -kv[1]['bytes'])[:12]:
            L.append(f"| &nbsp;&nbsp;{k} | {s['files']:,} | {_gb(s['bytes'])} |")
        if len(subs) > 12:
            L.append(f'| &nbsp;&nbsp;... and {len(subs) - 12} more folders | | |')
    heads = {'unpack': 'Containers to harvest', 'drop': 'Not kept', 'review': 'For Steve to look at'}
    for a in ('unpack', 'drop', 'review'):
        groups = [g for g in summary['not_kept'] if g['action'] == a]
        if not groups:
            continue
        L.append('')
        L.append(f'## {heads[a]}')
        L.append('')
        if a == 'review':
            for g in groups:
                L.append(f"**{g['why']}** ({g['files']:,} files, {_gb(g['bytes'])})")
                L.append('')
                for f in g['paths']:
                    L.append(f'- `{f}`')
                L.append('')
            continue
        L.append('| What | Files | Size | Largest |')
        L.append('|---|---:|---:|---|')
        for g in groups:
            big = '<br>'.join(f'`{f}`' for f in g['largest'][:4])
            L.append(f"| {g['why']} | {g['files']:,} | {_gb(g['bytes'])} | {big} |")
    L.append('')
    L.append('## Rules, in order')
    L.append('')
    L.append('| # | From | To | Files | Size |')
    L.append('|---:|---|---|---:|---:|')
    for r in rules:
        v = summary['by_rule'].get(r['index'], {'files': 0, 'bytes': 0})
        to = '(stays)' if r['stay'] else f"({r['out']})" if r['out'] else r['to']
        frm = r['from'] + (' [' + ', '.join(f.pattern for f in r['files']) + ']' if r['files'] else '')
        L.append(f"| {r['index']} | `{frm}` | `{to}` | {v['files']:,} | {_gb(v['bytes'])} |")
    if summary['rules_unused']:
        L.append('')
        L.append('Rules that claimed nothing: ' + ', '.join(str(i) for i in summary['rules_unused']) + '.')
    L.append('')
    L.append('## Largest folders no rule claims')
    L.append('')
    L.append('| Folder | Files | Size |')
    L.append('|---|---:|---:|')
    for u in summary['unclaimed_folders']:
        L.append(f"| `{u['folder']}` | {u['files']:,} | {_gb(u['bytes'])} |")
    L.append('')
    L.append(f"Destination paths longer than {MAX_PATH} characters: {summary['too_long']:,}.")
    for ex in summary['too_long_examples']:
        L.append(f'- `{ex}`')
    return '\n'.join(L) + '\n'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--rules', default='Harvester/configs/reorg-rules.json')
    ap.add_argument('--ledger', default='data/harvest-ledger.db')
    ap.add_argument('--verdicts', default='Harvester/configs/reorg-verdicts.jsonl')
    ap.add_argument('--rulings', default='Harvester/configs/reorg-rulings.jsonl')
    ap.add_argument('--out')
    ap.add_argument('--report')
    ap.add_argument('--unclaimed', type=int, default=40)
    ap.add_argument('--json-output', action='store_true')
    args = ap.parse_args()

    when = datetime.date.today().strftime('%Y%m%d')
    out = args.out or os.path.join(HARVESTER, 'reorg', f'move-map-{when}.jsonl')
    report = args.report or f'data/reports/reorg-move-map-{when}.md'

    try:
        rules = load_rules(args.rules)
    except (RuleError, KeyError, json.JSONDecodeError) as e:
        print(f'rules: {e}', file=sys.stderr)
        return 2
    con = sqlite3.connect(f'file:{args.ledger}?mode=ro', uri=True)
    rows = con.execute('select rel_path, label, size, hash from ledger').fetchall()
    con.close()

    records = build_map(rows, rules, {**load_verdicts(args.verdicts), **load_verdicts(args.rulings)})
    summary = summarize(records, rules, args.unclaimed)

    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, 'w', encoding='utf-8') as fh:
        for r in records:
            fh.write(json.dumps(r, ensure_ascii=False) + '\n')
    os.makedirs(os.path.dirname(report) or '.', exist_ok=True)
    with open(report, 'w', encoding='utf-8') as fh:
        fh.write(render_report(summary, rules, args.rules, when))

    if args.json_output:
        print(json.dumps({'map': out, 'report': report, **summary}))
    else:
        print(f"{summary['files']:,} files, {_gb(summary['bytes'])}")
        for a, v in sorted(summary['by_action'].items(), key=lambda kv: -kv[1]['bytes']):
            print(f"  {a:13} {v['files']:>8,}  {_gb(v['bytes'])}")
        print(f'map:    {out}\nreport: {report}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
