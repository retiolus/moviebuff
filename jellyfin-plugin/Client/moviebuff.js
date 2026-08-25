/**
 * The member's own panel, reached from their settings menu.
 *
 * Jellyfin gives a plugin no supported way to put anything in front of a member,
 * so this file is loaded by a script tag written into index.html at startup, and
 * it finds its place in the interface by looking for it. That makes it fragile in
 * a specific way worth stating: a future web client that renames a class breaks
 * the entry point and nothing else. The panel, the calls and the server side all
 * keep working; a member would reach them by URL instead of by menu.
 *
 * Running inside the web client is also what makes the whole design simple. The
 * page already holds a signed-in session, so every call below goes out as the
 * member without anything being typed, pasted or approved. There is no token
 * here, nowhere to put one, and no way to act as anybody but yourself.
 */
(function () {
    'use strict';

    var PANEL = 'movieBuffPanel';
    var LINK = 'movieBuffMenuLink';

    function api(path, method, body) {
        return window.ApiClient.ajax({
            type: method || 'GET',
            url: window.ApiClient.getUrl('MovieBuff/' + path),
            contentType: 'application/json',
            data: body ? JSON.stringify(body) : undefined,
            dataType: 'json'
        });
    }

    /**
     * Read the sentence the server sent, whatever shape the failure arrives in.
     *
     * The far side writes an explanation a member can act on — the address is
     * wrong, the code ran out — and showing a generic apology instead of it
     * sends them to check the one thing that was fine. Two shapes are handled
     * because the web client's own caller has used both over the years: a fetch
     * Response, and something carrying responseText.
     */
    function refusal(failure, fallback) {
        if (failure && typeof failure.json === 'function') {
            return failure.json()
                .then(function (said) { return (said && said.reason) || fallback; })
                .catch(function () { return fallback; });
        }
        try {
            return Promise.resolve(JSON.parse(failure.responseText).reason || fallback);
        } catch (e) {
            return Promise.resolve(fallback);
        }
    }

    function el(tag, className, text) {
        var made = document.createElement(tag);
        if (className) { made.className = className; }
        if (text) { made.textContent = text; }
        return made;
    }

    /** One block of the panel: a heading, a sentence, and whatever acts on it. */
    function section(title, explanation) {
        var block = el('div', 'verticalSection');
        block.style.marginBottom = '2em';
        block.appendChild(el('h2', 'sectionTitle', title));
        var said = el('div', 'fieldDescription', explanation);
        said.style.marginBottom = '1em';
        block.appendChild(said);
        return block;
    }

    function button(label, kind) {
        var made = el('button', 'emby-button raised ' + (kind || ''), label);
        made.setAttribute('is', 'emby-button');
        made.type = 'button';
        return made;
    }

    function close() {
        var open = document.getElementById(PANEL);
        if (open) { open.remove(); }
    }

    function draw(state) {
        close();

        var screen = el('div');
        screen.id = PANEL;
        screen.style.cssText = 'position:fixed;inset:0;z-index:1000;overflow:auto;'
            + 'background:rgba(0,0,0,.85);padding:2em 1em;';

        var sheet = el('div', 'readOnlyContent');
        sheet.style.cssText = 'max-width:34em;margin:0 auto;background:#101010;'
            + 'border-radius:.5em;padding:1.5em;';
        screen.appendChild(sheet);

        var top = el('div');
        top.style.cssText = 'display:flex;justify-content:space-between;align-items:center;';
        top.appendChild(el('h1', null, 'MovieBuff'));
        var shut = button('Close');
        shut.addEventListener('click', close);
        top.appendChild(shut);
        sheet.appendChild(top);

        if (!state.may_bind && !state.connected) {
            var refused = section(
                'Not available here',
                'The administrator of this server has turned MovieBuff connections off.');
            sheet.appendChild(refused);
            document.body.appendChild(screen);
            return;
        }

        sheet.appendChild(state.connected ? bound(state) : unbound(state));

        // The two halves are drawn as two blocks, always, and never as one switch
        // with a second meaning. Sending a history and reporting tonight are
        // different decisions: somebody may want either without the other, and a
        // panel that folded them together would make one of those impossible to
        // express and the other easy to do by accident.
        if (state.connected) {
            sheet.appendChild(live(state));
        }

        sheet.appendChild(history(state));
        document.body.appendChild(screen);
    }

    function unbound(state) {
        var block = section(
            'Connect an account',
            'Open MovieBuff, go to Settings and then Connections, and ask it to connect a '
            + 'media server. It shows you a short code. Type that code here.');

        var field = el('div', 'inputContainer');
        var input = el('input', 'emby-input');
        input.setAttribute('is', 'emby-input');
        input.type = 'text';
        input.autocapitalize = 'characters';
        input.placeholder = 'Code from MovieBuff';
        field.appendChild(input);
        block.appendChild(field);

        var said = el('div', 'fieldDescription');
        said.style.color = '#ff8a80';
        said.style.margin = '.5em 0';
        block.appendChild(said);

        var go = button('Connect', 'button-submit');
        go.addEventListener('click', function () {
            var code = input.value.trim();
            if (!code) {
                said.textContent = 'Enter the code MovieBuff showed you.';
                return;
            }
            go.disabled = true;
            said.textContent = '';
            api('bind', 'POST', { code: code })
                .then(draw)
                .catch(function (failure) {
                    go.disabled = false;
                    refusal(failure, 'That did not work. Check the code and try again.')
                        .then(function (reason) { said.textContent = reason; });
                });
        });
        input.addEventListener('keydown', function (e) { if (e.key === 'Enter') { go.click(); } });
        block.appendChild(go);

        var where = el('div', 'fieldDescription');
        where.style.marginTop = '1em';
        var link = el('a', null, state.server_url);
        link.href = state.server_url;
        link.target = '_blank';
        link.rel = 'noopener';
        where.appendChild(document.createTextNode('This server reports to '));
        where.appendChild(link);
        where.appendChild(document.createTextNode(
            '. Your code has to come from that one — an administrator sets the address.'));
        block.appendChild(where);
        return block;
    }

    function bound(state) {
        var block = section('Connected', 'This server reports to ' + (state.account || 'your account') + '.');
        var off = button('Disconnect');
        off.addEventListener('click', function () {
            off.disabled = true;
            api('unbind', 'POST').then(draw).catch(function () { off.disabled = false; });
        });
        block.appendChild(off);

        var kept = el('div', 'fieldDescription');
        kept.style.marginTop = '.75em';
        kept.textContent = 'Disconnecting stops this server reporting. Nothing already on '
            + 'MovieBuff is removed, and you can connect again at any time.';
        block.appendChild(kept);
        return block;
    }

    function live(state) {
        var block = section(
            'As you watch',
            'What you play, mark, rate or star here is sent to MovieBuff at the moment it '
            + 'happens. Turning this off stops that and changes nothing else.');

        var label = el('label', 'emby-checkbox-label');
        var box = el('input');
        box.setAttribute('is', 'emby-checkbox');
        box.type = 'checkbox';
        box.checked = state.live;
        label.appendChild(box);
        label.appendChild(el('span', null, 'Report what I watch here'));
        block.appendChild(label);

        box.addEventListener('change', function () {
            box.disabled = true;
            api('live', 'POST', { enabled: box.checked })
                .then(function (fresh) { box.disabled = false; box.checked = fresh.live; })
                .catch(function () { box.disabled = false; box.checked = !box.checked; });
        });
        return block;
    }

    function history(state) {
        var block = section(
            'What you watched before today',
            'Sending your history is a separate thing, done once, and it is never sent by '
            + 'the switch above. It arrives quietly: a decade of viewings does not appear '
            + 'in front of the people who follow you.');

        var go = button('Send my history');
        go.addEventListener('click', function () {
            window.open(state.server_url.replace(/\/$/, '') + '/imports/', '_blank', 'noopener');
        });
        block.appendChild(go);

        var said = el('div', 'fieldDescription');
        said.style.marginTop = '.75em';
        said.textContent = 'This opens MovieBuff, where you choose what to bring across.';
        block.appendChild(said);
        return block;
    }

    function open() {
        api('state').then(draw).catch(function () { /* the menu entry simply does nothing */ });
    }

    /**
     * Put the entry in the member's own settings menu.
     *
     * Watched for rather than added once: the web client is a single page, so the
     * settings menu is built and thrown away as the member navigates, and an entry
     * added at load would be gone by the time they went looking for it.
     */
    function place() {
        var menu = document.querySelector('#myPreferencesMenuPage:not(.hide) .verticalSection');
        if (!menu || document.getElementById(LINK)) { return; }

        var link = el('a', 'listItem-border emby-button');
        link.id = LINK;
        link.setAttribute('is', 'emby-linkbutton');
        link.setAttribute('data-ripple', 'false');
        link.href = '#';
        link.style.cssText = 'display:block;padding:0;margin:0;';
        link.innerHTML = '<div class="listItem">'
            + '<span class="material-icons listItemIcon listItemIcon-transparent" aria-hidden="true">movie</span>'
            + '<div class="listItemBody"><div class="listItemBodyText">MovieBuff</div>'
            + '<div class="listItemBodyText secondary">Report what you watch here</div></div>'
            + '</div>';
        link.addEventListener('click', function (e) { e.preventDefault(); open(); });
        menu.appendChild(link);
    }

    new MutationObserver(place).observe(document.body, { childList: true, subtree: true });
    place();
})();
