/* What every strip of tabs (`.app-tabs`) does once scripting is there, without
 * the template asking: a strip too long for the screen scrolls sideways with
 * its scrollbar hidden, which only a mouse that scrolls sideways or a finger
 * would ever find out.
 *
 * - Where tabs lie past an edge, that edge fades and an arrow beside it scrolls
 *   the strip; at the end of the strip both are gone.
 * - The lit tab is brought into view when the page arrives, when it changes,
 *   when a new strip is swapped in and when the strip starts to overflow.
 *
 * The arrows are out of the tab order: a keyboard goes from tab to tab, and the
 * strip scrolls the focused one clear of the fade (`scroll-padding-inline` in
 * app.css). They are named for whoever reaches them another way. The words
 * come from `#tab-strip-arrows` in base.html, so they are in the reader's
 * language.
 */
(function () {
    'use strict';

    var ARROWS = document.getElementById('tab-strip-arrows');
    /* Scroll positions are fractional on a zoomed or high-density screen. */
    var SLACK = 1;
    /* How much of what is showing an arrow moves on: the tab cut by the far
       edge stays in sight, to read the strip as one. */
    var PAGE = 0.8;

    function still() {
        return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    }

    /* The strip follows a lit tab smoothly only under a finger, as the page
       does in js/touch_navigation.js; with a mouse it is there at once. */
    function glides() {
        return window.matchMedia('(prefers-reduced-motion: no-preference) and (pointer: coarse)')
            .matches;
    }

    function stripOf(frame) {
        return frame.querySelector(':scope > .app-tabs');
    }

    function overflows(row) {
        return row.scrollWidth > row.clientWidth + SLACK;
    }

    /* Says which edges have more beyond them; the fade and the arrows follow. */
    function measure(frame) {
        var row = stripOf(frame);
        if (!row) {
            return;
        }
        var before = row.scrollLeft > SLACK;
        var after = row.scrollLeft + row.clientWidth < row.scrollWidth - SLACK;
        frame.toggleAttribute('data-more-before', before);
        frame.toggleAttribute('data-more-after', after);
        frame.querySelector('.app-tabs-arrow-before').hidden = !before;
        frame.querySelector('.app-tabs-arrow-after').hidden = !after;
    }

    function centre(frame, smooth) {
        var row = stripOf(frame);
        var lit = row && row.querySelector('.nav-link.active');
        if (!lit || !overflows(row)) {
            return;
        }
        var box = lit.getBoundingClientRect();
        var edges = row.getBoundingClientRect();
        row.scrollTo({
            left: row.scrollLeft + box.left - edges.left - (edges.width - box.width) / 2,
            behavior: smooth && glides() ? 'smooth' : 'instant',
        });
        frame.mbCentredAt = row.scrollLeft;
    }

    var sizes = new ResizeObserver(function (entries) {
        entries.forEach(function (entry) {
            var frame = entry.target.closest('.app-tabs-frame');
            if (!frame || entry.target !== frame.mbStrip) {
                if (frame) {
                    measure(frame);
                }
                return;
            }
            /* Turned to portrait, or the window narrowed: the lit tab may now
               be past the edge. */
            var overflowing = overflows(entry.target);
            if (overflowing && !frame.mbOverflowed) {
                centre(frame, false);
            }
            frame.mbOverflowed = overflowing;
            measure(frame);
        });
    });

    function observe(row, on) {
        [row].concat(Array.prototype.slice.call(row.children)).forEach(function (node) {
            if (on) {
                sizes.observe(node);
            } else {
                sizes.unobserve(node);
            }
        });
    }

    /* A strip that has just arrived: on its own, or into a frame whose strip
       it replaces when a tab opens in place. */
    function arrive(frame, row) {
        if (frame.mbStrip) {
            observe(frame.mbStrip, false);
        }
        frame.mbStrip = row;
        frame.mbOverflowed = overflows(row);
        row.addEventListener('scroll', function () {
            measure(frame);
        }, { passive: true });
        /* The browser scrolls a focused tab only as far as the edge, where
           the fade and the arrow lie over it. Sideways only: the page itself
           stays where the focus put it. */
        row.addEventListener('focusin', function (event) {
            if (!event.target.matches('.nav-link')) {
                return;
            }
            var pad = parseFloat(getComputedStyle(row).scrollPaddingLeft) || 0;
            var box = event.target.getBoundingClientRect();
            var edges = row.getBoundingClientRect();
            var by = Math.min(box.left - edges.left - pad, 0)
                || Math.max(box.right - edges.right + pad, 0);
            if (by) {
                row.scrollBy({ left: by, behavior: still() ? 'instant' : 'smooth' });
            }
        });
        observe(row, true);
        centre(frame, false);
        measure(frame);
    }

    function enhance(row) {
        if (!ARROWS || row.parentElement.classList.contains('app-tabs-frame')) {
            return;
        }
        var frame = document.createElement('div');
        frame.className = 'app-tabs-frame';
        row.before(frame);
        frame.append(row, ARROWS.content.cloneNode(true));
        arrive(frame, row);
        new MutationObserver(function (records) {
            var current = stripOf(frame);
            if (!current) {
                return;
            }
            if (current !== frame.mbStrip) {
                arrive(frame, current);
                return;
            }
            var relit = records.some(function (record) {
                return record.type === 'attributes' && record.target.classList.contains('active');
            });
            if (relit) {
                centre(frame, true);
            }
        }).observe(frame, {
            childList: true,
            subtree: true,
            attributes: true,
            attributeFilter: ['class'],
        });
    }

    function enhanceWithin(root) {
        if (root.matches && root.matches('.app-tabs')) {
            enhance(root);
        }
        if (root.querySelectorAll) {
            root.querySelectorAll('.app-tabs').forEach(enhance);
        }
    }

    /* A click leaves the focus where it was: an arrow that took it would drop
       it on the page when it hides at the end of the strip. */
    document.addEventListener('mousedown', function (event) {
        if (event.target.closest && event.target.closest('.app-tabs-arrow')) {
            event.preventDefault();
        }
    });

    document.addEventListener('click', function (event) {
        var arrow = event.target.closest && event.target.closest('.app-tabs-arrow');
        if (!arrow) {
            return;
        }
        var row = stripOf(arrow.closest('.app-tabs-frame'));
        var way = arrow.classList.contains('app-tabs-arrow-before') ? -1 : 1;
        row.scrollBy({
            left: way * row.clientWidth * PAGE,
            behavior: still() ? 'instant' : 'smooth',
        });
    });

    enhanceWithin(document);
    /* A page swapped in by htmx may hold a strip of its own. */
    document.addEventListener('htmx:load', function (event) {
        enhanceWithin(event.target);
    });
    /* Webfonts that land after the first measure widen the tabs: the lit one
       is centred again, unless the reader has moved the strip since. */
    if (document.fonts) {
        document.fonts.ready.then(function () {
            document.querySelectorAll('.app-tabs-frame').forEach(function (frame) {
                var row = stripOf(frame);
                if (row && row.scrollLeft === frame.mbCentredAt) {
                    centre(frame, false);
                }
                measure(frame);
            });
        });
    }
})();
