"""Opening a game's map in one of your roles: helpdesk, one of your teams, or spectator (game/roles.py)."""
from django.contrib.auth.models import Permission, User
from django.urls import reverse

from game.models import Claim, Game, GameAction, Team
from game.tests import GameTestBase


class RoleTestBase(GameTestBase):
    def setUp(self):
        super().setUp()
        self.at_point(self.red)
        self.at_point(self.blue)
        # Carol runs the helpdesk and plays in both teams.
        self.carol = User.objects.create_user("carol", password="pw-carol-123")
        self.game.helpdesk.add(self.carol)
        self.red.users.add(self.carol)
        self.blue.users.add(self.carol)

    def url(self, name, role, *args):
        return reverse(name, args=[self.game.id, role, *args])

    def claim(self, role, **data):
        return self.client.post(self.url("game.claim_route_point", role, self.point.id), data)

    def state(self, role):
        return self.client.get(self.url("game.state", role)).json()


class ChoosingARoleTests(RoleTestBase):
    def test_one_role_goes_straight_to_the_map_in_it(self):
        self.client.force_login(self.alice)
        response = self.client.get(reverse("game.view", args=[self.game.id]))
        self.assertRedirects(response, self.url("game.view", f"team-{self.red.id}"))

    def test_several_roles_ask_which_one(self):
        self.client.force_login(self.carol)
        response = self.client.get(reverse("game.view", args=[self.game.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r.slug for r in response.context["roles"]],
                         ["helpdesk", f"team-{self.blue.id}", f"team-{self.red.id}"])
        for role in response.context["roles"]:
            self.assertContains(response, self.url("game.view", role.slug))

    def test_spectators_and_devs_get_the_spectator_role(self):
        dev = User.objects.create_user("dev", password="pw-dev-123")
        dev.user_permissions.add(Permission.objects.get(codename="change_game"))
        self.client.force_login(dev)
        response = self.client.get(reverse("game.view", args=[self.game.id]))
        self.assertRedirects(response, self.url("game.view", "spectator"))

    def test_players_get_no_spectator_role(self):
        self.alice.user_permissions.add(Permission.objects.get(codename="spectate_game"))
        self.alice = User.objects.get(pk=self.alice.pk)
        self.client.force_login(self.alice)
        response = self.client.get(reverse("game.view", args=[self.game.id]))
        self.assertRedirects(response, self.url("game.view", f"team-{self.red.id}"))
        self.assertEqual(self.client.get(self.url("game.state", "spectator")).status_code, 403)

    def test_the_map_and_its_calls_carry_the_role(self):
        self.client.force_login(self.carol)
        role = f"team-{self.red.id}"
        response = self.client.get(self.url("game.view", role))
        config = response.context["config"]
        self.assertEqual(config["role"], role)
        prefix = self.url("game.view", role)
        for key in ("stateUrl", "routePointBaseUrl", "recentEventsUrl", "positionUrl", "overrideUrl", "coinsUrl",
                    "bountyBaseUrl", "flagBaseUrl", "dropBaseUrl", "dropChallengesUrl", "challengeBaseUrl"):
            self.assertTrue(config[key].startswith(prefix), key)
        # The switcher offers the other roles.
        self.assertContains(response, self.url("game.view", "helpdesk"))

    def test_roles_the_user_does_not_hold_are_refused(self):
        other_game = Game.objects.create(name="Other", description="", map=self.map)
        elsewhere = Team.objects.create(game=other_game, color="#0f0", name="Green")
        self.client.force_login(self.alice)
        for role in ("helpdesk", "spectator", f"team-{self.blue.id}", f"team-{elsewhere.id}", "team-999999"):
            for name in ("game.view", "game.state", "game.events"):
                self.assertEqual(self.client.get(self.url(name, role)).status_code, 403, (name, role))
            self.assertEqual(self.claim(role).status_code, 403, role)
        self.assertFalse(Claim.objects.exists())

    def test_old_links_go_to_the_role_chooser(self):
        self.client.force_login(self.carol)
        response = self.client.get(f"/game/view/{self.game.id}")
        self.assertRedirects(response, reverse("game.view", args=[self.game.id]), status_code=301)

    def test_calls_need_a_role(self):
        self.client.force_login(self.alice)
        for path in ("state", "events", f"route-point/{self.point.id}/claim", str(self.point.id)):
            self.assertEqual(self.client.get(f"/game/{self.game.id}/{path}").status_code, 404, path)

    def test_games_the_user_cannot_see_stay_hidden(self):
        stranger = User.objects.create_user("stranger", password="pw-stranger-123")
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(self.url("game.view", "spectator")).status_code, 404)


class ActingInARoleTests(RoleTestBase):
    def test_the_state_follows_the_role(self):
        self.client.force_login(self.carol)
        state = self.state(f"team-{self.blue.id}")
        self.assertEqual((state["my_team"], state["is_helpdesk"]), (self.blue.id, False))
        self.assertEqual(state["role"]["slug"], f"team-{self.blue.id}")
        state = self.state("helpdesk")
        self.assertEqual((state["my_team"], state["is_helpdesk"]), (None, True))

    def test_a_player_in_two_teams_claims_for_the_team_of_the_role(self):
        self.client.force_login(self.carol)
        event = self.claim(f"team-{self.blue.id}").json()
        self.assertEqual(event["event_content"]["team"], self.blue.id)
        self.assertNotIn("by_helpdesk", event["event_content"])

    def test_a_team_role_cannot_act_for_another_team(self):
        self.client.force_login(self.carol)
        self.assertEqual(self.claim(f"team-{self.blue.id}", team=self.red.id).status_code, 403)
        self.assertFalse(Claim.objects.exists())

    def test_a_team_role_has_no_helpdesk_powers(self):
        self.client.force_login(self.carol)
        role = f"team-{self.red.id}"
        response = self.client.post(self.url("game.coins", role), {"team": self.red.id, "amount": 5})
        self.assertEqual(response.status_code, 403)
        response = self.client.post(self.url("game.override", role), {"override": "inactive"})
        self.assertEqual(response.status_code, 403)
        # A closed game is closed to them, as to any player.
        self.game.override = Game.Override.INACTIVE
        self.game.save()
        self.assertEqual(self.claim(role).json()["reason"], "closed")

    def test_the_helpdesk_role_acts_for_any_team(self):
        self.client.force_login(self.carol)
        self.game.override = Game.Override.INACTIVE
        self.game.save()
        self.assertEqual(self.claim("helpdesk").status_code, 403)  # names no team
        event = self.claim("helpdesk", team=self.red.id).json()
        self.assertEqual(event["event_content"]["team"], self.red.id)
        self.assertTrue(event["event_content"]["by_helpdesk"])

    def test_spectators_do_not_act(self):
        viewer = User.objects.create_user("viewer", password="pw-viewer-123")
        viewer.user_permissions.add(Permission.objects.get(codename="spectate_game"))
        self.client.force_login(viewer)
        self.assertEqual(self.claim("spectator").status_code, 403)
        self.assertEqual(self.claim("spectator", team=self.red.id).status_code, 403)
        self.assertFalse(Claim.objects.exists())

    def test_team_only_events_follow_the_role(self):
        GameAction.objects.create(game=self.game, created_at=self.game.starts_at, event_type="note",
                                  event_content={"team": self.red.id}, visible_to_team=self.red)
        self.client.force_login(self.carol)

        def events(role):
            response = self.client.get(self.url("game.events", role), {"all": "1"})
            return [e["event_type"] for e in response.json()["events"]]

        self.assertIn("note", events("helpdesk"))
        self.assertIn("note", events(f"team-{self.red.id}"))
        self.assertNotIn("note", events(f"team-{self.blue.id}"))


class HelpdeskInSimulatedGameTests(RoleTestBase):
    """In simulated games the helpdesk may open the map as every team, without joining one."""

    def setUp(self):
        super().setUp()
        self.dana = User.objects.create_user("dana", password="pw-dana-123")
        self.game.helpdesk.add(self.dana)

    def roles(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse("game.view", args=[self.game.id]))
        return [r.slug for r in response.context["roles"]]

    def test_the_helpdesk_gets_every_team_in_a_simulated_game(self):
        self.game.simulated = True
        self.game.save()
        self.assertEqual(self.roles(self.dana), ["helpdesk", f"team-{self.blue.id}", f"team-{self.red.id}"])
        # A role only: the team rosters stay as they were.
        self.assertFalse(Team.objects.filter(users=self.dana).exists())

    def test_the_helpdesk_acts_as_a_team_it_is_not_in(self):
        self.game.simulated = True
        self.game.save()
        self.client.force_login(self.dana)
        role = f"team-{self.blue.id}"
        state = self.state(role)
        self.assertEqual((state["my_team"], state["is_helpdesk"]), (self.blue.id, False))
        event = self.claim(role).json()
        self.assertEqual(event["event_content"]["team"], self.blue.id)
        self.assertNotIn("by_helpdesk", event["event_content"])

    def test_live_games_keep_the_helpdesk_out_of_teams(self):
        self.client.force_login(self.dana)
        response = self.client.get(reverse("game.view", args=[self.game.id]))
        self.assertRedirects(response, self.url("game.view", "helpdesk"))
        self.assertEqual(self.client.get(self.url("game.state", f"team-{self.red.id}")).status_code, 403)

    def test_players_still_get_only_their_own_team(self):
        self.game.simulated = True
        self.game.save()
        self.client.force_login(self.alice)
        response = self.client.get(reverse("game.view", args=[self.game.id]))
        self.assertRedirects(response, self.url("game.view", f"team-{self.red.id}"))
        self.assertEqual(self.client.get(self.url("game.state", f"team-{self.blue.id}")).status_code, 403)

    def test_a_dev_on_the_helpdesk_keeps_the_spectator_role(self):
        """Being able to open every team is not playing in one: spectating stays open."""
        self.dana.user_permissions.add(Permission.objects.get(codename="change_game"))
        self.dana = User.objects.get(pk=self.dana.pk)
        self.game.simulated = True
        self.game.save()
        self.assertEqual(self.roles(self.dana)[-1], "spectator")
