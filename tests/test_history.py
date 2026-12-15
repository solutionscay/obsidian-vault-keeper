import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
ROLLOFF = [sys.executable, str(ROOT / 'scripts/rolloff_updates.py')]
APPEND = [sys.executable, str(ROOT / 'scripts/log_append.py')]


def note_text(dates, eol='\n'):
    lines = ['---', 'title: Espresso', '---', '# Espresso', '', 'Body text.', '', '## Updates', '',
             'Newest entries are at the bottom.', '']
    for day in dates:
        lines += [f'### {day} - change on {day}', f'Detail for {day}.', '```', '### 1999-01-01 inside a fence', '```', '']
    lines += ['## Related', '', '- [[Coffee]]', '']
    return eol.join(lines)


def read(path):
    with open(path, encoding='utf-8', newline='') as stream:
        return stream.read()


class RolloffTests(unittest.TestCase):
    def run_rolloff(self, vault, *args):
        result = subprocess.run([*ROLLOFF, str(vault), *args, '--today', '2026-06-30', '--json'],
                                capture_output=True, text=True)
        return result.returncode, json.loads(result.stdout) if result.stdout.strip().startswith('{') else result

    def vault(self, temporary, eol='\n'):
        vault = Path(temporary)
        (vault / 'notes').mkdir()
        dates = ['2026-01-10', '2026-02-10', '2026-03-10', '2026-06-01', '2026-06-20']
        (vault / 'notes/espresso.md').write_bytes(note_text(dates, eol).encode())
        return vault, dates

    def test_plan_writes_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault, _ = self.vault(temporary)
            before = read(vault / 'notes/espresso.md')
            code, result = self.run_rolloff(vault, 'notes/espresso.md', '--days', '60', '--keep-min', '2')
            self.assertEqual(code, 0)
            self.assertEqual((result['results'][0]['keep'], result['results'][0]['move']), (2, 3))
            self.assertEqual(read(vault / 'notes/espresso.md'), before)
            self.assertFalse((vault / 'notes/espresso - updates archive.md').exists())

    def test_apply_moves_entries_verbatim_and_loses_nothing(self):
        for eol in ('\n', '\r\n'):
            with self.subTest(eol=repr(eol)), tempfile.TemporaryDirectory() as temporary:
                vault, dates = self.vault(temporary, eol)
                original = read(vault / 'notes/espresso.md')
                code, result = self.run_rolloff(vault, 'notes/espresso.md', '--days', '60', '--keep-min', '2', '--apply')
                self.assertEqual(code, 0, result)
                live = read(vault / 'notes/espresso.md')
                archive = read(vault / 'notes/espresso - updates archive.md')
                for day in dates[:3]:
                    self.assertNotIn(f'### {day}', live)
                    self.assertIn(f'### {day} - change on {day}{eol}Detail for {day}.', archive)
                for day in dates[3:]:
                    self.assertIn(f'### {day}', live)
                self.assertIn('> Older updates: [[espresso - updates archive]]', live)
                self.assertEqual(live.count('### 1999-01-01 inside a fence'), 2, 'fenced headings stay inside their entry')
                self.assertTrue(live.endswith(f'## Related{eol}{eol}- [[Coffee]]{eol}'))
                self.assertTrue(live.startswith(original[:original.index('## Updates')]))
                # Every original line survives in exactly one of the two files.
                for line in original.split(eol):
                    if line.startswith('### 2026'):
                        self.assertEqual((line in live) + (line in archive), 1, line)
                if eol == '\r\n':
                    self.assertNotIn('\n', live.replace('\r\n', ''))

    def test_second_run_appends_to_the_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault, _ = self.vault(temporary)
            self.run_rolloff(vault, 'notes/espresso.md', '--days', '150', '--keep-min', '1', '--apply')
            first = read(vault / 'notes/espresso - updates archive.md')
            self.run_rolloff(vault, 'notes/espresso.md', '--days', '20', '--keep-min', '1', '--apply')
            second = read(vault / 'notes/espresso - updates archive.md')
            self.assertTrue(second.startswith(first), 'the archive is append-only')
            live = read(vault / 'notes/espresso.md')
            self.assertEqual(live.count('> Older updates:'), 1)
            self.assertIn('### 2026-06-20', live)

    def test_refuses_note_without_single_updates_heading(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = Path(temporary)
            (vault / 'a.md').write_text('# A\n\nNo log here.\n')
            code, result = self.run_rolloff(vault, 'a.md')
            self.assertEqual(code, 3)
            self.assertEqual(result['results'][0]['status'], 'refused')

    def test_scan_finds_large_notes_and_skips_excluded(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault, dates = self.vault(temporary)
            (vault / 'private').mkdir()
            (vault / 'private/big.md').write_text(note_text(dates))
            (vault / 'VAULT.md').write_text('## Agent Behavior\n```yaml\nrolloff_min_bytes: 10\n```\n'
                                            '## Exclusions\n```yaml\nexcluded_paths:\n  - private/\n```\n')
            code, result = self.run_rolloff(vault, '--scan', '--days', '60', '--keep-min', '2')
            self.assertEqual([r['note'] for r in result['results']], ['notes/espresso.md'])


class AppendTests(unittest.TestCase):
    def test_append_creates_and_keeps_prefix(self):
        with tempfile.TemporaryDirectory() as temporary:
            note = Path(temporary) / 'log/shared.md'
            first = subprocess.run([*APPEND, str(note), '--text', '### one', '--create-header', '# Shared log'],
                                   capture_output=True, text=True)
            self.assertEqual(first.returncode, 0, first.stderr)
            before = note.read_bytes()
            subprocess.run([*APPEND, str(note), '--text', '### two'], check=True, capture_output=True)
            self.assertTrue(note.read_bytes().startswith(before))
            self.assertEqual(note.read_text(), '# Shared log\n\n### one\n\n### two\n')

    def test_concurrent_writers_lose_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            note = Path(temporary) / 'shared.md'
            def write(n):
                subprocess.run([*APPEND, str(note), '--text', f'### entry {n}'], check=True, capture_output=True)
            threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            text = note.read_text()
            self.assertEqual(sorted(l for l in text.splitlines() if l), sorted(f'### entry {n}' for n in range(8)))
            self.assertFalse(Path(str(note) + '.lock').exists())

    def test_contract_refuses_read_only_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = Path(temporary)
            (vault / 'VAULT.md').write_text('## Exclusions\n```yaml\nread_only_paths:\n  - locked/\n```\n')
            result = subprocess.run([*APPEND, str(vault / 'locked/log.md'), '--text', 'x', '--vault', str(vault)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertFalse((vault / 'locked/log.md').exists())

    def test_held_lock_times_out_loudly(self):
        with tempfile.TemporaryDirectory() as temporary:
            note = Path(temporary) / 'shared.md'
            Path(str(note) + '.lock').write_text('other\n')
            result = subprocess.run([*APPEND, str(note), '--text', 'x', '--wait', '0.3'], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('held by another writer', result.stderr)
            self.assertFalse(note.exists())


if __name__ == '__main__':
    unittest.main()
