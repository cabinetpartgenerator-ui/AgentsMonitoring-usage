import json
from pathlib import Path
import tempfile
import unittest

from agentsmon import config, plugins


class UsageDefault(unittest.TestCase):
    def test_usage_plugin_is_enabled_for_new_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config.load(Path(tmp) / 'config.json')

        self.assertEqual(cfg['usage_plugin'], {'auto': True})
        data = plugins.Manager(cfg).collect([{'name': 'codex', 'kind': 'codex', 'label': 'Codex'}])
        self.assertIn({'id': 'usage:limits', 'title': 'Usage'}, data['columns'])
        self.assertIn({'row_id': 'codex', 'cells': {'usage:limits': {
            'text': 'No usage source', 'title': 'No supported usage snapshot for Codex; no quota was inferred',
            'tone': 'muted'}}}, data['patches'])

    def test_legacy_null_usage_setting_migrates_to_enabled_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'usage_plugin': None}))
            cfg = config.load(path)

        self.assertEqual(cfg['usage_plugin'], {'auto': True})
        self.assertIn('usage', {plugin.id for plugin in plugins.discover(cfg)})

    def test_usage_can_be_explicitly_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'usage_plugin': False}))
            cfg = config.load(path)

        self.assertIs(cfg['usage_plugin'], False)
        self.assertNotIn('usage', {plugin.id for plugin in plugins.discover(cfg)})


if __name__ == '__main__':
    unittest.main()
