"""A host's budget reads the clock, and a clock that restarted owes it nothing."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

from fedi.services.host_budget import (
    HOST_BUDGET,
    NAMED_BUDGET,
    HostBudget,
    authority_of,
    budget_for,
)

HOST = "peer.example"
BEFORE_THE_REBOOT = 31_536_000.0
AFTER_THE_REBOOT = 60.0


def at(moment: float):
    return patch("fedi.services.host_budget.time.monotonic", return_value=moment)


class ASiteHasOneBudgetTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.budget = HostBudget(1, 300)

    def test_minting_a_name_below_a_site_mints_no_budget(self):
        self.assertTrue(self.budget.consume("a.hers.example")[0])

        self.assertFalse(self.budget.consume("b.hers.example")[0])
        self.assertFalse(self.budget.has_room("hers.example"))

    def test_another_site_has_its_own(self):
        self.budget.consume("a.hers.example")

        self.assertTrue(self.budget.consume("a.his.example")[0])

    def test_a_hold_is_on_the_authority_that_failed_and_no_other(self):
        self.budget.hold(authority_of("https://a.hers.example:81/x"))

        self.assertTrue(self.budget.is_held(authority_of("https://A.Hers.Example.:81/y")))
        self.assertFalse(self.budget.is_held(authority_of("https://a.hers.example/x")))
        self.assertFalse(self.budget.is_held(authority_of("https://b.hers.example:81/x")))
        self.assertFalse(self.budget.is_held(authority_of("https://hers.example/x")))

    def test_an_address_says_its_effective_port(self):
        self.assertEqual(authority_of("https://hers.example/x"), "hers.example:443")
        self.assertEqual(authority_of("https://hers.example:443/x"), "hers.example:443")
        self.assertEqual(authority_of("https://hers.example:0/x"), "hers.example:0")

    def test_an_address_naming_no_authority_says_so(self):
        for address in ("https://[", "https://hers.example:port/", "nothing"):
            self.assertEqual(authority_of(address), "")


class WhatAReadDrawsOnTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_a_site_s_own_words_draw_on_its_own_budget(self):
        for named_from in ("https://hers.example/notes/1", "https://social.hers.example/notes/1"):
            with self.subTest(named_from=named_from):
                self.assertIs(budget_for("https://hers.example/m/1", named_from), HOST_BUDGET)

    def test_anyone_else_s_or_nobody_s_draw_on_the_bucket_for_naming(self):
        for named_from in ("https://his.example/notes/1", "", "https://[", None, 7):
            with self.subTest(named_from=named_from):
                self.assertIs(budget_for("https://hers.example/m/1", named_from), NAMED_BUDGET)

    def test_an_address_naming_no_host_is_nobody_s_own(self):
        self.assertIs(budget_for("https://[", "https://["), NAMED_BUDGET)

    def test_the_two_keep_their_tokens_and_holds_apart(self):
        while NAMED_BUDGET.consume("hers.example")[0]:
            pass
        NAMED_BUDGET.hold("hers.example:443")

        self.assertTrue(HOST_BUDGET.has_room("hers.example"))
        self.assertFalse(HOST_BUDGET.is_held("hers.example:443"))

    def test_a_hold_on_a_site_s_own_stands_for_what_others_name(self):
        HOST_BUDGET.hold("hers.example:443")

        self.assertTrue(NAMED_BUDGET.is_held("hers.example:443"))


class AnAnswerCostsItsTimeTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.budget = HostBudget(50, 300)

    def left(self):
        with at(100.0):
            return self.budget.consume(HOST)[2]

    def test_each_second_past_the_first_costs_a_request(self):
        with at(100.0):
            self.budget.charge(HOST, 13)

        self.assertEqual(self.left(), 37)

    def test_a_quick_answer_costs_only_the_request(self):
        with at(100.0):
            self.budget.charge(HOST, 0.9)

        self.assertEqual(self.left(), 49)

    def test_a_long_answer_empties_the_bucket_and_owes_no_more(self):
        with at(100.0):
            self.budget.charge(HOST, 1000)
            self.assertFalse(self.budget.has_room(HOST))
        with at(106.0):
            self.assertTrue(self.budget.has_room(HOST))


class HostBudgetClockTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.budget = HostBudget(50, 300)

    def spend_one_before_the_reboot(self):
        with at(BEFORE_THE_REBOOT):
            self.budget.consume(HOST)

    def test_a_clock_gone_backwards_finds_the_bucket_full(self):
        self.spend_one_before_the_reboot()

        with at(AFTER_THE_REBOOT):
            self.assertTrue(self.budget.has_room(HOST))
            self.assertEqual(self.budget.consume(HOST), (True, 0.0, 49))

    def test_the_bucket_counts_on_from_the_new_clock(self):
        self.spend_one_before_the_reboot()
        with at(AFTER_THE_REBOOT):
            self.budget.consume(HOST)

        with at(AFTER_THE_REBOOT):
            self.assertEqual(self.budget.consume(HOST), (True, 0.0, 48))

    def test_a_bucket_left_owing_never_asks_past_the_time_it_takes_to_fill_one_token(self):
        cache.set(f"fedi:hb:{HOST}", (-5_255_941.0, AFTER_THE_REBOOT), timeout=300)

        with at(AFTER_THE_REBOOT):
            self.assertFalse(self.budget.has_room(HOST))
            allowed, wait, _left = self.budget.consume(HOST)

        self.assertFalse(allowed)
        self.assertEqual(wait, 6.0)

    def test_a_clock_going_forward_still_refills_at_the_rate(self):
        drained = HostBudget(1, 60)
        with at(100.0):
            self.assertTrue(drained.consume(HOST)[0])
            self.assertFalse(drained.consume(HOST)[0])
        with at(100.0 + 60):
            self.assertTrue(drained.consume(HOST)[0])
