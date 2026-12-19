import { createState } from './state.js';

export const STORAGE_KEY = 'shopping-list';

/** Load state from a Storage-like object. Missing or broken data gives an empty list. */
export function loadState(storage) {
  try {
    const raw = storage?.getItem(STORAGE_KEY);
    if (!raw) return createState();
    const items = JSON.parse(raw);
    if (!Array.isArray(items)) return createState();
    return createState(
      items
        .filter((item) => Number.isInteger(item?.id) && typeof item.name === 'string')
        .map((item) => ({ id: item.id, name: item.name, done: Boolean(item.done) })),
    );
  } catch {
    return createState();
  }
}

/** Save the items. Storage errors (quota, private mode) are ignored: the list still works for this visit. */
export function saveState(storage, state) {
  try {
    storage?.setItem(STORAGE_KEY, JSON.stringify(state.items));
  } catch {
    // Ignored on purpose; see above.
  }
}
