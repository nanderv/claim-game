"""Holdings (game/holdings.py): which teams hold which route points, by claim mode."""
from unittest import TestCase

from game.holdings import ClaimRow, Holdings, holdings
from game.models import Claim, Game
from game.tests import GameTestBase

RED, BLUE, GREEN = 1, 2, 3


class HoldingsFromClaimsTests(TestCase):
    def test_every_claiming_team_holds_without_winner_takes_all(self):
        held = Holdings.from_claims([ClaimRow(10, RED), ClaimRow(10, BLUE), ClaimRow(11, RED)], False)
        self.assertEqual(held.teams_at(10), {RED, BLUE})
        self.assertEqual(held.of_team(RED), {10, 11})
        self.assertEqual(held.of_team(BLUE), {10})

    def test_only_the_highest_claim_holds_in_winner_takes_all(self):
        held = Holdings.from_claims([ClaimRow(10, RED, 3), ClaimRow(10, BLUE, 5), ClaimRow(11, RED, 1)], True)
        self.assertEqual(held.teams_at(10), {BLUE})
        self.assertFalse(held.holds(RED, 10))
        self.assertEqual(held.of_team(RED), {11})

    def test_a_tie_at_the_top_holds_for_both(self):
        held = Holdings.from_claims([ClaimRow(10, RED, 4), ClaimRow(10, BLUE, 4), ClaimRow(10, GREEN, 2)], True)
        self.assertEqual(held.teams_at(10), {RED, BLUE})

    def test_nothing_claimed_holds_nothing(self):
        held = Holdings.from_claims([], True)
        self.assertEqual(held.teams_at(10), frozenset())
        self.assertEqual(held.of_team(RED), frozenset())
        self.assertFalse(held.holds(RED, 10))


class GameHoldingsTests(GameTestBase):
    def claim(self, team, amount=0):
        Claim.objects.create(game=self.game, team=team, route_point=self.point, amount=amount)

    def test_reads_the_games_claims(self):
        self.claim(self.red)
        self.claim(self.blue)
        self.assertEqual(holdings(self.game).teams_at(self.point.id), {self.red.id, self.blue.id})

    def test_follows_winner_takes_all(self):
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.save()
        self.claim(self.red, 2)
        self.claim(self.blue, 3)
        self.assertEqual(holdings(self.game).teams_at(self.point.id), {self.blue.id})

    def test_other_games_claims_do_not_count(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        Claim.objects.create(game=other, team=self.red, route_point=self.point)
        self.assertEqual(holdings(self.game).of_team(self.red.id), frozenset())
