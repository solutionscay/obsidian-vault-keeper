#!/usr/bin/env python3
"""Rename vault folders to Title-Case-With-Hyphens and rewrite path references.

Folder names keep ASCII letters, digits, hyphen, underscore, and dot.
Spaces become hyphens. `&` becomes `and`. Other punctuation collapses to a hyphen.
A `NN-` taxonomy prefix and a leading `_` stay in place. Note files are not renamed.

Usage:
  rename_folders.py [--apply] [--json] <vault>
  rename_folders.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from vault_schema import contract, in_path

DISALLOWED = re.compile(r'[^A-Za-z0-9._-]+')
WIKI = re.compile(r'(!?\[\[)([^\]|#]+)((?:#[^\]|]+)?(?:\|[^\]]+)?\]\])')
MD_HREF = re.compile(r'\]\(([^)]+)\)')
HTML_ATTR = re.compile(r'\b(href|src)="([^"]+)"')
TICK = re.compile(r'`([^`\n]+)`')
# Extra absolute vault roots to rewrite (colon-separated), e.g. a mirror mount.
EXTRA_ROOTS_ENV = 'RENAME_FOLDERS_ABS_ROOTS'
TEXT_SUFFIXES = {
    '.md', '.html', '.htm', '.csv', '.txt', '.json', '.yml', '.yaml',
    '.xml', '.svg', '.css', '.js', '.py', '.sh', '.toml', '.ini',
}


def slug_folder(name: str) -> str:
    if name in {'.', '..'} or name.startswith('.'):
        return name
    prefix = ''
    rest = name
    match = re.match(r'^(_+)', rest)
    if match:
        prefix += match.group(1)
        rest = rest[match.end():]
    match = re.match(r'^(\d{2})-', rest)
    if match:
        prefix += match.group(1) + '-'
        rest = rest[match.end():]
    rest = rest.replace('&', ' and ')
    rest = rest.replace('\u2013', '-').replace('\u2014', '-')
    rest = re.sub(r"[’'`]", '', rest)
    rest = DISALLOWED.sub('-', rest)
    rest = re.sub(r'-{2,}', '-', rest).strip('-')
    return prefix + rest if rest else name


def compliant(name: str) -> bool:
    return name == slug_folder(name)


def protected_entries(vault: Path, config: dict) -> list[str]:
    exclusions = config.get('Exclusions', {})
    reports = str(config.get('Agent Behavior', {}).get('reports_folder', '_reports/'))
    return [
        '.git', '.obsidian', '.stfolder', '.trash', 'node_modules', reports,
        *exclusions.get('excluded_paths', exclusions.get('exclusions', [])),
        *exclusions.get('read_only_paths', []),
    ]


def skip_rel(rel: Path, protected: list[str]) -> bool:
    posix = rel.as_posix()
    if any(part.startswith('.') for part in rel.parts):
        return True
    return any(in_path(posix, entry) for entry in protected)


def iter_dirs(vault: Path, protected: list[str]):
    for root, dirs, _files in os.walk(vault, followlinks=False, topdown=True):
        relroot = Path(root).relative_to(vault)
        keep = []
        for name in dirs:
            rel = Path('.') if relroot == Path('.') else relroot
            child = name if rel == Path('.') else (rel / name)
            child_rel = Path(child)
            if (Path(root) / name).is_symlink() or skip_rel(child_rel, protected):
                continue
            keep.append(name)
        dirs[:] = keep
        for name in keep:
            yield Path('.') if relroot == Path('.') else relroot, name


def plan(vault: Path) -> dict:
    config = contract(vault / 'VAULT.md') if (vault / 'VAULT.md').exists() else {}
    protected = protected_entries(vault, config)
    operations = []
    collisions = []
    seen = {}
    for parent_rel, name in iter_dirs(vault, protected):
        if compliant(name):
            continue
        new_name = slug_folder(name)
        old_rel = Path(name) if parent_rel == Path('.') else parent_rel / name
        new_rel = Path(new_name) if old_rel.parent == Path('.') else old_rel.parent / new_name
        # Final destination after every ancestor is also slugged.
        final_parts = [slug_folder(part) for part in old_rel.parts]
        final_rel = Path(*final_parts)
        dest_key = final_rel.as_posix()
        if dest_key in seen:
            collisions.append({'source': old_rel.as_posix(), 'other': seen[dest_key], 'destination': dest_key})
        seen[dest_key] = old_rel.as_posix()
        sibling_note = (vault / old_rel.parent / f'{name}.md') if old_rel.parent != Path('.') else vault / f'{name}.md'
        operations.append({
            'source': old_rel.as_posix(),
            'leaf_destination': (old_rel.parent / new_name).as_posix() if old_rel.parent != Path('.') else new_name,
            'destination': dest_key,
            'old_name': name,
            'new_name': new_name,
            'preserve_sibling_note': sibling_note.is_file(),
        })
    operations.sort(key=lambda row: (-row['source'].count('/'), -len(row['source']), row['source']))
    replace_pairs = sorted(
        {(row['source'], row['destination']) for row in operations},
        key=lambda pair: (-len(pair[0]), pair[0]),
    )
    leaf_pairs = sorted(
        {(row['old_name'], row['new_name']) for row in operations if row['old_name'] != row['new_name']},
        key=lambda pair: (-len(pair[0]), pair[0]),
    )
    prefix_only = sorted(row['source'] for row in operations if row.get('preserve_sibling_note'))
    return {
        'schema_version': 1,
        'vault': str(vault),
        'count': len(operations),
        'operations': operations,
        'replace_pairs': [{'old': old, 'new': new} for old, new in replace_pairs],
        'leaf_pairs': [{'old': old, 'new': new} for old, new in leaf_pairs],
        'prefix_only': prefix_only,
        'collisions': collisions,
        'protected': protected,
    }


def apply_path(value: str, pairs: list[tuple[str, str]], prefix_only: set[str] | None = None) -> str:
    prefix_only = prefix_only or set()
    prefix = ''
    rest = value
    while rest.startswith('../'):
        prefix += '../'
        rest = rest[3:]
    while rest.startswith('./'):
        prefix += './'
        rest = rest[2:]
    for old, new in pairs:
        if rest.startswith(old + '/') or (rest == old and old not in prefix_only):
            rest = new + rest[len(old):]
            break
    return prefix + rest


def abs_roots(vault: Path) -> list[str]:
    roots = {f'{vault}/', f'{vault.resolve()}/'}
    for extra in os.environ.get(EXTRA_ROOTS_ENV, '').split(':'):
        if extra:
            roots.add(extra.rstrip('/') + '/')
    return sorted(roots)


def rewrite_text(text: str, pairs: list[tuple[str, str]], leaves: list[tuple[str, str]] | None = None,
                 prefix_only: set[str] | None = None, roots: list[str] | None = None) -> str:
    leaves = leaves or []
    prefix_only = prefix_only or set()
    for root in roots or []:
        for old, new in pairs:
            text = text.replace(root + old, root + new)
            text = text.replace(root + old.replace(' ', '%20'), root + new)
    for old, new in pairs:
        text = text.replace(old + '/', new + '/')
        text = text.replace(old.replace(' ', '%20') + '/', new + '/')
    # Relative links name the leaf only: [[../20-Gamma & Delta/note]]
    for old, new in leaves:
        text = text.replace(old + '/', new + '/')
        text = text.replace(old.replace(' ', '%20') + '/', new + '/')
    text = WIKI.sub(lambda m: m.group(1) + apply_path(m.group(2), pairs, prefix_only) + m.group(3), text)
    text = MD_HREF.sub(lambda m: '](' + apply_path(m.group(1), pairs, prefix_only) + ')', text)
    text = HTML_ATTR.sub(lambda m: f'{m.group(1)}="{apply_path(m.group(2), pairs, prefix_only)}"', text)
    old_exact = {old for old, _new in pairs}

    def tick(match: re.Match) -> str:
        inner = match.group(1)
        if '/' in inner or inner in old_exact:
            return '`' + apply_path(inner, pairs, prefix_only) + '`'
        return match.group(0)

    return TICK.sub(tick, text)


def rewrite_files(vault: Path, pairs: list[tuple[str, str]], protected: list[str],
                  leaves: list[tuple[str, str]] | None = None,
                  prefix_only: set[str] | None = None) -> list[str]:
    changed = []
    roots = abs_roots(vault)
    for root, dirs, files in os.walk(vault, followlinks=False):
        relroot = Path(root).relative_to(vault)
        dirs[:] = [name for name in dirs
                   if not (Path(root) / name).is_symlink()
                   and not skip_rel(Path(name) if relroot == Path('.') else relroot / name, protected)]
        for name in files:
            path = Path(root) / name
            rel = path.relative_to(vault)
            if path.is_symlink() or skip_rel(rel, protected):
                continue
            if path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                text = path.read_text(encoding='utf-8')
            except (UnicodeDecodeError, OSError):
                continue
            if '\0' in text:
                continue
            updated = rewrite_text(text, pairs, leaves, prefix_only, roots)
            if updated != text:
                path.write_text(updated, encoding='utf-8')
                changed.append(rel.as_posix())
    return changed


def rename_dirs(vault: Path, operations: list[dict]) -> None:
    for row in operations:
        source = vault / row['source']
        dest = source.parent / row['new_name']
        if not source.is_dir():
            raise FileNotFoundError(f'missing folder: {row["source"]}')
        if dest.exists():
            raise FileExistsError(f'destination exists: {dest.relative_to(vault).as_posix()}')
        source.rename(dest)


def remaining_violations(vault: Path, protected: list[str]) -> list[str]:
    found = []
    for parent_rel, name in iter_dirs(vault, protected):
        if not compliant(name):
            rel = Path(name) if parent_rel == Path('.') else parent_rel / name
            found.append(rel.as_posix())
    return found


def apply(vault: Path, envelope: dict) -> dict:
    if envelope['collisions']:
        raise SystemExit('Refusing to apply: destination collisions exist')
    pairs = [(row['old'], row['new']) for row in envelope['replace_pairs']]
    leaves = [(row['old'], row['new']) for row in envelope.get('leaf_pairs', [])]
    prefix_only = set(envelope.get('prefix_only', []))
    rename_dirs(vault, envelope['operations'])
    rewritten = rewrite_files(vault, pairs, envelope['protected'], leaves, prefix_only)
    leftover = remaining_violations(vault, envelope['protected'])
    envelope['rewritten_files'] = rewritten
    envelope['remaining_violations'] = leftover
    envelope['rewritten_count'] = len(rewritten)
    return envelope


def self_test() -> None:
    cases = {
        'Garden Planning Notes': 'Garden-Planning-Notes',
        'Tools & Utilities Research': 'Tools-and-Utilities-Research',
        'Food, Travel & Leisure': 'Food-Travel-and-Leisure',
        '10-Alpha & Beta': '10-Alpha-and-Beta',
        'K-12 Topics': 'K-12-Topics',
        'Art & K-12 Lessons': 'Art-and-K-12-Lessons',
        'B2C-Products': 'B2C-Products',
        '1.0.27': '1.0.27',
        '_archive': '_archive',
        '90-system': '90-system',
        'A Book Title - Research': 'A-Book-Title-Research',
        'Build in Public': 'Build-in-Public',
    }
    for source, expected in cases.items():
        got = slug_folder(source)
        if got != expected:
            raise SystemExit(f'slug mismatch: {source!r} -> {got!r} (expected {expected!r})')
    pairs = [
        ('Project Area/10-Alpha & Beta', 'Project-Area/10-Alpha-and-Beta'),
        ('Project Area', 'Project-Area'),
        ('Topic Folder', 'Topic-Folder'),
    ]
    sample = (
        '[[Project Area/10-Alpha & Beta/06-First Note|alias]]\n'
        '[[Topic Folder Overview]]\n'
        '[[Topic Folder/00-Index|Topic Folder]]\n'
        '[[../Project Area/00-Index]]\n'
        'See `Project Area/20-Gamma & Delta/` and `Plain Name`.\n'
        '[[../20-Gamma & Delta/03-Second Note]]\n'
        'Tree:\n  Project Area/\n    10-Alpha & Beta/\n'
    )
    leaves = [
        ('20-Gamma & Delta', '20-Gamma-and-Delta'),
        ('10-Alpha & Beta', '10-Alpha-and-Beta'),
    ]
    out = rewrite_text(sample, pairs, leaves)
    expect = (
        '[[Project-Area/10-Alpha-and-Beta/06-First Note|alias]]\n'
        '[[Topic Folder Overview]]\n'
        '[[Topic-Folder/00-Index|Topic Folder]]\n'
        '[[../Project-Area/00-Index]]\n'
        'See `Project-Area/20-Gamma-and-Delta/` and `Plain Name`.\n'
        '[[../20-Gamma-and-Delta/03-Second Note]]\n'
        'Tree:\n  Project-Area/\n    10-Alpha-and-Beta/\n'
    )
    if out != expect:
        raise SystemExit('rewrite mismatch:\n' + out)
    with tempfile.TemporaryDirectory() as tmp:
        vault = Path(tmp) / 'vault'
        (vault / 'Parent Folder' / 'Child & Pets').mkdir(parents=True)
        (vault / 'Parent Folder' / 'note.md').write_text(
            '[[Parent Folder/00-Index]]\nKeep Parent Folder as prose.\n'
            '[[../Child & Pets/00-Index]]\n', encoding='utf-8')
        (vault / 'Parent Folder' / 'Child & Pets' / '00-Index.md').write_text(
            '[[Parent Folder/Child & Pets/00-Index]]\n', encoding='utf-8')
        (vault / 'Parent Folder' / 'Child & Pets.md').write_text('# hub file\n', encoding='utf-8')
        (vault / 'Parent Folder' / 'note.md').write_text(
            (vault / 'Parent Folder' / 'note.md').read_text(encoding='utf-8')
            + '[[Parent Folder/Child & Pets]]\n', encoding='utf-8')
        (vault / 'VAULT.md').write_text('## Purpose\n\nTest.\n', encoding='utf-8')
        result = apply(vault, plan(vault))
        if not (vault / 'Parent-Folder' / 'Child-and-Pets' / '00-Index.md').is_file():
            raise SystemExit('temp vault rename failed')
        text = (vault / 'Parent-Folder' / 'note.md').read_text(encoding='utf-8')
        if '[[Parent-Folder/00-Index]]' not in text:
            raise SystemExit('temp vault link rewrite failed: ' + text)
        if 'Keep Parent Folder as prose.' not in text:
            raise SystemExit('temp vault rewrote prose')
        if '[[../Child-and-Pets/00-Index]]' not in text:
            raise SystemExit('temp vault relative leaf rewrite failed: ' + text)
        if '[[Parent-Folder/Child & Pets]]' not in text:
            raise SystemExit('temp vault rewrote sibling hub file link: ' + text)
        if not (vault / 'Parent-Folder' / 'Child & Pets.md').is_file():
            raise SystemExit('temp vault missing sibling hub file')
        if result['remaining_violations']:
            raise SystemExit('temp vault still has violations')
    print('self-test ok')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('vault', nargs='?', help='Vault root')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--rewrite-json', help='Rewrite file contents from a previous plan JSON; do not rename')
    parser.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    if not args.vault:
        parser.error('vault path is required')
    vault = Path(args.vault).resolve()
    if not vault.is_dir():
        raise SystemExit(f'not a directory: {vault}')
    if args.rewrite_json:
        envelope = json.loads(Path(args.rewrite_json).read_text(encoding='utf-8'))
        pairs = [(row['old'], row['new']) for row in envelope.get('replace_pairs', [])]
        leaves = [(row['old'], row['new']) for row in envelope.get('leaf_pairs', [])]
        if not leaves:
            leaves = [(row['old_name'], row['new_name']) for row in envelope.get('operations', [])]
        rewritten = rewrite_files(
            vault, pairs,
            envelope.get('protected') or protected_entries(
                vault, contract(vault / 'VAULT.md') if (vault / 'VAULT.md').exists() else {}),
            leaves, set(envelope.get('prefix_only', [])))
        envelope['rewritten_files'] = rewritten
        envelope['rewritten_count'] = len(rewritten)
        envelope['applied'] = False
        envelope['rewrite_only'] = True
        envelope['remaining_violations'] = remaining_violations(
            vault, envelope.get('protected') or protected_entries(
                vault, contract(vault / 'VAULT.md') if (vault / 'VAULT.md').exists() else {}))
        envelope['count'] = envelope.get('count', len(envelope.get('operations', [])))
        envelope['operations'] = envelope.get('operations', [])
        envelope['collisions'] = envelope.get('collisions', [])
    else:
        envelope = plan(vault)
        if args.apply:
            envelope = apply(vault, envelope)
            envelope['applied'] = True
        else:
            envelope['applied'] = False
            envelope['rewritten_files'] = []
            envelope['remaining_violations'] = []
            envelope['rewritten_count'] = 0
    if args.json:
        print(json.dumps(envelope, indent=2))
        return
    mode = 'applied' if envelope['applied'] else 'dry-run'
    print(f'{mode}: {envelope["count"]} folder rename(s)')
    for row in envelope['operations']:
        print(f'{row["source"]} -> {row["destination"]}')
    if envelope['collisions']:
        print('COLLISIONS:')
        for row in envelope['collisions']:
            print(f'  {row["source"]} and {row["other"]} -> {row["destination"]}')
    if envelope['applied']:
        print(f'rewrote {envelope["rewritten_count"]} file(s)')
        if envelope['remaining_violations']:
            print('REMAINING:')
            for path in envelope['remaining_violations']:
                print(f'  {path}')
            raise SystemExit(1)


if __name__ == '__main__':
    main()
