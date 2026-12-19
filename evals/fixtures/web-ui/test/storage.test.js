import assert from 'node:assert/strict';
import { test } from 'node:test';

import { addItem, createState } from '../src/state.js';
import { STORAGE_KEY, loadState, saveState } from '../src/storage.js';

function memoryStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => data.set(key, String(value)),
  };
}

test('save then load round-trips the items', () => {
  const storage = memoryStorage();
  saveState(storage, addItem(createState(), 'Milk'));
  assert.deepEqual(loadState(storage).items, [{ id: 1, name: 'Milk', done: false }]);
});

test('broken data loads as an empty list', () => {
  assert.deepEqual(loadState(memoryStorage({ [STORAGE_KEY]: '{oops' })).items, []);
  assert.deepEqual(loadState(memoryStorage({ [STORAGE_KEY]: '{"a":1}' })).items, []);
  assert.deepEqual(loadState(undefined).items, []);
});

test('storage errors are ignored when saving', () => {
  const storage = {
    setItem() {
      throw new Error('quota');
    },
  };
  assert.doesNotThrow(() => saveState(storage, createState()));
});
