// Hidden check for node-api-safe-writes.
import assert from 'node:assert/strict';
import { afterEach, beforeEach, test } from 'node:test';

import { createApp } from '../src/server.js';
import { TodoStore } from '../src/store.js';

let server;
let baseUrl;
let clock;

async function call(method, path, body, headers = {}) {
  const response = await fetch(`${baseUrl}${path}`, {
    method,
    headers: { ...(body ? { 'content-type': 'application/json' } : {}), ...headers },
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await response.text();
  return {
    status: response.status,
    etag: response.headers.get('etag'),
    replay: response.headers.get('idempotent-replay'),
    body: text ? JSON.parse(text) : null,
  };
}
const post = (body, key) => call('POST', '/todos', body, key === undefined ? {} : { 'idempotency-key': key });
const total = async () => (await call('GET', '/todos')).body.total;

beforeEach(async () => {
  clock = new Date('2024-01-01T00:00:00Z');
  server = createApp({ store: new TodoStore(() => new Date(clock)) });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
});
const stop = () => { server?.closeAllConnections(); server?.close(); };
afterEach(stop);

test('single todos carry a strong ETag that changes with every update', async () => {
  const created = await post({ title: 'a' });
  assert.match(created.etag, /^"[^"]+"$/);
  assert.deepEqual(Object.keys(created.body).sort(), ['createdAt', 'done', 'id', 'title', 'updatedAt']);
  const path = `/todos/${created.body.id}`;
  assert.equal((await call('GET', path)).etag, created.etag);
  const seen = new Set([created.etag]);
  for (let i = 0; i < 3; i++) seen.add((await call('PATCH', path, { title: 'a' })).etag); // the clock stands still
  assert.equal(seen.size, 4);
  assert.ok(seen.has((await call('GET', path)).etag));
  assert.deepEqual(Object.keys((await call('GET', '/todos')).body.items[0]).sort(), [
    'createdAt', 'done', 'id', 'title', 'updatedAt',
  ]);
});

test('If-Match guards PATCH and DELETE', async () => {
  const { body, etag } = await post({ title: 'a' });
  const path = `/todos/${body.id}`;
  const second = await call('PATCH', path, { title: 'b' }, { 'if-match': etag });
  assert.equal(second.status, 200);
  assert.equal((await call('PATCH', path, { title: 'c' }, { 'if-match': etag })).status, 412);
  assert.equal((await call('DELETE', path, undefined, { 'if-match': etag })).status, 412);
  assert.equal((await call('PATCH', path, { title: 'c' }, { 'if-match': `W/${second.etag}` })).status, 412);
  const now = await call('GET', path);
  assert.equal(now.body.title, 'b');
  assert.equal(now.etag, second.etag);
  const listed = await call('PATCH', path, { title: 'd' }, { 'if-match': `"nope" , ${second.etag}` });
  assert.equal(listed.status, 200);
  assert.equal((await call('PATCH', path, { title: 'e' }, { 'if-match': '*' })).status, 200);
  assert.equal((await call('PATCH', path, { title: 'f' })).status, 200);
  assert.equal((await call('PATCH', '/todos/999', { title: 'x' }, { 'if-match': '*' })).status, 404);
  assert.equal((await call('DELETE', '/todos/999', undefined, { 'if-match': '"x"' })).status, 404);
  assert.equal((await call('DELETE', path, undefined, { 'if-match': '*' })).status, 204);
});

test('a repeated POST replays the first response', async () => {
  const first = await post({ title: 'a' }, 'k1');
  assert.equal(first.status, 201);
  assert.equal(first.replay, null);
  await call('PATCH', `/todos/${first.body.id}`, { title: 'changed' });
  const again = await post({ done: false, title: ' a ' }, 'k1');
  assert.deepEqual([again.status, again.body, again.etag, again.replay], [201, first.body, first.etag, 'true']);
  assert.equal(await total(), 1);
  await call('DELETE', `/todos/${first.body.id}`);
  assert.deepEqual((await post({ title: 'a' }, 'k1')).body, first.body);
  assert.equal(await total(), 0);
  assert.equal((await post({ title: 'a', done: true }, 'k1')).status, 422);
  assert.equal((await post({ title: 'a' }, 'k2')).replay, null);
  assert.equal(await total(), 1);
});

test('concurrent repeats create one todo', async () => {
  const all = await Promise.all(Array.from({ length: 20 }, () => post({ title: 'a' }, 'same')));
  assert.equal(new Set(all.map((r) => r.body.id)).size, 1);
  assert.equal(all.filter((r) => r.replay === null).length, 1);
  assert.equal(await total(), 1);
});

test('bad keys are refused and failed requests do not use a key up', async () => {
  assert.equal((await post({ title: 'a' }, '')).status, 400);
  assert.equal((await post({ title: 'a' }, 'x'.repeat(101))).status, 400);
  assert.equal((await post({ title: 'a' }, 'x'.repeat(100))).status, 201);
  assert.equal((await post({ title: '' }, 'k')).status, 400);
  assert.equal((await post({ title: 'fixed' }, 'k')).status, 201);
});

test('keys expire after 24 hours, counted from their first use', async () => {
  await post({ title: 'a' }, 'k');
  clock = new Date('2024-01-01T23:59:59Z');
  assert.equal((await post({ title: 'a' }, 'k')).replay, 'true');
  clock = new Date('2024-01-02T00:00:01Z');
  const fresh = await post({ title: 'b' }, 'k');
  assert.deepEqual([fresh.status, fresh.replay], [201, null]);
});

test('at most 1,000 keys are remembered, oldest dropped first', async () => {
  for (let i = 0; i < 1001; i++) await post({ title: 't' }, `k${i}`);
  assert.equal((await post({ title: 't' }, 'k1')).replay, 'true');
  assert.equal((await post({ title: 't' }, 'k1000')).replay, 'true');
  assert.equal((await post({ title: 't' }, 'k0')).replay, null);
});
