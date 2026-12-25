"""Triggered abilities system — event-driven trigger registration and firing.

Provides the core mechanism for registering triggered abilities and firing
events that push matching triggers onto the stack:

- :class:`TriggerRegistration` — dataclass describing a single trigger.
- :class:`TriggerManager` — central registry for triggers with APNAP-ordered
  event firing.

Event types live in :mod:`engine.events` as typed dataclasses.
"""

from __future__ import annotations

import inspect
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable, Iterator, NamedTuple

from engine.events import TriggeredEvent
from engine.stack import StackObject, battlefield_stint_id, capture_activation_context, same_stint

if TYPE_CHECKING:
    from engine.game_state import GameState
    from engine.player import Player


def _required_positional(effect: Callable[..., Any]) -> int:
    """The number of required positional parameters *effect* declares."""
    try:
        params = list(inspect.signature(effect).parameters.values())
    except (TypeError, ValueError):
        return 1
    return len([
        p
        for p in params
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        and p.default is p.empty
    ])


def _effect_wants_controller(effect: Callable[..., Any]) -> bool:
    """Return ``True`` if an *untargeted* trigger effect accepts the fire-time
    controller as a second positional argument — ``effect(game, controller)``.

    Controller-*insensitive* effects keep the historical ``effect(game)``
    signature and return ``False`` (they are invoked with the game alone). A
    controller-*sensitive* untargeted effect ("copy it for the controller",
    "that player draws") declares a second required positional parameter and is
    threaded the immutable fire-time controller, so it never re-reads
    ``source.controller`` at resolution. Every pre-existing untargeted effect is
    one-argument, so this is backward-compatible.
    """
    try:
        params = list(inspect.signature(effect).parameters.values())
    except (TypeError, ValueError):
        return False
    required = [
        p
        for p in params
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        and p.default is p.empty
    ]
    return len(required) >= 2


@dataclass
class TriggerRegistration:
    """Describes a single triggered ability.

    Attributes:
        event_type: The event class (or a base class) this trigger watches.
            The trigger fires for any fired event that is an instance of
            this class, including instances of subclasses.
        condition: Optional callable ``(game, event) -> bool`` that must
            return ``True`` for the trigger to fire.  ``None`` means the
            trigger always fires for its event type.
        effect: Callable executed when the trigger resolves (becomes the
            :attr:`StackObject.on_resolve` callback). For a *targeted* trigger
            (``targeting`` set) it is invoked ``effect(game, targets, context)`` —
            the targets chosen as the trigger was put on the stack and the
            :class:`~engine.stack.ActivationContext` captured then. For an
            *untargeted* trigger with a ``capture`` hook it is invoked
            ``effect(game, controller, event_state)`` — the immutable fire-time
            controller and the per-fire state ``capture`` returned. For a plain
            *untargeted* trigger it is invoked ``effect(game)`` by default, or
            ``effect(game, controller)`` when it declares a second positional
            parameter — a *controller-sensitive* effect ("copy it for the
            controller") is threaded the immutable **fire-time** controller so it
            never re-reads ``source.controller`` at resolution.
        source: The game object (card / permanent) that owns this trigger.
        controller: The player who controls the source at the time of
            registration. Note the *fire-time* controller (the source's current
            controller when the trigger goes on the stack) is what the pipeline
            actually uses for grouping, the stack object, targeting, and the
            context (rule 603.3d/3e); this field is only the fallback for a source
            that no longer has a controller.
        targeting: Optional callable ``(game, event, controller) -> list | None``
            run **as the trigger is put on the stack** (rule 603.3d — a triggered
            ability chooses its targets when it goes on the stack, not when it
            resolves). *controller* is the trigger's controller **determined at
            fire time** (the current controller of :attr:`source`, falling back to
            :attr:`controller` — rule 603.3e), so a source whose control changed
            after registration targets and resolves relative to its *new*
            controller. Return value:

            * a **list** (possibly empty, for an "up to N target" trigger with
              none chosen) — the trigger is put on the stack with those targets;
            * ``None`` — a **required** target has no legal choice, so the
              trigger is **not put on the stack at all** (rule 603.3c). Use the
              empty-list return for the genuinely-optional "up to N" case; reserve
              ``None`` for required targets.

            A ``targeting`` that declares a fourth positional parameter also
            gets this occurrence's :class:`TriggerSource` — its source as it
            was when it triggered — for a target that must be "another" object.

            The chosen targets and a fire-time
            :class:`~engine.stack.ActivationContext` (with the fire-time
            *controller*) are stored on the :class:`~engine.stack.StackObject` and
            passed to ``effect`` at resolution — targets are never re-selected.
        capture: Optional callable ``(game, event, controller) -> Any`` run **as
            the ability triggers** (rule 603.2 — a trigger's event-specific
            facts are fixed then, not when it goes on the stack or resolves). *controller*
            is the same fire-time controller ``targeting`` receives. Its return
            value — arbitrary immutable per-fire state — is stored on the
            :class:`~engine.stack.StackObject` as
            :attr:`~engine.stack.StackObject.event_state` and passed to ``effect``
            as ``effect(game, controller, event_state)`` at resolution. This is
            how a trigger correlates itself to *this* firing's facts (Thousand-Year
            Storm captures the triggering spell's ``StackObject`` and its copy
            count) **without** a mutable source-level slot that later firings would
            clobber. On a targeted trigger it runs right after ``targeting``, and
            ``effect`` is called ``effect(game, targets, context, event_state)``.
        printed: The predefined class of the printed ability this trigger
            comes from (see ADR-017); its stack objects carry it.
        marker: For a delayed triggered ability, an object of its own that it
            is registered under: it does not end as *source* leaves, and it
            stays under *controller*, whoever controls *source* (rule 603.7d).
        granted_at: When an effect gave *source* this ability, on the clock of
            the continuous effects; ``None`` for one that is printed on it or
            that it was made with. Set by :func:`grant_trigger`.
        until_end_of_turn: Whether a granted ability ends in the cleanup step.
    """

    event_type: type[TriggeredEvent]
    condition: Callable[..., bool] | None
    effect: Callable[..., None]
    source: Any
    controller: Player
    targeting: Callable[..., Any] | None = None
    capture: Callable[..., Any] | None = None
    printed: type | None = None
    marker: Any = None
    granted_at: int | None = None
    until_end_of_turn: bool = False


@dataclass(frozen=True)
class TriggerSource:
    """The source of one occurrence of a triggered ability as it was when the
    ability triggered: the physical card and its battlefield stint then.

    A card that has left the battlefield and returned since is a new object
    (rule 400.7), so to that occurrence it is "another" object like any
    other, while it is still the source of an occurrence it triggered after
    returning. ``is_source`` — never ``obj is card`` — is how an "other" or
    "another" check excludes the source.
    """

    card: Any
    stint: int | None

    def is_source(self, game: GameState, obj: Any) -> bool:
        """Whether *obj* is this occurrence's source: the same card, in the
        same battlefield stint it triggered in."""
        return obj is self.card and same_stint(game, obj, self.stint)

    def remains(self, game: GameState) -> bool:
        """Whether the source is still that object on the battlefield."""
        return same_stint(game, self.card, self.stint)


class TriggerManager:
    """Central registry for triggered abilities.

    Triggers are registered when a permanent enters the battlefield (or
    via other game actions) and unregistered when the source leaves.

    :meth:`fire_event` checks all registered triggers of a matching
    event type and evaluates their conditions; each triggered occurrence,
    with its event and fire-time controller, waits until the game next
    settles before a player would receive priority (rule 117.5, 603.3), when
    :meth:`put_pending_on_stack` puts every waiting occurrence on the stack
    as :class:`StackObject` instances, in APNAP order (rule 603.3b):

    * The active player orders all of theirs, through an ordering Player
      Query when there are two or more, and puts them on the stack —
      choosing each one's targets — before the non-active player is asked.
    * The non-active player's then go on top of them the same way.
    """

    def __init__(self) -> None:
        self._triggers: list[TriggerRegistration] = []
        self._batch_depth = 0
        self._pending: list[_Occurrence] = []
        self._held: list[Any] | None = None

    @contextmanager
    def batch(self, game: GameState) -> Iterator[None]:
        """Settle the game when the block ends, for a caller that drives
        events outside the step lifecycle (a declaration or a combat damage
        pass run directly): it reaches the same boundary the game settles at
        before a player would receive priority
        (:func:`~engine.state_based_actions.resolve_state_based_actions`), so
        every ability that triggered in the block goes on the stack together
        (rule 117.5, 603.3b). Nested blocks settle at the outermost; a block
        left by an exception leaves the waiting abilities to the enclosing
        rollback."""
        self._batch_depth += 1
        try:
            yield
        finally:
            self._batch_depth -= 1
        if self._batch_depth == 0:
            from engine.state_based_actions import resolve_state_based_actions

            resolve_state_based_actions(game)

    def register(self, trigger: TriggerRegistration) -> None:
        """Register a triggered ability."""
        self._triggers.append(trigger)

    @contextmanager
    def hold(self) -> Iterator[None]:
        """Keep the triggers of what is unregistered in the block until it
        ends, so permanents that leave together see one another leave."""
        outer, self._held = self._held, []
        try:
            yield
        finally:
            held, self._held = self._held, outer
            for source in held:
                self.unregister(source)

    def unregister(self, source: Any) -> None:
        """Remove all triggers registered by *source* (identity-based)."""
        if self._held is not None:
            self._held.append(source)
            return
        self._triggers = [t for t in self._triggers if (t.marker or t.source) is not source]

    def unregister_own(self, source: Any) -> None:
        """Remove the triggers of what *source* is, which it stops being, and
        keep those that effects have given it. One that has left keeps them all
        until the end of the block that holds them (:meth:`hold`)."""
        if any(held is source for held in self._held or ()):
            return
        self._triggers = [
            t for t in self._triggers if (t.marker or t.source) is not source or t.granted_at is not None
        ]

    def remove_expired(self) -> None:
        """End the abilities granted until end of turn (rule 514.2)."""
        self._triggers = [t for t in self._triggers if not t.until_end_of_turn]

    def fire_event(self, game: GameState, event: TriggeredEvent) -> None:
        """Fire an event: every matching trigger's occurrence waits, with the
        facts fixed as it triggers, until :meth:`put_pending_on_stack` puts it
        on the stack when the game next settles.

        Parameters:
            game: The current game state.
            event: The typed event object.  Triggers registered for the
                event's class or any of its parent classes will fire.
        """
        matching: list[TriggerRegistration] = []
        for trigger in self._triggers:
            if not isinstance(event, trigger.event_type):
                continue
            left = self._last_known(game, trigger, event)
            if _is_lost(trigger, left):
                continue
            if trigger.condition is not None:
                with _as_it_left(trigger.source, left):
                    if not trigger.condition(game, event):
                        continue
            matching.append(trigger)

        if not matching:
            return

        # The controller of each triggered ability is determined when it is put
        # on the stack (rule 603.3d/3e): the source's *current* controller, or
        # the registration-time controller if the source no longer has one (e.g.
        # a leaves-the-battlefield trigger whose source is already gone). This
        # fire-time controller is used **consistently** across the whole
        # pipeline — APNAP grouping, the stack object (targeted *and* untargeted),
        # target selection, and the ActivationContext — so a source that changed
        # hands after registration triggers, orders, and resolves under its new
        # controller.
        # The source of an ability that looks back may already be a new object
        # (rule 400.7), so its controller is read as it last existed (603.10a).
        def _fire_controller(trigger: TriggerRegistration) -> Any:
            if trigger.marker is not None:
                return trigger.controller
            left = self._last_known(game, trigger, event)
            if left is not None:
                return left.controller or trigger.controller
            return getattr(trigger.source, "controller", None) or trigger.controller

        for trigger in matching:
            self._wait(game, trigger, _fire_controller(trigger), event)

    def _last_known(self, game: GameState, trigger: TriggerRegistration, event: TriggeredEvent) -> Any:
        """The source of *trigger* as it last existed on the battlefield, if it is
        what left in *event* or left together with it; otherwise ``None``."""
        left = getattr(event, "last_known", None)
        if left is not None and left.card is trigger.source:
            return left
        if any(source is trigger.source for source in self._held or ()):
            return game.leaving_together.get(id(trigger.source))
        return None

    def trigger_now(self, game: GameState, trigger: TriggerRegistration, controller: Player) -> None:
        """*trigger* — an ability no event registration watches, such as a
        reflexive "when you do" ability (rule 603.12) — triggers now for
        *controller*, and waits like any other until the game next settles."""
        self._wait(game, trigger, controller, None)

    def _wait(self, game: GameState, trigger: TriggerRegistration, controller: Any, event: Any) -> None:
        # An occurrence's event facts are fixed when it triggers (rule 603.2,
        # 603.10a), even though it goes on the stack only when the game settles.
        # A targeted trigger captures right after choosing its targets
        # instead, since what it keeps may depend on them.
        fire_time = trigger.capture is not None and trigger.targeting is None
        state = trigger.capture(game, event, controller) if fire_time else None
        # So is its source's identity: a source that leaves and returns before
        # the occurrence is placed is a new object (rule 400.7), so the
        # occurrence keeps the stint its source had when it triggered.
        self._pending.append(
            _Occurrence(
                trigger=trigger,
                controller=controller,
                event=event,
                captured=state,
                source_stint=battlefield_stint_id(game, trigger.source),
                source_instance=game.refs.instance_id(trigger.source, _zone_of(game, trigger.source)),
            )
        )

    def has_pending(self) -> bool:
        """Whether triggered abilities are waiting to be put on the stack."""
        return bool(self._pending)

    def discard_pending(self) -> None:
        """Drop every waiting occurrence: the game ended before they could be
        put on the stack (rule 104.1)."""
        self._pending = []

    def put_pending_on_stack(self, game: GameState) -> bool:
        """Put every triggered ability waiting since a player last received
        priority on the stack, and return whether there were any (rule
        117.5, 603.3b).

        Each player in APNAP order, starting with the active player, chooses
        the order of all of their own and puts them on the stack, choosing
        targets as each goes on, before the next player is asked. One
        player's placement is an attempt (:func:`engine.attempts.attempt`):
        a rejected choice rolls back only that player's placement, waiting
        occurrences included, and asks again. An ability that triggers while
        these are placed waits for the next settling iteration.
        """
        if game.is_game_over:
            self.discard_pending()
            return False
        if not self._pending:
            return False
        from engine import attempts

        pending, self._pending = self._pending, []
        for player in _apnap(game):
            group = [m for m in pending if m.controller is player]
            if group:
                attempts.attempt(game, lambda group=group: self._place(game, _chosen_order(game, group)))
        others = [m for m in pending if all(m.controller is not p for p in _apnap(game))]
        if others:
            self._place(game, others)
        return True

    def _place(self, game: GameState, ordered: list[_Occurrence]) -> None:
        """Put one player's triggered abilities on the stack in *ordered*
        order, the first at the bottom. Targets are chosen, and their stints
        captured, now; each source's stint is the one it had when it
        triggered."""
        for occurrence in ordered:
            trigger, fire_controller, event, captured = occurrence[:4]
            if trigger.targeting is not None:
                # Choose targets as the trigger goes on the stack.
                if _required_positional(trigger.targeting) >= 4:
                    this = TriggerSource(trigger.source, occurrence.source_stint)
                    chosen = trigger.targeting(game, event, fire_controller, this)
                else:
                    chosen = trigger.targeting(game, event, fire_controller)
                if chosen is None:
                    # A required target with no legal choice — the trigger is not
                    # put on the stack at all (rule 603.3c).
                    continue
                chosen_targets = list(chosen)
                context = _occurrence_context(game, occurrence, chosen_targets)
                stack_obj = StackObject(
                    source=trigger.source,
                    controller=fire_controller,
                    printed=trigger.printed,
                    targets=chosen_targets,
                    activation_context=context,
                )
                if trigger.capture is not None:
                    stack_obj.event_state = trigger.capture(game, event, fire_controller)
                stack_obj.on_resolve = (
                    lambda g, _obj=stack_obj, _trigger=trigger, _req=getattr(chosen, "requirements", None):
                    _resolve_targeted(g, _obj, _trigger, _req)
                )
                game.stack.push(stack_obj)
            elif trigger.capture is not None:
                # Untargeted trigger that captured per-fire event state when it
                # triggered (rule 603.3), stored on this trigger's own
                # StackObject, so two pending triggers of the same source hold
                # independent state. The effect reads the immutable fire-time
                # controller and that state — never a mutable source-level slot.
                event_state = captured
                context = _occurrence_context(game, occurrence, [])
                stack_obj = StackObject(
                    source=trigger.source,
                    controller=fire_controller,
                    printed=trigger.printed,
                    activation_context=context,
                    event_state=event_state,
                )
                effect = trigger.effect
                stack_obj.on_resolve = (
                    lambda g, _c=fire_controller, _e=effect, _s=event_state: _e(
                        g, _c, _s
                    )
                )
                game.stack.push(stack_obj)
            else:
                effect = trigger.effect
                if _effect_wants_controller(effect):
                    # Thread the immutable fire-time controller into a
                    # controller-sensitive untargeted effect (effect(game,
                    # controller)); capture the context for consistency so the
                    # stack object reflects the same fire-time controller.
                    context = _occurrence_context(game, occurrence, [])
                    stack_obj = StackObject(
                        source=trigger.source,
                        controller=fire_controller,
                        printed=trigger.printed,
                        activation_context=context,
                    )
                    stack_obj.on_resolve = (
                        lambda g, _c=fire_controller, _e=effect: _e(g, _c)
                    )
                else:
                    stack_obj = StackObject(
                        source=trigger.source,
                        controller=fire_controller,
                        printed=trigger.printed,
                        on_resolve=effect,
                    )
                game.stack.push(stack_obj)

    def get_triggers(self) -> list[TriggerRegistration]:
        """Return a shallow copy of all registered triggers."""
        return list(self._triggers)

    def get_triggers_for_source(self, source: Any) -> list[TriggerRegistration]:
        """Return all triggers registered by *source* (identity-based)."""
        return [t for t in self._triggers if t.source is source]

    def clear(self) -> None:
        """Remove all registered triggers."""
        self._triggers.clear()


def grant_trigger(game: GameState, trigger: TriggerRegistration, *, until_end_of_turn: bool = False) -> None:
    """Give the permanent ``trigger.source`` the triggered ability *trigger*
    from now on: until it leaves the battlefield, or the turn ends."""
    game.trigger_manager.register(replace(
        trigger, granted_at=game.effect_manager.new_timestamp(), until_end_of_turn=until_end_of_turn,
    ))


def register_delayed_trigger(
    game: GameState,
    event_type: type[TriggeredEvent],
    controller: Player,
    effect: Callable[..., None],
    *,
    source: Any,
    condition: Callable[..., bool] | None = None,
    printed: type | None = None,
) -> None:
    """Create a delayed triggered ability (rule 603.7).

    It triggers only once, the next time an *event_type* event satisfies
    *condition* (603.7b), and is controlled by *controller* (603.7d-e). Its
    source is *source*, the spell or the source of the ability that creates it
    (603.7d-e). It is registered under a marker of its own, so it survives
    *source* leaving the battlefield. *effect* follows the untargeted
    :class:`TriggerRegistration`
    contract: ``effect(game)`` or ``effect(game, controller)``. *printed* is
    the predefined class of the printed ability that creates it.
    """
    marker = object()

    def _once(game: GameState, event: TriggeredEvent) -> bool:
        if condition is not None and not condition(game, event):
            return False
        game.trigger_manager.unregister(marker)
        return True

    game.trigger_manager.register(
        TriggerRegistration(
            event_type=event_type,
            condition=_once,
            effect=effect,
            source=source,
            controller=controller,
            printed=printed,
            marker=marker,
        )
    )


class ChosenTargets(list):
    """The targets :func:`choose_trigger_targets` chose, each with the target
    requirement it was chosen for — built for the ability's controller as it
    was put on the stack — so the ability checks each target against its own
    requirement again as it resolves (rule 608.2b)."""

    def __init__(self, targets: list[Any], requirements: list[Any]) -> None:
        super().__init__(targets)
        self.requirements = list(requirements)
        assert len(self.requirements) == len(self), "one requirement per chosen target"


def _resolve_targeted(game: GameState, obj: StackObject, trigger: TriggerRegistration, requirements: Any) -> None:
    """Resolve a targeted triggered ability (rule 608.2b): each target still
    in the same zone stint is checked again against the whole requirement it
    was chosen for and for protection, and one no longer legal is passed as
    ``None`` in its place. When every target it had is illegal, the ability
    does nothing at all. This is the one place a triggered ability's targets
    are checked as it resolves."""
    from engine.stack import stint_checked_targets

    targets = stint_checked_targets(game, obj.activation_context, obj.targets)
    if requirements is not None:
        targets = still_legal_targets(game, trigger.source, requirements, targets, obj.controller)
    if obj.targets and all(t is None for t in targets):
        return
    if trigger.capture is not None:
        trigger.effect(game, targets, obj.activation_context, obj.event_state)
    else:
        trigger.effect(game, targets, obj.activation_context)


def _is_lost(trigger: TriggerRegistration, left: Any) -> bool:
    """Whether *trigger* is an ability its source has lost to an effect, now or
    as it *left* the battlefield (rules 113.10b, 603.10a). One granted after that
    effect began stays (613.7), and a delayed one is not the source's to lose."""
    lost_at = getattr(left if left is not None else trigger.source, "abilities_lost_at", None)
    return (
        trigger.marker is None
        and lost_at is not None
        and (trigger.granted_at is None or trigger.granted_at < lost_at)
    )


@contextmanager
def _as_it_left(source: Any, left: Any) -> Iterator[None]:
    """For a condition that looks back: *source* has the controller it had as it
    *left* the battlefield, if it did (rule 603.10a)."""
    if left is None or not hasattr(source, "controller"):
        yield
        return
    controller, source.controller = source.controller, left.controller
    try:
        yield
    finally:
        source.controller = controller


class _Occurrence(NamedTuple):
    """One triggered ability waiting to be put on the stack, with the facts
    fixed when it triggered: its fire-time controller, event and captured
    state, and its source's battlefield stint and instance id then
    (rule 400.7, 603.2)."""

    trigger: TriggerRegistration
    controller: Any
    event: TriggeredEvent
    captured: Any
    source_stint: int | None
    source_instance: int


def _occurrence_context(game: GameState, occurrence: _Occurrence, targets: list[Any]) -> Any:
    """The activation context of *occurrence* as it goes on the stack: its
    targets' stints as chosen now, its source's stint as it triggered."""
    context = capture_activation_context(game, occurrence.trigger.source, occurrence.controller, targets)
    return replace(context, source_instance_id=occurrence.source_stint)


def _apnap(game: GameState) -> list[Any]:
    """The players in APNAP order: the active player, then the others in turn
    order (rule 101.4)."""
    players = list(game.players)
    start = next((i for i, p in enumerate(players) if p is game.active_player), 0)
    return players[start:] + players[:start]


def choose_trigger_targets(
    game: GameState, controller: Player, source: Any, requirements: list[Any]
) -> list[Any] | None:
    """Choose a triggered ability's targets as it is put on the stack (rule
    603.3d): one Player Query per target requirement, asked of the ability's
    *controller*, each target distinct from those already chosen.

    Returns ``None`` when a required target has no legal choice, so the
    ability is removed from the stack (rule 603.3c); a declined or
    unavailable optional ("up to one") target is simply left out. The
    result records the requirement each target was chosen for
    (:class:`ChosenTargets`), so the ability checks each target against it
    again as it resolves.
    """
    from engine.casting import CastingError, _query_target

    chosen: list[Any] = []
    chosen_for: list[Any] = []
    for requirement in requirements:
        try:
            target = _query_target(game, controller, source, requirement, exclude=chosen, protect_from=source)
        except CastingError:
            return None
        if target is not None:
            chosen.append(target)
            chosen_for.append(requirement)
    return ChosenTargets(chosen, chosen_for)


def still_legal_targets(
    game: GameState, source: Any, requirements: list[Any], targets: list[Any], controller: Player
) -> list[Any]:
    """*targets* with each one no longer legal on resolution replaced by
    ``None`` (rule 608.2b): it must still be in its requirement's zone, satisfy
    the requirement's whole predicate — the one built for the ability's
    *controller* when it was put on the stack — and not have protection from
    *source* or hexproof. ``requirements[i]`` is the requirement ``targets[i]`` was chosen
    for. Targets are never re-chosen."""
    from engine.casting import _safe_filter
    from engine.protection import has_hexproof_from, has_protection_from

    def _in_zone(obj: Any, zone: Any) -> bool:
        from engine.types import Zone

        if zone is None or any(obj is p for p in game.players):
            return True
        if zone == Zone.STACK:
            return any(obj is o for o in game.stack.objects())
        return any(zone in p.zones and p.zones[zone].contains(obj) for p in game.players)

    checked: list[Any] = []
    earlier: list[Any] = []
    for target, requirement in zip(targets, requirements, strict=True):
        filter_fn = getattr(requirement, "filter_fn", None)
        legal = (
            target is not None
            and _in_zone(target, getattr(requirement, "zone", None))
            and (filter_fn is None or _safe_filter(filter_fn, target, earlier))
            and not has_protection_from(target, source)
            and not has_hexproof_from(game, target, controller)
        )
        checked.append(target if legal else None)
        if legal:
            earlier.append(target)
    return checked


def put_reflexive_trigger(
    game: GameState,
    source: Any,
    controller: Player,
    printed: type,
    effect: Callable[..., None],
    *,
    targets: list[Any] = (),  # type: ignore[assignment]
) -> None:
    """Trigger a reflexive ability ("when you do", rule 603.12) for
    *controller* now. Like any other triggered ability it waits until the game
    next settles, then goes on the stack in APNAP order and its controller's
    chosen order, choosing its *targets* requirements as it goes there (rule
    603.3b, 603.3d); a required target with no legal choice then keeps it off
    the stack (rule 603.3c). *effect* is called ``effect(game, targets,
    controller)`` as for :func:`register_enters_trigger`."""
    from engine.events import TriggeredEvent

    requirements = list(targets)
    trigger = TriggerRegistration(
        event_type=TriggeredEvent,
        condition=None,
        effect=lambda g, chosen, context: effect(g, list(chosen), context.controller),
        source=source,
        controller=controller,
        targeting=lambda g, event, ctrl: choose_trigger_targets(g, ctrl, source, requirements),
        printed=printed,
    )
    game.trigger_manager.trigger_now(game, trigger, controller)


def register_enters_trigger(
    game: GameState,
    source: Any,
    printed: type,
    effect: Callable[..., None],
    *,
    targets: Callable[[GameState, Player], list[Any]] | None = None,
    condition: Callable[[GameState, Player], bool] | None = None,
    source_aware: bool = False,
    knows_source: bool = False,
    remember: Callable[[GameState, Player], Any] | None = None,
    modal: bool = False,
) -> None:
    """Register *source*'s "when this enters" triggered ability: it triggers
    as *source* enters the battlefield and uses the stack like any other.

    Everything about one occurrence is fixed as it is put on the stack and
    kept on its stack object, never read back from *source*: the controller
    (rule 603.3a), the target requirements built for that controller, and
    whatever *remember* returns — a mode chosen while targeting, say.

    *targets*, for a targeted ability, gives its target requirements for the
    fire-time controller; they are chosen as the ability is put on the stack
    (:func:`choose_trigger_targets`), and *effect* is called
    ``effect(game, targets, controller)`` with each chosen target in order,
    ``None`` for one no longer legal on resolution (rule 608.2b, checked by
    :func:`_resolve_targeted`). An untargeted *effect* is called
    ``effect(game, controller)``. *condition* is an intervening "if" clause,
    checked both as the ability triggers and as it resolves (rule 603.4).

    With *source_aware*, *effect* also gets ``source_remains=``: whether
    *source* is still the same object on the battlefield, for an effect that
    acts on it — attaching it, fighting with it, or exiling "until it leaves".
    With *remember*, it gets ``remembered=``.

    With *modal*, *targets* chooses the ability's mode before giving that
    mode's requirements. A chosen mode whose required target has no legal
    choice could not have been chosen (rule 700.2a), so it is rejected and
    the controller chooses again (ADR-017) — the ability is not removed, as
    a nonmodal one with no legal target is (rule 603.3c).

    With *knows_source*, *targets*, *condition* and *effect* each also get
    ``source=``: this occurrence's :class:`TriggerSource`, the source as it
    was when the ability triggered — never as it is when the callback runs.
    An ability that counts or targets "other" or "another" objects excludes
    one with ``source.is_source(game, obj)``, not ``obj is self``: if the
    card leaves and returns before an occurrence is put on the stack or
    resolves, the returned card is another object to that occurrence and
    counts like any other, while a new occurrence of the returned card
    excludes it (rule 400.7). Two occurrences of the same card each keep
    their own.
    """
    from engine.events import EntersBattlefieldTriggeredEvent

    def _this(stint: int | None) -> dict[str, Any]:
        return {"source": TriggerSource(source, stint)} if knows_source else {}

    def _fires(game: GameState, event: Any) -> bool:
        if event.permanent is not source:
            return False
        if condition is None:
            return True
        return condition(game, getattr(source, "controller", None), **_this(battlefield_stint_id(game, source)))

    def _holds(game: GameState, controller: Player, stint: int | None) -> bool:
        return condition is None or condition(game, controller, **_this(stint))

    def _extras(game: GameState, stint: Any, remembered: Any) -> dict[str, Any]:
        extras: dict[str, Any] = _this(stint)
        if source_aware:
            extras["source_remains"] = same_stint(game, source, stint)
        if remember is not None:
            extras["remembered"] = remembered
        return extras

    targeting = None
    capture = None
    if targets is not None:

        def targeting(game: GameState, event: Any, controller: Player, this: TriggerSource) -> list[Any] | None:
            requirements = list(targets(game, controller, **_this(this.stint)))
            chosen = choose_trigger_targets(game, controller, source, requirements)
            if chosen is None and modal:
                from engine.decisions import InvalidPlayerChoiceError

                raise InvalidPlayerChoiceError("the chosen mode has no legal target")
            return chosen

        if remember is not None:

            def capture(game: GameState, event: Any, controller: Player) -> Any:
                return remember(game, controller)

        def _effect(game: GameState, legal: list[Any], context: Any, remembered: Any = None) -> None:
            controller, stint = context.controller, context.source_instance_id
            if _holds(game, controller, stint):
                effect(game, legal, controller, **_extras(game, stint, remembered))

    elif source_aware or knows_source or remember is not None:

        def capture(game: GameState, event: Any, controller: Player) -> Any:
            return battlefield_stint_id(game, source), remember(game, controller) if remember is not None else None

        def _effect(game: GameState, controller: Player, state: Any) -> None:
            stint, remembered = state
            if _holds(game, controller, stint):
                effect(game, controller, **_extras(game, stint, remembered))

    else:

        def _effect(game: GameState, controller: Player) -> None:
            if _holds(game, controller, None):
                effect(game, controller)

    game.trigger_manager.register(
        TriggerRegistration(
            event_type=EntersBattlefieldTriggeredEvent,
            condition=_fires,
            effect=_effect,
            source=source,
            controller=getattr(source, "controller", None),
            targeting=targeting,
            capture=capture,
            printed=printed,
        )
    )


def _chosen_order(game: GameState, group: list[_Occurrence]) -> list[_Occurrence]:
    """*group* — one player's triggered abilities that triggered together — in
    the order its controller puts them on the stack (rule 603.3b).

    Two or more are an ordering Player Query to their controller: an ABILITY
    option per triggered ability, naming its printed ability class, its
    source's instance and its place among that source's abilities in the
    group, every option to be chosen,
    and the first chosen is put on the stack first. Registration order is the
    offered order.
    """
    if len(group) < 2:
        return group
    from engine.decisions import Decision, GameRef
    from engine.queries import PlayerQuery, ask

    controller = group[0].controller
    seat = game.refs.seat_of(controller)
    by_decision: dict[Any, _Occurrence] = {}
    ordinals: dict[int, int] = {}
    for item in group:
        source, printed = item.trigger.source, item.trigger.printed
        ordinal = ordinals[id(source)] = ordinals.get(id(source), -1) + 1
        instance = item.source_instance
        attrs: dict[str, Any] = {"source": instance, "index": ordinal}
        if printed is not None:
            attrs["printed"] = printed
        decision = Decision.ability(
            ref=GameRef(object=frozenset({("instance", instance)}), ability=frozenset({("index", ordinal)})),
            **attrs,
        )
        by_decision[decision] = item
    query = PlayerQuery(
        source=(game.refs.player_decision(controller, seat=seat),),
        prompt="order your triggered abilities: the first chosen is put on the stack first",
        options=tuple(by_decision),
        min=len(by_decision),
        max=len(by_decision),
    )
    return [by_decision[d] for d in ask(controller, query).selected]


def _zone_of(game: GameState, obj: Any) -> str:
    """The zone *obj* is in — the stack when it is in no player's zone."""
    from engine.types import Zone

    for player in game.players:
        for zone in Zone:
            if zone in player.zones and player.zones[zone].contains(obj):
                return zone.value
    return "stack"
