"""Game times are entered and shown in the local time of the game's map."""
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django import forms
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from bounties.models import BountyDrop, BountySettings
from game import rewards
from game.local_time import parse_times
from game.models import Game, GameAction, Team, TeamPosition
from maps.models import Map

AMS = ZoneInfo("Europe/Amsterdam")
NY = ZoneInfo("America/New_York")


class ParseTimesTests(TestCase):
    def test_any_separator_sorted_without_repeats(self):
        self.assertEqual(
            parse_times("15:00, 9.30;10h00  9:30\n1030 7"),
            [time(7), time(9, 30), time(10), time(10, 30), time(15)],
        )

    def test_empty(self):
        self.assertEqual(parse_times("  "), [])

    def test_rejects_non_times(self):
        for text in ("25:00", "10:75", "noon", "10:0"):
            with self.assertRaises(forms.ValidationError, msg=text):
                parse_times(text)


class MapTimezoneTests(TestCase):
    def test_defaults_to_amsterdam_and_validates(self):
        game_map = Map.objects.create(name="Map")
        self.assertEqual(game_map.zoneinfo, AMS)
        game_map.timezone = "Mars/Olympus"
        with self.assertRaises(ValidationError):
            game_map.full_clean()


class AdminLocalTimeBase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="NYC", timezone="America/New_York")
        self.game = Game.objects.create(name="Game", description="A game", map=self.map, claim_costs=[0],
            claim_mode=Game.ClaimMode.PROGRESSIVE, claim_capacity=1)
        self.client.force_login(User.objects.create_superuser("root", password="pw-root-123"))


class GameAdminTests(AdminLocalTimeBase):
    def form_data(self, **extra):
        response = self.client.get(reverse("admin:game_game_change", args=[self.game.id]))
        data = self.fields_of(response.context["adminform"].form)
        # The features' settings, inline (game/features.py).
        for inline in response.context["inline_admin_formsets"]:
            formset = inline.formset
            data.update(self.fields_of(formset.management_form))
            for form in formset.forms:
                data.update(self.fields_of(form))
        data.update(extra)
        return data

    @staticmethod
    def fields_of(form):
        data = {}
        for name, field in form.fields.items():
            value = form[name].value()
            if value is None or name.startswith("starts_at") or name.startswith("ends_at"):
                continue
            if isinstance(value, list):
                value = [str(v) for v in value]
            elif isinstance(field.widget, forms.CheckboxInput):
                if not value:
                    continue
            data[form.add_prefix(name)] = value
        return data

    def test_start_and_end_are_entered_in_the_maps_local_time(self):
        response = self.client.post(reverse("admin:game_game_change", args=[self.game.id]), self.form_data(
            starts_at_0="2026-07-01", starts_at_1="10:00:00", ends_at_0="2026-07-01", ends_at_1="18:00:00",
        ))
        self.assertEqual(response.status_code, 302, response.context and response.context["adminform"].form.errors)
        self.game.refresh_from_db()
        self.assertEqual(self.game.starts_at, datetime(2026, 7, 1, 14, 0, tzinfo=UTC))
        self.assertEqual(self.game.ends_at, datetime(2026, 7, 1, 22, 0, tzinfo=UTC))

    def test_feature_settings_are_edited_inline(self):
        response = self.client.post(reverse("admin:game_game_change", args=[self.game.id]), self.form_data(
            **{"bounties_settings-0-double_hits": "2"},
        ))
        self.assertEqual(response.status_code, 302, response.context and response.context["errors"])
        self.assertEqual(BountySettings.objects.get(game=self.game).double_hits, 2)

    def test_saving_keeps_the_helpdesks_pause(self):
        data = self.form_data(**{"initial-override": Game.Override.SCHEDULE})
        # The helpdesk pauses the game while the admin page is open.
        Game.objects.filter(id=self.game.id).update(override=Game.Override.INACTIVE)
        response = self.client.post(reverse("admin:game_game_change", args=[self.game.id]), data)
        self.assertEqual(response.status_code, 302)
        self.game.refresh_from_db()
        self.assertEqual(self.game.override, Game.Override.INACTIVE)

    def test_changing_the_override_tells_open_maps(self):
        data = self.form_data(**{"initial-override": Game.Override.SCHEDULE, "override": Game.Override.INACTIVE})
        self.client.post(reverse("admin:game_game_change", args=[self.game.id]), data)
        self.assertEqual(GameAction.objects.get(game=self.game, event_type="game.override").event_content,
                         {"override": Game.Override.INACTIVE})

    def test_claim_costs_are_checked(self):
        response = self.client.post(reverse("admin:game_game_change", args=[self.game.id]),
                                    self.form_data(claim_costs="cheap"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("claim_costs", response.context["adminform"].form.errors)

    def test_map_is_fixed_once_played(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        TeamPosition.objects.create(game=self.game, team=team, source="helpdesk", latitude=40.7, longitude=-74)
        form = self.client.get(reverse("admin:game_game_change", args=[self.game.id])).context["adminform"].form
        self.assertTrue(form.fields["map"].disabled)

    def test_shows_local_time_and_says_so(self):
        self.game.starts_at = datetime(2026, 7, 1, 14, 0, tzinfo=UTC)
        self.game.save()
        response = self.client.get(reverse("admin:game_game_change", args=[self.game.id]))
        self.assertContains(response, 'value="10:00:00"')
        self.assertContains(response, "local time (America/New_York)")
        changelist = self.client.get(reverse("admin:game_game_changelist"))
        self.assertContains(changelist, "2026-07-01 10:00 EDT")

    def test_closed_reason_uses_local_time(self):
        self.game.starts_at = datetime(2026, 7, 1, 14, 0, tzinfo=UTC)
        self.game.ends_at = self.game.starts_at + timedelta(hours=8)
        now = self.game.starts_at - timedelta(hours=1)
        self.assertEqual(self.game.closed_reason(now), "This game starts at 2026-07-01 10:00.")


class BountyDropAdminTests(AdminLocalTimeBase):
    def add(self, **data):
        data = {"game": self.game.id, "max_bounties": 3, "reward": "5", **data}
        return self.client.post(reverse("admin:bounties_bountydrop_add"), data)

    def test_one_drop_per_time_in_local_time_the_others_repeat_the_first(self):
        response = self.add(drop_date="2026-07-01", drop_times="15:00, 10:00 12:30")
        self.assertEqual(response.status_code, 302, response.content[:3000])
        drops = list(BountyDrop.objects.order_by("scheduled_at"))
        self.assertEqual(
            [d.scheduled_at for d in drops],
            [datetime(2026, 7, 1, h, m, tzinfo=NY) for h, m in ((10, 0), (12, 30), (15, 0))],
        )
        self.assertEqual({(d.max_bounties, rewards.coins_of(d.reward[0])) for d in drops}, {(3, 5)})
        self.assertEqual([d.repeat_of for d in drops], [None, drops[0], drops[0]])
        page = self.client.get(reverse("admin:bounties_bountydrop_change", args=[drops[0].id]))
        self.assertContains(page, "2026-07-01 12:30 EDT, 2026-07-01 15:00 EDT")

    def test_repeating_with_several_times(self):
        new = BountyDrop.objects.create(game=self.game, max_bounties=4)
        self.add(drop_date="2026-07-01", drop_times="10:00, 11:00", repeat_of=new.id, max_bounties="")
        first, second = BountyDrop.objects.exclude(pk=new.pk).order_by("scheduled_at")
        self.assertEqual((first.repeat_of, second.repeat_of), (new, first))
        self.assertEqual(second.source_drop(), new)

    def test_cannot_repeat_a_drop_of_another_game(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        new = BountyDrop.objects.create(game=other, max_bounties=4)
        self.assertContains(self.add(repeat_of=new.id), "only repeat a drop of the same game")

    def test_without_date_and_times_drops_by_hand(self):
        self.assertEqual(self.add().status_code, 302)
        self.assertIsNone(BountyDrop.objects.get().scheduled_at)

    def test_date_and_times_need_each_other(self):
        self.assertContains(self.add(drop_date="2026-07-01"), "Say at what time on this day")
        self.assertContains(self.add(drop_times="10:00"), "Choose the day for these times")
        self.assertContains(self.add(drop_date="2026-07-01", drop_times="10:99"), "is not a time")
        self.assertFalse(BountyDrop.objects.exists())

    def test_change_shows_and_keeps_one_local_time(self):
        drop = BountyDrop.objects.create(
            game=self.game, max_bounties=3, scheduled_at=datetime(2026, 7, 1, 10, 0, tzinfo=NY),
        )
        url = reverse("admin:bounties_bountydrop_change", args=[drop.id])
        page = self.client.get(url)
        self.assertContains(page, 'value="2026-07-01"')
        self.assertContains(page, 'value="10:00"')
        data = {"game": self.game.id, "max_bounties": 3, "reward": "", "drop_date": "2026-07-02"}
        self.assertContains(self.client.post(url, {**data, "drop_times": "10:00, 11:00"}), "A drop has one time")
        self.assertEqual(self.client.post(url, {**data, "drop_times": "11:00"}).status_code, 302)
        drop.refresh_from_db()
        self.assertEqual(drop.scheduled_at, datetime(2026, 7, 2, 11, 0, tzinfo=NY))
        changelist = self.client.get(reverse("admin:bounties_bountydrop_changelist"))
        self.assertContains(changelist, "2026-07-02 11:00 EDT")

    def test_a_drop_that_ran_keeps_its_time(self):
        when = datetime(2026, 7, 1, 10, 0, tzinfo=NY)
        drop = BountyDrop.objects.create(game=self.game, max_bounties=3, scheduled_at=when, executed_at=when)
        url = reverse("admin:bounties_bountydrop_change", args=[drop.id])
        self.assertContains(self.client.get(url), "2026-07-01 10:00 EDT")
        self.client.post(url, {})
        drop.refresh_from_db()
        self.assertEqual(drop.scheduled_at, when)


class DaylightSavingTests(TestCase):
    def test_a_time_the_clocks_skip_is_refused(self):
        from game.local_time import local_datetime
        with self.assertRaisesMessage(forms.ValidationError, "the clocks go forward"):
            local_datetime(datetime(2026, 3, 29, 2, 30), AMS)

    def test_other_times_are_taken_as_local(self):
        from game.local_time import local_datetime
        self.assertEqual(local_datetime(datetime(2026, 3, 29, 3, 30), AMS), datetime(2026, 3, 29, 1, 30, tzinfo=UTC))
        # When the clocks go back, the first 02:30 is meant.
        # (Python never calls an ambiguous time equal to one in another zone, so compare in UTC.)
        self.assertEqual(local_datetime(datetime(2026, 10, 25, 2, 30), AMS).astimezone(UTC),
                         datetime(2026, 10, 25, 0, 30, tzinfo=UTC))
