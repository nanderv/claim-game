from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bounties.testing import make_bounty
from challenges.models import Challenge
from game.map_versions import MAP_VERSION_EVENT, CannotMove, move_to_version
from game.models import Claim, ClaimFlag, Game, GameAction, RewardChoice, Team
from game.testing import game_url
from goals.models import Goal
from goals.scoring import standings
from maps.models import Landmark, Map, RoutePoint, Zone
from maps.versions import new_version


class MapVersionTestCase(TestCase):
    """A map with route points A and B and a landmark, and a game on its first version."""

    def setUp(self):
        self.map = Map.objects.create(name="Town")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.a, self.b = (RoutePoint.objects.create(map=self.map, name=name, zone=zone, latitude=52, longitude=lon,
                                                    lines=[], neighbours=[], properties={})
                          for name, lon in (("A", 4.0), ("B", 4.1)))
        self.landmark = Landmark.objects.create(map=self.map, name="Statue", zone=zone, description="",
                                                latitude=52, longitude=4.05, properties={})
        self.first = self.map.latest_version()
        self.game = Game.objects.create(name="Game", description="", map=self.map, simulated=True)
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")

    def in_version(self, version, row):
        return type(row).objects.get(version=version, key=row.key)


class GameVersionTests(MapVersionTestCase):
    def test_a_new_game_plays_on_the_latest_version(self):
        second = new_version(self.map)
        game = Game.objects.create(name="New", description="", map=self.map)
        self.assertEqual(game.map_version, second)
        self.assertEqual(self.game.map_version, self.first)  # the older game stays

    def test_a_game_put_on_another_map_takes_its_latest_version(self):
        other = Map.objects.create(name="Other")
        self.game.map = other
        self.game.save()
        self.assertEqual(self.game.map_version, other.latest_version())

    def test_the_map_page_loads_the_games_version(self):
        new_version(self.map)
        self.assertEqual(self.game.map_data_url(), reverse("map.version_data", args=[self.map.id, 1]))

    def test_a_route_point_of_another_version_cannot_be_claimed(self):
        second = new_version(self.map)
        helpdesk = User.objects.create_user("helpdesk", password="pw-helpdesk-123")
        self.game.helpdesk.add(helpdesk)
        self.client.force_login(helpdesk)
        url = game_url(self, "game.claim_route_point", self.in_version(second, self.a).id, role="helpdesk")
        self.assertEqual(self.client.post(url, {"team": self.red.id}).status_code, 404)
        self.assertFalse(Claim.objects.exists())


class MoveLiveGameTests(MapVersionTestCase):
    def setUp(self):
        super().setUp()
        Game.objects.filter(id=self.game.id).update(simulated=False)
        self.game.refresh_from_db()
        self.second = new_version(self.map)

    def test_a_fresh_live_game_moves(self):
        Game.objects.filter(id=self.game.id).update(starts_at=timezone.now() + timedelta(days=1),
                                                    ends_at=timezone.now() + timedelta(days=1, hours=2))
        self.game.refresh_from_db()
        self.assertTrue(self.game.is_fresh())
        move_to_version(self.game, self.second)
        self.game.refresh_from_db()
        self.assertEqual(self.game.map_version, self.second)
        self.assertEqual(GameAction.objects.get(game=self.game).event_type, MAP_VERSION_EVENT)

    def test_a_started_live_game_stays(self):
        now = timezone.now()
        for fields in ({"override": Game.Override.ACTIVE},
                       {"starts_at": now - timedelta(hours=1), "ends_at": now + timedelta(hours=1)},
                       {"starts_at": now - timedelta(hours=2), "ends_at": now - timedelta(hours=1)}):
            with self.subTest(**fields):
                Game.objects.filter(id=self.game.id).update(
                    override=Game.Override.SCHEDULE, starts_at=None, ends_at=None)
                Game.objects.filter(id=self.game.id).update(**fields)
                self.game.refresh_from_db()
                with self.assertRaisesMessage(CannotMove, "has started"):
                    move_to_version(self.game, self.second)
                self.game.refresh_from_db()
                self.assertEqual(self.game.map_version, self.first)

    def test_a_played_live_game_stays(self):
        Claim.objects.create(team=self.red, route_point=self.a, game=self.game)
        with self.assertRaisesMessage(CannotMove, "has started"):
            move_to_version(self.game, self.second)


class MoveSimulatedGameTests(MapVersionTestCase):
    def test_claims_flags_and_bounties_move_along(self):
        claim = Claim.objects.create(team=self.red, route_point=self.a, game=self.game, amount=3)
        flag = ClaimFlag.objects.create(game=self.game, team=self.red, route_point=self.b, created_at=timezone.now())
        bounty = make_bounty(self.game, self.landmark)
        second = new_version(self.map)
        move_to_version(self.game, second)
        claim.refresh_from_db()
        flag.refresh_from_db()
        bounty.refresh_from_db()
        self.assertEqual((claim.route_point, claim.amount), (self.in_version(second, self.a), 3))
        self.assertEqual(flag.route_point, self.in_version(second, self.b))
        self.assertEqual(bounty.landmark, self.in_version(second, self.landmark))
        self.game.refresh_from_db()
        self.assertEqual(self.game.map_version, second)
        # The old version no longer holds anything of the game: it can go.
        self.assertFalse(self.first.in_use())

    def test_changes_in_the_new_version_are_merged_in(self):
        Claim.objects.create(team=self.red, route_point=self.a, game=self.game)
        second = new_version(self.map)
        RoutePoint.objects.filter(version=second, name="B").delete()  # unused by the game
        RoutePoint.objects.filter(version=second, name="A").update(name="Aa", longitude=4.01)
        move_to_version(self.game, second)
        self.assertEqual(Claim.objects.get().route_point.name, "Aa")

    def test_a_version_without_a_place_the_game_uses_is_refused(self):
        claim = Claim.objects.create(team=self.red, route_point=self.b, game=self.game)
        bounty = make_bounty(self.game, self.landmark)
        second = new_version(self.map)
        RoutePoint.objects.filter(version=second, name="B").delete()
        Landmark.objects.filter(version=second).delete()
        with self.assertRaisesMessage(CannotMove, "route point “B”, landmark “Statue”"):
            move_to_version(self.game, second)
        self.game.refresh_from_db()
        claim.refresh_from_db()
        bounty.refresh_from_db()
        self.assertEqual((self.game.map_version, claim.route_point, bounty.landmark),
                         (self.first, self.b, self.landmark))

    def test_a_version_of_another_map_or_the_same_version_is_refused(self):
        other = Map.objects.create(name="Other")
        with self.assertRaisesMessage(CannotMove, "another map"):
            move_to_version(self.game, other.latest_version())
        with self.assertRaisesMessage(CannotMove, "already plays"):
            move_to_version(self.game, self.first)

    def test_moving_back_to_an_older_version(self):
        Claim.objects.create(team=self.red, route_point=self.a, game=self.game)
        second = new_version(self.map)
        move_to_version(self.game, second)
        move_to_version(self.game, self.first)
        self.assertEqual(Claim.objects.get().route_point, self.a)


class SetupPageTests(MapVersionTestCase):
    def setUp(self):
        super().setUp()
        dev = User.objects.create_user("dev", password="pw-dev-12345")
        dev.user_permissions.add(Permission.objects.get(codename="change_game", content_type__app_label="game"))
        self.client.force_login(dev)

    def test_the_setup_page_offers_the_other_versions(self):
        new_version(self.map, note="Summer")
        page = self.client.get(reverse("game.setup.edit", args=[self.game.id]))
        self.assertContains(page, "Plays on <strong>v1</strong>")
        self.assertContains(page, "v2 (latest) · Summer")
        self.assertContains(page, reverse("game.setup.map_version", args=[self.game.id]))

    def test_move_from_the_setup_page(self):
        Claim.objects.create(team=self.red, route_point=self.a, game=self.game)
        second = new_version(self.map)
        response = self.client.post(reverse("game.setup.map_version", args=[self.game.id]), {"number": 2},
                                    follow=True)
        self.assertContains(response, "now plays on v2")
        self.game.refresh_from_db()
        self.assertEqual(self.game.map_version, second)

    def test_a_refused_move_says_why(self):
        Claim.objects.create(team=self.red, route_point=self.a, game=self.game)
        second = new_version(self.map)
        RoutePoint.objects.filter(version=second, name="A").delete()
        response = self.client.post(reverse("game.setup.map_version", args=[self.game.id]), {"number": 2},
                                    follow=True)
        self.assertContains(response, "no longer has what")
        self.game.refresh_from_db()
        self.assertEqual(self.game.map_version, self.first)

    def test_a_started_live_game_is_not_offered_a_move(self):
        new_version(self.map)
        Game.objects.filter(id=self.game.id).update(simulated=False, override=Game.Override.ACTIVE)
        page = self.client.get(reverse("game.setup.edit", args=[self.game.id]))
        self.assertContains(page, "keeps its map version")
        self.assertNotContains(page, reverse("game.setup.map_version", args=[self.game.id]))


class SetupPlacesTests(MapVersionTestCase):
    """Goals, quests and rewards name places by key (game/places.py): moving keeps them, if they are there."""

    def setUp(self):
        super().setUp()
        self.goal = Goal.objects.create(game=self.game, measure="stops", config={"targets": [str(self.a.key)]})
        self.challenge = Challenge.objects.create(game=self.game, code="1", name="Sing", reward=[
            [{"kind": "claim", "route_points": [str(self.b.key)]}]])

    def test_a_renamed_place_is_still_named(self):
        second = new_version(self.map)
        RoutePoint.objects.filter(version=second, key=self.a.key).update(name="A2")
        move_to_version(self.game, second)
        self.game.refresh_from_db()
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.target_names, ["A2"])
        team_point = self.in_version(second, self.a)
        Claim.objects.create(game=self.game, team=self.red, route_point=team_point)
        self.assertEqual(standings(self.game)[0]["teams"][self.red.id]["value"], 1)

    def test_a_version_without_a_place_the_setup_names_is_refused(self):
        second = new_version(self.map)
        RoutePoint.objects.filter(version=second, key=self.b.key).delete()
        with self.assertRaisesMessage(CannotMove, "route point “B” (named by its goals, quests or rewards)"):
            move_to_version(self.game, second)
        self.challenge.reward = []
        self.challenge.save()
        move_to_version(self.game, second)

    def test_a_reward_the_team_has_yet_to_pick_counts_too(self):
        self.challenge.delete()
        choice = RewardChoice.objects.create(game=self.game, team=self.red, source="challenge:1", title="Sing",
                                             formula=[[{"kind": "claim", "route_points": [str(self.b.key)]}]])
        second = new_version(self.map)
        RoutePoint.objects.filter(version=second, key=self.b.key).delete()
        with self.assertRaisesMessage(CannotMove, "route point “B”"):
            move_to_version(self.game, second)
        choice.picked = 0
        choice.save()
        move_to_version(self.game, second)

    def test_another_map_takes_the_places_of_the_same_name(self):
        other = Map.objects.create(name="Other")
        zone = Zone.objects.create(map=other, name="Z", big_zone="B", geometry={}, properties={})
        there = RoutePoint.objects.create(map=other, name="A", zone=zone, latitude=52, longitude=4, lines=[],
                                          neighbours=[], properties={})
        self.game.map = other
        self.game.save()
        self.goal.refresh_from_db()
        self.challenge.refresh_from_db()
        self.assertEqual(self.goal.targets, [str(there.key)])
        # The other map has no B: the claim keeps naming the old one, shown as not on the map.
        self.assertEqual(self.challenge.reward, [[{"kind": "claim", "route_points": [str(self.b.key)]}]])
