"""The challenges' calls: the helpdesk's on the map page (drop, award, remove an
award, close, stop an attempt, and the reports in its inbox), a team's report
that it did one, a team starting or giving up an attempt,
and the setup pages' editor and Google Sheet buttons."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from challenges import attempts, google_sheets, play, reports, sheets
from challenges.forms import ChallengeForm
from challenges.google_sheets import SheetsError
from challenges.models import MAX_TIME_LIMIT, Challenge, ChallengeSettings
from game import rewards
from game.coins import AtCoinLimit
from game.models import Game
from game.setup_views import edit_url, setup_required
from game.views import (
    closed_error,
    error_response,
    game_action_to_dict,
    get_game_and_role,
    helpdesk_team,
    is_id,
)


@login_required
@require_POST
def drop_challenges_now(request, game_id, role):
    """The helpdesk drops `count=<n>` challenges, picked at random
    from those that did not drop yet (challenges/play.py). Returns the
    `challenge.spawn` event, with how many dropped and how many are left, and every event in
    `events` (a reshuffle comes before it)."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can drop challenges.", 403)
    try:
        count = int(request.POST.get("count", ""))
    except ValueError:
        return error_response("Give a whole number of challenges.", 400)
    if count < 1:
        return error_response("Drop at least one challenge.", 400)
    dropped, events = play.drop_events(game, count, request.user)
    return JsonResponse({**game_action_to_dict(events[-1]), "dropped": len(dropped),
                         "events": [game_action_to_dict(event) for event in events],
                         "challenges_left": play.challenges_left(game)})


def _award_params(request, game: Game):
    """What the helpdesk gives with an award: `option=<index>` (empty: the team picks) and, for a
    variable challenge, `reward=<formula>` (JSON or words, game/rewards.py; empty: nothing).
    Returns `(option, reward or None, error response)`."""
    option = request.POST.get("option", "").strip()
    if option and not is_id(option):
        return None, None, error_response("Pick one of the challenge's rewards.", 400)
    reward = None
    if "reward" in request.POST:
        try:
            reward = rewards.clean(request.POST["reward"].strip() or [], game)
        except ValidationError as error:
            return None, None, error_response(error.messages[0], 400)
    return int(option) if option else None, reward, None


@login_required
@require_POST
def award_challenge(request, game_id, challenge_id, role):
    """The helpdesk gives an open challenge to a team (`team=<id>`): its reward formula
    (game/rewards.py), with `option=<index>` the option the helpdesk picked for the team (empty: the
    team picks), or for a variable challenge the `reward=<formula>` the helpdesk sets.
    Everyone sees who won it and what they got."""
    game, role = get_game_and_role(request, game_id, role)
    team, error = helpdesk_team(request, game, role)
    if error:
        return error
    option, reward, error = _award_params(request, game)
    if error:
        return error
    if not is_id(challenge_id):
        return error_response("That challenge is not open in this game.", 404)
    try:
        action = play.award_challenge(int(challenge_id), game, team, request.user, option=option, reward=reward)
    except play.ChallengeError as e:
        return error_response(str(e), 404)
    except AtCoinLimit as limit:
        return error_response(limit.message(game, "challenges"), 409)
    return JsonResponse(game_action_to_dict(action))


def _events_response(events) -> JsonResponse:
    return JsonResponse({"events": [game_action_to_dict(event) for event in events]})


@login_required
@require_POST
def report_challenge(request, game_id, challenge_id, role):
    """A team says it did an open challenge (`note=<text>`, optional, for the helpdesk).

    Only in a team's role, while the game is open, and when teams report
    challenges in the game. The report waits in the helpdesk inbox
    (challenges/reports.py). Returns {"events": [...]}: the report, after the award when the
    challenge pays its fixed reward at once."""
    game, role = get_game_and_role(request, game_id, role)
    if role.team is None:
        return error_response("Only a team can report a challenge.", 403)
    error = closed_error(game, False)
    if error:
        return error
    try:
        events = reports.submit(game, int(challenge_id), role.team, request.user, request.POST.get("note", ""))
    except reports.ReportError as error:
        return error_response(error.message, error.status)
    return _events_response(events)


@login_required
@require_POST
def start_attempt(request, game_id, challenge_id, role):
    """A team starts trying an open challenge, with "one team at a time per challenge"
    (challenges/attempts.py): other teams cannot try it meanwhile. When the team's GPS is not near
    the challenge the helpdesk gets it to check. Returns {"events": [...]}."""
    game, role = get_game_and_role(request, game_id, role)
    if role.team is None:
        return error_response("Only a team can start a challenge.", 403)
    error = closed_error(game, False)
    if error:
        return error
    try:
        events = attempts.start(game, int(challenge_id), role.team, request.user)
    except attempts.AttemptError as error:
        return error_response(error.message, error.status)
    return _events_response(events)


@login_required
@require_POST
def approve_start(request, game_id, attempt_id, role):
    """The helpdesk marks a challenge a team started far away from it as fine: the attempt goes on.
    Returns {"events": [...]}; {"unchanged": true} when it had already left the inbox."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can do this.", 403)
    try:
        events = attempts.approve_start(game, int(attempt_id), request.user)
    except attempts.AttemptError as error:
        return error_response(error.message, error.status)
    if not events:
        return JsonResponse({"unchanged": True, "events": []})
    return _events_response(events)


@login_required
@require_POST
def stop_attempt(request, game_id, challenge_id, role):
    """A team gives up its attempt at a challenge, having failed it; or the helpdesk stops the
    attempt at it (`reason=<text>`, shown to the team). Returns {"events": [...]};
    {"unchanged": true} when nobody (or, for a team, not the team) was trying it."""
    game, role = get_game_and_role(request, game_id, role)
    try:
        if role.is_helpdesk:
            events = attempts.stop(game, int(challenge_id), request.user, request.POST.get("reason", ""))
        elif role.team is not None:
            events = attempts.give_up(game, int(challenge_id), role.team, request.user)
        else:
            return error_response("Only a team or the helpdesk can stop an attempt.", 403)
    except attempts.AttemptError as error:
        return error_response(error.message, error.status)
    if not events:
        return JsonResponse({"unchanged": True, "events": []})
    return _events_response(events)


@login_required
@require_POST
def approve_report(request, game_id, report_id, role):
    """The helpdesk approves a team's report from its inbox: the team gets the challenge, with
    what the helpdesk gives as with an award (`option`, `reward`). Returns {"events": [...]};
    {"unchanged": true} when the report had already left the inbox."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can do this.", 403)
    option, reward, error = _award_params(request, game)
    if error:
        return error
    try:
        events = reports.approve(game, int(report_id), request.user, option, reward)
    except reports.ReportError as error:
        return error_response(error.message, error.status)
    except play.ChallengeError as e:
        return error_response(str(e), 409)
    except AtCoinLimit as limit:
        return error_response(limit.message(game, "challenges"), 409)
    if not events:
        return JsonResponse({"unchanged": True, "events": []})
    return _events_response(events)


@login_required
@require_POST
def reject_report(request, game_id, report_id, role):
    """The helpdesk rejects a team's report (`reason=<text>`, shown to the team; `lock_out=1`: the
    team gets no other try at the challenge, `lock_out=0`: it does, left out: the game's setting). Returns
    {"events": [...]}; {"unchanged": true} when the report had already left the inbox."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can do this.", 403)
    try:
        lock_out = request.POST.get("lock_out")
        events = reports.reject(game, int(report_id), request.user, request.POST.get("reason", ""),
                                None if lock_out is None else lock_out == "1")
    except reports.ReportError as error:
        return error_response(error.message, error.status)
    if not events:
        return JsonResponse({"unchanged": True, "events": []})
    return _events_response(events)


@login_required
@require_POST
def undo_report(request, game_id, report_id, role):
    """The helpdesk undoes the award a report won as it came in (`reason=<text>`, shown to the team):
    the team gives the coins back and the challenge opens again. Returns {"events": [...]};
    {"unchanged": true} when the report had already left the inbox."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can do this.", 403)
    try:
        events = reports.undo(game, int(report_id), request.user, request.POST.get("reason", ""))
    except reports.ReportError as error:
        return error_response(error.message, error.status)
    if not events:
        return JsonResponse({"unchanged": True, "events": []})
    return _events_response(events)


@login_required
@require_POST
def remove_challenge_award(request, game_id, challenge_id, role):
    """The helpdesk takes back a challenge it awarded to a team (`team=<id>`) by mistake:
    the team returns the coins and the challenge opens again, to award it to the right team."""
    game, role = get_game_and_role(request, game_id, role)
    team, error = helpdesk_team(request, game, role)
    if error:
        return error
    if not is_id(challenge_id):
        return error_response("That challenge is not in this game.", 404)
    try:
        action = play.remove_award(int(challenge_id), game, team, request.user)
    except play.ChallengeError as e:
        return error_response(str(e), 404)
    return JsonResponse(game_action_to_dict(action))


@login_required
@require_POST
def close_challenge(request, game_id, challenge_id, role):
    """The helpdesk closes an open challenge: teams can no longer hand it in (`reopen=1` undoes that)."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can do this.", 403)
    if not is_id(challenge_id):
        return error_response("That challenge is not in this game.", 404)
    change = play.reopen_challenge if request.POST.get("reopen") == "1" else play.close_challenge
    try:
        action = change(int(challenge_id), game, request.user)
    except play.ChallengeError as e:
        return error_response(str(e), 404)
    return JsonResponse(game_action_to_dict(action))


# Setting challenges up: a list, pinned to a map when they have a location

def challenge_dict(challenge: Challenge) -> dict:
    """A challenge as the setup map shows it: its details and where it stands in the game."""
    return {**challenge.to_dict(), "status": challenge.status, "reward": challenge.reward,
            "reward_formula": rewards.text(challenge.reward, challenge.game),
            # As set, also where it does nothing yet (no location, or a variable reward).
            "auto_approve": challenge.auto_approve, "timed_out": challenge.timed_out}


@setup_required
def challenges_edit(request, game_id):
    """The game's challenges, listed and on a map: add one with or without a location,
    pin one to a spot or take its pin off (it stays on the list), edit or delete it."""
    game = get_object_or_404(Game, id=game_id)
    base = reverse("challenges.setup.editor", args=[game.id])
    return render(request, "challenges/editor.html", {
        "game": game,
        "config": {
            "mapDataUrl": game.map_data_url(),
            "mapSettings": game.map_display_settings(),
            "challenges": [challenge_dict(c) for c in game.challenges.select_related("game__challenges_settings")
                           .prefetch_related("completions").order_by("id")],
            # New: <baseUrl>new; existing: <baseUrl><id>/ and <baseUrl><id>/delete
            "baseUrl": base,
            "gameName": game.name,
            "backUrl": f"{edit_url(game)}#challenges",
            "csrfToken": get_token(request),
            "sheet": _sheet_config(game),
            "canEdit": sheets.app_can_edit(game),
            "types": [{"value": value, "label": label} for value, label in Challenge.Type.choices],
            # What the reward builder offers (static/js/reward-builder.js).
            "rewards": rewards.builder_config(game),
            "maxTimeLimit": MAX_TIME_LIMIT,
            # How near a team must be for an auto-approve challenge (challenges/reports.py).
            "autoApproveDistance": ChallengeSettings.of(game).auto_approve_distance_m,
        },
    })


SHEET_LEADS = "The Google Sheet leads for this game: change the challenge there, then “Sync now”."


def _sheet_config(game: Game) -> dict:
    """The Google Sheet part of the challenge editor (game/sheets.py): whether sheets
    are on, who to share a sheet with, and the linked sheet (`url` is "" without one)."""
    settings = ChallengeSettings.of(game)
    return {
        "configured": google_sheets.is_configured(),
        "email": google_sheets.service_account_email(),
        "url": settings.sheet_url,
        "mode": settings.sheet_mode,
        "modes": [{"value": value, "label": label} for value, label in ChallengeSettings.SheetMode.choices],
        "syncedAt": settings.sheet_synced_at.isoformat() if settings.sheet_synced_at else None,
        "linkUrl": reverse("challenges.setup.sheet_link", args=[game.id]),
        "syncUrl": reverse("challenges.setup.sheet_sync", args=[game.id]),
        "unlinkUrl": reverse("challenges.setup.sheet_unlink", args=[game.id]),
    }


@setup_required
@require_POST
def challenge_save(request, game_id, challenge_id=None):
    """Add a challenge, or change one (also after it dropped). Empty `latitude` and `longitude`:
    no location. Answers with the challenge, or the errors (400)."""
    game = get_object_or_404(Game, id=game_id)
    if not sheets.app_can_edit(game):
        return JsonResponse({"error": SHEET_LEADS}, status=409)
    challenge = get_object_or_404(Challenge, id=challenge_id, game=game) if challenge_id else None
    form = ChallengeForm(request.POST, instance=challenge, game=game)
    if not form.is_valid():
        return JsonResponse({"errors": {field: [str(e) for e in errors] for field, errors in form.errors.items()}},
                            status=400)
    try:
        challenge = sheets.save_challenge(form, game, request.user)
    except SheetsError as error:
        return JsonResponse({"error": f"Not saved, because the Google Sheet could not be changed. {error}"},
                            status=502)
    return JsonResponse({"challenge": challenge_dict(challenge)})


@setup_required
@require_POST
def challenge_delete(request, game_id, challenge_id):
    """Delete a challenge that has not dropped; one that did stays in the game."""
    challenge = get_object_or_404(Challenge.objects.select_related("game__challenges_settings"), id=challenge_id, game_id=game_id)
    if not sheets.app_can_edit(challenge.game):
        return JsonResponse({"error": SHEET_LEADS}, status=409)
    if challenge.dropped_at is not None:
        return JsonResponse({"error": "This challenge has dropped in the game, so it stays. Reset the game first."},
                            status=409)
    try:
        sheets.delete_challenge(challenge)
    except SheetsError as error:
        return JsonResponse({"error": f"Not deleted, because the Google Sheet could not be changed. {error}"},
                            status=502)
    return JsonResponse({"deleted": challenge_id})


def _challenges_back(request, game: Game):
    """Back to where the sheet buttons were: the challenge editor, or the game's setup page."""
    if request.POST.get("back") == "editor":
        return redirect("challenges.setup.editor", game.id)
    return redirect(f"{edit_url(game)}#challenges")


def _report_sync(request, report: sheets.SyncReport):
    messages.success(request, report.summary())
    if report.kept:
        reason = ("the game is running, so sync deletes nothing" if report.running
                  else "they dropped in the game")
        messages.warning(request, f"Kept because {reason}, though their row is gone: {', '.join(report.kept)}.")
    for problem in report.problems:
        messages.warning(request, problem)


@setup_required
@require_POST
def challenge_sheet_link(request, game_id):
    """Link the game's challenges to a Google Sheet (game/sheets.py) and sync them."""
    game = get_object_or_404(Game, id=game_id)
    try:
        report = sheets.link_sheet(game, request.POST.get("url", ""),
                                             request.POST.get("mode", ChallengeSettings.SheetMode.BOTH))
    except SheetsError as error:
        messages.error(request, f"Not linked: {error}")
    else:
        _report_sync(request, report)
    return _challenges_back(request, game)


@setup_required
@require_POST
def challenge_sheet_sync(request, game_id):
    """"Sync now": make the challenges match the linked sheet."""
    game = get_object_or_404(Game, id=game_id)
    if not sheets.is_linked(game):
        messages.error(request, "This game has no challenge sheet.")
    else:
        try:
            report = sheets.sync(game)
        except SheetsError as error:
            messages.error(request, f"Not synced: {error}")
        else:
            _report_sync(request, report)
    return _challenges_back(request, game)


@setup_required
@require_POST
def challenge_sheet_unlink(request, game_id):
    """Stop syncing with the sheet. The challenges and the sheet both stay as they are."""
    game = get_object_or_404(Game, id=game_id)
    sheets.unlink_sheet(game)
    messages.success(request, "The challenges no longer sync with the sheet.")
    return _challenges_back(request, game)
