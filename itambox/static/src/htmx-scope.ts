/**
 * Shared helpers for scoping `htmx:afterSettle` initializers.
 *
 * Initializers used to rescan the whole document on every settle, including
 * out-of-band toast and notification polls. They now receive the swapped
 * element (`evt.detail.target`) as their root and run only when that subtree
 * can contain what they wire up. The initial `DOMContentLoaded` run keeps using
 * `document`. Listeners are registered on `document` and de-duplicated per
 * handler so a module evaluated twice never double-binds.
 */

const registered = new WeakSet<object>();

/**
 * Root an afterSettle initializer should scan: the swapped element when it is
 * still connected to the document, else the document. `hx-swap="outerHTML"`
 * replaces `evt.detail.target` with new DOM so the old target is detached; in
 * that case falling back to `document` ensures the newly inserted subtree is
 * still initialized.
 */
export function settleRoot(evt: Event | null | undefined): ParentNode {
  const target = (evt as CustomEvent | null | undefined)?.detail?.target;
  if (target instanceof Element && target.isConnected) return target;
  const eventTarget = evt?.target;
  if (eventTarget instanceof Element && eventTarget.isConnected) return eventTarget;
  return document;
}

/**
 * True when the swapped subtree is, contains, or sits inside an element
 * matching `selector`. A non-element target means "unknown", so it counts as a
 * match and the initializer falls back to a full scan.
 */
export function settleAffects(root: ParentNode, selector: string): boolean {
  if (!(root instanceof Element)) return true;
  return root.matches(selector) || root.querySelector(selector) !== null || root.closest(selector) !== null;
}

/** Elements matching `selector` in `root`, including `root` itself. */
export function queryWithin<T extends Element = Element>(root: ParentNode, selector: string): T[] {
  const found = Array.from(root.querySelectorAll<T>(selector));
  if (root instanceof Element && root.matches(selector)) found.unshift(root as unknown as T);
  return found;
}

/**
 * Register `handler` for `htmx:afterSettle` on `document`, once per handler.
 * When `selector` is given the handler only runs if the swapped subtree
 * relates to it.
 */
export function onSettle(handler: (root: ParentNode, evt: Event) => void, selector?: string): void {
  if (typeof document === 'undefined' || registered.has(handler)) return;
  registered.add(handler);
  document.addEventListener('htmx:afterSettle', (evt: Event) => {
    const root = settleRoot(evt);
    if (selector && !settleAffects(root, selector)) return;
    handler(root, evt);
  });
}
