import { handlePrefs } from './helpers.js';

export const DEFAULT_SEARCH_URL = 'https://www.google.com/search?q=%s';
export const SEARCH_URL_PREF_KEY = 'selectionSearchUrl';

/**
 * Returns the configured search URL template, falling back to Google.
 * @returns {string}
 */
export function getSearchUrlTemplate() {
    const value = handlePrefs(SEARCH_URL_PREF_KEY);
    return typeof value === 'string' && value.trim() ? value.trim() : DEFAULT_SEARCH_URL;
}

/**
 * Checks that a search URL template is a valid http(s) URL.
 * The %s / {query} placeholder is replaced with a test value before parsing.
 * @param {string} template
 * @returns {boolean}
 */
export function isValidSearchUrlTemplate(template) {
    if (typeof template !== 'string' || !template.trim()) return false;
    try {
        const candidate = template.trim()
            .replaceAll('%s', 'test')
            .replaceAll('{query}', 'test');
        const url = new URL(candidate);
        return url.protocol === 'http:' || url.protocol === 'https:';
    } catch {
        return false;
    }
}

/**
 * Builds a search URL for the given query.
 * Supports %s or {query} placeholders. If neither is present, the query is
 * added as a `q` query parameter.
 * @param {string} query
 * @param {string} [template]
 * @returns {string}
 */
export function buildSearchUrl(query, template = getSearchUrlTemplate()) {
    const encodedQuery = encodeURIComponent(query);
    const safeTemplate = isValidSearchUrlTemplate(template) ? template.trim() : DEFAULT_SEARCH_URL;

    if (safeTemplate.includes('%s')) return safeTemplate.replaceAll('%s', encodedQuery);
    if (safeTemplate.includes('{query}')) return safeTemplate.replaceAll('{query}', encodedQuery);

    const url = new URL(safeTemplate);
    url.searchParams.set('q', query);
    return url.toString();
}
