import { counts } from './state.js';

const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

export function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (char) => HTML_ESCAPES[char]);
}

/** One list item. Buttons and checkboxes carry data-action for app.js's event delegation. */
export function renderItem(item) {
  const name = escapeHtml(item.name);
  return [
    `<li class="item${item.done ? ' done' : ''}" data-id="${item.id}">`,
    `<label><input type="checkbox" data-action="toggle"${item.done ? ' checked' : ''} /> <span class="name">${name}</span></label>`,
    `<button type="button" class="remove" data-action="remove" aria-label="Remove ${name}">×</button>`,
    '</li>',
  ].join('');
}

export function renderList(items) {
  if (items.length === 0) return '<li class="empty">Nothing on the list yet.</li>';
  return items.map(renderItem).join('');
}

export function renderFooter(state) {
  const { total, done } = counts(state);
  const label = `${total} ${total === 1 ? 'item' : 'items'}`;
  const clear = done > 0 ? '<button type="button" data-action="clear-done">Clear done</button>' : '';
  return `<span class="count">${label}</span>${clear}`;
}
