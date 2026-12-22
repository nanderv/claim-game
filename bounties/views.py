"""The bounty calls on the map page (the helpdesk's, and teams' photos) and the bounty drops on the setup pages."""
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from bounties import claims
from bounties.drops import execute_drop
from bounties.feature import pending_drops
from bounties.forms import GameBountyDropForm
from bounties.models import BountyClaim, BountyDrop, BountySettings
from game.models import Game, Team
from game.setup_views import edit_url, posted, setup_required
from game.views import (
    closed_error,
    error_response,
    game_action_to_dict,
    get_game_and_role,
    helpdesk_team,
    is_id,
)
from uploads.images import NotAPhoto, shrink_upload

logger = logging.getLogger(__name__)

# The map page


def _events_response(events) -> JsonResponse:
    """The events a call made, for the page to apply at once (they also come over the stream)."""
    return JsonResponse({"events": [game_action_to_dict(action) for action in events]})


@login_required
@require_POST
def award_bounty(request, game_id, bounty_id, role):
    """The helpdesk gives an open bounty to a team (`team=<id>`), with its coins.

    Teams send proof outside the game, or a photo (bounties/claims.py) when the
    game claims bounties with one; the helpdesk can award one here in any mode.
    Everyone sees who won it.
    """
    game, role = get_game_and_role(request, game_id, role)
    team, response = helpdesk_team(request, game, role)
    if response:
        return response
    try:
        action = claims.award(game, bounty_id if is_id(bounty_id) else None, team, request.user)
    except claims.ClaimError as error:
        return error_response(error.message, error.status)
    return JsonResponse(game_action_to_dict(action))


@login_required
@require_POST
def claim_bounty(request, game_id, bounty_id, role):
    """A team sends a photo of an open bounty (`photo`, a file; `note`, optional).

    Only in a team's role, while the game is open, and when the game claims
    bounties with a photo. Returns {"events": [...]}: the claim, and when it
    wins at once the award (bounties/claims.py).
    """
    game, role = get_game_and_role(request, game_id, role)
    if role.team is None:
        return error_response("Only a team can send a photo of a bounty.", 403)
    error = closed_error(game, False)
    if error:
        return error
    if BountySettings.of(game).photo_claims == BountySettings.PhotoClaims.OFF:
        return error_response("Bounties are not claimed with a photo in this game: contact the helpdesk.", 400)
    try:
        # Decoding and shrinking takes a moment: before any lock.
        shrunk = shrink_upload(request.FILES.get("photo"))
    except NotAPhoto as error:
        return error_response(str(error), 400)
    try:
        events = claims.submit(game, bounty_id if is_id(bounty_id) else None, role.team, request.user,
                               shrunk, request.POST.get("note", ""))
    except claims.ClaimError as error:
        return error_response(error.message, error.status)
    except OSError:
        # The photo could not be written (a full disk, or a media folder the
        # app may not write to): nothing was claimed. Tell the team, and the log why.
        logger.exception("Could not store a photo of bounty %s in game %s", bounty_id, game.id)
        return error_response("The server could not save your photo, so nothing was claimed. "
                              "Please tell the helpdesk.", 503)
    return _events_response(events)


def _helpdesk_claim_call(resolve):
    """A helpdesk call on a bounty claim in the inbox: `resolve(game, claim_id, user, request)`
    returns the events it made (none: the claim had already left the inbox)."""
    @login_required
    @require_POST
    def view(request, game_id, claim_id, role):
        game, role = get_game_and_role(request, game_id, role)
        if not role.is_helpdesk:
            return error_response("Only the helpdesk can do this.", 403)
        try:
            events = resolve(game, claim_id if is_id(claim_id) else None, request.user, request)
        except claims.ClaimError as error:
            return error_response(error.message, error.status)
        if not events:
            return JsonResponse({"unchanged": True, "events": []})
        return _events_response(events)
    return view


# Approve a photo: the team wins the bounty (in instant mode it keeps it).
approve_claim = _helpdesk_claim_call(lambda game, claim, user, request: claims.approve(game, claim, user))
# Reject a photo waiting for review (`reason=<text>`, shown to the team).
reject_claim = _helpdesk_claim_call(
    lambda game, claim, user, request: claims.reject(game, claim, user, request.POST.get("reason", "")))
# Undo a bounty won with a photo in instant mode (`reason=<text>`).
undo_claim = _helpdesk_claim_call(
    lambda game, claim, user, request: claims.undo(game, claim, user, request.POST.get("reason", "")))


@login_required
@require_POST
def drop_bounties_now(request, game_id, drop_id, role):
    """The helpdesk runs a bounty drop now, before its time (or one without a
    time). It runs even while the game is paused. Returns how many bounties it
    spawned and the drops still to come; the bounties arrive as events."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can drop bounties.", 403)
    if not BountySettings.of(game).enabled:
        return error_response("Bounties are off in this game.", 400)
    drop = BountyDrop.objects.filter(game=game, id=drop_id, executed_at__isnull=True).first() \
        if is_id(drop_id) else None
    if drop is None:
        return error_response("That drop has already happened.", 404)
    spawned = execute_drop(drop.id, by_hand=True)
    drop.refresh_from_db()
    return JsonResponse({"drop": drop.id, "spawned": len(spawned), "note": drop.note,
                         "bounty_drops": pending_drops(game)})


@login_required
def claim_photos(request, game_id, role):
    """The photos sent of bounties, with what came of each, newest first.

    A team sees its own: the map only shows a photo while it waits for the
    helpdesk, and this is where the team finds it again after. The helpdesk,
    and spectators who watch every team (`Role.sees_all`), see every team's,
    or one team's with `?team=<id>`. Other spectators have none to see.
    """
    game, role = get_game_and_role(request, game_id, role)
    if role.team is None and not role.sees_all:
        raise PermissionDenied("Only the teams and the helpdesk see the photos of bounties.")
    claims_of_game = BountyClaim.objects.filter(game=game)
    teams, team = [], role.team
    if team is None:
        teams = Team.objects.filter(game=game).order_by("name", "id")
        team_id = request.GET.get("team", "")
        if team_id:
            team = teams.filter(id=team_id).first() if is_id(team_id) else None
            if team is None:
                raise Http404("That team is not part of this game.")
    if team is not None:
        claims_of_game = claims_of_game.filter(team=team)
    return render(request, "bounties/claim_photos.html", {
        "game": game, "role": role, "team": team, "teams": teams,
        "claims": claims_of_game.select_related("bounty", "team", "user", "resolved_by")
        .order_by("-created_at", "-id"),
        "map_url": reverse("game.view", args=[game.id, role.slug]),
    })


# The setup pages


@setup_required
def drop_form(request, game_id, drop_id=None):
    game = get_object_or_404(Game, id=game_id)
    drop = get_object_or_404(BountyDrop, id=drop_id, game=game) if drop_id else None
    if drop is not None and drop.executed_at is not None:
        messages.error(request, "That drop has already happened.")
        return redirect(f"{edit_url(game)}#drops")
    form = GameBountyDropForm(posted(request), instance=drop, game=game)
    if request.method == "POST" and form.is_valid():
        form.save()
        if drop is None:
            form.add_repeats()
        messages.success(request, form.added_text() or "Saved the bounty drop.")
        return redirect(f"{edit_url(game)}#drops")
    return render(request, "bounties/drop_form.html", {"form": form, "game": game, "drop": drop})


@setup_required
@require_POST
def drop_delete(request, game_id, drop_id):
    drop = get_object_or_404(BountyDrop, id=drop_id, game_id=game_id)
    if drop.executed_at is not None:
        messages.error(request, "That drop has already happened, so it stays in the history.")
    else:
        drop.delete()
        messages.success(request, "Deleted the bounty drop.")
    return redirect(f"{edit_url(drop.game)}#drops")


@setup_required
@require_POST
def drop_now(request, game_id, drop_id):
    drop = get_object_or_404(BountyDrop, id=drop_id, game_id=game_id)
    if drop.executed_at is not None:
        messages.error(request, "That drop has already happened.")
    else:
        spawned = execute_drop(drop.id, by_hand=True)
        messages.success(request, f"Dropped {len(spawned)} bounties.")
    return redirect(f"{edit_url(drop.game)}#drops")
