/* Empties far off-screen entries and refills them before they are reached; htmx requests the next slice. */
(function () {
    'use strict';

    var KEEP = 240;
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
        /* The entry gets its old height back before it is on screen, or the browser reserves a guess and moves the list. */
        entry.style.containIntrinsicSize = 'auto ' + entry.style.height;
        entry.style.height = '';
        entry.removeAttribute('data-page-aside');
        entry.removeAttribute('aria-hidden');
        /* Markup that came back is introduced to htmx again. */
        if (window.htmx) {
            window.htmx.process(entry);
        }
        soon();
    }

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
            /* Never the entry holding the cursor: emptying it drops the reader to the top of the page. */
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
                /* An entry that came round twice (the list moved on the server between two slices): the one already read stays. */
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
        resizing = window.setTimeout(function () {
            document.querySelectorAll('[data-page-aside]').forEach(function (entry) {
                restore(entry);
            });
        }, 250);
    });
})();
