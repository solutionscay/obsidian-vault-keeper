#!/usr/bin/env python3
"""Scheduled-run hardening: report freshness, coverage stubs, and a git heartbeat.

A vault maintained on a schedule fails in three quiet ways:

1. A scheduled job stops running, and a dead maintenance loop looks exactly like
   a healthy quiet one. ``--check`` compares every ``*-latest.json`` report in
   the reports folder with its expected cadence and names the stale ones.
2. A session crashes or forgets its summary, leaving a blind spot exactly where
   work happened. ``--sweep`` finds past days whose git history touched the
   vault but have no session summary, and writes a clearly low-trust stub.
3. Work done between sessions is lost on a crash. The default run refreshes the
   health and open-items reports, writes its own heartbeat report, and commits
   ``auto: daily snapshot <date>`` (pushing when a remote is configured).

Usage:
  python3 heartbeat.py <vault>              sweep + scans + heartbeat commit
  python3 heartbeat.py --check <vault>      read-only freshness check (exit 3 = stale)
  python3 heartbeat.py --sweep <vault>      write missing coverage stubs only
Options: --json, --no-push, --today YYYY-MM-DD (fixes "today" for tests).

VAULT.md "Agent Behavior" keys (all optional):
  report_cadence_days   map of report name -> max age in days. Default:
                        {health: 1, open-items: 1, heartbeat: 1}. A listed report
                        that does not exist yet counts as stale.
  sweep_days            how many past days the coverage sweep inspects (default 7)
  session_log_folder    where session summaries and coverage stubs live
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from steward_audit import atomic_write, report_path
from vault_schema import contract, in_path

SCRIPTS = Path(__file__).resolve().parent
DEFAULT_CADENCE = {'health': 1, 'open-items': 1, 'heartbeat': 1}
STUB_SUFFIX = '-auto-stub'
SNAPSHOT_PREFIX = 'auto: daily snapshot'


def load_config(vault):
    return contract(vault / 'VAULT.md') if (vault / 'VAULT.md').exists() else {}


def cadences(behavior):
    raw = behavior.get('report_cadence_days')
    if not isinstance(raw, dict):
        return dict(DEFAULT_CADENCE)
    result = {}
    for name, days in raw.items():
        try:
            result[str(name)] = max(0, int(days))
        except (TypeError, ValueError):
            continue
    return result or dict(DEFAULT_CADENCE)


def report_date(path):
    """The scan date recorded inside a report envelope, else the file mtime."""
    try:
        value = str(json.loads(path.read_text(encoding='utf-8')).get('date', ''))[:10]
        return datetime.date.fromisoformat(value)
    except (OSError, ValueError, AttributeError):
        return datetime.date.fromtimestamp(path.stat().st_mtime)


def check(vault, config, today):
    """Compare each -latest report with its cadence. Never writes."""
    reports = report_path(vault, config)
    expected = cadences(config.get('Agent Behavior', {}))
    present = {p.name[:-len('-latest.json')]: p for p in sorted(reports.glob('*-latest.json'))}
    rows = []
    for name in sorted(set(expected) | set(present)):
        cadence = expected.get(name, 1)
        path = present.get(name)
        if path is None:
            rows.append(dict(report=name, date=None, age_days=None, cadence_days=cadence,
                             stale=True, reason='never written'))
            continue
        written = report_date(path)
        age = (today - written).days
        stale = age > cadence
        rows.append(dict(report=name, date=written.isoformat(), age_days=age, cadence_days=cadence,
                         stale=stale, reason=f'{age} days old; cadence is {cadence}' if stale else ''))
    status = 'STALE' if any(r['stale'] for r in rows) else 'OK'
    return dict(date=today.isoformat(), status=status, reports=rows)


def git(vault, *args, check_ok=True):
    result = subprocess.run(['git', '-C', str(vault), *args], capture_output=True, text=True)
    if check_ok and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result


def is_git(vault):
    return shutil.which('git') is not None and git(vault, 'rev-parse', '--is-inside-work-tree',
                                                   check_ok=False).stdout.strip() == 'true'


def session_folder(vault, config):
    raw = config.get('Agent Behavior', {}).get('session_log_folder')
    if not raw:
        return None
    rel = Path(str(raw).removeprefix('./').rstrip('/'))
    exclusions = config.get('Exclusions', {})
    blocked = [*exclusions.get('excluded_paths', []), *exclusions.get('read_only_paths', [])]
    if rel.is_absolute() or '..' in rel.parts or any(in_path(rel.as_posix(), p) for p in blocked):
        return None
    return rel


def touched_by_day(vault, since, until, ignored):
    """Files changed per day in git history, relative to the vault, ignoring generated areas."""
    prefix = git(vault, 'rev-parse', '--show-prefix').stdout.strip()
    log = git(vault, 'log', f'--since={since.isoformat()} 00:00', f'--until={until.isoformat()} 00:00',
              '--date=short', '--format=@%ad', '--name-only', '--', '.', check_ok=False).stdout
    days = {}
    current = None
    for line in log.splitlines():
        if line.startswith('@'):
            current = line[1:]
            continue
        if not line or current is None or not line.startswith(prefix):
            continue
        rel = line[len(prefix):]
        if any(in_path(rel, p) for p in ignored):
            continue
        days.setdefault(current, set()).add(rel)
    return days


def stub_text(day, files):
    listed = '\n'.join(f'- `{f}`' for f in sorted(files)[:50])
    more = f'\n- … and {len(files) - 50} more' if len(files) > 50 else ''
    return (f'---\ntype: session-stub\ndate: {day}\nstatus: coverage-stub\n---\n'
            f'# Coverage stub — {day}\n\n'
            '> [!warning] Machine-written coverage stub\n'
            '> The vault changed on this day but no session summary was written.\n'
            '> This stub lists the touched files from git only. Verification was not run,\n'
            '> and nothing here was reviewed. A hand-written summary for this day supersedes it.\n\n'
            f'## Files touched\n\n{listed}{more}\n')


def sweep(vault, config, today):
    """Write a stub for each past day with vault changes and no session summary."""
    folder = session_folder(vault, config)
    if folder is None:
        return dict(status='skipped', reason='session_log_folder unset or not writable', written=[], superseded=[])
    if not is_git(vault):
        return dict(status='skipped', reason='vault is not a git repository', written=[], superseded=[])
    behavior = config.get('Agent Behavior', {})
    days_back = int(behavior.get('sweep_days', 7) or 7)
    reports = report_path(vault, config).relative_to(vault).as_posix()
    ignored = [reports, folder.as_posix(), '.obsidian']
    history = touched_by_day(vault, today - datetime.timedelta(days=days_back), today, ignored)
    target = vault / folder
    existing = sorted(p.name for p in target.glob('*.md')) if target.is_dir() else []
    written, superseded = [], []
    for day in sorted(history):
        if day >= today.isoformat():
            continue  # today's session may still be running
        stub = f'{day}{STUB_SUFFIX}.md'
        rich = [n for n in existing if day in n and n != stub]
        if rich:
            if stub in existing:
                superseded.append(dict(stub=(folder / stub).as_posix(), by=rich[0]))
            continue
        if stub in existing:
            continue
        target.mkdir(parents=True, exist_ok=True)
        path = target / stub
        with open(path, 'x', encoding='utf-8', newline='\n') as handle:  # never overwrite
            handle.write(stub_text(day, history[day]))
        written.append((folder / stub).as_posix())
    return dict(status='ok', reason='', written=written, superseded=superseded)


def run_scan(script, vault):
    bash = shutil.which('bash')
    if bash is None:
        return dict(script=script, ok=False, detail='bash not found')
    result = subprocess.run([bash, str(SCRIPTS / script), '--report', str(vault)], capture_output=True, text=True)
    return dict(script=script, ok=result.returncode == 0, detail=result.stderr.strip()[-300:])


def commit(vault, today, push):
    if not is_git(vault):
        return dict(status='skipped', reason='vault is not a git repository; offer git init', commit=None, pushed=False)
    git(vault, 'add', '-A', '--', '.')
    if git(vault, 'diff', '--cached', '--quiet', '--', '.', check_ok=False).returncode == 0:
        return dict(status='clean', reason='nothing to commit', commit=None, pushed=False)
    git(vault, 'commit', '-q', '-m', f'{SNAPSHOT_PREFIX} {today.isoformat()}', '--', '.')
    sha = git(vault, 'rev-parse', '--short', 'HEAD').stdout.strip()
    pushed = False
    reason = ''
    if push and git(vault, 'remote', check_ok=False).stdout.strip():
        result = git(vault, 'push', '-q', check_ok=False)
        pushed = result.returncode == 0
        reason = '' if pushed else 'push failed: ' + result.stderr.strip()[-200:]
    return dict(status='committed', reason=reason, commit=sha, pushed=pushed)


def heartbeat(vault, config, today, push):
    stubs = sweep(vault, config, today)
    scans = [run_scan(s, vault) for s in ('vault-health-scan.sh', 'open-items-scan.sh')]
    reports = report_path(vault, config)
    reports.mkdir(parents=True, exist_ok=True)
    status = 'OK' if all(s['ok'] for s in scans) else 'WARN'
    record = dict(date=today.isoformat(), status=status, sweep=stubs, scans=scans)
    # Written before the commit so the snapshot carries the heartbeat itself.
    atomic_write(reports / 'heartbeat-latest.json', json.dumps(record, ensure_ascii=False, indent=2) + '\n')
    record['commit'] = commit(vault, today, push)
    record['freshness'] = check(vault, config, today)
    return record


def render_check(result):
    lines = [f"Report freshness: {result['status']}"]
    for row in result['reports']:
        mark = 'STALE' if row['stale'] else 'ok'
        lines.append(f"  [{mark}] {row['report']}: last {row['date'] or 'never'}"
                     f" (cadence {row['cadence_days']}d){' — ' + row['reason'] if row['reason'] else ''}")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='Freshness check only; exit 3 when stale')
    mode.add_argument('--sweep', action='store_true', help='Write missing coverage stubs only')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--no-push', action='store_true')
    parser.add_argument('--today', type=datetime.date.fromisoformat, default=datetime.date.today())
    parser.add_argument('vault', type=Path)
    args = parser.parse_args(argv)
    vault = args.vault.resolve()
    if not vault.is_dir():
        parser.error(f'{vault} is not a directory')
    config = load_config(vault)
    if args.check:
        result = check(vault, config, args.today)
        print(json.dumps(result, indent=2) if args.json else render_check(result))
        return 3 if result['status'] == 'STALE' else 0
    if args.sweep:
        result = sweep(vault, config, args.today)
        print(json.dumps(result, indent=2) if args.json else
              f"Coverage sweep: {result['status']} {result['reason']}\n" +
              ''.join(f'  wrote {p}\n' for p in result['written']) +
              ''.join(f"  superseded {s['stub']} by {s['by']}\n" for s in result['superseded']), end='')
        return 0
    result = heartbeat(vault, config, args.today, push=not args.no_push)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        c = result['commit']
        print(f"Heartbeat {result['date']}: {result['status']}; commit {c['status']}"
              f"{' ' + c['commit'] if c['commit'] else ''}{' (pushed)' if c['pushed'] else ''}"
              f"{'; ' + c['reason'] if c['reason'] else ''}")
        print(f"Coverage stubs written: {len(result['sweep']['written'])}")
        print(render_check(result['freshness']))
    return 1 if result['status'] != 'OK' else 0


if __name__ == '__main__':
    sys.exit(main())
