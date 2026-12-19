// Hidden check for node-api-health. Staged into .cf-hidden/ only for the check stage.
import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';

import { createApp } from '../src/server.js';

let server;
let baseUrl;
before(async () => {
  server = createApp();
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
});
after(() => {
  server.closeAllConnections();
  server.close();
});

test('GET /health returns 200 and {"ok": true} as JSON', async () => {
  const response = await fetch(`${baseUrl}/health`);
  assert.equal(response.status, 200);
  assert.match(response.headers.get('content-type') ?? '', /application\/json/);
  assert.deepEqual(await response.json(), { ok: true });
});

test('existing routes still work', async () => {
  const response = await fetch(`${baseUrl}/todos`);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { total: 0, items: [] });
});
