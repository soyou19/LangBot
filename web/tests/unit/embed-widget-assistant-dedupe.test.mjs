import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const testDirectory = path.dirname(fileURLToPath(import.meta.url));
const widgetPath = path.resolve(
  testDirectory,
  '../../../src/langbot/templates/embed/widget.js',
);
const widgetSource = fs.readFileSync(widgetPath, 'utf8');

class FakeElement {
  constructor(tagName) {
    this.tagName = tagName;
    this.children = [];
    this.className = '';
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this._innerHTML = '';
  }

  appendChild(child) {
    child.parent = this;
    this.children.push(child);
    return child;
  }

  remove() {
    if (this.parent)
      this.parent.children = this.parent.children.filter(
        (child) => child !== this,
      );
  }

  setAttribute(name, value) {
    this[name] = String(value);
  }

  addEventListener(event, listener) {
    this.listeners[event] = listener;
  }

  click() {
    this.listeners.click?.({});
  }

  focus() {}

  attachShadow() {
    this.shadowRoot = new FakeElement('shadow-root');
    return this.shadowRoot;
  }

  get classList() {
    return {
      add: (...names) => {
        const classes = `${this.className} ${names.join(' ')}`
          .trim()
          .split(/\s+/);
        this.className = [...new Set(classes)].join(' ');
      },
      remove: (...names) => {
        const remove = new Set(names);
        this.className = this.className
          .split(/\s+/)
          .filter((name) => name && !remove.has(name))
          .join(' ');
      },
    };
  }

  set textContent(value) {
    this._innerHTML = String(value ?? '');
  }

  set innerHTML(value) {
    this._innerHTML = String(value ?? '');
  }

  get innerHTML() {
    return this._innerHTML;
  }

  querySelectorAll(selector) {
    const matches = [];
    for (const child of this.children) {
      if (
        selector.startsWith('.') &&
        child.className.split(/\s+/).includes(selector.slice(1))
      ) {
        matches.push(child);
      }
      matches.push(...child.querySelectorAll(selector));
    }
    return matches;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] ?? null;
  }
}

class FakeDocument {
  constructor() {
    this.body = new FakeElement('body');
    this.head = new FakeElement('head');
    this.readyState = 'complete';
    this.currentScript = { getAttribute: () => null };
  }

  createElement(tagName) {
    return new FakeElement(tagName);
  }

  getElementById(id) {
    const find = (element) => {
      if (element.id === id) return element;
      for (const child of element.children) {
        const match = find(child);
        if (match) return match;
      }
      return null;
    };
    return find(this.body) ?? find(this.head);
  }
}

class FakeWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = FakeWebSocket.OPEN;
    this.sent = [];
    FakeWebSocket.instances.push(this);
  }

  send(data) {
    this.sent.push(data);
  }
}

function latestSocket() {
  return FakeWebSocket.instances.at(-1) ?? null;
}

function launchWidget(options = {}) {
  FakeWebSocket.instances = [];
  const document = new FakeDocument();
  const timers = [];
  const window = {
    location: { href: 'https://embed.test/' },
    crypto: { randomUUID: () => '00000000-0000-4000-8000-000000000000' },
    sessionStorage: { getItem: () => null, setItem: () => {} },
    turnstile: options.turnstile,
  };
  const context = vm.createContext({
    document,
    URL,
    window,
    navigator: { clipboard: { writeText: () => Promise.resolve() } },
    WebSocket: FakeWebSocket,
    turnstile: options.turnstile,
    fetch: options.fetch ?? (() => new Promise(() => {})),
    requestAnimationFrame: () => 0,
    setTimeout: (fn, ms) => {
      timers.push({ fn, ms });
      return timers.length;
    },
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
  });

  vm.runInContext(options.source ?? widgetSource, context, {
    filename: widgetPath,
  });
  const root = document.getElementById('langbot-widget-root');
  assert.ok(root, 'widget should initialize');
  root.shadowRoot.querySelector('.lb-bubble').click();
  const socket = latestSocket();
  if (options.expectSocket !== false) {
    assert.ok(socket, 'opening widget should connect its WebSocket');
  }

  return {
    root,
    socket,
    timers,
    runTimers(limit = 20) {
      let ran = 0;
      while (timers.length && ran < limit) {
        const timer = timers.shift();
        timer.fn();
        ran += 1;
      }
      return ran;
    },
    closeServer(target = latestSocket()) {
      if (!target) return;
      target.readyState = FakeWebSocket.CLOSED;
      target.onclose?.({});
    },
    activity(content, sessionType = 'person') {
      latestSocket().onmessage({
        data: JSON.stringify({
          type: 'activity',
          session_type: sessionType,
          data: { content, timestamp: 'now', is_final: false },
        }),
      });
    },
    status() {
      return root.shadowRoot.querySelector('.lb-activity');
    },
    receive(message) {
      latestSocket().onmessage({
        data: JSON.stringify({ type: 'response', data: message }),
      });
    },
    frame(message) {
      latestSocket().onmessage({ data: JSON.stringify(message) });
    },
    errors() {
      return root.shadowRoot
        .querySelectorAll('.lb-error')
        .map((element) => element.innerHTML);
    },
    assistantReplies() {
      return root.shadowRoot
        .querySelectorAll('.lb-msg-assistant')
        .map((message) => message.querySelector('.lb-msg-bubble').innerHTML);
    },
  };
}

function assistant(id, content) {
  return { id, role: 'assistant', content, is_final: true };
}

test('renders a non-empty reply after an empty assistant frame', () => {
  const widget = launchWidget();

  widget.receive(assistant('thought', ''));
  widget.receive(assistant('answer', 'visible answer'));

  assert.deepEqual(widget.assistantReplies(), ['', 'visible answer']);
});

test('still drops a duplicate non-empty assistant frame', () => {
  const widget = launchWidget();

  widget.receive(assistant('answer-1', 'same answer'));
  widget.receive(assistant('answer-2', 'same answer'));

  assert.deepEqual(widget.assistantReplies(), ['same answer']);
});

test('still keeps two distinct non-empty assistant frames', () => {
  const widget = launchWidget();

  widget.receive(assistant('answer-1', 'first answer'));
  widget.receive(assistant('answer-2', 'second answer'));

  assert.deepEqual(widget.assistantReplies(), [
    'first answer',
    'second answer',
  ]);
});

test('localizes embed_auth_not_configured socket errors by code', () => {
  const widget = launchWidget();
  widget.frame({
    type: 'error',
    code: 'embed_auth_not_configured',
    message: 'server text should not be shown',
  });
  widget.frame({ type: 'error', message: 'plain failure' });

  assert.deepEqual(widget.errors(), [
    'Chat is unavailable: Turnstile is not configured. An administrator must enter both Turnstile Site Key and Turnstile Secret Key in LangBot WebUI > Bots, save, and reload this page.',
    'plain failure',
  ]);
});

const configuredWidgetSource = widgetSource
  .replaceAll('__LANGBOT_LOCALE__', 'en_US')
  .replaceAll('__LANGBOT_BOT_UUID__', '00000000-0000-4000-8000-000000000000')
  .replaceAll('__LANGBOT_BASE_URL__', 'https://embed.test')
  .replaceAll('__LANGBOT_TURNSTILE_SITE_KEY__', 'site-key')
  .replaceAll('__LANGBOT_TURNSTILE_CONFIGURED__', 'true')
  .replaceAll('__LANGBOT_BUBBLE_ICON__', 'chat');

test('auth and session error codes suppress reconnect when the server closes', () => {
  for (const code of [
    'embed_auth_not_configured',
    'embed_session_expired',
    'embed_auth_required',
  ]) {
    const widget = launchWidget();
    widget.frame({ type: 'error', code, message: 'denied' });
    widget.closeServer();
    widget.runTimers(50);
    assert.equal(
      FakeWebSocket.instances.length,
      1,
      `${code} must not reconnect with the same token`,
    );
  }
});

test('legitimate reconnect still happens after a connected socket drops', () => {
  const widget = launchWidget();
  widget.frame({ type: 'connected', connection_id: 'c1' });
  widget.closeServer();
  assert.equal(
    widget.timers.some((timer) => timer.ms === 3000),
    true,
  );
  widget.runTimers(50);
  assert.equal(FakeWebSocket.instances.length, 2);
});

test('reconnect budget resets only after a connected frame', () => {
  const widget = launchWidget();
  for (let attempt = 0; attempt < 8; attempt += 1) {
    const current = latestSocket();
    current.onopen?.();
    widget.closeServer(current);
    widget.runTimers(50);
  }
  assert.equal(FakeWebSocket.instances.length, 6);
});

test('session expiration clears the token and the next user open re-verifies', async () => {
  let verifyCount = 0;
  const fetch = (url) => {
    if (String(url).endsWith('/turnstile/verify')) {
      verifyCount += 1;
      return Promise.resolve({
        json: async () => ({
          code: 0,
          data: { token: `session-token-${verifyCount}` },
        }),
      });
    }
    return Promise.resolve({
      json: async () => ({ code: 0, data: { messages: [] } }),
    });
  };
  const turnstile = {
    render(_container, options) {
      options.callback('challenge-token');
    },
  };
  const widget = launchWidget({
    source: configuredWidgetSource,
    fetch,
    turnstile,
    expectSocket: false,
  });
  await new Promise((resolve) => setImmediate(resolve));

  const first = FakeWebSocket.instances[0];
  assert.ok(first);
  first.onopen?.();
  assert.equal(JSON.parse(first.sent.at(-1)).token, 'session-token-1');
  first.onmessage({
    data: JSON.stringify({ type: 'connected', connection_id: 'c1' }),
  });
  first.onmessage({
    data: JSON.stringify({
      type: 'error',
      code: 'embed_session_expired',
      message: 'Unauthorized or session expired',
    }),
  });
  widget.closeServer(first);
  widget.runTimers(50);
  assert.equal(FakeWebSocket.instances.length, 1);

  widget.root.shadowRoot.querySelector('.lb-bubble').click();
  widget.root.shadowRoot.querySelector('.lb-bubble').click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(verifyCount, 2);
  assert.equal(FakeWebSocket.instances.length, 2);
  const second = FakeWebSocket.instances[1];
  second.onopen?.();
  assert.equal(JSON.parse(second.sent.at(-1)).token, 'session-token-2');
});
test('progress is transient text outside assistant answers and clears on reply', () => {
  const widget = launchWidget();
  widget.activity('wrong group', 'group');
  assert.equal(widget.status(), null);
  widget.activity('<img src=x onerror=alert(1)>');
  assert.equal(widget.status().innerHTML, '<img src=x onerror=alert(1)>');
  assert.deepEqual(widget.assistantReplies(), []);
  widget.activity('Searching again');
  assert.equal(widget.status().innerHTML, 'Searching again');
  widget.receive(assistant('answer', 'Final answer'));
  assert.equal(widget.status(), null);
  assert.deepEqual(widget.assistantReplies(), ['Final answer']);
});
