const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const ts = require('typescript');

function mount(api) {
  const slots = [], timers = new Set();
  let cursor = 0, effects = [], dirty = true, tree;
  const hooks = {
    useState(initial) {
      const i = cursor++;
      slots[i] ??= { value: initial };
      return [slots[i].value, (value) => { slots[i].value = value; dirty = true; }];
    },
    useEffect(fn, deps) {
      const i = cursor++;
      if (!slots[i] || deps.some((value, j) => value !== slots[i].deps[j])) {
        const previous = slots[i];
        slots[i] = { deps };
        effects.push(() => { previous?.cleanup?.(); slots[i].cleanup = fn(); });
      }
    },
  };
  const module = { exports: {} };
  const jsx = (type, props) => ({ type, props });
  const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src/components/AgentUpgradePanel.tsx'), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  vm.runInNewContext(code, { exports: module.exports, require: (name) => {
    if (name === 'react') return hooks;
    if (name === '@/lib/api') return { api };
    return { jsx, jsxs: jsx };
  }, setInterval: (fn) => { timers.add(fn); return fn; }, clearInterval: (fn) => timers.delete(fn) });
  function render() {
    while (dirty) {
      dirty = false; cursor = 0;
      tree = module.exports.default({ projectId: 7 });
      const pending = effects; effects = []; pending.forEach((fn) => fn());
    }
  }
  function find(node, pred) {
    if (!node || typeof node !== 'object') return null;
    if (Array.isArray(node)) return node.map((n) => find(n, pred)).find(Boolean);
    return pred(node) ? node : find(node.props?.children, pred);
  }
  render();
  return {
    async flush() { for (let i = 0; i < 10; i++) { await Promise.resolve(); render(); } },
    button: () => find(tree, (n) => n.type === 'button'),
    alert: () => find(tree, (n) => n.props?.role === 'alert')?.props.children,
    status: () => find(tree, (n) => n.props?.role === 'status')?.props.children,
    tick: () => timers.forEach((fn) => fn()),
  };
}
const info = { available: true, supported: true, current_version: '0.1.0+old', release: { version: '0.1.0+new' } };

test('button queues upgrade then waits for restart confirmation before reporting success', async () => {
  const calls = [];
  let status = 'running';
  const h = mount({
    getAgentUpgrade: async () => info,
    upgradeAgent: async (id) => { calls.push(id); return { deployment_id: 12, version: '0.1.0+new' }; },
    getDeployment: async () => ({ status }),
  });
  await h.flush();
  assert.equal(h.button().props.disabled, false);
  await h.button().props.onClick(); await h.flush();
  assert.deepEqual(calls, [7]);
  assert.equal(h.button().props.disabled, true);
  assert.match(h.status(), /等待 Agent 重启/);
  status = 'success'; h.tick(); await h.flush();
  assert.match(h.status(), /升级完成/);
});

test('failed submission is shown locally and permits retry', async () => {
  const h = mount({ getAgentUpgrade: async () => info, upgradeAgent: async () => { throw new Error('Agent busy'); } });
  await h.flush(); await h.button().props.onClick(); await h.flush();
  assert.equal(h.alert(), 'Agent busy');
  assert.equal(h.button().props.disabled, false);
});

test('matching normalized release and unsupported Agents cannot submit upgrades', async () => {
  for (const entry of [
    { ...info, current_version: '0.1.0+new-build', release: { version: '0.1.0+new.build' } },
    { ...info, supported: false },
  ]) {
    const h = mount({ getAgentUpgrade: async () => entry });
    await h.flush(); assert.equal(h.button().props.disabled, true);
  }
});
