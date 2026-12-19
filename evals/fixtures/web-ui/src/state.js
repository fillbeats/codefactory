/**
 * Shopping list state. Every function returns a new state and leaves its input unchanged.
 * @typedef {{ id: number, name: string, done: boolean }} Item
 * @typedef {{ items: Item[], nextId: number }} State
 */

export const MAX_NAME_LENGTH = 80;

/** @param {Item[]} [items] @returns {State} */
export function createState(items = []) {
  const nextId = items.reduce((max, item) => Math.max(max, item.id), 0) + 1;
  return { items: items.map((item) => ({ ...item })), nextId };
}

/** Add an item. Blank names are ignored; names are trimmed and cut to MAX_NAME_LENGTH. */
export function addItem(state, name) {
  const clean = String(name).trim().slice(0, MAX_NAME_LENGTH);
  if (clean === '') return state;
  return {
    ...state,
    items: [...state.items, { id: state.nextId, name: clean, done: false }],
    nextId: state.nextId + 1,
  };
}

export function toggleItem(state, id) {
  return {
    ...state,
    items: state.items.map((item) => (item.id === id ? { ...item, done: !item.done } : item)),
  };
}

export function removeItem(state, id) {
  return { ...state, items: state.items.filter((item) => item.id !== id) };
}

export function clearDone(state) {
  return { ...state, items: state.items.filter((item) => !item.done) };
}

/** The items to show in the list. */
export function visibleItems(state) {
  return state.items;
}

/** @returns {{ total: number, done: number }} */
export function counts(state) {
  const done = state.items.filter((item) => item.done).length;
  return { total: state.items.length, done };
}
