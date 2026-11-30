/* Redraws each moment in the reader's timezone every minute; unit words come from moviebuff/templatetags/moment.py. */
(function () {
    'use strict';

    var MINUTE = 60, HOUR = 3600, DAY = 86400, WEEK = 7 * 86400;

    var units = {};
    var carrier = document.getElementById('moment-units');
    if (carrier) {
        try {
            units = JSON.parse(carrier.textContent);
        } catch (e) {
            units = {};
        }
    }

    /* Language is the page's, timezone the browser's: the browser's locale picking the language would mix French and English. */
    var tongue = document.documentElement.lang || undefined;

    var whole, thisYear, otherYear;
    try {
        whole = new Intl.DateTimeFormat(tongue, {
            weekday: 'long', year: 'numeric', month: 'long', day: 'numeric',
            hour: 'numeric', minute: '2-digit', timeZoneName: 'short'
        });
        thisYear = new Intl.DateTimeFormat(tongue, { day: 'numeric', month: 'short' });
        otherYear = new Intl.DateTimeFormat(tongue, { day: 'numeric', month: 'short', year: 'numeric' });
    } catch (e) {
        return;
    }

    function counted(word, n) {
        return word ? word.replace('%(count)s', n) : '';
    }

    function shortForm(at, now) {
        var gap = Math.max(Math.floor((now - at) / 1000), 0);
        if (gap >= WEEK) {
            return (at.getFullYear() === now.getFullYear() ? thisYear : otherYear).format(at);
        }
        if (gap < MINUTE) {
            return units.now || '';
        }
        if (gap < HOUR) {
            return counted(units.minute, Math.floor(gap / MINUTE));
        }
        if (gap < DAY) {
            return counted(units.hour, Math.floor(gap / HOUR));
        }
        return counted(units.day, Math.floor(gap / DAY));
    }

    function localize(root) {
        if (!root || !root.querySelectorAll) {
            return;
        }
        var now = new Date();
        root.querySelectorAll('time[data-local-time]').forEach(function (el) {
            var at = new Date(el.getAttribute('datetime'));
            if (isNaN(at.getTime())) {
                return;
            }
            if (el.getAttribute('data-local-time') === 'full') {
                el.textContent = whole.format(at);
                return;
            }
            el.title = whole.format(at);
            var said = shortForm(at, now);
            if (said) {
                el.textContent = said;
            }
        });
    }

    localize(document);
    /* Lists grow by htmx swaps, so entries arriving after first paint are caught as they land. */
    document.body.addEventListener('htmx:afterSwap', function (event) {
        localize(event.target);
    });
    setInterval(function () {
        localize(document);
    }, 60000);
})();
