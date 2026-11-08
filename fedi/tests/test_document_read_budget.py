"""A document one peer's note names is read within what its host can be asked."""

import socket
import time
from email.utils import formatdate
from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import TestCase

from fedi.services.host_budget import (
    HOLD_ASKED_MAX,
    HOLD_SECONDS,
    HOST_BUDGET,
    NAMED_BUDGET,
    NAMED_TOKENS,
    authority_of,
)
from fedi.tests.fakes import resolving_publicly, streamed_answer
from fedi.utils import PeerUnavailable, fetch_ap_object

HOST = "peer.example"
URL = f"https://{HOST}/movie/1"
ELSEWHERE = "https://elsewhere.example/movie/1"


def answering(status=200, **headers):
    answer = streamed_answer(b"{}")
    answer.status_code = status
    answer.headers.update(headers)
    return answer


def later(seconds):
    """The clock ``seconds`` from now, which is what the cache's expiry reads."""
    return patch("time.time", return_value=time.time() + seconds)


class DocumentReadBudgetTests(TestCase):
    def setUp(self):
        cache.clear()
        resolved = resolving_publicly()
        resolved.start()
        self.addCleanup(resolved.stop)

    def read(self, url=URL, answer=None, trouble=None, named_from=None):
        """Read ``url`` with an answer ready, and return it with how many dials it took.

        Named by its own site's words unless ``named_from`` says otherwise.
        """
        with patch(
            "fedi.utils.dialling.get",
            return_value=answering() if answer is None else answer,
            side_effect=trouble,
        ) as dial:
            try:
                document = fetch_ap_object(
                    url,
                    raise_unavailable=True,
                    named_from=url if named_from is None else named_from,
                )
                return document, dial.call_count
            except PeerUnavailable as exc:
                return exc, dial.call_count

    def slow_answers(self, seconds, answer=None):
        """Read with the answer taking ``seconds`` by the clock the read is timed on."""
        clock = {"now": 1000.0}

        def answered(*_args, **_kwargs):
            clock["now"] += seconds
            return answering() if answer is None else answer

        with (
            patch("fedi.utils.time", wraps=time) as timed,
            patch("fedi.utils.dialling.get", side_effect=answered),
        ):
            timed.monotonic.side_effect = lambda: clock["now"]
            try:
                fetch_ap_object(URL, raise_unavailable=True, named_from=URL)
            except PeerUnavailable:
                pass

    def test_each_read_spends_its_hosts_budget(self):
        self.read()
        self.read()

        self.assertAlmostEqual(HOST_BUDGET.consume(HOST)[2], HOST_BUDGET.capacity - 3, delta=0.5)

    def test_a_slow_answer_costs_the_host_its_time(self):
        self.slow_answers(20)

        self.assertLess(HOST_BUDGET.consume(HOST)[2], HOST_BUDGET.capacity - 19)

    def test_a_slow_failure_costs_the_host_its_time_as_well(self):
        self.slow_answers(20, answer=answering(503))

        self.assertLess(HOST_BUDGET.consume(HOST)[2], HOST_BUDGET.capacity - 19)

    def test_after_a_few_slow_answers_the_host_is_asked_nothing(self):
        for _ in range(2):
            self.slow_answers(26)

        refused, dials = self.read()

        self.assertTrue(refused.asked_nothing)
        self.assertEqual(dials, 0)

    def test_a_read_goes_to_its_own_hosts_budget_and_no_other(self):
        self.read(ELSEWHERE)

        self.assertEqual(HOST_BUDGET.consume(HOST)[2], HOST_BUDGET.capacity - 1)
        self.assertAlmostEqual(
            HOST_BUDGET.consume("elsewhere.example")[2], HOST_BUDGET.capacity - 2, delta=0.5
        )

    def test_a_document_another_site_names_spends_nothing_of_its_sites_own(self):
        self.read(named_from=ELSEWHERE)

        self.assertEqual(HOST_BUDGET.consume(HOST)[2], HOST_BUDGET.capacity - 1)
        self.assertAlmostEqual(NAMED_BUDGET.consume(HOST)[2], NAMED_TOKENS - 2, delta=0.5)

    def test_a_document_named_by_nobody_anyone_can_say_is_named_from_elsewhere(self):
        self.read(named_from="")

        self.assertEqual(HOST_BUDGET.consume(HOST)[2], HOST_BUDGET.capacity - 1)

    def test_a_name_below_the_site_is_the_site_naming_itself(self):
        self.read(f"https://catalogue.{HOST}/movie/1", named_from=f"https://social.{HOST}/notes/1")

        self.assertAlmostEqual(HOST_BUDGET.consume(HOST)[2], HOST_BUDGET.capacity - 2, delta=0.5)

    def test_whoever_names_a_site_it_is_asked_only_so_much(self):
        dials = 0
        for n in range(NAMED_TOKENS + 5):
            _document, dialled = self.read(
                f"https://a{n}.{HOST}/movie", named_from=f"https://sender{n}.example/notes/1"
            )
            dials += dialled

        self.assertEqual(dials, NAMED_TOKENS)
        self.assertEqual(HOST_BUDGET.consume(HOST)[2], HOST_BUDGET.capacity - 1)

    def test_a_slow_answer_to_someone_elses_naming_costs_that_bucket_its_time(self):
        clock = {"now": 1000.0}

        def answered(*_args, **_kwargs):
            clock["now"] += 20
            return answering()

        with (
            patch("fedi.utils.time", wraps=time) as timed,
            patch("fedi.utils.dialling.get", side_effect=answered),
        ):
            timed.monotonic.side_effect = lambda: clock["now"]
            fetch_ap_object(URL, raise_unavailable=True, named_from=ELSEWHERE)

        self.assertLess(NAMED_BUDGET.consume(HOST)[2], 1)
        self.assertEqual(HOST_BUDGET.consume(HOST)[2], HOST_BUDGET.capacity - 1)

    def test_a_failure_of_what_another_site_named_holds_only_what_others_name(self):
        for failure in (
            {"answer": answering(503)},
            {"trouble": requests.ConnectionError("no")},
        ):
            with self.subTest(failure=failure):
                cache.clear()

                failed, _dials = self.read(named_from=ELSEWHERE, **failure)

                self.assertIsInstance(failed, PeerUnavailable)
                self.assertFalse(HOST_BUDGET.is_held(authority_of(URL)))
                self.assertEqual(self.read(), ({}, 1))
                self.assertEqual(self.read(named_from=ELSEWHERE)[1], 0)

    def test_a_resolver_failing_on_what_another_site_named_holds_only_what_others_name(self):
        unknown = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        with patch("fedi.utils.socket.getaddrinfo", side_effect=unknown):
            failed, _dials = self.read(named_from=ELSEWHERE)

        self.assertIsInstance(failed, PeerUnavailable)
        self.assertFalse(HOST_BUDGET.is_held(authority_of(URL)))
        self.assertEqual(self.read(), ({}, 1))
        self.assertEqual(self.read(named_from=ELSEWHERE)[1], 0)

    def test_an_address_its_own_site_says_is_down_is_not_asked_for_anyone_else(self):
        self.read(answer=answering(503))

        self.assertEqual(self.read(named_from=ELSEWHERE)[1], 0)

    def test_what_someone_else_names_past_its_bucket_is_not_dialled(self):
        while NAMED_BUDGET.consume(HOST)[0]:
            pass

        refused, dials = self.read(named_from=ELSEWHERE)

        self.assertTrue(refused.asked_nothing)
        self.assertEqual(dials, 0)
        self.assertEqual(self.read(), ({}, 1))

    def test_past_the_budget_nothing_is_dialled(self):
        while HOST_BUDGET.consume(HOST)[0]:
            pass

        refused, dials = self.read()

        self.assertIsInstance(refused, PeerUnavailable)
        self.assertTrue(refused.asked_nothing)
        self.assertEqual(dials, 0)

    def test_a_refusal_does_not_put_the_host_off_any_longer(self):
        while HOST_BUDGET.consume(HOST)[0]:
            pass

        self.read()

        self.assertFalse(HOST_BUDGET.is_held(authority_of(URL)))

    def test_a_host_that_could_not_answer_is_left_alone_for_a_while(self):
        for failure in (
            {"answer": answering(503)},
            {"trouble": requests.Timeout("slow")},
            {"trouble": requests.ConnectionError("no")},
        ):
            with self.subTest(failure=failure):
                cache.clear()

                first, first_dials = self.read(**failure)
                second, second_dials = self.read()

                self.assertFalse(first.asked_nothing)
                self.assertEqual(first_dials, 1)
                self.assertTrue(second.asked_nothing)
                self.assertEqual(second_dials, 0)

    def test_a_gateway_saying_the_server_is_behind_it_holds_it(self):
        for status in (502, 504, 522):
            with self.subTest(status=status):
                cache.clear()

                self.read(answer=answering(status))

                self.assertEqual(self.read()[1], 0)

    def test_a_failure_at_one_path_keeps_the_question_open_and_holds_nothing(self):
        for status in (408, 425, 500, 501):
            with self.subTest(status=status):
                cache.clear()

                failed, _dials = self.read(answer=answering(status))

                self.assertIsInstance(failed, PeerUnavailable)
                self.assertEqual(self.read()[1], 1)

    def test_a_dead_port_or_name_leaves_the_address_itself_asked(self):
        for dead in (f"https://{HOST}:81/x", f"https://status.{HOST}/x"):
            with self.subTest(dead=dead):
                cache.clear()

                failed, _dials = self.read(dead, trouble=requests.ConnectionError("no"))

                self.assertIsInstance(failed, PeerUnavailable)
                self.assertEqual(self.read(), ({}, 1))
                self.assertEqual(self.read(dead)[1], 0)

    def test_what_one_customer_asks_of_a_shared_suffix_holds_no_other(self):
        self.read(
            "https://alice.shared.example/x",
            answer=answering(429, **{"Retry-After": "1800"}),
        )

        self.assertEqual(self.read("https://bob.shared.example/x")[1], 1)
        with later(HOLD_SECONDS + 1):
            self.assertEqual(self.read("https://alice.shared.example/x")[1], 0)

    def test_it_is_asked_again_once_the_while_is_over(self):
        self.read(answer=answering(503))

        with later(HOLD_SECONDS + 1):
            self.assertEqual(self.read(), ({}, 1))

    def test_a_429_is_taken_at_its_word(self):
        self.read(answer=answering(429, **{"Retry-After": "600"}))

        with later(HOLD_SECONDS + 1):
            self.assertEqual(self.read()[1], 0)
        with later(601):
            self.assertEqual(self.read()[1], 1)

    def test_a_429_may_name_a_date(self):
        self.read(
            answer=answering(429, **{"Retry-After": formatdate(time.time() + 600, usegmt=True)})
        )

        with later(HOLD_SECONDS + 1):
            self.assertEqual(self.read()[1], 0)
        with later(601):
            self.assertEqual(self.read()[1], 1)

    def test_what_a_host_asks_for_has_a_ceiling(self):
        self.read(answer=answering(429, **{"Retry-After": "86400"}))

        with later(HOLD_ASKED_MAX + 1):
            self.assertEqual(self.read()[1], 1)

    def test_a_retry_after_that_says_nothing_leaves_the_usual_while(self):
        for said in ("soon", "-5", ""):
            with self.subTest(said=said):
                cache.clear()
                self.read(answer=answering(429, **{"Retry-After": said}))

                with later(HOLD_SECONDS - 5):
                    self.assertEqual(self.read()[1], 0)
                with later(HOLD_SECONDS + 1):
                    self.assertEqual(self.read()[1], 1)

    def test_an_answer_about_the_document_holds_nothing_off(self):
        for answer in (answering(404), answering(410), answering(200)):
            self.read(answer=answer)
            self.assertFalse(HOST_BUDGET.is_held(authority_of(URL)))

    def test_another_host_is_asked_all_the_same(self):
        self.read(answer=answering(503))

        self.assertEqual(self.read(ELSEWHERE)[1], 1)

    def test_a_read_nobody_keeps_open_spends_nothing_and_holds_nothing(self):
        with patch("fedi.utils.dialling.get", return_value=answering(503)):
            self.assertIsNone(fetch_ap_object(URL))

        self.assertFalse(HOST_BUDGET.is_held(authority_of(URL)))
        self.assertEqual(HOST_BUDGET.consume(HOST)[2], HOST_BUDGET.capacity - 1)

    def test_an_address_with_no_host_is_no_failure(self):
        self.assertIsNone(fetch_ap_object("https://[", raise_unavailable=True))
