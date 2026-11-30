/* Notifications arriving in an open page; a background tab rings the chosen sound once across tabs (`#notif-ring`).
 * A visible page tells the server with every ask, so a push is held only then (notifications/presence.py).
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
    var heard = null;

    function heardSoFar() {
        try {
            var stored = window.localStorage.getItem(HEARD_KEY);
            if (stored !== null) {
                heard = Math.max(heard || 0, Number(stored) || 0);
            }
        } catch (error) {
        }
        return heard;
    }

    function hear(newest) {
        heard = newest;
        try {
            window.localStorage.setItem(HEARD_KEY, String(newest));
        } catch (error) {
        }
    }

    function play(audio) {
        audio.currentTime = 0;
        var playing = audio.play();
        if (playing) {
            playing.catch(function () {
            });
        }
    }

    function ringIfNew() {
        var ring = document.getElementById('notif-ring');
        var newest = Number(ring && ring.dataset.ring) || 0;
        var known = heardSoFar();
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

    /* A list just reloaded asks again as it lands: without a pause, arrivals would reload it endlessly. */
    var FILL_PAUSE_MS = 15000;
    var filledAt = 0;

    function fillInAtTheTop() {
        var fresh = document.querySelector('[data-fresh-lines]');
        var panel = document.getElementById('tab-panel');
        if (fresh && document.visibilityState === 'visible' && window.scrollY < 1
                && Date.now() - filledAt >= FILL_PAUSE_MS
                && !(panel && panel.querySelector(':focus, details[open]'))) {
            filledAt = Date.now();
            /* Swapped in a moment ago, and htmx may not have bound it: an unbound link reloads the whole page. */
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
