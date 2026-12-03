// No browser/service or additional test packages required:
// node --test tests/deployment-log-feed.test.cjs
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

function load(relativePath, requireMock, globals = {}) {
  const filename = path.join(__dirname, '..', relativePath);
  const code = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  const module = { exports: {} };
  vm.runInNewContext(code, { module, exports: module.exports, require: requireMock, console, ...globals }, { filename });
  return module.exports;
}

const detail = (id = 1, status = 'running', feed = true) => ({
  id, project_id: 1, status, kind: 'deploy', queued_at: null,
  ...(feed ? { log_cursor_version: 1 } : {}),
});
const item = (id, cursor, overrides = {}) => ({
  id, cursor, deployment_id: 1, deployment_target_id: 10, seq: id,
  phase: 'build', content: `log ${id}`, created_at: '2026-01-01T00:00:00Z', ...overrides,
});
const page = (items, has_more = false) => ({ items, next_cursor: items.at(-1)?.cursor ?? 0, has_more });
const deferred = () => {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
};

// A small hook lifecycle harness exercises the actual page reader, including
// effect cleanup, rerenders and user buttons, without installing a DOM library.
function mount(api) {
  const slots = [];
  const timers = new Set();
  let index = 0;
  let pendingEffects = [];
  let dirty = true;
  let deploymentId = '1';
  let tree;
  const same = (a, b) => a && b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const hooks = {
    useState(initial) {
      const slot = slots[index++] ??= { value: typeof initial === 'function' ? initial() : initial };
      return [slot.value, (value) => {
        slot.value = typeof value === 'function' ? value(slot.value) : value;
        dirty = true;
      }];
    },
    useRef(initial) { return slots[index++] ??= { current: initial }; },
    useMemo(fn, deps) {
      const i = index++;
      if (!slots[i] || !same(slots[i].deps, deps)) slots[i] = { value: fn(), deps };
      return slots[i].value;
    },
    useCallback(fn, deps) { return hooks.useMemo(() => fn, deps); },
    useEffect(fn, deps) {
      const i = index++;
      if (!slots[i] || !same(slots[i].deps, deps)) {
        const previous = slots[i];
        slots[i] = { deps };
        pendingEffects.push(() => {
          previous?.cleanup?.();
          slots[i].cleanup = fn();
        });
      }
    },
  };
  const jsx = (type, props) => ({ type, props });
  const component = load('src/app/deployments/[id]/page.tsx', (name) => {
    if (name === 'react') return hooks;
    if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'fragment' };
    if (name === 'next/navigation') return { useParams: () => ({ id: deploymentId }) };
    if (name === '@/lib/api') return { api };
    if (name === '@/lib/datetime') return { parseApiTimestamp: (value) => new Date(value) };
    if (name === 'lucide-react') return new Proxy({}, { get: (_, key) => key });
    return { __esModule: true, default: name };
  }, {
    setInterval: (fn) => { timers.add(fn); return fn; },
    clearInterval: (fn) => timers.delete(fn),
  }).default;

  function render() {
    while (dirty) {
      dirty = false;
      index = 0;
      tree = component();
      const effects = pendingEffects;
      pendingEffects = [];
      effects.forEach((fn) => fn());
    }
  }
  function text(node) {
    if (node == null || typeof node === 'boolean') return '';
    if (Array.isArray(node)) return node.map(text).join('');
    if (typeof node !== 'object') return String(node);
    return text(node.props?.children);
  }
  function findButton(node, label) {
    if (!node || typeof node !== 'object') return null;
    if (Array.isArray(node)) return node.map((child) => findButton(child, label)).find(Boolean);
    if (node.type === 'button' && text(node).trim() === label) return node;
    return findButton(node.props?.children, label);
  }
  render();
  return {
    logs: () => slots[1].value,
    error: () => slots[3].value,
    deployment: () => slots[0].value,
    text: () => text(tree),
    async flush() {
      await new Promise(setImmediate);
      render();
    },
    tick() { [...timers].forEach((fn) => fn()); },
    click(label) {
      const button = findButton(tree, label);
      assert.ok(button, `button ${label} exists`);
      button.props.onClick();
      render();
    },
    navigate(id) { deploymentId = String(id); dirty = true; render(); },
    unmount() { slots.forEach((slot) => slot?.cleanup?.()); },
  };
}

test('API preserves the legacy/download URLs and exposes cursor feed parameters', async () => {
  const urls = [];
  const { api, setToken } = load('src/lib/api.ts', require, {
    fetch: async (url) => { urls.push(url); return { ok: true, json: async () => ({}) }; },
    atob,
  });
  setToken('opaque-test-token');
  await api.getDeploymentLogsFeed(7);
  await api.getDeploymentLogsFeed(7, 123, 25);
  await api.getDeploymentLogs(7, 4);
  assert.deepEqual(urls, [
    '/api/v1/deployments/7/logs/feed?after_cursor=0&limit=1000',
    '/api/v1/deployments/7/logs/feed?after_cursor=123&limit=25',
    '/api/v1/deployments/7/logs?after_seq=4',
  ]);
  assert.equal(api.getDeploymentLogsDownloadUrl(7), '/api/v1/deployments/7/logs/download');
});

test('initial detail enables feed immediately; drains 1000+ snapshots and upserts by id, not seq', async () => {
  const cursors = [];
  const first = Array.from({ length: 1000 }, (_, i) => item(i + 1, i + 1));
  const h = mount({
    getDeploymentDetail: async () => detail(),
    getDeploymentLogsFeed: async (_, cursor) => {
      cursors.push(cursor);
      if (cursor === 0) return page(first, true);
      return page([
        item(1, 1001, { seq: 1, content: 'updated log', phase: 'custom' }),
        item(1001, 1002, { seq: 1, deployment_target_id: 20, content: 'other target' }),
      ]);
    },
    getDeploymentLogs: () => assert.fail('must not use legacy API'),
  });
  await h.flush();
  assert.deepEqual(cursors, [0, 1000]);
  assert.equal(h.logs().length, 1001);
  assert.equal(h.logs().find((row) => row.id === 1).content, 'updated log');
  assert.equal(h.logs().filter((row) => row.seq === 1).length, 2);
  assert.match(h.text(), /target 20 \/ seq 1/);
  assert.match(h.text(), /custom/);
  h.unmount();
});

test('page failure retries from last applied cursor, without hiding its error', async () => {
  const cursors = [];
  let fail = true;
  const h = mount({
    getDeploymentDetail: async () => detail(),
    getDeploymentLogsFeed: async (_, cursor) => {
      cursors.push(cursor);
      if (cursor === 0) return page([item(1, 1)], true);
      if (fail) throw new Error('page unavailable');
      return page([item(2, 2)]);
    },
  });
  await h.flush();
  assert.equal(h.logs().length, 1);
  assert.equal(h.error(), 'page unavailable');
  fail = false;
  h.tick();
  await h.flush();
  assert.deepEqual(cursors, [0, 1, 1]);
  assert.equal(h.logs().length, 2);
  assert.equal(h.error(), null);
  h.unmount();
});

test('queued and terminal deployments continue polling; overlapping/manual calls are serialized', async () => {
  for (const status of ['queued', 'running', 'success', 'failed', 'cancelled']) {
    const late = deferred();
    const cursors = [];
    const h = mount({
      getDeploymentDetail: async () => detail(1, status),
      getDeploymentLogsFeed: async (_, cursor) => {
        cursors.push(cursor);
        if (cursors.length === 1) return page([item(1, 1)]);
        return late.promise;
      },
    });
    await h.flush();
    h.tick();
    await h.flush();
    h.tick();
    h.click('Refresh');
    assert.deepEqual(cursors, [0, 1]);
    late.resolve(page([item(2, 2, { seq: 0 })]));
    await h.flush();
    assert.equal(h.logs().length, 2, status);
    h.unmount();
  }
});

test('pause discards in-flight page and resume replays it from the unchanged cursor', async () => {
  const late = deferred();
  const cursors = [];
  const h = mount({
    getDeploymentDetail: async () => detail(),
    getDeploymentLogsFeed: async (_, cursor) => {
      cursors.push(cursor);
      if (cursors.length === 1) return page([item(1, 1)]);
      if (cursors.length === 2) return late.promise;
      return page([item(2, 2)]);
    },
  });
  await h.flush();
  h.tick();
  await h.flush();
  h.click('Pause');
  late.resolve(page([item(2, 2)]));
  await h.flush();
  h.tick();
  assert.equal(h.logs().length, 1);
  assert.deepEqual(cursors, [0, 1]);
  h.click('Auto-refresh');
  h.tick();
  await h.flush();
  assert.deepEqual(cursors, [0, 1, 1]);
  assert.equal(h.logs().length, 2);
  h.unmount();
});

test('navigation discards old feed and detail responses and starts new deployment at cursor zero', async () => {
  for (const delayedStage of ['detail', 'feed']) {
    const old = deferred();
    const calls = [];
    const h = mount({
      getDeploymentDetail: async (id) => id === 1 && delayedStage === 'detail' ? old.promise : detail(id),
      getDeploymentLogsFeed: async (id, cursor) => {
        calls.push([id, cursor]);
        if (id === 1) return old.promise;
        return page([item(2, 20, { deployment_id: 2, content: 'new deployment' })]);
      },
    });
    await h.flush();
    h.navigate(2);
    await h.flush();
    old.resolve(delayedStage === 'detail' ? detail(1) : page([item(1, 1)]));
    await h.flush();
    assert.equal(h.deployment().id, 2);
    assert.equal(h.logs().length, 1);
    assert.equal(h.logs()[0].deployment_id, 2);
    assert.ok(calls.some(([id, cursor]) => id === 2 && cursor === 0));
    h.unmount();
  }
});

test('old Core keeps after_seq fallback and visibly warns about its limitations', async () => {
  const afterSeq = [];
  const h = mount({
    getDeploymentDetail: async () => detail(1, 'success', false),
    getDeploymentLogs: async (_, seq) => {
      afterSeq.push(seq);
      return seq === undefined ? [item(1, 1, { seq: 5 })] : [item(2, 2, { seq: 6 })];
    },
    getDeploymentLogsFeed: () => assert.fail('old Core must use legacy API'),
  });
  await h.flush();
  assert.match(h.text(), /Legacy Core log polling/);
  h.tick();
  await h.flush();
  assert.deepEqual(afterSeq, [undefined, 5]);
  assert.equal(h.logs().length, 2);
  h.unmount();
});

test('malformed non-advancing feed fails visibly without advancing or spinning', async () => {
  const cursors = [];
  const h = mount({
    getDeploymentDetail: async () => detail(),
    getDeploymentLogsFeed: async (_, cursor) => {
      cursors.push(cursor);
      return { items: [item(1, 1)], next_cursor: 99, has_more: true };
    },
  });
  await h.flush();
  assert.equal(h.logs().length, 0);
  assert.match(h.error(), /Invalid deployment log feed page/);
  h.tick();
  await h.flush();
  assert.deepEqual(cursors, [0, 0]);
  h.unmount();
});

test('empty pages retain cursor; late lower-sequence snapshots still arrive', async () => {
  const cursors = [];
  const h = mount({
    getDeploymentDetail: async () => detail(1, 'success'),
    getDeploymentLogsFeed: async (_, cursor) => {
      cursors.push(cursor);
      if (cursors.length === 1) return page([item(1, 12, { seq: 99 })]);
      if (cursors.length === 2) return { items: [], next_cursor: cursor, has_more: false };
      return page([item(2, 20, { seq: 1 })]);
    },
  });
  await h.flush();
  h.tick();
  await h.flush();
  assert.equal(h.error(), null);
  h.tick();
  await h.flush();
  assert.deepEqual(cursors, [0, 12, 12]);
  assert.equal(h.logs().length, 2);
  assert.equal(h.logs()[1].seq, 1);
  h.unmount();
});

test('Core capability upgrade replays feed from zero and merges legacy rows by id', async () => {
  let supportsFeed = false;
  const cursors = [];
  const h = mount({
    getDeploymentDetail: async () => detail(1, 'success', supportsFeed),
    getDeploymentLogs: async () => [item(1, 1, { seq: 99 })],
    getDeploymentLogsFeed: async (_, cursor) => {
      cursors.push(cursor);
      return page([item(1, 3, { seq: 99, content: 'revised' }), item(2, 4, { seq: 1 })]);
    },
  });
  await h.flush();
  supportsFeed = true;
  h.tick();
  await h.flush();
  assert.deepEqual(cursors, [0]);
  assert.equal(h.logs().length, 2);
  assert.equal(h.logs()[0].content, 'revised');
  assert.doesNotMatch(h.text(), /Legacy Core log polling/);
  h.unmount();
});
