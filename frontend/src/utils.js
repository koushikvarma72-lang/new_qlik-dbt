/**
 * QVF Decoder — Shared Utilities
 * Single source of truth for helpers used across multiple pages/components.
 */

/**
 * Escape a value for safe HTML insertion.
 * Handles null / undefined gracefully.
 */
export function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

/**
 * Convert a small subset of Markdown to HTML.
 * Handles headers, bold, inline code, and unordered lists.
 * Operates on already-escaped HTML so it is XSS-safe.
 */
export function markdownToHtml(md) {
  if (!md) return '<div style="color:var(--text-dim);padding:24px">No description available</div>';

  let html = escapeHtml(md);

  // Headers
  html = html.replace(/^### (.+)$/gm, '<h3>$1</h3>');
  html = html.replace(/^## (.+)$/gm, '<h2>$1</h2>');
  html = html.replace(/^# (.+)$/gm, '<h1>$1</h1>');

  // Bold
  html = html.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');

  // Inline code
  html = html.replace(/`([^`]+)`/g, '<code>$1</code>');

  // Indented list items (must come before top-level list items)
  html = html.replace(/^  - (.+)$/gm, '<li style="margin-left:16px">$1</li>');

  // Top-level list items
  html = html.replace(/^- (.+)$/gm, '<li>$1</li>');

  // Wrap consecutive <li> runs in <ul>
  html = html.replace(/(<li>[\s\S]*?<\/li>\n?)+/g, '<ul>$&</ul>');

  // Paragraphs — lines not already wrapped in a block tag
  html = html.replace(/^(?!<[hulo])(.*\S.*)$/gm, '<p>$1</p>');

  // Remove empty paragraphs
  html = html.replace(/<p>\s*<\/p>/g, '');

  return html;
}
