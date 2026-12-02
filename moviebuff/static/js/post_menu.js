/* Closes the <details> menus on outside click, Escape or another opening; arrows move between entries.
 * The copy-link entry is hidden until this runs: the clipboard is reachable from script only.
 */
(function () {
    'use strict';

    var OPEN = 'details.menu-disclosure[open]';

    function closeAll(except) {
        document.querySelectorAll(OPEN).forEach(function (menu) {
            if (menu !== except) {
                menu.open = false;
            }
        });
    }

    document.addEventListener('click', function (event) {
        var menu = event.target.closest ? event.target.closest('details.menu-disclosure') : null;
        closeAll(menu);
    });

    /* Caught at the window ahead of the document: Bootstrap, finding no scripted toggle, swallows the arrows and throws. */
    window.addEventListener('keydown', function (event) {
        var keys = ['Escape', 'ArrowDown', 'ArrowUp', 'Home', 'End'];
        if (keys.indexOf(event.key) === -1) {
            return;
        }
        var open = document.querySelector(OPEN);
        if (!open || (event.key !== 'Escape' && !open.contains(event.target))) {
            return;
        }
        /* A field typed into keeps its own keys. */
        if (event.key !== 'Escape' && event.target.matches('input, textarea, select')) {
            return;
        }
        event.preventDefault();
        event.stopPropagation();
        var toggle = open.querySelector('summary');
        if (event.key === 'Escape') {
            open.open = false;
            if (toggle) {
                toggle.focus();
            }
            return;
        }
        var entries = Array.prototype.slice.call(open.querySelectorAll('.dropdown-item'))
            .filter(function (entry) {
                return entry.offsetParent !== null && !entry.disabled;
            });
        if (!entries.length) {
            return;
        }
        var at = entries.indexOf(document.activeElement);
        var next;
        if (event.key === 'Home') {
            next = 0;
        } else if (event.key === 'End') {
            next = entries.length - 1;
        } else if (at === -1) {
            next = event.key === 'ArrowDown' ? 0 : entries.length - 1;
        } else {
            var step = event.key === 'ArrowDown' ? 1 : -1;
            next = (at + step + entries.length) % entries.length;
        }
        entries[next].focus();
    }, true);

    document.addEventListener('click', function (event) {
        var button = event.target.closest ? event.target.closest('[data-copy-link]') : null;
        if (!button || !navigator.clipboard) {
            return;
        }
        var address = new URL(button.getAttribute('data-copy-link'), window.location.href).href;
        navigator.clipboard.writeText(address).then(function () {
            var label = button.querySelector('.activity-copy-label');
            var said = button.getAttribute('data-copied-label');
            if (!label || !said || label.dataset.saying) {
                return;
            }
            var was = label.textContent;
            label.dataset.saying = '1';
            label.textContent = said;
            window.setTimeout(function () {
                label.textContent = was;
                delete label.dataset.saying;
            }, 2000);
        });
    });
})();
