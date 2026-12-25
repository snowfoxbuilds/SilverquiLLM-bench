"""Card implementation for Arahbo, the First Fang."""
from __future__ import annotations
from typing import TYPE_CHECKING, Any
from cards.fdn.tokens import make_creature_token
from engine.card import Creature
from engine.continuous_effects import ContinuousEffect, DURATION_PERMANENT, Layer, SubLayer
from engine.types import CardType, Color, Keyword, ManaCost, Supertype
from engine.events import EntersBattlefieldTriggeredEvent
if TYPE_CHECKING:
    from engine.game_state import GameState


# region Printed abilities — generated from card_spec.json by scripts/generate_printed_classes.py; do not edit


class ArahboTheFirstFangAbility1:
    text = 'Other Cats you control get +1/+1.'


class ArahboTheFirstFangAbility2:
    text = 'Whenever Arahbo or another nontoken Cat you control enters, create a 1/1 white Cat creature token.'


# endregion Printed abilities


def _is_on_battlefield(game: Any, obj: Any) -> bool:
    """Return True if *obj* is on any player's battlefield."""
    for player in game.players:
        if game.get_battlefield(player).contains(obj):
            return True
    return False

class ArahboTheFirstFang(Creature):
    """Arahbo, the First Fang — {2}{W} — 2/2 — Legendary Cat Avatar.

    Other Cats you control get +1/+1.
    Whenever Arahbo or another nontoken Cat you control enters, create a
    1/1 white Cat creature token.

    FDN collector number 2.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault('name', 'Arahbo, the First Fang')
        kwargs.setdefault('mana_cost', ManaCost.parse('{2}{W}'))
        kwargs.setdefault('subtypes', {'Cat', 'Avatar'})
        kwargs.setdefault('supertypes', {Supertype.LEGENDARY})
        kwargs.setdefault('keywords', Keyword(0))
        kwargs.setdefault('base_power', 2)
        kwargs.setdefault('base_toughness', 2)
        kwargs.setdefault('rules_text', 'Other Cats you control get +1/+1.\nWhenever Arahbo or another nontoken Cat you control enters, create a 1/1 white Cat creature token.')
        super().__init__(**kwargs)
        self._lord_effect_ref: ContinuousEffect | None = None

    # Arahbo's own entry is handled by the "Arahbo or another nontoken Cat"
    # trigger below (its condition returns True for ``permanent is source``).
    # Phase F flipped the engine order so an own-enters trigger registers
    # before the ETB event fires (rule 603.3a); the old on_resolve self-mint
    # workaround was removed to avoid double-minting on Arahbo's own entry.

    def register_triggers(self, game: 'GameState') -> None:
        """Register the lord effect and Cat-ETB token trigger."""
        from engine.game import create_token
        from engine.triggers import TriggerRegistration
        source = self
        controller = getattr(self, 'controller', None) or game.active_player
        if self._lord_effect_ref not in game.effect_manager:

            def _apply_lord(game: Any) -> None:
                ctrl = getattr(source, 'controller', None)
                if ctrl is None or not _is_on_battlefield(game, source):
                    return
                battlefield = game.get_battlefield(ctrl)
                for obj in battlefield.get_all():
                    if obj is source:
                        continue
                    if CardType.CREATURE not in getattr(obj, 'card_types', set()):
                        continue
                    if 'Cat' not in getattr(obj, 'subtypes', set()):
                        continue
                    obj.modified_power += 1
                    obj.modified_toughness += 1
            self._lord_effect_ref = game.effect_manager.add(ContinuousEffect(source=self, layer=Layer.POWER_TOUGHNESS, sublayer=SubLayer.MODIFY_PT, apply=_apply_lord, duration=DURATION_PERMANENT))

        def _etb_condition(game: Any, event: dict) -> bool:
            permanent = event.permanent
            if permanent is None:
                return False
            ctrl = getattr(source, 'controller', None)
            if getattr(permanent, 'controller', None) is not ctrl:
                return False
            if permanent is source:
                return True
            if getattr(permanent, 'is_token', False):
                return False
            if 'Cat' in getattr(permanent, 'subtypes', set()):
                return True
            return False

        def _etb_effect(game: 'GameState', controller: Any) -> None:
            ctrl = controller
            if ctrl is None:
                return
            token = make_creature_token("Cat", {"Cat"}, [Color.WHITE], 1, 1)
            create_token(game, ctrl, token)
        game.trigger_manager.register(TriggerRegistration(event_type=EntersBattlefieldTriggeredEvent, condition=_etb_condition, effect=_etb_effect, source=self, controller=controller, printed=ArahboTheFirstFangAbility2))
