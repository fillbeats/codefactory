import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';

import { request, startServer } from './helpers.js';

let server;
before(async () => {
  server = await startServer();
});
after(() => server.close());

test('unknown paths return 404 as JSON', async () => {
  const res = await request(server.baseUrl, 'GET', '/nope');
  assert.equal(res.status, 404);
  assert.match(res.headers.get('content-type'), /application\/json/);
  assert.deepEqual(res.body, { error: 'not found' });
});

test('known paths with the wrong method return 405', async () => {
  const res = await request(server.baseUrl, 'PUT', '/todos');
  assert.equal(res.status, 405);
});

test('invalid JSON returns 400', async () => {
  const response = await fetch(`${server.baseUrl}/todos`, { method: 'POST', body: '{not json' });
  assert.equal(response.status, 400);
});
