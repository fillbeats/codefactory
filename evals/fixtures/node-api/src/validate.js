import { HttpError } from './http-utils.js';

export const MAX_TITLE_LENGTH = 200;
const TODO_FIELDS = new Set(['title', 'done']);

/**
 * Validate a todo from a request body.
 * @param {unknown} body
 * @param {{ partial?: boolean }} [options] partial: true for updates, where every field is optional
 * @returns {{ title?: string, done?: boolean }}
 */
export function validateTodoInput(body, { partial = false } = {}) {
  if (body === null || typeof body !== 'object' || Array.isArray(body)) {
    throw new HttpError(400, 'body must be a JSON object');
  }
  for (const key of Object.keys(body)) {
    if (!TODO_FIELDS.has(key)) throw new HttpError(400, `unknown field: ${key}`);
  }

  const result = {};
  if ('title' in body) {
    if (typeof body.title !== 'string' || body.title.trim() === '') {
      throw new HttpError(400, 'title must be a non-empty string');
    }
    if (body.title.length > MAX_TITLE_LENGTH) {
      throw new HttpError(400, `title must be at most ${MAX_TITLE_LENGTH} characters`);
    }
    result.title = body.title.trim();
  } else if (!partial) {
    throw new HttpError(400, 'title is required');
  }

  if ('done' in body) {
    if (typeof body.done !== 'boolean') throw new HttpError(400, 'done must be a boolean');
    result.done = body.done;
  }

  if (partial && Object.keys(result).length === 0) {
    throw new HttpError(400, 'nothing to update');
  }
  return result;
}

/**
 * Read an integer query parameter.
 * @param {URLSearchParams} query
 * @param {string} name
 * @param {{ min: number, max: number, fallback: number }} range
 */
export function parseIntParam(query, name, { min, max, fallback }) {
  const raw = query.get(name);
  if (raw === null || raw === '') return fallback;
  const value = Number(raw);
  if (!Number.isInteger(value) || value < min || value > max) {
    throw new HttpError(400, `${name} must be an integer from ${min} to ${max}`);
  }
  return value;
}
