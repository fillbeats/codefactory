import { HttpError, readJson, sendEmpty, sendJson } from '../http-utils.js';
import { parseIntParam, validateTodoInput } from '../validate.js';

function parseId(params) {
  const id = Number(params.id);
  if (!Number.isInteger(id) || id < 1) throw new HttpError(404, 'todo not found');
  return id;
}

/**
 * Register the /todos routes.
 * @param {import('../router.js').Router} router
 * @param {import('../store.js').TodoStore} store
 */
export function registerTodoRoutes(router, store) {
  router.get('/todos', ({ res, query }) => {
    const done = query.has('done') ? Boolean(query.get('done')) : undefined;
    const limit = parseIntParam(query, 'limit', { min: 1, max: 100, fallback: 50 });
    const offset = parseIntParam(query, 'offset', { min: 0, max: Number.MAX_SAFE_INTEGER, fallback: 0 });
    sendJson(res, 200, store.list({ done, limit, offset }));
  });

  router.post('/todos', async ({ req, res }) => {
    const input = validateTodoInput(await readJson(req));
    sendJson(res, 201, store.create(input));
  });

  router.get('/todos/:id', ({ res, params }) => {
    const todo = store.get(parseId(params));
    if (!todo) throw new HttpError(404, 'todo not found');
    sendJson(res, 200, todo);
  });

  router.patch('/todos/:id', async ({ req, res, params }) => {
    const id = parseId(params);
    const changes = validateTodoInput(await readJson(req), { partial: true });
    const todo = store.update(id, changes);
    if (!todo) throw new HttpError(404, 'todo not found');
    sendJson(res, 200, todo);
  });

  router.delete('/todos/:id', ({ res, params }) => {
    if (!store.remove(parseId(params))) throw new HttpError(404, 'todo not found');
    sendEmpty(res, 204);
  });
}
