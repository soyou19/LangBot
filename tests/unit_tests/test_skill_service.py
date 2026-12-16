import io
from types import SimpleNamespace
from unittest.mock import AsyncMock
import zipfile

import httpx
import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.skill import SkillService
from langbot.pkg.skill.repository import SkillRepository


_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)


def _workspace_service():
    return SimpleNamespace(get_execution_binding=AsyncMock(return_value=_CONTEXT))


class TestSkillRepositoryBoundary:
    """Skill management and reads remain available without Box execution."""

    @staticmethod
    def _ap_with_repository():
        repository = SimpleNamespace(
            list_skills=AsyncMock(
                return_value=[
                    {
                        'name': 'x',
                        'instructions': 'Do work',
                        'metadata': {'license': 'Apache-2.0'},
                    }
                ]
            ),
            get_skill=AsyncMock(return_value={'name': 'x', 'instructions': 'Do work', 'revision': 'sha256:x'}),
            create_skill=AsyncMock(return_value={'name': 'x', 'instructions': 'Do work', 'revision': 'sha256:v1'}),
            update_skill=AsyncMock(return_value={'name': 'x', 'instructions': 'Updated', 'revision': 'sha256:v2'}),
            delete_skill=AsyncMock(),
            read_skill_file=AsyncMock(return_value={'path': 'a.txt', 'content': 'hello'}),
            write_skill_file=AsyncMock(return_value={'path': 'a.txt', 'revision': 'sha256:v3'}),
        )
        return SimpleNamespace(
            skill_mgr=SimpleNamespace(reload_skills=AsyncMock()),
            workspace_service=_workspace_service(),
            box_service=SimpleNamespace(available=False, enabled=False),
            skill_repository=repository,
        )

    @pytest.mark.asyncio
    async def test_list_and_read_work_when_box_disabled(self):
        ap = self._ap_with_repository()
        service = SkillService(ap)

        assert await service.list_skills(_CONTEXT) == [
            {
                'name': 'x',
                'metadata': {'license': 'Apache-2.0'},
                'instructions': 'Do work',
            }
        ]
        assert await service.read_skill_file(_CONTEXT, 'x', 'a.txt') == {
            'path': 'a.txt',
            'content': 'hello',
        }
        ap.skill_repository.read_skill_file.assert_awaited_once_with(_CONTEXT, 'x', 'a.txt')

    @pytest.mark.asyncio
    async def test_create_update_and_write_work_when_box_disabled(self):
        ap = self._ap_with_repository()
        service = SkillService(ap)

        await service.create_skill(_CONTEXT, {'name': 'x'})
        await service.update_skill(
            _CONTEXT,
            'x',
            {'instructions': 'Updated', 'base_revision': 'sha256:v1'},
        )
        await service.write_skill_file(
            _CONTEXT,
            'x',
            'a.txt',
            'hello',
            base_revision='sha256:v2',
        )

        ap.skill_repository.create_skill.assert_awaited_once_with(_CONTEXT, {'name': 'x'})
        ap.skill_repository.update_skill.assert_awaited_once_with(
            _CONTEXT,
            'x',
            {'instructions': 'Updated'},
            base_revision='sha256:v1',
        )
        ap.skill_repository.write_skill_file.assert_awaited_once_with(
            _CONTEXT,
            'x',
            'a.txt',
            'hello',
            base_revision='sha256:v2',
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize('payload', [None, [], 'x', 123])
    async def test_create_and_update_reject_non_object_payloads(self, payload):
        service = SkillService(self._ap_with_repository())

        with pytest.raises(ValueError, match='JSON object required'):
            await service.create_skill(_CONTEXT, payload)
        with pytest.raises(ValueError, match='JSON object required'):
            await service.update_skill(_CONTEXT, 'x', payload)

    @pytest.mark.asyncio
    async def test_get_skill_returns_repository_revision(self):
        ap = self._ap_with_repository()
        service = SkillService(ap)

        skill = await service.get_skill(_CONTEXT, 'x')

        assert skill['revision'] == 'sha256:x'
        ap.skill_repository.get_skill.assert_awaited_once_with(_CONTEXT, 'x')

    @pytest.mark.asyncio
    async def test_missing_repository_is_explicit(self):
        service = SkillService(
            SimpleNamespace(
                skill_mgr=SimpleNamespace(reload_skills=AsyncMock()),
                workspace_service=_workspace_service(),
            )
        )
        with pytest.raises(ValueError, match='repository is not initialised'):
            await service.create_skill(_CONTEXT, {'name': 'x'})


class TestGithubSkillArchiveLimits:
    @staticmethod
    def _service() -> SkillService:
        return SkillService(SimpleNamespace())

    @pytest.mark.asyncio
    async def test_download_rejects_declared_oversized_archive(self, monkeypatch):
        import langbot.pkg.api.http.service.skill as skill_module

        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={'content-length': str(10 * 1024 * 1024 + 1)},
                content=b'',
                request=request,
            )

        monkeypatch.setattr(
            skill_module.httpx,
            'AsyncClient',
            lambda **_kwargs: real_client(transport=httpx.MockTransport(handler)),
        )

        with pytest.raises(ValueError, match='compressed size limit'):
            await self._service()._download_github_asset('https://codeload.github.com/o/r/zip/main')

    def test_copy_rejects_high_compression_ratio_before_extracting(self):
        source_buffer = io.BytesIO()
        with zipfile.ZipFile(source_buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('repo-main/skill/SKILL.md', b'---\nname: safe\n---\n')
            archive.writestr('repo-main/skill/bomb.bin', b'0' * (1024 * 1024))

        source_buffer.seek(0)
        target_buffer = io.BytesIO()
        with (
            zipfile.ZipFile(source_buffer, 'r') as source_zip,
            zipfile.ZipFile(target_buffer, 'w', zipfile.ZIP_DEFLATED) as target_zip,
        ):
            with pytest.raises(ValueError, match='compression-ratio limit'):
                self._service()._copy_github_skill_directory_to_zip(
                    source_zip,
                    target_zip,
                    'repo-main/skill',
                    'safe',
                )


class TestGithubSkillUrlHardening:
    @staticmethod
    def _service() -> SkillService:
        return SkillService(SimpleNamespace())

    @pytest.mark.parametrize(
        ('url', 'ref', 'file_path'),
        [
            (
                'https://github.com/langbot-app/LangBot/blob/master/skills/skills/langbot-mcp-ops/SKILL.md',
                'master',
                'skills/skills/langbot-mcp-ops/SKILL.md',
            ),
            (
                'https://raw.githubusercontent.com/langbot-app/LangBot/master/skills/skills/langbot-mcp-ops/SKILL.md',
                'master',
                'skills/skills/langbot-mcp-ops/SKILL.md',
            ),
            (
                'https://github.com/langbot-app/LangBot/blob/v1.2.3/%E4%B8%AD%E6%96%87/SKILL.md',
                'v1.2.3',
                '中文/SKILL.md',
            ),
        ],
    )
    def test_parse_github_skill_md_url_accepts_normal_urls(self, url, ref, file_path):
        info = self._service()._parse_github_skill_md_url(url, owner='langbot-app', repo='LangBot')

        assert info['ref'] == ref
        assert info['file_path'] == file_path

    @pytest.mark.parametrize(
        'url',
        [
            'https://github.com/langbot-app/LangBot/blob/master/%2e%2e/%2e%2e/other/SKILL.md',
            'https://github.com/langbot-app/LangBot/blob/master/%2E%2E/%2E%2E/other/SKILL.md',
            'https://github.com/langbot-app/LangBot/blob/master/%252e%252e/%252e%252e/other/SKILL.md',
            'https://github.com/langbot-app/LangBot/blob/master/../other/SKILL.md',
            'https://github.com/langbot-app/LangBot/blob/master%2F..%2F..%2Fother/SKILL.md',
            'https://github.com/langbot-app/LangBot/blob/master/..%2F..%2Fother/SKILL.md',
            'https://github.com/langbot-app/LangBot/blob/master/%2e%2e%2fSKILL.md',
            'https://raw.githubusercontent.com/langbot-app/LangBot/main%2F..%2F..%2Fother/SKILL.md',
        ],
    )
    def test_parse_github_skill_md_url_rejects_encoded_traversal(self, url):
        with pytest.raises(ValueError):
            self._service()._parse_github_skill_md_url(url, owner='langbot-app', repo='LangBot')

    def test_parse_github_skill_md_url_rejects_wrong_repo(self):
        with pytest.raises(ValueError, match='requested owner/repo'):
            self._service()._parse_github_skill_md_url(
                'https://github.com/attacker/LangBot/blob/master/SKILL.md',
                owner='langbot-app',
                repo='LangBot',
            )

    @pytest.mark.parametrize(
        'url',
        [
            'https://github.com/langbot-app/LangBot/releases/download/v1.0.0/demo.zip',
            'https://github.com/langbot-app/LangBot/releases/download/v1.0.0/demo%20file.zip',
            'https://github.com/langbot-app/LangBot/archive/refs/tags/v1.0.0.zip',
            'https://codeload.github.com/langbot-app/LangBot/zip/refs/tags/v1.0.0',
        ],
    )
    def test_validate_github_asset_url_accepts_normal_urls(self, url):
        assert (
            self._service()._validate_github_asset_url(url, owner='langbot-app', repo='LangBot', release_tag='v1.0.0')
            == url
        )

    @pytest.mark.parametrize(
        'suffix',
        [
            '%2e%2e/%2e%2e/other/repo/releases/download/v1.0.0/file.zip',
            '%2E%2E/%2E%2E/other/file.zip',
            '%252e%252e/%252e%252e/other/file.zip',
            '../other/file.zip',
            '..%2Fother/file.zip',
            '%2e%2e%2fother%2ffile.zip',
            'sub/../file.zip',
        ],
    )
    def test_validate_github_asset_url_rejects_encoded_traversal(self, suffix):
        with pytest.raises(ValueError, match='dot path segments'):
            self._service()._validate_github_asset_url(
                'https://github.com/langbot-app/LangBot/releases/download/v1.0.0/' + suffix,
                owner='langbot-app',
                repo='LangBot',
                release_tag='v1.0.0',
            )

    @pytest.mark.parametrize(
        'url',
        [
            'https://github.com/langbot-app/Other/releases/download/v1.0.0/demo.zip',
            'https://github.com/other/LangBot/releases/download/v1.0.0/demo.zip',
            'https://github.com/evil.example/langbot-app/LangBot/demo.zip',
            'https://evil.example/langbot-app/LangBot/releases/download/v1.0.0/demo.zip',
            'https://github.com@evil.example/langbot-app/LangBot/releases/download/v1.0.0/demo.zip',
            'http://github.com/langbot-app/LangBot/releases/download/v1.0.0/demo.zip',
        ],
    )
    def test_validate_github_asset_url_rejects_wrong_repo_host_or_scheme(self, url):
        with pytest.raises(ValueError):
            self._service()._validate_github_asset_url(url, owner='langbot-app', repo='LangBot', release_tag='v1.0.0')

    def test_validate_github_asset_url_rejects_wrong_release_tag(self):
        with pytest.raises(ValueError, match='release_tag'):
            self._service()._validate_github_asset_url(
                'https://github.com/langbot-app/LangBot/releases/download/v2.0.0/demo.zip',
                owner='langbot-app',
                repo='LangBot',
                release_tag='v1.0.0',
            )

    def test_validate_github_archive_url_rejects_traversal_and_accepts_normal_ref(self):
        service = self._service()
        service._validate_github_archive_url(
            'https://codeload.github.com/langbot-app/LangBot/zip/v1.0.0',
            owner='langbot-app',
            repo='LangBot',
            ref='v1.0.0',
        )
        with pytest.raises(ValueError):
            service._validate_github_archive_url(
                'https://codeload.github.com/langbot-app/LangBot/zip/main%2F..%2F..%2Fevil',
                owner='langbot-app',
                repo='LangBot',
                ref='main/../../evil',
            )

    @staticmethod
    def _patch_http(monkeypatch, handler):
        import langbot.pkg.api.http.service.skill as skill_module

        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            skill_module.httpx,
            'AsyncClient',
            lambda **_kwargs: real_client(transport=httpx.MockTransport(handler)),
        )

    @pytest.mark.asyncio
    async def test_download_rejects_redirect_to_untrusted_host_before_request(self, monkeypatch):
        seen_hosts = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_hosts.append(request.url.host)
            if request.url.host == 'github.com':
                return httpx.Response(
                    302,
                    headers={'location': 'https://evil.example/archive.zip'},
                    request=request,
                )
            raise AssertionError(f'must not request untrusted host: {request.url}')

        self._patch_http(monkeypatch, handler)
        with pytest.raises(ValueError, match='untrusted host'):
            await self._service()._download_github_asset(
                'https://github.com/langbot-app/LangBot/archive/refs/heads/master.zip'
            )
        assert seen_hosts == ['github.com']

    @pytest.mark.asyncio
    async def test_download_follows_allowed_github_release_asset_redirect(self, monkeypatch):
        seen_hosts = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_hosts.append(request.url.host)
            if request.url.host == 'github.com':
                return httpx.Response(
                    302,
                    headers={
                        'location': 'https://release-assets.githubusercontent.com/github-production-release-asset/demo'
                    },
                    request=request,
                )
            if request.url.host == 'release-assets.githubusercontent.com':
                return httpx.Response(200, content=b'archive-bytes', request=request)
            raise AssertionError(f'unexpected request: {request.url}')

        self._patch_http(monkeypatch, handler)
        data = await self._service()._download_github_asset(
            'https://github.com/langbot-app/LangBot/releases/download/v1.0.0/demo.zip'
        )
        assert data == b'archive-bytes'
        assert seen_hosts == ['github.com', 'release-assets.githubusercontent.com']


@pytest.fixture
def upload_service(tmp_path):
    ap = SimpleNamespace(
        workspace_service=_workspace_service(),
        instance_config=SimpleNamespace(data={'skills': {'root': str(tmp_path / 'skills')}}),
    )
    ap.skill_repository = SkillRepository(ap)
    return SkillService(ap)


def _skill_zip(manifest, *resources):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(zipfile.ZipInfo('sample/SKILL.md'), manifest)
        for name, content in resources:
            archive.writestr(zipfile.ZipInfo(name), content)
    return buffer.getvalue()


def _manifest(description):
    return f'---\nname: sample\ndescription: {description}\n---\n\nRead the guide.'


@pytest.mark.asyncio
async def test_zip_upload_previews_then_publishes_at_description_limit(upload_service):
    description = 'x' * 1024
    archive = _skill_zip(_manifest(description), ('sample/guide.txt', 'Verified resource.'))
    upload = {'filename': 'bundle.zip', 'file_bytes': archive}

    preview = await upload_service.preview_install_from_zip_upload(_CONTEXT, **upload)
    assert [(item['name'], item['description']) for item in preview] == [('sample', description)]
    assert await upload_service.list_skills(_CONTEXT) == []

    installed = await upload_service.install_from_zip_upload(_CONTEXT, **upload)
    assert [(item['name'], item['instructions']) for item in installed] == [('sample', 'Read the guide.')]
    current = await upload_service.get_skill(_CONTEXT, 'sample')
    assert current['description'] == description
    assert current['revision'] == installed[0]['revision']
    resource = await upload_service.read_skill_file(_CONTEXT, 'sample', 'guide.txt')
    assert resource['content'] == 'Verified resource.'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('archive', 'reason'),
    [
        pytest.param(b'plain text', r'valid \.zip archive', id='malformed-archive'),
        pytest.param(_skill_zip(b'\xff'), 'not valid UTF-8', id='non-utf8-manifest'),
        pytest.param(_skill_zip('---\n- sample\n---\nBody.'), 'must declare a frontmatter name', id='yaml-sequence'),
        pytest.param(_skill_zip(_manifest('x' * 1025)), 'description cannot exceed 1024', id='description-over-limit'),
        pytest.param(_skill_zip(_manifest('Sample'), ('../', b'')), 'unsafe path', id='parent-directory'),
        pytest.param(
            _skill_zip(_manifest('Sample'), ('sample/guide.txt', 'one'), ('sample/./guide.txt', 'two')),
            'duplicate path',
            id='duplicate-destination',
        ),
    ],
)
async def test_invalid_zip_is_rejected_by_preview_and_install(upload_service, archive, reason):
    upload = {'filename': 'bundle.zip', 'file_bytes': archive}
    for operation in (upload_service.preview_install_from_zip_upload, upload_service.install_from_zip_upload):
        with pytest.raises(ValueError, match=reason):
            await operation(_CONTEXT, **upload)
        assert await upload_service.list_skills(_CONTEXT) == []
