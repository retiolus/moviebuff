/* Closes the <details> menus on outside click, Escape or another opening; arrows move between entries.
 * The link entries are hidden until this runs: the clipboard and the share sheet are reachable from script only.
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

    function linkOf(button, attribute) {
        return new URL(button.getAttribute(attribute), window.location.href).href;
    }

    /* Called within the tap itself: the share sheet refuses to open once anything was awaited. */
    document.addEventListener('click', function (event) {
        var button = event.target.closest ? event.target.closest('[data-share-link]') : null;
        if (!button || !navigator.share) {
            return;
        }
        var menu = button.closest('details');
        navigator.share({ url: linkOf(button, 'data-share-link') }).then(function () {
            if (menu) {
                menu.open = false;
            }
        }, function () {
            /* Closing the sheet rejects too: nothing to say. */
        });
    });

    /* One region for the whole page: a label changing inside the focused button is read twice or not at all. */
    var status = document.createElement('div');
    status.className = 'visually-hidden';
    status.setAttribute('role', 'status');
    document.body.appendChild(status);

    function say(button, attribute) {
        var label = button.querySelector('.link-copy-label');
        var said = button.getAttribute(attribute);
        status.textContent = said;
        if (!label || label.dataset.was !== undefined) {
            return;
        }
        label.dataset.was = label.textContent;
        label.textContent = said;
        window.setTimeout(function () {
            label.textContent = label.dataset.was;
            delete label.dataset.was;
            status.textContent = '';
        }, 2000);
    }

    document.addEventListener('click', function (event) {
        var button = event.target.closest ? event.target.closest('[data-copy-link]') : null;
        if (!button || !navigator.clipboard) {
            return;
        }
        navigator.clipboard.writeText(linkOf(button, 'data-copy-link')).then(function () {
            say(button, 'data-copied-label');
        }, function () {
            say(button, 'data-refused-label');
        });
    });

    /* A menu that would run past the screen opens towards the other side. */
    document.addEventListener('toggle', function (event) {
        var menu = event.target;
        if (!menu.matches || !menu.matches('details.menu-disclosure') || !menu.open) {
            return;
        }
        var list = menu.querySelector(':scope > .dropdown-menu');
        if (!list) {
            return;
        }
        var box = list.getBoundingClientRect();
        if (box.right > document.documentElement.clientWidth) {
            menu.classList.add('menu-disclosure-end');
        } else if (box.left < 0) {
            menu.classList.remove('menu-disclosure-end');
        }
    }, true);
})();
