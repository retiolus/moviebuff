/* Moves the sentence under the handle when it will not fit: a stylesheet cannot decide that. */
(function () {
    'use strict';

    var SPLIT = 'is-split';

    function place(byline) {
        var name = byline.querySelector('.activity-name');
        var what = byline.querySelector('.activity-what');
        if (!name || !what) {
            return;
        }
        byline.classList.remove(SPLIT);
        var beside = what.getBoundingClientRect();
        var whom = name.getBoundingClientRect();
        if (beside.top >= whom.bottom) {
            byline.classList.add(SPLIT);
        }
    }

    function placeAll(root) {
        if (!root || !root.querySelectorAll) {
            return;
        }
        root.querySelectorAll('.activity-byline-text').forEach(place);
    }

    var pending = false;
    function replace() {
        if (pending) {
            return;
        }
        pending = true;
        requestAnimationFrame(function () {
            pending = false;
            placeAll(document);
        });
    }

    placeAll(document);
    /* A face is drawn in a fallback font first, so the line's width changes when the real one arrives. */
    if (document.fonts && document.fonts.ready) {
        document.fonts.ready.then(replace);
    }
    window.addEventListener('resize', replace);
    document.body.addEventListener('htmx:afterSwap', function (event) {
        placeAll(event.target);
    });
})();
