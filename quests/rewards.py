"""Quests as rewards (game/rewards.py): a specific quest from the deck, or a random draw.

A specific quest goes straight into the team's hand, unless it holds that quest already.
A random draw shows the team some quests it does not hold yet to keep some of, as the
helpdesk's draws do (quests/play.py `draw`). One that comes while the team still has a
draw open waits its turn, so several rewards with a random quest each give a draw.

Formulas name a specific quest by id. A copy of the game (game/copying.py) has the
same deck under new ids: the nth quest of the source becomes the nth of the copy.
"""
import re

from django.core.exceptions import ValidationError

from game.rewards import Given, RewardKind
from quests.models import Quest, QuestSettings


def _quests_on(game) -> bool:
    return QuestSettings.of(game).enabled


def _label(quest: Quest) -> str:
    return quest.name or str(quest)


class QuestReward(RewardKind):
    key = "quest"
    label = "Specific quest"

    def enabled(self, game):
        return _quests_on(game)

    def builder(self, game):
        return {"quests": [{"id": q.id, "label": _label(q)} for q in Quest.objects.filter(game=game)]}

    def clean(self, part, game):
        quest_id = part.get("quest")
        if isinstance(quest_id, str) and quest_id.isdigit():
            quest_id = int(quest_id)
        if not isinstance(quest_id, int) or not Quest.objects.filter(game=game, id=quest_id).exists():
            raise ValidationError("Pick a quest from the game's deck.")
        return {"kind": self.key, "quest": quest_id}

    def text(self, part, game, public=False):
        if public:
            return "a quest"
        quest = Quest.objects.filter(game=game, id=part["quest"]).first()
        return f"quest “{_label(quest)}”" if quest else "a quest that left the deck"

    def detail(self, part, game):
        """The quest's card (quests.js questCard), for the team picking between rewards."""
        quest = Quest.objects.filter(game=game, id=part["quest"]).first()
        return {"quest": quest.to_dict()} if quest else {}

    def parse(self, text, game):
        match = re.fullmatch(r"quest\s+(.+)", text.strip(), re.IGNORECASE)
        if not match:
            return None
        wanted = match[1].strip().strip("“”\"")
        if re.fullmatch(r"#\d+", wanted):
            return {"kind": self.key, "quest": int(wanted[1:])}
        found = [q.id for q in Quest.objects.filter(game=game) if _label(q).casefold() == wanted.casefold()]
        if len(found) != 1:
            raise ValidationError(f"The deck has {'no' if not found else 'several'} quests called “{wanted}”"
                                  + ("" if not found else ": name it by its number, e.g. “quest #12”") + ".")
        return {"kind": self.key, "quest": found[0]}

    def grant(self, game, team, part, user):
        from quests.play import QuestError, give

        quest = Quest.objects.filter(game=game, id=part["quest"]).first()
        if quest is None:
            return [Given("a quest", False, "it left the deck")]
        try:
            give(team, quest, user, reward=True)
        except QuestError as error:
            return [Given("a quest", False, str(error))]
        return [Given("a quest")]

    def copy(self, part, source, game):
        source_ids = list(Quest.objects.filter(game=source).values_list("id", flat=True))
        copy_ids = list(Quest.objects.filter(game=game).values_list("id", flat=True))
        if len(source_ids) != len(copy_ids) or part["quest"] not in source_ids:
            return None  # the deck did not come along
        return {**part, "quest": copy_ids[source_ids.index(part["quest"])]}


class DrawReward(RewardKind):
    key = "draw"
    label = "Random quest"

    def enabled(self, game):
        return _quests_on(game)

    def clean(self, part, game):
        try:
            show, keep = int(part.get("show") or 1), int(part.get("keep") or 1)
        except (TypeError, ValueError):
            raise ValidationError("Give how many quests a draw shows and how many the team keeps.") from None
        if not 1 <= keep <= show <= 20:
            raise ValidationError("A draw shows 1 to 20 quests, and the team keeps 1 up to as many as it shows.")
        return {"kind": self.key, "show": show, "keep": keep}

    def text(self, part, game, public=False):
        show, keep = part["show"], part["keep"]
        if show == keep:
            return "random quest" if keep == 1 else f"{keep} random quests"
        return f"random quest{'' if keep == 1 else 's'} (draw {show}, keep {keep})"

    def parse(self, text, game):
        text = text.strip()
        match = re.fullmatch(r"(?:(\d+)\s+)?random\s+quests?(?:\s*\(\s*(?:draw\s*)?(\d+)\s*[,/]\s*(?:keep\s*)?(\d+)\s*\))?",
                             text, re.IGNORECASE)
        if not match:
            return None
        count, show, keep = match.groups()
        if show:
            return {"kind": self.key, "show": int(show), "keep": int(keep)}
        n = int(count or 1)
        return {"kind": self.key, "show": n, "keep": n}

    def grant(self, game, team, part, user):
        from quests.play import QuestError, draw

        text = self.text(part, game)
        try:
            draw(team, part["show"], part["keep"], user=user)
        except QuestError as error:
            return [Given(text, False, str(error))]
        return [Given(text)]
