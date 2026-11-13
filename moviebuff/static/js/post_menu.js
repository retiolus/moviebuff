/* The menus that are disclosures: closing them, and the one entry that needs
 * script to exist.
 *
 * The menu itself is a <details>, so it opens, closes and reaches the keyboard
 * without any of this. What a disclosure does not do is close when the reader's
 * attention goes elsewhere — click outside it, press Escape, open another one —
 * which is what everybody expects of a menu and what is added here, with the
 * arrow keys moving from one entry to the next.
 *
 * Copying a link is the other half: the clipboard is reachable from script and
 * from nowhere else, so that entry is hidden until this file runs and says what
 * happened once it is used.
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

    /* Capturing, so a menu opening closes the others before the click that
       opened it has finished being handled. */
    document.addEventListener('click', function (event) {
        var menu = event.target.closest ? event.target.closest('details.menu-disclosure') : null;
        closeAll(menu);
    });

    /* The arrows walk the entries, as they do in any menu. Caught on the way
       down at the window, ahead of the document, and kept from going further:
       these menus wear Bootstrap's .dropdown-menu for its look, and Bootstrap
       listens for that class on the document, where, finding no scripted
       toggle beside the menu, it swallows the arrows and throws. */
    window.addEventListener('keydown', function (event) {
        var keys = ['Escape', 'ArrowDown', 'ArrowUp', 'Home', 'End'];
        if (keys.indexOf(event.key) === -1) {
            return;
        }
        var open = document.querySelector(OPEN);
        if (!open || (event.key !== 'Escape' && !open.contains(event.target))) {
            return;
        }
        event.preventDefault();
        event.stopPropagation();
        /* Somewhere to go back to: the control that opened it. */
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
        /* A card carries the address of the page here, which is a path on the
           feeds and a full address on a post of ours. What goes to the
           clipboard has to be something that works when pasted elsewhere. */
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
