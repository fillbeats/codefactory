import assert from 'node:assert/strict';
import { test } from 'node:test';

import { escapeHtml, renderFooter, renderItem, renderList } from '../src/render.js';
import { addItem, createState, toggleItem } from '../src/state.js';

test('escapeHtml escapes markup', () => {
  assert.equal(escapeHtml('<b>"Tom" & \'Jerry\'</b>'), '&lt;b&gt;&quot;Tom&quot; &amp; &#39;Jerry&#39;&lt;/b&gt;');
});

test('renderItem marks done items and escapes names', () => {
  const html = renderItem({ id: 4, name: '<script>', done: true });
  assert.match(html, /^<li class="item done" data-id="4">/);
  assert.match(html, /checked/);
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /<script>/);
});

test('renderList shows an empty message', () => {
  assert.match(renderList([]), /class="empty"/);
});

test('renderFooter counts items and offers to clear done ones', () => {
  let state = addItem(addItem(createState(), 'a'), 'b');
  assert.equal(renderFooter(state), '<span class="count">2 items</span>');
  state = toggleItem(state, 1);
  assert.match(renderFooter(state), /data-action="clear-done"/);
  assert.match(renderFooter(addItem(createState(), 'a')), />1 item</);
});
