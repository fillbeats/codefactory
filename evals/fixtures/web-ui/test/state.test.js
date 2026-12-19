import assert from 'node:assert/strict';
import { test } from 'node:test';

import { addItem, clearDone, counts, createState, removeItem, toggleItem, visibleItems } from '../src/state.js';

test('addItem appends with increasing ids and trims names', () => {
  let state = createState();
  state = addItem(state, '  Milk ');
  state = addItem(state, 'Bread');
  assert.deepEqual(state.items, [
    { id: 1, name: 'Milk', done: false },
    { id: 2, name: 'Bread', done: false },
  ]);
});

test('addItem ignores blank names', () => {
  const state = createState();
  assert.equal(addItem(state, '   '), state);
});

test('createState continues ids after existing items', () => {
  const state = addItem(createState([{ id: 7, name: 'Eggs', done: false }]), 'Tea');
  assert.equal(state.items[1].id, 8);
});

test('toggleItem flips done without changing the input', () => {
  const before = addItem(createState(), 'Milk');
  const after = toggleItem(before, 1);
  assert.equal(after.items[0].done, true);
  assert.equal(before.items[0].done, false);
});

test('removeItem and clearDone', () => {
  let state = createState();
  for (const name of ['a', 'b', 'c']) state = addItem(state, name);
  state = toggleItem(state, 2);
  assert.deepEqual(
    clearDone(state).items.map((i) => i.name),
    ['a', 'c'],
  );
  assert.deepEqual(
    removeItem(state, 1).items.map((i) => i.name),
    ['b', 'c'],
  );
});

test('counts and visibleItems', () => {
  let state = createState();
  for (const name of ['a', 'b', 'c']) state = addItem(state, name);
  state = toggleItem(state, 3);
  assert.deepEqual(counts(state), { total: 3, done: 1 });
  assert.equal(visibleItems(state).length, 3);
});
