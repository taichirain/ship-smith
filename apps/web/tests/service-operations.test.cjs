const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const ts = require('typescript');
const path = require('node:path');
const root = path.join(__dirname, '..');
const code = ts.transpileModule(fs.readFileSync(path.join(root, 'src/lib/service-operations.ts'), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText;
const moduleMock = { exports: {} };
vm.runInNewContext(code, { exports: moduleMock.exports });
const { resolveServiceName, serviceOperationError } = moduleMock.exports;

test('Compose service identifiers and legacy names resolve without guessing ambiguous matches', () => {
  const services = ['api', 'web', 'worker-light'];
  assert.equal(resolveServiceName('web', services), 'web');
  assert.equal(resolveServiceName('alpha-forge-dev-web-1', services), 'web');
  assert.equal(resolveServiceName('alpha-forge-dev-worker-light-2', services), 'worker-light');
  assert.equal(resolveServiceName('forge_web_1', services), 'web');
  assert.equal(resolveServiceName('other-db-1', services), 'other-db-1');
  assert.equal(resolveServiceName('forge-worker-light-1', ['light', 'worker-light']), 'forge-worker-light-1');
});

// Execute the real submit handler with mocked state/API boundaries.
const page = ts.createSourceFile('page.tsx', fs.readFileSync(path.join(root, 'src/app/projects/[id]/page.tsx'), 'utf8'),
  ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
let handler;
function visit(node) {
  if (ts.isFunctionDeclaration(node) && node.name?.text === 'confirmStopProject') handler = node.getText(page);
  ts.forEachChild(node, visit);
}
visit(page);
const handlerCode = ts.transpileModule(handler, { compilerOptions: { target: ts.ScriptTarget.ES2020 } }).outputText;
function setup(fail) {
  const state = { error: null, modal: true, deploying: false, requests: [] };
  const context = {
    project: {}, projectId: 7, stopMode: 'partial', stopServices: ['web'],
    canStopService: (s) => s === 'web', serviceOperationError,
    setStopError: (v) => { state.error = v; },
    setError: () => assert.fail('stop errors must not use page-level state'),
    setShowStopModal: (v) => { state.modal = v; },
    setDeploying: (v) => { state.deploying = v; }, loadData: async () => {},
    api: { stopProject: async (id, services) => {
      state.requests.push([id, services]);
      if (fail) throw new Error(fail);
    } },
  };
  vm.createContext(context);
  vm.runInContext(handlerCode, context);
  return { state, context };
}

test('API rejection remains inside the open modal and releases loading state', async () => {
  const { state, context } = setup('services must be a subset of app_services for app scope');
  await context.confirmStopProject();
  assert.match(state.error, /Application Services/);
  assert.equal(state.modal, true);
  assert.equal(state.deploying, false);
});

test('successful partial stop submits only selected service and closes modal', async () => {
  const { state, context } = setup();
  await context.confirmStopProject();
  assert.deepEqual(state.requests, [[7, ['web']]]);
  assert.equal(state.modal, false);
  assert.equal(state.error, null);
});

test('empty or out-of-scope selection is rejected without submitting', async () => {
  for (const services of [[], ['db']]) {
    const { state, context } = setup();
    context.stopServices = services;
    await context.confirmStopProject();
    assert.ok(state.error);
    assert.equal(state.requests.length, 0);
    assert.equal(state.modal, true);
  }
});
