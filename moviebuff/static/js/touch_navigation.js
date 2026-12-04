/* Touch gestures, shortcuts for links already on the page; a page with `#tab-panel` opens tabs in place.
 * Movement is transform/opacity only, so the compositor keeps drawing while the page is busy.
 */
(function () {
    'use strict';

    /* Read by the page that opens next, which animates the slide. */
    var SWIPE_KEY = 'mb-swipe';

    /* Android and iOS take a slide from the very edge as "back": a tab change there would fire on top of it. */
    var EDGE = 24;
    var LOCK = 10;
    var SLANT = 1.5;
    var COMMIT = 0.25;
    var MIN_FLICK = 40;
    var FLICK_SPEED = 0.5;
    var PATIENCE = 10000;
    var EASE_OUT = 'cubic-bezier(0.2, 0, 0, 1)';
    var EASE_IN = 'cubic-bezier(0.4, 0, 1, 1)';

    /* Only for a page held under a finger; the same condition gates the page transitions in app.css. */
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

    function mover() {
        return document.getElementById('tab-panel') || document.getElementById('main');
    }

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
    }

    function changed(field) {
        if (field.type === 'checkbox' || field.type === 'radio') {
            return field.checked !== field.defaultChecked;
        }
        if (field.tagName === 'SELECT') {
            var options = Array.prototype.slice.call(field.options);
            /* A single choice with no option marked arrives on its first: read as a change, it held every shelf still. */
            var marked = field.multiple || options.some(function (option) {
                return option.defaultSelected;
            });
            return options.some(function (option, index) {
                return option.selected !== (marked ? option.defaultSelected : index === 0);
            });
        }
        return field.type !== 'hidden' && field.value !== field.defaultValue;
    }

    /* Only a field changed since arrival blocks the slide, so a reply sent and cleared gives it back. */
    function editing() {
        var fields = document.querySelectorAll('#main input, #main textarea, #main select');
        return Array.prototype.some.call(fields, changed);
    }


    var answers = {};

    /* Asked without htmx's headers: views answer htmx with a list slice, and a full page is needed. */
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
            /* An inline script is refused by the CSP without the nonce its head scripts carry. */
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


    var drawing = 0;

    function lift(element, on) {
        element.style.willChange = on ? 'transform, opacity' : '';
    }

    function place(element, dx, fade) {
        window.cancelAnimationFrame(drawing);
        element.style.transform = dx ? 'translateX(' + dx + 'px)' : '';
        element.style.opacity = fade < 1 ? String(fade) : '';
    }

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


    var busy = false;
    var generation = 0;
    var leaving = false;
    /* Not read from the window on arrival: "back" has changed it by then. */
    var drawnFor = window.location.pathname + window.location.search;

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
            /* After the frame js/tab_strip.js puts round the strip: inside it would shift the arrows. */
            var row = strip();
            (row.closest('.app-tabs-frame') || row).after(shown);
        } else if (!on && shown) {
            shown.remove();
        }
        var panel = document.getElementById('tab-panel');
        if (panel) {
            panel.setAttribute('aria-busy', on ? 'true' : 'false');
        }
    }

    function leave(href, step, replace) {
        leaving = true;
        try {
            window.sessionStorage.setItem(
                SWIPE_KEY, (step > 0 ? 'swipe-next' : 'swipe-previous') + ' ' + href);
        } catch (err) {
        }
        if (replace) {
            window.location.replace(href);
        } else {
            window.location.assign(href);
        }
    }

    /* The loaded address may name no tab (a profile without `?tab=`). */
    function tabOfEntry(state) {
        var href = (state && state.tab) || window.location.href;
        return tabs().find(function (tab) {
            return tab.href === href;
        });
    }

    function steady() {
        busy = false;
        waiting(false);
        var showing = tabOfEntry(window.history.state);
        if (showing) {
            light(showing);
        }
    }

    window.addEventListener('pageshow', function (event) {
        /* Only a page coming back from the cache: a first load fires this too, and late. */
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

    function refocus(wasOnStrip) {
        var heading = document.getElementById('tab-heading');
        var target = wasOnStrip || !heading ? strip().querySelector('.nav-link.active') : heading;
        if (target === heading) {
            heading.tabIndex = -1;
        }
        target.focus({ preventScroll: true });
    }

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
        var out = motionless() ? null : glide(panel,
            -step * Math.max(Math.abs(offset(panel)) + 40, width * 0.3), 0, 160, EASE_IN);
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
            /* Before the swap, which renames the page: a title changed first would be written on the entry being left. */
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
                selectOOB: '#tab-strip,#tab-tools,#tab-groups,#tab-heading,#app-breadcrumb',
            });
            swapped = true;
            waiting(false);
            if (onStrip || inPanel) {
                refocus(onStrip);
            }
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


    function scrollsSideways(node) {
        if (node.scrollWidth <= node.clientWidth) {
            return false;
        }
        var overflow = getComputedStyle(node).overflowX;
        return overflow === 'auto' || overflow === 'scroll';
    }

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

    function towards(dx) {
        return tabs()[litIndex() + (dx < 0 ? 1 : -1)];
    }

    var start = null;

    document.addEventListener('touchstart', function (event) {
        abandon();
        if (event.touches.length !== 1 || busy) {
            return;
        }
        var touch = event.touches[0];
        /* Zoomed in, a sideways slide pans the page: never a tab change. */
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
        glide(element, -step * window.innerWidth * 0.6, 0.3, 150, EASE_OUT);
        leave(next.href, step);
    }, { passive: true });
})();
