"""The photo book's pages, in a role like the map's (game/roles.py), and its setup pages.

A team opens its own book only: there is no way to name another team in a
team's role. The helpdesk opens any team's book (`?team=<id>`), or without a
team the overview of every book with the photos waiting for review; spectators
who watch every team (`Role.sees_all`) may look, but not act. Other
spectators have no book to open.

The pages are plain forms, so they work without JavaScript; the book's script
only shrinks a photo before it goes (static/js/photo-upload.js) and then asks
for a JSON answer (`Accept: application/json`) instead of a redirect.
"""
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from game import rewards
from game.models import Game, Team
from game.setup_views import edit_url, posted, setup_required
from game.views import game_action_to_dict, get_game_and_role, is_id
from photobook import play
from photobook.feature import PhotoBookFeature
from photobook.forms import PhotoTaskForm
from photobook.models import PhotoBookSettings, PhotoEntry, PhotoTask
from photobook.rewards import reward_for
from uploads.images import NotAPhoto, shrink_upload

logger = logging.getLogger(__name__)


def _book_game(request, game_id, role):
    """The game and role, when the game has its photo book on and the role may open a book."""
    game, role = get_game_and_role(request, game_id, role)
    if not PhotoBookFeature().enabled(game):
        raise Http404("This game has no photo book.")
    if role.team is None and not role.sees_all:
        raise PermissionDenied("Only the teams and the helpdesk have photo books.")
    return game, role


def _team(request, game: Game, role) -> Team | None:
    """Whose book: the role's own team, or for viewers who see every team the one named by `?team=<id>`
    (None: the overview of every book)."""
    if role.team is not None:
        return role.team
    team_id = request.GET.get("team", "")
    if not team_id:
        return None
    team = Team.objects.filter(game=game, id=team_id).first() if is_id(team_id) else None
    if team is None:
        raise Http404("That team is not part of this game.")
    return team


def _pages(game: Game, team: Team) -> list[dict]:
    """The book's pages for `team`: each task with the team's photos for it, newest first."""
    entries = {}
    for entry in PhotoEntry.objects.filter(game=game, team=team).select_related("task").order_by("-created_at", "-id"):
        entries.setdefault(entry.task_id, []).append(entry)
    pages = []
    for number, task in enumerate(PhotoTask.objects.filter(game=game), start=1):
        mine = entries.get(task.id, [])
        latest = mine[0] if mine else None
        pages.append({
            "number": number, "task": task, "entries": mine, "latest": latest,
            "done": latest is not None and latest.is_approved,
            "waiting": latest is not None and latest.is_pending,
            "turned_down": latest is not None and latest.is_turned_down,
        })
    return pages


def _book_context(game: Game, role, team: Team) -> dict:
    settings = PhotoBookSettings.of(game)
    pages = _pages(game, team)
    approved = sum(page["done"] for page in pages)
    return {
        "game": game, "role": role, "team": team, "pages": pages,
        "approved": approved, "total": len(pages),
        "waiting": sum(page["waiting"] for page in pages),
        "tiers": settings.tier_rows(approved),
        # In words: the team itself may know which quest it would get.
        "next_reward": rewards.text(play.next_reward(game, team), game) or "nothing",
        "teams": Team.objects.filter(game=game).order_by("name", "id") if role.sees_all else [],
        "is_own": role.team is not None and role.team.id == team.id,
        "closed_reason": game.closed_reason() if role.team is not None else "",
        "map_url": reverse("game.view", args=[game.id, role.slug]),
        # Back to where a team opened the book from: the Photo book part of the map's Missions view.
        "back_url": reverse("game.view", args=[game.id, role.slug])
        + ("#view=missions&section=photobook" if role.team is not None else ""),
        "back_label": "Missions" if role.team is not None else "Map",
        "book_url": reverse("photobook.index", args=[game.id, role.slug]),
    }


@login_required
def index(request, game_id, role):
    """A team's book, open at its contents: every page, which photos are in, and what they pay.
    The helpdesk without a team: every team's book and the photos waiting for review."""
    game, role = _book_game(request, game_id, role)
    team = _team(request, game, role)
    if team is None:
        return _overview(request, game, role)
    return render(request, "photobook/book.html", _book_context(game, role, team))


@login_required
def summary(request, game_id, role):
    """A team's book in short, for the map's Missions view (static/js/missions.js): how far it is,
    what the next approved photo pays, and each page's state, turned-down pages first so the team
    sees what to take again."""
    game, role = _book_game(request, game_id, role)
    team = _team(request, game, role)
    if team is None:
        raise Http404("Name the team whose book to sum up.")
    context = _book_context(game, role, team)
    book_url = context["book_url"]
    query = f"?team={team.id}" if role.team is None else ""
    pages = [{
        "task": page["task"].id, "number": page["number"], "title": page["task"].title,
        "state": "done" if page["done"] else "waiting" if page["waiting"]
        else "turned_down" if page["turned_down"] else "",
        "url": f"{book_url}{page['task'].id}/{query}",
    } for page in context["pages"]]
    pages.sort(key=lambda page: page["state"] != "turned_down")
    return JsonResponse({
        "team": team.id, "approved": context["approved"], "total": context["total"],
        "waiting": context["waiting"], "next_reward": context["next_reward"],
        "closed_reason": context["closed_reason"], "book_url": book_url + query, "pages": pages,
    })


def _overview(request, game: Game, role):
    waiting = PhotoEntry.objects.filter(game=game, status=PhotoEntry.Status.PENDING) \
        .select_related("task", "team").order_by("created_at", "id")
    teams = Team.objects.filter(game=game).order_by("name", "id")
    # Photos approved and waiting, by team and status.
    counts = {}
    for row in PhotoEntry.objects.filter(game=game, status__in=[PhotoEntry.Status.APPROVED,
                                                                 PhotoEntry.Status.PENDING]) \
            .values("team_id", "status").annotate(n=Count("id")):
        counts.setdefault(row["team_id"], {})[row["status"]] = row["n"]
    return render(request, "photobook/overview.html", {
        "game": game, "role": role, "waiting": waiting,
        "teams": [{"team": team, "approved": counts.get(team.id, {}).get(PhotoEntry.Status.APPROVED, 0),
                   "waiting": counts.get(team.id, {}).get(PhotoEntry.Status.PENDING, 0)} for team in teams],
        "total": PhotoTask.objects.filter(game=game).count(),
        "map_url": reverse("game.view", args=[game.id, role.slug]),
        "book_url": reverse("photobook.index", args=[game.id, role.slug]),
    })


@login_required
def page(request, game_id, role, task_id):
    """One page of a team's book: the photo tacked in, earlier tries, and handing in a new one."""
    game, role = _book_game(request, game_id, role)
    team = _team(request, game, role)
    if team is None:
        raise Http404("Name the team whose book to open.")
    context = _book_context(game, role, team)
    pages = context["pages"]
    index_of = next((i for i, p in enumerate(pages) if p["task"].id == task_id), None)
    if index_of is None:
        raise Http404("That page is not in this game's photo book.")
    current = pages[index_of]
    return render(request, "photobook/page.html", {
        **context,
        "page": current,
        "previous": pages[index_of - 1] if index_of > 0 else None,
        "next": pages[index_of + 1] if index_of + 1 < len(pages) else None,
        # The team itself hands in photos, while the game is open and nothing for the page is live.
        "can_hand_in": context["is_own"] and not context["closed_reason"]
        and not current["done"] and not current["waiting"],
        "team_query": "" if role.team is not None else f"?team={team.id}",
    })


def _wants_json(request) -> bool:
    return "application/json" in request.headers.get("Accept", "")


@login_required
@require_POST
def hand_in(request, game_id, role, task_id):
    """The team hands in a photo for a page of its book (`photo`, a file; `note`, optional).

    The book's own script asks for JSON and goes where `redirect` says, which shows the message.
    The map page (`stay=1`, static/js/photo-first.js) stays where it is: it gets the message to
    show itself, so the message does not wait in the session for the next page."""
    game, role = _book_game(request, game_id, role)
    back = reverse("photobook.page", args=[game.id, role.slug, task_id])

    def refuse(message, status):
        if _wants_json(request):
            return JsonResponse({"error": message}, status=status)
        messages.error(request, message)
        return redirect(back)

    if role.team is None:
        return refuse("Only a team hands in photos for its book.", 403)
    reason = game.closed_reason()
    if reason:
        return refuse(reason, 403)
    try:
        # Decoding and shrinking takes a moment: before any lock.
        shrunk = shrink_upload(request.FILES.get("photo"))
    except NotAPhoto as error:
        return refuse(str(error), 400)
    try:
        entry, _ = play.submit(game, task_id, role.team, request.user, shrunk, request.POST.get("note", ""))
    except play.PhotoBookError as error:
        return refuse(error.message, error.status)
    except OSError:
        # The photo could not be written (a full disk, or a media folder the app may not write to).
        logger.exception("Could not store a photo book photo for task %s in game %s", task_id, game.id)
        return refuse("The server could not save your photo. Please tell the helpdesk.", 503)
    message = "Your photo is in the book. The helpdesk will have a look at it."
    if entry.is_approved:
        # Approved automatically (game.reward_approval).
        message = "Your photo is in the book and approved: it paid its reward."
    elif entry.instant and entry.coins:
        coins = game.term("coin" if entry.coins == 1 else "coins")
        message = (f"Your photo is in the book and paid {entry.coins} {coins}, pending until the helpdesk "
                   f"has had a look at it.")
    elif entry.instant:
        # A choice: the team picks on the map; claims and quests come once the photo is checked.
        message = (f"Your photo is in the book and won a reward to pick on the map. Its {game.term('coins')} "
                   f"stay pending, and claims or quests wait, until the helpdesk has had a look at it.")
    if _wants_json(request) and request.POST.get("stay"):
        return JsonResponse({"message": message})
    messages.success(request, message)
    if _wants_json(request):
        return JsonResponse({"redirect": back})
    return redirect(back)


REVIEWS = {"approve": play.approve, "reject": play.reject, "revoke": play.revoke}


@login_required
@require_POST
def review(request, game_id, role, entry_id, action):
    """The helpdesk approves, rejects (`reason=<why>`) or takes back the approval of a photo,
    then goes back to `next` (a page of this site) or the team's page. Asked for JSON (the
    helpdesk inbox on the map page), it answers {"unchanged", "events"} instead."""
    game, role = _book_game(request, game_id, role)
    if not role.is_helpdesk:
        raise PermissionDenied("Only the helpdesk reviews photos.")
    resolve = REVIEWS.get(action)
    if resolve is None:
        raise Http404("No such review.")
    entry = get_object_or_404(PhotoEntry, game=game, id=entry_id)
    back = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()},
                                           require_https=request.is_secure()):
        back = reverse("photobook.page", args=[game.id, role.slug, entry.task_id]) + f"?team={entry.team_id}"
    try:
        if action == "approve":
            events = resolve(game, entry.id, request.user)
        else:
            events = resolve(game, entry.id, request.user, request.POST.get("reason", ""))
    except play.PhotoBookError as error:
        if _wants_json(request):
            return JsonResponse({"error": error.message}, status=error.status)
        messages.error(request, error.message)
        return redirect(back)
    if _wants_json(request):
        # The helpdesk inbox on the map page: the events, which it applies at once.
        return JsonResponse({"unchanged": not events, "events": [game_action_to_dict(e) for e in events]})
    if not events:
        messages.warning(request, "Someone else reviewed this photo just before you: nothing changed.")
    else:
        entry.refresh_from_db()
        coins = game.term("coin" if abs(entry.coins) == 1 else "coins")
        reward = rewards.text(reward_for(PhotoBookSettings.of(game).reward_tiers,
                                         play.approved_count(entry.team)), game) or "nothing"
        messages.success(request, {
            "approve": f"Approved {entry.team}'s photo for “{entry.task}” ({reward}).",
            "reject": f"Rejected {entry.team}'s photo for “{entry.task}”: they can hand in another"
                      + (f" and gave back {entry.coins} {coins}." if entry.instant and entry.coins else "."),
            "revoke": f"Took back the approval of {entry.team}'s photo for “{entry.task}” "
                      f"({entry.coins} {coins} back).",
        }[action])
    return redirect(back)


# Setting the book up

@setup_required
def task_form(request, game_id, task_id=None):
    """Add a page to the game's photo book, or change one."""
    game = get_object_or_404(Game, id=game_id)
    task = get_object_or_404(PhotoTask, id=task_id, game=game) if task_id else None
    initial = {}
    if task is None:
        last = PhotoTask.objects.filter(game=game).order_by("-position").values_list("position", flat=True).first()
        initial["position"] = (last or 0) + 1
    form = PhotoTaskForm(posted(request), instance=task, initial=initial)
    if request.method == "POST" and form.is_valid():
        form.instance.game = game
        task = form.save()
        messages.success(request, f"Saved the page “{task}”.")
        return redirect(f"{edit_url(game)}#photobook")
    return render(request, "photobook/task_form.html", {"game": game, "task": task, "form": form})


@setup_required
@require_POST
def task_delete(request, game_id, task_id):
    """Delete a page; one teams handed in photos for stays (reset the game first)."""
    task = get_object_or_404(PhotoTask, id=task_id, game_id=game_id)
    if task.entries.exists():
        messages.error(request, f"Teams handed in photos for “{task}”, so it stays. Reset the game first.")
        return redirect("photobook.setup.task_edit", game_id, task.id)
    task.delete()
    messages.success(request, f"Deleted the page “{task}”.")
    return redirect(f"{edit_url(task.game)}#photobook")
