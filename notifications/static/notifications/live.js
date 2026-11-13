/* Notifications arriving in a page that is already open.
 *
 * On the notifications page, what the poll says has arrived is put in place
 * on its own when the reader is at the very top of the whole list, where
 * nothing they are reading can be pushed down by it; elsewhere, the offer to
 * show it stays and waits to be taken.
 */
(function () {
    'use strict';

    document.addEventListener('htmx:afterRequest', function (event) {
        if (!event.detail.successful || !event.detail.elt.hasAttribute('data-poll')) {
            return;
        }
        var fresh = document.querySelector('[data-fresh-lines]');
        var panel = document.getElementById('tab-panel');
        /* Not while the reader is pressing or reading something in it, which
           the new list would throw away. */
        if (fresh && document.visibilityState === 'visible' && window.scrollY < 1
                && !(panel && panel.querySelector(':focus, details[open]'))) {
            /* Swapped in a moment ago, and htmx may not have bound it yet: a
               link it has not bound would reload the whole page instead. */
            window.htmx.process(fresh);
            fresh.click();
        }
    });
})();
