/**
 * Selection search
 *
 * Shows a small "Search Google" popover when the user selects text inside the
 * EPUB/text reading pane. The popover is positioned above the selection and
 * searches the selected text using the URL configured in Settings.
 */

import { buildSearchUrl } from './searchSettings.js';

const MAX_QUERY_LENGTH = 500;
const POPOVER_GAP = 8;

let popover = null;
let searchLink = null;
let updateFrame = 0;
let popoverPressed = false;

function createPopover() {
    const element = document.createElement('div');
    element.id = 'selection-search-popover';
    element.className = 'fixed z-[100] hidden bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-lg shadow-lg';
    element.innerHTML = `
        <a id="selection-search-link" href="#" target="_blank" rel="noopener noreferrer"
           class="flex items-center gap-2 px-3 py-2 text-sm font-medium text-gray-700 dark:text-gray-200 rounded-lg hover:bg-gray-100 dark:hover:bg-gray-700 transition-colors"
           title="Search selected text">
            <i class="fas fa-magnifying-glass text-indigo-500"></i>
            <span>Search</span>
        </a>
    `;
    document.body.appendChild(element);
    return element;
}

function hidePopover() {
    if (popover) popover.classList.add('hidden');
}

function getSelectionIn(element) {
    const selection = window.getSelection();
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) return null;

    const text = selection.toString().replace(/\s+/g, ' ').trim();
    if (!text) return null;

    const range = selection.getRangeAt(0);
    const commonAncestor = range.commonAncestorContainer;
    const node = commonAncestor.nodeType === Node.TEXT_NODE
        ? commonAncestor.parentElement
        : commonAncestor;

    // Only react to selections inside the reading pane, not the sidebar,
    // modals, or other UI.
    if (!node || !element.contains(node)) return null;

    let rect = range.getBoundingClientRect();
    if (!rect || (!rect.width && !rect.height)) {
        const rects = Array.from(range.getClientRects()).filter(r => r.width || r.height);
        rect = rects[rects.length - 1];
    }
    if (!rect || (!rect.width && !rect.height)) return null;

    return { text, rect };
}

function showPopover(text, rect) {
    searchLink.href = buildSearchUrl(text.slice(0, MAX_QUERY_LENGTH));

    popover.classList.remove('hidden');
    const popoverRect = popover.getBoundingClientRect();

    let top = rect.top - popoverRect.height - POPOVER_GAP;
    if (top < POPOVER_GAP) top = rect.bottom + POPOVER_GAP;

    let left = rect.left + (rect.width / 2) - (popoverRect.width / 2);
    left = Math.max(POPOVER_GAP, Math.min(left, window.innerWidth - popoverRect.width - POPOVER_GAP));
    top = Math.max(POPOVER_GAP, Math.min(top, window.innerHeight - popoverRect.height - POPOVER_GAP));

    popover.style.left = `${Math.round(left)}px`;
    popover.style.top = `${Math.round(top)}px`;
}

function updateFromSelection() {
    // Tapping the popover can collapse the selection on some browsers. Keep
    // the popover alive until the interaction finishes so the link still works.
    if (popoverPressed) return;

    const readingPane = document.getElementById('text-display');
    if (!readingPane || !readingPane.offsetParent) {
        hidePopover();
        return;
    }

    const selected = getSelectionIn(readingPane);
    if (!selected) {
        hidePopover();
        return;
    }

    showPopover(selected.text, selected.rect);
}

function scheduleUpdate() {
    cancelAnimationFrame(updateFrame);
    updateFrame = requestAnimationFrame(updateFromSelection);
}

export function initSelectionSearch() {
    if (popover) return;

    popover = createPopover();
    searchLink = popover.querySelector('#selection-search-link');

    // Keep the text selection alive when pressing the popover link.
    popover.addEventListener('mousedown', (event) => event.preventDefault());
    popover.addEventListener('pointerdown', (event) => {
        if (event.pointerType === 'mouse') event.preventDefault();
        popoverPressed = true;
    });
    document.addEventListener('pointerup', () => {
        setTimeout(() => { popoverPressed = false; }, 0);
    });
    searchLink.addEventListener('click', hidePopover);

    document.addEventListener('selectionchange', scheduleUpdate);

    // A fixed popover would otherwise become detached from the text.
    window.addEventListener('scroll', hidePopover, true);
    window.addEventListener('resize', hidePopover);

    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') hidePopover();
    });

    document.addEventListener('pointerdown', (event) => {
        if (!popover.contains(event.target)) hidePopover();
    }, true);
}
