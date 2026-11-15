/* Notifications arriving in a page that is already open.
 *
 * On the notifications page, what the poll says has arrived is put in place
 * on its own when the reader is at the very top of the whole list, where
 * nothing they are reading can be pushed down by it; elsewhere, the offer to
 * show it stays and waits to be taken.
 *
 * In a background tab, a line worth interrupting for rings the sound the
 * member chose (`#notif-sound`, absent when they want none). Every answer
 * leaves the newest such line in `#notif-ring`; it is remembered for the whole
 * browser, so a line rings once however many tabs are open, and not at all if
 * a tab in view heard of it first. A browser refuses to play anything until
 * the page has been clicked once, and is left to.
 *
 * A page in view tells the server so with every ask, under a name of its own,
 * and says at once when it goes out of view, so that a push is held only while
 * the member is actually looking (`notifications/presence.py`).
 *
 * On Settings › Notifications, the Play button plays the sound picked beside it.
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

    var HEARD_KEY = 'mb-notif-heard';
    /* Null until this browser has had a first answer, which may well be 0. */
    var heard = null;

    function heardSoFar() {
        try {
            var stored = window.localStorage.getItem(HEARD_KEY);
            if (stored !== null) {
                heard = Math.max(heard || 0, Number(stored) || 0);
            }
        } catch (error) {
            /* Storage refused: this tab remembers on its own. */
        }
        return heard;
    }

    function hear(newest) {
        heard = newest;
        try {
            window.localStorage.setItem(HEARD_KEY, String(newest));
        } catch (error) {
            /* As above. */
        }
    }

    function play(audio) {
        audio.currentTime = 0;
        var playing = audio.play();
        if (playing) {
            playing.catch(function () {
                /* Not clicked in yet, or no sound to be had. */
            });
        }
    }

    function ringIfNew() {
        var ring = document.getElementById('notif-ring');
        var newest = Number(ring && ring.dataset.ring) || 0;
        var known = heardSoFar();
        /* The first answer a browser ever gets only says where things stand. */
        if (known === null) {
            hear(newest);
            return;
        }
        if (newest <= known) {
            return;
        }
        hear(newest);
        var sound = document.getElementById('notif-sound');
        if (sound && document.visibilityState === 'hidden') {
            play(sound);
        }
    }

    /* A list just reloaded asks again as it lands; without a pause, a stream of
       arrivals would reload it without end. */
    var FILL_PAUSE_MS = 15000;
    var filledAt = 0;

    function fillInAtTheTop() {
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
    }

    document.addEventListener('htmx:afterRequest', function (event) {
        if (!event.detail.successful || !event.detail.elt.hasAttribute('data-poll')) {
            return;
        }
        ringIfNew();
        fillInAtTheTop();
    });

    function offerToPlay(root) {
        root.querySelectorAll('[data-sound-try]').forEach(function (button) {
            button.hidden = false;
        });
    }

    offerToPlay(document);
    /* The settings panels open in place. */
    document.addEventListener('htmx:afterSwap', function (event) {
        offerToPlay(event.target);
    });

    document.addEventListener('click', function (event) {
        var button = event.target.closest && event.target.closest('[data-sound-try]');
        if (!button) {
            return;
        }
        var choice = document.getElementById(button.getAttribute('data-sound-try'));
        var option = choice && choice.selectedOptions[0];
        if (option) {
            play(new Audio(option.getAttribute('data-src')));
        }
    });
})();
