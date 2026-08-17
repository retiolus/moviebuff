/* When something was posted, said in the reader's own time and kept current.
 *
 * A moment is absolute; the way it is written is not. The server can only
 * render its own timezone and its own clock, so it gets two things wrong that
 * only the browser can put right: a date is written where the server sits and
 * not where the reader does, and an age is true at the instant the page was
 * built and drifts from there. A feed left open for an hour would go on saying
 * "3m".
 *
 * So both are redrawn here, from the same machine-readable instant in the
 * `datetime` attribute, and redrawn again every minute. The words for the short
 * units come from the server — see moviebuff/templatetags/moment.py — because
 * they are the reader's language and this script has no way to guess them.
 *
 * An enhancement, and only that: with scripting off the server's rendering
 * stands, which is a true moment written in this server's timezone.
 */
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

    /* The language is the page's and the timezone is the browser's, and they are
       two different questions. Which language to read a date in was answered on
       this site — in the account's settings, or by the switcher — and the
       browser's own locale is somebody else's answer to it: a French page would
       say "Jul 8" beside "il y a 3 jours". Where the reader is sitting only the
       browser knows, and leaving the timezone unnamed is what asks it. */
    var tongue = document.documentElement.lang || undefined;

    var whole, thisYear, otherYear;
    try {
        /* Spelled out, and naming the zone — which is the one thing every
           shorter form leaves the reader to assume. Down to the minute and no
           further: nothing here was ever posted to the second, and the seconds
           were two digits of noise at the end of the only line that says when. */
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

    /* The same two branches the server takes: an age while an age still means
       something, a date once it stops. */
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
            /* Without the units there is nothing better to say than what the
               server already said, so its wording is left standing. */
            var said = shortForm(at, now);
            if (said) {
                el.textContent = said;
            }
        });
    }

    localize(document);
    /* Every list here grows by htmx swapping the next slice in, so the entries
       that arrive after the first paint have to be caught as they land. */
    document.body.addEventListener('htmx:afterSwap', function (event) {
        localize(event.target);
    });
    /* The shortest thing an age is ever counted in is a minute, so there is
       nothing to see between one tick and the next. */
    setInterval(function () {
        localize(document);
    }, 60000);
})();
