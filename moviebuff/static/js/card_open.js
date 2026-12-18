/* A click anywhere on a post or a title's review follows its date link. */
(function () {
    'use strict';

    var OWN_ACTION = 'a, button, input, textarea, select, label, summary, [role="button"], ' +
        '.review-acts, details.menu-disclosure';

    function target(event) {
        var element = event.target;
        if (!element || !element.closest || element.closest(OWN_ACTION)) {
            return null;
        }
        var post = element.closest('.activity-post, .movie-review, .tv-review');
        if (!post) {
            return null;
        }
        var selection = window.getSelection ? window.getSelection() : null;
        if (selection && !selection.isCollapsed && post.contains(selection.anchorNode)) {
            return null;
        }
        return post.querySelector(
            '.activity-byline a.moment-link[href], .review-head a.moment-link[href]'
        );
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
