"""Quests on the map page (hands, draws, buying, playing; the helpdesk handing
them out) and the deck on the setup pages. How they play: quests/play.py."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from game.models import Game, Team
from game.setup_views import edit_url, posted, setup_required
from game.views import (
    acting_team,
    closed_error,
    error_response,
    game_action_to_dict,
    get_game_and_role,
    helpdesk_team,
    is_id,
)
from quests import play
from quests.feature import QuestsFeature
from quests.forms import QuestForm
from quests.models import Quest, QuestOffer, QuestSettings, TeamQuest

# The map page


def _hand(game: Game, teams, ended: bool = False) -> dict:
    """Each team's quests, with how far it is, and its draw to pick from, by team id.
    A held quest done only with claims the helpdesk has not checked yet lists them
    (`waiting`, quests/play.py). Once the quests ended a draw left open is no longer picked from."""
    team_quests = list(TeamQuest.objects.filter(game=game, team__in=teams).select_related("quest"))
    done = play.standings([tq for tq in team_quests if tq.state == TeamQuest.State.HELD], game)
    # Each team's draw to pick from, and how many wait their turn behind it (quests/play.py `draw`).
    offers, waiting = {}, {}
    for offer in (QuestOffer.objects.filter(game=game, team__in=teams, picked_at__isnull=True)
                  .order_by("id").prefetch_related("quests")):
        if offer.waiting:
            waiting[offer.team_id] = waiting.get(offer.team_id, 0) + 1
        else:
            offers.setdefault(offer.team_id, offer)
    result = {}
    for team in teams:
        mine = [tq for tq in team_quests if tq.team_id == team.id]
        result[team.id] = {
            "held": [{**tq.to_dict(), "progress": done[tq.id].progress.to_dict(),
                      "waiting": play.waiting_claims(done[tq.id].waiting) if done[tq.id].waiting else []}
                     for tq in mine if tq.state == TeamQuest.State.HELD],
            "played": [tq.to_dict() for tq in mine if tq.state == TeamQuest.State.PLAYED],
            "unfinished": [tq.to_dict() for tq in mine if tq.state == TeamQuest.State.UNFINISHED],
            "offer": offers[team.id].to_dict() if team.id in offers and not ended else None,
            "waiting_offers": waiting.get(team.id, 0) if not ended else 0,
            "left": play.available(team).count(),
        }
    return result


@login_required
def quest_state(request, game_id, role):
    """The viewer's quests: its team's hand, or every team's for viewers who see every team."""
    game, role = get_game_and_role(request, game_id, role)
    if not QuestsFeature().enabled(game):
        return JsonResponse({"enabled": False})
    settings = QuestSettings.of(game)
    if role.sees_all:
        teams = list(Team.objects.filter(game=game).order_by("name", "id"))
    else:
        teams = [role.team] if role.team else []
    return JsonResponse({
        "enabled": True,
        "buy_price": settings.buy_price if game.coins_enabled else None,
        "buy_draw": settings.buy_draw,
        "buy_pick": settings.buy_pick,
        "give_draw": settings.give_draw,
        "give_pick": settings.give_pick,
        "play_reveal": settings.play_reveal,
        # "play": teams play their quests; "auto": they score by themselves once done; "end": the
        # helpdesk ends them (`ended`), which scores them.
        "scoring": settings.scoring,
        "ended": settings.ended_at is not None,
        "teams": {str(team_id): hand for team_id, hand in _hand(game, teams, settings.ended_at is not None).items()},
        # The deck, for the helpdesk to hand out a specific quest.
        "deck": [q.to_dict() for q in Quest.objects.filter(game=game)] if role.is_helpdesk else [],
    })


def _refusal(error: play.QuestError) -> JsonResponse:
    return JsonResponse({"error": str(error), **error.extra}, status=error.status)


def _player_call(request, game_id, role):
    """The game, the team acting and whether the helpdesk acts for it; or an error response."""
    game, role = get_game_and_role(request, game_id, role)
    if not QuestsFeature().enabled(game):
        return None, None, False, error_response("This game does not use quests.", 400)
    team, by_helpdesk, error = acting_team(request, game, role)
    if error is None:
        error = closed_error(game, by_helpdesk)
    return game, team, by_helpdesk, error


@login_required
@require_POST
def buy(request, game_id, role):
    """The team buys a draw at the game's price."""
    game, team, by_helpdesk, error = _player_call(request, game_id, role)
    if error:
        return error
    try:
        offer = play.buy(team, user=request.user, pending_ok=request.POST.get("use_pending") == "1",
                         by_helpdesk=by_helpdesk)
    except play.QuestError as refusal:
        return _refusal(refusal)
    return JsonResponse({"offer": offer.to_dict()})


@login_required
@require_POST
def pick(request, game_id, role):
    """The team keeps `quest=<id>` (repeated) of its draw (`offer=<id>`, else the one it has open)."""
    game, team, _, error = _player_call(request, game_id, role)
    if error:
        return error
    offers = play.open_offers(team)
    wanted = request.POST.get("offer", "")
    offer = offers.filter(id=wanted).first() if is_id(wanted) else offers.first()
    if offer is None:
        return error_response(f"{team.name} has no draw to pick from.", 409)
    ids = request.POST.getlist("quest")
    if not all(is_id(value) for value in ids):
        return error_response("Pick quests by their id.", 400)
    try:
        action = play.pick(offer, [int(value) for value in ids], user=request.user)
    except play.QuestError as refusal:
        return _refusal(refusal)
    return JsonResponse(game_action_to_dict(action))


@login_required
@require_POST
def play_quest(request, game_id, role, team_quest_id):
    """The team plays a quest from its hand; `unchecked_ok=1` once it said it is sure
    about claims the helpdesk has not checked yet."""
    game, team, _, error = _player_call(request, game_id, role)
    if error:
        return error
    team_quest = TeamQuest.objects.filter(id=team_quest_id, team=team).first()
    if team_quest is None:
        return error_response(f"{team.name} does not hold that quest.", 404)
    try:
        action = play.play(team_quest, user=request.user, unchecked_ok=request.POST.get("unchecked_ok") == "1")
    except play.QuestError as refusal:
        return _refusal(refusal)
    return JsonResponse(game_action_to_dict(action))


def _helpdesk_call(request, game_id, role):
    game, role = get_game_and_role(request, game_id, role)
    team, error = helpdesk_team(request, game, role)
    if error is None and not QuestsFeature().enabled(game):
        error = error_response("This game does not use quests.", 400)
    return game, team, error


@login_required
@require_POST
def give(request, game_id, role):
    """The helpdesk gives a team (`team=<id>`) a specific quest (`quest=<id>`)."""
    game, team, error = _helpdesk_call(request, game_id, role)
    if error:
        return error
    quest_id = request.POST.get("quest", "")
    quest = Quest.objects.filter(game=game, id=quest_id).first() if is_id(quest_id) else None
    if quest is None:
        return error_response("That quest is not in this game's deck.", 400)
    try:
        action = play.give(team, quest, user=request.user)
    except play.QuestError as refusal:
        return _refusal(refusal)
    return JsonResponse(game_action_to_dict(action))


@login_required
@require_POST
def draw(request, game_id, role):
    """The helpdesk shows a team (`team=<id>`) a random draw of `shown=<n>` quests to keep
    `pick=<n>` of; without them, the game's numbers (QuestSettings)."""
    game, team, error = _helpdesk_call(request, game_id, role)
    if error:
        return error
    settings = QuestSettings.of(game)
    try:
        shown = int(request.POST.get("shown") or settings.give_draw)
        keep = int(request.POST.get("pick") or settings.give_pick)
    except ValueError:
        return error_response("Give whole numbers.", 400)
    try:
        offer = play.draw(team, shown, keep, user=request.user)
    except play.QuestError as refusal:
        return _refusal(refusal)
    return JsonResponse({"offer": offer.to_dict()})


@login_required
@require_POST
def end(request, game_id, role):
    """The helpdesk ends the game's quests: the done ones score, the rest are stamped unfinished."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can end the game.", 403)
    if not QuestsFeature().enabled(game):
        return error_response("This game does not use quests.", 400)
    try:
        action = play.end(game, user=request.user)
    except play.QuestError as refusal:
        return _refusal(refusal)
    return JsonResponse(game_action_to_dict(action))


# The setup pages


@setup_required
def quest_form(request, game_id, quest_id=None):
    game = get_object_or_404(Game, id=game_id)
    quest = get_object_or_404(Quest, id=quest_id, game=game) if quest_id else None
    if quest is not None and quest.in_play():
        messages.error(request, "A team holds that quest (or a draw shows it), so it stays as it is.")
        return redirect(f"{edit_url(game)}#quests")
    form = QuestForm(posted(request), instance=quest, game=game)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Saved the quest.")
        return redirect(f"{edit_url(game)}#quests")
    return render(request, "quests/quest_form.html", {"form": form, "game": game, "quest": quest})


@setup_required
@require_POST
def quest_delete(request, game_id, quest_id):
    quest = get_object_or_404(Quest, id=quest_id, game_id=game_id)
    if quest.in_play():
        messages.error(request, "A team holds that quest (or a draw shows it), so it stays in the deck.")
    else:
        quest.delete()
        messages.success(request, "Deleted the quest.")
    return redirect(f"{edit_url(quest.game)}#quests")
