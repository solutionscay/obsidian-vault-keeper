#!/usr/bin/env python3
"""Check a change set against the vault's propagation map.

Agents reliably update the surface they are looking at and miss the coupled
ones: the note changes but its MOC does not, the schema changes but the
template does not. The propagation map is a table of "when this changes, also
update that". This script reads the map and the change set and names every
triggered row whose coupled surfaces were not touched.

The map lives in the note named by VAULT.md `propagation_map` (Agent Behavior).
Every table row with backticked globs in its first two cells is a rule:

  | When this changes | Also update | Why |
  |---|---|---|
  | `90-system/templates/*.md` | `VAULT.md` | the schema and its templates move together |
  | `30-resources/*.md` | `30-resources/00-Index.md`, `90-system/indexes/*` | hubs list every resource |

Each backticked glob in the "Also update" cell must match at least one changed
file. `*` also matches across folders. A row whose surfaces were all changed,
or whose trigger matched nothing, is satisfied.

Usage:
  python3 propagation_check.py <vault>                  changes = working tree vs HEAD (+ untracked)
  python3 propagation_check.py <vault> --since <ref>    changes since a commit (e.g. session start)
  python3 propagation_check.py <vault> --files a.md b.md
Options: --json. Exit codes: 0 = complete, 1 = missing surfaces, 2 = no map or bad input.
"""
import argparse
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import subprocess
import sys

from vault_schema import contract

GLOB = re.compile(r'`([^`]+)`')


def load_rules(vault, config):
    raw = config.get('Agent Behavior', {}).get('propagation_map')
    if not raw:
        raise ValueError('VAULT.md Agent Behavior has no propagation_map')
    path = vault / str(raw)
    if not path.is_file():
        raise ValueError(f'propagation map not found: {raw}')
    rules = []
    for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        if not line.lstrip().startswith('|'):
            continue
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if len(cells) < 2:
            continue
        triggers, surfaces = GLOB.findall(cells[0]), GLOB.findall(cells[1])
        if triggers and surfaces:
            rules.append(dict(line=number, triggers=triggers, surfaces=surfaces,
                              why=cells[2] if len(cells) > 2 else ''))
    return str(raw), rules


def git_changes(vault, since):
    def run(*args):
        result = subprocess.run(['git', '-C', str(vault), *args], capture_output=True, text=True)
        if result.returncode != 0:
            raise ValueError(result.stderr.strip() or 'git failed')
        return result.stdout.splitlines()
    files = run('diff', '--name-only', '--relative', since or 'HEAD', '--', '.')
    files += run('ls-files', '--others', '--exclude-standard', '--', '.')
    return sorted(set(files))


def matches(path, pattern):
    return fnmatchcase(path, pattern.removeprefix('./'))


def evaluate(rules, changed):
    missing = []
    for rule in rules:
        hits = sorted(f for f in changed if any(matches(f, t) for t in rule['triggers']))
        if not hits:
            continue
        # A file that is itself a listed surface does not trigger its own row.
        hits = [f for f in hits if not any(matches(f, s) for s in rule['surfaces'])]
        if not hits:
            continue
        absent = [s for s in rule['surfaces'] if not any(matches(f, s) for f in changed)]
        if absent:
            missing.append(dict(line=rule['line'], changed=hits, missing=absent, why=rule['why']))
    return missing


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('vault', type=Path)
    parser.add_argument('--since', help='git ref to diff against (default HEAD)')
    parser.add_argument('--files', nargs='+', help='explicit change set, vault-relative')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding='utf-8')  # note names may hold any script
    vault = args.vault.resolve()
    config = contract(vault / 'VAULT.md') if (vault / 'VAULT.md').exists() else {}
    try:
        source, rules = load_rules(vault, config)
        changed = sorted(f.removeprefix('./') for f in args.files) if args.files else git_changes(vault, args.since)
    except ValueError as error:
        print(f'Error: {error}', file=sys.stderr)
        return 2
    missing = evaluate(rules, changed)
    result = dict(map=source, rules=len(rules), changed=len(changed),
                  status='INCOMPLETE' if missing else 'COMPLETE', missing=missing)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"Propagation: {result['status']} ({len(rules)} rules, {len(changed)} changed files)")
        for m in missing:
            print(f"  map line {m['line']}: {', '.join(m['changed'])} changed; "
                  f"still to update: {', '.join(m['missing'])}{' — ' + m['why'] if m['why'] else ''}")
    return 1 if missing else 0


if __name__ == '__main__':
    sys.exit(main())
