/* Choosing how a shelf is read.
 *
 * The controls are a plain GET form and stay one: the address holds the answer,
 * so the rest of the list asks for the same thing, and a page can be sent to
 * somebody as it is being read. All of this is here to spare the reader one
 * button — the choice is sent as it is made. Nothing is added, and with
 * scripting off the button that was hidden is the button that does it.
 */
(function () {
    'use strict';

    document.addEventListener('change', function (event) {
        var field = event.target.closest('[data-shelf-control]');
        if (!field || !field.form) {
            return;
        }
        if (field.form.requestSubmit) {
            field.form.requestSubmit();
        } else {
            field.form.submit();
        }
    });
})();
