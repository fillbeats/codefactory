import assert from 'node:assert/strict';
import { afterEach, beforeEach, describe, test } from 'node:test';

import { TodoStore } from '../src/store.js';
import { request, startServer } from './helpers.js';

describe('/todos', () => {
  let server;
  let store;

  beforeEach(async () => {
    store = new TodoStore(() => new Date('2025-01-01T00:00:00Z'));
    server = await startServer({ store });
  });

  afterEach(() => server.close());

  test('creates a todo', async () => {
    const res = await request(server.baseUrl, 'POST', '/todos', { title: '  Buy milk  ' });
    assert.equal(res.status, 201);
    assert.deepEqual(res.body, {
      id: 1,
      title: 'Buy milk',
      done: false,
      createdAt: '2025-01-01T00:00:00.000Z',
      updatedAt: '2025-01-01T00:00:00.000Z',
    });
  });

  test('rejects a missing title', async () => {
    const res = await request(server.baseUrl, 'POST', '/todos', {});
    assert.equal(res.status, 400);
    assert.equal(res.body.error, 'title is required');
  });

  test('rejects unknown fields', async () => {
    const res = await request(server.baseUrl, 'POST', '/todos', { title: 'x', colour: 'red' });
    assert.equal(res.status, 400);
    assert.equal(res.body.error, 'unknown field: colour');
  });

  test('lists todos with total', async () => {
    store.create({ title: 'a' });
    store.create({ title: 'b' });
    const res = await request(server.baseUrl, 'GET', '/todos');
    assert.equal(res.status, 200);
    assert.equal(res.body.total, 2);
    assert.deepEqual(
      res.body.items.map((t) => t.title),
      ['a', 'b'],
    );
  });

  test('paginates with limit and offset', async () => {
    for (const title of ['a', 'b', 'c', 'd']) store.create({ title });
    const res = await request(server.baseUrl, 'GET', '/todos?limit=2&offset=1');
    assert.equal(res.body.total, 4);
    assert.deepEqual(
      res.body.items.map((t) => t.title),
      ['b', 'c'],
    );
  });

  test('rejects a bad limit', async () => {
    const res = await request(server.baseUrl, 'GET', '/todos?limit=0');
    assert.equal(res.status, 400);
  });

  test('filters done todos', async () => {
    store.create({ title: 'a' });
    store.create({ title: 'b', done: true });
    const res = await request(server.baseUrl, 'GET', '/todos?done=true');
    assert.deepEqual(
      res.body.items.map((t) => t.title),
      ['b'],
    );
  });

  test('gets, updates and deletes a todo', async () => {
    const { id } = store.create({ title: 'a' });

    const got = await request(server.baseUrl, 'GET', `/todos/${id}`);
    assert.equal(got.body.title, 'a');

    const patched = await request(server.baseUrl, 'PATCH', `/todos/${id}`, { done: true });
    assert.equal(patched.status, 200);
    assert.equal(patched.body.done, true);

    const deleted = await request(server.baseUrl, 'DELETE', `/todos/${id}`);
    assert.equal(deleted.status, 204);

    const missing = await request(server.baseUrl, 'GET', `/todos/${id}`);
    assert.equal(missing.status, 404);
  });

  test('rejects an empty update', async () => {
    const { id } = store.create({ title: 'a' });
    const res = await request(server.baseUrl, 'PATCH', `/todos/${id}`, {});
    assert.equal(res.status, 400);
  });
});
