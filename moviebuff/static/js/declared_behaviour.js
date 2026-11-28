/* What templates ask of the page through data- attributes: the CSP refuses inline handlers, `hx-on` and `hx-trigger` filters.
 * data-poll: "visible" asks only while the tab is seen, "hidden" only while not, "idle" as visible but never while something inside is focused, ticked or unfolded. */
(function () {
    'use strict';

    var BUSY = ':focus, input[type=checkbox]:checked, details[open]';

    /* Capturing, so the question is asked before any handler on the form has sent anything.
     * The button pressed may ask its own, as one of several in a form. */
    document.addEventListener('submit', function (event) {
        var submitter = event.submitter;
        var question = (submitter && submitter.getAttribute('data-confirm'))
            || event.target.getAttribute('data-confirm');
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

    /* Capturing, because a picture's error does not bubble. */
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
        /* Set to the box's own day, or none, so the day picked is never the one the calendar held (no change fires). */
        calendar.value = dayIn(group.querySelector('input[type=text]'), orderOf(group));
        try {
            calendar.showPicker();
        } catch (error) {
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
