// Hidden check for web-ui-items-left.
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { renderFooter } from '../src/render.js';
import { addItem, createState, toggleItem } from '../src/state.js';

function withItems(names, doneNames = []) {
  let state = createState();
  for (const name of names) state = addItem(state, name);
  for (const item of state.items) if (doneNames.includes(item.name)) state = toggleItem(state, item.id);
  return state;
}

const text = (html) =>
  html
    .replace(/<button[\s\S]*?<\/button>/g, ' ')
    .replace(/<[^>]*>/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();

test('counts items not yet done', () => {
  assert.equal(text(renderFooter(withItems(['a', 'b', 'c'], ['b']))), '2 items left');
});

test('singular for one', () => {
  assert.equal(text(renderFooter(withItems(['a', 'b'], ['a']))), '1 item left');
});

test('zero when all are done or the list is empty', () => {
  assert.equal(text(renderFooter(withItems(['a'], ['a']))), '0 items left');
  assert.equal(text(renderFooter(createState())), '0 items left');
});

test('the Clear done button still appears only when something is done', () => {
  assert.match(renderFooter(withItems(['a', 'b'], ['a'])), /data-action="clear-done"/);
  assert.doesNotMatch(renderFooter(withItems(['a', 'b'])), /data-action="clear-done"/);
});
