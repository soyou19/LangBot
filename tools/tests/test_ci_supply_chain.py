"""Regression checks for CI action pinning, Dependabot and download integrity."""

from collections import Counter
from pathlib import Path
import re
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
GITHUB = ROOT / '.github'
PINNED_ACTION = re.compile(r'^[^@\s]+@[0-9a-f]{40}$')
USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*['\"]?([^'\"\s#]+)['\"]?\s*(?:#\s*(.*?))?\s*$")
VERSION_COMMENT = re.compile(r'^(?:v\d+(?:\.\d+)*|stable)$')

# Workflows that can read release/publish/write credentials or run on privileged events.
SENSITIVE_WORKFLOWS = (
    'cla.yml',
    'publish-to-pypi.yml',
    'sdk-publish.yml',
    'build-docker-image.yml',
    'build-dev-image.yaml',
    'build-fnos-fpk.yaml',
    'run-tests.yml',
)

UV_FNOS_SHA256 = {
    'x86_64': 'ec7a99cd05e0cd7f80243f135ce1361c76835cb0ee60055d14d20eba8eba1460',
    'aarch64': 'c36fe17937ff6bd16dc42fc13854b5465999fcab2efe0af559381e945e3c6001',
}
FNPACK_SHA256 = '54b97fa7b70968c4d05c79840f5daeff508957d0bb2062fdb0376d00d9615c93'
NSJAIL_COMMIT = 'f78475530b46d0186111a9096b30725f816b55fe'


def _yaml_files() -> list[Path]:
    files = [path for path in (GITHUB / 'workflows').iterdir() if path.suffix in {'.yml', '.yaml'}]
    files.extend((GITHUB / 'actions').glob('*/action.y*ml'))
    return sorted(files)


def _document(path: Path):
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def _uses_values(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == 'uses':
                yield value
            else:
                yield from _uses_values(value)
    elif isinstance(node, list):
        for item in node:
            yield from _uses_values(item)


def _external_refs(path: Path) -> list[str]:
    refs = []
    for value in _uses_values(_document(path)):
        if not isinstance(value, str):
            raise AssertionError(f'{path}: uses value is not a string: {value!r}')
        if value.startswith('./'):
            continue
        refs.append(value)
    return refs


class ActionPinningTests(unittest.TestCase):
    def test_workflow_and_action_yaml_is_valid(self):
        paths = _yaml_files()
        self.assertGreater(len(paths), 40)
        for path in paths:
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertIsInstance(_document(path), dict)
        self.assertEqual(_document(GITHUB / 'dependabot.yml')['version'], 2)

    def test_every_external_action_is_pinned_and_comments_the_version(self):
        raw_refs: Counter[str] = Counter()
        parsed_refs: Counter[str] = Counter()
        for path in _yaml_files():
            with self.subTest(path=path.relative_to(ROOT)):
                for ref in _external_refs(path):
                    self.assertRegex(ref, PINNED_ACTION, f'{path}: unpinned action {ref!r}')
                    parsed_refs[ref] += 1
                for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1):
                    match = USES_LINE.match(line)
                    if not match:
                        continue
                    ref, comment = match.group(1), match.group(2)
                    if ref.startswith('./'):
                        continue
                    self.assertRegex(ref, PINNED_ACTION, f'{path}:{number}: unpinned action {ref!r}')
                    self.assertIsNotNone(comment, f'{path}:{number}: missing version comment')
                    self.assertRegex(comment or '', VERSION_COMMENT, f'{path}:{number}: unexpected version comment')
                    raw_refs[ref] += 1
        self.assertEqual(raw_refs, parsed_refs)
        self.assertGreaterEqual(sum(parsed_refs.values()), 271)

    def test_sensitive_workflows_only_use_sha_pinned_actions(self):
        for name in SENSITIVE_WORKFLOWS:
            path = GITHUB / 'workflows' / name
            with self.subTest(workflow=name):
                refs = _external_refs(path)
                self.assertTrue(refs, f'{name} no longer uses any external action')
                for ref in refs:
                    self.assertRegex(ref, PINNED_ACTION, f'{name}: unpinned action {ref!r}')

    def test_every_setup_uv_step_pins_the_uv_version(self):
        seen = 0
        for path in _yaml_files():

            def walk(node):
                nonlocal seen
                if isinstance(node, dict):
                    uses = node.get('uses')
                    if isinstance(uses, str) and uses.startswith('astral-sh/setup-uv@'):
                        seen += 1
                        with self.subTest(path=path.relative_to(ROOT)):
                            self.assertEqual(
                                (node.get('with') or {}).get('version'),
                                '0.13.5',
                                f'{path}: setup-uv step must pin version 0.13.5',
                            )
                    for value in node.values():
                        walk(value)
                elif isinstance(node, list):
                    for item in node:
                        walk(item)

            walk(_document(path))
        self.assertGreaterEqual(seen, 50)

    def test_dependabot_covers_actions_docker_and_npm(self):
        config = _document(GITHUB / 'dependabot.yml')
        entries = config['updates']
        pairs = set()
        for entry in entries:
            directories = entry.get('directories') or [entry['directory']]
            pairs.update((entry['package-ecosystem'], directory) for directory in directories)
        required = {
            ('uv', '/'),
            ('uv', '/plugins/Runner'),
            ('uv', '/plugins/Runner/LocalAgent'),
            ('github-actions', '/'),
            ('github-actions', '/.github/actions/*/'),
            ('docker', '/'),
            ('docker', '/renderer'),
            ('docker-compose', '/docker'),
            ('npm', '/web'),
            ('npm', '/docs'),
            ('npm', '/desktop'),
            ('npm', '/skills'),
        }
        self.assertTrue(required <= pairs, sorted(required - pairs))
        for entry in entries:
            directories = entry.get('directories') or [entry['directory']]
            self.assertTrue(all(directory.startswith('/') for directory in directories))
            self.assertIn(entry['schedule']['interval'], {'daily', 'weekly', 'monthly'})
        pip_entries = [entry for entry in entries if entry['package-ecosystem'] == 'pip']
        self.assertTrue(all('allow' not in entry for entry in pip_entries))

    def test_dependabot_entries_point_to_matching_manifests(self):
        entries = _document(GITHUB / 'dependabot.yml')['updates']
        for entry in entries:
            ecosystem = entry['package-ecosystem']
            directories = entry.get('directories') or [entry['directory']]
            for directory in directories:
                with self.subTest(ecosystem=ecosystem, directory=directory):
                    if ecosystem == 'github-actions':
                        if directory == '/':
                            matches = list((GITHUB / 'workflows').glob('*.y*ml'))
                        else:
                            matches = list(ROOT.glob(f'{directory.strip("/")}/action.y*ml'))
                        self.assertTrue(matches, f'{directory} has no GitHub Actions workflow/action file')
                        continue

                    base = ROOT / directory.lstrip('/')
                    self.assertTrue(base.is_dir(), f'{directory} does not exist')
                    if ecosystem == 'uv':
                        matched = all((base / name).is_file() for name in ('pyproject.toml', 'uv.lock'))
                    elif ecosystem == 'docker':
                        matched = (base / 'Dockerfile').is_file()
                    elif ecosystem == 'docker-compose':
                        matched = any(
                            (base / name).is_file()
                            for name in ('docker-compose.yml', 'docker-compose.yaml', 'compose.yml', 'compose.yaml')
                        )
                    elif ecosystem == 'npm':
                        matched = (base / 'package.json').is_file()
                    else:
                        self.fail(f'unexpected Dependabot ecosystem: {ecosystem}')
                    self.assertTrue(matched, f'{directory} has no manifest for {ecosystem}')

    def test_fnos_uv_downloads_are_verified_against_official_checksums(self):
        script = (ROOT / 'packaging/fnos/build.sh').read_text(encoding='utf-8')
        self.assertIn('UV_VERSION="0.12.9"', script)
        for arch, sha256 in UV_FNOS_SHA256.items():
            self.assertRegex(
                script,
                rf'\s+{re.escape(arch)}\)\s+uv_sha256="{sha256}"\s+;;',
                f'missing official uv checksum for {arch}',
            )
        self.assertIn('echo "${uv_sha256}  ${tmp}/uv.tar.gz" | sha256sum -c -', script)

    def test_fnos_fnpack_download_is_verified(self):
        workflow = (GITHUB / 'workflows/build-fnos-fpk.yaml').read_text(encoding='utf-8')
        self.assertIn(f'FNPACK_SHA256={FNPACK_SHA256}', workflow)
        self.assertIn('https://static2.fnnas.com/fnpack/fnpack-1.2.3-linux-amd64', workflow)
        self.assertIn('echo "${FNPACK_SHA256}  /usr/local/bin/fnpack" | sha256sum -c -', workflow)
        self.assertIn('pip install pillow==13.0.0', workflow)

    def test_dockerfile_build_inputs_are_pinned(self):
        dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
        self.assertIn(f'ARG NSJAIL_COMMIT={NSJAIL_COMMIT}', dockerfile)
        self.assertIn('git -C /nsjail fetch -q --depth 1 origin "${NSJAIL_COMMIT}"', dockerfile)
        self.assertNotIn('NSJAIL_VERSION', dockerfile)
        self.assertIn('python -m pip install --no-cache-dir uv==0.13.5', dockerfile)
        publish = (GITHUB / 'workflows/publish-to-pypi.yml').read_text(encoding='utf-8')
        self.assertNotIn('version: "latest"', publish)
        self.assertIn('version: "0.13.5"', publish)


if __name__ == '__main__':
    unittest.main()
