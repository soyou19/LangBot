import { getCloudServiceClient } from '@/app/infra/http';

const MARKETPLACE_LIKE_CHANGED_EVENT = 'langbot-marketplace-like-changed';
const MARKETPLACE_ANONYMOUS_ID_STORAGE_KEY = 'langbot_marketplace_anonymous_id';
const MARKETPLACE_LIKED_KEYS_STORAGE_KEY = 'langbot_marketplace_liked_keys';

export interface MarketplaceLikeChange {
  key: string;
  liked: boolean;
  likeCount: number;
}

let anonymousIdFallback: string | undefined;
let likedKeysFallback: Set<string> | undefined;
let likedKeysStorageDirty = false;

export function marketplaceExtensionKey(
  type: string | undefined,
  author: string,
  name: string,
): string {
  return `${type || 'plugin'}:${author}/${name}`;
}

function getStorage(): Storage | null {
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      return window.localStorage;
    }
  } catch {
    // localStorage can be unavailable in private mode or restricted frames.
  }
  return null;
}

function createAnonymousId(): string {
  const webCrypto = typeof crypto !== 'undefined' ? crypto : undefined;
  if (webCrypto && typeof webCrypto.randomUUID === 'function') {
    return webCrypto.randomUUID();
  }
  if (webCrypto && typeof webCrypto.getRandomValues === 'function') {
    const bytes = webCrypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (byte) =>
      byte.toString(16).padStart(2, '0'),
    ).join('');
    return [
      hex.slice(0, 8),
      hex.slice(8, 12),
      hex.slice(12, 16),
      hex.slice(16, 20),
      hex.slice(20),
    ].join('-');
  }
  throw new Error('A secure random source is required for marketplace likes');
}

function getMarketplaceAnonymousId(): string {
  const storage = getStorage();
  if (storage) {
    try {
      const stored = storage.getItem(MARKETPLACE_ANONYMOUS_ID_STORAGE_KEY);
      if (stored) {
        anonymousIdFallback = stored;
        return stored;
      }
    } catch {
      // Fall back to the in-memory id below.
    }
  }
  if (!anonymousIdFallback) {
    anonymousIdFallback = createAnonymousId();
    if (storage) {
      try {
        storage.setItem(
          MARKETPLACE_ANONYMOUS_ID_STORAGE_KEY,
          anonymousIdFallback,
        );
      } catch {
        // Keep the id for this page session if persistence is unavailable.
      }
    }
  }
  return anonymousIdFallback;
}

function loadLikedKeys(): Set<string> {
  // A failed write leaves localStorage stale; keep the in-memory set until a
  // later write succeeds instead of letting the old storage overwrite it.
  if (likedKeysStorageDirty && likedKeysFallback) {
    return likedKeysFallback;
  }
  const storage = getStorage();
  if (storage) {
    try {
      const raw = storage.getItem(MARKETPLACE_LIKED_KEYS_STORAGE_KEY);
      const parsed: unknown = raw ? JSON.parse(raw) : [];
      likedKeysFallback = new Set(
        Array.isArray(parsed)
          ? parsed.filter((item): item is string => typeof item === 'string')
          : [],
      );
      return likedKeysFallback;
    } catch {
      // Ignore corrupt or unavailable storage and use session state instead.
    }
  }
  if (!likedKeysFallback) likedKeysFallback = new Set();
  return likedKeysFallback;
}

function saveLikedKeys(keys: Set<string>): void {
  likedKeysFallback = keys;
  const storage = getStorage();
  if (!storage) {
    likedKeysStorageDirty = true;
    return;
  }
  try {
    storage.setItem(
      MARKETPLACE_LIKED_KEYS_STORAGE_KEY,
      JSON.stringify(Array.from(keys)),
    );
    likedKeysStorageDirty = false;
  } catch {
    // Keep the in-memory set authoritative for this page session.
    likedKeysStorageDirty = true;
  }
}

export async function getMarketplaceExtensionLiked(
  type: string | undefined,
  author: string,
  name: string,
): Promise<boolean> {
  // Viewer state is local only: browsing never creates an anonymous id and
  // never sends a marketplace request.
  return loadLikedKeys().has(marketplaceExtensionKey(type, author, name));
}

export async function toggleMarketplaceExtensionLike(
  type: string | undefined,
  author: string,
  name: string,
  liked: boolean,
): Promise<MarketplaceLikeChange> {
  const extensionType = type || 'plugin';
  const client = await getCloudServiceClient();
  // The legacy `fingerprint` wire field now carries a random anonymous id
  // generated only when the user explicitly likes or unlikes an extension.
  const anonymousId = getMarketplaceAnonymousId();
  const result = await client.setMarketplaceExtensionLike(
    extensionType,
    author,
    name,
    anonymousId,
    liked,
  );
  const key = marketplaceExtensionKey(extensionType, author, name);
  const likedKeys = loadLikedKeys();
  if (result.liked) {
    likedKeys.add(key);
  } else {
    likedKeys.delete(key);
  }
  saveLikedKeys(likedKeys);
  const change: MarketplaceLikeChange = {
    key,
    liked: result.liked,
    likeCount: result.like_count,
  };
  window.dispatchEvent(
    new CustomEvent<MarketplaceLikeChange>(MARKETPLACE_LIKE_CHANGED_EVENT, {
      detail: change,
    }),
  );
  return change;
}

export function subscribeMarketplaceLikeChanges(
  listener: (change: MarketplaceLikeChange) => void,
): () => void {
  const handler = (event: Event) => {
    listener((event as CustomEvent<MarketplaceLikeChange>).detail);
  };
  window.addEventListener(MARKETPLACE_LIKE_CHANGED_EVENT, handler);
  return () =>
    window.removeEventListener(MARKETPLACE_LIKE_CHANGED_EVENT, handler);
}
