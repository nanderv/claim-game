"""Goals on the map page (where teams stand) and on the setup pages."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from game.models import Game
from game.setup_views import edit_url, posted, setup_required
from game.views import get_game_and_role
from goals.feature import GoalsFeature
from goals.forms import GoalForm
from goals.models import Goal
from goals.scoring import standings, track_goals

# The map page


@login_required
def goal_standings(request, game_id, role):
    """Every goal with each team's measure and points as the map is now."""
    game, _ = get_game_and_role(request, game_id, role)
    return JsonResponse({"goals": standings(game, for_page=True) if GoalsFeature().enabled(game) else []})


# The setup pages


@setup_required
def goal_form(request, game_id, goal_id=None):
    game = get_object_or_404(Game, id=game_id)
    goal = get_object_or_404(Goal, id=goal_id, game=game) if goal_id else None
    form = GoalForm(posted(request), instance=goal, game=game)
    if request.method == "POST" and form.is_valid():
        form.instance.game = game
        goal = form.save()
        if GoalsFeature().enabled(game):
            # A new or changed goal counts in the score straight away.
            track_goals(game)
        messages.success(request, "Saved the goal.")
        return redirect(f"{edit_url(game)}#goals")
    return render(request, "goals/goal_form.html", {"form": form, "game": game, "goal": goal})


@setup_required
@require_POST
def goal_delete(request, game_id, goal_id):
    goal = get_object_or_404(Goal, id=goal_id, game_id=game_id)
    if goal.gave_points():
        messages.error(request, "That goal gave teams points already, so it stays with them.")
    else:
        goal.delete()
        messages.success(request, "Deleted the goal.")
    return redirect(f"{edit_url(goal.game)}#goals")
