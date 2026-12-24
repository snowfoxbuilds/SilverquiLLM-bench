"""Card implementation for Vengeful Bloodwitch."""
from __future__ import annotations
from typing import TYPE_CHECKING, Any
from engine.card import ArtifactCreature, Creature
from engine.types import CardType, Keyword, ManaCost, Supertype, Zone
from engine.events import CreatureDiesTriggeredEvent, DiesTriggeredEvent
if TYPE_CHECKING:
    from engine.game_state import GameState
    from cards.registry import CardRegistry


# region Printed abilities — generated from card_spec.json by scripts/generate_printed_classes.py; do not edit


class VengefulBloodwitchAbility1:
    text = 'Whenever this creature or another creature you control dies, target opponent loses 1 life and you gain 1 life.'


# endregion Printed abilities


class VengefulBloodwitch(Creature):
    """Vengeful Bloodwitch — {1}{B} — 1/1 — Vampire Warlock

    Whenever this creature or another creature you control dies, target
    opponent loses 1 life and you gain 1 life.

    FDN collector number 76.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault('name', 'Vengeful Bloodwitch')
        kwargs.setdefault('mana_cost', ManaCost.parse('{1}{B}'))
        kwargs.setdefault('subtypes', {'Vampire', 'Warlock'})
        kwargs.setdefault('base_power', 1)
        kwargs.setdefault('base_toughness', 1)
        kwargs.setdefault('rules_text', 'Whenever this creature or another creature you control dies, target opponent loses 1 life and you gain 1 life.')
        super().__init__(**kwargs)

    def register_triggers(self, game: GameState) -> None:
        from engine.triggers import TriggerRegistration
        source = self

        def _condition(game: Any, event: dict) -> bool:
            creature = event.creature
            controller = getattr(source, 'controller', None)
            if controller is None:
                return False
            creature_ctrl = event.controller
            if creature is source:
                return True
            return isinstance(event, CreatureDiesTriggeredEvent) and creature_ctrl is controller

        def _effect(game: GameState, controller: Any) -> None:
            # The fire-time controller: as the source last existed if it died
            # (rules 603.3a, 603.10a).
            from engine.game import gain_life
            gain_life(game, controller, 1)
            for player in game.players:
                if player is not controller:
                    from engine.game import lose_life
                    lose_life(game, player, 1)
                    break
        controller = getattr(self, 'controller', None) or game.active_player
        game.trigger_manager.register(TriggerRegistration(event_type=DiesTriggeredEvent, condition=_condition, effect=_effect, source=self, controller=controller, printed=VengefulBloodwitchAbility1))
