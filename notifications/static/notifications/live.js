/* Notifications arriving in a page that is already open.
 *
 * On the notifications page, what the poll says has arrived is put in place
 * on its own when the reader is at the very top of the whole list, where
 * nothing they are reading can be pushed down by it; elsewhere, the offer to
 * show it stays and waits to be taken.
 *
 * A page in view tells the server so with every ask, under a name of its own,
 * and says at once when it goes out of view, so that a push is held only while
 * the member is actually looking (`notifications/presence.py`).
 */
(function () {
    'use strict';

    var script = document.currentScript;
    var leftUrl = script && script.dataset.leftUrl;
    var token = script && script.dataset.csrf;
    var pageId = Math.random().toString(36).slice(2, 12) + Date.now().toString(36);

    document.addEventListener('htmx:configRequest', function (event) {
        if (event.detail.elt.getAttribute('data-poll') === 'visible') {
            event.detail.parameters.page_id = pageId;
        }
    });

    function leave() {
        if (!leftUrl || !window.navigator.sendBeacon) {
            return;
        }
        var body = new FormData();
        body.append('csrfmiddlewaretoken', token || '');
        body.append('page_id', pageId);
        window.navigator.sendBeacon(leftUrl, body);
    }

    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'hidden') {
            leave();
        }
    });
    window.addEventListener('pagehide', leave);

    /* A list just reloaded asks again as it lands; without a pause, a stream of
       arrivals would reload it without end. */
    var FILL_PAUSE_MS = 15000;
    var filledAt = 0;

    document.addEventListener('htmx:afterRequest', function (event) {
        if (!event.detail.successful || !event.detail.elt.hasAttribute('data-poll')) {
            return;
        }
        var fresh = document.querySelector('[data-fresh-lines]');
        var panel = document.getElementById('tab-panel');
        /* Not while the reader is pressing or reading something in it, which
           the new list would throw away. */
        if (fresh && document.visibilityState === 'visible' && window.scrollY < 1
                && Date.now() - filledAt >= FILL_PAUSE_MS
                && !(panel && panel.querySelector(':focus, details[open]'))) {
            filledAt = Date.now();
            /* Swapped in a moment ago, and htmx may not have bound it yet: a
               link it has not bound would reload the whole page instead. */
            window.htmx.process(fresh);
            fresh.click();
        }
    });
})();
