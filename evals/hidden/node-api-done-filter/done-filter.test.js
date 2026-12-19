// Hidden check for node-api-done-filter.
import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';

import { createApp } from '../src/server.js';

let server;
let baseUrl;

async function call(method, path, body) {
  const response = await fetch(`${baseUrl}${path}`, {
    method,
    headers: body ? { 'content-type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await response.text();
  return { status: response.status, body: text ? JSON.parse(text) : null };
}

before(async () => {
  server = createApp();
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
  await call('POST', '/todos', { title: 'open one' });
  await call('POST', '/todos', { title: 'finished', done: true });
  await call('POST', '/todos', { title: 'open two' });
});
after(() => {
  server.closeAllConnections();
  server.close();
});

const titles = (res) => res.body.items.map((todo) => todo.title);

test('?done=false returns only open todos', async () => {
  const res = await call('GET', '/todos?done=false');
  assert.equal(res.status, 200);
  assert.deepEqual(titles(res), ['open one', 'open two']);
  assert.equal(res.body.total, 2);
});

test('?done=true returns only finished todos', async () => {
  const res = await call('GET', '/todos?done=true');
  assert.deepEqual(titles(res), ['finished']);
  assert.equal(res.body.total, 1);
});

test('no filter returns everything', async () => {
  const res = await call('GET', '/todos');
  assert.equal(res.body.total, 3);
});
