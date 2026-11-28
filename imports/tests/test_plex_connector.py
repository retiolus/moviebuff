"""Talking to plex.tv and to a member's Plex server, with Plex itself faked.

Every address is let through: the guard is pinned in ``connections.tests.test_address``.
"""

import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import requests
from django.test import SimpleTestCase

from connectors import media_server, plex_connector
from connectors.media_server import Refusal, UnreachableServer
from connectors.plex_connector import (
    PlexAccount,
    PlexServer,
    SignInLapsed,
    auth_url,
    read_server,
)


class _Raw:
    def __init__(self, body):
        self._body = body

    def stream(self, size, decode_content=False):
        yield self._body


class _Response:
    def __init__(self, body=None, *, status=200):
        self.status_code = status
        self.headers = {}
        self.raw = _Raw(json.dumps(body).encode() if body is not None else b"")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class Plex:
    """Answer each call by its host and path; anything unanswered is unreachable."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.bounds = []

    def __call__(self, method, url, **kwargs):
        parsed = urlparse(url)
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        self.calls.append((method, parsed.netloc, parsed.path, query, kwargs["headers"]))
        self.bounds.append(kwargs.get("within"))
        answer = self.routes.get((method, parsed.netloc, parsed.path))
        if answer is None:
            raise requests.ConnectionError(f"nothing at {parsed.netloc}{parsed.path}")
        if callable(answer):
            # Paging travels in headers, as Plex's own clients send it.
            answer = answer({**query, **kwargs["headers"]})
        return answer if isinstance(answer, _Response) else _Response(answer)

    def paths(self):
        return [(netloc, path) for _method, netloc, path, _query, _headers in self.calls]


def faking(routes):
    plex = Plex(routes)
    guard = patch.object(
        plex_connector,
        "checked_base_url",
        side_effect=lambda url: (url.rstrip("/"), ["93.184.216.34"]),
    )
    dial = patch.object(media_server.dialling, "request", side_effect=plex)
    return plex, guard, dial


def container(*items, directories=None):
    found = {"size": len(items), "Metadata": list(items)}
    if directories is not None:
        found = {"Directory": directories}
    return {"MediaContainer": found}


SERVER = "https://1-2-3-4.abc.plex.direct:32400"
RELAY = "https://5-6-7-8.abc.plex.direct:8443"


class AccountTests(SimpleTestCase):
    def test_a_pin_is_opened_strong_and_says_who_asks(self):
        # Plex answers a PIN it made with 201 Created, as plex.tv did when asked.
        plex, guard, dial = faking(
            {
                ("POST", "plex.tv", "/api/v2/pins"): _Response(
                    {"id": 4242, "code": "abcdef", "expiresIn": 1800, "authToken": None},
                    status=201,
                )
            }
        )
        with guard, dial:
            pin = PlexAccount("client-1", device="moviebuff.example").open_pin()

        self.assertEqual(pin, ("4242", "abcdef"))
        _method, _host, _path, query, headers = plex.calls[0]
        self.assertEqual(query, {"strong": "true"})
        self.assertEqual(headers["X-Plex-Client-Identifier"], "client-1")
        self.assertEqual(headers["X-Plex-Device-Name"], "moviebuff.example")
        self.assertNotIn("X-Plex-Token", headers)

    def test_a_pin_carries_its_token_once_approved(self):
        for answer, expected in (({"authToken": None}, ""), ({"authToken": "tok"}, "tok")):
            with self.subTest(answer=answer):
                _plex, guard, dial = faking({("GET", "plex.tv", "/api/v2/pins/4242"): answer})
                with guard, dial:
                    self.assertEqual(PlexAccount("client-1").pin_token("4242"), expected)

    def test_a_pin_plex_forgot_is_a_lapsed_sign_in(self):
        _plex, guard, dial = faking(
            {("GET", "plex.tv", "/api/v2/pins/4242"): _Response({}, status=404)}
        )
        with guard, dial, self.assertRaises(SignInLapsed):
            PlexAccount("client-1").pin_token("4242")

    def test_a_pin_that_is_not_a_number_is_never_sent(self):
        plex, guard, dial = faking({})
        with guard, dial, self.assertRaises(SignInLapsed):
            PlexAccount("client-1").pin_token("../users/signout")
        self.assertEqual(plex.calls, [])

    def test_servers_keep_only_what_reaches_them_from_here_relay_last(self):
        resources = [
            {"provides": "player", "clientIdentifier": "phone", "name": "Phone"},
            {
                "provides": "server",
                "clientIdentifier": "srv1",
                "name": "Living room",
                "owned": True,
                "accessToken": "server-token",
                "connections": [
                    {"uri": RELAY, "relay": True, "local": False},
                    {"uri": "https://192-168-1-2.abc.plex.direct:32400", "local": True},
                    {"uri": "http://1.2.3.4:32400", "local": False},
                    {"uri": SERVER, "local": False, "relay": False},
                ],
            },
        ]
        _plex, guard, dial = faking({("GET", "clients.plex.tv", "/api/v2/resources"): resources})
        with guard, dial:
            (server,) = PlexAccount("client-1", "tok").servers()

        self.assertEqual(server["id"], "srv1")
        self.assertEqual(server["token"], "server-token")
        self.assertTrue(server["owned"])
        self.assertEqual(server["addresses"], [SERVER, RELAY])

    def test_the_watchlist_is_read_a_page_at_a_time(self):
        def page(query):
            start = int(query["X-Plex-Container-Start"])
            size = int(query["X-Plex-Container-Size"])
            items = [{"type": "movie", "title": f"Film {n}", "summary": "long"} for n in range(5)]
            return container(*items[start : start + size])

        _plex, guard, dial = faking(
            {("GET", "discover.provider.plex.tv", "/library/sections/watchlist/all"): page}
        )
        with guard, dial, patch.object(plex_connector, "PAGE_SIZE", 2):
            found = PlexAccount("client-1", "tok").watchlist()

        self.assertEqual([item["title"] for item in found], [f"Film {n}" for n in range(5)])
        self.assertNotIn("summary", found[0])

    def test_the_watchlist_is_paged_the_way_plexs_own_clients_page_it(self):
        # discover.provider.plex.tv answered 400 to a page of 200 asked for in
        # the address; python-plexapi, which it answers, sends 100 in headers.
        plex, guard, dial = faking(
            {
                ("GET", "discover.provider.plex.tv", "/library/sections/watchlist/all"): (
                    lambda asked: container()
                )
            }
        )
        with guard, dial:
            PlexAccount("client-1", "tok").watchlist()

        for _method, _host, _path, query, headers in plex.calls:
            self.assertNotIn("X-Plex-Container-Size", query)
            self.assertLessEqual(int(headers["X-Plex-Container-Size"]), 100)
            self.assertEqual(headers["X-Plex-Container-Start"], "0")

    def test_a_refusal_from_plex_is_said_to_be_plexs(self):
        _plex, guard, dial = faking(
            {
                ("GET", "discover.provider.plex.tv", "/library/sections/watchlist/all"): (
                    _Response({}, status=400)
                )
            }
        )
        with guard, dial, self.assertRaises(UnreachableServer) as raised:
            PlexAccount("client-1", "tok").watchlist()

        self.assertEqual(raised.exception.reason, Refusal.PLEX_REFUSED)
        self.assertEqual(raised.exception.status, 400)

    def test_ending_takes_this_server_out_of_the_members_devices_and_no_other(self):
        # Ending the token alone leaves "dev.moviebuff.social" listed among the
        # member's devices for good, which plex.tv showed after the first imports.
        devices = [
            {"id": 11, "product": "Plex Web", "clientIdentifier": "browser"},
            {"id": 42, "product": "MovieBuff", "clientIdentifier": "client-1"},
        ]
        plex, guard, dial = faking(
            {
                ("GET", "plex.tv", "/api/v2/devices"): devices,
                ("DELETE", "plex.tv", "/devices/42.xml"): _Response(status=200),
                ("DELETE", "plex.tv", "/api/v2/users/signout"): _Response(status=204),
            }
        )
        with guard, dial, self.assertNoLogs("connectors.plex_connector"):
            PlexAccount("client-1", "tok").sign_out()

        deleted = [path for method, _h, path, _q, _hd in plex.calls if method == "DELETE"]
        self.assertIn("/devices/42.xml", deleted)
        self.assertNotIn("/devices/11.xml", deleted)

    def test_ending_the_token_that_plex_answers_with_nothing_is_quiet(self):
        _plex, guard, dial = faking(
            {
                ("GET", "plex.tv", "/api/v2/devices"): [],
                ("DELETE", "plex.tv", "/api/v2/users/signout"): _Response(status=204),
            }
        )
        with guard, dial, self.assertNoLogs("connectors.plex_connector"):
            PlexAccount("client-1", "tok").sign_out()

    def test_the_sign_in_page_comes_back_to_where_it_was_told(self):
        address = auth_url("client-1", "abcdef", forward_url="https://mb.example/imports/back/")

        fragment = parse_qs(address.split("#?", 1)[1])
        self.assertEqual(fragment["clientID"], ["client-1"])
        self.assertEqual(fragment["code"], ["abcdef"])
        self.assertEqual(fragment["forwardUrl"], ["https://mb.example/imports/back/"])


class ServerTests(SimpleTestCase):
    def library_routes(self, host="1-2-3-4.abc.plex.direct:32400"):
        return {
            ("GET", host, "/library/sections"): container(
                directories=[
                    {"key": "1", "type": "movie"},
                    {"key": "2", "type": "show"},
                    {"key": "3", "type": "artist"},
                ]
            ),
            ("GET", host, "/library/sections/1/all"): container(
                {"ratingKey": "10", "title": "Heat", "viewCount": 2, "Media": [{"big": 1}]}
            ),
            ("GET", host, "/library/sections/2/all"): lambda query: (
                container({"ratingKey": "20", "title": "The Wire", "type": "show"})
                if query["type"] == "2"
                else container({"ratingKey": "21", "parentIndex": 1, "index": 1})
            ),
            ("GET", host, "/status/sessions/history/all"): container(
                {"historyKey": "/status/sessions/history/7", "ratingKey": "10"}
            ),
        }

    def test_a_library_is_its_films_series_and_episodes_played(self):
        plex, guard, dial = faking(self.library_routes())
        with guard, dial:
            library = PlexServer(SERVER, "server-token", "client-1").library()

        self.assertEqual([item["title"] for item in library["movies"]], ["Heat"])
        self.assertNotIn("Media", library["movies"][0])
        self.assertEqual(len(library["shows"]), 1)
        self.assertEqual(len(library["episodes"]), 1)
        asked = [query for _m, _h, path, query, _ in plex.calls if path.endswith("/2/all")]
        self.assertEqual(asked[1]["unwatched"], "0")
        self.assertEqual(asked[0]["includeGuids"], "1")

    def test_every_call_is_bounded_as_a_whole_by_what_is_left_of_the_deadline(self):
        # A read timeout bounds one read off the socket: a server sending a byte
        # just before each one runs out is otherwise waited on for days.
        plex, guard, dial = faking(self.library_routes())
        with guard, dial:
            PlexServer(SERVER, "t", "c").library()

        self.assertTrue(all(0 < bound <= plex_connector.SERVER_SECONDS for bound in plex.bounds))

    def test_the_cap_counts_what_the_server_sent(self):
        endless = container(*([None] * 3))
        plex, guard, dial = faking(
            {
                ("GET", "1-2-3-4.abc.plex.direct:32400", "/library/sections"): container(
                    directories=[{"key": "1", "type": "movie"}]
                ),
                ("GET", "1-2-3-4.abc.plex.direct:32400", "/library/sections/1/all"): endless,
            }
        )
        with guard, dial, patch.object(plex_connector, "PAGE_SIZE", 3):
            reader = PlexServer(SERVER, "t", "c")
            reader.room = 9
            self.assertEqual(reader.library()["movies"], [])
        self.assertEqual(len(plex.calls), 4)

    def test_the_relay_is_tried_when_the_public_address_does_not_answer(self):
        routes = self.library_routes(host="5-6-7-8.abc.plex.direct:8443")
        plex, guard, dial = faking(routes)
        server = {"addresses": [SERVER, RELAY], "token": "t", "owned": False}
        with guard, dial:
            read = read_server(server, "client-1", history=True)

        self.assertEqual(len(read["movies"]), 1)
        self.assertIsNone(read["history"])
        self.assertNotIn(
            ("5-6-7-8.abc.plex.direct:8443", "/status/sessions/history/all"), plex.paths()
        )

    def test_an_owner_reads_their_history_too(self):
        _plex, guard, dial = faking(self.library_routes())
        with guard, dial:
            read = read_server(
                {"addresses": [SERVER], "token": "t", "owned": True}, "c", history=True
            )

        self.assertEqual(read["history"][0]["historyKey"], "/status/sessions/history/7")

    def test_a_history_refused_leaves_the_library_standing(self):
        routes = self.library_routes()
        routes[("GET", "1-2-3-4.abc.plex.direct:32400", "/status/sessions/history/all")] = (
            _Response({}, status=403)
        )
        _plex, guard, dial = faking(routes)
        with guard, dial:
            read = read_server(
                {"addresses": [SERVER], "token": "t", "owned": True}, "c", history=True
            )

        self.assertIsNone(read["history"])
        self.assertEqual(len(read["movies"]), 1)

    def test_a_refused_token_is_not_tried_at_the_next_address(self):
        plex, guard, dial = faking(
            {("GET", "1-2-3-4.abc.plex.direct:32400", "/library/sections"): _Response(status=401)}
        )
        with guard, dial, self.assertRaises(UnreachableServer) as raised:
            read_server({"addresses": [SERVER, RELAY], "token": "t"}, "c", history=False)
        self.assertEqual(raised.exception.reason, Refusal.NOT_SHARED)
        self.assertEqual(len(plex.calls), 1)

    def test_a_server_with_no_address_from_here_says_what_to_do(self):
        _plex, guard, dial = faking({})
        with guard, dial, self.assertRaises(UnreachableServer) as raised:
            read_server({"addresses": [], "token": "t"}, "c", history=False)

        self.assertEqual(raised.exception.reason, Refusal.NO_REMOTE_ACCESS)


class BudgetTests(SimpleTestCase):
    def test_plex_itself_out_of_reach_is_not_blamed_on_the_members_server(self):
        _plex, guard, dial = faking({})
        with guard, dial, self.assertRaises(UnreachableServer) as raised:
            PlexAccount("client-1").open_pin()

        self.assertEqual(raised.exception.reason, Refusal.PLEX_AWAY)

    def test_a_history_too_slow_leaves_the_library_and_says_so(self):
        routes = ServerTests.library_routes(None)
        del routes[("GET", "1-2-3-4.abc.plex.direct:32400", "/status/sessions/history/all")]
        _plex, guard, dial = faking(routes)
        with guard, dial:
            read = read_server(
                {"addresses": [SERVER], "token": "t", "owned": True}, "c", history=True
            )

        self.assertEqual(len(read["movies"]), 1)
        self.assertIsNone(read["history"])
        self.assertTrue(read["cut_short"])

    def test_the_history_has_room_of_its_own_and_a_cut_library_says_so(self):
        _plex, guard, dial = faking(ServerTests.library_routes(None))
        with guard, dial, patch.object(plex_connector, "ITEM_CAP", 1):
            read = read_server(
                {"addresses": [SERVER], "token": "t", "owned": True}, "c", history=True
            )

        self.assertEqual(len(read["history"]), 1)
        self.assertTrue(read["cut_short"])

    def test_only_the_first_few_addresses_are_tried_against_one_deadline(self):
        plex, guard, dial = faking({})
        addresses = [f"https://{n}.abc.plex.direct:32400" for n in range(50)]
        with guard, dial, self.assertRaises(UnreachableServer):
            read_server({"addresses": addresses, "token": "t"}, "c", history=False)

        self.assertEqual(len(plex.calls), plex_connector.MAX_ADDRESSES)


SHOW = "5e1622a54f2292003e912fcf"
MONONOKE = "5d7768246f4521001ea988b4"


class AccountActivityTests(SimpleTestCase):
    """The member's own history, grades and reviews, as the Plex app reads them."""

    ITEM = {
        "id": "ep2",
        "type": "EPISODE",
        "title": "Last Stop",
        "year": 2022,
        "index": 1,
        "guid": "plex://episode/ep2",
        "parent": {"id": "s2", "title": "Season 2", "index": 2},
        "grandparent": {"id": "show1", "title": "Slow Horses", "year": 2022},
        "art": "dropped",
    }

    def fake(self, nodes_by_list, catalogue=None):
        sent = []

        def community(asked):
            sent.append(asked)
            return _Response({"data": {"user": {"id": "u1"}}})

        routes = {
            ("GET", "plex.tv", "/api/v2/user"): {"uuid": "uuid-1", "authToken": "x"},
            (
                "GET",
                "metadata.provider.plex.tv",
                "/library/metadata/5e1622a54f2292003e912fcf,5d7768246f4521001ea988b4",
            ): container(*(catalogue or [])),
        }
        plex, guard, dial = faking(routes)

        def post(method, url, **kwargs):
            if "community.plex.tv" in url:
                body = kwargs["json"]
                plex.calls.append((method, "community.plex.tv", "/api", {}, kwargs["headers"]))
                plex.bounds.append(kwargs.get("within"))
                sent.append(body)
                for name, pages in nodes_by_list.items():
                    if name in body["query"]:
                        after = body["variables"].get("after")
                        index = int(after) if after else 0
                        nodes = pages[index] if index < len(pages) else []
                        cursor = str(index + 1) if index + 1 < len(pages) else None
                        return _Response(
                            {"data": {"user": {name: {"nodes": nodes, "pageInfo": {
                                "hasNextPage": cursor is not None, "endCursor": cursor}}}}}
                        )  # fmt: skip
                return _Response({"errors": [{"message": "unknown"}]})
            return plex(method, url, **kwargs)

        dial = patch.object(media_server.dialling, "request", side_effect=post)
        return plex, sent, guard, dial

    def test_the_history_is_read_page_by_page_and_kept_small(self):
        pages = [
            [{"id": "h1", "date": "2026-11-11T13:47:10Z", "metadataItem": self.ITEM}],
            [{"id": "h2", "date": "2026-11-11T13:47:04Z", "metadataItem": self.ITEM}],
        ]
        _plex, sent, guard, dial = self.fake({"watchHistory": pages})
        with guard, dial:
            history = PlexAccount("c", "tok").history()

        self.assertEqual([row["id"] for row in history], ["h1", "h2"])
        self.assertEqual(history[0]["item"]["type"], "episode")
        self.assertEqual(history[0]["item"]["grandparent"]["id"], "show1")
        self.assertNotIn("art", history[0]["item"])
        self.assertEqual(sent[0]["variables"]["uuid"], "uuid-1")
        self.assertTrue(all(2 <= body["variables"]["first"] <= 100 for body in sent))

    def test_a_history_stopped_by_its_cap_says_so(self):
        pages = [[{"id": f"h{n}", "date": "2026-11-11T13:47:10Z", "metadataItem": self.ITEM}]
                 for n in range(3)]  # fmt: skip
        for cap, cut in ((3, False), (2, True)):
            with self.subTest(cap=cap):
                _plex, _sent, guard, dial = self.fake({"watchHistory": [list(p) for p in pages]})
                account = PlexAccount("c", "tok")
                with guard, dial:
                    account.history(cap=cap)

                self.assertEqual(account.cut_short, cut)

    def test_a_season_keeps_the_name_of_the_series_it_belongs_to(self):
        # Plex files a season under its series as the parent, with no grandparent.
        season = {"id": "s1", "type": "SEASON", "title": "Season 1", "year": 2022, "index": 1,
                  "parent": {"id": SHOW, "title": "Slow Horses", "index": None, "year": 2022},
                  "grandparent": None}  # fmt: skip
        _plex, _sent, guard, dial = self.fake(
            {
                "watchHistory": [
                    [{"id": "h", "date": "2026-11-11T13:46:52Z", "metadataItem": season}]
                ]
            }
        )
        with guard, dial:
            (row,) = PlexAccount("c", "tok").history()

        self.assertEqual(row["item"]["parent"], {"id": SHOW, "title": "Slow Horses", "index": None,
                                                 "year": 2022})  # fmt: skip

    def test_a_review_keeps_its_grade_words_and_spoiler(self):
        review = {"__typename": "ActivityReview", "id": "r1", "date": "2026-11-11T13:52:12Z",
                  "reviewRating": 10, "hasSpoilers": True, "message": "Testeeeeee",
                  "status": "PUBLISHED", "metadataItem": dict(self.ITEM, type="MOVIE")}  # fmt: skip
        _plex, _sent, guard, dial = self.fake({"reviews": [[review]]})
        with guard, dial:
            (kept,) = PlexAccount("c", "tok").reviews()

        self.assertEqual(
            (kept["rating"], kept["message"], kept["spoiler"]), (10, "Testeeeeee", True)
        )

    def test_an_answer_with_errors_is_a_refusal_said_plainly(self):
        _plex, _sent, guard, dial = self.fake({})
        with guard, dial, self.assertRaises(UnreachableServer) as raised:
            PlexAccount("c", "tok").ratings()

        self.assertEqual(raised.exception.reason, Refusal.PLEX_UNREADABLE)

    def test_a_catalogue_batch_refused_keeps_what_the_others_named(self):
        show = {"ratingKey": SHOW, "Guid": [{"id": "tmdb://95480"}]}
        _plex, guard, dial = faking(
            {("GET", "metadata.provider.plex.tv", f"/library/metadata/{SHOW}"): container(show)}
        )
        with guard, dial, patch.object(plex_connector, "CATALOGUE_BATCH", 1):
            found, missing = PlexAccount("c", "tok").catalogue([SHOW, MONONOKE])

        self.assertEqual(found, {SHOW: [{"id": "tmdb://95480"}]})
        self.assertEqual(missing.reason, Refusal.PLEX_AWAY)

    def test_the_catalogue_names_many_titles_in_one_call(self):
        catalogue = [
            {"ratingKey": SHOW, "Guid": [{"id": "tmdb://95480"}], "summary": "long"},
            {"ratingKey": MONONOKE, "Guid": [{"id": "tmdb://128"}]},
        ]
        plex, _sent, guard, dial = self.fake({}, catalogue)
        with guard, dial:
            found, missing = PlexAccount("c", "tok").catalogue([SHOW, MONONOKE, SHOW, "../x"])

        self.assertEqual(found, {SHOW: [{"id": "tmdb://95480"}], MONONOKE: [{"id": "tmdb://128"}]})
        self.assertIsNone(missing)
        self.assertEqual(len([c for c in plex.calls if "metadata" in c[1]]), 1)
