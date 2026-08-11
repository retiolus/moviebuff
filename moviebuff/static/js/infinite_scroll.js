/* A list that never ends still has to fit in a browser.
 *
 * Asking for what comes next is htmx's job: the marker closing a list requests
 * the following slice when the reader arrives at it. What is left is everything
 * already read. Past a few hundred entries a page holds far more than anybody
 * is looking at, and the weight of it — nodes, pictures, layout — is carried
 * again on every scroll. So entries left well off screen are emptied, the box
 * they filled staying at the height it had, and filled back in before they are
 * reached again. Nothing shifts under the reader, and the page stays about as
 * heavy as the part of it being read.
 *
 * Everything here is an enhancement. With scripting off the marker is a link
 * and the list is read one page at a time.
 */
(function () {
    'use strict';

    /* Entries held whole at once: more than an ordinary read goes through,
       fewer than what makes a page slow to scroll. */
    var KEEP = 240;
    /* How far off screen an entry must be before it is worth emptying, and how
       early it is filled back in. One distance for both, so a single scroll
       cannot empty an entry and immediately want it back. */
    var MARGIN = 1500;

    var contents = new WeakMap();
    var watcher = null;
    var scheduled = 0;

    function nearby() {
        if (!watcher) {
            watcher = new IntersectionObserver(function (entries) {
                entries.forEach(function (entry) {
                    if (entry.isIntersecting) {
                        restore(entry.target);
                    }
                });
            }, { rootMargin: MARGIN + 'px 0px' });
        }
        return watcher;
    }

    function entriesOf(list) {
        var found = [];
        var child = list.firstElementChild;
        while (child) {
            if (!child.hasAttribute('data-page-sentinel')) {
                found.push(child);
            }
            child = child.nextElementSibling;
        }
        return found;
    }

    function empty(entry, height) {
        contents.set(entry, entry.innerHTML);
        entry.style.height = height + 'px';
        entry.setAttribute('data-page-aside', '');
        entry.setAttribute('aria-hidden', 'true');
        entry.innerHTML = '';
        nearby().observe(entry);
    }

    function restore(entry) {
        var html = contents.get(entry);
        if (html === undefined) {
            return;
        }
        nearby().unobserve(entry);
        contents.delete(entry);
        entry.innerHTML = html;
        /* Content comes back before the entry is on screen, and an entry that is
           not on screen may be one the browser is still skipping. Handing it the
           height it used to have is what keeps it from reserving a guess and
           moving the list the reader is in the middle of. */
        entry.style.containIntrinsicSize = 'auto ' + entry.style.height;
        entry.style.height = '';
        entry.removeAttribute('data-page-aside');
        entry.removeAttribute('aria-hidden');
        /* Markup that came back has to be introduced to htmx again: a follow
           button is a button once more, not decoration. */
        if (window.htmx) {
            window.htmx.process(entry);
        }
        soon();
    }

    /* Nothing while the entry is on screen; how far past an edge otherwise. */
    function beyondScreen(box) {
        if (box.bottom < 0) {
            return -box.bottom;
        }
        if (box.top > window.innerHeight) {
            return box.top - window.innerHeight;
        }
        return 0;
    }

    function trim(list) {
        var whole = entriesOf(list).filter(function (entry) {
            return !contents.has(entry);
        });
        var excess = whole.length - KEEP;
        if (excess < 1) {
            return;
        }
        var far = [];
        whole.forEach(function (entry) {
            var box = entry.getBoundingClientRect();
            var away = beyondScreen(box);
            /* Never the entry holding the cursor: emptying it would drop the
               reader back to the top of the page. */
            if (away > MARGIN && !entry.contains(document.activeElement)) {
                far.push({ entry: entry, away: away, height: box.height });
            }
        });
        far.sort(function (a, b) {
            return b.away - a.away;
        });
        far.slice(0, excess).forEach(function (item) {
            empty(item.entry, item.height);
        });
    }

    function dedupe(list) {
        var seen = Object.create(null);
        entriesOf(list).forEach(function (entry) {
            var key = entry.getAttribute('data-item-key');
            if (!key) {
                return;
            }
            if (seen[key]) {
                /* The list moved on the server between two slices — something
                   posted, something taken down — and an entry came round a
                   second time. The one already read is the one that stays. */
                entry.remove();
            } else {
                seen[key] = true;
            }
        });
    }

    function balance() {
        document.querySelectorAll('[data-infinite-list]').forEach(function (list) {
            dedupe(list);
            trim(list);
        });
    }

    /* A slice arriving is not one event but one per entry in it, and entries
       come back from the observer in bursts. Once before the next paint covers
       either, and covers it before the reader can see a duplicate. */
    function soon() {
        if (scheduled) {
            return;
        }
        scheduled = window.requestAnimationFrame(function () {
            scheduled = 0;
            balance();
        });
    }

    function sentinelOf(node) {
        return node && node.closest ? node.closest('[data-page-sentinel]') : null;
    }

    function announce(sentinel, text) {
        var message = sentinel.querySelector('.page-sentinel-error');
        if (message) {
            message.textContent = text;
        }
    }

    function failed(event) {
        var sentinel = sentinelOf(event.target);
        if (sentinel) {
            sentinel.setAttribute('data-page-error', '');
            announce(sentinel, sentinel.dataset.errorText || '');
        }
    }

    function trying(event) {
        var sentinel = sentinelOf(event.target);
        if (sentinel) {
            sentinel.removeAttribute('data-page-error');
            announce(sentinel, '');
        }
    }

    document.addEventListener('htmx:afterSwap', soon);
    document.addEventListener('htmx:beforeRequest', trying);
    document.addEventListener('htmx:responseError', failed);
    document.addEventListener('htmx:sendError', failed);

    var resizing = 0;
    window.addEventListener('resize', function () {
        window.clearTimeout(resizing);
        /* A held height was measured at the old width; at a new one it is
           wrong, and a wrong height is a page that moves where nobody is
           reading. Hand every entry its content back and let the next slice
           put away whatever is too much again. */
        resizing = window.setTimeout(function () {
            document.querySelectorAll('[data-page-aside]').forEach(function (entry) {
                restore(entry);
            });
        }, 250);
    });
})();
