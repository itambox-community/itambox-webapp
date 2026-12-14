/**
 * Public custody sign-off portal: signature pad, clear button and submit guard.
 *
 * Loaded as its own small bundle (dist/sign-portal.js) because the portal is a
 * standalone page that does not carry the application bundle. Translated
 * messages are delivered through data-* attributes on the form, so the page
 * needs no inline executable script.
 */

interface Point {
  x: number;
  y: number;
}

export function initSignPortal(root: Document = document): void {
  const canvas = root.getElementById('signature-canvas') as HTMLCanvasElement | null;
  const clearBtn = root.getElementById('clear-canvas-btn') as HTMLButtonElement | null;
  const form = root.getElementById('custody-sign-form') as HTMLFormElement | null;
  const signatureInput = root.getElementById('signature-input') as HTMLInputElement | null;
  const ctx = canvas ? canvas.getContext('2d') : null;
  if (!canvas || !ctx || !clearBtn || !form || !signatureInput) return;

  const signatureRequiredMessage = form.dataset.signatureRequiredMessage || '';
  const declineConfirmMessage = form.dataset.declineConfirmMessage || '';

  let pathDrawn = false;
  let isDrawing = false;
  let lastX = 0;
  let lastY = 0;

  // Size the backing store to the displayed size times the device pixel
  // ratio. Assigning canvas.width wipes the bitmap, so only resize when the
  // size really changed (mobile browsers fire "resize" while scrolling) and
  // repaint what was already drawn.
  function resizeCanvas(): void {
    if (!canvas || !ctx) return;
    const rect = canvas.getBoundingClientRect();
    // Capped at 2 to keep the submitted PNG small.
    const ratio = Math.min(window.devicePixelRatio || 1, 2);
    const width = Math.round(rect.width * ratio);
    const height = Math.round(rect.height * ratio);
    if (width === canvas.width && height === canvas.height) return;

    let previous: HTMLCanvasElement | null = null;
    if (pathDrawn && canvas.width > 0 && canvas.height > 0) {
      previous = document.createElement('canvas');
      previous.width = canvas.width;
      previous.height = canvas.height;
      previous.getContext('2d')?.drawImage(canvas, 0, 0);
    }
    canvas.width = width;
    canvas.height = height;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    if (previous) ctx.drawImage(previous, 0, 0, width, height);
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.strokeStyle = '#000000';
    ctx.lineWidth = 3;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
  }

  function getCoords(e: MouseEvent | TouchEvent): Point {
    const rect = canvas!.getBoundingClientRect();
    if ('touches' in e && e.touches.length > 0) {
      return { x: e.touches[0].clientX - rect.left, y: e.touches[0].clientY - rect.top };
    }
    const mouse = e as MouseEvent;
    return { x: mouse.clientX - rect.left, y: mouse.clientY - rect.top };
  }

  function startDrawing(e: MouseEvent | TouchEvent): void {
    isDrawing = true;
    const coords = getCoords(e);
    lastX = coords.x;
    lastY = coords.y;
    pathDrawn = true;
  }

  function draw(e: MouseEvent | TouchEvent): void {
    if (!isDrawing || !ctx) return;
    const coords = getCoords(e);
    ctx.beginPath();
    ctx.moveTo(lastX, lastY);
    ctx.lineTo(coords.x, coords.y);
    ctx.stroke();
    lastX = coords.x;
    lastY = coords.y;
  }

  function stopDrawing(): void {
    isDrawing = false;
  }

  resizeCanvas();
  window.addEventListener('resize', resizeCanvas);

  canvas.addEventListener('mousedown', startDrawing);
  canvas.addEventListener('mousemove', draw);
  canvas.addEventListener('mouseup', stopDrawing);
  canvas.addEventListener('mouseleave', stopDrawing);

  canvas.addEventListener('touchstart', (e: TouchEvent) => {
    e.preventDefault();
    startDrawing(e);
  });
  canvas.addEventListener('touchmove', (e: TouchEvent) => {
    e.preventDefault();
    draw(e);
  });
  canvas.addEventListener('touchend', (e: TouchEvent) => {
    e.preventDefault();
    stopDrawing();
  });

  clearBtn.addEventListener('click', () => {
    ctx.save();
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.restore();
    signatureInput.value = 'empty';
    pathDrawn = false;
  });

  form.addEventListener('submit', (e: SubmitEvent) => {
    if (form.dataset.previewBlock) {
      e.preventDefault();
      window.alert(form.dataset.previewBlock);
      return;
    }
    const submitter = e.submitter as HTMLButtonElement | null;
    if (submitter && submitter.value === 'decline') {
      // Declining is final; ask once before submitting it.
      if (!window.confirm(declineConfirmMessage)) {
        e.preventDefault();
        return;
      }
      signatureInput.value = 'empty';
      return;
    }
    if (!pathDrawn) {
      e.preventDefault();
      window.alert(signatureRequiredMessage);
      return;
    }
    signatureInput.value = canvas.toDataURL('image/png');
  });
}

if (typeof document !== 'undefined') {
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => initSignPortal(document));
  } else {
    initSignPortal(document);
  }
}
