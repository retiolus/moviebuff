/* When something was posted, said in the reader's own time.
 *
 * A moment is absolute; the way it is written is not. The server can only
 * render its own timezone and its own locale, and somebody reading from another
 * one would be told an hour that never happened to them. The browser is the
 * only place that knows where the reader is, so it rewrites what the server
 * served — the machine-readable instant in the `datetime` attribute is what
 * both agree on.
 *
 * An enhancement, and only that: with scripting off the server's rendering
 * stands, which is a true moment written in this server's timezone.
 */
(function () {
    'use strict';

    var shown, full;
    try {
        shown = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });
        /* The long form names the zone, which is the one thing the short form
           leaves the reader to assume. */
        full = new Intl.DateTimeFormat(undefined, { dateStyle: 'full', timeStyle: 'long' });
    } catch (e) {
        return;
    }

    function localize(root) {
        if (!root || !root.querySelectorAll) {
            return;
        }
        root.querySelectorAll('time[data-local-time]').forEach(function (el) {
            var at = new Date(el.getAttribute('datetime'));
            if (isNaN(at.getTime())) {
                return;
            }
            el.textContent = shown.format(at);
            el.title = full.format(at);
        });
    }

    localize(document);
    /* Every list here grows by htmx swapping the next slice in, so the entries
       that arrive after the first paint have to be caught as they land. */
    document.body.addEventListener('htmx:afterSwap', function (event) {
        localize(event.target);
    });
})();
