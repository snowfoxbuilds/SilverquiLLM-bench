"""Card implementation for Time Stop."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from engine.card import Instant
from engine.card_queries import choose_object
from engine.types import ManaCost, Zone

if TYPE_CHECKING:
    from engine.game_state import GameState


# region Printed abilities — generated from card_spec.json by scripts/generate_printed_classes.py; do not edit


class TimeStopAbility1:
    text = 'End the turn. (Exile all spells and abilities, including this spell. The player whose turn it is discards down to their maximum hand size. Damage heals and "this turn" and "until end of turn" effects end.)'


# endregion Printed abilities


class TimeStop(Instant):
    """Time Stop — {4}{U}{U} — Instant.

    End the turn. (Exile all spells and abilities on the stack, including
    this card. The player whose turn it is discards down to their maximum
    hand size. Damage heals and "this turn" and "until end of turn" effects
    end.)

    FDN collector number 166.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("name", "Time Stop")
        kwargs.setdefault("mana_cost", ManaCost.parse("{4}{U}{U}"))
        kwargs.setdefault(
            "rules_text",
            "End the turn.",
        )
        super().__init__(**kwargs)

    def on_resolve(self, game: "GameState") -> None:
        """End the turn — exile everything on the stack, clean up."""
        from engine.stack import move_spell_off_stack

        for stack_obj in list(game.stack.objects()):
            move_spell_off_stack(game, stack_obj, Zone.EXILE)

        # Discard down to max hand size for active player
        active = game.active_player
        if active is not None:
            max_hand = getattr(active, "max_hand_size", 7)
            hand = active.zones[Zone.HAND]
            hand_cards = list(hand.get_all())
            while len(hand_cards) > max_hand:
                from engine.game import discard
                chosen = choose_object(
                    game, active, hand_cards, "Discard down to hand size", source_card=self
                )
                if chosen is not None:
                    discard(game, active, chosen)
                    hand_cards.remove(chosen)
                else:
                    break

        # ENGINE LIMITATION: Full "end the turn" implementation would need
        # to clear damage, remove until-end-of-turn effects, skip remaining
        # phases, and go directly to cleanup. The engine doesn't have a
        # phase-skipping mechanism.
        game._turn_ended = True  # noqa: SLF001
