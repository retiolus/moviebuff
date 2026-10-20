/* What a thumb expects of an app, given to the pages that look like one.
 *
 * Touching the lit entry of the tab bar takes the reader back to the top of
 * the page they are on. Touched again, at the top, it is the link it always
 * was and opens the section from its start. A shortcut for scrolling, so
 * nothing changes with scripting off.
 */
(function () {
    'use strict';

    function reducedMotion() {
        return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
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
        window.scrollTo({ top: 0, behavior: reducedMotion() ? 'auto' : 'smooth' });
    });
})();
