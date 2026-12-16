"""Keep the beginner Docker guide portable, short, and ordered."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DockerDeploymentFlowTests(unittest.TestCase):
    def test_all_locales_follow_one_setup_path(self):
        for locale in ('zh', 'en', 'ja'):
            with self.subTest(locale=locale):
                text = (
                    (ROOT / locale / 'deploy/langbot/docker.mdx').read_text(encoding='utf-8').split('\n## Beta', 1)[0]
                )
                headings = re.findall(r'^## (\d+)\. .+$', text, re.MULTILINE)
                self.assertEqual(headings, ['1', '2', '3', '4'])
                download = 'git clone https://github.com/langbot-app/LangBot\ncd LangBot/docker'
                start = 'docker compose --profile default up -d'
                mirror = 'docker.langbot.app/langbot-public/rockchin/langbot:latest'
                self.assertIn(download, text)
                self.assertEqual(text.count(start), 1)
                self.assertLess(text.index(download), text.index(mirror))
                self.assertLess(text.index(mirror), text.index(start))
                self.assertLess(text.index(start), text.index('http://localhost:5300'))
                self.assertLess(text.index('`/root`'), text.index(download))
                self.assertIn('`/etc`', text)
                for removed in ('seekdb', 'langbot_box_root', 'openssl', '<accordion'):
                    self.assertNotIn(removed, text.lower())
                self.assertIn('.env', text)
                for variable in (
                    'LANGBOT_PLUGIN_RUNTIME_CONTROL_TOKEN',
                    'LANGBOT_BOX_CONTROL_TOKEN',
                ):
                    self.assertIn(variable, text)
                    self.assertLess(text.index(variable), text.index(start))

    def test_common_commands_are_editable_and_not_linux_only(self):
        for locale in ('zh', 'en', 'ja'):
            with self.subTest(locale=locale):
                text = (
                    (ROOT / locale / 'deploy/langbot/docker.mdx').read_text(encoding='utf-8').split('\n## Beta', 1)[0]
                )
                for platform in ('Windows', 'macOS', 'Linux', 'PowerShell', 'Docker Desktop'):
                    self.assertIn(platform, text)
                commands = re.findall(r'```bash\n(.*?)\n```', text, re.DOTALL)
                self.assertEqual(
                    commands,
                    [
                        'git clone https://github.com/langbot-app/LangBot\ncd LangBot/docker',
                        'docker compose --profile default up -d',
                    ],
                )
                for nonportable in ('&&', 'cd /opt', 'export ', 'sudo '):
                    self.assertNotIn(nonportable, '\n'.join(commands))
                self.assertLess(text.index('<Note>'), text.index('docker compose --profile default up -d'))
                for target in ('usage/models/readme', 'usage/platforms/readme'):
                    self.assertIn(f'/{locale}/{target}', text)

    def test_readme_quickstarts_require_docker_env_tokens(self):
        repo_root = ROOT.parent
        variables = (
            'LANGBOT_PLUGIN_RUNTIME_CONTROL_TOKEN',
            'LANGBOT_BOX_CONTROL_TOKEN',
        )
        readmes = sorted(repo_root.glob('README*.md'))
        checked = 0
        for path in readmes:
            text = path.read_text(encoding='utf-8')
            start = 'docker compose --profile default up -d'
            if start not in text:
                continue
            checked += 1
            with self.subTest(readme=path.name):
                self.assertIn('LangBot/docker/.env', text)
                self.assertLess(text.index('LangBot/docker/.env'), text.index(start))
                for variable in variables:
                    self.assertIn(variable, text)
                    self.assertLess(text.index(variable), text.index(start))
        self.assertGreaterEqual(checked, 11)

    def test_update_guides_state_docker_env_precondition(self):
        variables = (
            'LANGBOT_PLUGIN_RUNTIME_CONTROL_TOKEN',
            'LANGBOT_BOX_CONTROL_TOKEN',
        )
        for locale in ('zh', 'en', 'ja'):
            with self.subTest(locale=locale):
                text = (ROOT / locale / 'deploy/update.mdx').read_text(encoding='utf-8')
                start = 'docker compose up --force-recreate --pull always -d'
                self.assertIn('docker/.env', text)
                self.assertLess(text.index('docker/.env'), text.index(start))
                for variable in variables:
                    self.assertIn(variable, text)
                    self.assertLess(text.index(variable), text.index(start))


if __name__ == '__main__':
    unittest.main()
