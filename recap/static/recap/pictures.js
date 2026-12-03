/* Sends the ticked pictures of a recap to the phone's share sheet; without one, the form downloads them.
 * The files are read beforehand: the share sheet refuses to open once anything was awaited in the tap.
 */
(function () {
    'use strict';

    var labels = JSON.parse(document.getElementById('recap-share-labels').textContent);

    function chosen(fields) {
        return fields.filter(function (field) {
            return field.type === 'hidden' || field.checked;
        });
    }

    function read(field) {
        return fetch(field.dataset.src, { credentials: 'same-origin' }).then(function (response) {
            if (!response.ok) {
                throw new Error(response.status);
            }
            return response.blob();
        }).then(function (blob) {
            return new File([blob], field.dataset.name, { type: blob.type });
        });
    }

    function ready(root) {
        root.querySelectorAll('form[data-pictures]').forEach(start);
        root.querySelectorAll('[data-most]').forEach(cap);
    }

    /* No more ticks than a post carries; the server says so too. */
    function cap(box) {
        var most = Number(box.dataset.most);
        var ticks = Array.prototype.slice.call(box.querySelectorAll('input[type="checkbox"]'));

        function hold() {
            var full = ticks.filter(function (tick) { return tick.checked; }).length >= most;
            ticks.forEach(function (tick) {
                tick.disabled = full && !tick.checked;
            });
        }

        ticks.forEach(function (tick) {
            tick.addEventListener('change', hold);
        });
        hold();
    }

    function start(form) {
        var fields = Array.prototype.slice.call(form.querySelectorAll('input[name="moment"]'));
        var share = form.querySelector('[data-share-pictures]');
        var download = form.querySelector('[type="submit"]');
        var files = new Map();

        function count() {
            var n = chosen(fields).length;
            share.querySelector('span').textContent = labels[n] || '';
            share.disabled = n === 0;
            download.disabled = n === 0;
        }

        fields.forEach(function (field) {
            field.addEventListener('change', count);
        });

        if (!navigator.canShare) {
            return;
        }
        Promise.all(fields.map(function (field) {
            return read(field).then(function (file) {
                files.set(field, file);
            });
        })).then(function () {
            if (navigator.canShare({ files: Array.from(files.values()) })) {
                share.hidden = false;
                count();
            }
        }).catch(function () {
            /* A picture that cannot be read leaves the download alone. */
        });

        share.addEventListener('click', function () {
            var picked = chosen(fields).map(function (field) {
                return files.get(field);
            });
            if (!picked.length) {
                return;
            }
            navigator.share({ files: picked }).catch(function (error) {
                if (error.name !== 'AbortError') {
                    form.requestSubmit();
                }
            });
        });
    }

    /* The pictures arrive in place once drawn, swapped in by htmx. */
    if (window.htmx) {
        window.htmx.onLoad(ready);
    } else {
        ready(document);
    }
}());
