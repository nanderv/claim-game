"""The clock of a simulated game (game/clock.py), and moves planned on it (game/moves.py)."""
import shutil
from datetime import UTC, datetime, timedelta
from unittest import mock, skipUnless

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils import timezone

from bounties.claims import award
from bounties.models import Bounty, BountyDrop, BountySettings
from challenges.models import Challenge
from game import clock, moves, test_timeline
from game.copying import copy_game
from game.management.commands.run_due_work import run_due_work
from game.models import Claim, Game, GameAction, PlannedMove, TeamPosition
from game.resetting import reset_game
from game.testing import game_url, set_feature_settings
from maps.models import Landmark

START = datetime(2030, 6, 1, 10, 0, tzinfo=UTC)


def minutes(count):
    return timedelta(minutes=count)


class ClockTestBase(test_timeline.TimelineTestBase):
    """The game runs from START for eight hours, on its own clock."""

    def setUp(self):
        super().setUp()
        Game.objects.filter(id=self.game.id).update(
            simulated=True, own_clock=True, starts_at=START, ends_at=START + timedelta(hours=8))
        self.game.refresh_from_db()
        self.client.force_login(self.helpdesk)

    def now(self):
        self.game.refresh_from_db()
        return self.game.now()

    def jump(self, count=None):
        event = clock.jump(self.game, None if count is None else minutes(count), self.helpdesk)
        self.game.refresh_from_db()
        return event

    def drop_at(self, count):
        """A bounty drop planned `count` minutes into the game."""
        set_feature_settings(self.game, BountySettings, enabled=True)
        n = Landmark.objects.count()
        Landmark.objects.create(map=self.map, zone=self.point.zone, name=f"L{n}", latitude=52.0 + n / 100,
                                longitude=4.3, properties={})
        return BountyDrop.objects.create(game=self.game, scheduled_at=START + minutes(count), max_bounties=1)

    def challenge(self, **values):
        return Challenge.objects.create(game=self.game, name="C", dropped_at=START, **values)

    def post(self, name, data, role="helpdesk"):
        return self.client.post(game_url(self, name, role=role), data)

    def plan(self, count, team=None, point=None):
        return self.post("game.position", {
            "team": (team or self.red).id, "route_point": (point or self.point).id,
            "at": (START + minutes(count)).isoformat()})


class ClockTests(ClockTestBase):
    def test_stands_still_at_the_start_until_it_runs(self):
        self.assertEqual(self.now(), START)
        clock.set_running(self.game, True)
        self.game.refresh_from_db()
        with mock.patch("django.utils.timezone.now", return_value=self.game.clock_since + minutes(7)):
            self.assertEqual(self.game.now(), START + minutes(7))
            clock.set_running(self.game, False)
        self.assertEqual(self.now(), START + minutes(7))

    def test_running_twice_changes_nothing(self):
        self.assertIsNotNone(clock.set_running(self.game, True))
        self.assertIsNone(clock.set_running(self.game, True))

    def test_other_games_go_by_real_time(self):
        for fields in ({"own_clock": False}, {"simulated": False}, {"starts_at": None}):
            game = Game.objects.get(id=self.game.id)
            for name, value in fields.items():
                setattr(game, name, value)
            self.assertLess(abs(game.now() - timezone.now()), minutes(1), fields)
            self.assertIsNone(clock.clock_dict(game))

    def test_what_happens_has_the_time_of_the_game(self):
        self.jump(30)
        self.post("game.position", {"team": self.red.id, "route_point": self.point.id})
        self.client.post(game_url(self, "game.claim_route_point", self.point.id, role="helpdesk"), {"team": self.red.id})
        at = START + minutes(30)
        self.assertEqual(TeamPosition.objects.get().created_at, at)
        self.assertEqual(Claim.objects.get().created_at, at)
        event = GameAction.objects.get(event_type="route_point.claim")
        self.assertEqual(event.happened_at, at)
        # The eventer sends missed events again by the real time.
        self.assertLess(abs(event.created_at - timezone.now()), minutes(1))
        [told] = [e for e in self.timeline().json()["events"] if e["event_type"] == "route_point.claim"]
        self.assertEqual(datetime.fromisoformat(told["timestamp"]), at)

    def test_events_of_other_games_have_only_the_real_time(self):
        Game.objects.filter(id=self.game.id).update(own_clock=False)
        self.game.refresh_from_db()
        event = GameAction.objects.create(game=self.game, event_type="note")
        self.assertIsNone(event.happened_at)
        self.assertEqual(event.time, event.created_at)

    def test_opens_and_closes_on_schedule(self):
        self.assertTrue(self.game.is_open())
        Game.objects.filter(id=self.game.id).update(override=Game.Override.INACTIVE)
        self.assertIn("paused", Game.objects.get(id=self.game.id).closed_reason())
        Game.objects.filter(id=self.game.id).update(override=Game.Override.SCHEDULE)
        self.jump(8 * 60)
        self.assertIn("ended", self.game.closed_reason())
        self.client.force_login(self.alice)
        response = self.client.post(game_url(self, "game.claim_route_point", self.point.id, role=f"team-{self.red.id}"))
        self.assertEqual(response.status_code, 403)

    def test_the_helpdesk_can_switch_it(self):
        self.assertEqual(self.post("game.override", {"override": "inactive"}).status_code, 200)

    def test_is_never_tracked(self):
        Game.objects.filter(id=self.game.id).update(override=Game.Override.ACTIVE)
        self.assertFalse(Game.objects.get(id=self.game.id).is_tracking())

    def test_needs_a_start_time(self):
        self.game.starts_at = self.game.ends_at = None
        with self.assertRaises(ValidationError) as caught:
            self.game.clean()
        self.assertIn("starts_at", caught.exception.message_dict)

    def test_a_reset_starts_over_and_a_copy_starts_fresh(self):
        self.plan(60)
        self.jump(30)
        reset_game(self.game)
        self.assertEqual(self.now(), START)
        self.assertFalse(PlannedMove.objects.exists())
        self.jump(30)
        copy = copy_game(self.game, name="Copy")
        self.assertTrue(copy.own_clock)
        self.assertIsNone(copy.clock_at)

    def test_saving_the_setup_keeps_the_clock(self):
        stale = Game.objects.get(id=self.game.id)
        self.jump(30)
        stale.keep_clock_of(Game.objects.get(id=self.game.id))
        self.assertEqual(stale.now(), START + minutes(30))
        # Another start time puts it there, until the game was played.
        stale.starts_at = START + minutes(60)
        stale.keep_clock_of(Game.objects.get(id=self.game.id))
        self.assertEqual(stale.now(), START + minutes(60))
        Claim.objects.create(game=self.game, route_point=self.point, team=self.red)
        stale.keep_clock_of(Game.objects.get(id=self.game.id))
        self.assertEqual(stale.now(), START + minutes(30))

    def test_its_data_is_not_purged_while_it_is_played(self):
        Game.objects.filter(id=self.game.id).update(
            starts_at=START - timedelta(days=9999), ends_at=START - timedelta(days=9998))
        ended = Game.objects.ended_before(timezone.now() - timedelta(days=7))
        self.assertIn(self.game, ended)
        GameAction.objects.create(game=self.game, event_type="note")
        self.assertNotIn(self.game, ended.all())


class JumpTests(ClockTestBase):
    def test_does_what_was_planned_on_the_way_at_its_own_moment(self):
        first, second, later = self.drop_at(10), self.drop_at(20), self.drop_at(40)
        self.jump(30)
        for drop, at in ((first, 10), (second, 20), (later, None)):
            drop.refresh_from_db()
            self.assertEqual(drop.executed_at, None if at is None else START + minutes(at))
        self.assertEqual(sorted(Bounty.objects.values_list("created_at", flat=True)),
                         [START + minutes(10), START + minutes(20)])
        self.assertEqual(self.game.now(), START + minutes(30))

    def test_to_the_next_planned_moment(self):
        self.drop_at(25)
        event = self.jump()
        self.assertEqual(self.game.now(), START + minutes(25))
        self.assertEqual(datetime.fromisoformat(event.event_content["from"]), START)
        self.assertEqual(Bounty.objects.count(), 1)
        self.jump()
        self.assertEqual(self.game.now(), self.game.ends_at)
        with self.assertRaises(clock.ClockError):
            self.jump()

    def test_challenges_run_out_of_time_on_it(self):
        challenge = self.challenge(time_limit=20, expires_at=START + minutes(20))
        self.jump(19)
        challenge.refresh_from_db()
        self.assertIsNone(challenge.closed_at)
        self.jump(60)
        challenge.refresh_from_db()
        self.assertEqual(challenge.closed_at, START + minutes(20))

    def test_drops_wait_while_the_helpdesk_paused_the_game(self):
        drop = self.drop_at(10)
        Game.objects.filter(id=self.game.id).update(override=Game.Override.INACTIVE)
        self.jump(30)
        drop.refresh_from_db()
        self.assertIsNone(drop.executed_at)

    def test_no_drops_after_the_end(self):
        drop = self.drop_at(8 * 60 + 5)
        self.jump(9 * 60)
        drop.refresh_from_db()
        self.assertIsNone(drop.executed_at)

    def test_keeps_running_when_it_ran(self):
        clock.set_running(self.game, True)
        self.jump(5)
        self.assertIsNotNone(self.game.clock_since)

    def test_only_ahead_and_not_too_far(self):
        for count in (0, -5, 24 * 60 + 1):
            with self.assertRaises(clock.ClockError):
                self.jump(count)
        self.assertEqual(self.now(), START)

    def test_work_that_fails_does_not_stop_the_clock(self):
        self.drop_at(10)
        self.plan(10)
        with mock.patch("bounties.drops.execute_drop", side_effect=RuntimeError), self.assertLogs(level="ERROR"):
            self.jump(20)
        self.assertEqual(self.game.now(), START + minutes(20))
        self.assertEqual(TeamPosition.objects.count(), 1)

    def test_the_scheduler_does_what_is_due_while_it_runs(self):
        drop = self.drop_at(10)
        self.challenge(time_limit=5, expires_at=START + minutes(5))
        run_due_work()
        drop.refresh_from_db()
        self.assertIsNone(drop.executed_at)
        Game.objects.filter(id=self.game.id).update(clock_at=START + minutes(11))
        run_due_work()
        drop.refresh_from_db()
        self.assertIsNotNone(drop.executed_at)
        self.assertIsNotNone(Challenge.objects.get().closed_at)

    def test_a_drop_counts_the_bounties_claimed_since_the_last_one_at_one_moment(self):
        self.drop_at(10)
        second = self.drop_at(20)
        self.jump(10)
        self.assertEqual(second.claimed_since_previous_drop(), 0)
        bounty = Bounty.objects.get()
        self.post_award(bounty)
        self.assertEqual(second.claimed_since_previous_drop(), 1)

    def post_award(self, bounty):
        award(self.game, bounty.id, self.red, self.helpdesk)


class ClockApiTests(ClockTestBase):
    def test_the_helpdesk_sets_it(self):
        self.assertEqual(self.post("game.clock", {"action": "run"}).json()["event_type"], "game.clock")
        self.assertEqual(self.post("game.clock", {"action": "run"}).json(), {"unchanged": True})
        self.post("game.clock", {"action": "pause"})
        before = self.now()
        self.assertEqual(self.post("game.clock", {"action": "jump", "minutes": 15}).status_code, 200)
        self.assertEqual(self.now(), before + minutes(15))

    def test_refusals(self):
        for data, status in (({"action": "jump"}, 400), ({"action": "jump", "minutes": "x"}, 400),
                             ({"action": "back"}, 400), ({"action": "jump", "minutes": 5000}, 409)):
            self.assertEqual(self.post("game.clock", data).status_code, status, data)
        self.client.force_login(self.alice)
        self.assertEqual(self.post("game.clock", {"action": "run"}, role=f"team-{self.red.id}").status_code, 403)
        self.client.force_login(self.helpdesk)
        Game.objects.filter(id=self.game.id).update(own_clock=False)
        self.assertEqual(self.post("game.clock", {"action": "run"}).status_code, 409)

    def test_the_page_gets_the_clock(self):
        state = self.client.get(game_url(self, "game.state", role="helpdesk")).json()
        self.assertEqual(datetime.fromisoformat(state["clock"]["at"]), START)
        self.assertIsNone(state["clock"]["since"])
        self.assertContains(self.client.get(game_url(self, "game.view", role="helpdesk")), 'id="game-clock"')
        Game.objects.filter(id=self.game.id).update(own_clock=False)
        self.assertIsNone(self.client.get(game_url(self, "game.state", role="helpdesk")).json()["clock"])
        self.assertNotContains(self.client.get(game_url(self, "game.view", role="helpdesk")), 'id="game-clock"')


class PlannedMoveTests(ClockTestBase):
    def test_the_team_goes_there_when_the_clock_gets_there(self):
        self.assertEqual(self.plan(20).json()["event_type"], "move.plan")
        self.jump(19)
        self.assertFalse(TeamPosition.objects.exists())
        self.jump(30)
        position = TeamPosition.objects.get()
        self.assertEqual((position.team, position.created_at), (self.red, START + minutes(20)))
        self.assertEqual((position.latitude, position.longitude), (self.point.latitude, self.point.longitude))
        self.assertFalse(PlannedMove.objects.exists())
        event = GameAction.objects.get(event_type="team.position")
        self.assertEqual(event.event_content["route_point"], self.point.id)
        self.assertIn("planned", event.event_content)

    def test_only_for_a_time_to_come_in_a_game_with_a_clock(self):
        self.assertEqual(self.plan(0).status_code, 400)
        self.jump(30)
        self.assertEqual(self.plan(29).status_code, 400)
        for at in ("soon", "2030-06-01T12:00:00", "2030-13-01T12:00:00Z"):
            response = self.post("game.position", {"team": self.red.id, "route_point": self.point.id, "at": at})
            self.assertEqual(response.status_code, 400, at)
        Game.objects.filter(id=self.game.id).update(own_clock=False)
        self.assertEqual(self.plan(60).status_code, 400)

    def test_a_team_plans_and_sees_only_its_own(self):
        self.plan(20, self.blue)
        self.client.force_login(self.alice)
        role = f"team-{self.red.id}"
        response = self.post("game.position", {
            "route_point": self.point.id, "at": (START + minutes(5)).isoformat()}, role=role)
        self.assertEqual(response.json()["event_content"]["team"], self.red.id)
        planned = self.client.get(game_url(self, "game.state", role=role)).json()["planned_moves"]
        self.assertEqual([move["team"] for move in planned], [self.red.id])
        for event in GameAction.objects.filter(event_type="move.plan"):
            self.assertEqual(event.visible_to_team_id, event.event_content["team"])
        others = PlannedMove.objects.get(team=self.blue)
        self.assertEqual(self.client.post(game_url(self, "game.cancel_move", others.id, role=role)).status_code, 404)
        own = PlannedMove.objects.get(team=self.red)
        self.assertEqual(self.client.post(game_url(self, "game.cancel_move", own.id, role=role)).status_code, 200)
        self.assertEqual(PlannedMove.objects.get(), others)

    def test_spectators_plan_and_cancel_nothing(self):
        self.plan(20)
        spectator = User.objects.create_superuser("watcher", password="pw-watcher-123")
        self.client.force_login(spectator)
        move = PlannedMove.objects.get()
        url = game_url(self, "game.cancel_move", move.id, role="spectator")
        self.assertIn(self.client.post(url).status_code, (403, 404))
        self.assertTrue(PlannedMove.objects.exists())

    def test_a_team_plans_so_many_at_most(self):
        with mock.patch.object(moves, "MAX_PLANNED", 1):
            self.assertEqual(self.plan(20).status_code, 200)
            self.assertEqual(self.plan(30).status_code, 400)

    def test_arriving_where_it_is_already_still_ends_the_plan(self):
        self.post("game.position", {"team": self.red.id, "route_point": self.point.id})
        self.plan(20)
        self.jump(20)
        self.assertEqual(GameAction.objects.filter(event_type="team.position").count(), 2)


@skipUnless(shutil.which("node"), "replays with the page's own JavaScript, which needs Node")
class ClockReplayTests(test_timeline.ReplayTests):
    """The same replays (game/test_timeline.py) in a game whose clock stands still, so all happens at one moment."""

    def setUp(self):
        super().setUp()
        Game.objects.filter(id=self.game.id).update(
            simulated=True, own_clock=True, starts_at=START, ends_at=START + timedelta(hours=8))
        self.game.refresh_from_db()

    def test_planned_moves_and_jumps(self):
        for count, team in ((5, self.red), (9, self.blue), (90, self.blue)):
            moves.plan(self.game, team, None, self.point, START + minutes(count))
        moves.cancel(self.game, PlannedMove.objects.order_by("at").first().id, None)
        clock.jump(self.game, minutes(30))
        self.assert_replays()
