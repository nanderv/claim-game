from dataclasses import dataclass
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, models, transaction
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_naive, now
from django.views.decorators.http import require_POST

from game import clock, moves, rewards, shortfalls
from game.claims import ClaimRules, check_claim
from game.coins import (
    COIN_EVENT,
    MAX_COIN_CHANGE,
    NotEnoughCoins,
    UsesPendingCoins,
    change_coins,
    claim_cost,
    coins_hidden_from,
    forced_payment,
    pending_by_team,
    pending_hidden_from,
    spendable,
    transfer,
    visible_balances,
)
from game.features import (
    claims_checked,
    features,
    game_markers,
    holdings_changed,
    marker_kinds,
)
from game.models import (
    TRACKING_MARGIN,
    Claim,
    ClaimFlag,
    Game,
    GameAction,
    MemberLocation,
    PlannedMove,
    RewardChoice,
    Team,
    TeamPosition,
)
from game.roles import Role, role_for, roles_for
from game.score import MAX_SCORE_CHANGE, change_score, hide_scores, reveal_scores, visible_entries
from game.stream_token import make_stream_token
from game.timeline import timeline_events
from game.unclaims import remove_claim
from maps.models import RoutePoint, theme_context


def home(request):
    """Landing page at `/`: what the game is and where to go next."""
    games = Game.objects.visible_to(request.user).select_related("map", "wipe").in_play_order()
    return render(request, "home.html", {"games": games})


@login_required
def games_list(request):
    return render(request, "game_list.html", {
        "games": Game.objects.visible_to(request.user).select_related("map", "wipe").in_play_order(),
    })


def get_visible_game_or_404(user, game_id) -> Game:
    """The game, or a 404 when it does not exist or `user` may not see it."""
    return get_object_or_404(Game.objects.visible_to(user), id=game_id)


def get_game_and_role(request, game_id, role: str) -> tuple[Game, Role]:
    """The game, and the role the URL names for the request to act in (game/roles.py).

    404 when the game does not exist or the user may not see it; 403 when
    they do not hold that role in it.
    """
    game = get_visible_game_or_404(request.user, game_id)
    assumed = role_for(request.user, game, role)
    if assumed is None:
        raise PermissionDenied("You do not have that role in this game.")
    return game, assumed


@dataclass(frozen=True)
class Audience:
    """Which team-only events a viewer of a game receives.

    Events with `visible_to_team` set (such as positions in a game where teams
    only see themselves) reach that team, and viewers who see every team: the
    helpdesk, and spectators who may watch every game (`game.spectate_game`).
    It follows the role the map is open in, not every role the user holds:
    a helpdesk member who opens the map as their team sees as that team.
    """
    team: Team | None
    sees_all: bool

    @classmethod
    def of(cls, role: Role) -> "Audience":
        return cls(role.team, role.sees_all)

    def events(self, queryset):
        if self.sees_all:
            return queryset
        return queryset.filter(
            models.Q(visible_to_team__isnull=True) | models.Q(visible_to_team=self.team)
        )

    def sees_members_of(self, team_id: int) -> bool:
        """Members' own locations are only for their team and the helpdesk."""
        return self.sees_all or (self.team is not None and self.team.id == team_id)

    def sees_positions_of(self, game: Game, team_id: int) -> bool:
        return (
            self.sees_all
            or game.position_visibility == Game.PositionVisibility.EVERYONE
            or (self.team is not None and self.team.id == team_id)
        )


RECENT_EVENTS_LIMIT = 50
# How far back the trail behind each team marker can go (see static/js/game.js).
# Players pick a shorter trail in the map settings (static/js/map-settings.js).
TRAIL_LENGTH = timedelta(minutes=60)
# Shown in the event log only with "Show all": they are frequent, and the map
# already shows where teams are.
POSITION_EVENT_TYPES = ("team.position", "member.position")
# Coin changes the log shows anyway: the helpdesk's adjustments. The others
# come with a claim, unclaim or bounty that the log already shows.
SHOWN_COIN_REASONS = ("adjustment",)


def game_action_to_dict(action: GameAction) -> dict:
    """The shape of an event, both in API responses and on the event stream."""
    return {
        "id": action.id,
        "timestamp": action.time.isoformat(),
        "game": action.game_id,
        "event_type": action.event_type,
        "event_content": action.event_content,
    }


@login_required
def choose_role(request, game_id: str):
    """Open a game's map: straight in the user's role when they hold one,
    else they pick which role to open it in (game/roles.py)."""
    game = get_visible_game_or_404(request.user, game_id)
    roles = roles_for(request.user, game)
    if len(roles) == 1:
        return redirect("game.view", game.id, roles[0].slug)
    return render(request, "game_choose_role.html", {"game": game, "roles": roles})


@login_required
def view_game_map(request, game_id: str, role: str):
    """The game's map, in the role the URL names (game/roles.py)."""
    game, assumed = get_game_and_role(request, game_id, role)
    args = [game.id, assumed.slug]
    base = reverse("game.view", args=args)
    return render(request, "game_view.html", {
        "game": game,
        "role": assumed,
        "roles": roles_for(request.user, game),
        "config": {
            "gameId": game.id,
            "role": assumed.slug,
            "mapDataUrl": game.map_data_url(),
            # Every call below carries the role, so it acts in that role only.
            "stateUrl": reverse("game.state", args=args),
            # Claim/unclaim URLs are <routePointBaseUrl><route point id>/claim (or /unclaim)
            "routePointBaseUrl": base + "route-point/",
            "eventsUrl": "/events",
            "recentEventsUrl": reverse("game.events", args=args),
            # Looking back at the game (static/js/timeline.js).
            "timelineUrl": reverse("game.timeline", args=args) if assumed.is_helpdesk else None,
            "clockUrl": reverse("game.clock", args=args) if assumed.is_helpdesk else None,
            "positionUrl": reverse("game.position", args=args),
            "overrideUrl": reverse("game.override", args=args),
            "coinsUrl": reverse("game.coins", args=args),
            # Shortfall reviews (game/shortfalls.py): <coinReviewBaseUrl><review id>/settle.
            "coinReviewBaseUrl": base + "coin-reviews/",
            # The helpdesk's reward builder (static/js/reward-builder.js), for rewards it sets by hand
            # (a variable challenge, challenges/play.py).
            "rewardBuilder": rewards.builder_config(game) if assumed.is_helpdesk else None,
            # A reward to pick from: <rewardBaseUrl><choice id>/pick
            "rewardBaseUrl": reverse("game.pick_reward", args=[*args, 0]).removesuffix("0/pick"),
            "scoreUrl": reverse("game.score", args=args),
            "revealScoresUrl": reverse("game.reveal_scores", args=args),
            "hideScoresUrl": reverse("game.hide_scores", args=args),
            # Helpdesk inbox: approve URLs are <flagBaseUrl><flag id>/approve
            "flagBaseUrl": base + "flag/",
            # What the game's features call, e.g. the bounty award URLs (game/features.py).
            **{key: value for feature in features(game) for key, value in feature.page_config(game, base, args).items()},
            "liveLocationUrl": reverse("live_location"),
            "csrfToken": get_token(request),
            # The game's words for route points, coins, ... (game/vocabulary.py; term() in map.js).
            "vocabulary": game.terms(),
            # How the map is drawn in this game: the map's settings with the game's overrides
            # (game/map_settings.py). They replace the map's own in the map data (MapView).
            "mapSettings": game.map_display_settings(),
        },
        **theme_context(game.map, f"game-{game.id}"),
    })


@login_required
def recent_events(request, game_id: str, role: str):
    """The latest events of a game, newest first, for the event log.

    Same shape as the events on the stream, which brings the newer ones;
    see static/js/event-log.js. By default it leaves out position events and
    coin changes other than the helpdesk's adjustments, like the log does;
    `?all=1` includes them.
    """
    game, assumed = get_game_and_role(request, game_id, role)
    audience = Audience.of(assumed)
    actions = audience.events(GameAction.objects.filter(game=game))
    if request.GET.get("all") != "1":
        actions = actions.exclude(event_type__in=POSITION_EVENT_TYPES)
        actions = actions.exclude(
            models.Q(event_type=COIN_EVENT) & ~models.Q(event_content__reason__in=SHOWN_COIN_REASONS)
        )
    actions = actions.order_by("-id")[:RECENT_EVENTS_LIMIT]
    events = [game_action_to_dict(a) for a in actions]
    balances_hidden = coins_hidden_from(game, audience.team, audience.sees_all)
    pending_hidden = pending_hidden_from(game, audience.team, audience.sees_all)
    if balances_hidden or pending_hidden:
        for event in events:
            event["event_content"] = visible_balances(event["event_content"], audience.team,
                                                      balances=balances_hidden, pending=pending_hidden)
    return JsonResponse({"events": events})


@login_required
def game_timeline(request, game_id: str, role: str):
    """Everything that happened in the game so far, for the helpdesk to look back at
    any moment of it (game/timeline.py). The page only asks for it once the helpdesk
    opens the timeline."""
    game, assumed = get_game_and_role(request, game_id, role)
    if not assumed.is_helpdesk:
        return error_response("Only the helpdesk can look back.", 403)
    return JsonResponse({"events": timeline_events(game)})


# The page's state lists the ids of the events created this long before the
# latest one, so the page can skip them when the event stream replays them
# (replayWindow in eventer/store.go, which must not be longer).
RECENT_EVENT_WINDOW = timedelta(minutes=2)


@login_required
def game_state(request, game_id: str, role: str):
    """Everything the game page needs to draw the current state.

    The page then applies events newer than `last_event_id` from the event
    stream. The latest event id is read *before* the claims: a claim made in
    between then shows up in both, which is harmless because applying an
    event to a state that already contains it changes nothing. The other
    order could miss a claim entirely.

    Ids are handed out when a GameAction is inserted, not when it commits, so
    an event with a lower id than `last_event_id` may still be on its way. The
    stream therefore replays the events of RECENT_EVENT_WINDOW before
    `last_event_id`, and `recent_event_ids` lists those the state already
    contains, so the page does not apply them again over newer state.
    """
    game, assumed = get_game_and_role(request, game_id, role)
    audience = Audience.of(assumed)
    my_team = audience.team
    last_action = GameAction.objects.filter(game=game).order_by("-id").first()
    recent_event_ids = list(GameAction.objects.filter(
        game=game, created_at__gte=last_action.created_at - RECENT_EVENT_WINDOW,
    ).values_list("id", flat=True)) if last_action else []
    claims = list(Claim.objects.filter(game=game).values("route_point_id", "team_id", "amount"))
    markers = game_markers(game)
    positions = [
        p.to_dict(markers) for p in TeamPosition.current_for_game(game)
        if audience.sees_positions_of(game, p.team_id)
    ]
    trails = [
        {"team": row["team_id"], "latitude": row["latitude"], "longitude": row["longitude"],
         "at": row["created_at"].isoformat()}
        for row in _trail_rows(game) if audience.sees_positions_of(game, row["team_id"])
    ]
    # Players' own positions only while the game tracks them: afterwards the
    # team positions tell what happened, and nobody needs to see where each
    # player last was.
    members = [
        m.to_dict() for m in MemberLocation.objects.filter(game=game).select_related("user")
        if audience.sees_members_of(m.team_id)
    ] if game.is_tracking() else []
    is_helpdesk = assumed.is_helpdesk
    # The helpdesk inbox: claims to check, oldest first.
    flags = [
        f.to_dict() for f in ClaimFlag.objects.filter(game=game, resolution=ClaimFlag.Resolution.OPEN)
        .order_by("created_at", "id")
    ] if is_helpdesk else []

    coins_hidden = coins_hidden_from(game, my_team, audience.sees_all)
    pending_hidden = pending_hidden_from(game, my_team, audience.sees_all)
    pending = pending_by_team(game)

    return JsonResponse({
        # A team's coins are None for a viewer from whom the game hides them (Game.hide_coin_totals),
        # and so are the coins of its balance still pending (game/coins.py).
        "teams": [
            {"id": t.id, "name": t.name, "icon": t.icon, "color": t.color,
             "coins": None if coins_hidden and t != my_team else t.coins,
             "pending": None if pending_hidden and t != my_team else pending.get(t.id, 0)}
            for t in Team.objects.filter(game=game).order_by("name", "id")
        ],
        "coins_hidden": coins_hidden,
        # Rewards the viewer's team won with several options and has yet to pick from (game/rewards.py).
        # Only the team's own: the helpdesk would otherwise be asked about every team's rewards.
        "reward_choices": [c.to_dict() for c in RewardChoice.objects.filter(game=game, team=my_team, picked__isnull=True)
                           .select_related("game").order_by("id")] if my_team else [],
        "coins_enabled": game.coins_enabled,
        "my_team": my_team.id if my_team else None,
        "is_helpdesk": is_helpdesk,
        "role": assumed.to_dict(),
        "claims": [{"route_point": c["route_point_id"], "team": c["team_id"], "amount": c["amount"]}
                   for c in claims],
        # The score entries this viewer sees (game/score.py); the page adds them up.
        "score_entries": [e.to_dict() for e in visible_entries(game, my_team, audience.sees_all).order_by("id")],
        "scores_revealed": game.scores_revealed,
        "scores_hidden": game.scores_hidden,
        # Whether this viewer sees every team's points while they are hidden from the teams.
        "sees_all": audience.sees_all,
        # How claiming works, as the claim mode makes it (Game.ClaimMode).
        "claim_mode": game.claim_mode,
        "claim_costs": game.cost_list,
        "claim_capacity": game.teams_per_route_point,
        "claim_raise_max": game.claim_raise_max,
        "claims_mandatory": game.claiming_mandatory,
        # What a team that cannot afford a claim pays, by whether another team claimed the route point.
        "burn_cost_unclaimed": game.burn_cost_unclaimed,
        "burn_fee_unclaimed": game.burn_fee_unclaimed,
        "burn_cost_claimed": game.burn_cost_claimed,
        "burn_fee_claimed": game.burn_fee_claimed,
        "burn_to_holder": game.burn_to_holder,
        "burn_when_cheaper": game.burn_when_cheaper,
        "unclaim_enabled": game.players_may_unclaim,
        "simulated": game.simulated,
        # For the page's estimates of travel times; live games have none.
        "travel_speed_kmh": game.travel_speed_kmh if game.simulated else None,
        # The clock of its own a simulated game may have (game/clock.py), with the server's real
        # time: the page counts on from there, whatever the device's own clock says.
        "clock": {**clock.clock_dict(game), "server_time": now().isoformat()} if game.has_clock else None,
        "planned_moves": [m.to_dict() for m in PlannedMove.objects.filter(game=game).order_by("at", "id")
                          if is_helpdesk or m.team_id == (my_team.id if my_team else None)],
        "position_visibility": game.position_visibility,
        # When hand-ins (bounty photos, challenge reports, photo book photos) pay: `Game.RewardApproval`.
        "reward_approval": game.reward_approval,
        "positions": positions,
        "trails": trails,
        "trail_seconds": int(TRAIL_LENGTH.total_seconds()),
        "claim_rules": ClaimRules.of(game).to_dict(),
        "claim_flags": flags,
        # Shortfalls after turned-down pending coins, for the helpdesk to put right (game/shortfalls.py).
        "pending_reviews": [shortfalls.review_to_dict(review) for review in shortfalls.open_in(game)]
        if is_helpdesk else [],
        # What the game's features add, e.g. the open bounties (game/features.py);
        # "bounties_enabled" when bounties are on.
        **{key: value for feature in features(game) for key, value in feature.state(game, assumed).items()},
        # Whether players may play and live positions come in: forced by the
        # helpdesk (`override`), or from the game's times, which the page
        # follows as time passes (as Game.is_open and Game.is_tracking).
        "override": game.override,
        "tracking_active": game.is_tracking(),
        "tracking_margin_seconds": int(TRACKING_MARGIN.total_seconds()),
        "starts_at": game.starts_at.isoformat() if game.starts_at else None,
        "ends_at": game.ends_at.isoformat() if game.ends_at else None,
        "members": members,
        "last_event_id": last_action.id if last_action else 0,
        "recent_event_ids": recent_event_ids,
        "stream_token": make_stream_token(
            game.id, request.user.id, my_team.id if my_team else None, audience.sees_all,
        ),
    })


def _trail_rows(game: Game):
    """Team positions for the trails: those of the last TRAIL_LENGTH, oldest first.

    It goes back as far as the claim grace time when that is longer: the page
    needs the trail to tell whether the team's GPS backs up a claim
    (game/claims.py; it only draws the last TRAIL_LENGTH).

    Each team's trail starts with its last position from before that, so the
    line runs from where the team came from, as it does on an open page
    (static/js/game.js keeps that point too). Without it, a team that moved
    once in the window would have no line after a reload.
    """
    cutoff = game.now() - max(TRAIL_LENGTH, ClaimRules.of(game).grace)
    columns = ("team_id", "latitude", "longitude", "created_at")
    starts = TeamPosition.objects.filter(game=game, created_at__lt=cutoff) \
        .order_by("team_id", "-created_at", "-id").distinct("team_id").values(*columns)
    recent = TeamPosition.objects.filter(game=game, created_at__gte=cutoff) \
        .order_by("created_at", "id").values(*columns)
    return list(starts) + list(recent)


def acting_team(request, game: Game, role: Role):
    """The team a request acts for, and whether the helpdesk acts for it.

    Returns `(team, by_helpdesk, error response)`. In a team's role, a player
    acts for that team; in the helpdesk role, for any team of the game, named
    with `team=<id>`. Spectators do not act.
    """
    team_id = request.POST.get("team")
    team = None
    if team_id:
        team = Team.objects.filter(game=game, id=team_id).first() if is_id(team_id) else None
        if team is None:
            return None, False, error_response("That team is not part of this game.", 400)
    if role.is_helpdesk:
        if team is None:
            return None, False, error_response("Name the team the helpdesk acts for.", 403)
        return team, True, None
    if role.team is None:
        return None, False, error_response("You are not in a team for this game.", 403)
    if team is not None and team != role.team:
        return None, False, error_response("Only the helpdesk can act for another team.", 403)
    return role.team, False, None


def _route_point_for_game(request, game_id, role, route_point_id):
    game, assumed = get_game_and_role(request, game_id, role)
    route_point = get_object_or_404(RoutePoint, id=route_point_id, version_id=game.map_version_id)
    return game, assumed, route_point


def error_response(message, status):
    return JsonResponse({"error": message}, status=status)


def closed_error(game: Game, is_helpdesk: bool):
    """A refusal when players act while the game is not open; None when they may.

    The helpdesk may always act. See `Game.is_open`.
    """
    if is_helpdesk:
        return None
    reason = game.closed_reason()
    return JsonResponse({"error": reason, "reason": "closed"}, status=403) if reason else None


def _expected_cost(request):
    """The cost the player saw (`expected_cost=<coins>`), or None when not sent."""
    value = request.POST.get("expected_cost", "").strip()
    try:
        return int(value) if value else None
    except ValueError:
        return None


@login_required
@require_POST
def claim_route_point(request, game_id, route_point_id, role):
    """Claim a route point for your own team, paying its cost in coins.

    Several teams can claim a route point, up to `Game.teams_per_route_point`,
    but each team only once. The cost depends on the claim mode, and in
    progressive price grows with the number of teams that already claimed it
    (game/coins.py `claim_cost`). Winner takes all works differently: see
    `_claim_winner_takes_all`.

    Pass `expected_cost=<coins>`, the cost the page showed. If the cost went up
    since (another team claimed first), nothing is claimed and the response
    (409, reason "price_changed") carries the new `cost`, so the page can ask
    again. A lower cost goes through.

    In the helpdesk role (game/roles.py) one claims for any team of the game
    by posting `team=<team id>`, and may push the team's balance below 0.
    Players can only claim while the game is open (`Game.is_open`).
    A player's claim that the team's GPS trail does not back up still goes
    through, but lands in the helpdesk inbox (a ClaimFlag, game/claims.py);
    the page warned the team first. A `claim.flag` event then goes to the
    team and the helpdesk.

    A claim that needs the team's pending coins (game/coins.py) is refused
    (409, reason "pending_coins"); with "confirm" in it, the team may send
    `use_pending=1` to claim anyway.
    """
    game, role, route_point = _route_point_for_game(request, game_id, role, route_point_id)
    team, by_helpdesk, error = acting_team(request, game, role)
    if error:
        return error
    error = closed_error(game, role.is_helpdesk)
    if error:
        return error
    if not role.is_helpdesk and not game.players_claim:
        return error_response(f"In this game a team cannot claim {game.term('route_points')} itself: "
                              "they come from the helpdesk and as rewards.", 403)

    check = None
    if not role.is_helpdesk:
        check = check_claim(ClaimRules.of(game).with_server_slack(), team, route_point, game.now())

    if game.winner_takes_all:
        return _claim_winner_takes_all(request, game, route_point, team, by_helpdesk, check)

    expected = _expected_cost(request)
    try:
        with transaction.atomic():
            # One claim on a route point at a time, so the capacity and the
            # cost are checked against the claims that are really there.
            RoutePoint.objects.select_for_update().filter(id=route_point.id).first()
            claims = Claim.objects.filter(game=game, route_point=route_point)
            if claims.filter(team=team).exists():
                return JsonResponse({"error": f"{team.name} already claimed this {game.term('route_point')}.",
                                     "reason": "already_claimed"}, status=409)
            if game.route_point_full(claims.count()):
                return JsonResponse({"error": f"This {game.term('route_point')} is full: no more teams can claim it.",
                                     "reason": "full"}, status=409)
            cost = claim_cost(game, route_point, team)
            if expected is not None and cost > expected:
                return JsonResponse({
                    "error": f"Claiming this {game.term('route_point')} now costs {cost} {game.term('coins')} instead of {expected}.",
                    "reason": "price_changed", "cost": cost, "expected_cost": expected,
                }, status=409)
            content = {"team": team.id, "route_point": route_point.id, "cost": cost}
            if by_helpdesk:
                content["by_helpdesk"] = True
            Claim.objects.create(game=game, route_point=route_point, user=request.user, team=team, coin_cost=cost)
            holdings_changed(game)
            action = GameAction.objects.create(
                game=game, user=request.user, created_at=now(), event_type="route_point.claim",
                event_content=content,
            )
            transfer(action, cost, "claim", payer=team, allow_negative=role.is_helpdesk,
                     pending_ok=_use_pending(request))
            # Claiming again undoes an unclaim the helpdesk was asked to check.
            _resolve_flags(_flags(game, team, route_point, ClaimFlag.Action.UNCLAIM),
                           ClaimFlag.Resolution.RECLAIMED, request.user)
            if check is not None and not check.allowed:
                _flag(game, team, route_point, request.user, check.distance_m, ClaimFlag.Action.CLAIM)
    except IntegrityError:
        # The unique constraint backs up the check above.
        return JsonResponse({"error": f"{team.name} already claimed this {game.term('route_point')}.",
                             "reason": "already_claimed"}, status=409)
    except NotEnoughCoins as error:
        return error_response(f"Your team has {error.balance} {game.term('coins')}; claiming this {game.term('route_point')} costs {error.cost}.", 409)
    except UsesPendingCoins as error:
        return error.response(game)

    return JsonResponse(game_action_to_dict(action))


def _use_pending(request) -> bool:
    """Whether the team said it wants to spend its pending coins (game/coins.py), after the page warned it."""
    return request.POST.get("use_pending") == "1"


def is_id(value) -> bool:
    """Whether `value` (from a URL or form) can be a database id. Not str.isdigit()
    alone: that also takes digits such as "²", which int() then refuses."""
    value = str(value)
    return value.isascii() and value.isdigit() and len(value) <= 18


def _int_param(request, name: str) -> int | None:
    value = request.POST.get(name, "").strip()
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _claim_winner_takes_all(request, game: Game, route_point: RoutePoint, team: Team, by_helpdesk: bool,
                            check) -> JsonResponse:
    """A claim in winner takes all: `raise_by=<1..claim_raise_max>` more than
    the highest claim on the route point so far (0 when nobody claimed it).

    With `Game.claiming_mandatory`, teams claim every route point they pass
    (honour system), except one where they hold the highest claim already;
    otherwise claiming is optional and nothing below ever burns or goes
    below 0: a claim the team cannot afford is refused (409, reason
    "cannot_afford"). That team may top up its own
    claim instead, but only until it leads the next claim (or 0) by
    `claim_raise_max`: `raise_by` then counts from its own claim and goes up
    to `claim_raise_max` less its lead. Leading by the maximum already, it is
    refused (409, reason "already_highest"). A team with a lower claim there
    raises it to the new amount. The team pays the
    top-up in coins: the new amount less its own claim there so far, so in
    all it has paid its claim. Being outbid gives nothing back (the
    helpdesk's unclaim does refund it all). The highest claim holds the
    route point.

    A team that cannot afford the claim (it would go below 0) claims less
    when it can afford a smaller one: that is refused (409, reason
    "cannot_afford"). Only when it cannot afford even the smallest claim
    (`raise_by=1`) does what the game sets for it, which may differ by
    whether another team claimed the route point (`Game.burn_cost_for`).
    "Flat fee" and "claim cost, no claim" burn coins: no claim, but the team
    pays `Game.burn_price` (the flat fee or that smallest claim), whatever
    `raise_by` it sent, even below 0. That writes a `route_point.burn`
    event. With `Game.burn_when_cheaper`, a team may also ask to burn
    (`burn=1`) while it can afford a claim, when the burn costs less than
    the smallest claim (`Game.may_burn`); otherwise that is refused (409,
    reason "cannot_burn"). "Claim cost, with claim" (`Game.claims_anyway`)
    does not burn: the team makes that smallest claim anyway, even below 0.
    What the team pays goes to the bank, or with `Game.burn_to_holder` on a
    route point another team claimed, to the team that held the highest
    claim there, but only the part that takes the team below 0: the rest
    still goes to the bank (`game.coins.forced_payment`; the event names
    that team as `paid_to` and what it got as `paid`). The same goes when
    the helpdesk claims for the team.

    Pass `expected_highest=<amount>`, the highest claim the page showed. When
    another team claimed in between, nothing happens and the response
    (409, reason "outbid") carries the new `highest`, so the page can ask again.

    Pending coins (game/coins.py): a team counts only the coins it may spend
    (`spendable`). When only its pending coins would pay for the claim and the
    game warns first, nothing happens (409, reason "pending_coins", with
    "confirm"); with `use_pending=1` it claims. Not for the helpdesk.
    """
    raise_by = _int_param(request, "raise_by")
    if raise_by is None or not 1 <= raise_by <= game.claim_raise_max:
        return error_response(f"Claim 1 to {game.claim_raise_max} more than the highest claim.", 400)
    expected = _int_param(request, "expected_highest")
    wants_burn = request.POST.get("burn") == "1"
    with transaction.atomic():
        RoutePoint.objects.select_for_update().filter(id=route_point.id).first()
        claims = Claim.objects.filter(game=game, route_point=route_point)
        highest = claims.aggregate(highest=models.Max("amount"))["highest"] or 0
        if expected is not None and expected != highest:
            return JsonResponse({
                "error": f"Another team claimed this {game.term('route_point')} just before you: the highest claim is now {highest}.",
                "reason": "outbid", "highest": highest, "expected_highest": expected,
            }, status=409)
        claim = claims.filter(team=team).first()
        leading = claim is not None and claim.amount == highest
        if leading:
            runner_up = claims.exclude(team=team).aggregate(highest=models.Max("amount"))["highest"] or 0
            room = game.claim_raise_max - (highest - runner_up)
            if room < 1:
                return JsonResponse({
                    "error": f"{team.name} already leads this {game.term('route_point')} by {highest - runner_up}, the most there is.",
                    "reason": "already_highest"}, status=409)
            if raise_by > room:
                return error_response(f"{team.name} leads by {highest - runner_up}: top up by at most {room}.", 400)
        amount = highest + raise_by
        cost = amount - (claim.amount if claim else 0)
        # A team that does not lead is not alone here, so this only asks whether anybody claimed it.
        contested = claims.exclude(team=team).exists()
        holder = claims.order_by("-amount", "id").select_related("team").first() \
            if game.pays_holder(contested) else None
        # Lock the team, and when it may have to pay the team holding the
        # highest claim also that team, in id order. Otherwise two broke teams
        # claiming each other's route points at once each hold their own lock
        # and wait for the other's, and Postgres aborts one of them.
        lock = {team.id}
        if holder is not None:
            lock.add(holder.team_id)
        balance = dict(
            Team.objects.select_for_update().filter(id__in=lock).order_by("id").values_list("id", "coins")
        )[team.id]
        if not by_helpdesk:
            safe = spendable(game, team, balance, _use_pending(request))
            if game.pending_spending == Game.PendingSpending.WARN and safe < cost <= balance:
                return UsesPendingCoins(safe, balance - safe, cost, may_confirm=True).response(game)
            balance = safe
        content = {"team": team.id, "route_point": route_point.id, "amount": amount, "raise_by": raise_by}
        if by_helpdesk:
            content["by_helpdesk"] = True

        if cost > balance and leading:
            # Topping up a lead is a choice, not a must: no burn, just no.
            return error_response(f"Your team has {balance} {game.term('coins')}; this top-up costs {cost}.", 409)
        cheapest = highest + 1 - (claim.amount if claim else 0)
        if wants_burn and (leading or not game.may_burn(cheapest, balance, contested)):
            return JsonResponse({"error": f"{team.name} can claim this {game.term('route_point')}: no burning.",
                                 "reason": "cannot_burn"}, status=409)
        if cost > balance and not wants_burn and (cheapest <= balance or not game.claiming_mandatory):
            # A claim the team can afford comes first: burning is only for when none is,
            # and only when claiming is a must.
            return JsonResponse({
                "error": f"{team.name} has {balance} {game.term('coins')}; this claim costs {cost}."
                         + (" Claim less instead." if cheapest <= balance else ""),
                "reason": "cannot_afford", "cost": cost, "coins": balance}, status=409)
        paid_to = None
        forced = wants_burn or cost > balance
        if forced:
            # Only the smallest claim is forced (or burns): the smallest raise.
            amount, cost = highest + 1, cheapest
            content.update(amount=amount, raise_by=1)
            paid_to = holder
        if forced and not game.claims_anyway(contested):
            burned = game.burn_price(cost, contested)
            action = GameAction.objects.create(
                game=game, user=request.user, created_at=now(), event_type="route_point.burn",
                event_content={**content, "cost": burned, "claim_cost": cost},
            )
            forced_payment(action, burned, "burn", payer=team, holder=paid_to and paid_to.team)
            return JsonResponse(game_action_to_dict(action))

        if claim is None:
            claim = Claim(game=game, route_point=route_point, team=team, coin_cost=0)
        claim.amount, claim.user, claim.coin_cost = amount, request.user, claim.coin_cost + cost
        claim.save()
        holdings_changed(game)
        action = GameAction.objects.create(
            game=game, user=request.user, created_at=now(), event_type="route_point.claim",
            event_content={**content, "cost": cost},
        )
        if forced:
            received = forced_payment(action, cost, "claim", payer=team, holder=paid_to and paid_to.team)
        else:
            # What the team may spend was settled above, pending coins included.
            received = transfer(action, cost, "claim", payer=team, pending_ok=True, pending_check=not by_helpdesk)
        if paid_to is not None and received:
            # Remember what the team got (the coin limit may have cut it), so an
            # unclaim takes back only that.
            key = str(paid_to.team_id)
            claim.paid_out = {**claim.paid_out, key: claim.paid_out.get(key, 0) + received}
            claim.save(update_fields=["paid_out"])
        _resolve_flags(_flags(game, team, route_point, ClaimFlag.Action.UNCLAIM),
                       ClaimFlag.Resolution.RECLAIMED, request.user)
        if check is not None and not check.allowed:
            _flag(game, team, route_point, request.user, check.distance_m, ClaimFlag.Action.CLAIM)
    return JsonResponse(game_action_to_dict(action))


@login_required
@require_POST
def unclaim_route_point(request, game_id, route_point_id, role):
    """Remove your own team's claim; the helpdesk can remove any team's claim
    (`team=<team id>`).

    Players can only unclaim while the game is open (`Game.is_open`) and
    when the game allows it (`Game.players_may_unclaim`: never in winner takes all). The team always gets back
    what it paid for the claim. What it paid to another team (paying the
    opponent) that team gives back, even below 0, so coins are never created
    (a "claim_returned" coin change). Unclaiming closes the claim's open flags in
    the helpdesk inbox.

    Like a claim, a player's unclaim that the team's GPS trail does not back
    up goes through but lands in the helpdesk inbox (game/claims.py), which
    can claim the route point back for the team.
    """
    game, role, route_point = _route_point_for_game(request, game_id, role, route_point_id)
    is_helpdesk = role.is_helpdesk
    team, by_helpdesk, error = acting_team(request, game, role)
    if error:
        return error
    error = closed_error(game, is_helpdesk)
    if error:
        return error
    if not is_helpdesk and not game.players_may_unclaim:
        return error_response("Unclaiming is not allowed in this game.", 403)

    with transaction.atomic():
        # Claims lock the route point before they read a team's claim and save
        # it again. Without this lock an unclaim could delete that claim in
        # between, and the claim's save would insert it back with what it cost.
        RoutePoint.objects.select_for_update().filter(id=route_point.id).first()
        claim = (
            Claim.objects.select_for_update()
            .filter(game=game, route_point=route_point, team=team)
            .first()
        )
        if claim is None:
            return error_response(f"{team.name} has not claimed this {game.term('route_point')}.", 404)
        check = None if is_helpdesk else check_claim(
            ClaimRules.of(game).with_server_slack(), team, route_point, game.now())

        _resolve_flags(_flags(game, team, route_point, ClaimFlag.Action.CLAIM),
                       ClaimFlag.Resolution.UNCLAIMED, request.user)
        # Part of the refund was paid to the teams it outbid: they give that back (game/unclaims.py).
        action = remove_claim(claim, request.user, by_helpdesk=by_helpdesk)
        if check is not None and not check.allowed:
            _flag(game, team, route_point, request.user, check.distance_m, ClaimFlag.Action.UNCLAIM)

    return JsonResponse(game_action_to_dict(action))


def _flags(game: Game, team: Team, route_point: RoutePoint, action: str):
    return ClaimFlag.objects.filter(game=game, team=team, route_point=route_point, action=action)


def _flag(game: Game, team: Team, route_point: RoutePoint, user, distance: float | None,
          action: str) -> ClaimFlag:
    """Put a claim or unclaim the team's GPS does not back up in the helpdesk inbox.

    The `claim.flag` event reaches the team (so it knows) and the helpdesk.
    """
    flag = ClaimFlag.objects.create(
        game=game, team=team, route_point=route_point, user=user, distance_m=distance, action=action,
    )
    content = flag.to_dict()
    content["flag"] = content.pop("id")
    del content["at"]  # the event's timestamp
    GameAction.objects.create(
        game=game, user=user, created_at=flag.created_at, event_type="claim.flag",
        event_content=content, visible_to_team=team,
    )
    return flag


@login_required
@require_POST
def approve_flag(request, game_id, flag_id, role):
    """The helpdesk marks a claim or unclaim from the inbox as fine: it stands, and leaves the inbox."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can do this.", 403)
    with transaction.atomic():
        flag = ClaimFlag.objects.select_for_update().filter(
            game=game, id=flag_id,
        ).first() if is_id(flag_id) else None
        if flag is None:
            return error_response("That claim is not in this game's inbox.", 404)
        if flag.resolution != ClaimFlag.Resolution.OPEN:
            return JsonResponse({"unchanged": True, "resolution": flag.resolution})
        _resolve_flags(ClaimFlag.objects.filter(id=flag.id), ClaimFlag.Resolution.APPROVED, request.user)
        claims_checked(game)
        action = GameAction.objects.create(
            game=game, user=request.user, created_at=now(), event_type="claim.flag_resolved",
            event_content={"flag": flag.id, "team": flag.team_id, "route_point": flag.route_point_id,
                           "action": flag.action, "resolution": ClaimFlag.Resolution.APPROVED},
            visible_to_team=flag.team,
        )
    return JsonResponse(game_action_to_dict(action))


def _resolve_flags(flags, resolution: str, user) -> int:
    flags = flags.filter(resolution=ClaimFlag.Resolution.OPEN)
    first = flags.select_related("game").first()
    return 0 if first is None else flags.update(
        resolution=resolution, resolved_at=first.game.now(), resolved_by=user,
    )


def _marker_for_position(request, game: Game, markers: list):
    """The marker named by `<kind>=<id>` (exactly one): a route point, or an
    open place of a feature, such as `bounty=<id>` (game/features.py).

    Returns `(marker, error response)`.
    """
    named = {kind: request.POST.get(kind, "") for kind in marker_kinds() if request.POST.get(kind, "")}
    if len(named) != 1:
        return None, error_response(f"Name one {game.term('route_point')}, bounty or challenge.", 400)
    [(kind, marker_id)] = named.items()
    found = next((m for m in markers if m.kind == kind and str(m.id) == marker_id), None) \
        if is_id(marker_id) else None
    if found is None:
        if kind == "route_point":
            return None, error_response(f"That {game.term('route_point')} is not on this game's map.", 404)
        return None, error_response(f"That {kind.replace('_', ' ')} is not open in this game.", 404)
    return found, None


@login_required
@require_POST
def set_team_position(request, game_id, role):
    """Put a team on a route point (`route_point=<id>`), bounty (`bounty=<id>`) or
    challenge with a location (`challenge=<id>`).

    Only in simulated games: players move their own team and the helpdesk can
    move any team (`team=<id>`). In live games positions come from the tracker
    and nobody, the helpdesk included, can move a team. Moving a team to where
    it already is changes nothing and returns no event.

    With `at=<ISO time>` it is a move planned for that time in the game (game/moves.py).
    """
    game, role = get_game_and_role(request, game_id, role)
    if not game.simulated:
        return error_response("Positions in this game come from the tracker.", 403)
    team, by_helpdesk, error = acting_team(request, game, role)
    if error:
        return error
    markers = game_markers(game)
    marker, error = _marker_for_position(request, game, markers)
    if error:
        return error
    if request.POST.get("at"):
        try:
            at = parse_datetime(request.POST["at"])
        except ValueError:  # like a 13th month
            at = None
        if at is None or is_naive(at):
            return error_response("Give a time, with its time zone.", 400)
        try:
            action = moves.plan(game, team, request.user, marker, at, by_helpdesk=by_helpdesk)
        except moves.MoveError as error:
            return error_response(str(error), 400)
        return JsonResponse(game_action_to_dict(action))
    action = moves.move_team(game, team, request.user, marker.latitude, marker.longitude, by_helpdesk=by_helpdesk)
    if action is None:
        current = TeamPosition.objects.filter(team=team).order_by("-created_at", "-id").first()
        return JsonResponse({"unchanged": True, "position": current.to_dict(markers)})

    return JsonResponse(game_action_to_dict(action))


@login_required
@require_POST
def cancel_planned_move(request, game_id, role, move_id):
    """Call off a planned move: a team its own, the helpdesk any team's."""
    game, role = get_game_and_role(request, game_id, role)
    if role.team is None and not role.is_helpdesk:
        return error_response("You are not in a team for this game.", 403)
    action = moves.cancel(game, move_id, request.user, team=None if role.is_helpdesk else role.team)
    if action is None:
        return error_response("That move is no longer planned.", 404)
    return JsonResponse(game_action_to_dict(action))


@login_required
@require_POST
def set_clock(request, game_id, role):
    """Helpdesk only, in a simulated game with a clock of its own (game/clock.py): let the clock run
    (`action=run`), stop it (`pause`), or jump ahead by `minutes=<n>` (`jump`) or to the next
    planned moment (`next`)."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can set the clock.", 403)
    action, minutes = request.POST.get("action"), request.POST.get("minutes", "")
    try:
        if action in ("run", "pause"):
            event = clock.set_running(game, action == "run", request.user)
        elif action == "next":
            event = clock.jump(game, None, request.user)
        elif action == "jump" and is_id(minutes) and len(minutes) < 6:
            event = clock.jump(game, timedelta(minutes=int(minutes)), request.user)
        else:
            return error_response("Choose run, pause, next or jump with a number of minutes.", 400)
    except clock.ClockError as error:
        return error_response(str(error), 409)
    return JsonResponse(game_action_to_dict(event) if event else {"unchanged": True})


@login_required
@require_POST
def set_override(request, game_id, role):
    """Run the game on schedule (`override=schedule`), or force it active or
    inactive (`override=active` / `inactive`). Helpdesk only.

    Forced, it decides both whether players may act and whether live
    positions come in, whatever the game's times (see `Game.is_open` and
    `Game.is_tracking`). Simulated games ignore it.
    """
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can switch the game on or off.", 403)
    if game.always_open:
        return error_response("Simulated games are always on; they have no override.", 400)
    override = request.POST.get("override", "")
    if override not in Game.Override.values:
        return error_response("Choose schedule, active or inactive.", 400)
    with transaction.atomic():
        game = Game.objects.select_for_update().get(id=game.id)
        if game.override == override:
            return JsonResponse({"unchanged": True, "override": override})
        game.override = override
        game.save(update_fields=["override"])
        action = GameAction.objects.create(
            game=game, user=request.user, created_at=now(), event_type="game.override",
            event_content={"override": override},
        )
    return JsonResponse(game_action_to_dict(action))


def helpdesk_team(request, game: Game, role: Role):
    """The team named by `team=<id>` for a request only the helpdesk role may make.

    Returns `(team, error response)`.
    """
    if not role.is_helpdesk:
        return None, error_response("Only the helpdesk can do this.", 403)
    team_id = request.POST.get("team", "")
    team = Team.objects.filter(game=game, id=team_id).first() if is_id(team_id) else None
    if team is None:
        return None, error_response("That team is not part of this game.", 400)
    return team, None


@login_required
@require_POST
def pick_reward(request, game_id, choice_id, role):
    """A team picks one option (`option=<index>`) of a reward it won with several (game/rewards.py),
    or for a claim of its choice the route point (`route_point=<id>`). The helpdesk may pick for a
    team (`team=<id>`). Returns the events."""
    game, role = get_game_and_role(request, game_id, role)
    team, _, error = acting_team(request, game, role)
    if error:
        return error
    option = request.POST.get("option", "").strip()
    route_point = request.POST.get("route_point", "").strip()
    if not is_id(option) and not is_id(route_point):
        return error_response("Pick one of the options.", 400)
    try:
        if is_id(route_point):
            events = rewards.pick_on_map(game, choice_id, team, int(route_point), request.user)
        else:
            events = rewards.pick(game, choice_id, team, int(option), request.user)
    except rewards.RewardError as refusal:
        return error_response(refusal.message, refusal.status)
    return JsonResponse({"events": [game_action_to_dict(e) for e in events]})


@login_required
@require_POST
def settle_review(request, game_id, role, review_id):
    """The helpdesk settles a review of a shortfall (game/shortfalls.py) in one go:
    `choice-<payment id>=<undo|retarget|burn|keep>` per payment it picked for, with
    `team-<payment id>=<id>` for retarget, and `then=<open|write-off|close>`. Returns the events."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response("Only the helpdesk can do this.", 403)
    choices = {}
    for key, choice in request.POST.items():
        if key.startswith("choice-") and is_id(key.removeprefix("choice-")):
            effect_id = int(key.removeprefix("choice-"))
            choices[effect_id] = (choice, request.POST.get(f"team-{effect_id}"))
    try:
        events = shortfalls.settle(game, review_id, choices, request.POST.get("then", ""), request.user)
    except shortfalls.ReviewError as error:
        return error_response(error.message, error.status)
    return JsonResponse({"events": [game_action_to_dict(event) for event in events]})


@login_required
@require_POST
def adjust_coins(request, game_id, role):
    """The helpdesk gives (`amount=5`) or takes (`amount=-5`) a team's coins by hand.

    `note=<text>` says why. The balance may go below 0.
    """
    game, role = get_game_and_role(request, game_id, role)
    team, error = helpdesk_team(request, game, role)
    if error:
        return error
    try:
        amount = int(request.POST.get("amount", ""))
    except ValueError:
        return error_response(f"Give a whole number of {game.term('coins')}.", 400)
    if amount == 0:
        return error_response(f"Give a number of {game.term('coins')} other than 0.", 400)
    if abs(amount) > MAX_COIN_CHANGE:
        return error_response(f"Give at most {MAX_COIN_CHANGE} {game.term('coins')} at a time.", 400)
    note = request.POST.get("note", "").strip()[:200]
    with transaction.atomic():
        coins = change_coins(team, amount, "adjustment", user=request.user, note=note,
                             allow_negative=True, limited=False)
    return JsonResponse(game_action_to_dict(coins))


@login_required
@require_POST
def adjust_score(request, game_id, role):
    """The helpdesk gives (`points=5`) or takes (`points=-5`) a team's points by hand.

    `note=<text>` says why. Everyone sees it: the helpdesk has nothing to hide.
    """
    game, role = get_game_and_role(request, game_id, role)
    team, error = helpdesk_team(request, game, role)
    if error:
        return error
    points = game.term("points")
    try:
        amount = int(request.POST.get("points", ""))
    except ValueError:
        return error_response(f"Give a whole number of {points}.", 400)
    if amount == 0:
        return error_response(f"Give a number of {points} other than 0.", 400)
    if abs(amount) > MAX_SCORE_CHANGE:
        return error_response(f"Give at most {MAX_SCORE_CHANGE} {points} at a time.", 400)
    note = request.POST.get("note", "").strip()[:200]
    with transaction.atomic():
        action = change_score(team, amount, "adjustment", user=request.user, note=note)
    return JsonResponse(game_action_to_dict(action))


@login_required
@require_POST
def set_scores_revealed(request, game_id, role):
    """The helpdesk shows every team's hidden points to everyone (`revealed=1`),
    or hides them again (`revealed=0`), usually at the very end (game/score.py)."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response(f"Only the helpdesk can reveal the {game.term('points')}.", 403)
    revealed = request.POST.get("revealed", "")
    if revealed not in ("0", "1"):
        return error_response("Choose 1 to reveal or 0 to hide.", 400)
    action = reveal_scores(game, revealed == "1", user=request.user)
    if action is None:
        return JsonResponse({"unchanged": True, "revealed": revealed == "1"})
    return JsonResponse(game_action_to_dict(action))


@login_required
@require_POST
def set_scores_hidden(request, game_id, role):
    """The helpdesk hides the scores from the teams (`hidden=1`), each seeing only
    its own, e.g. for the last half hour, or shows them again (`hidden=0`)."""
    game, role = get_game_and_role(request, game_id, role)
    if not role.is_helpdesk:
        return error_response(f"Only the helpdesk can hide the {game.term('points')}.", 403)
    hidden = request.POST.get("hidden", "")
    if hidden not in ("0", "1"):
        return error_response("Choose 1 to hide or 0 to show.", 400)
    action = hide_scores(game, hidden == "1", user=request.user)
    if action is None:
        return JsonResponse({"unchanged": True, "hidden": hidden == "1"})
    return JsonResponse(game_action_to_dict(action))
