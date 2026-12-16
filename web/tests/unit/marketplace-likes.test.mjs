import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import ts from 'typescript';

function load(relative, deps, globals = {}) {
  const source = fs.readFileSync(
    new URL('../../src/' + relative, import.meta.url),
    'utf8',
  );
  const code = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
    },
  }).outputText;
  const mod = { exports: {} };
  new Function('require', 'module', 'exports', ...Object.keys(globals), code)(
    (name) => {
      assert.ok(name in deps, name);
      return deps[name];
    },
    mod,
    mod.exports,
    ...Object.values(globals),
  );
  return mod.exports;
}

const ANONYMOUS_ID_KEY = 'langbot_marketplace_anonymous_id';
const LIKED_KEYS_KEY = 'langbot_marketplace_liked_keys';

function createStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => {
      data.set(key, String(value));
    },
    removeItem: (key) => {
      data.delete(key);
    },
    dump: () => Object.fromEntries(data),
  };
}

function createWindow(storage) {
  const target = new EventTarget();
  target.localStorage = storage;
  return target;
}

function createLikesClient(calls, options = {}) {
  return {
    getMarketplaceLikedExtensions: async () => {
      calls.push(['status']);
      throw new Error('Browsing must not request viewer state');
    },
    setMarketplaceExtensionLike: async (...args) => {
      calls.push(['toggle', ...args]);
      if (options.fail) throw new Error('network down');
      return { liked: args[4], like_count: args[4] ? 8 : 7 };
    },
  };
}

function cryptoStub(counter) {
  return {
    randomUUID: () => {
      counter.count += 1;
      return 'anonymous-' + counter.count;
    },
  };
}

test('browsing never creates an anonymous id or contacts the marketplace', async () => {
  const storage = createStorage();
  const calls = [];
  let clientLoads = 0;
  const random = { count: 0 };
  const api = load(
    'app/home/plugins/components/plugin-market/marketplace-likes.ts',
    {
      '@/app/infra/http': {
        getCloudServiceClient: async () => {
          clientLoads += 1;
          return createLikesClient(calls);
        },
      },
    },
    {
      window: createWindow(storage),
      CustomEvent,
      crypto: cryptoStub(random),
    },
  );
  assert.equal(
    await api.getMarketplaceExtensionLiked(undefined, 'qa', 'not-liked'),
    false,
  );
  assert.equal(
    await api.getMarketplaceExtensionLiked('skill', 'qa', 'not-liked'),
    false,
  );
  assert.equal(random.count, 0);
  assert.equal(clientLoads, 0);
  assert.deepEqual(calls, []);
  assert.deepEqual(storage.dump(), {});
});

test('explicit likes persist a local random anonymous id and local liked state', async () => {
  const storage = createStorage();
  const calls = [];
  const events = [];
  const random = { count: 0 };
  let clientLoads = 0;
  const api = load(
    'app/home/plugins/components/plugin-market/marketplace-likes.ts',
    {
      '@/app/infra/http': {
        getCloudServiceClient: async () => {
          clientLoads += 1;
          return createLikesClient(calls);
        },
      },
    },
    {
      window: createWindow(storage),
      CustomEvent,
      crypto: cryptoStub(random),
    },
  );
  const unsubscribe = api.subscribeMarketplaceLikeChanges((change) =>
    events.push(change),
  );
  assert.deepEqual(
    await api.toggleMarketplaceExtensionLike(undefined, 'qa', 'new', true),
    { key: 'plugin:qa/new', liked: true, likeCount: 8 },
  );
  assert.equal(random.count, 1);
  assert.equal(storage.getItem(ANONYMOUS_ID_KEY), 'anonymous-1');
  assert.equal(
    storage.getItem(LIKED_KEYS_KEY),
    JSON.stringify(['plugin:qa/new']),
  );
  assert.equal(
    await api.getMarketplaceExtensionLiked('plugin', 'qa', 'new'),
    true,
  );
  assert.equal(random.count, 1);
  assert.equal(clientLoads, 1);

  await api.toggleMarketplaceExtensionLike('plugin', 'qa', 'new', false);
  assert.equal(
    await api.getMarketplaceExtensionLiked('plugin', 'qa', 'new'),
    false,
  );
  assert.equal(storage.getItem(ANONYMOUS_ID_KEY), 'anonymous-1');
  assert.equal(storage.getItem(LIKED_KEYS_KEY), '[]');

  unsubscribe();
  await api.toggleMarketplaceExtensionLike('skill', 'qa', 'new', true);
  assert.deepEqual(events, [
    { key: 'plugin:qa/new', liked: true, likeCount: 8 },
    { key: 'plugin:qa/new', liked: false, likeCount: 7 },
  ]);
  assert.deepEqual(calls, [
    ['toggle', 'plugin', 'qa', 'new', 'anonymous-1', true],
    ['toggle', 'plugin', 'qa', 'new', 'anonymous-1', false],
    ['toggle', 'skill', 'qa', 'new', 'anonymous-1', true],
  ]);
});

test('persisted anonymous id and liked state are reused after reload without regenerating', async () => {
  const storage = createStorage({
    [ANONYMOUS_ID_KEY]: 'stored-anonymous-id',
    [LIKED_KEYS_KEY]: JSON.stringify(['plugin:qa/already-liked']),
  });
  const calls = [];
  const client = createLikesClient(calls);
  let randomCalls = 0;
  const api = load(
    'app/home/plugins/components/plugin-market/marketplace-likes.ts',
    {
      '@/app/infra/http': { getCloudServiceClient: async () => client },
    },
    {
      window: createWindow(storage),
      CustomEvent,
      crypto: {
        randomUUID: () => {
          randomCalls += 1;
          throw new Error('Stored anonymous id must be reused');
        },
      },
    },
  );
  assert.equal(
    await api.getMarketplaceExtensionLiked(undefined, 'qa', 'already-liked'),
    true,
  );
  assert.equal(randomCalls, 0);
  assert.deepEqual(calls, []);

  await api.toggleMarketplaceExtensionLike(
    undefined,
    'qa',
    'already-liked',
    false,
  );
  assert.equal(randomCalls, 0);
  assert.deepEqual(calls, [
    ['toggle', 'plugin', 'qa', 'already-liked', 'stored-anonymous-id', false],
  ]);
  assert.equal(
    await api.getMarketplaceExtensionLiked('plugin', 'qa', 'already-liked'),
    false,
  );
});

test('generates a random UUID with crypto.getRandomValues when randomUUID is unavailable', async () => {
  const storage = createStorage({ [LIKED_KEYS_KEY]: 'not-json' });
  const calls = [];
  const client = createLikesClient(calls);
  const api = load(
    'app/home/plugins/components/plugin-market/marketplace-likes.ts',
    {
      '@/app/infra/http': { getCloudServiceClient: async () => client },
    },
    {
      window: createWindow(storage),
      CustomEvent,
      crypto: {
        getRandomValues: (bytes) => {
          for (let index = 0; index < bytes.length; index += 1) {
            bytes[index] = index;
          }
          return bytes;
        },
      },
    },
  );
  assert.equal(
    await api.getMarketplaceExtensionLiked('plugin', 'qa', 'new'),
    false,
  );
  const change = await api.toggleMarketplaceExtensionLike(
    'plugin',
    'qa',
    'new',
    true,
  );
  assert.equal(change.liked, true);
  const anonymousId = storage.getItem(ANONYMOUS_ID_KEY);
  assert.match(
    anonymousId,
    /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
  );
  assert.equal(anonymousId, '00010203-0405-4607-8809-0a0b0c0d0e0f');
  assert.equal(calls[0][4], anonymousId);
});

test('a failed like request leaves local liked state unchanged', async () => {
  const storage = createStorage();
  const calls = [];
  const client = createLikesClient(calls, { fail: true });
  const random = { count: 0 };
  const api = load(
    'app/home/plugins/components/plugin-market/marketplace-likes.ts',
    {
      '@/app/infra/http': { getCloudServiceClient: async () => client },
    },
    {
      window: createWindow(storage),
      CustomEvent,
      crypto: cryptoStub(random),
    },
  );
  await assert.rejects(
    api.toggleMarketplaceExtensionLike('plugin', 'qa', 'new', true),
    /network down/,
  );
  assert.equal(
    await api.getMarketplaceExtensionLiked('plugin', 'qa', 'new'),
    false,
  );
  assert.equal(storage.getItem(LIKED_KEYS_KEY), null);
  assert.equal(storage.getItem(ANONYMOUS_ID_KEY), 'anonymous-1');
});

test('keeps in-memory liked state when localStorage writes fail', async () => {
  const values = new Map();
  const storage = {
    getItem: (key) => (values.has(key) ? values.get(key) : null),
    setItem: () => {
      throw new Error('QuotaExceededError');
    },
    removeItem: (key) => {
      values.delete(key);
    },
  };
  const calls = [];
  const client = createLikesClient(calls);
  const random = { count: 0 };
  const api = load(
    'app/home/plugins/components/plugin-market/marketplace-likes.ts',
    {
      '@/app/infra/http': { getCloudServiceClient: async () => client },
    },
    {
      window: createWindow(storage),
      CustomEvent,
      crypto: cryptoStub(random),
    },
  );

  const first = await api.toggleMarketplaceExtensionLike(
    'plugin',
    'qa',
    'first',
    true,
  );
  assert.equal(first.liked, true);
  assert.equal(
    await api.getMarketplaceExtensionLiked('plugin', 'qa', 'first'),
    true,
  );

  await api.toggleMarketplaceExtensionLike('plugin', 'qa', 'second', true);
  assert.equal(
    await api.getMarketplaceExtensionLiked('plugin', 'qa', 'first'),
    true,
  );
  assert.equal(
    await api.getMarketplaceExtensionLiked('plugin', 'qa', 'second'),
    true,
  );

  await api.toggleMarketplaceExtensionLike('plugin', 'qa', 'first', false);
  assert.equal(
    await api.getMarketplaceExtensionLiked('plugin', 'qa', 'first'),
    false,
  );
  assert.equal(
    await api.getMarketplaceExtensionLiked('plugin', 'qa', 'second'),
    true,
  );
  assert.equal(random.count, 1);
  assert.equal(calls[0][4], calls[2][4]);
  assert.equal(values.size, 0);
});

test('legacy marketplace search converts hot sorting while preserving filters', async () => {
  const calls = [];
  class BaseHttpClient {
    async post(path, body) {
      calls.push([path, body]);
      if (path === '/api/v1/marketplace/extensions/search')
        throw new Error('Legacy server');
      return {
        plugins: [{ author: 'qa', name: 'legacy', type: 'plugin' }],
        total: 1,
      };
    }
  }
  const { CloudServiceClient } = load('app/infra/http/CloudServiceClient.ts', {
    './BaseHttpClient': { BaseHttpClient },
    '@/app/infra/entities/plugin': {},
  });
  const result = await new CloudServiceClient().searchMarketplaceExtensions({
    query: 'needle',
    page: 2,
    page_size: 10,
    sort_by: 'hot_score',
    sort_order: 'DESC',
    type_filter: 'plugin',
    tags_filter: ['qa'],
  });
  assert.deepEqual(
    result.plugins.map((value) => value.name),
    ['legacy'],
  );
  assert.deepEqual(calls, [
    [
      '/api/v1/marketplace/extensions/search',
      {
        query: 'needle',
        page: 2,
        page_size: 10,
        sort_by: 'hot_score',
        sort_order: 'DESC',
        type_filter: 'plugin',
        tags_filter: ['qa'],
      },
    ],
    [
      '/api/v1/marketplace/plugins/search',
      {
        query: 'needle',
        page: 2,
        page_size: 10,
        sort_by: 'install_count',
        sort_order: 'DESC',
        component_filter: undefined,
        tags_filter: ['qa'],
        type_filter: 'plugin',
        runner_usage: undefined,
      },
    ],
  ]);
});
