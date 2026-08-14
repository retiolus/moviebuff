// Submit the language form as soon as one is picked, and drop the button that
// exists for readers without script.
(function () {
    'use strict';

    document.addEventListener('DOMContentLoaded', function () {
        var selects = document.querySelectorAll('[data-language-switcher]');
        Array.prototype.forEach.call(selects, function (select) {
            var form = select.form;
            if (!form) {
                return;
            }
            var button = form.querySelector('[data-language-submit]');
            if (button) {
                button.hidden = true;
            }
            select.addEventListener('change', function () {
                form.submit();
            });
        });
    });
})();
