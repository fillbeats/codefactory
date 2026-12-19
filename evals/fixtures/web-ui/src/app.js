import { renderFooter, renderList } from './render.js';
import { addItem, clearDone, removeItem, toggleItem, visibleItems } from './state.js';
import { loadState, saveState } from './storage.js';

const storage = globalThis.localStorage;
const form = document.querySelector('#add-form');
const input = form.querySelector('input[name="item"]');
const list = document.querySelector('#list');
const footer = document.querySelector('#footer');

let state = loadState(storage);

function render() {
  list.innerHTML = renderList(visibleItems(state));
  footer.innerHTML = renderFooter(state);
}

function update(next) {
  state = next;
  saveState(storage, state);
  render();
}

form.addEventListener('submit', (event) => {
  event.preventDefault();
  update(addItem(state, input.value));
  input.value = '';
  input.focus();
});

list.addEventListener('click', (event) => {
  const target = event.target.closest('[data-action]');
  const item = event.target.closest('[data-id]');
  if (!target || !item) return;
  const id = Number(item.dataset.id);
  if (target.dataset.action === 'toggle') update(toggleItem(state, id));
  if (target.dataset.action === 'remove') update(removeItem(state, id));
});

footer.addEventListener('click', (event) => {
  if (event.target.closest('[data-action="clear-done"]')) update(clearDone(state));
});

render();
