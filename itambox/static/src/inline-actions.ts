/**
 * CSP-safe replacements for inline event handlers.
 *
 * data-confirm="msg"         — intercept form submit; show confirm() before proceeding
 * data-copy-input="#selector" — copy the referenced input's value to clipboard
 * data-copy-value="literal"  — copy a literal string to clipboard
 * data-action="print"        — call window.print()
 * data-clear-refocus="id"    — on form submit, clear + refocus the input #id (rapid scan)
 * data-preview-block="msg"   — on form submit, preventDefault and alert(msg) (preview mode)
 *
 * For copy buttons, data-copy-feedback sets the temporary success label (default "Copied!").
 */

import { onSettle } from './htmx-scope';
(function () {
  function handleConfirm(evt: Event): void {
    const btn = evt.currentTarget as HTMLButtonElement;
    const msg = btn.getAttribute('data-confirm') || gettext('Are you sure?');
    if (!confirm(msg)) {
      evt.preventDefault();
    }
  }

  function handleCopy(evt: Event): void {
    const btn = evt.currentTarget as HTMLButtonElement;
    let text: string | null = null;

    const inputSel = btn.getAttribute('data-copy-input');
    if (inputSel) {
      const input = document.querySelector<HTMLInputElement>(inputSel);
      text = input ? input.value : null;
    } else {
      text = btn.getAttribute('data-copy-value');
    }

    if (!text) return;

    navigator.clipboard.writeText(text).then(function () {
      const feedback = btn.getAttribute('data-copy-feedback') || gettext('Copied!');
      if (btn.getAttribute('data-copy-original') === null) {
        // Stash the real label once: on repeated clicks within the feedback
        // window the current textContent is already the feedback text, and
        // using it as the new "original" would leave the button stuck on
        // "Copied!"; during the feedback interval, current textContent is already feedback text,
        btn.setAttribute('data-copy-original', btn.textContent || '');
      }
      btn.textContent = feedback;
      setTimeout(function () {
        btn.textContent = btn.getAttribute('data-copy-original') || '';
        btn.removeAttribute('data-copy-original');
      }, 2000);
    }).catch(function () {
      // Clipboard access can be denied (InPrivate, unfocused window, headless
      // context). Fail visibly instead of silently doing nothing.
      console.warn('ITAMbox: clipboard write denied — handoff link not copied.');
    });
  }

  function handleFill(evt: Event): void {
    evt.preventDefault();
    const el = evt.currentTarget as HTMLElement;
    const targetId = el.getAttribute('data-fill-target');
    const value = el.getAttribute('data-fill-value') || '';
    if (!targetId) return;
    const input = document.getElementById(targetId) as HTMLInputElement | null;
    if (input) {
      input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new Event('change', { bubbles: true }));
    }
  }

  function handlePrint(): void {
    window.print();
  }

  function handleClearRefocus(evt: Event): void {
    const form = evt.currentTarget as HTMLElement;
    const targetId = form.getAttribute('data-clear-refocus');
    if (!targetId) return;
    // Defer so the value is captured/submitted before we clear it (mirrors the
    // previous inline setTimeout used for rapid barcode scanning).
    setTimeout(function () {
      const input = document.getElementById(targetId) as HTMLInputElement | null;
      if (input) {
        input.value = '';
        input.focus();
      }
    }, 50);
  }

  function handlePreviewBlock(evt: Event): void {
    evt.preventDefault();
    const form = evt.currentTarget as HTMLElement;
    const msg = form.getAttribute('data-preview-block') || gettext('This action is disabled in preview mode.');
    alert(msg);
  }

  function bind(root: ParentNode): void {
    root.querySelectorAll<HTMLButtonElement>('[data-confirm]').forEach(function (btn) {
      if ((btn as any)._inlineActionsBound) return;
      (btn as any)._inlineActionsBound = true;
      btn.addEventListener('click', handleConfirm);
    });

    root.querySelectorAll<HTMLElement>('[data-fill-target]').forEach(function (el) {
      if ((el as any)._inlineActionsBound) return;
      (el as any)._inlineActionsBound = true;
      el.addEventListener('click', handleFill);
    });

    root.querySelectorAll<HTMLButtonElement>('[data-copy-input], [data-copy-value]').forEach(function (btn) {
      if ((btn as any)._inlineActionsBound) return;
      (btn as any)._inlineActionsBound = true;
      btn.addEventListener('click', handleCopy);
    });

    root.querySelectorAll<HTMLButtonElement>('[data-action="print"]').forEach(function (btn) {
      if ((btn as any)._inlineActionsBound) return;
      (btn as any)._inlineActionsBound = true;
      btn.addEventListener('click', handlePrint);
    });

    root.querySelectorAll<HTMLFormElement>('[data-clear-refocus]').forEach(function (form) {
      if ((form as any)._inlineActionsBound) return;
      (form as any)._inlineActionsBound = true;
      form.addEventListener('submit', handleClearRefocus);
    });

    root.querySelectorAll<HTMLFormElement>('[data-preview-block]').forEach(function (form) {
      if ((form as any)._inlineActionsBound) return;
      (form as any)._inlineActionsBound = true;
      form.addEventListener('submit', handlePreviewBlock);
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    bind(document);
  });

  onSettle(function (root) {
    bind(root);
  });
})();
