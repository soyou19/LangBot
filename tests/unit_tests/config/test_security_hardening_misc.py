"""Regression tests for repository-level security defaults."""

from __future__ import annotations

import json
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def _dockerignore_rules() -> list[str]:
    return [
        line.strip()
        for line in (ROOT / '.dockerignore').read_text(encoding='utf-8').splitlines()
        if line.strip() and not line.lstrip().startswith('#')
    ]


def _dockerignored(relative_path: str) -> bool:
    """Evaluate the subset of .dockerignore globs used by this repository."""

    path = relative_path.replace('\\', '/').strip('/')
    ignored = False
    for raw_rule in _dockerignore_rules():
        negated = raw_rule.startswith('!')
        rule = raw_rule[1:] if negated else raw_rule
        pattern = rule.strip().lstrip('/').rstrip('/')
        if pattern.startswith('**/'):
            tail = pattern[3:]
            matched = fnmatchcase(path, pattern) or any(fnmatchcase(part, tail) for part in path.split('/'))
        elif '/' in pattern:
            matched = path == pattern or path.startswith(pattern + '/')
        else:
            root = path.split('/', 1)[0]
            matched = root == pattern or fnmatchcase(root, pattern)
        if matched:
            ignored = not negated
    return ignored


def test_dockerignore_excludes_local_data_and_compose_secrets():
    entries = set(_dockerignore_rules())

    assert {'data/', '.env', 'docker/.env', 'docker/data/'} <= entries
    for path in ('data/langbot.db', '.env', 'docker/.env', 'docker/data/x', 'docker/data/config.yaml', 'web/.env'):
        assert _dockerignored(path), f'{path} must be excluded from the Docker build context'

    for path in (
        '.env.example',
        'web/.env.example',
        'docker/.env.example',
        'sdk/src/langbot_plugin/assets/templates/.env.example.example',
        'sdk/src/langbot_plugin/assets/templates/.gitignore.example',
    ):
        assert not _dockerignored(path), f'{path} must stay in the Docker build context'


def _git_check_ignore(path: str) -> bool:
    result = subprocess.run(
        ['git', '-C', str(ROOT), 'check-ignore', '--no-index', '-q', '--', path],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise AssertionError(f'git check-ignore failed for {path}: {result.stderr.strip()}')
    return result.returncode == 0


def test_gitignore_excludes_local_env_files_but_not_templates():
    for path in ('.env', 'docker/.env', 'sdk/.env', 'plugins/Runner/.env', 'web/.env'):
        assert _git_check_ignore(path), f'{path} must be ignored by git'
    for path in (
        '.env.example',
        'docker/.env.example',
        'web/.env.example',
        'sdk/src/langbot_plugin/assets/templates/.env.example.example',
    ):
        assert not _git_check_ignore(path), f'{path} must stay available as a checked-in template'


def test_config_template_defaults_to_sqlite_and_ships_no_postgres_password():
    template = yaml.safe_load((ROOT / 'src/langbot/templates/config.yaml').read_text(encoding='utf-8'))

    assert template['database']['use'] == 'sqlite'
    assert template['database']['postgresql']['password'] == ''
    assert template['vdb']['use'] == 'chroma'
    assert template['vdb']['pgvector']['password'] == ''


def test_mcp_server_commands_are_pinned_to_exact_versions():
    raw = (ROOT / '.mcp.json').read_text(encoding='utf-8')
    servers = json.loads(raw)['mcpServers']

    assert '@latest' not in raw
    assert servers['shadcn']['args'] == ['shadcn@4.24.1', 'mcp']
    assert servers['sequential-thinking']['args'] == [
        '-y',
        '@modelcontextprotocol/server-sequential-thinking@2.2.1',
    ]
    assert servers['playwright']['args'] == ['-y', '@playwright/mcp@0.0.87']
    assert servers['fetch']['args'] == ['mcp-server-fetch==2026.12.11']
