#!/usr/bin/env python3
"""Verify by readback that a merge kept every content unit of the duplicate.

Steward Phase 3 replaces the duplicate with a forwarding stub, so "preserve all
unique content" is the one promise whose failure deletes knowledge from the
working vault. Under context pressure that promise is routinely broken. This
script checks it before the duplicate is replaced.

It splits the duplicate into content units and looks for each one in the
destinations (the primary note, plus any --also notes such as a section's new
home):

  paragraph / list item / table row   kept      normalized text is present
                                      reworded  most of its words are in one place
                                      missing   neither
  code block                          kept or missing (whitespace-normalized)
  wikilink / URL                      kept or missing (same target)
  tag                                 kept or missing (in the primary's tags)
  alias                               the duplicate's name is an alias or the title
                                      of the primary, so old links still resolve

Usage:
  python3 merge_readback.py <vault> DUPLICATE.md PRIMARY.md [--also NOTE ...]
  ... --carry    append every missing unit verbatim to the primary under a
                 "Carried from [[duplicate]] [NEEDS READBACK]" section, so the
                 merge can proceed without losing it (writes; snapshot first on
                 a no-git vault)
  ... --threshold 0.8   word overlap that counts as reworded
  ... --json
Exit codes: 0 = nothing missing (reworded units are listed for the session
summary), 1 = units missing, 2 = usage error.
"""
import argparse
import json
from pathlib import Path
import re
import sys

from vault_schema import contract, in_path, parse_yaml

FENCE = re.compile(r'^\s{0,3}(```|~~~)')
HEADING = re.compile(r'^#{1,6}\s')
LIST_ITEM = re.compile(r'^\s*([-*+]|\d+[.)])\s+')
TABLE_RULE = re.compile(r'^\s*\|?\s*:?-{3,}')
WIKILINK = re.compile(r'!?\[\[([^\]|#^]+)(?:[#^][^\]|]*)?(?:\|[^\]]*)?\]\]')
URL = re.compile(r'https?://[^\s)\]>"\']+')
WORD = re.compile(r'[^\W_]{3,}', re.U)


def split_note(text):
    """Return (frontmatter dict, body text)."""
    match = re.match(r'\A---\s*\n(.*?)\n---\s*(?:\n|$)', text, re.S)
    if not match:
        return {}, text
    try:
        data = parse_yaml(match[1])
    except Exception:
        data = None
    return (data if isinstance(data, dict) else {}), text[match.end():]


def normalize(text):
    text = LIST_ITEM.sub('', text)
    text = re.sub(r'[*_`~>#|\[\]]', ' ', text)
    return re.sub(r'\s+', ' ', text).strip().lower()


def blocks(body):
    """Yield (kind, raw text) units: paragraph, item, row, code."""
    lines = body.splitlines()
    index = 0
    paragraph = []

    def flush():
        if paragraph:
            raw = '\n'.join(paragraph).strip()
            paragraph.clear()
            if raw:
                return [('paragraph', raw)]
        return []

    while index < len(lines):
        line = lines[index]
        if FENCE.match(line):
            yield from flush()
            token = FENCE.match(line)[1]
            code = [line]
            index += 1
            while index < len(lines):
                code.append(lines[index])
                if lines[index].strip().startswith(token):
                    break
                index += 1
            yield ('code', '\n'.join(code))
        elif not line.strip() or HEADING.match(line):
            yield from flush()
        elif line.lstrip().startswith('|'):
            yield from flush()
            if not TABLE_RULE.match(line):
                yield ('row', line.strip())
        elif LIST_ITEM.match(line):
            yield from flush()
            item = [line]
            while index + 1 < len(lines) and lines[index + 1].startswith(('  ', '\t')) \
                    and not LIST_ITEM.match(lines[index + 1]) and lines[index + 1].strip():
                index += 1
                item.append(lines[index])
            yield ('item', '\n'.join(item))
        else:
            paragraph.append(line)
        index += 1
    yield from flush()


def as_list(value):
    if value is None:
        return []
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def readback(duplicate, primary, others, threshold):
    dup_meta, dup_body = split_note(duplicate.read_text(encoding='utf-8'))
    prim_meta, prim_body = split_note(primary.read_text(encoding='utf-8'))
    bodies = [prim_body] + [split_note(p.read_text(encoding='utf-8'))[1] for p in others]
    haystack = normalize('\n'.join(bodies))
    dest_units = [set(WORD.findall(normalize(raw))) for b in bodies for _, raw in blocks(b)]
    dest_links = {m.strip().lower() for b in bodies for m in WIKILINK.findall(b)}
    dest_urls = {u.rstrip('/.,;').lower() for b in bodies for u in URL.findall(b)}
    units = []

    def add(kind, text, status, detail=''):
        units.append(dict(id=f'{kind[0]}{len(units) + 1}', kind=kind, status=status,
                          text=text if len(text) <= 160 else text[:157] + '...', raw=text, detail=detail))

    for kind, raw in blocks(dup_body):
        if kind == 'code':
            found = re.sub(r'\s+', ' ', raw).strip() in re.sub(r'\s+', ' ', '\n'.join(bodies))
            add(kind, raw, 'kept' if found else 'missing')
            continue
        norm = normalize(raw)
        if not norm:
            continue
        if norm in haystack:
            add(kind, raw, 'kept')
            continue
        # Links and URLs are checked as units of their own; compare the prose around them.
        links = [t.strip().lower() for t in WIKILINK.findall(raw)]
        urls = [u.rstrip('/.,;').lower() for u in URL.findall(raw)]
        words = set(WORD.findall(normalize(URL.sub(' ', WIKILINK.sub(' ', raw)))))
        if (links or urls) and len(words) <= 5:  # "See [[X]] and <url> for more."
            placed = all(t in dest_links for t in links) and all(u in dest_urls for u in urls)
            add(kind, raw, 'kept' if placed else 'missing', 'a link line; its links decide')
            continue
        best = max((len(words & d) / len(words) for d in dest_units), default=0.0) if words else 0.0
        if words and best >= threshold:
            add(kind, raw, 'reworded', f'{best:.0%} of its words found together')
        else:
            add(kind, raw, 'missing', f'best overlap {best:.0%}')
    for target in sorted({m.strip() for m in WIKILINK.findall(dup_body)}, key=str.lower):
        add('link', f'[[{target}]]', 'kept' if target.lower() in dest_links else 'missing')
    for url in sorted({u.rstrip('/.,;') for u in URL.findall(dup_body)}):
        add('url', url, 'kept' if url.lower() in dest_urls else 'missing')
    prim_tags = {t.lower().lstrip('#') for t in as_list(prim_meta.get('tags'))}
    for tag in as_list(dup_meta.get('tags')):
        add('tag', tag, 'kept' if tag.lower().lstrip('#') in prim_tags else 'missing')
    names = {duplicate.stem, *as_list(dup_meta.get('title'))}
    targets = {n.lower() for n in [primary.stem, *as_list(prim_meta.get('title')), *as_list(prim_meta.get('aliases'))]}
    for name in sorted(names):
        add('alias', name, 'kept' if name.lower() in targets else 'missing',
            '' if name.lower() in targets else 'add it to the primary aliases')
    return units


def carry(primary, duplicate, missing):
    """Append missing body units verbatim; links, tags and aliases are listed for the agent."""
    text = primary.read_text(encoding='utf-8')
    body_units = [u for u in missing if u['kind'] in ('paragraph', 'item', 'row', 'code')]
    if not body_units:
        return 0
    section = [f'## Carried from [[{duplicate.stem}]] [NEEDS READBACK]', '',
               '> [!warning] Content units the merge did not place. Move each one to its proper',
               '> section, then delete this section.', '']
    for unit in body_units:
        section += [unit['raw'], '']
    with open(primary, 'a', encoding='utf-8', newline='\n') as stream:
        stream.write(('' if text.endswith('\n') else '\n') + '\n' + '\n'.join(section))
    return len(body_units)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('vault', type=Path)
    parser.add_argument('duplicate', type=Path)
    parser.add_argument('primary', type=Path)
    parser.add_argument('--also', nargs='+', type=Path, default=[])
    parser.add_argument('--carry', action='store_true')
    parser.add_argument('--threshold', type=float, default=0.8)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding='utf-8')
    vault = args.vault.resolve()
    resolve = lambda p: (p if p.is_absolute() else vault / p).resolve()
    duplicate, primary, others = resolve(args.duplicate), resolve(args.primary), [resolve(p) for p in args.also]
    for path in (duplicate, primary, *others):
        if not path.is_file():
            print(f'Error: not a file: {path}', file=sys.stderr)
            return 2
    units = readback(duplicate, primary, others, args.threshold)
    missing = [u for u in units if u['status'] == 'missing']
    carried = 0
    if args.carry and missing:
        config = contract(vault / 'VAULT.md') if (vault / 'VAULT.md').exists() else {}
        rel = primary.relative_to(vault).as_posix()
        if any(in_path(rel, p) for p in config.get('Exclusions', {}).get('read_only_paths', [])):
            print(f'Error: {rel} is read-only', file=sys.stderr)
            return 2
        from prepare_recovery import prepare
        snapshot = prepare(vault)
        if snapshot:
            print(f'Recovery snapshot: {snapshot}', file=sys.stderr)
        carried = carry(primary, duplicate, missing)
        units = readback(duplicate, primary, others, args.threshold)
        missing = [u for u in units if u['status'] == 'missing']
    status = 'INCOMPLETE' if missing else ('REVIEW' if any(u['status'] == 'reworded' for u in units) else 'COMPLETE')
    for unit in units:
        unit.pop('raw')
    if args.json:
        print(json.dumps(dict(status=status, carried=carried, units=units), indent=2, ensure_ascii=False))
    else:
        counts = {s: sum(u['status'] == s for u in units) for s in ('kept', 'reworded', 'missing')}
        print(f"Merge readback: {status} (kept {counts['kept']}, reworded {counts['reworded']}, "
              f"missing {counts['missing']}{f', carried {carried}' if carried else ''})")
        for unit in units:
            if unit['status'] != 'kept':
                print(f"  [{unit['status']}] {unit['kind']} {unit['id']}: {unit['text']}"
                      f"{' (' + unit['detail'] + ')' if unit['detail'] else ''}")
    return 1 if missing else 0


if __name__ == '__main__':
    sys.exit(main())
