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
