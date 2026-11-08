/* What a thumb expects of an app, given to the pages that look like one.
 *
 * Two gestures, both shortcuts for a link already on the page, so neither is
 * the only way anywhere and nothing changes with scripting off:
 *
 * - Touching the lit entry of the tab bar takes the reader back to the top of
 *   the page they are on. Touched again, at the top, it is the link it always
 *   was and opens the section from its start.
 * - Sliding a finger sideways across a page that has a strip of tabs opens the
 *   tab beside the lit one, in the direction the content was pushed.
 *
 * A page that marks what changes from one tab to the next (`#tab-panel`) has
 * its tabs opened in place, touched or slid to: the next one is asked for
 * while the finger is still moving, and only the panel is replaced. Loading a
 * whole page cannot be made smooth — between the old page and the new the
 * screen holds still for as long as the phone takes to build it, and a slow
 * phone takes long enough to be seen. Every movement here is a transform or an
 * opacity handed to the compositor, which keeps drawing while the page is busy
 * taking the new panel in. Pages without the mark are left to the browser and
 * its page transition.
 */
(function () {
    'use strict';

    /* Read by the page that opens next, which is the one that animates: a
       slide only means something if it goes the way the finger went. */
    var SWIPE_KEY = 'mb-swipe';

    /* Android and iOS both take a slide from the very edge of the screen as
       "back"; a tab change starting there would fire on top of it. */
    var EDGE = 24;
    /* How far a finger travels before the gesture is read as sideways or as
       scrolling, and how much wider than tall it must be to count as sideways:
       scrolling at a slant is still scrolling. */
    var LOCK = 10;
    var SLANT = 1.5;
    /* Let go past a quarter of the screen, the tab opens; short of it, it opens
       only if the finger was flung, and otherwise the page springs back. */
    var COMMIT = 0.25;
    var MIN_FLICK = 40;
    var FLICK_SPEED = 0.5;
    /* A tab that has not come back by then is opened the ordinary way, which
       at least says what went wrong. */
    var PATIENCE = 10000;
    var EASE_OUT = 'cubic-bezier(0.2, 0, 0, 1)';
    var EASE_IN = 'cubic-bezier(0.4, 0, 1, 1)';

    /* Movement belongs to a page held under a finger. With a mouse, a tab is
       a link and opens at once, as everywhere else on the desktop; the same
       condition holds the page transitions back in app.css. */
    function motionless() {
        return !window.matchMedia('(prefers-reduced-motion: no-preference) and (pointer: coarse)')
            .matches;
    }

    function plainClick(event) {
        return !event.defaultPrevented && event.button === 0
            && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
    }

    document.addEventListener('click', function (event) {
        var link = event.target.closest && event.target.closest('.app-tabbar-link.active');
        if (!link || !plainClick(event) || window.scrollY < 1) {
            return;
        }
        event.preventDefault();
        window.scrollTo({ top: 0, behavior: motionless() ? 'auto' : 'smooth' });
    });

    if (!document.querySelector('.app-tabs')) {
        return;
    }

    /* Read afresh every time: opening a tab in place replaces the strip. */
    function strip() {
        return document.querySelector('.app-tabs');
    }

    function tabs() {
        return Array.prototype.slice.call(strip().querySelectorAll('.nav-link[href]'));
    }

    function litIndex() {
        return tabs().findIndex(function (tab) {
            return tab.classList.contains('active');
        });
    }

    function inPlace() {
        return Boolean(window.htmx && document.getElementById('tab-panel'));
    }

    /* What moves under the finger: the panel where there is one, so that the
       header and the strip stay put, and otherwise everything under the bar. */
    function mover() {
        return document.getElementById('tab-panel') || document.getElementById('main');
    }

    /* The strip scrolls sideways on a phone, and a tab reached by sliding may
       be one that was off its edge: the lit tab is the one it must show. */
    function centre(smooth) {
        var row = strip();
        var lit = row.querySelector('.nav-link.active');
        if (!lit) {
            return;
        }
        var box = lit.getBoundingClientRect();
        var frame = row.getBoundingClientRect();
        row.scrollTo({
            left: row.scrollLeft + box.left - frame.left - (frame.width - box.width) / 2,
            behavior: smooth && !motionless() ? 'smooth' : 'instant',
        });
    }

    /* The strip answers at once, before the panel it names has arrived. */
    function light(link) {
        tabs().forEach(function (tab) {
            var on = tab === link;
            tab.classList.toggle('active', on);
            if (on) {
                tab.setAttribute('aria-current', 'page');
            } else {
                tab.removeAttribute('aria-current');
            }
        });
        centre(true);
    }

    centre(false);

    /* A form being filled in is not left behind by a gesture that is easy to
       make by accident: the settings tabs are forms. Only a field that holds
       something other than what the page arrived with counts, so a reply sent
       and cleared gives the gesture back; the search field in the bar is not
       part of the page. */
    function changed(field) {
        if (field.type === 'checkbox' || field.type === 'radio') {
            return field.checked !== field.defaultChecked;
        }
        if (field.tagName === 'SELECT') {
            var options = Array.prototype.slice.call(field.options);
            /* A single choice with no option marked arrives on its first one,
               which is "any" on a shelf's filters: read as a change, it held
               every shelf still. */
            var marked = field.multiple || options.some(function (option) {
                return option.defaultSelected;
            });
            return options.some(function (option, index) {
                return option.selected !== (marked ? option.defaultSelected : index === 0);
            });
        }
        return field.type !== 'hidden' && field.value !== field.defaultValue;
    }

    function editing() {
        var fields = document.querySelectorAll('#main input, #main textarea, #main select');
        return Array.prototype.some.call(fields, changed);
    }

    /* ---- Asking for the next tab ---- */

    var answers = {};

    /* A full page, as a visitor arriving at the address would get it: the
       views answer htmx with a slice of a list instead, so this is asked
       without htmx's headers, and htmx is handed the page to take the panel
       from. Kept a little while, so a slide abandoned and tried again does not
       ask twice. */
    function ask(href) {
        if (!answers[href]) {
            var controller = new AbortController();
            var timer = window.setTimeout(function () {
                controller.abort();
            }, PATIENCE);
            answers[href] = fetch(href, {
                credentials: 'same-origin',
                headers: { Accept: 'text/html' },
                signal: controller.signal,
            }).then(function (response) {
                var landed = new URL(response.url).pathname;
                if (!response.ok || landed !== new URL(href).pathname) {
                    throw new Error('the tab answered ' + response.status + ' from ' + landed);
                }
                return response.text();
            }).finally(function () {
                window.clearTimeout(timer);
            });
            answers[href].catch(function () {}).then(function () {
                window.setTimeout(function () {
                    delete answers[href];
                }, PATIENCE);
            });
        }
        return answers[href];
    }

    var hinted = {};
    function prefetch(href) {
        if (inPlace()) {
            ask(href);
            return;
        }
        if (hinted[href]) {
            return;
        }
        hinted[href] = true;
        var hint;
        if (HTMLScriptElement.supports && HTMLScriptElement.supports('speculationrules')) {
            hint = document.createElement('script');
            hint.type = 'speculationrules';
            /* An inline script to the page's Content-Security-Policy, refused
               without the nonce its own head scripts carry. */
            var nonced = document.querySelector('script[nonce]');
            hint.nonce = nonced ? nonced.nonce : '';
            hint.textContent = JSON.stringify({ prefetch: [{ urls: [href] }] });
        } else {
            hint = document.createElement('link');
            hint.rel = 'prefetch';
            hint.href = href;
        }
        document.head.appendChild(hint);
    }

    /* ---- Moving ---- */

    var drawing = 0;

    /* A page of a hundred cards repainted on every move of a finger is a page
       that stutters on a phone. Lifted onto a layer of its own for the length
       of the gesture, it is only moved, not redrawn. */
    function lift(element, on) {
        element.style.willChange = on ? 'transform, opacity' : '';
    }

    function place(element, dx, fade) {
        window.cancelAnimationFrame(drawing);
        element.style.transform = dx ? 'translateX(' + dx + 'px)' : '';
        element.style.opacity = fade < 1 ? String(fade) : '';
    }

    /* Moves come faster than the screen draws; only the last one before each
       frame is worth drawing. */
    function follow(element, dx, fade) {
        window.cancelAnimationFrame(drawing);
        drawing = window.requestAnimationFrame(function () {
            place(element, dx, fade);
        });
    }

    function offset(element) {
        var moved = /translateX\((-?[\d.]+)px\)/.exec(element.style.transform);
        return moved ? parseFloat(moved[1]) : 0;
    }

    /* Hands the element, from wherever the finger left it, to an animation
       the compositor runs; the inline position is dropped underneath it. */
    function glide(element, to, fade, duration, easing) {
        window.cancelAnimationFrame(drawing);
        var motion = element.animate([{
            transform: element.style.transform || 'none',
            opacity: element.style.opacity || '1',
        }, {
            transform: to ? 'translateX(' + to + 'px)' : 'none',
            opacity: String(fade),
        }], { duration: motionless() ? 0 : duration, easing: easing, fill: 'forwards' });
        element.style.transform = '';
        element.style.opacity = '';
        return motion;
    }

    function springBack(element) {
        glide(element, 0, 1, 150, EASE_OUT).finished.then(function (motion) {
            lift(element, false);
            motion.cancel();
        }, function () {});
    }

    /* ---- Opening a tab ---- */

    var busy = false;
    /* Counts the tabs asked for, so that one overtaken by another — or by the
       page being left — is dropped when it arrives instead of swapped in. */
    var generation = 0;
    var leaving = false;
    /* The address what is outside the panel was drawn for. Not read from the
       window when a tab arrives: "back" has already changed it by then. */
    var drawnFor = window.location.pathname + window.location.search;

    /* Where the strip sits under the bar, so a panel opened from far down a
       long one starts where it is read from rather than somewhere in it. */
    function stripTop() {
        var bar = document.querySelector('.app-navbar');
        var under = bar ? bar.getBoundingClientRect().bottom : 0;
        return window.scrollY + strip().getBoundingClientRect().top - under;
    }

    function waiting(on) {
        var shown = document.querySelector('.app-tab-wait');
        if (on && !shown) {
            shown = document.createElement('div');
            shown.className = 'app-tab-wait';
            shown.setAttribute('aria-hidden', 'true');
            shown.innerHTML = '<span class="spinner-border spinner-border-sm"></span>';
            strip().after(shown);
        } else if (!on && shown) {
            shown.remove();
        }
        var panel = document.getElementById('tab-panel');
        if (panel) {
            panel.setAttribute('aria-busy', on ? 'true' : 'false');
        }
    }

    /* `replace` when the address is already the tab's: going there again
       must not leave "back" landing on the same page. */
    function leave(href, step, replace) {
        leaving = true;
        try {
            window.sessionStorage.setItem(
                SWIPE_KEY, (step > 0 ? 'swipe-next' : 'swipe-previous') + ' ' + href);
        } catch (err) {
            /* Storage refused: the tab still opens, only without the slide. */
        }
        if (replace) {
            window.location.replace(href);
        } else {
            window.location.assign(href);
        }
    }

    /* The tab this history entry is: the address of the page as it was loaded
       may name none (a profile without `?tab=`), so the entry says which. */
    function tabOfEntry(state) {
        var href = (state && state.tab) || window.location.href;
        return tabs().find(function (tab) {
            return tab.href === href;
        });
    }

    /* The page as the address says it is: nothing waiting, nothing moving, and
       the tab that is showing lit — not the one that was asked for. */
    function steady() {
        busy = false;
        waiting(false);
        var showing = tabOfEntry(window.history.state);
        if (showing) {
            light(showing);
        }
    }

    /* What it was on the way out is what a page brought back by "back" would
       otherwise still be: pushed aside, half gone, still waiting for a tab. */
    window.addEventListener('pageshow', function (event) {
        /* Only a page coming back from the cache: a first load fires this too,
           once its last picture is in, and on a long page that is well after
           the reader has started using the tabs. */
        if (!event.persisted) {
            return;
        }
        generation += 1;
        leaving = false;
        var element = mover();
        element.getAnimations().forEach(function (motion) {
            motion.cancel();
        });
        place(element, 0, 1);
        lift(element, false);
        steady();
    });

    /* Where a keyboard was, it stays: on the strip if it was there, otherwise
       on the name of what is now showing. */
    function refocus(wasOnStrip) {
        var heading = document.getElementById('tab-heading');
        var target = wasOnStrip || !heading ? strip().querySelector('.nav-link.active') : heading;
        if (target === heading) {
            heading.tabIndex = -1;
        }
        target.focus({ preventScroll: true });
    }

    /* `step` is +1 for the tab to the right of the lit one, -1 for the left;
       `remember` is false when the browser's own history is what moved. */
    function open(link, step, remember) {
        var href = link.href;
        var panel = document.getElementById('tab-panel');
        if (!panel) {
            leave(href, step, !remember);
            return;
        }
        if (busy) {
            return;
        }
        busy = true;
        generation += 1;
        var mine = generation;
        var answer = ask(href);
        var focus = document.activeElement;
        var onStrip = strip().contains(focus);
        var inPanel = panel.contains(focus);
        var swapped = false;
        var pushed = false;
        light(link);
        var width = window.innerWidth;
        /* Held still, the old panel stays until the new one takes its place,
           as a page does between two loads; gone at once, it left a blank. */
        var out = motionless() ? null : glide(panel,
            -step * Math.max(Math.abs(offset(panel)) + 40, width * 0.3), 0, 160, EASE_IN);
        /* Only once the old panel has gone and the new one is still not here:
           a tab that is quick to come never shows it. */
        var slow = window.setTimeout(function () {
            waiting(true);
        }, 300);

        Promise.all([answer, out && out.finished]).then(function (results) {
            if (mine !== generation || leaving) {
                return null;
            }
            window.clearTimeout(slow);
            if (window.scrollY > stripTop()) {
                window.scrollTo({ top: stripTop(), behavior: 'instant' });
            }
            /* Before the swap, which renames the page: a title changed first
               would be written on the entry being left. */
            if (remember) {
                window.history.pushState({ mbTab: true, tab: href }, '', href);
                pushed = true;
            }
            window.htmx.swap(panel, results[0], {
                swapStyle: 'outerHTML',
                swapDelay: 0,
                settleDelay: 0,
            }, {
                select: '#tab-panel',
                selectOOB: '#tab-strip,#tab-heading,#app-breadcrumb',
            });
            swapped = true;
            waiting(false);
            centre(false);
            if (onStrip || inPanel) {
                refocus(onStrip);
            }
            /* What is outside the panel was drawn for the address the page
               came in at; a form there that comes back to it must come back
               here instead. */
            var now = window.location.pathname + window.location.search;
            document.querySelectorAll('input[name="next"]').forEach(function (field) {
                if (field.value === drawnFor) {
                    field.value = now;
                }
            });
            drawnFor = now;
            return document.getElementById('tab-panel').animate([
                { transform: 'translateX(' + step * width * 0.25 + 'px)', opacity: 0 },
                { transform: 'none', opacity: 1 },
            ], { duration: motionless() ? 0 : 220, easing: EASE_OUT }).finished;
        }).then(function () {
            if (mine === generation) {
                busy = false;
            }
        }, function (err) {
            if (mine !== generation || leaving) {
                return;
            }
            window.clearTimeout(slow);
            if (swapped) {
                busy = false;
                return;
            }
            window.console.warn('Opening the tab in place failed; loading it whole.', err);
            steady();
            leave(href, step, !remember || pushed);
        });
    }

    document.addEventListener('click', function (event) {
        var link = event.target.closest && event.target.closest('.app-tabs .nav-link[href]');
        if (!link || !plainClick(event) || !inPlace()) {
            return;
        }
        /* A second touch while one tab is on its way waits for it, rather
           than racing it with a whole page. */
        if (busy) {
            event.preventDefault();
            return;
        }
        if (link.classList.contains('active')) {
            return;
        }
        event.preventDefault();
        open(link, tabs().indexOf(link) > litIndex() ? 1 : -1, true);
    });

    /* "Back" and "forward" between tabs opened here stay here too. */
    if (inPlace() && litIndex() >= 0) {
        window.history.replaceState(Object.assign({}, window.history.state, {
            mbTab: true,
            tab: tabs()[litIndex()].href,
        }), '');
    }
    window.addEventListener('popstate', function (event) {
        if (!event.state || !event.state.mbTab || !inPlace()) {
            return;
        }
        var link = tabOfEntry(event.state);
        if (!link) {
            window.location.reload();
            return;
        }
        if (busy) {
            generation += 1;
            busy = false;
            waiting(false);
        }
        var list = tabs();
        if (!link.classList.contains('active')) {
            open(link, list.indexOf(link) > litIndex() ? 1 : -1, false);
        }
    });

    /* ---- The gesture ---- */

    function scrollsSideways(node) {
        if (node.scrollWidth <= node.clientWidth) {
            return false;
        }
        var overflow = getComputedStyle(node).overflowX;
        return overflow === 'auto' || overflow === 'scroll';
    }

    /* Whatever under the finger already answers a sideways slide keeps it. */
    function claimed(target) {
        if (target.closest('input, textarea, select, [contenteditable], dialog[open], '
            + '.modal.show, .app-navbar, .app-tabbar, [data-no-swipe]')) {
            return true;
        }
        for (var node = target; node && node !== document.body; node = node.parentElement) {
            if (scrollsSideways(node)) {
                return true;
            }
        }
        return false;
    }

    /* Which tab lies the way the content is being pushed: pushed to the left,
       it brings in what was to its right. */
    function towards(dx) {
        return tabs()[litIndex() + (dx < 0 ? 1 : -1)];
    }

    var start = null;

    document.addEventListener('touchstart', function (event) {
        /* A second finger is a pinch, not the rest of the slide. */
        abandon();
        if (event.touches.length !== 1 || busy) {
            return;
        }
        var touch = event.touches[0];
        /* Zoomed in, a sideways slide is how the reader moves around the page. */
        var zoomed = window.visualViewport && window.visualViewport.scale > 1.01;
        if (zoomed || touch.clientX < EDGE || touch.clientX > window.innerWidth - EDGE
            || claimed(event.target) || editing()) {
            return;
        }
        start = { x: touch.clientX, y: touch.clientY, at: event.timeStamp, sideways: null };
    }, { passive: true });

    document.addEventListener('touchmove', function (event) {
        if (!start || event.touches.length !== 1) {
            return;
        }
        var touch = event.touches[0];
        var dx = touch.clientX - start.x;
        var dy = touch.clientY - start.y;
        if (start.sideways === null) {
            if (Math.max(Math.abs(dx), Math.abs(dy)) < LOCK) {
                return;
            }
            start.sideways = Math.abs(dx) > SLANT * Math.abs(dy);
            if (!start.sideways) {
                start = null;
                return;
            }
            start.element = mover();
            lift(start.element, !motionless());
        }
        var next = towards(dx);
        if (next) {
            prefetch(next.href);
        }
        if (motionless()) {
            return;
        }
        /* The content stays under the finger, as a page held by it would; where
           there is no tab to pull in, it gives a little and no more. */
        var pull = next ? 1 : 0.12;
        follow(start.element, dx * pull,
            next ? 1 - Math.min(Math.abs(dx) / window.innerWidth, 0.4) : 1);
    }, { passive: true });

    function abandon() {
        if (start && start.sideways) {
            springBack(start.element);
        }
        start = null;
    }

    document.addEventListener('touchcancel', abandon, { passive: true });

    document.addEventListener('touchend', function (event) {
        if (!start || !start.sideways || event.changedTouches.length !== 1) {
            abandon();
            return;
        }
        var dx = event.changedTouches[0].clientX - start.x;
        var speed = Math.abs(dx) / Math.max(event.timeStamp - start.at, 1);
        var far = Math.abs(dx) >= window.innerWidth * COMMIT;
        var flicked = Math.abs(dx) >= MIN_FLICK && speed >= FLICK_SPEED;
        var next = towards(dx);
        var selection = window.getSelection();
        if (!next || !(far || flicked) || (selection && !selection.isCollapsed)) {
            abandon();
            return;
        }
        var element = start.element;
        var step = dx < 0 ? 1 : -1;
        start = null;
        if (inPlace()) {
            open(next, step, true);
            return;
        }
        /* Off it goes at once, whatever the network: the page that replaces it
           takes the time it takes, and the reader has to see the gesture was
           taken in the meantime. */
        glide(element, -step * window.innerWidth * 0.6, 0.3, 150, EASE_OUT);
        leave(next.href, step);
    }, { passive: true });
})();
