"""Card implementation for Erudite Wizard."""
from __future__ import annotations
from typing import TYPE_CHECKING, Any
from engine.card import Creature
from engine.types import ManaCost
from engine.events import DrawsCardTriggeredEvent
if TYPE_CHECKING:
    from engine.game_state import GameState


# region Printed abilities — generated from card_spec.json by scripts/generate_printed_classes.py; do not edit


class EruditeWizardAbility1:
    text = 'Whenever you draw your second card each turn, put a +1/+1 counter on this creature.'


# endregion Printed abilities


class EruditeWizard(Creature):
    """Erudite Wizard — {2}{U} — 2/3 — Human Wizard.

    Whenever you draw your second card each turn, put a +1/+1 counter on
    this creature.

    FDN collector number 37.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault('name', 'Erudite Wizard')
        kwargs.setdefault('mana_cost', ManaCost.parse('{2}{U}'))
        kwargs.setdefault('subtypes', {'Human', 'Wizard'})
        kwargs.setdefault('base_power', 2)
        kwargs.setdefault('base_toughness', 3)
        kwargs.setdefault('rules_text', 'Whenever you draw your second card each turn, put a +1/+1 counter on this creature.')
        super().__init__(**kwargs)

    def register_triggers(self, game: 'GameState') -> None:
        """Register draw trigger: second card drawn each turn → +1/+1 counter."""
        from engine.game import add_counter
        from engine.triggers import TriggerRegistration
        source = self
        controller = getattr(self, 'controller', None) or game.active_player

        def _draw_condition(game: Any, event: dict) -> bool:
            return event.player is source.controller and event.player.cards_drawn_this_turn == 2

        def _draw_effect(game: 'GameState') -> None:
            add_counter(game, source, '+1/+1', 1)
        game.trigger_manager.register(TriggerRegistration(event_type=DrawsCardTriggeredEvent, condition=_draw_condition, effect=_draw_effect, source=self, controller=controller, printed=EruditeWizardAbility1))
