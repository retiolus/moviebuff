/* Marks a page as on its way, and ignores the same link or form sent again before it comes.
 *
 * An installed app has no progress bar of its own, and a navigation started again is a longer wait.
 */
(function () {
    'use strict';

    /* A load still not done by then may have stalled: the same tap is let through to retry it. */
    var PATIENCE = 10000;
    var root = document.documentElement;
    var pending = null;
    var timer = null;

    function start(key) {
        pending = key;
        root.classList.add('app-page-wait');
        window.clearTimeout(timer);
        timer = window.setTimeout(reset, PATIENCE);
    }

    function reset() {
        pending = null;
        window.clearTimeout(timer);
        root.classList.remove('app-page-wait');
    }

    function leavesPage(link) {
        if (link.hasAttribute('download') || (link.target && link.target !== '_self')) {
            return false;
        }
        var url = new URL(link.href, window.location.href);
        if (url.origin !== window.location.origin) {
            return false;
        }
        var here = new URL(window.location.href);
        var samePage = url.pathname === here.pathname && url.search === here.search;
        return !(samePage && url.href.indexOf('#') !== -1);
    }

    /* What a form sends, so a search corrected or a second filter chosen is a new request. */
    function sending(form, submitter) {
        var data;
        try {
            data = new FormData(form, submitter || undefined);
        } catch (err) {
            data = new FormData(form);
        }
        var fields = [];
        data.forEach(function (value, name) {
            fields.push([name, typeof value === 'string' ? value : value.name]);
        });
        return form.method + ' ' + form.action + ' ' + JSON.stringify(fields);
    }

    /* On the window, so a click a script already took over (htmx, a tab opened in place) is skipped. */
    window.addEventListener('click', function (event) {
        if (event.defaultPrevented || event.button !== 0
            || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
            return;
        }
        var link = event.target.closest && event.target.closest('a[href]');
        if (!link || !leavesPage(link)) {
            return;
        }
        if (pending === link.href) {
            event.preventDefault();
            return;
        }
        start(link.href);
    });

    window.addEventListener('submit', function (event) {
        var form = event.target;
        if (event.defaultPrevented || (form.target && form.target !== '_self')) {
            return;
        }
        var key = sending(form, event.submitter);
        if (pending === key) {
            event.preventDefault();
            return;
        }
        start(key);
    });

    /* A page brought back by "back" was frozen mid-wait. */
    window.addEventListener('pageshow', function (event) {
        if (event.persisted) {
            reset();
        }
    });
})();
