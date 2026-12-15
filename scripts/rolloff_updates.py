#!/usr/bin/env python3
"""Move old dated `## Updates` entries into a linked archive note, verbatim.

Append-only history (dated `### YYYY-MM-DD` entries under a `## Updates`
heading, never silent rewrites) keeps every reason a note changed. Its cost is
growth: a note that many sessions touch becomes hundreds of kilobytes of old
entries, and agents then read it slowly, truncate it, or stop reading it. This
tool keeps the history and makes the note readable again: old entries move
byte-for-byte into `<note> - updates archive.md`, and one pointer line remains.

Nothing is lost, and the script proves it before writing:
  1. The parsed segments re-joined equal the original note exactly.
  2. Kept entries + moved entries == the original entries, in order.
  3. Before each write the files are re-read; a change since parsing aborts the
     run (exit 4) and restores an archive already written in this run.
  4. After writing, both files are re-read and every moved entry is found.

Usage:
  python3 rolloff_updates.py <vault> NOTE.md [NOTE.md ...]   plan (no writes)
  python3 rolloff_updates.py <vault> --scan                  plan for every large note
  ... --apply           write the archive and the live note
  ... --days N          entries older than N days move (default: rolloff_after_days or 90)
  ... --keep-min N      always keep the newest N entries (default 10)
  ... --today DATE      fix "today" (tests)
  ... --json

VAULT.md keys: Agent Behavior `rolloff_after_days` (90), `rolloff_min_bytes` (60000, used
by --scan); Archive Policy `archive_folder` (where new archive notes go; default: beside
the note). Exit codes: 0 ok, 2 usage, 3 a note was refused, 4 a note changed mid-run.
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from prepare_recovery import prepare
from vault_schema import contract, in_path

UPDATES = re.compile(r'^##[ \t]+updates[ \t]*$', re.I)
ENTRY = re.compile(r'^###[ \t]+(\d{4}-\d{2}-\d{2})\b')
SECTION = re.compile(r'^#{1,2}[ \t]')
FENCE = re.compile(r'^[ \t]{0,3}(```|~~~)')
ARCHIVE_SUFFIX = ' - updates archive'


class Refused(Exception):
    pass


def pointer_pattern(stem):
    return re.compile(r'^> Older updates: \[\[' + re.escape(stem + ARCHIVE_SUFFIX) + r'(\|[^\]]*)?\]\]')


def parse(text, stem):
    """Split a note into head / preamble / entries / tail. Joined, they equal the text."""
    lines = text.splitlines(keepends=True)
    fence = None
    starts = []
    for index, line in enumerate(lines):
        if FENCE.match(line):
            fence = None if fence else line.strip()[:3]
            continue
        if fence is None and UPDATES.match(line.rstrip('\r\n')):
            starts.append(index)
    if len(starts) != 1:
        raise Refused('needs exactly one "## Updates" heading, found %d' % len(starts))
    if stem.endswith(ARCHIVE_SUFFIX):
        raise Refused('the note is itself an updates archive')
    start = starts[0] + 1
    end = len(lines)
    fence = None
    for index in range(start, len(lines)):
        if FENCE.match(lines[index]):
            fence = None if fence else lines[index].strip()[:3]
        elif fence is None and SECTION.match(lines[index]):
            end = index
            break
    head, body, tail = lines[:start], lines[start:end], lines[end:]
    pointer = pointer_pattern(stem)
    preamble, pointers, entries, before_first = [], [], [], []
    fence = None
    for line in body:
        is_fence = bool(FENCE.match(line))
        if is_fence:
            fence = None if fence else line.strip()[:3]
        match = ENTRY.match(line) if fence is None and not is_fence else None
        if match:
            entries.append(dict(index=len(entries), date=match[1], text=line))
        elif entries:
            entries[-1]['text'] += line
        else:
            (pointers if pointer.match(line) else preamble).append(line)
            before_first.append(line)
    # Proof 1: the lines before the first entry plus the entries are the whole
    # Updates body, byte for byte and in order.
    if ''.join(before_first) + ''.join(e['text'] for e in entries) != ''.join(body):
        raise Refused('parse did not reproduce the note exactly; refusing to touch it')
    return dict(head=''.join(head), preamble=''.join(preamble), pointers=pointers,
                entries=entries, tail=''.join(tail))


def read(path):
    # newline='' keeps CRLF notes byte-exact on every platform.
    with open(path, encoding='utf-8', newline='') as stream:
        return stream.read()


def eol(text):
    return '\r\n' if text.count('\r\n') * 2 > text.count('\n') else '\n'


def plan(note, text, cutoff, keep_min, vault, archive_folder):
    parts = parse(text, note.stem)
    entries = parts['entries']
    newest = sorted({e['date'] for e in entries}, reverse=True)
    floor = newest[keep_min - 1] if keep_min and len(newest) >= keep_min else '0000-00-00'
    keep = [e for e in entries if e['date'] >= cutoff or e['date'] >= floor]
    move = [e for e in entries if not (e['date'] >= cutoff or e['date'] >= floor)]
    # Proof 2: kept + moved is exactly the original entry list, order kept in each.
    if sorted(e['index'] for e in keep + move) != list(range(len(entries))):
        raise Refused('entry reconciliation failed')
    archive = find_archive(note, vault, archive_folder)
    return dict(note=note, text=text, parts=parts, keep=keep, move=move, archive=archive)


def find_archive(note, vault, archive_folder):
    name = note.stem + ARCHIVE_SUFFIX + '.md'
    beside = note.parent / name
    if beside.exists():
        return beside
    if archive_folder:
        candidate = vault / archive_folder / name
        if candidate.exists() or not beside.exists():
            return candidate
    return beside


def render(item, today):
    parts, line_end = item['parts'], eol(item['text'])
    stem = item['archive'].stem
    pointer = f'> Older updates: [[{stem}]] (rolled off {today}){line_end}'
    live = (parts['head'] + pointer + parts['preamble'] + ''.join(e['text'] for e in item['keep'])
            + parts['tail'])
    run = (f'{line_end}## Rolled off {today} from [[{item["note"].stem}]]{line_end}{line_end}'
           + ''.join(parts['pointers'])
           + ''.join(e['text'] if e['text'].endswith('\n') else e['text'] + line_end for e in item['move']))
    if item['archive'].exists():
        old = read(item['archive'])
        archive = old + ('' if old.endswith('\n') else line_end) + run
    else:
        archive = (f'---{line_end}type: archive{line_end}archive_of: "[[{item["note"].stem}]]"{line_end}'
                   f'created: {today}{line_end}---{line_end}# {stem}{line_end}{line_end}'
                   f'Dated entries moved verbatim from [[{item["note"].stem}]]. Newest runs are at the bottom.{line_end}'
                   + run)
    return live, archive


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.rolloff-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as stream:
            stream.write(text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def apply(item, original, today):
    live, archive = render(item, today)
    note, target = item['note'], item['archive']
    before_archive = read(target) if target.exists() else None
    # Proof 3: nobody else wrote these files since we read them.
    if read(note) != original:
        raise RuntimeError(f'{note.name} changed during the run')
    atomic_write(target, archive)
    if read(note) != original:
        if before_archive is None:
            target.unlink()
        else:
            atomic_write(target, before_archive)
        raise RuntimeError(f'{note.name} changed during the run; archive restored')
    atomic_write(note, live)
    # Proof 4: every moved entry is now in the archive, every kept one in the note.
    written_archive, written_note = read(target), read(note)
    lost = [e['date'] for e in item['move'] if e['text'].rstrip('\r\n') not in written_archive]
    lost += [e['date'] for e in item['keep'] if e['text'].rstrip('\r\n') not in written_note]
    if lost:
        raise RuntimeError(f'post-write verification failed for entries dated {lost}')


def scan_targets(vault, config, min_bytes):
    exclusions = config.get('Exclusions', {})
    blocked = ['.git', '.obsidian', '.trash', *exclusions.get('excluded_paths', []),
               *exclusions.get('read_only_paths', []), *exclusions.get('generated_files', [])]
    for path in sorted(vault.rglob('*.md')):
        rel = path.relative_to(vault).as_posix()
        if path.is_symlink() or any(in_path(rel, p) for p in blocked) or path.stem.endswith(ARCHIVE_SUFFIX):
            continue
        if path.stat().st_size >= min_bytes:
            yield path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('vault', type=Path)
    parser.add_argument('notes', nargs='*', type=Path)
    parser.add_argument('--scan', action='store_true')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--days', type=int)
    parser.add_argument('--keep-min', type=int, default=10)
    parser.add_argument('--today', type=datetime.date.fromisoformat, default=datetime.date.today())
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding='utf-8')  # note names may hold any script
    vault = args.vault.resolve()
    config = contract(vault / 'VAULT.md') if (vault / 'VAULT.md').exists() else {}
    behavior = config.get('Agent Behavior', {})
    days = args.days if args.days is not None else int(behavior.get('rolloff_after_days', 90))
    cutoff = (args.today - datetime.timedelta(days=days)).isoformat()
    archive_folder = str(config.get('Archive Policy', {}).get('archive_folder', '') or '').strip('/')
    if args.scan:
        notes = list(scan_targets(vault, config, int(behavior.get('rolloff_min_bytes', 60000))))
    elif args.notes:
        notes = [(n if n.is_absolute() else vault / n).resolve() for n in args.notes]
    else:
        parser.error('name notes or pass --scan')
    results, code = [], 0
    if args.apply and notes:
        snapshot = prepare(vault)
        if snapshot:
            print(f'Recovery snapshot: {snapshot}', file=sys.stderr)
    for note in notes:
        rel = note.relative_to(vault).as_posix()
        text = read(note)
        try:
            item = plan(note, text, cutoff, args.keep_min, vault, archive_folder)
        except Refused as reason:
            if not args.scan:
                results.append(dict(note=rel, status='refused', reason=str(reason)))
                code = max(code, 3)
            continue
        row = dict(note=rel, status='nothing-to-move' if not item['move'] else ('moved' if args.apply else 'planned'),
                   keep=len(item['keep']), move=len(item['move']),
                   archive=item['archive'].relative_to(vault).as_posix())
        if item['move'] and args.apply:
            try:
                apply(item, text, args.today.isoformat())
            except RuntimeError as error:
                row.update(status='aborted', reason=str(error))
                code = 4
        results.append(row)
    if args.json:
        print(json.dumps(dict(cutoff=cutoff, results=results), indent=2, ensure_ascii=False))
    else:
        for r in results:
            detail = r.get('reason') or f"keep {r['keep']}, move {r['move']} -> {r['archive']}"
            print(f"[{r['status']}] {r['note']}: {detail}")
        if not results:
            print('No notes to roll off.')
    return code


if __name__ == '__main__':
    sys.exit(main())
