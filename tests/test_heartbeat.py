import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HEARTBEAT = [sys.executable, str(ROOT / 'scripts/heartbeat.py')]
CONTRACT = '''## Agent Behavior
```yaml
session_log_folder: log/
reports_folder: _reports/
report_cadence_days:
  health: 1
  steward: 7
```
'''


def run(*args, cwd=None):
    return subprocess.run([*HEARTBEAT, *args], capture_output=True, text=True, cwd=cwd)


def git(vault, *args, date=None):
    env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.invalid',
               GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.invalid')
    if date:
        env.update(GIT_AUTHOR_DATE=date + 'T12:00:00', GIT_COMMITTER_DATE=date + 'T12:00:00')
    subprocess.run(['git', '-C', str(vault), *args], check=True, capture_output=True, env=env)


class HeartbeatTests(unittest.TestCase):
    def vault(self, temporary):
        vault = Path(temporary) / 'vault'
        (vault / '.obsidian').mkdir(parents=True)
        (vault / 'VAULT.md').write_text(CONTRACT)
        return vault

    def test_check_names_stale_and_missing_reports(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = self.vault(temporary)
            (vault / '_reports').mkdir()
            (vault / '_reports/health-latest.json').write_text(json.dumps({'date': '2026-01-08T06:00:00Z'}))
            (vault / '_reports/steward-latest.json').write_text(json.dumps({'date': '2026-01-05'}))
            before = sorted(p.as_posix() for p in vault.rglob('*'))
            fresh = run('--check', '--json', '--today', '2026-01-09', str(vault))
            self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
            stale = run('--check', '--json', '--today', '2026-01-10', str(vault))
            self.assertEqual(stale.returncode, 3)
            rows = {r['report']: r for r in json.loads(stale.stdout)['reports']}
            self.assertTrue(rows['health']['stale'])
            self.assertFalse(rows['steward']['stale'])
            self.assertEqual(sorted(p.as_posix() for p in vault.rglob('*')), before, '--check must not write')

    def test_listed_report_never_written_is_stale(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = self.vault(temporary)
            result = run('--check', '--json', '--today', '2026-01-09', str(vault))
            self.assertEqual(result.returncode, 3)
            reasons = {r['report']: r['reason'] for r in json.loads(result.stdout)['reports']}
            self.assertEqual(reasons['health'], 'never written')

    def test_sweep_writes_stub_and_never_overwrites_a_summary(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = self.vault(temporary)
            git(vault, 'init', '-q')
            (vault / 'notes').mkdir()
            (vault / 'notes/a.md').write_text('a\n')
            git(vault, 'add', '-A')
            git(vault, 'commit', '-q', '-m', 'work', date='2026-01-05')
            (vault / 'notes/b.md').write_text('b\n')
            git(vault, 'add', '-A')
            git(vault, 'commit', '-q', '-m', 'work', date='2026-01-06')
            (vault / 'log').mkdir()
            summary = vault / 'log/2026-01-06 session summary.md'
            summary.write_text('hand-written\n')
            result = json.loads(run('--sweep', '--json', '--today', '2026-01-08', str(vault)).stdout)
            self.assertEqual(result['written'], ['log/2026-01-05-auto-stub.md'])
            stub = (vault / 'log/2026-01-05-auto-stub.md').read_text()
            self.assertIn('Verification was not run', stub)
            self.assertIn('`notes/a.md`', stub)
            self.assertEqual(summary.read_text(), 'hand-written\n')
            again = json.loads(run('--sweep', '--json', '--today', '2026-01-08', str(vault)).stdout)
            self.assertEqual(again['written'], [], 'the sweep is idempotent')
            # A later hand-written summary supersedes the stub.
            (vault / 'log/2026-01-05 recovered summary.md').write_text('rich\n')
            later = json.loads(run('--sweep', '--json', '--today', '2026-01-08', str(vault)).stdout)
            self.assertEqual(later['superseded'][0]['stub'], 'log/2026-01-05-auto-stub.md')

    def test_heartbeat_commits_with_snapshot_message(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = self.vault(temporary)
            git(vault, 'init', '-q')
            git(vault, 'config', 'user.name', 't')
            git(vault, 'config', 'user.email', 't@example.invalid')
            (vault / 'notes').mkdir()
            (vault / 'notes/a.md').write_text('---\ntitle: a\n---\n# A\n')
            result = run('--json', '--no-push', '--today', '2026-01-09', str(vault))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            record = json.loads(result.stdout)
            self.assertEqual(record['commit']['status'], 'committed')
            subject = subprocess.check_output(['git', '-C', str(vault), 'log', '-1', '--format=%s'], text=True)
            self.assertEqual(subject.strip(), 'auto: daily snapshot 2026-01-09')
            self.assertTrue((vault / '_reports/heartbeat-latest.json').is_file())
            self.assertTrue((vault / '_reports/health-latest.json').is_file())
            second = json.loads(run('--json', '--no-push', '--today', '2026-01-09', str(vault)).stdout)
            self.assertIn(second['commit']['status'], ('clean', 'committed'))

    def test_no_git_vault_skips_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = self.vault(temporary)
            contract = CONTRACT.replace('reports_folder: _reports/',
                                        f'reports_folder: _reports/\ngit_aware: false')
            (vault / 'VAULT.md').write_text(contract + f'''## Archive Policy
```yaml
external_archive: {Path(temporary).as_posix()}/backup
```
''')
            record = json.loads(run('--json', '--no-push', '--today', '2026-01-09', str(vault)).stdout)
            self.assertEqual(record['commit']['status'], 'skipped')
            self.assertIn('git init', record['commit']['reason'])


if __name__ == '__main__':
    unittest.main()
