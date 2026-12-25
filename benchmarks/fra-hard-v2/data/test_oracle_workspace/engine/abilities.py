"""Activated abilities system — tap-for-mana, loyalty abilities, and general
activated abilities that go on the stack (or resolve immediately for mana
abilities).

Provides:

- :func:`activate_ability` — verify timing → pay costs → resolve immediately
  (mana abilities) or push to the stack (non-mana abilities).
- :func:`tap_cost` — generic tap-cost helper: checks ``not source.is_tapped``
  and taps the source.
- :class:`ActivatedAbilityInstance` — a runtime representation of an activated
  ability with source, controller, cost/effect callables, and metadata.
- :class:`LoyaltyAbilityInstance` — activated ability variant for planeswalker
  loyalty abilities with per-turn restriction and loyalty-counter cost.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from engine.casting import is_sorcery_speed
from engine.types import CardType, Keyword
from engine.triggers import _effect_wants_controller, _required_positional
from engine.stack import (
    ActivationContext,
    StackObject,
    capture_activation_context,
)

if TYPE_CHECKING:
    from engine.game_state import GameState
    from engine.player import Player


class AbilityError(Exception):
    """Raised when an ability activation is illegal."""


# ---------------------------------------------------------------------------
# Runtime ability representations
# ---------------------------------------------------------------------------

@dataclass
class ActivatedAbilityInstance:
    """Runtime representation of an activated ability.

    This captures everything needed to activate and resolve an ability:
    the source permanent, the controlling player, cost/effect callables,
    and whether the ability is a mana ability.

    Attributes:
        source: The permanent that has this ability.
        controller: The player activating the ability — its authoritative
            controller (rule 602.2). :func:`activate_ability` must be called
            with this same player; a mismatch is rejected before any query,
            payment, or stack mutation. This controller (never the source's
            possibly-different current controller) is threaded into the
            ``targeting``/``can_activate`` hooks, the cost, the captured
            :class:`~engine.stack.ActivationContext`, and the resulting
            :class:`~engine.stack.StackObject`.
        cost: A callable ``(game, source) -> bool`` that checks and pays
            the cost. Returns ``True`` if the cost was successfully paid,
            ``False`` otherwise.
        effect: A callable that applies the ability's effect when it resolves.
            Invoked ``effect(game)`` for an untargeted ability, or
            ``effect(game, targets, context)`` when ``targeting`` is set — the
            targets are the ones chosen at activation and stored on the stack
            object, and *context* is the :class:`~engine.stack.ActivationContext`
            captured at activation.
        is_mana_ability: Whether this is a mana ability (resolves
            immediately without using the stack).
        description: Human-readable description of the ability.
        targeting: Optional callable ``(game, source, controller) -> list | None``
            run **at activation, before costs are paid**. Returns the chosen
            targets, or ``None`` to signal no legal target (the ability then
            cannot be activated and no cost is spent). The result is stored on
            the :class:`~engine.stack.StackObject` and passed to ``effect`` at
            resolution — the target is never re-selected there. When set, the
            effect is invoked ``effect(game, targets, context)`` where *context*
            is the :class:`~engine.stack.ActivationContext` captured at activation.
        can_activate: Optional callable ``(game, source, controller) -> bool``
            checked **before** any target query is raised or any cost is paid
            (rule 602.2a). Verifies source-zone and timing restrictions with no
            side effects, so an illegal-timing activation raises no query and
            spends no resources. ``None`` means no extra restriction beyond the
            source's ``_cant_activate`` suppression.
        printed: The predefined class of the printed ability (see ADR-017).
            Its text's cost says whether the ability has a {T} or {Q} cost,
            which a summoning-sick creature cannot pay (rule 302.6); ``cost``
            pays it without checking that.
        granted: Whether *printed* is the ability that grants this one.
    """

    source: Any
    controller: Any  # Player
    cost: Callable[..., bool]
    effect: Callable[..., None]
    is_mana_ability: bool = False
    description: str = ""
    targeting: Callable[..., Any] | None = None
    can_activate: Callable[..., bool] | None = None
    printed: type | None = None
    granted: bool = False


@dataclass
class LoyaltyAbilityInstance:
    """Runtime representation of a planeswalker loyalty ability.

    Loyalty abilities are activated abilities with special restrictions:
    they may only be activated at sorcery speed, and only once per turn
    per source (tracked via ``_activated_this_turn``).

    The cost adjusts the loyalty counters on the source planeswalker.

    Attributes:
        source: The planeswalker permanent.
        controller: The player activating the ability — its authoritative
            controller (rule 602.2). :func:`activate_ability` must be called with
            this same player; a mismatch is rejected before any target query,
            loyalty payment, or stack push.
        loyalty_cost: The loyalty adjustment (positive for ``+N``,
            negative for ``−N``, zero for ``0``).
        effect: A callable for the ability's effect. Invoked ``effect(game)`` for
            an untargeted ability, or ``effect(game, targets, context)`` when
            ``targeting`` is set — the targets chosen at activation and the
            :class:`~engine.stack.ActivationContext` captured then.
        description: Human-readable description.
        targeting: Optional callable ``(game, source, controller) -> list | None``
            run **at activation, before the loyalty cost is paid**. Returns the
            chosen targets (possibly an empty list for an "up to one target"
            ability), or ``None`` when a *required* target has no legal choice
            (the ability then cannot be activated and no loyalty is spent).
        printed: The predefined class of the printed ability (see ADR-017).
    """

    source: Any
    controller: Any  # Player
    loyalty_cost: int = 0
    effect: Callable[..., None] = field(default=lambda _game: None)
    description: str = ""
    targeting: Callable[..., Any] | None = None
    printed: type | None = None


# ---------------------------------------------------------------------------
# Per-turn loyalty tracking
# ---------------------------------------------------------------------------

# Set of (object_id, turn_number) pairs that have already activated a
# loyalty ability this turn.  Callers should call
# ``clear_loyalty_tracking()`` at the start of each turn or manage the
# set externally.
_loyalty_activated_this_turn: set[tuple[int, int]] = set()


def borrowed_abilities(donor, source, *, available=None):
    """Rebind self references in an ability's closures to its new source."""
    import copy
    import types

    def bind(value):
        if value is donor:
            return source
        if isinstance(value, types.MethodType) and value.__self__ is donor:
            return types.MethodType(value.__func__, source)
        if isinstance(value, types.FunctionType):
            def cell(item):
                return (lambda: item).__closure__[0]
            closure = tuple(cell(bind(c.cell_contents)) for c in value.__closure__) if value.__closure__ else None
            defaults = tuple(bind(item) for item in value.__defaults__) if value.__defaults__ else None
            result = types.FunctionType(value.__code__, value.__globals__, value.__name__, defaults, closure)
            result.__kwdefaults__ = value.__kwdefaults__
            return result
        return value

    ordinary = donor.get_activated_abilities()
    mana = getattr(donor, 'get_mana_abilities', lambda: [])()
    for original in ordinary + [item for item in mana if item not in ordinary]:
        ability = copy.copy(original)
        for name in ('cost', 'effect', 'mana_produced', 'targeting', 'can_activate'):
            if hasattr(ability, name):
                setattr(ability, name, bind(getattr(ability, name)))
        original_cost = ability.cost
        def cost(game, permanent, original_cost=original_cost, available=available):
            if available is not None and not available(game):
                return False
            return original_cost(game, permanent)
        ability.cost = cost
        yield ability


def clear_loyalty_tracking() -> None:
    """Clear the loyalty-activated-this-turn tracker.

    Should be called at the start of each turn so that planeswalkers may
    activate loyalty abilities again.
    """
    _loyalty_activated_this_turn.clear()


def _has_activated_loyalty_this_turn(source: Any, turn_number: int) -> bool:
    """Return ``True`` if *source* already used a loyalty ability this turn."""
    obj_id = getattr(source, "object_id", id(source))
    return (obj_id, turn_number) in _loyalty_activated_this_turn


def forget_loyalty_activations(source: Any) -> None:
    """*source* changed zones, and the new object it became has activated no
    loyalty ability (rule 400.7)."""
    obj_id = getattr(source, "object_id", id(source))
    for entry in [entry for entry in _loyalty_activated_this_turn if entry[0] == obj_id]:
        _loyalty_activated_this_turn.discard(entry)


def _mark_loyalty_activated(source: Any, turn_number: int) -> None:
    """Record that *source* used a loyalty ability this turn."""
    obj_id = getattr(source, "object_id", id(source))
    _loyalty_activated_this_turn.add((obj_id, turn_number))


# ---------------------------------------------------------------------------
# Tap cost helper
# ---------------------------------------------------------------------------

def tap_cost(game: GameState, source: Any) -> bool:
    """Generic tap-cost function.

    Checks that the source is not already tapped.  If untapped, taps it
    (sets ``source.is_tapped = True``) and returns ``True``.  If already
    tapped, returns ``False`` (cost cannot be paid).

    Parameters:
        game: The current game state (unused here but kept for a
            consistent ``(game, source) -> bool`` cost signature).
        source: The permanent to tap.

    Returns:
        ``True`` if the cost was successfully paid (source was untapped
        and is now tapped), ``False`` otherwise.
    """
    if getattr(source, "is_tapped", False):
        return False
    source.is_tapped = True
    return True


_QUOTED = re.compile(r'"([^"]*)"')


def has_tap_symbol_cost(printed: type | None, granted: bool = False) -> bool:
    """Whether the printed ability's cost includes the tap symbol {T} or the
    untap symbol {Q}: its text before the first colon outside quotation marks.
    A text with no such colon grants a quoted ability ('Enchanted creature has
    "{T}: ..."'), and the cost is the quoted ability's; so it is for an ability
    *granted* by one with a cost of its own. Tapping something in
    words ("Tap an untapped creature you control") is not the symbol, and an
    ability with no predefined class has no printed cost to read."""
    text = getattr(printed, "text", None) or ""
    unquoted = _QUOTED.sub(lambda quoted: " " * len(quoted.group()), text)
    if ":" in unquoted and not granted:
        costs = [text[: unquoted.index(":")]]
    else:
        costs = [quoted.split(":", 1)[0] for quoted in _QUOTED.findall(text) if ":" in quoted]
    return any("{T}" in cost or "{Q}" in cost for cost in costs)


def _summoning_sick(game: GameState, source: Any) -> bool:
    """Whether *source* is a creature permanent that has not been under its
    controller's control continuously since their most recent turn began and
    lacks haste (rule 302.6)."""
    return (
        CardType.CREATURE in getattr(source, "card_types", ())
        and getattr(source, "summoning_sick", False)
        and Keyword.HASTE not in getattr(source, "keywords", Keyword(0))
        and any(game.get_battlefield(player).contains(source) for player in game.players)
    )


# ---------------------------------------------------------------------------
# Activate ability — main entry point
# ---------------------------------------------------------------------------

def activate_ability(
    game: GameState,
    player: Any,  # Player
    ability: ActivatedAbilityInstance | LoyaltyAbilityInstance,
) -> None:
    """Activate an ability.

    Pipeline
    --------
    1. **Timing check** — mana abilities bypass timing entirely and
       resolve immediately.  Regular (non-mana) activated abilities
       can be activated whenever a player has priority (instant speed);
       priority enforcement is handled externally by
       ``priority_loop``, not here.  **Only loyalty abilities** carry
       a sorcery-speed restriction.
    2. **Pay costs** — invoke the ability's cost callable.  For loyalty
       abilities, adjust loyalty counters and enforce once-per-turn.
    3. **Resolve or push to stack** — mana abilities resolve
       immediately; all other abilities are pushed onto the game stack
       as :class:`StackObject` instances.

    Parameters:
        game: The current game state.
        player: The player activating the ability.
        ability: The ability to activate (an
            :class:`ActivatedAbilityInstance` or
            :class:`LoyaltyAbilityInstance`).

    Raises:
        AbilityError: If the activation is illegal (timing, cost, or
            once-per-turn restriction).
    """
    if isinstance(ability, LoyaltyAbilityInstance):
        _activate_loyalty_ability(game, player, ability)
    elif isinstance(ability, ActivatedAbilityInstance):
        _activate_regular_ability(game, player, ability)
    else:
        raise AbilityError(f"Unknown ability type: {type(ability)}")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _activate_regular_ability(
    game: GameState,
    player: Any,
    ability: ActivatedAbilityInstance,
) -> None:
    """Activate a regular (non-loyalty) activated ability.

    Sequence (rule 602.2): authorization → legality → target selection → cost
    payment → push. Authorization and legality are verified *before* any target
    query is raised or any cost is paid, so an illegal or unauthorized
    activation (wrong player, wrong timing, source off the battlefield) consumes
    no target intent and spends no resources.
    """
    source = ability.source

    # 1. Authorization (rule 602.2): the player activating the ability *is* its
    #    controller, and that must be the ability's declared controller. We do
    #    not silently substitute the source's current controller here — a
    #    permanent's controller is not automatically entitled to activate an
    #    instance another player set up, and authorization must never rewrite
    #    who the activating player is. Whether that controller may *legally*
    #    activate this ability (e.g. does it actually control the source?) is a
    #    ``can_activate`` concern, checked below. The authorized controller is
    #    the one threaded into targeting, the cost, the activation context, and
    #    the stack object.
    controller = ability.controller if ability.controller is not None else player
    if player is not controller:
        raise AbilityError(
            "Cannot activate ability — the activating player is not the "
            "ability's controller"
        )

    # 2. Check "can't activate" restriction (e.g. Arrest).
    if getattr(source, "_cant_activate", False):
        raise AbilityError(
            "Cannot activate ability — source's activated abilities are suppressed"
        )

    # 3. Activation legality — source-zone and timing restrictions (rule
    #    602.2a), checked BEFORE raising any target query or paying any cost.
    if ability.can_activate is not None and not ability.can_activate(
        game, source, controller
    ):
        raise AbilityError(
            "Cannot activate ability — activation is illegal (timing or zone)"
        )

    # 3b. A summoning-sick creature cannot activate an ability whose cost has
    #     {T} or {Q} (rule 302.6), mana abilities included. Known from the
    #     printed cost, before anything is chosen or paid.
    if _summoning_sick(game, source) and has_tap_symbol_cost(ability.printed, ability.granted):
        raise AbilityError(
            "Cannot activate ability — a creature's {T} or {Q} ability needs it "
            "under its controller's control since their most recent turn began"
        )

    # 4. Choose targets (rule 602.2b/2c) — BEFORE paying costs, so an ability
    #    with no legal target cannot be activated and spends no mana. The chosen
    #    targets are stored on the stack object and are not re-selected at
    #    resolution.
    chosen_targets: list[Any] = []
    context: ActivationContext | None = None
    if ability.targeting is not None:
        # Mana abilities cannot target (rule 605.1a); reject the combination
        # explicitly rather than calling the wrong effect signature.
        if ability.is_mana_ability:
            raise AbilityError("A mana ability cannot target")
        chosen = ability.targeting(game, source, controller)
        if chosen is None:
            raise AbilityError("Cannot activate ability — no legal target")
        chosen_targets = list(chosen)
        # 5. Capture the immutable activation context (authorized controller +
        #    source/target stints) now, while the source and targets are in
        #    their activation zones, and before the cost mutates anything.
        context = capture_activation_context(game, source, controller, chosen_targets)
    elif not ability.is_mana_ability:
        # Untargeted abilities keep the source's stint too, so an effect that
        # refers to its source can find it after a sacrifice cost (608.2h).
        context = capture_activation_context(game, source, controller, [])

    # 6. Pay costs
    cost_paid = ability.cost(game, source)
    if not cost_paid:
        raise AbilityError("Cannot activate ability — cost could not be paid")

    # 7. Resolve or push
    if ability.is_mana_ability:
        # Mana abilities resolve immediately without using the stack.
        ability.effect(game)
    else:
        # Push to stack for resolution. A targeted ability's effect reads the
        # activation-time targets and context off the stack object; an untargeted
        # effect keeps the historical ``effect(game)`` signature.
        stack_obj = StackObject(
            source=source,
            controller=controller,
            targets=chosen_targets,
            is_mana_ability=False,
            activation_context=context,
            printed=ability.printed,
        )
        if ability.targeting is not None:
            effect = ability.effect
            stack_obj.on_resolve = (
                lambda g, _obj=stack_obj, _effect=effect: _effect(
                    g, _obj.targets, _obj.activation_context
                )
            )
        elif _required_positional(ability.effect) >= 3:
            # effect(game, controller, context): it also refers to its source
            # as it existed when activated (see engine.last_known.as_it_exists).
            effect = ability.effect
            stack_obj.on_resolve = (
                lambda g, _effect=effect, _controller=controller, _context=context: _effect(
                    g, _controller, _context
                )
            )
        elif _effect_wants_controller(ability.effect):
            # An untargeted effect that names the ability's controller gets
            # the activating player, not the source's controller at resolution
            # — the source may have left the battlefield (e.g. sacrificed as a
            # cost) and become a new object since (rules 602.2, 400.7).
            effect = ability.effect
            stack_obj.on_resolve = (
                lambda g, _effect=effect, _controller=controller: _effect(g, _controller)
            )
        else:
            stack_obj.on_resolve = ability.effect
        game.stack.push(stack_obj)


def _activate_loyalty_ability(
    game: GameState,
    player: Any,
    ability: LoyaltyAbilityInstance,
) -> None:
    """Activate a planeswalker loyalty ability.

    Sequence (rule 602.2, mirroring the activated-ability path): authorization →
    legality (sorcery-speed timing + once-per-turn) → target selection → loyalty
    payment → push. Targets are chosen *before* the loyalty cost is paid, so a
    required-target ability with no legal target spends no loyalty.
    """
    source = ability.source

    # 1. Authorization — the activating player is the ability's controller.
    controller = ability.controller if ability.controller is not None else player
    if player is not controller:
        raise AbilityError(
            "Cannot activate loyalty ability — the activating player is not the "
            "ability's controller"
        )

    # 2. Timing — loyalty abilities are sorcery speed only.
    if not is_sorcery_speed(game, controller):
        raise AbilityError(
            "Cannot activate loyalty ability — sorcery-speed timing not met"
        )

    # 3. Once-per-turn restriction.
    turn_number = getattr(game, "turn_number", 0)
    if _has_activated_loyalty_this_turn(source, turn_number):
        raise AbilityError(
            "Cannot activate loyalty ability — already activated this turn"
        )

    # 4. Choose targets (before paying the loyalty cost). ``None`` means a
    #    required target has no legal choice — abort without spending loyalty.
    #    An empty list is legal ("up to one target" with nothing chosen).
    chosen_targets: list[Any] = []
    context: ActivationContext | None = None
    if ability.targeting is not None:
        chosen = ability.targeting(game, source, controller)
        if chosen is None:
            raise AbilityError(
                "Cannot activate loyalty ability — no legal target"
            )
        chosen_targets = list(chosen)
        context = capture_activation_context(
            game, source, controller, chosen_targets
        )
    else:
        context = capture_activation_context(game, source, controller, [])

    # 5. Pay loyalty cost.
    current_loyalty = getattr(source, "loyalty", 0)
    new_loyalty = current_loyalty + ability.loyalty_cost
    if new_loyalty < 0:
        raise AbilityError(
            f"Cannot activate loyalty ability — insufficient loyalty "
            f"(have {current_loyalty}, need {-ability.loyalty_cost})"
        )
    source.loyalty = new_loyalty

    # 6. Mark as activated this turn.
    _mark_loyalty_activated(source, turn_number)

    # 7. Push to stack.
    stack_obj = StackObject(
        source=source,
        controller=controller,
        targets=chosen_targets,
        is_mana_ability=False,
        activation_context=context,
        printed=ability.printed,
    )
    if ability.targeting is not None:
        effect = ability.effect
        stack_obj.on_resolve = (
            lambda g, _obj=stack_obj, _effect=effect: _effect(
                g, _obj.targets, _obj.activation_context
            )
        )
    elif _required_positional(ability.effect) >= 3:
        effect = ability.effect
        stack_obj.on_resolve = (
            lambda g, _effect=effect, _controller=controller, _context=context: _effect(
                g, _controller, _context
            )
        )
    elif _effect_wants_controller(ability.effect):
        # As for activated abilities: the activating player, not the
        # planeswalker's controller at resolution (rules 602.2, 400.7).
        effect = ability.effect
        stack_obj.on_resolve = (
            lambda g, _effect=effect, _controller=controller: _effect(g, _controller)
        )
    else:
        stack_obj.on_resolve = ability.effect
    game.stack.push(stack_obj)
