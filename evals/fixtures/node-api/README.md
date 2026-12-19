# node-api

A small JSON API for todos, built on Node's built-in `http` module. No dependencies.

```bash
npm start        # listens on PORT (default 3000)
npm test         # node:test
```

## Endpoints

| Method | Path | Does |
|---|---|---|
| GET | `/todos?done=&limit=&offset=` | List todos. `done` filters by state; `limit` is 1–100 (default 50). Returns `{ total, items }`. |
| POST | `/todos` | Create a todo from `{ "title": string, "done"?: boolean }`. Returns 201 and the todo. |
| GET | `/todos/:id` | One todo, or 404. |
| PATCH | `/todos/:id` | Update `title` and/or `done`. Returns the todo. |
| DELETE | `/todos/:id` | Delete. Returns 204. |

Errors are JSON: `{ "error": "message" }`.

## Layout

- `src/server.js`: `createApp()` builds the server; running the file starts it.
- `src/router.js`: a tiny router with `:param` paths.
- `src/http-utils.js`: JSON responses, body parsing, `HttpError`.
- `src/validate.js`: input validation.
- `src/store.js`: in-memory `TodoStore`.
- `src/routes/todos.js`: the `/todos` routes.
- `test/`: tests on `node:test`, using `test/helpers.js` to start a server on a free port.
