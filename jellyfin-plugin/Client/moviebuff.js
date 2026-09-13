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

        // Where the code came from, asked before the code itself: a member who has
        // an account on another server has to say so first, or the code they are
        // about to type will be offered to a server that never minted it. That was
        // the one failure this panel could not explain, so it is now a field.
        var server = where(state);
        if (server.field) { block.appendChild(server.field); }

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
            api('bind', 'POST', { code: code, server: server.value() })
                .then(draw)
                .catch(function (failure) {
                    go.disabled = false;
                    refusal(failure, 'That did not work. Check the code and try again.')
                        .then(function (reason) { said.textContent = reason; });
                });
        });
        input.addEventListener('keydown', function (e) { if (e.key === 'Enter') { go.click(); } });
        block.appendChild(go);

        return block;
    }

    /**
     * Ask which MovieBuff the code came from, in whatever way this server allows.
     *
     * Three shapes, and the panel picks the honest one rather than always drawing
     * a field: a member free to name any server gets a box, one held to a list of
     * several gets that list, and one held to a single address is told what it is
     * instead of being asked a question with one answer.
     */
    function where(state) {
        var offered = state.servers || [];
        if (state.may_choose_server) {
            var box = el('div', 'inputContainer');
            var label = el('label', 'inputLabel inputLabelUnfocused', 'Your MovieBuff server');
            label.htmlFor = 'movieBuffServer';
            var typed = el('input', 'emby-input');
            typed.setAttribute('is', 'emby-input');
            typed.id = 'movieBuffServer';
            typed.type = 'url';
            // Prefilled with the administrator's suggestion when there is one, and
            // left empty when there is not. Empty is an ordinary state here rather
            // than a fault: a server whose members are spread across MovieBuffs has
            // nothing useful to suggest, and a placeholder says more than a guess.
            typed.value = state.server_url || '';
            typed.placeholder = 'https://moviebuff.social';
            box.appendChild(label);
            box.appendChild(typed);
            return { field: box, value: function () { return typed.value.trim(); } };
        }
        if (!offered.length) {
            // Nothing to type and nothing to pick. The member can do nothing about
            // it, so the sentence names who can rather than sounding like a fault
            // of theirs.
            var stuck = el('div', 'fieldDescription');
            stuck.style.marginBottom = '.75em';
            stuck.textContent = 'Whoever administers this server has not said which MovieBuff '
                + 'it may report to, and has not left that open. Ask them.';
            return { field: stuck, value: function () { return ''; } };
        }
        if (offered.length > 1) {
            var picking = el('div', 'selectContainer');
            var select = el('select', 'emby-select');
            select.setAttribute('is', 'emby-select');
            offered.forEach(function (one) {
                var choice = el('option', null, one);
                choice.value = one;
                select.appendChild(choice);
            });
            picking.appendChild(select);
            return { field: picking, value: function () { return select.value; } };
        }
        var only = offered[0] || state.server_url || '';
        var said = el('div', 'fieldDescription');
        said.style.marginBottom = '.75em';
        said.appendChild(document.createTextNode('This server reports to ' + only
            + '. Your code has to come from that one.'));
        return { field: said, value: function () { return only; } };
    }

    function bound(state) {
        var block = section(
            'Connected',
            'This server reports to ' + (state.account || 'your account')
            + ' on ' + (state.bound_to || state.server_url) + '.');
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

    /** One switch, which saves itself and puts itself back if the server refuses. */
    function toggle(field, text, on, kept) {
        var label = el('label', 'emby-checkbox-label');
        label.style.display = 'block';
        var box = el('input');
        box.setAttribute('is', 'emby-checkbox');
        box.type = 'checkbox';
        box.checked = on;
        label.appendChild(box);
        label.appendChild(el('span', null, text));

        box.addEventListener('change', function () {
            box.disabled = true;
            var asked = {};
            asked[field] = box.checked;
            api('live', 'POST', asked)
                .then(function (fresh) {
                    box.disabled = false;
                    box.checked = fresh[field];
                    if (kept) { kept(fresh); }
                })
                .catch(function () { box.disabled = false; box.checked = !box.checked; });
        });
        return { label: label, box: box };
    }

    function live(state) {
        var block = section(
            'As you watch',
            'What happens here is sent to MovieBuff at the moment it happens. These say what '
            + 'leaves this media server at all — MovieBuff has its own switches for what it '
            + 'then records, and they are a different question.');

        var kinds = el('div');
        kinds.style.margin = '.75em 0 0 1.5em';

        function drawKinds(fresh) {
            kinds.textContent = '';
            [
                ['send_plays', 'What I play to the end'],
                ['send_marks', 'What I mark watched or unwatched by hand'],
                ['send_ratings', 'The ratings I give here'],
                ['send_favourites', 'What I star here']
            ].forEach(function (one) {
                kinds.appendChild(toggle(one[0], one[1], fresh[one[0]]).label);
            });
            kinds.style.display = fresh.live ? '' : 'none';
        }

        // The master switch hides the four rather than disabling them, because a
        // greyed-out row still reads as a setting that applies. Nothing is sent at
        // all when it is off, so there is nothing for them to say.
        var master = toggle('enabled', 'Report what I watch here', state.live, drawKinds);
        block.appendChild(master.label);
        block.appendChild(kinds);
        drawKinds(state);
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
            // Where a history goes is where the account is, which is not always the
            // MovieBuff this media server suggests: an administrator's address is a
            // default for binding, and a member bound elsewhere was being handed a
            // stranger's import page while the sentence above named their own.
            var where = (state.bound_to || state.server_url || '').replace(/\/$/, '');
            if (!where) { return; }
            // Settings, on the import tab. There is no page under /imports/ — the
            // only address there takes the upload itself, by POST, and opening it
            // in a browser is a 404 wearing the right domain name.
            window.open(where + '/settings/?tab=import', '_blank', 'noopener');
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

    // --- Opening what MovieBuff sent somebody here for ----------------------
    //
    // A member reading a film's page on MovieBuff is offered a link to their own
    // server, and this is the half that answers it. MovieBuff cannot: it holds no
    // identifier belonging to this server, it is never told what is in this
    // library, and on a home network it could not ask even if it wanted to. What
    // the link carries is what a catalogue knows — the numbers a film or a show
    // is filed under — and the looking-up happens here, in a session the member
    // is already signed into, at the moment they click.
    //
    // The parameters ride in the query rather than in the hash, and that is not a
    // detail: the hash belongs to the web client's own router, which rewrites it
    // as it starts up and would throw them away before anything read them. A
    // query string is nobody's and survives.

    var OPEN = 'moviebuff_open';

    // How long to wait for somebody to be signed in. A link followed from
    // another site lands on the login page as often as not, and the parameters
    // survive that — signing in changes the hash and leaves the query alone — so
    // what this covers is a member typing a password, or walking away. Generous,
    // because the cost of waiting is nothing and the cost of giving up early is
    // a click that silently did nothing.
    var WAIT = 120 * 1000;
    var TICK = 250;

    /** What this visit was sent here to open, or null for an ordinary one. */
    function errand() {
        var asked;
        try {
            asked = new URLSearchParams(window.location.search);
        } catch (e) {
            return null;
        }
        var kind = asked.get(OPEN);
        if (!kind) { return null; }
        return {
            kind: kind,
            ids: { tmdb: asked.get('tmdb'), imdb: asked.get('imdb'), tvdb: asked.get('tvdb') },
            season: asked.get('season'),
            episode: asked.get('episode'),
            title: asked.get('title') || ''
        };
    }

    /**
     * Take the parameters back out of the address, before anything is done with them.
     *
     * Early on purpose. What follows may wait two minutes for somebody to sign
     * in, and a reload during that wait should be an ordinary visit to a media
     * server rather than a second attempt at the same errand.
     */
    function forget() {
        try {
            window.history.replaceState({}, '', window.location.pathname + window.location.hash);
        } catch (e) { /* an address bar that cannot be tidied is not worth stopping for */ }
    }

    /**
     * Read one document from this server, as the member reading the page.
     *
     * Built on the same two methods the panel above uses — an ajax call and a
     * URL builder — rather than on the web client's higher-level helpers for
     * items and episodes. This script has to keep working inside whatever web
     * client ships with the server it was installed on, and the narrower the
     * surface it leans on, the fewer ways a client release can take it away.
     */
    function read(path, params) {
        return window.ApiClient.ajax({
            type: 'GET',
            url: window.ApiClient.getUrl(path, params),
            dataType: 'json'
        });
    }

    function signedIn() {
        try {
            return (window.ApiClient && window.ApiClient.getCurrentUserId()) || '';
        } catch (e) {
            return '';
        }
    }

    function whenSignedIn(then, since) {
        if (signedIn()) { then(); return; }
        if (Date.now() - since > WAIT) { return; }
        setTimeout(function () { whenSignedIn(then, since); }, TICK);
    }

    /**
     * Find what this library holds under any of the numbers the link carried.
     *
     * One number at a time rather than all three in one question, because which
     * of them this library was built from is not something the other side can
     * know: a library scraped from TheTVDB carries no TMDB id at all. Three small
     * questions asked once, on a click, is a price worth paying to be right.
     */
    function byProvider(types, ids) {
        var names = ['tmdb', 'imdb', 'tvdb'].filter(function (name) { return ids[name]; });
        var found = Promise.resolve(null);
        names.forEach(function (name) {
            found = found.then(function (already) {
                if (already) { return already; }
                return read('Items', {
                    userId: signedIn(),
                    Recursive: true,
                    IncludeItemTypes: types,
                    AnyProviderIdEquals: name + '.' + ids[name],
                    Limit: 1
                }).then(function (answer) {
                    return (answer && answer.Items && answer.Items[0]) || null;
                }).catch(function () { return null; });
            });
        });
        return found;
    }

    /** The one child of a series with this number, or null. */
    function numbered(answer, number) {
        var items = (answer && answer.Items) || [];
        var wanted = Number(number);
        for (var i = 0; i < items.length; i++) {
            if (items[i].IndexNumber === wanted) { return items[i]; }
        }
        return null;
    }

    /**
     * Walk down from a series to the season or episode that was asked for.
     *
     * By number, never by an id of the season's or the episode's own. TMDB gives
     * a season nothing that can be dereferenced, and a media server files an
     * episode under whichever provider its library was built from — while both
     * sides already agree on what the fifth episode of the second season is.
     */
    function beneath(series, asked) {
        var who = signedIn();
        if (asked.kind === 'season') {
            return read('Shows/' + series.Id + '/Seasons', { userId: who })
                .then(function (answer) { return numbered(answer, asked.season); });
        }
        return read('Shows/' + series.Id + '/Episodes', {
            userId: who,
            season: Number(asked.season)
        }).then(function (answer) { return numbered(answer, asked.episode); });
    }

    function show(item) {
        var page = window.Emby && window.Emby.Page;
        if (page && typeof page.showItem === 'function') {
            page.showItem(item);
            return;
        }
        // The route the web client uses for a title. Kept as a fallback rather
        // than as the road, because a hash is the client's own business and this
        // is the piece most likely to be renamed under us one day.
        window.location.hash = '#/details?id=' + encodeURIComponent(item.Id)
            + '&serverId=' + encodeURIComponent(item.ServerId || '');
    }

    /**
     * Say what could not be found, where the member is already looking.
     *
     * Rather than sending them somewhere. A link that quietly lands on the home
     * screen reads as a broken link; one that says the film is not here has
     * answered the question they clicked to ask.
     */
    function say(said) {
        var note = el('div', '', said);
        note.setAttribute('role', 'status');
        note.style.cssText = 'position:fixed;left:50%;bottom:2em;transform:translateX(-50%);'
            + 'max-width:min(30em,90vw);padding:.75em 1.25em;border-radius:.4em;z-index:10000;'
            + 'background:rgba(0,0,0,.85);color:#fff;text-align:center;';
        document.body.appendChild(note);
        setTimeout(function () {
            if (note.parentNode) { note.parentNode.removeChild(note); }
        }, 8000);
    }

    function missing(asked) {
        var named = asked.title || 'That';
        if (asked.kind === 'episode') {
            return named + ' S' + asked.season + 'E' + asked.episode + ' is not in this library.';
        }
        if (asked.kind === 'season') {
            return named + ', season ' + asked.season + ', is not in this library.';
        }
        return named + ' is not in this library.';
    }

    function reach(asked) {
        var types = asked.kind === 'movie' ? 'Movie' : 'Series';
        byProvider(types, asked.ids).then(function (found) {
            if (!found) { return null; }
            if (asked.kind === 'season' || asked.kind === 'episode') {
                return beneath(found, asked);
            }
            return found;
        }).then(function (item) {
            if (item) { show(item); } else { say(missing(asked)); }
        }).catch(function () {
            say(missing(asked));
        });
    }

    function run() {
        var asked = errand();
        if (!asked) { return; }
        forget();
        whenSignedIn(function () { reach(asked); }, Date.now());
    }

    new MutationObserver(place).observe(document.body, { childList: true, subtree: true });
    place();
    run();
})();
