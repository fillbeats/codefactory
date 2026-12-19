// Hidden check for web-ui-filters.
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { renderFilters } from '../src/render.js';
import { addItem, createState, setFilter, toggleItem, visibleItems } from '../src/state.js';

function sample() {
  let state = createState();
  for (const name of ['milk', 'bread', 'eggs']) state = addItem(state, name);
  const bread = state.items.find((item) => item.name === 'bread');
  return toggleItem(state, bread.id);
}

const names = (items) => items.map((item) => item.name);

test('a new state shows all items', () => {
  const state = sample();
  assert.equal(state.filter, 'all');
  assert.deepEqual(names(visibleItems(state)), ['milk', 'bread', 'eggs']);
});

test('setFilter returns a new state and filters the visible items', () => {
  const state = sample();
  const active = setFilter(state, 'active');
  assert.equal(active.filter, 'active');
  assert.equal(state.filter, 'all', 'setFilter must not change its input');
  assert.deepEqual(names(visibleItems(active)), ['milk', 'eggs']);
  assert.deepEqual(names(visibleItems(setFilter(state, 'done'))), ['bread']);
  assert.deepEqual(names(visibleItems(setFilter(active, 'all'))), ['milk', 'bread', 'eggs']);
});

test('the filter survives other changes', () => {
  const state = addItem(setFilter(sample(), 'active'), 'tea');
  assert.equal(state.filter, 'active');
  assert.deepEqual(names(visibleItems(state)), ['milk', 'eggs', 'tea']);
});

function buttons(html) {
  return [...html.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)].map(([, attrs, label]) => ({
    filter: /data-filter="([^"]*)"/.exec(attrs)?.[1],
    pressed: /aria-pressed="([^"]*)"/.exec(attrs)?.[1],
    label: label.replace(/<[^>]*>/g, '').trim(),
  }));
}

test('renderFilters renders three buttons with the current one pressed', () => {
  for (const current of ['all', 'active', 'done']) {
    const found = buttons(renderFilters(current));
    assert.equal(found.length, 3, `three buttons for ${current}`);
    assert.deepEqual(
      found.map((b) => b.filter),
      ['all', 'active', 'done'],
    );
    assert.deepEqual(
      found.map((b) => b.label),
      ['All', 'Active', 'Done'],
    );
    for (const button of found) {
      assert.equal(button.pressed, button.filter === current ? 'true' : 'false');
    }
  }
});
