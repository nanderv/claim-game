"""Challenges with a time limit (challenges/time_limits.py), and the reshuffle that brings back
those nobody completed (challenges/play.py `_shuffle`)."""
import random
import threading
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from challenges.forms import ChallengeForm
from challenges.models import Challenge, ChallengeAttempt, ChallengeReport, ChallengeSettings
from challenges.play import (
    award_challenge,
    close_challenge,
    count_failure,
    drop_challenges,
    drop_events,
    refill,
    remove_award,
    reopen_challenge,
    returnable_challenges,
)
from challenges.test_reports import ReportTestBase
from challenges.time_limits import run_due, save_details
from game.copying import copy_game
from game.models import Game, GameAction, Team
from game.resetting import reset_game
from game.rewards import coins_formula
from game.testing import game_url, set_feature_settings
from maps.models import Map


def minutes(count):
    return timedelta(minutes=count)


class TimeLimitTestBase(ReportTestBase):
    """`self.challenge` is open with 20 minutes on its clock since `self.now`."""

    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.set(time_limit=20, expires_at=self.now + minutes(20))
        GameAction.objects.filter(event_type="challenge.spawn").delete()  # count only what a test drops

    def set(self, challenge=None, **values):
        Challenge.objects.filter(id=(challenge or self.challenge).id).update(**values)
        self.challenge.refresh_from_db()

    def settings(self, **values):
        set_feature_settings(self.game, ChallengeSettings, **values)

    def add(self, count, **values):
        return [Challenge.objects.create(game=self.game, name=f"New {i}", reward=coins_formula(1), **values)
                for i in range(count)]

    def tick(self, after):
        """What the scheduler does that many minutes after the challenge dropped."""
        closed = run_due(self.now + minutes(after))
        self.challenge.refresh_from_db()
        return closed

    def events(self, event_type):
        return [a.event_content for a in GameAction.objects.filter(game=self.game, event_type=event_type).order_by("id")]


class ExpiryTests(TimeLimitTestBase):
    def test_it_closes_when_its_time_is_up_and_not_before(self):
        self.assertEqual(self.tick(19), 0)
        self.assertEqual(self.challenge.status, "open")
        self.assertEqual(self.tick(20), 1)
        self.assertEqual((self.challenge.status, self.challenge.timed_out), ("closed", True))
        [event] = self.events("challenge.close")
        self.assertTrue(event["expired"])
        self.assertEqual(self.tick(21), 0)
        self.assertEqual(len(self.events("challenge.close")), 1)

    def test_one_without_a_limit_stays(self):
        self.set(time_limit=None, expires_at=None)
        self.assertEqual(self.tick(10_000), 0)
        self.assertEqual(self.challenge.status, "open")

    def test_dropping_starts_the_clock(self):
        [new] = self.add(1, time_limit=5)
        drop_challenges(self.game, 1)
        new.refresh_from_db()
        self.assertEqual(new.expires_at, new.dropped_at + minutes(5))
        [spawned] = self.events("challenge.spawn")[-1]["challenges"]
        self.assertEqual(spawned["expires_at"], new.expires_at.isoformat())

    def test_a_won_challenge_does_not_run_out(self):
        award_challenge(self.challenge.id, self.game, self.red, self.desk)
        self.assertEqual(self.tick(30), 0)
        self.assertEqual(self.challenge.status, "won")

    def test_with_several_teams_it_closes_for_the_others(self):
        self.settings(multi_team=True)
        award_challenge(self.challenge.id, self.game, self.red, self.desk)
        self.assertEqual(self.tick(20), 1)
        self.assertEqual(self.challenge.status, "closed")

    def test_teams_are_too_late_before_the_scheduler_comes_by(self):
        self.settings(one_team_at_a_time=True)
        self.set(expires_at=timezone.now() - timedelta(seconds=1))
        self.client.force_login(self.alice)
        for call in ("challenges.start_attempt", "challenges.report"):
            response = self.client.post(game_url(self, call, self.challenge.id))
            self.assertEqual(response.status_code, 409, call)
            self.assertIn("Time ran out", response.json()["error"])

    def test_a_report_after_it_closed_says_why(self):
        self.tick(20)
        self.assertIn("Time ran out", self.report(self.alice).json()["error"])

    def test_a_report_on_time_can_still_be_approved(self):
        self.report(self.alice)
        self.tick(20)
        report = ChallengeReport.objects.get()
        self.assertEqual(report.status, ChallengeReport.Status.OPEN)
        self.assertEqual(self.helpdesk("approve", report).status_code, 200)
        self.assertEqual(self.challenge.completed_team_ids(), [self.red.id])

    def test_an_attempt_ends_without_counting_a_failure(self):
        self.settings(one_team_at_a_time=True, retry_failed=False)
        self.client.force_login(self.alice)
        self.client.post(game_url(self, "challenges.start_attempt", self.challenge.id))
        self.tick(20)
        self.assertEqual(ChallengeAttempt.objects.get().end, ChallengeAttempt.End.CLOSED)
        self.assertEqual(self.challenge.failures, 0)

    def test_reopening_gives_all_of_its_time_again(self):
        self.tick(20)
        event = reopen_challenge(self.challenge.id, self.game, self.desk)
        self.challenge.refresh_from_db()
        self.assertEqual((self.challenge.status, self.challenge.timed_out), ("open", False))
        self.assertGreater(self.challenge.expires_at, timezone.now() + minutes(19))
        self.assertEqual(event.event_content["expires_at"], self.challenge.expires_at.isoformat())

    def test_one_the_helpdesk_closed_did_not_time_out(self):
        close_challenge(self.challenge.id, self.game, self.desk)
        self.assertEqual(self.tick(30), 0)
        self.assertFalse(self.challenge.timed_out)

    def test_one_game_that_fails_does_not_stop_the_others(self):
        other = Game.objects.create(name="Other", description="", map=self.game.map, simulated=True)
        late = Challenge.objects.create(game=other, name="Late", time_limit=1, dropped_at=self.now,
                                        expires_at=self.now)
        from challenges import time_limits
        real = time_limits.run_game

        def run_game(game, now):
            if game == self.game:
                raise RuntimeError("broken")
            return real(game, now)

        with mock.patch("challenges.time_limits.run_game", run_game), self.assertLogs("challenges.time_limits", "ERROR"):
            self.assertEqual(self.tick(30), 1)
        late.refresh_from_db()
        self.assertTrue(late.timed_out)

    def test_the_command_runs_it(self):
        self.set(expires_at=self.now)
        for command in ("run_due_work", "run_bounty_drops"):
            call_command(command, once=True)
        self.challenge.refresh_from_db()
        self.assertTrue(self.challenge.timed_out)


class ClockTests(TimeLimitTestBase):
    """The clock only runs while players can play."""

    def live(self, **values):
        Game.objects.filter(id=self.game.id).update(simulated=False, **values)
        self.game.refresh_from_db()

    def test_a_pause_does_not_take_time(self):
        self.live(override=Game.Override.ACTIVE)
        self.live(override=Game.Override.INACTIVE)
        self.tick(5)
        self.assertEqual((self.challenge.expires_at, self.challenge.time_left_seconds), (None, 15 * 60))
        self.assertEqual(self.tick(60), 0)
        self.live(override=Game.Override.ACTIVE)
        self.tick(65)
        self.assertEqual(self.challenge.expires_at, self.now + minutes(80))
        self.assertEqual(len(self.events("challenge.clock")), 2)
        self.assertEqual(self.tick(79), 0)
        self.assertEqual(self.tick(80), 1)

    def test_one_dropped_before_the_start_starts_with_the_game(self):
        self.live(starts_at=self.now + minutes(60), ends_at=self.now + minutes(300))
        [new] = self.add(1, time_limit=10)
        drop_challenges(self.game, 1)
        new.refresh_from_db()
        self.assertIsNone(new.expires_at)
        self.tick(30)
        new.refresh_from_db()
        self.assertIsNone(new.expires_at)
        self.tick(60)
        new.refresh_from_db()
        self.assertEqual(new.expires_at, self.now + minutes(70))

    def test_it_stands_still_once_the_game_is_over(self):
        self.live(starts_at=self.now - minutes(60), ends_at=self.now + minutes(10))
        self.assertEqual(self.tick(30), 0)
        self.assertEqual(self.challenge.status, "open")

    def test_it_stands_still_while_challenges_are_off(self):
        self.settings(enabled=False)
        self.assertEqual(self.tick(30), 0)
        self.assertIsNone(self.challenge.expires_at)


class EditTests(TimeLimitTestBase):
    def edit(self, challenge=None, **values):
        challenge = challenge or Challenge.objects.get(id=self.challenge.id)
        data = {"name": challenge.name, "type": challenge.type, "reward": "[]", "time_limit": challenge.time_limit or ""}
        form = ChallengeForm({**data, **values}, instance=challenge, game=self.game)
        self.assertTrue(form.is_valid(), form.errors)
        save_details(form.save(commit=False))
        self.challenge.refresh_from_db()

    def test_another_limit_moves_the_deadline(self):
        self.edit(time_limit=30)
        self.assertEqual(self.challenge.expires_at, self.now + minutes(30))
        self.edit(time_limit=10)
        self.assertEqual(self.challenge.expires_at, self.now + minutes(10))

    def test_it_moves_what_a_stopped_clock_has_left(self):
        self.set(expires_at=None, time_left_seconds=600)
        self.edit(time_limit=25)
        self.assertEqual(self.challenge.time_left_seconds, 900)

    def test_no_limit_clears_it_and_a_new_one_counts_from_now(self):
        self.edit(time_limit="")
        self.assertIsNone(self.challenge.expires_at)
        self.edit(time_limit=5)
        self.assertGreater(self.challenge.expires_at, timezone.now() + minutes(4))

    def test_other_edits_leave_the_deadline(self):
        self.edit(name="Renamed")
        self.assertEqual((self.challenge.name, self.challenge.expires_at), ("Renamed", self.now + minutes(20)))

    def test_an_edit_does_not_reopen_one_that_closed_meanwhile(self):
        read_before = Challenge.objects.get(id=self.challenge.id)
        self.tick(20)
        self.edit(read_before, name="Renamed", time_limit=60)
        self.assertEqual((self.challenge.name, self.challenge.status, self.challenge.timed_out),
                         ("Renamed", "closed", True))

    def test_the_limit_is_at_least_a_minute(self):
        form = ChallengeForm({"name": "X", "reward": "[]", "time_limit": 0}, game=self.game)
        self.assertIn("time_limit", form.errors)

    def test_a_copy_keeps_the_limit_and_a_reset_clears_the_clock(self):
        self.settings(dealt=3, replace_expired=True, reshuffle_percent=75)
        self.tick(20)
        copy = copy_game(self.game, name="Copy")
        self.assertEqual(copy.challenges.get(name=self.challenge.name).time_limit, 20)
        settings = ChallengeSettings.objects.get(game=copy)
        self.assertEqual((settings.replace_expired, settings.reshuffle_percent, settings.dealt), (True, 75, 0))
        reset_game(self.game)
        self.challenge.refresh_from_db()
        self.assertEqual((self.challenge.status, self.challenge.timed_out, self.challenge.expires_at),
                         ("waiting", False, None))
        self.assertEqual(ChallengeSettings.objects.get(game=self.game).dealt, 0)


class ReplaceTests(TimeLimitTestBase):
    def open_names(self):
        return sorted(c.name for c in Challenge.objects.filter(game=self.game) if c.is_open)

    def test_only_when_the_game_says_so(self):
        self.add(2)
        self.tick(20)
        self.assertEqual(self.open_names(), [])

    def test_another_takes_its_place(self):
        self.settings(replace_expired=True)
        self.add(3)
        self.tick(20)
        self.assertEqual(len(self.open_names()), 1)
        [event] = self.events("challenge.spawn")
        self.assertEqual(event["replaces"], [self.challenge.id])
        self.assertNotIn("refill", event)

    def test_several_at_once_in_one_drop(self):
        self.settings(replace_expired=True)
        self.add(2, time_limit=20, dropped_at=self.now, expires_at=self.now + minutes(20))
        waiting = self.add(5)
        self.assertEqual(self.tick(20), 3)
        self.assertEqual(Challenge.objects.filter(id__in=[c.id for c in waiting], dropped_at__isnull=False).count(), 3)
        self.assertEqual(len(self.events("challenge.spawn")), 1)

    def test_up_to_the_most_open_at_once(self):
        self.settings(replace_expired=True, max_open=2)
        self.add(2, dropped_at=self.now)
        self.add(2)
        self.tick(20)
        self.assertEqual(len(self.open_names()), 2)
        self.assertEqual(self.events("challenge.spawn"), [])

    def test_with_several_teams_per_challenge(self):
        self.settings(replace_expired=True, multi_team=True)
        self.add(1)
        self.tick(20)
        self.assertEqual(self.open_names(), ["New 0"])

    def test_it_only_closes_when_none_are_left(self):
        self.settings(replace_expired=True)
        self.tick(20)
        self.assertEqual(self.open_names(), [])
        self.assertEqual(self.events("challenge.spawn"), [])


class ReshuffleTests(TimeLimitTestBase):
    """The shoe has `self.challenge` dealt, and what a test adds."""

    def setUp(self):
        super().setUp()
        self.settings(reshuffle_percent=50, dealt=1)

    def dealt(self):
        return ChallengeSettings.objects.get(game=self.game).dealt

    def shuffled(self):
        return [event["challenges"] for event in self.events("challenge.shuffle")]

    def test_the_drop_after_the_cut_card_reshuffles(self):
        self.add(3)
        self.tick(20)
        drop_challenges(self.game, 1)  # 2 of 4: the cut card comes out, this drop finishes first
        self.assertEqual((self.shuffled(), self.dealt()), ([], 2))
        drop_challenges(self.game, 1)
        self.assertEqual((self.shuffled(), self.dealt()), ([[self.challenge.id]], 1))

    def test_a_drop_past_the_cut_card_finishes_from_the_same_shoe(self):
        self.add(4)
        self.tick(20)
        drop_challenges(self.game, 4)
        self.assertEqual((self.shuffled(), self.dealt()), ([], 5))

    def test_an_empty_shoe_reshuffles_during_the_drop(self):
        self.settings(reshuffle_percent=100)
        [new] = self.add(1)
        self.tick(20)
        chosen, events = drop_events(self.game, 2)
        self.assertEqual({c.id for c in chosen}, {new.id, self.challenge.id})
        self.assertEqual([e.event_type for e in events], ["challenge.shuffle", "challenge.spawn"])
        self.assertEqual(self.dealt(), 1)

    def test_never_without_the_setting(self):
        self.settings(reshuffle_percent=None)
        self.tick(20)
        self.assertEqual(drop_challenges(self.game, 1)[0], [])

    def test_which_come_back(self):
        won, reported, desk_closed, open_one = self.add(4, dropped_at=self.now)
        for challenge in (won, reported):
            self.set(challenge, time_limit=20, expires_at=self.now + minutes(20))
        ChallengeReport.objects.create(game=self.game, challenge=reported, team=self.red)
        close_challenge(desk_closed.id, self.game)
        self.tick(20)
        award_challenge(won.id, self.game, self.red, self.desk)
        self.assertEqual(list(returnable_challenges(self.game)), [self.challenge])
        # Once the helpdesk turned the report down it can come back; so can one whose award was a mistake.
        ChallengeReport.objects.update(status=ChallengeReport.Status.REJECTED)
        remove_award(won.id, self.game, self.red, self.desk)
        self.assertEqual({c.id for c in returnable_challenges(self.game)}, {self.challenge.id, won.id, reported.id})

    def test_not_one_a_team_completed_with_several_teams_per_challenge(self):
        self.settings(multi_team=True)
        award_challenge(self.challenge.id, self.game, self.red, self.desk)
        self.tick(20)
        self.assertFalse(returnable_challenges(self.game).exists())

    def test_it_comes_back_with_its_failures_but_nobody_locked_out_or_trying(self):
        self.settings(one_team_at_a_time=True, retry_failed=False)
        self.client.force_login(self.alice)
        self.client.post(game_url(self, "challenges.start_attempt", self.challenge.id))
        self.client.post(game_url(self, "challenges.stop_attempt", self.challenge.id))
        ChallengeReport.objects.create(game=self.game, challenge=self.challenge, team=self.blue, locks_out=True,
                                       status=ChallengeReport.Status.REJECTED)
        count_failure(self.challenge)
        self.assertEqual(self.client.post(game_url(self, "challenges.start_attempt", self.challenge.id)).status_code, 409)
        raised = self.challenge.current_reward
        self.tick(20)
        drop_challenges(self.game, 1)
        self.challenge.refresh_from_db()
        self.assertEqual((self.challenge.status, self.challenge.failures), ("open", 2))
        self.assertEqual(self.challenge.current_reward, raised)
        self.assertGreater(self.challenge.expires_at, timezone.now() + minutes(19))
        self.assertFalse(ChallengeAttempt.objects.exists())
        self.assertFalse(ChallengeReport.objects.exists())
        for user in (self.alice, self.bob):
            self.assertEqual(self.report(user).status_code, 200)
            self.helpdesk("reject", ChallengeReport.objects.get(status=""), lock_out="0")

    def test_one_out_of_time_is_not_its_own_replacement_while_others_are_left(self):
        self.settings(replace_expired=True, dealt=5)
        old = self.add(1, dropped_at=self.now, closed_at=self.now, timed_out=True)[0]
        self.tick(20)
        self.assertEqual(self.shuffled(), [[old.id]])
        old.refresh_from_db()
        self.assertEqual((old.status, self.challenge.status), ("open", "closed"))

    def test_it_is_when_nothing_else_is_left(self):
        self.settings(replace_expired=True)
        self.tick(20)
        self.assertEqual((self.challenge.status, self.challenge.timed_out), ("open", False))

    def test_a_refill_finds_the_ones_that_can_come_back(self):
        self.settings(refill_count=1)
        self.tick(20)
        self.assertEqual([e.event_type for e in refill(self.game)], ["challenge.shuffle", "challenge.spawn"])

    def test_the_helpdesk_gets_the_reshuffle_with_its_drop(self):
        self.tick(20)
        self.client.force_login(self.desk)
        result = self.client.post(game_url(self, "challenges.drop"), {"count": 1}).json()
        self.assertEqual([e["event_type"] for e in result["events"]], ["challenge.shuffle", "challenge.spawn"])
        self.assertEqual((result["dropped"], result["challenges_left"]), (1, 0))

    def test_only_the_helpdesk_sees_how_the_shoe_stands(self):
        state = self.state(self.desk)
        self.assertEqual((state["challenge_reshuffle_percent"], state["challenges_dealt"]), (50, 1))
        state = self.state(self.alice)
        self.assertEqual((state["challenge_reshuffle_percent"], state["challenges_dealt"]), (None, 0))

    def test_a_long_game_keeps_dealing(self):
        """Forty challenges that all run out: the board stays full, from one shoe after another."""
        self.settings(replace_expired=True, reshuffle_percent=75, dealt=0)
        Challenge.objects.filter(game=self.game).delete()
        self.add(40, time_limit=20)
        drop_challenges(self.game, 6, rng=random.Random(1))
        for _ in range(12):
            Challenge.objects.filter(game=self.game, expires_at__isnull=False).update(expires_at=self.now)
            self.assertEqual(run_due(self.now), 6)
            self.assertEqual(Challenge.objects.filter(game=self.game, dropped_at__isnull=False,
                                                      closed_at__isnull=True).count(), 6)
        self.assertGreaterEqual(len(self.shuffled()), 2)


class LockTests(TransactionTestCase):
    """Schedulers, drops and awards at the same time."""

    def setUp(self):
        self.game = Game.objects.create(name="Game", description="", map=Map.objects.create(name="Map"), simulated=True)
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.now = timezone.now()
        set_feature_settings(self.game, ChallengeSettings, replace_expired=True, reshuffle_percent=100)

    def add(self, **values):
        return Challenge.objects.create(game=self.game, name="C", reward=coins_formula(1), time_limit=20, **values)

    def in_thread(self, call):
        errors = []

        def run():
            try:
                call()
            except Exception as error:
                errors.append(error)
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        return thread, errors

    def test_two_schedulers_close_and_replace_once(self):
        for _ in range(3):
            self.add(dropped_at=self.now, expires_at=self.now)
        for _ in range(6):
            self.add()
        running = [self.in_thread(lambda: run_due(self.now)) for _ in range(2)]
        for thread, errors in running:
            thread.join(20)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
        self.assertEqual(GameAction.objects.filter(event_type="challenge.close").count(), 3)
        self.assertEqual(Challenge.objects.filter(dropped_at__isnull=False, closed_at__isnull=True).count(), 3)

    def test_one_being_handled_is_left_for_later(self):
        busy = self.add(dropped_at=self.now, expires_at=self.now)
        with transaction.atomic():
            Challenge.objects.select_for_update().get(id=busy.id)
            thread, errors = self.in_thread(lambda: run_due(self.now))
            thread.join(20)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        busy.refresh_from_db()
        self.assertEqual(busy.status, "open")
        run_due(self.now)
        self.assertEqual(GameAction.objects.filter(event_type="challenge.close").count(), 1)

    def test_a_reshuffle_does_not_wait_for_an_award(self):
        """An award holds its challenge and then waits for the game, which a drop holds."""
        late = self.add(dropped_at=self.now, closed_at=self.now, timed_out=True)
        with transaction.atomic():
            Challenge.objects.select_for_update().get(id=late.id)
            thread, errors = self.in_thread(lambda: drop_challenges(self.game, 1))
            thread.join(20)
            self.assertFalse(thread.is_alive())
            award_challenge(late.id, self.game, self.red)
        self.assertEqual(errors, [])
        late.refresh_from_db()
        self.assertEqual(late.status, "closed")
