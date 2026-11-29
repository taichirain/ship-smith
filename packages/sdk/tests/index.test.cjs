const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { createFlagsClient } = require('../dist/index.js');

test('reads flat flag files and recovers after invalid content', () => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'shipsmith-sdk-'));
  const flagsFilePath = path.join(directory, 'flags.json');
  const client = createFlagsClient({ flagsFilePath, cacheTTL: 0 });

  try {
    assert.equal(client.isEnabled('checkout'), false);
    fs.writeFileSync(flagsFilePath, JSON.stringify({ checkout: true, legacy: false }));
    assert.equal(client.isEnabled('checkout'), true);
    assert.deepEqual(client.getAllFlags(), { checkout: true, legacy: false });

    fs.writeFileSync(flagsFilePath, JSON.stringify({ checkout: false, legacy: 'yes' }));
    client.clearCache();
    assert.deepEqual(client.getAllFlags(), { checkout: false, legacy: false });

    fs.writeFileSync(flagsFilePath, '{invalid');
    client.clearCache();
    assert.deepEqual(client.getAllFlags(), {});
  } finally {
    fs.rmSync(directory, { recursive: true, force: true });
  }
});
