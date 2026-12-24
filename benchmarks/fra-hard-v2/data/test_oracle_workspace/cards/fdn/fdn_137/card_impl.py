"""Card implementation for Authority of the Consuls."""
from __future__ import annotations
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from engine.card import Enchantment
from engine.types import CardType, Keyword, ManaCost, TargetRequirement, Zone
from engine.events import EntersBattlefieldReplacementEvent, EntersBattlefieldTriggeredEvent
from engine.replacement_effects import ReplacementEffect
if TYPE_CHECKING:
    from engine.game_state import GameState
    from cards.registry import CardRegistry


# region Printed abilities — generated from card_spec.json by scripts/generate_printed_classes.py; do not edit


class AuthorityOfTheConsulsAbility1:
    text = 'Creatures your opponents control enter tapped.'


class AuthorityOfTheConsulsAbility2:
    text = 'Whenever a creature an opponent controls enters, you gain 1 life.'


# endregion Printed abilities


def _is_on_battlefield(game: Any, obj: Any) -> bool:
    """Check if *obj* is on any player's battlefield."""
    for player in game.players:
        if game.get_battlefield(player).contains(obj):
            return True
    return False

class AuthorityOfTheConsuls(Enchantment):
    """Authority of the Consuls — {W} — Creatures opponents control enter tapped.

    Whenever a creature an opponent controls enters, you gain 1 life.

    FDN collector number 137.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault('name', 'Authority of the Consuls')
        kwargs.setdefault('mana_cost', ManaCost.parse('{W}'))
        kwargs.setdefault('rules_text', 'Creatures your opponents control enter tapped.\nWhenever a creature an opponent controls enters, you gain 1 life.')
        super().__init__(**kwargs)

    def register_triggers(self, game: GameState) -> None:
        from engine.triggers import TriggerRegistration
        source = self

        def _condition(game: Any, event: dict) -> bool:
            permanent = event.permanent
            if permanent is None:
                return False
            controller = source.controller
            if controller is None:
                return False
            perm_controller = getattr(permanent, 'controller', None)
            if perm_controller is controller:
                return False
            return CardType.CREATURE in getattr(permanent, 'card_types', set())

        def _effect(game: GameState, controller: Any) -> None:
            if controller is None:
                return
            if hasattr(controller, 'life'):
                from engine.game import gain_life
                gain_life(game, controller, 1)
        controller = getattr(self, 'controller', None) or game.active_player
        game.trigger_manager.register(TriggerRegistration(event_type=EntersBattlefieldTriggeredEvent, condition=_condition, effect=_effect, source=self, controller=controller, printed=AuthorityOfTheConsulsAbility2))

    def register_replacement_effects(self, game: GameState) -> None:
        source = self

        def _condition(game: Any, event: Any) -> bool:
            return (
                CardType.CREATURE in getattr(event.permanent, 'card_types', set())
                and event.controller is not source.controller
            )

        def _enters_tapped(game: Any, event: Any) -> Any:
            event.permanent.is_tapped = True
            return event

        game.replacement_manager.register(ReplacementEffect(
            event_type=EntersBattlefieldReplacementEvent,
            source=self,
            condition=_condition,
            replacement=_enters_tapped,
            controller=self.controller,
            printed=AuthorityOfTheConsulsAbility1,
        ))
