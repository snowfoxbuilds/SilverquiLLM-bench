"""Card implementation for Day of Judgment."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from engine.card import Sorcery
from engine.types import CardType, ManaCost

if TYPE_CHECKING:
    from engine.game_state import GameState


# region Printed abilities — generated from card_spec.json by scripts/generate_printed_classes.py; do not edit


class DayOfJudgmentAbility1:
    text = 'Destroy all creatures.'


# endregion Printed abilities


class DayOfJudgment(Sorcery):
    """Day of Judgment — {2}{W}{W} — Sorcery.

    Destroy all creatures.

    FDN collector number 140.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("name", "Day of Judgment")
        kwargs.setdefault("mana_cost", ManaCost.parse("{2}{W}{W}"))
        kwargs.setdefault("rules_text", "Destroy all creatures.")
        super().__init__(**kwargs)

    def on_resolve(self, game: "GameState") -> None:
        """Destroy all creatures."""
        from engine.game import destroy
        from engine.zones import leaving_together

        creatures = []
        for player in game.players:
            bf = game.get_battlefield(player)
            for obj in bf.get_all():
                if CardType.CREATURE in getattr(obj, "card_types", set()):
                    creatures.append(obj)
        with leaving_together(game, creatures):
            for creature in creatures:
                destroy(game, creature)
