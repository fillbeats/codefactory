import http from 'node:http';
import { pathToFileURL } from 'node:url';

import { Router } from './router.js';
import { registerTodoRoutes } from './routes/todos.js';
import { TodoStore } from './store.js';

/**
 * Build the HTTP server with all routes. It is not listening yet.
 * @param {{ store?: TodoStore }} [options]
 * @returns {http.Server}
 */
export function createApp({ store = new TodoStore() } = {}) {
  const router = new Router();
  registerTodoRoutes(router, store);
  return http.createServer((req, res) => router.handle(req, res));
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isMain) {
  const port = Number(process.env.PORT ?? 3000);
  createApp().listen(port, () => {
    console.log(`node-api listening on http://localhost:${port}`);
  });
}
