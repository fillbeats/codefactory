import { HttpError, sendJson } from './http-utils.js';

/**
 * A minimal router. Paths may contain `:name` segments, which are passed to the handler as `params.name`.
 * Handlers receive `{ req, res, url, params, query }` and may be async.
 */
export class Router {
  #routes = [];

  add(method, pattern, handler) {
    const keys = [];
    const source = pattern.replace(/\/:([A-Za-z_][A-Za-z0-9_]*)/g, (_, key) => {
      keys.push(key);
      return '/([^/]+)';
    });
    this.#routes.push({ method, regex: new RegExp(`^${source}/?$`), keys, handler });
    return this;
  }

  get(pattern, handler) {
    return this.add('GET', pattern, handler);
  }

  post(pattern, handler) {
    return this.add('POST', pattern, handler);
  }

  patch(pattern, handler) {
    return this.add('PATCH', pattern, handler);
  }

  delete(pattern, handler) {
    return this.add('DELETE', pattern, handler);
  }

  async handle(req, res) {
    const url = new URL(req.url ?? '/', 'http://localhost');
    try {
      let pathMatched = false;
      for (const route of this.#routes) {
        const match = route.regex.exec(url.pathname);
        if (!match) continue;
        pathMatched = true;
        if (route.method !== req.method) continue;
        const params = Object.fromEntries(route.keys.map((key, i) => [key, decodeURIComponent(match[i + 1])]));
        await route.handler({ req, res, url, params, query: url.searchParams });
        return;
      }
      throw pathMatched ? new HttpError(405, 'method not allowed') : new HttpError(404, 'not found');
    } catch (err) {
      if (err instanceof HttpError) {
        sendJson(res, err.status, { error: err.message });
        return;
      }
      console.error(err);
      sendJson(res, 500, { error: 'internal error' });
    }
  }
}
