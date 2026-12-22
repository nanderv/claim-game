"""The menu of a game's pages (templates/base.html)."""
from django import template
from django.urls import reverse

from game.features import features
from game.roles import Role

register = template.Library()


@register.simple_tag
def game_menu(game, role):
    """The game's own entries for the menu, when the page is a page of `game`
    opened in `role`; None on every other page, which gets the full menu.

    A page counts as a game page when its context has a game and the Role it
    is open in: the map and the photo book do, the setup pages do not.
    """
    if not game or not isinstance(role, Role):
        return None
    return {
        "url": reverse("game.view", args=[game.id, role.slug]),
        "links": [link for feature in features(game) for link in feature.menu_links(game, role)],
    }
