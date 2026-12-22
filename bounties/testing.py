"""Test helpers for bounties."""
from bounties.models import Bounty


def make_bounty(game, landmark, **fields):
    """A bounty of `landmark` in `game`, as a drop would make it (with `fields`, e.g. its reward)."""
    bounty = Bounty.from_landmark(game, landmark, **fields)
    bounty.save()
    return bounty
