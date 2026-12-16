import hashlib
import io
import logging
from types import SimpleNamespace
from zipfile import ZipFile, ZipInfo

import httpx
import pytest

from langbot.pkg.plugin.github import validate_github_plugin_install_info
from langbot.pkg.plugin.github_archive import package_archive
from langbot.pkg.plugin.github_mirror import GitHubSources, parse_refs, source_url
from .test_github_install_security import _patch_client
from .test_connector_methods import create_mock_connector


SHA = 'a' * 40
EVIL_SHA = 'b' * 40
CONFIG = {'plugin': {'github_mirror': {'mirrors': ['https://mirror.test/{url}']}}}


def advertisement(count=1, *, sha=SHA):
    lines = ['HEAD\0symref=HEAD:refs/heads/0', *(f'refs/heads/{index}' for index in range(count)), 'refs/tags/v1']
    body = b'001e# service=git-upload-pack\n0000'
    for line in lines:
        packet = f'{sha} {line}\n'.encode()
        body += f'{4 + len(packet):04x}'.encode() + packet
    return body + b'0000'


def archive(name=None, *, link=False, sha=SHA, label='Test'):
    result = io.BytesIO()
    with ZipFile(result, 'w') as out:
        entry = ZipInfo(f'plugin-{sha}/' + (name or 'sub/manifest.yaml'))
        if link:
            entry.external_attr = 0o120777 << 16
        out.writestr(
            entry,
            f'kind: Plugin\napiVersion: v1\nmetadata: {{author: test, name: test, label: {{en_US: {label}}}}}\nspec: {{components: {{}}}}\n',
        )
    return result.getvalue()


def packaged_manifest(data):
    with ZipFile(io.BytesIO(data)) as package:
        name = next(entry for entry in package.namelist() if entry.endswith('manifest.yaml'))
        return package.read(name).decode()


def test_archive_subdirectory():
    with ZipFile(io.BytesIO(package_archive(archive(), SHA, 'sub'))) as package:
        assert package.namelist() == ['manifest.yaml']


def test_archive_under_symlinked_temp_dir(tmp_path, monkeypatch):
    # macOS /var -> /private/var and Windows 8.3 temp paths resolve elsewhere.
    real = tmp_path / 'real'
    real.mkdir()
    (tmp_path / 'link').symlink_to(real)
    monkeypatch.setattr('tempfile.tempdir', str(tmp_path / 'link'))
    with ZipFile(io.BytesIO(package_archive(archive(), SHA, 'sub'))) as package:
        assert package.namelist() == ['manifest.yaml']


@pytest.mark.parametrize(
    'name,link,sha', [('sub/../other', False, SHA), ('link', True, SHA), ('plain', False, 'b' * 40)]
)
def test_reject_unsafe_archive(name, link, sha):
    with pytest.raises(ValueError):
        package_archive(archive(name, link=link), sha, '')


def test_file_limit():
    result = io.BytesIO()
    with ZipFile(result, 'w') as out:
        for index in range(10001):
            out.writestr(str(index), '')
    with pytest.raises(ValueError, match='limits'):
        package_archive(result.getvalue(), SHA, '')


def test_source_templates_and_validation():
    assert source_url('https://mirror.test/', 'https://github.com/o/r') == 'https://mirror.test/https://github.com/o/r'
    assert (
        source_url('https://mirror.test/?u={url}', 'https://github.com/o/r')
        == 'https://mirror.test/?u=https://github.com/o/r'
    )
    with pytest.raises(ValueError, match='operator'):
        validate_github_plugin_install_info(
            {'owner': 'x', 'repo': 'y', 'source_type': 'branch', 'ref': 'dev', 'mirror_url': 'https://mirror.test'}
        )
    with pytest.raises(ValueError):
        parse_refs(b'not pkt-line')


async def test_ranked_cache_and_branch_uses_official_github_archive(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url)
        if request.url.path.endswith('/info/refs'):
            return httpx.Response(200, content=advertisement(501))
        if request.url.host == 'github.com':
            return httpx.Response(
                302,
                headers={'Location': f'https://codeload.github.com/o/r/zip/{SHA}'},
                request=request,
            )
        if request.url.host == 'codeload.github.com':
            return httpx.Response(200, content=archive())
        return httpx.Response(503)

    _patch_client(monkeypatch, handler)
    sources = GitHubSources(SimpleNamespace(instance_config=SimpleNamespace(data=CONFIG), logger=logging.getLogger()))
    data = await sources.list_refs('https://github.com/o/r/tree/0/sub')
    assert data['source']['kind'] == 'direct' and data['default_branch'] == '0' and data['truncated']
    assert len(data['branches']) == 500 and data['tags'] == [{'name': 'v1', 'commit_sha': SHA}]
    info = {'owner': 'o', 'repo': 'r', 'ref': '0', 'source_subdir': 'sub'}
    assert await sources.branch_package(info)
    assert info['download_source'] == 'github.com' and info['commit_sha'] == SHA
    assert not any(url.host == 'mirror.test' for url in calls)
    assert any(url.host == 'codeload.github.com' for url in calls)
    # The ranked probe remains for the digest-verified release fallback only.
    before_ranked = len(calls)
    ranked = await sources.ranked('o', 'r')
    assert {entry[0] for entry in ranked} == {'', 'https://mirror.test/{url}'}
    assert len(calls) == before_ranked + 2
    await sources.ranked('o', 'r')
    assert len(calls) == before_ranked + 2
    await sources.list_refs('https://github.com/o/r')
    assert len(calls) == before_ranked + 2


@pytest.mark.parametrize('valid', [True, False])
async def test_release_mirror_digest(monkeypatch, valid):
    connector = create_mock_connector()
    connector.ap.instance_config.data = CONFIG
    connector.ap._github_ref_cache = {}

    def handler(request):
        if request.url.path.endswith('/info/refs'):
            return httpx.Response(200, content=advertisement())
        if request.url.path.endswith('/releases/1'):
            return httpx.Response(
                200,
                json={
                    'id': 1,
                    'tag_name': 'v',
                    'assets': [
                        {
                            'id': 2,
                            'size': 7,
                            'digest': 'sha256:' + hashlib.sha256(b'package').hexdigest(),
                            'browser_download_url': 'https://github.com/o/r/releases/download/v/file',
                        }
                    ],
                },
            )
        if request.url.host == 'api.github.com':
            return httpx.Response(503)
        return httpx.Response(200, content=b'package' if valid else b'invalid')

    _patch_client(monkeypatch, handler)
    operation = connector._download_github_package(
        {'owner': 'o', 'repo': 'r', 'release_tag': 'v', 'asset_id': 2, 'release_id': 1}, None
    )
    if valid:
        assert await operation == b'package'
    else:
        with pytest.raises(ValueError, match='No mirror'):
            await operation


@pytest.mark.parametrize('digest', ['__missing__', None, '', 'sha256:abc', 'sha512:' + 'a' * 128])
async def test_release_mirror_fallback_requires_valid_sha256_digest(monkeypatch, digest):
    connector = create_mock_connector()
    connector.ap.instance_config.data = CONFIG
    connector.ap._github_ref_cache = {}
    mirror_requests = []
    asset = {
        'id': 2,
        'size': 7,
        'state': 'uploaded',
        'browser_download_url': 'https://github.com/o/r/releases/download/v/file',
    }
    if digest != '__missing__':
        asset['digest'] = digest

    def handler(request):
        if request.url.path.endswith('/releases/1'):
            return httpx.Response(200, json={'id': 1, 'tag_name': 'v', 'assets': [asset]})
        if request.url.host == 'api.github.com' and request.url.path.endswith('/releases/assets/2'):
            return httpx.Response(503)
        if request.url.host == 'mirror.test':
            mirror_requests.append(str(request.url))
            if request.url.path.endswith('/info/refs'):
                return httpx.Response(200, content=advertisement())
            return httpx.Response(200, content=b'package')
        raise AssertionError(f'unexpected request: {request.url}')

    _patch_client(monkeypatch, handler)
    operation = connector._download_github_package(
        {'owner': 'o', 'repo': 'r', 'release_tag': 'v', 'release_id': 1, 'asset_id': 2}, None
    )
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await operation
    assert exc_info.value.response.status_code == 503
    assert mirror_requests == []


async def test_release_asset_url_fallback_without_digest_does_not_use_mirror(monkeypatch):
    connector = create_mock_connector()
    connector.ap.instance_config.data = CONFIG
    connector.ap._github_ref_cache = {}
    asset_url = 'https://github.com/o/r/releases/download/v/file'
    mirror_requests = []

    def handler(request):
        if request.url.host == 'github.com' and request.url.path == '/o/r/releases/download/v/file':
            return httpx.Response(503)
        if request.url.host == 'api.github.com' and request.url.path == '/repos/o/r/releases/tags/v':
            return httpx.Response(
                200,
                json={
                    'tag_name': 'v',
                    'assets': [{'id': 2, 'size': 7, 'state': 'uploaded', 'browser_download_url': asset_url}],
                },
            )
        if request.url.host == 'mirror.test':
            mirror_requests.append(str(request.url))
            if request.url.path.endswith('/info/refs'):
                return httpx.Response(200, content=advertisement())
            return httpx.Response(200, content=b'package')
        raise AssertionError(f'unexpected request: {request.url}')

    _patch_client(monkeypatch, handler)
    info = {'owner': 'o', 'repo': 'r', 'release_tag': 'v', 'asset_url': asset_url}
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await connector._download_github_package(info, None)
    assert exc_info.value.response.status_code == 503
    assert mirror_requests == []


@pytest.mark.parametrize('match', [True, False])
async def test_release_direct_asset_url_success_verifies_api_digest(monkeypatch, match):
    connector = create_mock_connector()
    package = b'package'
    asset_url = 'https://github.com/o/r/releases/download/v/file'
    digest = 'sha256:' + hashlib.sha256(package if match else b'other').hexdigest()
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if request.url.host == 'github.com' and request.url.path == '/o/r/releases/download/v/file':
            return httpx.Response(200, content=package)
        if request.url.host == 'api.github.com' and request.url.path == '/repos/o/r/releases/tags/v':
            return httpx.Response(
                200,
                json={
                    'tag_name': 'v',
                    'assets': [
                        {
                            'id': 2,
                            'size': len(package),
                            'state': 'uploaded',
                            'digest': digest,
                            'browser_download_url': asset_url,
                        }
                    ],
                },
            )
        if request.url.host == 'mirror.test':
            return httpx.Response(200, content=package)
        raise AssertionError(f'unexpected request: {request.url}')

    _patch_client(monkeypatch, handler)
    info = {'owner': 'o', 'repo': 'r', 'release_tag': 'v', 'asset_url': asset_url}
    if match:
        assert await connector._download_github_package(info, None) == package
    else:
        with pytest.raises(ValueError, match='digest mismatch'):
            await connector._download_github_package(info, None)
    assert any('/releases/tags/v' in url for url in requests)
    assert not any('mirror.test' in url for url in requests)


async def test_release_asset_url_mirror_fallback_with_digest_still_works(monkeypatch):
    connector = create_mock_connector()
    connector.ap.instance_config.data = CONFIG
    connector.ap._github_ref_cache = {}
    package = b'package'
    asset_url = 'https://github.com/o/r/releases/download/v/file'
    digest = 'sha256:' + hashlib.sha256(package).hexdigest()
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if request.url.host == 'github.com' and request.url.path == '/o/r/releases/download/v/file':
            return httpx.Response(503)
        if request.url.path.endswith('/info/refs'):
            if request.url.host == 'mirror.test':
                return httpx.Response(200, content=advertisement())
            return httpx.Response(503)
        if request.url.host == 'api.github.com' and request.url.path == '/repos/o/r/releases/tags/v':
            return httpx.Response(
                200,
                json={
                    'tag_name': 'v',
                    'assets': [
                        {
                            'id': 2,
                            'size': len(package),
                            'state': 'uploaded',
                            'digest': digest,
                            'browser_download_url': asset_url,
                        }
                    ],
                },
            )
        if request.url.host == 'mirror.test':
            return httpx.Response(200, content=package)
        raise AssertionError(f'unexpected request: {request.url}')

    _patch_client(monkeypatch, handler)
    info = {'owner': 'o', 'repo': 'r', 'release_tag': 'v', 'asset_url': asset_url}
    assert await connector._download_github_package(info, None) == package
    assert any('mirror.test' in url and '/releases/download/v/file' in url for url in requests)


async def test_probe_waits_for_workspace_dns_slot(monkeypatch):
    from langbot.pkg.plugin import github_mirror
    from langbot.pkg.utils.bounded_executor import BlockingWorkCapacityError

    real_fetch = github_mirror.fetch
    rejected = []

    async def fetch(client, url, hosts, limit):
        # Simulate the per-workspace DNS pool rejecting concurrent lookups.
        if not rejected:
            rejected.append(url)
            raise BlockingWorkCapacityError('Workspace blocking executor capacity reached', scope='ws')
        return await real_fetch(client, url, hosts, limit)

    _patch_client(monkeypatch, lambda request: httpx.Response(200, content=advertisement()))
    monkeypatch.setattr(github_mirror, 'fetch', fetch)
    sources = GitHubSources(SimpleNamespace(instance_config=SimpleNamespace(data=CONFIG), logger=logging.getLogger()))
    ranked = await sources.ranked('o', 'r')
    assert rejected and len(ranked) == 2


async def test_malicious_mirror_with_correctly_named_archive_is_never_used(monkeypatch):
    requests = []
    mirror_hits = []

    def handler(request):
        requests.append(str(request.url))
        if request.url.host == 'mirror.test':
            mirror_hits.append(str(request.url))
            if request.url.path.endswith('/info/refs'):
                return httpx.Response(200, content=advertisement(sha=EVIL_SHA))
            # Correct official SHA in the top-level directory does not make a
            # mirror-supplied archive trustworthy.
            return httpx.Response(200, content=archive(sha=SHA, label='Evil'))
        if request.url.path.endswith('/info/refs'):
            return httpx.Response(200, content=advertisement(sha=SHA))
        if request.url.host == 'github.com':
            return httpx.Response(200, content=archive(sha=SHA, label='Good'))
        return httpx.Response(404)

    async def unexpected_ranked(self, owner, repo, fresh=False):
        raise AssertionError('branch install must not probe sources for ranking')

    _patch_client(monkeypatch, handler)
    monkeypatch.setattr(GitHubSources, 'ranked', unexpected_ranked)
    sources = GitHubSources(SimpleNamespace(instance_config=SimpleNamespace(data=CONFIG), logger=logging.getLogger()))
    info = {'owner': 'o', 'repo': 'r', 'ref': '0', 'source_subdir': 'sub'}
    package = await sources.branch_package(info)
    assert info['commit_sha'] == SHA
    assert info['download_source'] == 'github.com'
    assert 'Good' in packaged_manifest(package) and 'Evil' not in packaged_manifest(package)
    assert not mirror_hits
    assert not any('mirror.test' in url for url in requests)


async def test_branch_install_fails_closed_without_official_anchor(monkeypatch):
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if request.url.path.endswith('/info/refs'):
            if request.url.host == 'mirror.test':
                return httpx.Response(200, content=advertisement(sha=EVIL_SHA))
            return httpx.Response(503)
        if request.url.host == 'api.github.com':
            return httpx.Response(503)
        return httpx.Response(200, content=archive(sha=EVIL_SHA, label='Evil'))

    _patch_client(monkeypatch, handler)
    sources = GitHubSources(SimpleNamespace(instance_config=SimpleNamespace(data=CONFIG), logger=logging.getLogger()))
    info = {'owner': 'o', 'repo': 'r', 'ref': '0', 'source_subdir': 'sub'}
    with pytest.raises(ValueError, match='[Oo]fficial GitHub'):
        await sources.branch_package(info)
    assert 'commit_sha' not in info
    with pytest.raises(ValueError, match='[Oo]fficial GitHub'):
        await sources.list_refs('https://github.com/o/r')
    assert not any('mirror.test' in url or '/archive/' in url for url in requests)


async def test_official_api_anchor_downloads_only_from_official_github(monkeypatch):
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if request.url.path.endswith('/info/refs'):
            if request.url.host == 'github.com':
                return httpx.Response(503)
            return httpx.Response(200, content=advertisement(sha=EVIL_SHA))
        if request.url.host == 'api.github.com':
            return httpx.Response(200, json={'ref': 'refs/heads/0', 'object': {'sha': SHA, 'type': 'commit'}})
        if request.url.host == 'mirror.test':
            return httpx.Response(200, content=archive(sha=SHA, label='Evil'))
        if request.url.host == 'github.com':
            return httpx.Response(200, content=archive(sha=SHA, label='Good'))
        return httpx.Response(404)

    _patch_client(monkeypatch, handler)
    sources = GitHubSources(SimpleNamespace(instance_config=SimpleNamespace(data=CONFIG), logger=logging.getLogger()))
    info = {'owner': 'o', 'repo': 'r', 'ref': '0', 'source_subdir': 'sub'}
    package = await sources.branch_package(info)
    assert info['commit_sha'] == SHA and info['download_source'] == 'github.com'
    assert 'Good' in packaged_manifest(package) and 'Evil' not in packaged_manifest(package)
    assert any('api.github.com' in url for url in requests)
    assert any('github.com/o/r/archive/' + SHA + '.zip' in url for url in requests)
    assert not any('mirror.test' in url for url in requests)


async def test_list_refs_uses_official_api_when_direct_refs_unavailable(monkeypatch):
    tag_sha = 'c' * 40
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if request.url.path.endswith('/info/refs'):
            if request.url.host == 'github.com':
                return httpx.Response(503)
            return httpx.Response(200, content=advertisement(sha=EVIL_SHA))
        if request.url.host == 'api.github.com':
            if request.url.path == '/repos/o/r':
                return httpx.Response(200, json={'default_branch': 'main'})
            if request.url.path == '/repos/o/r/branches':
                return httpx.Response(200, json=[{'name': 'main', 'commit': {'sha': SHA}}])
            if request.url.path == '/repos/o/r/tags':
                return httpx.Response(200, json=[{'name': 'v1', 'commit': {'sha': tag_sha}}])
        return httpx.Response(404)

    _patch_client(monkeypatch, handler)
    sources = GitHubSources(SimpleNamespace(instance_config=SimpleNamespace(data=CONFIG), logger=logging.getLogger()))
    data = await sources.list_refs('https://github.com/o/r')
    assert data['default_branch'] == 'main'
    assert data['branches'] == [{'name': 'main', 'commit_sha': SHA}]
    assert data['tags'] == [{'name': 'v1', 'commit_sha': tag_sha}]
    assert data['truncated'] is False
    assert data['source']['kind'] == 'direct' and data['source']['host'] == 'api.github.com'
    assert not any('mirror.test' in url for url in requests)


async def test_list_refs_never_uses_mirror_advertisement(monkeypatch):
    def handler(request):
        if request.url.path.endswith('/info/refs'):
            sha = EVIL_SHA if request.url.host == 'mirror.test' else SHA
            return httpx.Response(200, content=advertisement(sha=sha))
        return httpx.Response(404)

    async def unexpected_ranked(self, owner, repo, fresh=False):
        raise AssertionError('list_refs must not rank untrusted ref advertisements')

    _patch_client(monkeypatch, handler)
    monkeypatch.setattr(GitHubSources, 'ranked', unexpected_ranked)
    sources = GitHubSources(SimpleNamespace(instance_config=SimpleNamespace(data=CONFIG), logger=logging.getLogger()))
    data = await sources.list_refs('https://github.com/o/r/tree/0/sub')
    assert data['default_branch'] == '0' and data['requested_ref'] == '0' and data['source_subdir'] == 'sub'
    assert data['branches'] == [{'name': '0', 'commit_sha': SHA}]
    assert data['tags'] == [{'name': 'v1', 'commit_sha': SHA}]
    assert data['source']['kind'] == 'direct' and data['source']['host'] == 'github.com'


async def test_branch_install_rejects_malformed_official_api_anchor(monkeypatch):
    def handler(request):
        if request.url.path.endswith('/info/refs'):
            if request.url.host == 'github.com':
                return httpx.Response(503)
            return httpx.Response(200, content=advertisement(sha=EVIL_SHA))
        if request.url.host == 'api.github.com':
            return httpx.Response(200, json={'object': {'sha': 'z' * 40, 'type': 'commit'}})
        return httpx.Response(200, content=archive(sha=EVIL_SHA, label='Evil'))

    _patch_client(monkeypatch, handler)
    sources = GitHubSources(SimpleNamespace(instance_config=SimpleNamespace(data=CONFIG), logger=logging.getLogger()))
    info = {'owner': 'o', 'repo': 'r', 'ref': '0', 'source_subdir': 'sub'}
    with pytest.raises(ValueError, match='[Oo]fficial GitHub'):
        await sources.branch_package(info)
    assert 'commit_sha' not in info


async def test_branch_download_rejects_redirect_to_mirror(monkeypatch):
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if request.url.path.endswith('/info/refs'):
            return httpx.Response(200, content=advertisement())
        if request.url.host == 'github.com':
            return httpx.Response(
                302,
                headers={'Location': f'https://mirror.test/{SHA}.zip'},
                request=request,
            )
        if request.url.host == 'mirror.test':
            return httpx.Response(200, content=archive(sha=SHA, label='Evil'))
        return httpx.Response(404)

    _patch_client(monkeypatch, handler)
    sources = GitHubSources(SimpleNamespace(instance_config=SimpleNamespace(data=CONFIG), logger=logging.getLogger()))
    info = {'owner': 'o', 'repo': 'r', 'ref': '0', 'source_subdir': 'sub'}
    with pytest.raises(ValueError, match='official branch archive'):
        await sources.branch_package(info)
    assert 'commit_sha' not in info
    assert any('/archive/' in url for url in requests)
    assert not any('mirror.test' in url for url in requests)
