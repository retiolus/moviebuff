/* Where the sentence on a card goes when it will not fit beside the name.
 *
 * "alice_k watched an episode WATCHED" is one line where there is room for it.
 * Where there is not, it belongs under the handle rather than between the name
 * and the handle, so that who posted this is read as one block and what they
 * did follows it whole.
 *
 * A stylesheet cannot decide this. Whether the sentence fits is a question
 * about the length of a display name — two cards side by side at the same width
 * answer it differently — and the sentence has to move past a full-width line
 * to get where it goes, which no media or container query can express. So the
 * browser is asked the only way it can be: lay it out, look, and say.
 *
 * An enhancement, and only that: with nothing to measure, the sentence wraps
 * where it falls, under the name and above the handle, in one piece. That is a
 * true layout too — only not the one that keeps a byline together.
 */
(function () {
    'use strict';

    var SPLIT = 'is-split';

    function place(byline) {
        var name = byline.querySelector('.activity-name');
        var what = byline.querySelector('.activity-what');
        if (!name || !what) {
            return;
        }
        /* Measured as it would sit unaided: once the sentence has been moved it
           is on a line of its own by construction, and asking again would only
           ever confirm the answer we gave last time. */
        byline.classList.remove(SPLIT);
        var beside = what.getBoundingClientRect();
        var whom = name.getBoundingClientRect();
        /* Set on a shared baseline at two different sizes, so two things on one
           line do not start at the same height. Sharing any of it is enough. */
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
        /* Every card on the page is measured at once, so the reads are done in
           one frame rather than interleaved with the writes they would invalidate. */
        requestAnimationFrame(function () {
            pending = false;
            placeAll(document);
        });
    }

    placeAll(document);
    /* A face is drawn in a fallback font first and the line it sits on is a
       different width once the real one arrives. */
    if (document.fonts && document.fonts.ready) {
        document.fonts.ready.then(replace);
    }
    window.addEventListener('resize', replace);
    /* Every list here grows by htmx swapping the next slice in. */
    document.body.addEventListener('htmx:afterSwap', function (event) {
        placeAll(event.target);
    });
})();
