/* A post opens from anywhere on it, not only from its date.
 *
 * The date in the byline is the link to a post's own page, which is where its
 * conversation is read — and only readers who come from Mastodon think of
 * clicking a date. Everybody else clicks the card. So a click on the post that
 * lands on nothing of its own (a name, a title, a button, a field, a folded
 * spoiler) follows that same link.
 *
 * An enhancement: without this file the date is still the way in. Only the post
 * itself answers, not the strip of actions or the conversation under it, where
 * a stray tap would throw the reader off the feed. Selecting text opens nothing.
 */
(function () {
    'use strict';

    var OWN_ACTION = 'a, button, input, textarea, select, label, summary, [role="button"]';

    function target(event) {
        var element = event.target;
        if (!element || !element.closest || element.closest(OWN_ACTION)) {
            return null;
        }
        var post = element.closest('.activity-post');
        if (!post) {
            return null;
        }
        var selection = window.getSelection ? window.getSelection() : null;
        if (selection && !selection.isCollapsed && post.contains(selection.anchorNode)) {
            return null;
        }
        return post.querySelector('.activity-byline a.moment-link[href]');
    }

    document.addEventListener('click', function (event) {
        if (event.defaultPrevented || event.button !== 0) {
            return;
        }
        var link = target(event);
        if (!link) {
            return;
        }
        if (event.ctrlKey || event.metaKey || event.shiftKey) {
            window.open(link.getAttribute('href'), '_blank', 'noopener');
        } else {
            /* A click on the link itself, so js/page_wait.js sees the page being left. */
            link.click();
        }
    });

    /* The middle button opens a new tab, as it does on any link. */
    document.addEventListener('auxclick', function (event) {
        if (event.button !== 1) {
            return;
        }
        var link = target(event);
        if (link) {
            event.preventDefault();
            window.open(link.getAttribute('href'), '_blank', 'noopener');
        }
    });
})();
