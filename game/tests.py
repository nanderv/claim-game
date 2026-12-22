import hashlib
import hmac
import time
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bounties.testing import make_bounty
from game.models import Claim, Game, GameAction, Team, TeamPosition
from game.stream_token import make_stream_token
from game.testing import game_url
from maps.models import Landmark, Map, RoutePoint, Zone


def open_now() -> dict:
    """Start and end times for a live game that players may play right now."""
    now = timezone.now()
    return {"starts_at": now - timedelta(hours=1), "ends_at": now + timedelta(hours=1)}


class GameTestBase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="Map")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.point = RoutePoint.objects.create(
            map=self.map, zone=zone, name="Central", lines=[], neighbours=[],
            latitude=52.0, longitude=4.3, properties={},
        )
        # Claims are free here; see test_coins.py for what they cost.
        self.game = Game.objects.create(name="Game", description="", map=self.map, claim_costs=[0],
                                        claim_mode=Game.ClaimMode.PROGRESSIVE, claim_capacity=1, **open_now())
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.blue = Team.objects.create(game=self.game, color="#00f", name="Blue")

        self.alice = User.objects.create_user("alice", password="pw-alice-123")
        self.bob = User.objects.create_user("bob", password="pw-bob-123")
        self.red.users.add(self.alice)
        self.blue.users.add(self.bob)

    def at_point(self, team):
        """Give a team a GPS position at the route point, so its claims there are not flagged
        for the helpdesk (game/claims.py)."""
        TeamPosition.objects.create(
            game=self.game, team=team, user=self.alice, source=TeamPosition.Source.LIVE,
            latitude=self.point.latitude, longitude=self.point.longitude,
        )

    def claim_url(self, unclaim=False):
        name = "game.unclaim_route_point" if unclaim else "game.claim_route_point"
        return game_url(self, name, self.point.id)


class GameApiTests(GameTestBase):
    def test_state_lists_teams_claims_and_last_event(self):
        self.at_point(self.red)
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())

        state = self.client.get(game_url(self, "game.state")).json()

        self.assertEqual(state["my_team"], self.red.id)
        self.assertEqual({t["name"] for t in state["teams"]}, {"Red", "Blue"})
        self.assertEqual(state["claims"], [{"route_point": self.point.id, "team": self.red.id, "amount": 0}])
        self.assertEqual(state["last_event_id"], GameAction.objects.get().id)
        self.assertTrue(state["stream_token"].startswith(f"{self.game.id}.{self.alice.id}.{self.red.id}.0."))

    def test_state_lists_the_recent_event_ids_it_contains(self):
        from game.views import RECENT_EVENT_WINDOW
        old = GameAction.objects.create(game=self.game, event_type="test")
        GameAction.objects.filter(id=old.id).update(created_at=timezone.now() - RECENT_EVENT_WINDOW - timedelta(seconds=5))
        recent = GameAction.objects.create(game=self.game, event_type="test")
        latest = GameAction.objects.create(game=self.game, event_type="test")
        self.client.force_login(self.alice)

        state = self.client.get(game_url(self, "game.state")).json()

        # The eventer replays the recent ones; the page skips those it has.
        self.assertEqual(sorted(state["recent_event_ids"]), [recent.id, latest.id])

    def test_claim_returns_event_and_rejects_second_claim_by_the_same_team(self):
        self.at_point(self.red)
        self.client.force_login(self.alice)
        event = self.client.post(self.claim_url()).json()
        self.assertEqual(event["event_type"], "route_point.claim")
        self.assertEqual(event["event_content"], {"team": self.red.id, "route_point": self.point.id, "cost": 0})

        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "already_claimed")
        self.assertEqual(Claim.objects.get().team, self.red)
        self.assertEqual(GameAction.objects.count(), 1)

    def test_several_teams_claim_the_same_route_point(self):
        self.game.claim_capacity = None
        self.game.save()
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.claim_url()).status_code, 200)
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(self.claim_url()).status_code, 200)
        self.assertEqual({c.team for c in Claim.objects.all()}, {self.red, self.blue})

        # Unclaiming removes only your own team's claim.
        self.assertEqual(self.client.post(self.claim_url(unclaim=True)).status_code, 200)
        self.assertEqual(Claim.objects.get().team, self.red)

    def test_claim_refused_when_the_route_point_is_full(self):
        # One team per route point by default.
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())
        self.client.force_login(self.bob)
        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "full")
        self.assertEqual(Claim.objects.get().team, self.red)

    def test_unique_claim_per_team_in_the_database(self):
        Claim.objects.create(game=self.game, route_point=self.point, user=self.alice, team=self.red)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Claim.objects.create(game=self.game, route_point=self.point, user=self.alice, team=self.red)

    def test_claim_requires_post(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(self.claim_url()).status_code, 405)
        self.assertFalse(Claim.objects.exists())

    def test_claim_requires_a_team_in_this_game(self):
        outsider = User.objects.create_user("carol", password="pw-carol-123")
        other_game = Game.objects.create(name="Other", description="", map=self.map)
        Team.objects.create(game=other_game, color="#0f0", name="Green").users.add(outsider)

        # They cannot see this game at all.
        self.client.force_login(outsider)
        self.assertEqual(self.client.post(self.claim_url()).status_code, 404)

        # Someone who may watch every game still needs a team to claim.
        outsider.user_permissions.add(Permission.objects.get(codename="spectate_game", content_type__app_label="game"))
        outsider = User.objects.get(pk=outsider.pk)
        self.client.force_login(outsider)
        self.assertEqual(self.client.post(self.claim_url()).status_code, 403)

    def test_unclaim_only_own_claim(self):
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())

        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(self.claim_url(unclaim=True)).status_code, 404)

        self.client.force_login(self.alice)
        event = self.client.post(self.claim_url(unclaim=True)).json()
        self.assertEqual(event["event_type"], "route_point.unclaim")
        self.assertFalse(Claim.objects.exists())

    def test_game_page_requires_login(self):
        response = self.client.get(reverse("game.view", args=[self.game.id]))
        self.assertEqual(response.status_code, 302)



class HelpdeskTests(GameTestBase):
    def setUp(self):
        super().setUp()
        self.desk = User.objects.create_user("desk", password="pw-desk-123")
        self.game.helpdesk.add(self.desk)

    def test_state_reports_helpdesk(self):
        self.client.force_login(self.desk)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertTrue(state["is_helpdesk"])
        self.assertIsNone(state["my_team"])

        self.client.force_login(self.alice)
        self.assertFalse(self.client.get(game_url(self, "game.state")).json()["is_helpdesk"])

    def test_helpdesk_claims_for_any_team(self):
        self.client.force_login(self.desk)
        event = self.client.post(self.claim_url(), {"team": self.blue.id}).json()
        self.assertEqual(event["event_content"],
                         {"team": self.blue.id, "route_point": self.point.id, "cost": 0, "by_helpdesk": True})
        claim = Claim.objects.get()
        self.assertEqual((claim.team, claim.user), (self.blue, self.desk))

    def test_helpdesk_must_pick_a_team(self):
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(self.claim_url()).status_code, 403)
        self.assertEqual(self.client.post(self.claim_url(), {"team": "999"}).status_code, 400)
        self.assertFalse(Claim.objects.exists())

    def test_helpdesk_unclaims_any_team(self):
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())

        self.client.force_login(self.desk)
        event = self.client.post(self.claim_url(unclaim=True), {"team": self.red.id}).json()
        self.assertEqual(event["event_type"], "route_point.unclaim")
        self.assertEqual(event["event_content"],
                         {"team": self.red.id, "route_point": self.point.id, "refund": 0, "by_helpdesk": True})
        self.assertFalse(Claim.objects.exists())

    def test_players_cannot_act_for_other_teams(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(self.claim_url(), {"team": self.red.id}).status_code, 403)
        # Naming your own team is fine and not marked as helpdesk.
        event = self.client.post(self.claim_url(), {"team": self.blue.id}).json()
        self.assertNotIn("by_helpdesk", event["event_content"])

    def test_helpdesk_of_another_game_has_no_rights_here(self):
        other_game = Game.objects.create(name="Other", description="", map=self.map)
        stranger = User.objects.create_user("stranger", password="pw-stranger-123")
        other_game.helpdesk.add(stranger)

        # This game is not visible to them, so it looks like it does not exist.
        self.client.force_login(stranger)
        self.assertEqual(self.client.post(self.claim_url(), {"team": self.red.id}).status_code, 404)

        self.client.force_login(self.alice)
        self.client.post(self.claim_url())
        self.client.force_login(stranger)
        self.assertEqual(self.client.post(self.claim_url(unclaim=True)).status_code, 404)
        self.assertTrue(Claim.objects.exists())

class StreamTokenTests(TestCase):
    def test_token_format_matches_eventer(self):
        token = make_stream_token(7, 3, team_id=5, ttl=60)
        game, user, team, all_, expires, signature = token.split(".")
        self.assertEqual((game, user, team, all_), ("7", "3", "5", "0"))
        self.assertAlmostEqual(int(expires), time.time() + 60, delta=5)
        expected = hmac.new(
            settings.EVENTER_SECRET.encode(), f"{game}.{user}.{team}.{all_}.{expires}".encode(),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(signature, expected)

    def test_viewer_without_team_who_sees_all(self):
        game, user, team, all_, *_ = make_stream_token(7, 3, sees_all=True).split(".")
        self.assertEqual((team, all_), ("0", "1"))


class NavigationTests(GameTestBase):
    def test_home_page_for_visitors_links_to_login(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("login"))
        self.assertNotContains(response, "Log out")
        self.assertContains(response, "version: ")

    def test_home_page_for_players_lists_games_and_logout(self):
        self.client.force_login(self.alice)
        response = self.client.get("/")
        self.assertContains(response, reverse("game.view", args=[self.game.id]))
        self.assertContains(response, f'action="{reverse("logout")}"')

    def test_logout_is_a_post(self):
        self.client.force_login(self.alice)
        response = self.client.post(reverse("logout"))
        self.assertRedirects(response, "/")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_map_list(self):
        self.client.force_login(self.alice)
        response = self.client.get(reverse("map.list"))
        self.assertContains(response, reverse("map.view", args=[self.map.id]))


class RecentEventsTests(GameTestBase):
    def events(self, **params):
        response = self.client.get(game_url(self, "game.events"), params)
        return response.json()["events"]

    def test_lists_newest_events_first(self):
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())
        self.client.post(self.claim_url(unclaim=True))
        self.client.force_login(self.bob)
        events = self.events()
        self.assertEqual([e["event_type"] for e in events], ["route_point.unclaim", "route_point.claim"])
        self.assertEqual(events[0]["event_content"], {"team": self.red.id, "route_point": self.point.id, "refund": 0})

    def test_moves_only_with_show_all(self):
        self.game.simulated = True
        self.game.save()
        self.at_point(self.red)
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())
        north = RoutePoint.objects.create(
            map=self.map, zone=self.point.zone, name="North", lines=[], neighbours=[],
            latitude=52.1, longitude=4.4, properties={},
        )
        self.client.post(game_url(self, "game.position"), {"route_point": north.id})

        # Your own team's claims are listed too.
        self.assertEqual([e["event_type"] for e in self.events()], ["route_point.claim"])
        self.assertEqual([e["event_type"] for e in self.events(all="1")], ["team.position", "route_point.claim"])
        # Other teams see the claim.
        self.client.force_login(self.bob)
        self.assertEqual([e["event_type"] for e in self.events()], ["route_point.claim"])

    def test_requires_login(self):
        response = self.client.get(game_url(self, "game.events"))
        self.assertEqual(response.status_code, 302)


class GameVisibilityTests(GameTestBase):
    def setUp(self):
        super().setUp()
        self.stranger = User.objects.create_user("stranger", password="pw-stranger-123")
        self.desk = User.objects.create_user("desk", password="pw-desk-123")
        self.game.helpdesk.add(self.desk)
        self.viewer = User.objects.create_user("viewer", password="pw-viewer-123")
        self.viewer.user_permissions.add(Permission.objects.get(codename="spectate_game", content_type__app_label="game"))
        self.other_game = Game.objects.create(name="Other", description="", map=self.map)

    def game_urls(self, game):
        """The map and its calls, in the logged-in user's first role there."""
        return [reverse("game.view", args=[game.id]),
                *(game_url(self, name, game=game) for name in ("game.state", "game.events"))]

    def listed_games(self, url):
        return set(self.client.get(url).context["games"])

    def test_players_and_helpdesk_see_only_their_games(self):
        for user in (self.alice, self.desk):
            self.client.force_login(user)
            self.assertEqual(self.listed_games(reverse("game.list")), {self.game})
            self.assertEqual(self.listed_games("/"), {self.game})
            for url in self.game_urls(self.game):
                self.assertEqual(self.client.get(url, follow=True).status_code, 200, url)
            for url in self.game_urls(self.other_game):
                self.assertEqual(self.client.get(url).status_code, 404, url)

    def test_spectate_permission_sees_all_games(self):
        self.client.force_login(self.viewer)
        self.assertEqual(self.listed_games(reverse("game.list")), {self.game, self.other_game})
        for url in self.game_urls(self.other_game):
            self.assertEqual(self.client.get(url, follow=True).status_code, 200, url)

    def test_others_see_no_games(self):
        self.client.force_login(self.stranger)
        self.assertEqual(self.listed_games(reverse("game.list")), set())
        self.assertEqual(self.listed_games("/"), set())
        for url in self.game_urls(self.game):
            self.assertEqual(self.client.get(url).status_code, 404, url)
        self.assertEqual(self.client.post(self.claim_url(), {"team": self.red.id}).status_code, 404)

    def test_player_in_several_teams_is_listed_once(self):
        self.blue.users.add(self.alice)
        self.client.force_login(self.alice)
        self.assertEqual(len(self.client.get(reverse("game.list")).context["games"]), 1)


class TeamPositionTests(GameTestBase):
    def setUp(self):
        super().setUp()
        self.game.simulated = True
        self.game.save()
        zone = self.point.zone
        self.other_point = RoutePoint.objects.create(
            map=self.map, zone=zone, name="North", lines=[], neighbours=[],
            latitude=52.1, longitude=4.4, properties={},
        )
        self.landmark = Landmark.objects.create(
            map=self.map, zone=zone, name="Statue", description="", latitude=52.05,
            longitude=4.35, properties={},
        )
        self.bounty = make_bounty(self.game, self.landmark)
        self.desk = User.objects.create_user("desk", password="pw-desk-123")
        self.game.helpdesk.add(self.desk)

    def move(self, **data):
        return self.client.post(game_url(self, "game.position"), data)

    def state(self):
        return self.client.get(game_url(self, "game.state")).json()

    def event_types(self):
        events = self.client.get(game_url(self, "game.events"), {"all": "1"}).json()["events"]
        return [(e["event_type"], e["event_content"]["team"]) for e in events]

    def test_player_moves_own_team_in_simulated_game(self):
        self.client.force_login(self.alice)
        event = self.move(route_point=self.point.id).json()
        self.assertEqual(event["event_type"], "team.position")
        self.assertEqual(event["event_content"], {
            "team": self.red.id, "route_point": self.point.id, "bounty": None, "challenge": None,
            "latitude": 52.0, "longitude": 4.3, "source": "simulated",
        })
        position = TeamPosition.objects.get()
        self.assertEqual((position.team, position.user), (self.red, self.alice))
        self.assertEqual((position.latitude, position.longitude), (self.point.latitude, self.point.longitude))
        self.assertEqual(GameAction.objects.get().visible_to_team, self.red)

        event = self.move(bounty=self.bounty.id).json()
        self.assertEqual(event["event_content"]["bounty"], self.bounty.id)
        self.assertEqual(self.state()["positions"][0]["bounty"], self.bounty.id)

    def test_moving_to_the_same_place_adds_nothing(self):
        self.client.force_login(self.alice)
        self.move(route_point=self.point.id)
        response = self.move(route_point=self.point.id).json()
        self.assertTrue(response["unchanged"])
        self.assertEqual(TeamPosition.objects.count(), 1)
        self.assertEqual(GameAction.objects.count(), 1)

    def test_players_cannot_move_in_live_games(self):
        self.game.simulated = False
        self.game.save()
        self.client.force_login(self.alice)
        self.assertEqual(self.move(route_point=self.point.id).status_code, 403)

        # Nor can the helpdesk: positions come from the tracker.
        self.client.force_login(self.desk)
        self.assertEqual(self.move(route_point=self.point.id, team=self.red.id).status_code, 403)
        self.assertEqual(TeamPosition.objects.count(), 0)

    def test_helpdesk_moves_teams_in_simulated_games(self):
        self.client.force_login(self.desk)
        event = self.move(route_point=self.point.id, team=self.red.id).json()
        self.assertEqual(event["event_content"]["source"], "helpdesk")
        self.assertTrue(event["event_content"]["by_helpdesk"])

    def test_helpdesk_member_in_a_team_moves_it_as_a_player(self):
        self.game.helpdesk.add(self.alice)
        self.client.force_login(self.alice)
        url = reverse("game.position", args=[self.game.id, f"team-{self.red.id}"])
        event = self.client.post(url, {"route_point": self.point.id}).json()
        self.assertEqual(event["event_content"]["source"], "simulated")
        self.assertNotIn("by_helpdesk", event["event_content"])

    def test_helpdesk_member_in_a_team_moves_it_as_the_helpdesk_in_the_helpdesk_role(self):
        self.game.helpdesk.add(self.alice)
        self.client.force_login(self.alice)
        url = reverse("game.position", args=[self.game.id, "helpdesk"])
        self.assertEqual(self.client.post(url, {"route_point": self.point.id}).status_code, 403)
        event = self.client.post(url, {"route_point": self.point.id, "team": self.red.id}).json()
        self.assertEqual(event["event_content"]["source"], "helpdesk")
        self.assertTrue(event["event_content"]["by_helpdesk"])

    def test_only_the_helpdesk_moves_other_teams(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.move(route_point=self.point.id, team=self.red.id).status_code, 403)
        self.client.force_login(self.desk)
        self.assertEqual(self.move(route_point=self.point.id).status_code, 403)  # needs a team
        self.assertEqual(self.move(route_point=self.point.id, team=self.red.id).status_code, 200)
        self.assertEqual(TeamPosition.objects.get().source, "helpdesk")

    def test_rejects_markers_not_in_this_game(self):
        other_map = Map.objects.create(name="Other")
        other_zone = Zone.objects.create(map=other_map, name="Z", big_zone="B", geometry={}, properties={})
        elsewhere = RoutePoint.objects.create(
            map=other_map, zone=other_zone, name="Far", lines=[], neighbours=[],
            latitude=1, longitude=1, properties={},
        )
        closed = make_bounty(self.game, Landmark.objects.create(
            map=self.map, zone=self.point.zone, name="Done", description="",
            latitude=1, longitude=1, properties={},
        ), completed_by=self.blue)
        other_game = Game.objects.create(name="Other game", description="", map=self.map, simulated=True)
        not_in_game = make_bounty(other_game, Landmark.objects.create(
            map=self.map, zone=self.point.zone, name="Unused", description="",
            latitude=1, longitude=1, properties={},
        ))

        self.client.force_login(self.alice)
        self.assertEqual(self.move(route_point=elsewhere.id).status_code, 404)
        self.assertEqual(self.move(bounty=closed.id).status_code, 404)
        self.assertEqual(self.move(bounty=not_in_game.id).status_code, 404)
        self.assertEqual(self.move(route_point="x").status_code, 404)
        self.assertEqual(self.move().status_code, 400)
        self.assertEqual(self.move(route_point=self.point.id, bounty=self.bounty.id).status_code, 400)
        self.assertFalse(TeamPosition.objects.exists())

    def test_requires_post(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(game_url(self, "game.position")).status_code, 405)

    def test_own_team_visibility_hides_other_teams(self):
        self.client.force_login(self.alice)
        self.move(route_point=self.point.id)
        self.client.force_login(self.bob)
        self.move(route_point=self.other_point.id)

        self.assertEqual([p["team"] for p in self.state()["positions"]], [self.blue.id])
        self.assertEqual(self.event_types(), [("team.position", self.blue.id)])

        self.client.force_login(self.desk)
        self.assertEqual({p["team"] for p in self.state()["positions"]}, {self.red.id, self.blue.id})
        self.assertEqual(len(self.event_types()), 2)
        self.assertTrue(self.state()["stream_token"].startswith(f"{self.game.id}.{self.desk.id}.0.1."))

    def test_everyone_visibility_shows_all_teams(self):
        self.game.position_visibility = Game.PositionVisibility.EVERYONE
        self.game.save()
        self.client.force_login(self.alice)
        self.move(route_point=self.point.id)

        self.client.force_login(self.bob)
        self.assertEqual([p["team"] for p in self.state()["positions"]], [self.red.id])
        self.assertEqual(self.event_types(), [("team.position", self.red.id)])
        self.assertIsNone(GameAction.objects.get().visible_to_team)

    def test_watchers_without_a_team_see_all_teams(self):
        self.client.force_login(self.alice)
        self.move(route_point=self.point.id)
        viewer = User.objects.create_user("viewer", password="pw-viewer-123")
        viewer.user_permissions.add(Permission.objects.get(codename="spectate_game", content_type__app_label="game"))
        self.client.force_login(viewer)
        self.assertEqual([p["team"] for p in self.state()["positions"]], [self.red.id])

    def test_state_shows_the_current_position_per_team(self):
        self.client.force_login(self.alice)
        self.move(route_point=self.point.id)
        self.move(route_point=self.other_point.id)
        state = self.state()
        self.assertTrue(state["simulated"])
        self.assertEqual(state["position_visibility"], "own_team")
        self.assertEqual(len(state["positions"]), 1)
        self.assertEqual(state["positions"][0]["route_point"], self.other_point.id)

    def test_the_marker_follows_from_where_the_team_is(self):
        self.client.force_login(self.alice)
        self.move(bounty=self.bounty.id)
        self.assertEqual(self.state()["positions"][0]["bounty"], self.bounty.id)
        # Once the bounty is won it is no longer a place to be at: the team is between markers.
        self.bounty.completed_by = self.blue
        self.bounty.save()
        position = self.state()["positions"][0]
        self.assertEqual((position["route_point"], position["bounty"], position["challenge"]), (None, None, None))
        self.assertEqual((position["latitude"], position["longitude"]), (52.05, 4.35))

    def test_markers_in_the_same_spot_go_to_the_lowest_id(self):
        on_the_point = make_bounty(self.game, Landmark.objects.create(
            map=self.map, zone=self.point.zone, name="Station statue", description="",
            latitude=self.point.latitude, longitude=self.point.longitude, properties={},
        ))
        self.client.force_login(self.alice)
        event = self.move(bounty=on_the_point.id).json()
        lowest = min((("route_point", self.point.id), ("bounty", on_the_point.id)), key=lambda m: m[1])
        content = event["event_content"]
        self.assertEqual([(k, content[k]) for k in ("route_point", "bounty") if content[k]], [lowest])
