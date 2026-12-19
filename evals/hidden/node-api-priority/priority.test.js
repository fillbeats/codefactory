// Hidden check for node-api-priority.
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
});
after(() => {
  server.closeAllConnections();
  server.close();
});

test('priority defaults to normal', async () => {
  const res = await call('POST', '/todos', { title: 'plain' });
  assert.equal(res.status, 201);
  assert.equal(res.body.priority, 'normal');
});

test('priority is accepted on create and returned everywhere', async () => {
  const created = await call('POST', '/todos', { title: 'urgent thing', priority: 'high' });
  assert.equal(created.status, 201);
  assert.equal(created.body.priority, 'high');
  const fetched = await call('GET', `/todos/${created.body.id}`);
  assert.equal(fetched.body.priority, 'high');
  const listed = await call('GET', '/todos');
  assert.ok(listed.body.items.every((todo) => ['low', 'normal', 'high'].includes(todo.priority)));
});

test('invalid priority is rejected with 400', async () => {
  const res = await call('POST', '/todos', { title: 'x', priority: 'urgent' });
  assert.equal(res.status, 400);
  const res2 = await call('POST', '/todos', { title: 'x', priority: 3 });
  assert.equal(res2.status, 400);
});

test('priority can be updated, and invalid updates are rejected', async () => {
  const { body } = await call('POST', '/todos', { title: 'change me' });
  const patched = await call('PATCH', `/todos/${body.id}`, { priority: 'low' });
  assert.equal(patched.status, 200);
  assert.equal(patched.body.priority, 'low');
  const bad = await call('PATCH', `/todos/${body.id}`, { priority: 'LOW!' });
  assert.equal(bad.status, 400);
});

test('GET /todos?priority= filters', async () => {
  const res = await call('GET', '/todos?priority=high');
  assert.equal(res.status, 200);
  assert.ok(res.body.items.length >= 1);
  assert.ok(res.body.items.every((todo) => todo.priority === 'high'));
  assert.equal(res.body.total, res.body.items.length);
  const low = await call('GET', '/todos?priority=low');
  assert.ok(low.body.items.every((todo) => todo.priority === 'low'));
});
