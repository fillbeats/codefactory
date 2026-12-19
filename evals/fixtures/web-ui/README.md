# web-ui

A shopping list in one static page: plain HTML, CSS and JavaScript modules, no build step and no dependencies. Open
`index.html` through any static file server (`python3 -m http.server`), since browsers do not load modules from
`file://`.

```bash
npm test     # node:test; no browser needed
```

## Layout

- `index.html`: the page.
- `styles.css`: styles; colours and spacing are CSS variables at the top.
- `src/state.js`: the list state and pure functions that return a new state (`addItem`, `toggleItem`, …).
- `src/render.js`: pure functions that turn state into HTML strings.
- `src/storage.js`: saving to and loading from `localStorage`.
- `src/app.js`: connects the page to state and rendering. The only file that touches the DOM.
- `test/`: tests for state, rendering and storage.

Logic and rendering stay pure so they can be tested in Node. Keep DOM access in `app.js`.
