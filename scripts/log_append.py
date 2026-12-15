#!/usr/bin/env python3
"""Append an entry to a shared log note without ever truncating it.

When several sessions (interactive, scheduled, other agents) write the same log
note, a whole-file write from one of them erases every entry the others added
since it read the file. Read-modify-write is the failure. This writer makes it
impossible for the notes it handles:

  * LOCKED: a sidecar `<note>.lock` (created with O_CREAT|O_EXCL) serializes
    writers. A second writer waits up to --wait seconds, then fails loudly
    instead of interleaving. A lock older than 5 minutes is from a dead session
    and is taken over.
  * APPEND-ONLY: the note is opened in append mode, so existing bytes cannot be
    truncated or rewritten.
  * SELF-VERIFYING: after writing, the old content must be a byte prefix of the
    new content; anything else is reported as a failure (exit 1).
  * CONTRACT-AWARE: with --vault, a target inside `excluded_paths` or
    `read_only_paths` is refused.

Usage:
  python3 log_append.py NOTE.md --text "### 2026-01-09 - what changed"
  python3 log_append.py NOTE.md --file entry.md
  echo "entry" | python3 log_append.py NOTE.md --stdin
  ... [--vault DIR] [--create-header "# Title"] [--wait 30]

A missing note is created (with --create-header as its first line, if given).
Exit codes: 0 appended, 1 failed verification or lock timeout, 2 refused or usage error.
"""
import argparse
import os
from pathlib import Path
import sys
import time

LOCK_STALE_SECONDS = 300


def acquire(lock, wait):
    deadline = time.monotonic() + wait
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f'{os.getpid()}\n'.encode())
            os.close(fd)
            return
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > LOCK_STALE_SECONDS:
                    lock.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f'{lock.name} is held by another writer')
            time.sleep(0.1)


def refused_by_contract(note, vault):
    try:
        from vault_schema import contract, in_path
    except (ImportError, SystemExit):
        return 'the contract check needs PyYAML'
    config = contract(vault / 'VAULT.md') if (vault / 'VAULT.md').exists() else {}
    try:
        rel = note.resolve().relative_to(vault.resolve()).as_posix()
    except ValueError:
        return 'the note is outside the vault'
    exclusions = config.get('Exclusions', {})
    for key in ('excluded_paths', 'read_only_paths'):
        if any(in_path(rel, p) for p in exclusions.get(key, [])):
            return f'{rel} is inside {key}'
    return None


def append(note, entry, header=None, wait=30.0):
    data = entry.encode('utf-8')
    lock = note.with_name(note.name + '.lock')
    note.parent.mkdir(parents=True, exist_ok=True)
    acquire(lock, wait)
    try:
        before = note.read_bytes() if note.exists() else b''
        # Exactly one blank line between entries.
        if not before:
            prefix = header.rstrip('\n').encode('utf-8') + b'\n\n' if header else b''
        elif before.endswith(b'\n\n'):
            prefix = b''
        elif before.endswith(b'\n'):
            prefix = b'\n'
        else:
            prefix = b'\n\n'
        with open(note, 'ab') as stream:
            stream.write(prefix + data + (b'' if data.endswith(b'\n') else b'\n'))
            stream.flush()
            os.fsync(stream.fileno())
        after = note.read_bytes()
        if not after.startswith(before):
            raise RuntimeError('verification failed: earlier content is no longer a prefix of the note')
        return len(before), len(after)
    finally:
        lock.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('note', type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--text')
    source.add_argument('--file', type=Path)
    source.add_argument('--stdin', action='store_true')
    parser.add_argument('--vault', type=Path)
    parser.add_argument('--create-header')
    parser.add_argument('--wait', type=float, default=30.0)
    args = parser.parse_args(argv)
    if args.text is not None:
        entry = args.text.replace('\\n', '\n')
    elif args.file:
        entry = args.file.read_bytes().decode('utf-8')
    else:
        entry = sys.stdin.buffer.read().decode('utf-8')
    if not entry.strip():
        print('Refused: empty entry', file=sys.stderr)
        return 2
    if args.vault:
        reason = refused_by_contract(args.note, args.vault)
        if reason:
            print(f'Refused: {reason}', file=sys.stderr)
            return 2
    try:
        old, new = append(args.note, entry, args.create_header, args.wait)
    except (TimeoutError, RuntimeError) as error:
        print(f'Failed: {error}', file=sys.stderr)
        return 1
    print(f'Appended to {args.note} ({old} -> {new} bytes)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
