import asyncio
import json
import re
from time import monotonic
from urllib.parse import quote, urlsplit

import httpx

from ..utils.bounded_executor import BlockingWorkCapacityError
from .management import parse_github_repo_url

_SHA_PATTERN = re.compile('[0-9a-f]{40}')
_GITHUB_API_HEADERS = {
    'Accept': 'application/vnd.github+json',
    'X-GitHub-Api-Version': '2022-11-28',
    'User-Agent': 'LangBot-Plugin-Installer',
}
_GITHUB_ARCHIVE_HOSTS = frozenset({'github.com', 'codeload.github.com'})


def parse_refs(body: bytes):
    branches, tags = {}, {}
    default = ''
    header = b'001e# service=git-upload-pack\n0000'
    if not body.startswith(header) or not body.endswith(b'0000'):
        raise ValueError('Invalid Git ref advertisement')
    offset = len(header)
    while offset < len(body) - 4:
        size = int(body[offset : offset + 4], 16)
        if size <= 4 or offset + size > len(body) - 4:
            raise ValueError('Invalid Git ref packet')
        line = body[offset + 4 : offset + size].rstrip(b'\n')
        offset += size
        record, _, caps = line.partition(b'\0')
        sha, ref = record.decode().split(' ', 1)
        if not re.fullmatch('[0-9a-f]{40}', sha):
            raise ValueError('Invalid Git object identifier')
        if ref == 'HEAD':
            for cap in caps.decode().split():
                if cap.startswith('symref=HEAD:refs/heads/'):
                    default = cap.removeprefix('symref=HEAD:refs/heads/')
        elif ref.startswith('refs/heads/'):
            branches[ref.removeprefix('refs/heads/')] = sha
        elif ref.startswith('refs/tags/'):
            tags[ref.removeprefix('refs/tags/').removesuffix('^{}')] = sha
    return default, branches, tags


def source_url(prefix, url):
    if not prefix:
        return url
    return prefix.replace('{url}', url) if '{url}' in prefix else f'{prefix.rstrip("/")}/{url}'


async def fetch(client, url, hosts, limit):
    for _ in range(6):
        parsed = urlsplit(str(url))
        if (
            parsed.scheme != 'https'
            or parsed.hostname not in hosts
            or parsed.port not in (443, None)
            or parsed.username is not None
        ):
            raise ValueError('Untrusted GitHub download destination')
        async with client.stream('GET', url, headers={'Accept-Encoding': 'identity'}) as response:
            if response.has_redirect_location:
                url = response.url.join(response.headers['location'])
                continue
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=16384):
                if len(data) + len(chunk) > limit:
                    raise ValueError('GitHub response exceeds size limit')
                data.extend(chunk)
            return bytes(data)
    raise ValueError('Too many GitHub redirects')


class GitHubSources:
    def __init__(self, ap):
        config = ap.instance_config.data.get('plugin', {}).get('github_mirror', {})
        self.prefixes = ['', *(config.get('mirrors', []) if config.get('enabled', True) else [])]
        self.hosts = {'github.com', 'codeload.github.com', 'release-assets.githubusercontent.com'}
        self.hosts.update(urlsplit(prefix).hostname for prefix in self.prefixes if prefix)
        self.timeout = config.get('probe_timeout', 5)
        self.ap = ap
        self.cache = getattr(ap, '_github_ref_cache', {})
        ap._github_ref_cache = self.cache
        self.official_cache = getattr(ap, '_github_official_ref_cache', {})
        ap._github_official_ref_cache = self.official_cache

    @staticmethod
    def _validate_repository(owner, repo):
        if (
            not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}', owner)
            or not re.fullmatch(r'[A-Za-z0-9._-]{1,100}', repo)
            or repo in ('.', '..')
        ):
            raise ValueError('Invalid GitHub repository')

    @staticmethod
    def _valid_sha(value):
        return isinstance(value, str) and _SHA_PATTERN.fullmatch(value) is not None

    def _remember_official_refs(self, key, refs):
        if key not in self.official_cache and len(self.official_cache) >= 16:
            del self.official_cache[next(iter(self.official_cache))]
        self.official_cache[key] = monotonic() + 600, refs

    async def _direct_refs(self, owner, repo):
        """Fetch repository refs from github.com itself, never from a configured mirror."""
        url = f'https://github.com/{owner}/{repo}.git/info/refs?service=git-upload-pack'
        async with httpx.AsyncClient(trust_env=False, timeout=self.timeout) as client:
            deadline = monotonic() + self.timeout
            while True:
                started = monotonic()
                try:
                    async with asyncio.timeout(max(deadline - started, 0.001)):
                        default, branches, tags = parse_refs(await fetch(client, url, {'github.com'}, 2 << 20))
                    return {
                        'default_branch': default,
                        'branches': branches,
                        'tags': tags,
                        'source': {
                            'kind': 'direct',
                            'host': 'github.com',
                            'latency_ms': round((monotonic() - started) * 1000),
                        },
                    }
                except BlockingWorkCapacityError:
                    if monotonic() >= deadline:
                        return None
                    await asyncio.sleep(0.05)
                except (httpx.HTTPError, ValueError, TimeoutError):
                    return None

    @staticmethod
    async def _api_json(client, path, limit=4 << 20):
        data = await fetch(client, f'https://api.github.com{path}', {'api.github.com'}, limit)
        return json.loads(data)

    @classmethod
    def _parse_api_branch_sha(cls, payload):
        if not isinstance(payload, dict):
            return None
        target = payload.get('object')
        if isinstance(target, dict) and target.get('type') in (None, 'commit'):
            if cls._valid_sha(target.get('sha')):
                return target['sha']
        commit = payload.get('commit')
        if isinstance(commit, dict) and cls._valid_sha(commit.get('sha')):
            return commit['sha']
        if cls._valid_sha(payload.get('sha')):
            return payload['sha']
        return None

    async def _api_branch_sha(self, owner, repo, ref):
        path = f'/repos/{owner}/{repo}/git/ref/heads/{quote(ref, safe="/")}'
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=self.timeout, headers=_GITHUB_API_HEADERS) as client:
                payload = await self._api_json(client, path)
        except (httpx.HTTPError, ValueError, TimeoutError, BlockingWorkCapacityError):
            return None
        return self._parse_api_branch_sha(payload)

    async def _api_ref_collection(self, client, owner, repo, kind):
        values = {}
        for page in range(1, 7):
            batch = await self._api_json(client, f'/repos/{owner}/{repo}/{kind}?per_page=100&page={page}')
            if not isinstance(batch, list):
                raise ValueError('Invalid GitHub API ref list')
            if len(values) >= 500:
                return values, bool(batch)
            for item in batch:
                if not isinstance(item, dict):
                    raise ValueError('Invalid GitHub API ref')
                name = item.get('name')
                commit = item.get('commit')
                sha = commit.get('sha') if isinstance(commit, dict) else None
                if not isinstance(name, str) or not name or not self._valid_sha(sha):
                    raise ValueError('Invalid GitHub API ref')
                values[name] = sha
            if len(batch) < 100:
                return values, False
        return values, True

    async def _api_refs(self, owner, repo):
        started = monotonic()
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=self.timeout, headers=_GITHUB_API_HEADERS) as client:
                repository = await self._api_json(client, f'/repos/{owner}/{repo}', 1 << 20)
                if not isinstance(repository, dict) or not isinstance(repository.get('default_branch'), str):
                    return None
                branches, branches_truncated = await self._api_ref_collection(client, owner, repo, 'branches')
                tags, tags_truncated = await self._api_ref_collection(client, owner, repo, 'tags')
        except (httpx.HTTPError, ValueError, TimeoutError, BlockingWorkCapacityError):
            return None
        return {
            'default_branch': repository['default_branch'],
            'branches': branches,
            'tags': tags,
            'truncated': branches_truncated or tags_truncated,
            'source': {
                'kind': 'direct',
                'host': 'api.github.com',
                'latency_ms': round((monotonic() - started) * 1000),
            },
        }

    async def official_refs(self, owner, repo, fresh=False):
        """Return refs anchored by github.com or api.github.com; mirrors are never consulted."""
        self._validate_repository(owner, repo)
        key = (owner, repo)
        cached = self.official_cache.get(key)
        if cached and not fresh and monotonic() < cached[0]:
            return cached[1]
        refs = await self._direct_refs(owner, repo)
        if refs is None:
            refs = await self._api_refs(owner, repo)
        if refs is None:
            raise ValueError(
                'No official GitHub source returned repository refs '
                '(github.com ref advertisement and api.github.com are unavailable)'
            )
        self._remember_official_refs(key, refs)
        return refs

    async def official_branch_sha(self, owner, repo, ref):
        """Resolve a branch head from github.com or api.github.com, never from mirrors."""
        self._validate_repository(owner, repo)
        refs = await self._direct_refs(owner, repo)
        if refs is not None:
            self._remember_official_refs((owner, repo), refs)
            sha = refs['branches'].get(ref)
            if not sha:
                raise ValueError('Unknown GitHub branch')
            return sha
        sha = await self._api_branch_sha(owner, repo, ref)
        if not sha:
            raise ValueError(
                'No official GitHub source returned the commit for this branch '
                '(github.com ref advertisement and api.github.com are unavailable)'
            )
        return sha

    async def ranked(self, owner, repo, fresh=False):
        """Probe sources for download ordering only; their refs are untrusted hints."""
        self._validate_repository(owner, repo)
        url = f'https://github.com/{owner}/{repo}.git/info/refs?service=git-upload-pack'
        key = (url, tuple(self.prefixes))
        cached = self.cache.get(key)
        if cached and not fresh and monotonic() < cached[0]:
            return cached[1]
        async with httpx.AsyncClient(trust_env=False, timeout=self.timeout) as client:

            async def probe(prefix):
                deadline = monotonic() + self.timeout
                while True:
                    started = monotonic()
                    try:
                        async with asyncio.timeout(max(deadline - started, 0.001)):
                            refs = parse_refs(await fetch(client, source_url(prefix, url), self.hosts, 2 << 20))
                        return prefix, round((monotonic() - started) * 1000), refs
                    except BlockingWorkCapacityError:
                        # The per-workspace DNS pool admits fewer lookups than we
                        # have sources; wait for a slot instead of failing the probe.
                        if monotonic() >= deadline:
                            return None
                        await asyncio.sleep(0.05)
                    except (httpx.HTTPError, ValueError, TimeoutError):
                        return None

            results = [result for result in await asyncio.gather(*(probe(p) for p in self.prefixes)) if result]
        if not results:
            raise ValueError('No GitHub source returned repository refs')
        results.sort(key=lambda item: item[1] - (50 if not item[0] else 0))
        if len(self.cache) >= 16:
            del self.cache[next(iter(self.cache))]
        self.cache[key] = monotonic() + 600, results
        return results

    async def list_refs(self, url):
        parts = parse_github_repo_url(url)
        if not parts:
            raise ValueError('Invalid GitHub repository URL')
        refs = await self.official_refs(parts['owner'], parts['repo'])
        default = refs['default_branch']
        branches = refs['branches']
        tags = refs['tags']
        requested = '/'.join(filter(None, (parts['ref'], parts['subdir'])))
        matching = [name for name in branches if requested == name or requested.startswith(name + '/')]
        ref = max(matching, key=len, default=parts['ref'])

        def entries(values):
            return [{'name': name, 'commit_sha': sha} for name, sha in list(values.items())[:500]]

        return {
            'owner': parts['owner'],
            'repo': parts['repo'],
            'default_branch': default,
            'requested_ref': ref,
            'source_subdir': requested[len(ref) :].lstrip('/'),
            'branches': entries(branches),
            'tags': entries(tags),
            'truncated': bool(refs.get('truncated')) or max(len(branches), len(tags)) > 500,
            'source': dict(refs['source']),
        }

    async def branch_package(self, info):
        from .github_archive import package_archive
        import zipfile

        # Always re-resolve the branch head from an official GitHub source and
        # download the archive only from official GitHub hosts. Archive checks
        # validate the anchored sha naming, not the archive's content, so a mirror
        # that knows the official sha could otherwise serve a forged archive.
        sha = await self.official_branch_sha(info['owner'], info['repo'], info['ref'])
        url = f'https://github.com/{info["owner"]}/{info["repo"]}/archive/{sha}.zip'
        async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
            try:
                data = await fetch(client, url, _GITHUB_ARCHIVE_HOSTS, 32 << 20)
                package = await asyncio.to_thread(package_archive, data, sha, info['source_subdir'])
            except (httpx.HTTPError, ValueError, zipfile.BadZipFile) as exc:
                raise ValueError('GitHub did not return a valid official branch archive') from exc
        info.update(commit_sha=sha, download_source='github.com')
        self.ap.logger.info('GitHub branch package downloaded from official GitHub')
        return package
