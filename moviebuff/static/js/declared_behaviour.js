/* What a template asks of the page through a data- attribute, because the
 * Content-Security-Policy refuses it inline: no onclick or onsubmit, no hx-on
 * and no filter in hx-trigger, the last two being run by htmx through Function.
 *
 *   data-confirm="…"        on a form: asked before it is sent, and a "no"
 *                           keeps it from being sent.
 *   data-poll="visible"     on an element that polls: no request while the tab
 *                           is not being looked at.
 *   data-poll="idle"        the same, and none while the reader has something
 *                           focused, ticked or unfolded inside it, which the
 *                           redraw would throw away.
 *   data-reset-on-success   on an HTMX form: emptied once the server took it,
 *                           and the switch named by data-reset-toggle turned off.
 *   data-modal-body         on the body of a modal HTMX fills: the modal opens
 *                           once it has.
 *   data-date-picker        around a typed date and a hidden native date input:
 *                           the calendar is shown, and the day picked in it is
 *                           written into the box in figures, in the order
 *                           data-date-order gives ("dmy", "mdy" or "ymd").
 *
 * And the messages the server drew as toasts are set going, so they leave on
 * their own.
 */
(function () {
    'use strict';

    var BUSY = ':focus, input[type=checkbox]:checked, details[open]';

    /* Capturing, so the question is asked before any handler on the form itself
       has sent anything. */
    document.addEventListener('submit', function (event) {
        var question = event.target.getAttribute('data-confirm');
        if (question && !window.confirm(question)) {
            event.preventDefault();
            event.stopImmediatePropagation();
        }
    }, true);

    document.addEventListener('htmx:beforeRequest', function (event) {
        var element = event.detail.elt;
        var when = element.getAttribute('data-poll');
        if (!when) {
            return;
        }
        if (document.visibilityState !== 'visible'
                || (when === 'idle' && element.querySelector(BUSY))) {
            event.preventDefault();
        }
    });

    document.addEventListener('htmx:afterRequest', function (event) {
        var form = event.target;
        if (!event.detail.successful || !form.hasAttribute('data-reset-on-success')) {
            return;
        }
        form.reset();
        var toggle = document.getElementById(form.getAttribute('data-reset-toggle'));
        if (toggle) {
            toggle.checked = false;
        }
    });

    function offerCalendars(root) {
        root.querySelectorAll('[data-date-picker] [hidden]').forEach(function (button) {
            button.hidden = false;
        });
    }

    function orderOf(group) {
        return (group.getAttribute('data-date-order') || 'dmy').split('');
    }

    document.addEventListener('change', function (event) {
        var picker = event.target;
        var group = picker.closest && picker.closest('[data-date-picker]');
        if (!group || picker.type !== 'date' || !picker.value) {
            return;
        }
        var day = picker.value.split('-');
        var parts = { y: day[0], m: day[1], d: day[2] };
        var box = group.querySelector('input[type=text]');
        box.value = orderOf(group).map(function (part) { return parts[part]; }).join('/');
        box.dispatchEvent(new Event('input', { bubbles: true }));
    });

    /* A click on the text part of a native date input opens nothing on a
       desktop browser; asking it to is what makes the whole button a calendar. */
    document.addEventListener('click', function (event) {
        var picker = event.target;
        if (picker.classList && picker.classList.contains('date-picker-native')
                && typeof picker.showPicker === 'function') {
            try {
                picker.showPicker();
            } catch (error) {
                /* Already open, or refused outside a gesture: the native click stands. */
            }
        }
    });

    offerCalendars(document);

    document.addEventListener('htmx:afterSwap', function (event) {
        offerCalendars(event.target);
        if (event.target.hasAttribute('data-modal-body')) {
            window.bootstrap.Modal.getOrCreateInstance(event.target.closest('.modal')).show();
        }
    });

    document.querySelectorAll('.toast').forEach(function (toast) {
        window.bootstrap.Toast.getOrCreateInstance(toast).show();
    });
})();
