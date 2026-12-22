/**
 * Global Ctrl/Cmd+K — command palette.
 *
 * Fetches permission- and tenant-scoped quick actions, navigation entries,
 * workspace switches and live search results from the command palette
 * endpoint, renders them with DOM APIs, and supports full keyboard navigation.
 */

interface PaletteItem {
    id: string;
    title: string;
    subtitle?: string;
    icon?: string;
    url: string;
    action: string;
}

interface PaletteGroup {
    id: string;
    label: string;
    items: PaletteItem[];
}

interface PaletteResponse {
    query: string;
    groups: PaletteGroup[];
}

const MODAL_ID = 'command-palette-modal';
const INPUT_ID = 'command-palette-input';
const RESULTS_ID = 'command-palette-results';
const DEBOUNCE_MS = 150;

let activeIndex = -1;
let optionElements: HTMLElement[] = [];
let paletteItems: PaletteItem[] = [];
let requestController: AbortController | null = null;
let debounceTimer: number | undefined;
let lastFocusedElement: HTMLElement | null = null;

const boundModals = new WeakSet<HTMLElement>();

function getModal(): HTMLElement | null {
    return document.getElementById(MODAL_ID);
}

function getInput(): HTMLInputElement | null {
    return document.getElementById(INPUT_ID) as HTMLInputElement | null;
}

function getResults(): HTMLElement | null {
    return document.getElementById(RESULTS_ID);
}

function restoreGlobalSearchFallback(): void {
    const input = document.getElementById('global-search-input') as HTMLInputElement | null;
    if (input) {
        input.focus();
        input.select();
    }
}

function setActiveOption(index: number, scroll: boolean): void {
    if (optionElements.length === 0) {
        activeIndex = -1;
        return;
    }
    activeIndex = ((index % optionElements.length) + optionElements.length) % optionElements.length;
    optionElements.forEach((option, optionIndex) => {
        option.setAttribute('aria-selected', optionIndex === activeIndex ? 'true' : 'false');
    });
    const activeOption = optionElements[activeIndex];
    const input = getInput();
    if (input) {
        input.setAttribute('aria-activedescendant', activeOption.id);
    }
    if (scroll) {
        activeOption.scrollIntoView({ block: 'nearest' });
    }
}

function moveActiveOption(delta: number): void {
    if (paletteItems.length === 0) {
        return;
    }
    if (activeIndex < 0) {
        setActiveOption(0, true);
        return;
    }
    setActiveOption(activeIndex + delta, true);
}

function clearResults(container: HTMLElement): void {
    while (container.firstChild) {
        container.removeChild(container.firstChild);
    }
}

function renderEmptyState(container: HTMLElement, message: string): void {
    const empty = document.createElement('div');
    empty.className = 'command-palette-empty';
    empty.textContent = message;
    container.appendChild(empty);
}

function createOptionElement(item: PaletteItem, index: number): HTMLElement {
    const option = document.createElement('div');
    option.id = `command-palette-option-${index}`;
    option.className = 'command-palette-item';
    option.setAttribute('role', 'option');
    option.setAttribute('aria-selected', 'false');

    if (item.icon) {
        const icon = document.createElement('i');
        const iconName = item.icon.replace(/[^a-z0-9-]/gi, '');
        icon.className = `mdi ${iconName || 'mdi-command'}`;
        icon.setAttribute('aria-hidden', 'true');
        option.appendChild(icon);
    }

    const text = document.createElement('span');
    text.className = 'command-palette-item-text';

    const title = document.createElement('span');
    title.className = 'command-palette-item-title';
    title.textContent = item.title;
    text.appendChild(title);

    if (item.subtitle) {
        const subtitle = document.createElement('span');
        subtitle.className = 'command-palette-item-subtitle';
        subtitle.textContent = item.subtitle;
        text.appendChild(subtitle);
    }

    option.appendChild(text);
    option.addEventListener('mousedown', (event: MouseEvent) => {
        event.preventDefault();
    });
    option.addEventListener('click', () => activateItem(item));
    return option;
}

function renderGroups(groups: PaletteGroup[]): void {
    const results = getResults();
    if (!results) {
        return;
    }
    clearResults(results);
    paletteItems = [];
    optionElements = [];
    activeIndex = -1;
    const input = getInput();
    if (input) {
        input.removeAttribute('aria-activedescendant');
    }

    let optionIndex = 0;
    groups.forEach((group, groupIndex) => {
        if (!Array.isArray(group.items) || group.items.length === 0) {
            return;
        }
        const groupElement = document.createElement('div');
        groupElement.className = 'command-palette-group';
        groupElement.setAttribute('role', 'group');
        const labelId = `command-palette-group-${groupIndex}`;
        groupElement.setAttribute('aria-labelledby', labelId);

        const label = document.createElement('div');
        label.id = labelId;
        label.className = 'command-palette-group-label';
        label.textContent = group.label;
        groupElement.appendChild(label);

        group.items.forEach((item) => {
            const option = createOptionElement(item, optionIndex);
            groupElement.appendChild(option);
            paletteItems.push(item);
            optionElements.push(option);
            optionIndex += 1;
        });
        results.appendChild(groupElement);
    });

    if (paletteItems.length > 0) {
        setActiveOption(0, false);
    } else {
        renderEmptyState(results, gettext('No commands found'));
    }
}

function closePalette(): void {
    const modal = getModal();
    if (!modal) {
        return;
    }
    try {
        bootstrap.Modal.getOrCreateInstance(modal).hide();
    } catch (_e) {
        modal.classList.remove('show');
        modal.setAttribute('aria-hidden', 'true');
    }
}

function activateItem(item: PaletteItem): void {
    if (item.action === 'open-scanner') {
        closePalette();
        const scannerButton = document.getElementById('global-open-scanner-btn') as HTMLButtonElement | null;
        if (scannerButton) {
            window.setTimeout(() => scannerButton.click(), 0);
            return;
        }
        const scannerModal = document.getElementById('global-scanner-modal');
        if (scannerModal) {
            scannerModal.classList.add('is-open');
        }
        return;
    }
    if (item.url) {
        closePalette();
        window.location.assign(item.url);
    }
}

function renderError(): void {
    const results = getResults();
    if (!results) {
        return;
    }
    clearResults(results);
    paletteItems = [];
    optionElements = [];
    activeIndex = -1;
    const input = getInput();
    if (input) {
        input.removeAttribute('aria-activedescendant');
    }
    renderEmptyState(results, gettext('Unable to load commands'));
}

async function fetchCommands(query: string): Promise<void> {
    const modal = getModal();
    if (!modal) {
        return;
    }
    const paletteUrl = modal.dataset.paletteUrl;
    if (!paletteUrl) {
        renderError();
        return;
    }

    if (requestController) {
        requestController.abort();
    }
    const controller = new AbortController();
    requestController = controller;

    try {
        const url = new URL(paletteUrl, window.location.origin);
        url.searchParams.set('q', query);
        const response = await fetch(url.toString(), {
            credentials: 'same-origin',
            headers: {
                Accept: 'application/json',
                'X-Requested-With': 'XMLHttpRequest',
            },
            signal: controller.signal,
        });
        if (!response.ok) {
            throw new Error(`HTTP ${response.status}`);
        }
        const data = (await response.json()) as PaletteResponse;
        if (controller.signal.aborted) {
            return;
        }
        renderGroups(Array.isArray(data.groups) ? data.groups : []);
    } catch (error) {
        if (controller.signal.aborted) {
            return;
        }
        if (error instanceof DOMException && error.name === 'AbortError') {
            return;
        }
        renderError();
    } finally {
        if (requestController === controller) {
            requestController = null;
        }
    }
}

function handleInputKeydown(event: KeyboardEvent): void {
    if (event.key === 'ArrowDown') {
        event.preventDefault();
        moveActiveOption(1);
        return;
    }
    if (event.key === 'ArrowUp') {
        event.preventDefault();
        moveActiveOption(-1);
        return;
    }
    if (event.key === 'Enter') {
        if (activeIndex >= 0 && activeIndex < paletteItems.length) {
            event.preventDefault();
            activateItem(paletteItems[activeIndex]);
        }
        return;
    }
    if (event.key === 'Escape') {
        event.preventDefault();
        closePalette();
    }
}

function handleInput(): void {
    const input = getInput();
    if (!input) {
        return;
    }
    const query = input.value.trim();
    if (debounceTimer !== undefined) {
        window.clearTimeout(debounceTimer);
    }
    debounceTimer = window.setTimeout(() => {
        debounceTimer = undefined;
        void fetchCommands(query);
    }, DEBOUNCE_MS);
}

function bindModal(modal: HTMLElement): void {
    if (boundModals.has(modal)) {
        return;
    }
    boundModals.add(modal);

    modal.addEventListener('shown.bs.modal', () => {
        const input = getInput();
        if (input) {
            input.focus();
            input.select();
        }
        void fetchCommands(input ? input.value.trim() : '');
    });

    modal.addEventListener('hidden.bs.modal', () => {
        if (requestController) {
            requestController.abort();
            requestController = null;
        }
        if (debounceTimer !== undefined) {
            window.clearTimeout(debounceTimer);
            debounceTimer = undefined;
        }
        activeIndex = -1;
        optionElements = [];
        paletteItems = [];
        if (lastFocusedElement && lastFocusedElement.isConnected) {
            lastFocusedElement.focus();
        }
        lastFocusedElement = null;
    });

    const input = modal.querySelector<HTMLInputElement>(`#${INPUT_ID}`);
    if (input) {
        input.addEventListener('input', handleInput);
        input.addEventListener('keydown', handleInputKeydown);
    }
}

function openPalette(): void {
    const modal = getModal();
    if (!modal) {
        restoreGlobalSearchFallback();
        return;
    }
    bindModal(modal);
    lastFocusedElement = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    bootstrap.Modal.getOrCreateInstance(modal).show();
}

function togglePalette(): void {
    const modal = getModal();
    if (!modal) {
        restoreGlobalSearchFallback();
        return;
    }
    bindModal(modal);
    if (modal.classList.contains('show')) {
        bootstrap.Modal.getOrCreateInstance(modal).hide();
        return;
    }
    openPalette();
}

document.addEventListener('keydown', (event: KeyboardEvent): void => {
    if (!(event.ctrlKey || event.metaKey) || event.altKey || event.key.toLowerCase() !== 'k') {
        return;
    }
    event.preventDefault();
    togglePalette();
});

document.addEventListener('click', (event: MouseEvent): void => {
    const target = event.target instanceof Element ? event.target : null;
    const trigger = target ? target.closest('[data-command-palette-trigger], .global-search-kbd') : null;
    if (!trigger) {
        return;
    }
    event.preventDefault();
    openPalette();
});

// Keep the modal usable after any DOM swap that replaces it (defensive: the
// modal normally lives outside #page-content-wrapper and persists).
document.addEventListener('htmx:afterSwap', (): void => {
    const modal = getModal();
    if (modal) {
        bindModal(modal);
    }
});
