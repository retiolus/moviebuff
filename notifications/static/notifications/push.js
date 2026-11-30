/* Asks the browser to push when MovieBuff is not open; the subscription is re-sent when changed or a day old.
 * The template holds every word; this file only un-hides it.
 */
(function () {
    'use strict';

    var script = document.currentScript;
    if (!script) {
        return;
    }
    var publicKey = script.dataset.publicKey || '';
    var rememberUrl = script.dataset.rememberUrl;
    var forgetUrl = script.dataset.forgetUrl;
    var token = script.dataset.csrf;
    var member = script.dataset.member || '';

    /* Not on every page: each would hold one of the server's few workers for a write. */
    var SENT_KEY = 'mb-push-sent';
    var RESEND_AFTER = 24 * 60 * 60 * 1000;

    var possible = Boolean(publicKey) &&
        'serviceWorker' in window.navigator &&
        'PushManager' in window &&
        'Notification' in window;

    /* Safari on iPhone and iPad pushes only to a site added to the Home Screen; iPadOS calls itself a Mac. */
    var navigator = window.navigator;
    var apple = /iPhone|iPad|iPod/.test(navigator.userAgent) ||
        (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    var fromHomeScreen = navigator.standalone === true ||
        window.matchMedia('(display-mode: standalone)').matches;
    var homeScreenFirst = apple && !fromHomeScreen;

    var shown = null;

    function show(name) {
        shown = name;
        Array.prototype.forEach.call(document.querySelectorAll('[data-push-state]'), function (el) {
            el.hidden = el.dataset.pushState !== name;
        });
    }

    function offer(shown) {
        Array.prototype.forEach.call(document.querySelectorAll('[data-push-offer]'), function (el) {
            el.hidden = !shown;
        });
    }

    function keyBytes(value) {
        var padded = (value + '===').slice(0, value.length + (4 - value.length % 4) % 4);
        var raw = window.atob(padded.replace(/-/g, '+').replace(/_/g, '/'));
        var bytes = new Uint8Array(raw.length);
        for (var i = 0; i < raw.length; i += 1) {
            bytes[i] = raw.charCodeAt(i);
        }
        return bytes;
    }

    function tell(url, fields) {
        var body = new URLSearchParams(fields);
        return window.fetch(url, {
            method: 'POST',
            body: body,
            credentials: 'same-origin',
            headers: {
                'Content-Type': 'application/x-www-form-urlencoded',
                'X-CSRFToken': token,
                'X-Requested-With': 'script'
            }
        });
    }

    function described(subscription) {
        var raw = subscription.toJSON();
        return {
            endpoint: raw.endpoint,
            p256dh: (raw.keys || {}).p256dh || '',
            auth: (raw.keys || {}).auth || ''
        };
    }

    function subscribed(registration) {
        return registration.pushManager.getSubscription().then(function (existing) {
            if (existing) {
                return existing;
            }
            return registration.pushManager.subscribe({
                /* Every push carries a body, and a browser told otherwise may refuse to show one. */
                userVisibleOnly: true,
                applicationServerKey: keyBytes(publicKey)
            });
        });
    }

    function sentAlready(endpoint) {
        try {
            var sent = JSON.parse(window.localStorage.getItem(SENT_KEY) || 'null');
            return Boolean(sent) && sent.member === member && sent.endpoint === endpoint
                && Date.now() - sent.at < RESEND_AFTER;
        } catch (err) {
            return false;
        }
    }

    function noteSent(endpoint) {
        try {
            if (endpoint) {
                window.localStorage.setItem(SENT_KEY, JSON.stringify({
                    member: member, endpoint: endpoint, at: Date.now()
                }));
            } else {
                window.localStorage.removeItem(SENT_KEY);
            }
        } catch (err) {
        }
    }

    function settle(again) {
        if (window.Notification.permission === 'denied') {
            show('blocked');
            return;
        }
        if (window.Notification.permission !== 'granted') {
            show('off');
            return;
        }
        window.navigator.serviceWorker.ready.then(subscribed).then(function (subscription) {
            if (!again && sentAlready(subscription.endpoint)) {
                return { ok: true };
            }
            return tell(rememberUrl, described(subscription)).then(function (response) {
                noteSent(response.ok ? subscription.endpoint : null);
                return response;
            });
        }).then(function (response) {
            show(response && response.ok ? 'on' : 'off');
        }).catch(function () {
            show('off');
        });
    }

    function turnOn(button) {
        button.disabled = true;
        window.Notification.requestPermission().then(function (answer) {
            if (answer !== 'granted') {
                show(answer === 'denied' ? 'blocked' : 'off');
                return undefined;
            }
            return settle(true);
        }).catch(function () {
            show('off');
        }).then(function () {
            button.disabled = false;
        });
    }

    function turnOff(button) {
        button.disabled = true;
        window.navigator.serviceWorker.ready.then(function (registration) {
            return registration.pushManager.getSubscription();
        }).then(function (subscription) {
            if (!subscription) {
                return undefined;
            }
            var endpoint = subscription.endpoint;
            noteSent(null);
            return subscription.unsubscribe().then(function () {
                return tell(forgetUrl, { endpoint: endpoint });
            });
        }).catch(function () {
            return undefined;
        }).then(function () {
            show('off');
            button.disabled = false;
        });
    }

    document.addEventListener('htmx:load', function () {
        if (shown) {
            show(shown);
        }
        offer(possible);
    });

    if (homeScreenFirst && publicKey) {
        show('install');
        return;
    }
    if (!possible) {
        show('unsupported');
        return;
    }

    offer(true);
    document.addEventListener('click', function (event) {
        var on = event.target.closest ? event.target.closest('[data-push-enable]') : null;
        if (on) {
            event.preventDefault();
            turnOn(on);
            return;
        }
        var off = event.target.closest ? event.target.closest('[data-push-disable]') : null;
        if (off) {
            event.preventDefault();
            turnOff(off);
        }
    });

    settle(Boolean(document.querySelector('[data-push-state]')));
}());
