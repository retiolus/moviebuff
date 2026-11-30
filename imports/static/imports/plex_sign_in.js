/* Opens the PIN of a Plex sign-in from the member's browser: Plex's approval page warns when
 * it was asked for from elsewhere. On failure the form goes as it is and the server asks. */
(function () {
    'use strict';

    var PINS = 'https://plex.tv/api/v2/pins?strong=true';
    // Past this, plex.tv is not answering and the server is asked instead.
    var PATIENCE = 5000;
    var FIELDS = ['plex_pin', 'plex_code'];

    function field(form, name, value) {
        var input = document.createElement('input');
        input.type = 'hidden';
        input.name = name;
        input.value = value;
        form.appendChild(input);
    }

    document.addEventListener('submit', function (event) {
        var form = event.target;
        if (!form.hasAttribute('data-plex-client') || form.hasAttribute('data-plex-asked')) {
            return;
        }
        event.preventDefault();
        form.setAttribute('data-plex-asked', '');
        forget(form);
        var stop = new AbortController();
        var waiting = setTimeout(function () { stop.abort(); }, PATIENCE);
        fetch(PINS, {
            method: 'POST',
            signal: stop.signal,
            headers: {
                'Accept': 'application/json',
                'X-Plex-Client-Identifier': form.getAttribute('data-plex-client'),
                'X-Plex-Product': 'MovieBuff',
                'X-Plex-Version': '1',
                'X-Plex-Device-Name': form.getAttribute('data-plex-device')
            }
        }).then(function (response) {
            return response.ok ? response.json() : null;
        }).then(function (pin) {
            if (pin && /^[0-9]+$/.test(String(pin.id)) && typeof pin.code === 'string') {
                field(form, 'plex_pin', String(pin.id));
                field(form, 'plex_code', pin.code);
            }
        }).catch(function () {
            /* The server asks instead. */
        }).then(function () {
            clearTimeout(waiting);
            form.submit();
        });
    });

    /* Back from Plex, the page shows as left, with that PIN in it: asked afresh instead. */
    window.addEventListener('pageshow', function () {
        document.querySelectorAll('form[data-plex-asked]').forEach(function (form) {
            form.removeAttribute('data-plex-asked');
            forget(form);
        });
    });

    function forget(form) {
        FIELDS.forEach(function (name) {
            form.querySelectorAll('input[name="' + name + '"]').forEach(function (input) {
                input.remove();
            });
        });
    }
}());
