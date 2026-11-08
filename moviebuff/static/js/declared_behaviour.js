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

    document.addEventListener('htmx:afterSwap', function (event) {
        if (event.target.hasAttribute('data-modal-body')) {
            window.bootstrap.Modal.getOrCreateInstance(event.target.closest('.modal')).show();
        }
    });

    document.querySelectorAll('.toast').forEach(function (toast) {
        window.bootstrap.Toast.getOrCreateInstance(toast).show();
    });
})();
