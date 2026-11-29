/* A choice loads a new page, which would fold the panel: a form sent from an
 * open panel asks the next page to open it again. */
(function () {
    'use strict';

    var REOPEN = 'shelf-settings-open';
    // An older mark is from a page left before its answer came.
    var FRESH_FOR = 10000;

    function remember(path) {
        try {
            sessionStorage.setItem(REOPEN, JSON.stringify({ path: path, at: Date.now() }));
        } catch (error) {
            // Storage refused: the panel folds, nothing else is lost.
        }
    }

    function recalled() {
        try {
            var kept = sessionStorage.getItem(REOPEN);
            sessionStorage.removeItem(REOPEN);
            var mark = JSON.parse(kept);
            return mark && Date.now() - mark.at < FRESH_FOR ? mark.path : null;
        } catch (error) {
            return null;
        }
    }

    function rememberIfOpen(form) {
        var settings = form.querySelector('details.shelf-settings');
        if (settings && settings.open) {
            remember(location.pathname);
        }
    }

    document.addEventListener('submit', function (event) {
        rememberIfOpen(event.target);
    });

    document.addEventListener('change', function (event) {
        var field = event.target.closest('[data-shelf-control]');
        if (!field || !field.form) {
            return;
        }
        if (field.form.requestSubmit) {
            field.form.requestSubmit();
        } else {
            // submit() fires no submit event.
            rememberIfOpen(field.form);
            field.form.submit();
        }
    });

    if (recalled() === location.pathname) {
        var settings = document.querySelector('details.shelf-settings');
        if (settings) {
            settings.open = true;
        }
    }
})();
