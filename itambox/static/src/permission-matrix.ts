/**
 * ITAMbox — Permission Matrix Toggles.
 *
 * Provides row, column, and group toggles for complex permission matrices.
 */

import { onSettle, queryWithin } from './htmx-scope';
(function () {
  function initPermissionMatrix(root: ParentNode = document) {
    // 1. Column toggles
    const colToggles = queryWithin(root, '.col-toggle');
    colToggles.forEach(toggle => {
      if ((toggle as any)._matrix_init) return;
      (toggle as any)._matrix_init = true;
      toggle.addEventListener('change', function (this: HTMLInputElement) {
        // Capture desired state before dispatching (see row-toggle note below).
        const desired = this.checked;
        const action = this.getAttribute('data-action');
        const targetClass = `.${action}-checkbox input[type="checkbox"]`;
        const targetCheckboxes = queryWithin(root, targetClass);
        targetCheckboxes.forEach(cb => {
          (cb as HTMLInputElement).checked = desired;
          cb.dispatchEvent(new Event('change', { bubbles: true }));
        });
      });
    });

    // 2. Group toggles
    const groupToggleBtns = queryWithin(root, '.toggle-group-btn');
    groupToggleBtns.forEach(btn => {
      if ((btn as any)._matrix_init) return;
      (btn as any)._matrix_init = true;
      btn.addEventListener('click', function (this: HTMLElement) {
        const groupName = this.getAttribute('data-group');
        const rowSelector = `.${groupName}-row`;
        const groupRows = queryWithin(root, rowSelector);
        
        let anyUnchecked = false;
        groupRows.forEach(row => {
          const checkboxes = row.querySelectorAll('td input[type="checkbox"]:not(.row-toggle-check)');
          checkboxes.forEach(cb => {
            if (!(cb as HTMLInputElement).checked) {
              anyUnchecked = true;
            }
          });
        });

        groupRows.forEach(row => {
          const checkboxes = row.querySelectorAll('td input[type="checkbox"]');
          checkboxes.forEach(cb => {
            (cb as HTMLInputElement).checked = anyUnchecked;
            cb.dispatchEvent(new Event('change', { bubbles: true }));
          });
        });
      });
    });

    // 3. Row toggles
    const rowToggleChecks = queryWithin(root, '.row-toggle-check') as unknown as NodeListOf<HTMLInputElement>;
    rowToggleChecks.forEach(toggle => {
      if ((toggle as any)._matrix_init) return;
      (toggle as any)._matrix_init = true;
      const row = toggle.closest('tr');
      if (!row) return;
      const checkboxes = row.querySelectorAll('td input[type="checkbox"]:not(.row-toggle-check)') as NodeListOf<HTMLInputElement>;
      
      const updateToggleState = () => {
        let allChecked = true;
        checkboxes.forEach(cb => {
          if (!cb.checked) allChecked = false;
        });
        toggle.checked = allChecked;
      };

      // Initialize state on load
      updateToggleState();

      toggle.addEventListener('change', function (this: HTMLInputElement) {
        // Capture the desired state up-front. Dispatching 'change' on each checkbox
        // re-runs updateToggleState, which flips THIS toggle's own .checked mid-loop
        // (not all boxes are checked yet) — re-reading this.checked would then leave
        // every box after the first unchecked. Use the captured value instead.
        const desired = this.checked;
        checkboxes.forEach(cb => {
          cb.checked = desired;
          cb.dispatchEvent(new Event('change', { bubbles: true }));
        });
      });

      checkboxes.forEach(cb => {
        cb.addEventListener('change', updateToggleState);
      });
    });

    // 4. Preset picker
    // A preset pre-checks the matrix client-side from a server-supplied map of
    // preset -> matrix field names (perm_<key>_<action>). This is a convenience
    // only: the checkboxes are the source of truth and the server's escalation
    // guard re-validates the final grant on submit, so a preset can never grant
    // a permission the user could not have checked by hand.
    const presetPicker = root.querySelector('[data-role-preset-picker]') as HTMLSelectElement | null;
    if (presetPicker && !(presetPicker as any)._matrix_init) {
      (presetPicker as any)._matrix_init = true;

      let presetMap: Record<string, string[]> = {};
      const mapEl = document.getElementById('role-preset-field-map');
      if (mapEl && mapEl.textContent) {
        try {
          presetMap = JSON.parse(mapEl.textContent) as Record<string, string[]>;
        } catch (_e) {
          presetMap = {};
        }
      }

      presetPicker.addEventListener('change', function (this: HTMLSelectElement) {
        const fields = presetMap[this.value];
        if (!fields) return;
        const wanted = new Set(fields);
        // Only touch matrix checkboxes (those inside the *-checkbox cells), never
        // the row/column toggles or the custom-perm boxes.
        const matrixBoxes = document.querySelectorAll(
          '.read-checkbox input[type="checkbox"], .create-checkbox input[type="checkbox"], ' +
          '.edit-checkbox input[type="checkbox"], .delete-checkbox input[type="checkbox"]'
        ) as NodeListOf<HTMLInputElement>;
        matrixBoxes.forEach(cb => {
          cb.checked = wanted.has(cb.getAttribute('name') || '');
          // Notify row/column toggle listeners so their state stays in sync.
          cb.dispatchEvent(new Event('change', { bubbles: true }));
        });
      });
    }

  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => initPermissionMatrix(document));
  } else {
    initPermissionMatrix(document);
  }
  onSettle((root) => initPermissionMatrix(root), '.col-toggle, .toggle-group-btn, .row-toggle-check, [data-role-preset-picker]');
})();
