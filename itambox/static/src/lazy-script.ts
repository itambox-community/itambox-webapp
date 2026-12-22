/**
 * CSP-safe same-origin lazy script loader with in-flight promise deduplication.
 *
 * Scripts are loaded via `<script src="...">` from `'self'` (no inline code,
 * no eval) and cached per URL so repeated HTMX swaps never re-inject tags.
 */

const loadedScripts = new Map<string, Promise<void>>();

export function loadScriptOnce(url: string): Promise<void> {
  if (!url) {
    return Promise.resolve();
  }
  const existing = loadedScripts.get(url);
  if (existing) {
    return existing;
  }

  const promise = new Promise<void>((resolve, reject) => {
    const existingTag = Array.from(document.scripts).find((script) => script.getAttribute('src') === url);
    if (existingTag) {
      resolve();
      return;
    }

    const script = document.createElement('script');
    script.src = url;
    script.async = false;
    script.addEventListener('load', () => resolve(), { once: true });
    script.addEventListener(
      'error',
      () => {
        loadedScripts.delete(url);
        script.remove();
        reject(new Error(`Failed to load script: ${url}`));
      },
      { once: true }
    );
    document.head.appendChild(script);
  });

  loadedScripts.set(url, promise);
  return promise;
}
