"""How challenges plug into a game (game/features.py)."""
from django import forms
from django.urls import reverse

from challenges import google_sheets, time_limits
from challenges.forms import ChallengeSettingsForm
from challenges.models import (
    Challenge,
    ChallengeAttempt,
    ChallengeCompletion,
    ChallengeReport,
    ChallengeSettings,
)
from challenges.play import challenges_left, dropped_challenges, open_challenges
from game import places
from game.features import GameFeature
from game.tracking import Marker


class ChallengesFeature(GameFeature):
    """What challenges add to a game, as the game core asks for it (game/features.py)."""
    title = "Challenges"
    marker_kinds = ("challenge",)
    settings_model = ChallengeSettings
    settings_form_class = ChallengeSettingsForm

    def markers(self, game):
        return [
            Marker("challenge", c["id"], c["latitude"], c["longitude"], c["name"])
            for c in open_challenges(game).filter(latitude__isnull=False)
            .values("id", "latitude", "longitude", "name")
        ]

    def team_played(self, team):
        # Awards point at the team: deleting it would open the challenge again
        # without open maps hearing of it.
        return ChallengeCompletion.objects.filter(team=team).exists() \
            or ChallengeReport.objects.filter(team=team).exists() \
            or ChallengeAttempt.objects.filter(team=team).exists()

    def page_config(self, game, base_url, args):
        return {
            # Award URLs are <challengeBaseUrl><challenge id>/award, remove-award URLs
            # <challengeBaseUrl><challenge id>/remove-award, close URLs
            # <challengeBaseUrl><challenge id>/close (reopen=1 to reopen); teams report
            # one done at <challengeBaseUrl><challenge id>/report, start trying one at
            # <challengeBaseUrl><challenge id>/attempt, and give up (the helpdesk: stop it)
            # at <challengeBaseUrl><challenge id>/attempt/stop
            "dropChallengesUrl": reverse("challenges.drop", args=args),
            "challengeBaseUrl": base_url + "challenge/",
            # The helpdesk approves, rejects or undoes a report at <challengeReportBaseUrl><report id>/approve
            # (or /reject, /undo).
            "challengeReportBaseUrl": base_url + "challenge-report/",
            # The helpdesk marks a start from its inbox as fine at <challengeStartBaseUrl><attempt id>/approve.
            "challengeStartBaseUrl": base_url + "challenge-start/",
        }

    def state(self, game, role):
        settings = ChallengeSettings.of(game)
        reports = ChallengeReport.objects.none()
        if role.is_helpdesk:
            reports = ChallengeReport.objects.filter(game=game)
        elif role.team is not None:
            reports = ChallengeReport.objects.filter(game=game, team=role.team)
        to_check = ChallengeAttempt.objects.none()
        if role.is_helpdesk and settings.one_team_at_a_time:
            to_check = ChallengeAttempt.objects.filter(challenge__game=game, needs_check=True)
        return {
            # The open challenges in full (those with a location are on the map),
            # and every dropped challenge (open or won) in short, for the list.
            # Challenges that did not drop stay secret: only the setup pages list them.
            "challenges": [c.to_dict() for c in open_challenges(game)],
            "challenge_list": [c.summary_dict() for c in dropped_challenges(game)],
            # Helpdesk: how many challenges can still drop.
            "challenges_left": challenges_left(game) if role.is_helpdesk else 0,
            # Helpdesk: how many "Drop challenges" offers while none dropped yet.
            "challenge_start_count": settings.start_count if role.is_helpdesk else 0,
            # Helpdesk: when the challenges that ran out of time can drop again (challenges/play.py `_shuffle`).
            "challenge_reshuffle_percent": settings.reshuffle_percent if role.is_helpdesk else None,
            "challenges_dealt": settings.dealt if role.is_helpdesk else 0,
            # Whether a team may retry a challenge it failed: what the reject dialog starts from.
            "challenge_retry_failed": settings.retry_failed,
            # Whether teams report challenges they did (challenges/reports.py), and the reports
            # waiting for the helpdesk: every team's for its inbox, a team's own for its map.
            "challenge_team_reports": settings.team_reports,
            # Whether several teams can do a challenge: else reports of one compete (helpdesk-inbox.js).
            "challenge_multi_team": settings.multi_team,
            # Whether teams start an attempt before trying a challenge, one team at a time
            # (challenges/attempts.py); the list's `attempt` says who is trying it.
            "challenge_one_at_a_time": settings.one_team_at_a_time,
            # How near a team must be to start one without a warning (0: anywhere), and for the
            # helpdesk's inbox the ones that were started further away.
            "challenge_start_distance_m": settings.start_distance_m,
            "challenge_start_flags": [a.check_dict() for a in to_check.select_related("challenge")
                                      .order_by("started_at", "id")],
            "challenge_reports": [r.to_dict() for r in reports.filter(status=ChallengeReport.Status.OPEN)
                                  .select_related("challenge").order_by("created_at", "id")],
        }

    def setup_section(self, game):
        return {
            "template": "challenges/setup_section.html",
            "settings": ChallengeSettings.of(game),
            "count": game.challenges.count(),
            "dropped": game.challenges.filter(dropped_at__isnull=False).count(),
            "sheets_configured": google_sheets.is_configured(),
        }

    def copy_fields(self, source):
        count = Challenge.objects.filter(game=source).count()
        return {
            "challenges": forms.BooleanField(
                required=False, initial=True, label="Copy the challenges",
                help_text=f"{count} challenge{'' if count == 1 else 's'}. With their names, descriptions, "
                          "rewards and locations. None of them have dropped.",
            ),
        }

    def copy(self, source, game, options):
        if not options.get("challenges", True):
            return
        Challenge.objects.bulk_create(
            Challenge(game=game, code=c.code, name=c.name, type=c.type, description=c.description,
                      latitude=c.latitude, longitude=c.longitude, reward=c.reward,
                      reward_text=c.reward_text, auto_approve=c.auto_approve,
                      time_limit=c.time_limit)
            for c in Challenge.objects.filter(game=source).order_by("id")
        )

    def copy_rewards(self, game, translate):
        for challenge in Challenge.objects.filter(game=game).exclude(reward=[]):
            challenge.reward = translate(challenge.reward)
            challenge.save(update_fields=["reward"])

    def place_keys(self, game):
        seen, collect = places.collect()
        for reward in Challenge.objects.filter(game=game).values_list("reward", flat=True):
            places.map_formula(reward, collect)
        return seen

    def convert_places(self, game, convert):
        self.copy_rewards(game, lambda formula: places.map_formula(formula, convert))

    def lock_for_reset(self, game):
        list(Challenge.objects.select_for_update().filter(game=game).order_by("id").values_list("id"))

    def reset(self, game):
        """Every challenge that dropped or was won can drop again, and every report and attempt goes."""
        ChallengeReport.objects.filter(game=game).delete()
        ChallengeAttempt.objects.filter(challenge__game=game).delete()
        ChallengeCompletion.objects.filter(challenge__game=game).delete()
        Challenge.objects.filter(game=game).update(
            dropped_at=None, closed_at=None, failures=0, expires_at=None, time_left_seconds=None, timed_out=False)
        ChallengeSettings.objects.filter(game=game).update(dealt=0)

    def run_due(self):
        time_limits.run_due()

    def next_due(self, game, after):
        return time_limits.next_due(game, after)

    def run_due_in(self, game):
        time_limits.run_game(game, game.now())
