/**
 * Unit tests for the afterSettle scoping helpers: initializers must operate on
 * the swapped subtree (evt.detail.target) and not rescan unrelated siblings.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

class FakeElement {
  constructor(matching = [], children = [], parent = null, isConnected = true) {
    this.matching = matching;
    this.children = children;
    this.parent = parent;
    this.isConnected = isConnected;
    this.scanned = 0;
  }
  matches(sel) { return this.matching.includes(sel); }
  closest(sel) { return this.matches(sel) ? this : this.parent ? this.parent.closest(sel) : null; }
  querySelector(sel) { this.scanned++; return this.children.find((c) => c.matches(sel)) || null; }
  querySelectorAll(sel) { this.scanned++; return this.children.filter((c) => c.matches(sel)); }
}
globalThis.Element = FakeElement;
const listeners = {};
globalThis.document = {
  addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
  querySelectorAll() { throw new Error('document must not be rescanned'); },
};

const mod = await import('./.build/htmx-scope.mjs');

test('settleRoot returns the swapped element when connected, else falls back for outerHTML', () => {
  const el = new FakeElement();
  assert.equal(mod.settleRoot({ detail: { target: el } }), el);
  const detached = new FakeElement([], [], null, false);
  const connectedParent = new FakeElement();
  assert.equal(mod.settleRoot({ detail: { target: detached }, target: connectedParent }), connectedParent);
  assert.equal(mod.settleRoot({ detail: { target: detached }, target: detached }), globalThis.document);
  assert.equal(mod.settleRoot({ detail: {} }), globalThis.document);
  assert.equal(mod.settleRoot(null), globalThis.document);
});

test('settleAffects skips unrelated swaps and accepts related ones', () => {
  const toast = new FakeElement(['.toast']);
  assert.equal(mod.settleAffects(toast, 'form'), false);
  const form = new FakeElement(['form']);
  assert.equal(mod.settleAffects(form, 'form'), true);
  const wrapper = new FakeElement([], [form]);
  assert.equal(mod.settleAffects(wrapper, 'form'), true);
  const inside = new FakeElement([], [], form);
  assert.equal(mod.settleAffects(inside, 'form'), true);
});

test('queryWithin includes the root itself and stays inside it', () => {
  const child = new FakeElement(['form']);
  const root = new FakeElement(['form'], [child]);
  assert.deepEqual(mod.queryWithin(root, 'form'), [root, child]);
});

test('onSettle runs on the swapped target only, registers once per handler', () => {
  const calls = [];
  const handler = (root) => calls.push(root);
  mod.onSettle(handler, 'form');
  mod.onSettle(handler, 'form');
  assert.equal(listeners['htmx:afterSettle'].length, 1);
  const toast = new FakeElement(['.toast']);
  const form = new FakeElement(['form']);
  listeners['htmx:afterSettle'][0]({ detail: { target: toast } });
  listeners['htmx:afterSettle'][0]({ detail: { target: form } });
  assert.deepEqual(calls, [form]);
});
