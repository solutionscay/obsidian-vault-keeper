import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
READBACK = [sys.executable, str(ROOT / 'scripts/merge_readback.py')]

DUPLICATE = '''---
title: Pour Over Basics
tags: [coffee, brewing]
---
# Pour Over Basics

A 1:16 ratio of coffee to water is a common starting point for pour over.

- Bloom the grounds with twice their weight in water for 30 seconds.
- Keep the kettle just off the boil, around 94 C.

| Grind | Time |
|---|---|
| medium-fine | 3:00 |

```
total_water = coffee_grams * 16
```

See [[Water Chemistry]] and https://example.com/brew-guide for more.
'''

PRIMARY_COMPLETE = '''---
title: Pour Over
aliases: [Pour Over Basics]
tags: [coffee, brewing, method]
---
# Pour Over

A 1:16 ratio of coffee to water is a common starting point for pour over.

## Steps
- Bloom the grounds with twice their weight in water for 30 seconds.
- Keep the kettle just off the boil, around 94 C.

| Grind | Time |
|---|---|
| medium-fine | 3:00 |

```
total_water = coffee_grams * 16
```

Related: [[Water Chemistry]], https://example.com/brew-guide
'''


class MergeReadbackTests(unittest.TestCase):
    def vault(self, temporary, primary):
        vault = Path(temporary)
        (vault / 'notes').mkdir()
        (vault / 'notes/pour-over-basics.md').write_text(DUPLICATE)
        (vault / 'notes/pour-over.md').write_text(primary)
        return vault

    def run_readback(self, vault, *extra):
        result = subprocess.run([*READBACK, str(vault), 'notes/pour-over-basics.md', 'notes/pour-over.md',
                                 '--json', *extra], capture_output=True, text=True, encoding='utf-8')
        return result.returncode, json.loads(result.stdout)

    def statuses(self, result):
        return {(u['kind'], u['status']) for u in result['units']}

    def test_complete_merge_passes(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = self.vault(temporary, PRIMARY_COMPLETE.replace('aliases: [Pour Over Basics]',
                                                                   'aliases: [Pour Over Basics, pour-over-basics]'))
            code, result = self.run_readback(vault)
            self.assertEqual((code, result['status']), (0, 'COMPLETE'), result)
            self.assertEqual({u['kind'] for u in result['units']},
                             {'paragraph', 'item', 'row', 'code', 'link', 'url', 'tag', 'alias'})

    def test_dropped_units_are_named(self):
        with tempfile.TemporaryDirectory() as temporary:
            primary = (PRIMARY_COMPLETE.replace('- Keep the kettle just off the boil, around 94 C.\n', '')
                       .replace('[[Water Chemistry]], ', '').replace('coffee, brewing, method', 'coffee'))
            vault = self.vault(temporary, primary)
            code, result = self.run_readback(vault)
            self.assertEqual((code, result['status']), (1, 'INCOMPLETE'))
            missing = {(u['kind'], u['text']) for u in result['units'] if u['status'] == 'missing'}
            self.assertIn(('item', '- Keep the kettle just off the boil, around 94 C.'), missing)
            self.assertIn(('link', '[[Water Chemistry]]'), missing)
            self.assertIn(('tag', 'brewing'), missing)
            self.assertIn(('alias', 'pour-over-basics'), missing)

    def test_reworded_unit_is_flagged_for_review_not_missing(self):
        with tempfile.TemporaryDirectory() as temporary:
            primary = PRIMARY_COMPLETE.replace(
                'A 1:16 ratio of coffee to water is a common starting point for pour over.',
                'For pour over, a common starting point is a ratio of coffee to water of 1:16.')
            primary = primary.replace('aliases: [Pour Over Basics]', 'aliases: [Pour Over Basics, pour-over-basics]')
            code, result = self.run_readback(self.vault(temporary, primary))
            self.assertEqual((code, result['status']), (0, 'REVIEW'))
            self.assertIn(('paragraph', 'reworded'), self.statuses(result))

    def test_carry_preserves_missing_units_in_the_primary(self):
        with tempfile.TemporaryDirectory() as temporary:
            primary = PRIMARY_COMPLETE.replace('- Keep the kettle just off the boil, around 94 C.\n', '')
            primary = primary.replace('aliases: [Pour Over Basics]', 'aliases: [Pour Over Basics, pour-over-basics]')
            vault = self.vault(temporary, primary)
            before = (vault / 'notes/pour-over.md').read_text()
            code, result = self.run_readback(vault, '--carry')
            self.assertEqual((code, result['carried']), (0, 1), result)
            after = (vault / 'notes/pour-over.md').read_text()
            self.assertTrue(after.startswith(before), 'carry only appends')
            self.assertIn('## Carried from [[pour-over-basics]] [NEEDS READBACK]', after)
            self.assertIn('- Keep the kettle just off the boil, around 94 C.', after)

    def test_also_destination_counts(self):
        with tempfile.TemporaryDirectory() as temporary:
            primary = PRIMARY_COMPLETE.replace('| Grind | Time |\n|---|---|\n| medium-fine | 3:00 |\n', '')
            primary = primary.replace('aliases: [Pour Over Basics]', 'aliases: [Pour Over Basics, pour-over-basics]')
            vault = self.vault(temporary, primary)
            (vault / 'notes/grind-chart.md').write_text('| Grind | Time |\n|---|---|\n| medium-fine | 3:00 |\n')
            code, _ = self.run_readback(vault)
            self.assertEqual(code, 1)
            code, result = self.run_readback(vault, '--also', 'notes/grind-chart.md')
            self.assertEqual((code, result['status']), (0, 'COMPLETE'))

    def test_read_only_primary_is_never_written(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = self.vault(temporary, '# Pour Over\n')
            (vault / 'VAULT.md').write_text('## Exclusions\n```yaml\nread_only_paths:\n  - notes/\n```\n')
            result = subprocess.run([*READBACK, str(vault), 'notes/pour-over-basics.md', 'notes/pour-over.md', '--carry'],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertEqual((vault / 'notes/pour-over.md').read_text(), '# Pour Over\n')


if __name__ == '__main__':
    unittest.main()
