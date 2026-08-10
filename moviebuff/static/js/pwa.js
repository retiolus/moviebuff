/* Installed app behaviour: register the worker, offer the install, announce updates.
 *
 * Everything here is an enhancement. With scripting off the site is unchanged,
 * only the offline fallback and the install offer are missing.
 */
(function () {
    'use strict';

    var script = document.currentScript;
    var workerUrl = script ? script.dataset.worker : null;
    var HINT_KEY = 'moviebuff.install-hint-dismissed';
    var HINT_SILENCE_DAYS = 30;

    var standalone = window.matchMedia('(display-mode: standalone)').matches
        || window.matchMedia('(display-mode: minimal-ui)').matches
        || window.navigator.standalone === true;
    if (standalone) {
        document.documentElement.classList.add('pwa-standalone');
    }

    function show(element) {
        if (element) {
            element.hidden = false;
        }
    }

    function hide(element) {
        if (element) {
            element.hidden = true;
        }
    }

    function dismissedRecently() {
        try {
            var stamp = window.localStorage.getItem(HINT_KEY);
            if (!stamp) {
                return false;
            }
            var days = (Date.now() - Number(stamp)) / 86400000;
            return days < HINT_SILENCE_DAYS;
        } catch (error) {
            return false;
        }
    }

    function rememberDismissal() {
        try {
            window.localStorage.setItem(HINT_KEY, String(Date.now()));
        } catch (error) {
            /* Private browsing: the offer simply comes back next time. */
        }
    }

    function onDismiss(panel) {
        if (!panel) {
            return;
        }
        var button = panel.querySelector('[data-pwa-dismiss]');
        if (button) {
            button.addEventListener('click', function () {
                hide(panel);
                rememberDismissal();
            });
        }
    }

    /* --- Installation ------------------------------------------------------ */

    var offer = document.getElementById('pwa-install');
    var iosHint = document.getElementById('pwa-ios');
    var deferredPrompt = null;

    onDismiss(offer);
    onDismiss(iosHint);

    function requestInstall() {
        if (!deferredPrompt) {
            return;
        }
        var prompt = deferredPrompt;
        deferredPrompt = null;
        hide(offer);
        prompt.prompt();
    }

    var acceptButton = offer ? offer.querySelector('[data-pwa-accept]') : null;
    if (acceptButton) {
        acceptButton.addEventListener('click', requestInstall);
    }
    Array.prototype.forEach.call(document.querySelectorAll('[data-pwa-install]'), function (trigger) {
        trigger.addEventListener('click', function (event) {
            event.preventDefault();
            if (deferredPrompt) {
                requestInstall();
            } else {
                show(iosHint);
            }
        });
    });

    function revealTriggers() {
        Array.prototype.forEach.call(document.querySelectorAll('[data-pwa-install]'), show);
    }

    window.addEventListener('beforeinstallprompt', function (event) {
        event.preventDefault();
        deferredPrompt = event;
        revealTriggers();
        /* A browser that can install in one tap makes the manual recipe noise. */
        hide(iosHint);
        if (!dismissedRecently()) {
            show(offer);
        }
    });

    window.addEventListener('appinstalled', function () {
        deferredPrompt = null;
        hide(offer);
        hide(iosHint);
    });

    var iosDevice = /iphone|ipod|ipad/i.test(window.navigator.userAgent)
        || (window.navigator.platform === 'MacIntel' && window.navigator.maxTouchPoints > 1);
    /* Only Safari can add to the Home Screen on iOS, and it fires no event. */
    var iosBrowserCanInstall = iosDevice
        && !/crios|fxios|edgios|opt\//i.test(window.navigator.userAgent);
    if (iosBrowserCanInstall && !standalone) {
        revealTriggers();
        if (!dismissedRecently()) {
            show(iosHint);
        }
    }

    /* --- Worker registration and updates ----------------------------------- */

    if (!('serviceWorker' in window.navigator) || !workerUrl) {
        return;
    }

    var updateNotice = document.getElementById('pwa-update');
    var hadController = Boolean(window.navigator.serviceWorker.controller);
    var reloading = false;

    function announceUpdate(worker) {
        if (!updateNotice || !worker) {
            return;
        }
        show(updateNotice);
        var button = updateNotice.querySelector('[data-pwa-reload]');
        if (button) {
            button.addEventListener('click', function () {
                button.disabled = true;
                worker.postMessage({ type: 'SKIP_WAITING' });
            }, { once: true });
        }
    }

    window.navigator.serviceWorker.addEventListener('controllerchange', function () {
        /* The first worker claims the page on the very first visit: not an update. */
        if (!hadController || reloading) {
            return;
        }
        reloading = true;
        window.location.reload();
    });

    window.addEventListener('load', function () {
        window.navigator.serviceWorker.register(workerUrl, { scope: '/' })
            .then(function (registration) {
                if (registration.waiting) {
                    announceUpdate(registration.waiting);
                }
                registration.addEventListener('updatefound', function () {
                    var installing = registration.installing;
                    if (!installing) {
                        return;
                    }
                    installing.addEventListener('statechange', function () {
                        if (installing.state === 'installed' && hadController) {
                            announceUpdate(installing);
                        }
                    });
                });
            })
            .catch(function () {
                /* Without a worker the site still works; only offline support is lost. */
            });
    });
}());
