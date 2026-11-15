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
 *   data-poll="hidden"      the other way round: no request while the tab is
 *                           being looked at.
 *   data-reset-on-success   on an HTMX form: emptied once the server took it,
 *                           and the switch named by data-reset-toggle turned off.
 *   data-stand-in="…"       on an account's picture: shown instead when the
 *                           picture does not load, so a blocked or vanished
 *                           one leaves the account's mark rather than a hole.
 *   data-modal-body         on the body of a modal HTMX fills: the modal opens
 *                           once it has.
 *   data-date-picker        around a typed date, a native date input and the
 *                           button that opens its calendar: the button is shown
 *                           where the browser can open one, and the day picked
 *                           is written into the box in figures, in the order
 *                           data-date-order gives ("dmy", "mdy" or "ymd").
 *   data-catch-up-only      on a part of a form that has a date picker:
 *                           hidden while its box holds a day after the one
 *                           data-news-after gives, a day that is news anyway.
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
        var inView = document.visibilityState === 'visible';
        if (when === 'hidden' ? inView
                : !inView || (when === 'idle' && element.querySelector(BUSY))) {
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

    function standIn(picture) {
        var instead = picture.getAttribute('data-stand-in');
        if (instead && picture.getAttribute('src') !== instead) {
            picture.src = instead;
        }
    }

    /* Capturing, because a picture's error does not bubble; and the ones that
       failed before this file ran are looked for once. */
    document.addEventListener('error', function (event) {
        var picture = event.target;
        if (picture.tagName === 'IMG' && picture.hasAttribute('data-stand-in')) {
            standIn(picture);
        }
    }, true);
    document.querySelectorAll('img[data-stand-in]').forEach(function (picture) {
        if (picture.complete && picture.naturalWidth === 0) {
            standIn(picture);
        }
    });

    /* A browser that cannot be asked to open a calendar keeps the box alone. */
    var CAN_OPEN_CALENDARS = typeof HTMLInputElement.prototype.showPicker === 'function';

    function offerCalendars(root) {
        if (!CAN_OPEN_CALENDARS) {
            return;
        }
        root.querySelectorAll('[data-date-picker] button[hidden]').forEach(function (button) {
            button.hidden = false;
        });
    }

    function orderOf(group) {
        return (group.getAttribute('data-date-order') || 'dmy').split('');
    }

    /* The day a box holds, as a date input takes it, or '' for a month, a year,
       nothing or anything else: the calendar then opens on today. */
    function dayIn(box, order) {
        var figures = box.value.trim().split('/');
        var day = {};
        order.forEach(function (part, index) {
            day[part] = figures[index] || '';
        });
        if (figures.length !== 3 || !/^\d{4}$/.test(day.y)
                || !/^\d{1,2}$/.test(day.m) || !/^\d{1,2}$/.test(day.d)) {
            return '';
        }
        return day.y + '-' + day.m.padStart(2, '0') + '-' + day.d.padStart(2, '0');
    }

    function followTheDate(part) {
        var form = part.closest('form');
        var group = form && form.querySelector('[data-date-picker]');
        if (!group) {
            return;
        }
        var day = dayIn(group.querySelector('input[type=text]'), orderOf(group));
        part.hidden = day !== '' && day > part.getAttribute('data-news-after');
    }

    function followDates(root) {
        root.querySelectorAll('[data-catch-up-only]').forEach(followTheDate);
    }

    document.addEventListener('input', function (event) {
        var group = event.target.closest && event.target.closest('[data-date-picker]');
        var form = group && group.closest('form');
        if (form) {
            followDates(form);
        }
    });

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

    document.addEventListener('click', function (event) {
        var button = event.target.closest && event.target.closest('[data-date-picker] button');
        if (!button) {
            return;
        }
        var group = button.parentNode;
        var calendar = group.querySelector('input[type=date]');
        /* Set to the box's own day, or to none when the box holds less, so the
           day picked is never one the calendar already held and fires no change. */
        calendar.value = dayIn(group.querySelector('input[type=text]'), orderOf(group));
        try {
            calendar.showPicker();
        } catch (error) {
            /* Already open: the click has nothing left to do. */
        }
    });

    offerCalendars(document);
    followDates(document);

    document.addEventListener('htmx:afterSwap', function (event) {
        offerCalendars(event.target);
        followDates(event.target);
        if (event.target.hasAttribute('data-modal-body')) {
            window.bootstrap.Modal.getOrCreateInstance(event.target.closest('.modal')).show();
        }
    });

    document.querySelectorAll('.toast').forEach(function (toast) {
        window.bootstrap.Toast.getOrCreateInstance(toast).show();
    });
})();
