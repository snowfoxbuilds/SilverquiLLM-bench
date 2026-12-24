"""The spell/ability stack with LIFO resolution and priority passing."""

from __future__ import annotations

import copy
import dataclasses
import functools
import types
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from engine.types import Zone

if TYPE_CHECKING:
    from engine.game_state import GameState
    from engine.player import Player


@dataclass(frozen=True)
class ActivationContext:
    """Immutable snapshot of an activated ability's activation-time identity.

    Captured once at activation (rule 602.2) and stored on the
    :class:`StackObject`, so an ability that is already on the stack keeps its
    activation-time controller and the *stints* of its source and targets even
    when zone changes reuse the same Python objects (see
    ``GameRefsRegistry.instance_id`` — a zone change mints a new stint id).

    A resolving effect revalidates against this context; it never re-selects
    targets. Because the context lives on the stack object (not on a mutable
    field of the source permanent), two activations of the same source may
    coexist on the stack without clobbering each other.

    Attributes:
        controller: The player who activated the ability (the ability's
            controller). "Target creature you control" is evaluated relative to
            this player, not the source's possibly-changed current controller.
        source_instance_id: The source's battlefield stint id at activation, or
            ``None`` if the source was not on the battlefield.
        target_instance_ids: The battlefield stint id of each chosen target at
            activation (``None`` for a target not on the battlefield), positionally
            aligned with :attr:`StackObject.targets`.
    """

    controller: Any
    source_instance_id: int | None = None
    target_instance_ids: tuple[int | None, ...] = ()


@dataclass
class StackObject:
    """An object on the stack representing a spell or ability.

    Attributes:
        source: The card or ability that created this stack object.
        controller: The player who controls this stack object.
        targets: The chosen targets for the spell/ability.
        on_resolve: Callback invoked when this object resolves.
        is_mana_ability: Whether this is a mana ability (resolves immediately).
        activation_context: For activated abilities, the immutable
            :class:`ActivationContext` captured at activation (``None`` for
            spells and untargeted abilities that need no revalidation).
        event_state: Immutable per-fire state a triggered ability captured when
            it was put on the stack (rule 603.3), via its
            :attr:`~engine.triggers.TriggerRegistration.capture` hook — e.g.
            Thousand-Year Storm's triggering-spell StackObject and copy count.
            ``None`` for spells and triggers with no capture hook. Owned by this
            one trigger instance, so two pending triggers of the same source do
            not share or clobber it.
        prior_qualifying_casts: For a spell StackObject that is an instant or
            sorcery cast, the number of instant/sorcery spells its controller had
            already cast this turn *before* this one — the immutable prior-cast
            count of this exact cast occurrence, captured at the authoritative
            cast site (:func:`engine.casting.cast_spell` / ``cast_spell_free``)
            from :meth:`engine.player.Player.record_instant_or_sorcery_cast`.
            Because each cast mints a new StackObject (a recast object leaves and
            returns), this count belongs to the occurrence, not the mutable card,
            and is read directly by Thousand-Year Storm rather than reconstructed
            by excluding the triggering spell from cast history by identity.
            ``None`` for anything that is not a qualifying-spell cast (copies —
            which are not casts — abilities, triggers, and permanent spells).
        departure_zone: For a spell whose *stack-departure* destination is
            overridden by the way it was cast: a spell cast via flashback is
            exiled instead of being put anywhere else **any time it would leave
            the stack** (rule 702.34a) — when it resolves, when it is countered,
            and when it fizzles alike. The override is a property of this one
            cast occurrence, so it rides on the StackObject (like
            ``activation_context`` / ``prior_qualifying_casts``), never on the
            mutable card. ``None`` uses the caller's default (permanents →
            battlefield on resolution, otherwise → owner's graveyard). Set only
            by an explicit cast mode (``cast_spell_free(...,
            mode=CastMode.FLASHBACK)``) and applied by
            :func:`move_spell_off_stack` — the single primitive through which
            every spell leaves the stack.
        is_spell: ``True`` iff this stack object is a **spell** — a cast
            occurrence pushed by :func:`engine.casting.cast_spell` /
            ``cast_spell_free``, or a spell copy from :func:`copy_spell`
            (a copy of a spell is a spell on the stack, rule 707.10a).
            Triggered and activated abilities keep the default ``False``: an
            ability may share its ``source`` card with a pending spell, but it
            is not that spell — "counter target spell" effects and
            ``Zone.STACK`` target enumeration select spell occurrences by this
            flag, never by inspecting the shared source card.
        printed: For an activated, loyalty or triggered ability, the predefined
            class of the printed ability it comes from (see ADR-017); ``None``
            otherwise.
        target_requirements: For a cast spell, the target requirement each of
            its ``targets`` was chosen for — fixed by the choices made while casting
            (a modal spell's mode decides them). A copy keeps those choices
            (rule 707.10), so choosing new targets for a copy reads these rather
            than asking the card again. ``None`` when not captured.
        last_known_source: Set once, as this spell occurrence leaves the stack
            (:func:`move_spell_off_stack`): a detached snapshot of its card as it
            last existed on the stack — characteristics and cast choices (X,
            mode, chosen targets). Invariant: after departure, anything that
            still needs *this occurrence's* spell — copying a countered spell
            (Thousand-Year Storm) — reads the snapshot via
            :func:`copyable_occurrence`, never the physical card, which a later
            zone change or recast may already have overwritten. That includes
            the target requirements: their filters may read the card (a bound
            method, a closure, a default argument), so the departed view
            rebinds them to the snapshot. ``None`` while the spell is still on
            the stack, where the card itself is current.
    """

    source: Any
    controller: Player
    targets: list[Any] = field(default_factory=list)
    on_resolve: Callable[[GameState], None] = field(default=lambda _game: None)
    is_mana_ability: bool = False
    activation_context: ActivationContext | None = None
    target_requirements: tuple[Any, ...] | None = None
    last_known_source: Any = None
    event_state: Any = None
    prior_qualifying_casts: int | None = None
    departure_zone: Zone | None = None
    graveyard_departure_zone: Zone | None = None
    is_spell: bool = False
    printed: type | None = None


def _detached_copy(card: Any) -> Any:
    """A copy of *card* whose own containers (lists, dicts, sets) are copied too,
    so later in-place changes to the card's choices do not reach it. Objects the
    card refers to — targets, players — stay shared."""
    snapshot = copy.copy(card)
    for name, value in vars(snapshot).items():
        if isinstance(value, (list, dict, set)):
            setattr(snapshot, name, copy.copy(value))
    return snapshot


def copyable_occurrence(stack_obj: StackObject) -> StackObject:
    """*stack_obj* as a copy effect must see it: itself while the occurrence is
    on the stack; once it has left, the same occurrence standing for its
    last-known snapshot instead of the card (see
    :attr:`StackObject.last_known_source`). Its target requirements are rebound
    to the snapshot too, so choosing new targets for a copy judges legality by
    this occurrence's choices (its X, mode, controller), not by whatever the
    card has become since. Pass the result to :func:`copy_spell`."""
    snapshot = stack_obj.last_known_source
    if snapshot is None:
        return stack_obj
    requirements = stack_obj.target_requirements
    if requirements is not None:
        requirements = tuple(
            _requirement_rebound(req, stack_obj.source, snapshot) for req in requirements
        )
    return dataclasses.replace(
        stack_obj, source=snapshot, target_requirements=requirements
    )


def _requirement_rebound(requirement: Any, card: Any, snapshot: Any) -> Any:
    """*requirement* with its ``filter_fn`` reading *snapshot* wherever it read
    *card* (or one player for another); the requirement itself is returned when its filter never refers to
    the card. Shared callbacks are never mutated."""
    filter_fn = getattr(requirement, "filter_fn", None)
    rebound = _rebound(filter_fn, card, snapshot)
    if rebound is filter_fn:
        return requirement
    if dataclasses.is_dataclass(requirement):
        return dataclasses.replace(requirement, filter_fn=rebound)
    clone = copy.copy(requirement)
    clone.filter_fn = rebound
    return clone


_REBIND_DEPTH = 4


def _rebound(value: Any, card: Any, snapshot: Any, depth: int = 0) -> Any:
    """*value* with references to *card* replaced by *snapshot*: the card
    itself, a method bound to it, and — recursively, a few levels deep — a
    function whose closure cells or default arguments hold either, or a
    ``functools.partial`` over them. Anything that never refers to the card is
    returned unchanged (the same object), so callers can tell nothing moved."""
    if value is card:
        return snapshot
    if depth >= _REBIND_DEPTH:
        return value
    if isinstance(value, types.MethodType):
        if value.__self__ is card:
            return types.MethodType(value.__func__, snapshot)
        func = _rebound(value.__func__, card, snapshot, depth + 1)
        return value if func is value.__func__ else types.MethodType(func, value.__self__)
    if isinstance(value, functools.partial):
        func = _rebound(value.func, card, snapshot, depth + 1)
        args = tuple(_rebound(a, card, snapshot, depth + 1) for a in value.args)
        keywords = {k: _rebound(v, card, snapshot, depth + 1) for k, v in value.keywords.items()}
        unchanged = (
            func is value.func
            and all(a is b for a, b in zip(args, value.args))
            and all(keywords[k] is value.keywords[k] for k in keywords)
        )
        return value if unchanged else functools.partial(func, *args, **keywords)
    if isinstance(value, types.FunctionType):
        return _function_rebound(value, card, snapshot, depth)
    return value


def _function_rebound(fn: types.FunctionType, card: Any, snapshot: Any, depth: int) -> Any:
    changed = False
    closure = None
    if fn.__closure__ is not None:
        cells = []
        for cell in fn.__closure__:
            try:
                contents = cell.cell_contents
            except ValueError:  # an empty cell: nothing to rebind
                cells.append(cell)
                continue
            new = _rebound(contents, card, snapshot, depth + 1)
            if new is contents:
                cells.append(cell)
            else:
                cells.append(types.CellType(new))
                changed = True
        closure = tuple(cells)
    defaults = fn.__defaults__
    if defaults is not None:
        new_defaults = tuple(_rebound(d, card, snapshot, depth + 1) for d in defaults)
        if any(a is not b for a, b in zip(new_defaults, defaults)):
            defaults, changed = new_defaults, True
    kwdefaults = fn.__kwdefaults__
    if kwdefaults is not None:
        new_kw = {k: _rebound(v, card, snapshot, depth + 1) for k, v in kwdefaults.items()}
        if any(new_kw[k] is not kwdefaults[k] for k in kwdefaults):
            kwdefaults, changed = new_kw, True
    if not changed:
        return fn
    clone = types.FunctionType(fn.__code__, fn.__globals__, fn.__name__, defaults, closure)
    clone.__kwdefaults__ = kwdefaults
    clone.__qualname__ = fn.__qualname__
    clone.__module__ = fn.__module__
    clone.__doc__ = fn.__doc__
    clone.__annotations__ = dict(fn.__annotations__)
    clone.__dict__.update(fn.__dict__)
    return clone


# ---------------------------------------------------------------------------
# Activation-time identity: stint capture and resolution-time revalidation
# ---------------------------------------------------------------------------
#
# These are the *single* shared mechanism for capturing an activated/triggered
# ability's activation-time identity and revalidating its captured targets when
# it resolves (rule 602.2 / 608.2b / 608.2c). Every targeted activated ability,
# loyalty ability, and triggered ability captures its context through
# :func:`capture_activation_context` and, at resolution, keeps only the targets
# :func:`surviving_targets` returns — the targets are never re-selected.
#
# A zone change mints a fresh *stint* id (see ``GameRefsRegistry.instance_id``),
# so comparing a target's current-zone stint id against the one captured at
# activation is what distinguishes "the same object I targeted" from "a new
# object in the same Python instance" after a leave-and-return (invariant: a
# battlefield object that leaves and returns is a new object for targeting).


def object_current_zone(game: GameState, obj: Any) -> str | None:
    """Return the zone value (e.g. ``"battlefield"``) *obj* currently occupies,
    or ``None`` if it is in no player's zone.

    Zone-generic on purpose: a captured target may be a battlefield permanent
    (creatures) or a card in a graveyard (Scavenging Ooze), and both must be
    revalidated by the same helper.

    A :class:`StackObject` target (a spell targeted on the stack — counterspell
    targets are exact cast occurrences, never source cards) occupies ``"stack"``
    exactly while **that occurrence** is on ``game.stack`` (identity), and no
    zone once it departs. A StackObject never re-enters the stack — a recast
    mints a new occurrence — so the same-stint check makes a departed occurrence
    permanently illegal even when its source card is back in a stack zone.
    """
    if isinstance(obj, StackObject):
        return Zone.STACK.value if game.stack.contains(obj) else None
    for player in game.players:
        zones = player.zones
        for zone in Zone:
            if zone in zones and zones[zone].contains(obj):
                return zone.value
    return None


def object_stint_id(game: GameState, obj: Any) -> int | None:
    """Return the instance id of *obj*'s current-zone stint, or ``None`` if it
    is in no zone. Used to snapshot a target's identity at activation."""
    zone_value = object_current_zone(game, obj)
    if zone_value is None:
        return None
    return game.refs.instance_id(obj, zone_value)


def battlefield_stint_id(game: GameState, obj: Any) -> int | None:
    """Return the instance id of *obj*'s current battlefield stint, or ``None``
    if it is not on any player's battlefield (used to snapshot the source)."""
    for player in game.players:
        if game.get_battlefield(player).contains(obj):
            return game.refs.instance_id(obj, Zone.BATTLEFIELD.value)
    return None


def capture_activation_context(
    game: GameState,
    source: Any,
    controller: Any,
    targets: list[Any],
) -> ActivationContext:
    """Snapshot the activation-time controller and the source/target stints
    (rule 602.2). Stored on the :class:`StackObject`, never on the mutable
    source. Target stints are captured zone-generically so a graveyard-card
    target is revalidated the same way a battlefield permanent is."""
    return ActivationContext(
        controller=controller,
        source_instance_id=battlefield_stint_id(game, source),
        target_instance_ids=tuple(object_stint_id(game, t) for t in targets),
    )


def same_stint(game: GameState, obj: Any, stint_id: int | None) -> bool:
    """Return ``True`` if *obj* is currently in the *same* zone-stint captured
    as *stint_id* at activation.

    ``False`` when *obj* has left its zone, or left and returned (a new stint,
    hence a new instance id). A ``stint_id`` of ``None`` — the object was in no
    zone at activation — never matches, **except** for a player: players are not
    zone residents and their identity is stable, so a targeted player is always
    "the same" (any legality restriction is left to the caller's predicate).
    """
    if any(obj is player for player in game.players):
        return True
    if stint_id is None:
        return False
    zone_value = object_current_zone(game, obj)
    if zone_value is None:
        return False
    return game.refs.instance_id(obj, zone_value) == stint_id


def surviving_targets(
    game: GameState,
    context: ActivationContext | None,
    targets: list[Any],
    is_legal: Callable[[Any], bool] | None = None,
) -> list[Any]:
    """Return the subset of *targets* still legal at resolution (rule 608.2b/2c).

    A target survives iff **both**:

    1. it is in the *same zone-stint* captured at activation
       (:func:`same_stint`) — a leave-and-return mints a new stint and fails
       this, so a departed-and-returned object is rejected; and
    2. it satisfies *is_legal* — a predicate expressing the *complete*
       targeting restriction, evaluated relative to ``context.controller`` for
       "you control"-style requirements (never the source's mutable current
       controller).

    Callers apply the effect only to the returned targets. When the list is
    empty every target was illegal and the effect does nothing (rule 608.2c).
    """
    survivors: list[Any] = []
    ids = context.target_instance_ids if context is not None else ()
    for i, target in enumerate(targets):
        stint = ids[i] if i < len(ids) else None
        if not same_stint(game, target, stint):
            continue
        if is_legal is not None and not is_legal(target):
            continue
        survivors.append(target)
    return survivors


def stint_checked_targets(
    game: GameState,
    context: ActivationContext | None,
    targets: list[Any],
) -> list[Any]:
    """Return a **position-preserving** copy of *targets* in which any target no
    longer in the same zone-stint captured at activation is replaced by ``None``.

    Unlike :func:`surviving_targets` (which drops illegal targets and is used by
    activated/loyalty/triggered abilities that iterate a flat legal list), this
    keeps each target at its original index so a spell with **heterogeneous or
    dependent** targets — e.g. Fiery Annihilation's ``[creature, Equipment]`` —
    can still read ``chosen[0]`` / ``chosen[1]`` by position after a
    leave-and-return nulls one of them. A ``None`` at a position reads as "that
    target is illegal": the object's own predicate re-check (``getattr(None,
    …)`` yields empty) then does nothing for it. When *context* is ``None`` (a
    stack object that captured none) the targets are returned unchanged; spell
    copies **do** carry their own context (see :func:`copy_spell`) and are
    revalidated by this same pass.
    """
    if context is None:
        return list(targets)
    ids = context.target_instance_ids
    checked: list[Any] = []
    for i, target in enumerate(targets):
        stint = ids[i] if i < len(ids) else None
        checked.append(target if same_stint(game, target, stint) else None)
    return checked


def targets_on_resolution(game: GameState, stack_obj: StackObject) -> list[Any]:
    """The targets of the spell *stack_obj* as it resolves, with ``None`` in the
    place of each one that is illegal now: it left its zone stint
    (:func:`stint_checked_targets`), it is no longer what the requirement it was
    chosen for asks, or protection or hexproof stops the spell (rule 608.2b)."""
    from engine.protection import has_hexproof_from, has_protection_from

    remaining = stint_checked_targets(game, stack_obj.activation_context, stack_obj.targets)
    return [
        None
        if target is None
        or not _still_fulfils(stack_obj, index, remaining)
        or has_protection_from(target, stack_obj.source)
        or has_hexproof_from(game, target, stack_obj.controller)
        else target
        for index, target in enumerate(remaining)
    ]


def _still_fulfils(stack_obj: StackObject, index: int, remaining: list[Any]) -> bool:
    """Whether the target at *index* of *remaining* is still what its requirement
    asks. One that depends on earlier targets is judged by them while they are
    the objects chosen, legal now or not."""
    from engine.casting import _safe_filter

    requirements = stack_obj.target_requirements or ()
    filter_fn = getattr(requirements[index], "filter_fn", None) if index < len(requirements) else None
    return filter_fn is None or _safe_filter(filter_fn, remaining[index], remaining[:index])


def has_lost_its_targets(stack_obj: StackObject, targets: list[Any]) -> bool:
    """Whether *stack_obj* has targets and *targets*, what
    :func:`targets_on_resolution` made of them, has no legal one left, so that
    it doesn't resolve (rule 608.2b)."""
    return any(target is not None for target in stack_obj.targets or ()) and all(
        target is None for target in targets
    )


class Stack:
    """The game stack — a LIFO structure for spells and abilities.

    The internal list stores objects with the last element being the top
    of the stack (most recently pushed).
    """

    def __init__(self, game: GameState | None = None) -> None:
        self._items: list[StackObject] = []
        self._game = game

    def push(self, obj: StackObject) -> None:
        """Push *obj* onto the top of the stack, which makes its targets the
        targets of a spell or ability; a spell copy the game made is recorded
        (see GameState.record_made)."""
        self._items.append(obj)
        if self._game is not None and getattr(obj, "is_spell", False):
            self._game.record_made(self._game.refs.physical_card(obj), Zone.STACK)
        if self._game is not None and getattr(obj, "targets", None):
            from engine.ward import trigger_ward

            trigger_ward(self._game, obj)

    def pop(self) -> StackObject:
        """Remove and return the top object from the stack.

        Raises:
            IndexError: If the stack is empty.
        """
        return self._items.pop()

    def peek(self) -> StackObject | None:
        """Return the top object without removing it, or ``None`` if empty."""
        return self._items[-1] if self._items else None

    def __len__(self) -> int:
        """Return the number of objects on the stack."""
        return len(self._items)

    def is_empty(self) -> bool:
        """Return ``True`` if the stack contains no objects."""
        return len(self._items) == 0

    def objects(self) -> list[StackObject]:
        """Return all stack objects ordered from top to bottom."""
        return list(reversed(self._items))

    def contains(self, obj: Any) -> bool:
        """Return ``True`` iff exactly *obj* is on the stack, by **identity**.

        Never by equality — StackObject is a dataclass whose ``==`` compares
        fields, and two casts of the same card are distinct occurrences that
        must never be conflated.
        """
        return any(item is obj for item in self._items)

    def remove_object(self, obj: Any) -> bool:
        """Remove exactly *obj* from the stack, by **identity**, at most once.

        Returns ``True`` if it was found and removed, ``False`` otherwise.
        The identity-based counterpart of ``list.remove`` (which would use
        dataclass field equality and could remove a different occurrence).
        """
        for i, item in enumerate(self._items):
            if item is obj:
                self._items.pop(i)
                return True
        return False

    def has_source(self, source: Any) -> bool:
        """Return ``True`` if any stack object's source is *source* (identity)."""
        return any(obj.source is source for obj in self._items)

    def pop_by_source(self, source: Any) -> StackObject | None:
        """Remove and return the topmost stack object whose source is *source*.

        Returns ``None`` if no stack object has that source. Used by replay
        validation to resolve the pending object for a specific card when
        GRE reports its resolution out of engine stack order.
        """
        for i in range(len(self._items) - 1, -1, -1):
            if self._items[i].source is source:
                return self._items.pop(i)
        return None


def move_spell_off_stack(
    game: GameState,
    stack_obj: StackObject,
    to_zone: Zone = Zone.GRAVEYARD,
    *,
    resolving: bool = False,
    fizzled: bool = False,
) -> bool:
    """Move the spell represented by *stack_obj* off the stack.

    The single engine primitive for **every** way a spell leaves the stack, so
    the cast's departure replacement (``StackObject.departure_zone`` — a
    flashback spell is exiled any time it would leave the stack, rule 702.34a)
    is honoured uniformly. Two callers:

    * **Resolution** (``resolving=True``) — :func:`engine.casting._resolve_spell`,
      after the resolver has already popped *stack_obj*. *to_zone* is the
      type-default destination (battlefield for a permanent spell, graveyard
      otherwise).
    * **Countering** (``resolving=False``, the default) — a counterspell effect,
      with *stack_obj* still on the stack. The default *to_zone* sends an
      ordinary countered spell to its owner's graveyard (rule 701.5a).
    * **Not resolving** (``resolving=True, fizzled=True``) — the resolver popped
      *stack_obj*, but every target it had is illegal (rule 608.2b).

    Contract:

    1. If *stack_obj* is still on the stack it is removed — exactly that object,
       by identity, exactly once. When ``resolving=False`` and *stack_obj* is
       **not** on the stack, the spell has already departed (it resolved or was
       countered earlier): nothing happens and ``False`` is returned, so a
       fizzled counter can never move a card that has since been re-cast (the
       card's stack-zone presence belongs to the new cast occurrence, not this
       one).
    2. The destination is ``stack_obj.departure_zone or to_zone`` — the
       flashback exile replacement applies to resolution and countering alike.
    3. The card is moved through :func:`engine.zones.move_to_zone`
       (STACK → destination): removed from whichever player's stack zone holds
       it and added to its **owner's** destination zone (its controller's for
       battlefield entry), advancing its zone epoch.
    4. The card is moved at most once. If it occupies no stack zone — the
       resolution effect already moved it, or *stack_obj* is a spell copy
       (whose card object never occupies a stack zone; copies cease to exist,
       rule 707.10a) — nothing moves.

    Returns:
        ``True`` if *stack_obj* departed the stack via this call (including a
        copy, which departs without a card move); ``False`` only on the
        countering fizzle path (``resolving=False`` with *stack_obj* no longer
        on the stack).
    """
    from engine.zones import move_to_zone

    departing = resolving or any(so is stack_obj for so in game.stack.objects())
    if departing and stack_obj.last_known_source is None:
        # Taken before the card moves: from here on the card may change zones
        # or be cast again, and its fields then describe that new object.
        stack_obj.last_known_source = _detached_copy(stack_obj.source)
    if not game.stack.remove_object(stack_obj) and not resolving:
        # Countering fizzle: this occurrence already left the stack.
        return False

    if not stack_obj.is_spell:
        return True

    card = stack_obj.source
    if any(p.zones[Zone.STACK].contains(card) for p in game.players):
        from engine.faces import is_adventure, whole_card

        destination = stack_obj.departure_zone or to_zone
        # CR 715.4: a resolving Adventure is exiled instead of going anywhere else.
        adventure = resolving and not fizzled and is_adventure(card)
        if adventure:
            destination = Zone.EXILE
        if destination == Zone.GRAVEYARD and stack_obj.graveyard_departure_zone:
            destination = stack_obj.graveyard_departure_zone
        if getattr(card, 'is_card_copy', False):
            if destination == Zone.BATTLEFIELD:
                card.is_token = True
            else:
                for player in game.players:
                    if player.zones[Zone.STACK].contains(card):
                        player.zones[Zone.STACK].remove(card)
                return True
        whole = whole_card(card)
        if whole is not card:
            # The face stood for its card on the stack; the card leaves it.
            for player in game.players:
                if player.zones[Zone.STACK].contains(card):
                    player.zones[Zone.STACK].remove(card)
                    player.zones[Zone.STACK].add(whole)
            card.whole_card = None
            card = whole
        move_to_zone(game, card, Zone.STACK, destination)
        if getattr(card, 'is_card_copy', False) and destination == Zone.BATTLEFIELD:
            # A copy of a permanent spell becomes a token as it resolves (rule 608.3f).
            game.created_tokens.append(card)
        if adventure and destination == Zone.EXILE:
            from engine.casting import grant_cast_permission
            grant_cast_permission(game, stack_obj.controller, card, normal_face_only=True)
    return True


def copy_spell(
    game: GameState,
    original: StackObject,
    controller: Player,
    new_targets: list[Any] | None = None,
) -> StackObject:
    """Create a copy of a spell on the stack (for storm and similar effects).

    Shallow-copies the source card so the copy has independent state
    (chosen_targets, etc.) while sharing class method bindings.  Binds
    on_resolve to call the copied card's on_resolve directly — no zone
    movement, which is correct for spell copies.

    The copy carries its own :class:`ActivationContext` so its targets are
    stint-revalidated at resolution exactly like a normally-cast spell (rule
    608.2b):

    * **Retaining the original's targets** (``new_targets is None``) — the copy
      *inherits the original's captured target stint ids* (not fresh ones), so a
      retained target that left and returned between the original's cast and the
      copy's resolution is rejected. The context's controller is the copy's
      controller ("you control" is judged for the copy's controller).
    * **Choosing new targets** (``new_targets`` given) — the copy captures those
      new targets' *current* stints, since they were selected as the copy was
      created.

    Args:
        game: The current game state.
        original: The StackObject being copied.
        controller: The player who controls the copy.
        new_targets: Optional replacement targets.  If ``None``, the
            original's target list is cloned.

    Returns:
        A new StackObject representing the copy ready to be pushed.
    """
    copied_card = copy.copy(original.source)
    if getattr(copied_card, "whole_card", None) is not None:
        # A copy of a face is a spell of its own, not a face standing for a card
        # (CR 707.10); only the original keeps its link to the card.
        copied_card.whole_card = None
    copied_card.controller = controller
    copied_card.owner = controller  # rule 707.10
    game.created_copies.append(copied_card)
    copied_card.was_cast = False
    copied_card.is_card_copy = True

    if new_targets is not None:
        # New targets chosen for the copy — capture their current stints.
        targets = list(new_targets)
        context: ActivationContext | None = capture_activation_context(
            game, copied_card, controller, targets
        )
    else:
        # Retained targets — inherit the original's captured stint ids so a
        # leave-and-return is still rejected. Fall back to a fresh capture if the
        # original carried no context (e.g. an ability copy).
        targets = list(original.targets)
        orig_ctx = original.activation_context
        if orig_ctx is not None:
            context = ActivationContext(
                controller=controller,
                source_instance_id=orig_ctx.source_instance_id,
                target_instance_ids=orig_ctx.target_instance_ids,
            )
        else:
            context = capture_activation_context(
                game, copied_card, controller, targets
            )

    copy_obj = StackObject(
        source=copied_card,
        controller=controller,
        targets=targets,
        activation_context=context,
        # A copy of a spell is a spell on the stack (rule 707.10a): it can be
        # targeted/countered like the original. Its departure_zone stays None —
        # a copy is not a flashback cast even when the original was.
        is_spell=True,
        # "You" in a requirement is the copy's controller.
        target_requirements=tuple(
            _requirement_rebound(
                _requirement_rebound(requirement, original.source, copied_card), original.controller, controller
            )
            for requirement in original.target_requirements or ()
        ),
    )

    def _copy_resolve(g: GameState) -> None:
        # The same check _resolve_spell applies to a normal cast.
        copied_card.chosen_targets = targets_on_resolution(g, copy_obj)
        if has_lost_its_targets(copy_obj, copied_card.chosen_targets):
            return
        copied_card.on_resolve(g)
        from engine.types import CardType
        if copied_card.card_types & {CardType.CREATURE, CardType.ARTIFACT,
                                     CardType.ENCHANTMENT, CardType.PLANESWALKER}:
            controller.zones[Zone.STACK].add(copied_card)
            move_spell_off_stack(g, copy_obj, Zone.BATTLEFIELD, resolving=True)

    copy_obj.on_resolve = _copy_resolve
    return copy_obj


def check_state_based_actions(game: GameState) -> None:
    """Check and perform all state-based actions until the game state is stable.

    This is a convenience wrapper around
    :func:`engine.state_based_actions.resolve_state_based_actions` that
    maintains the original ``-> None`` call-site contract used by
    :func:`priority_loop`.  For the single-pass boolean API, import
    :func:`~engine.state_based_actions.check_state_based_actions` directly
    from :mod:`engine.state_based_actions`.
    """
    from engine.state_based_actions import resolve_state_based_actions

    resolve_state_based_actions(game)


def _rederive_continuous_effects(game: GameState) -> None:
    """Re-derive continuous characteristics from scratch (reset then reapply).

    Always runs a full pass — it does **not** short-circuit on an empty effect
    manager. A resolution (or an SBA) may have removed the last active effect,
    in which case a reset is still required so a departed buff does not stay
    baked into a permanent's modified characteristics. ``apply_all`` resets
    every battlefield object to its base characteristics before reapplying, so
    an empty manager cleanly strips all continuous modifications.
    """
    effect_manager = getattr(game, "effect_manager", None)
    if effect_manager is not None:
        effect_manager.apply_all(game)


def settle_after_resolution(game: GameState) -> None:
    """Bring the game to a stable state after a stack object resolves.

    Ordering (rule 608.2g → 704): re-derive continuous effects *before* SBAs so
    every SBA inspects current characteristics (toughness, lethal damage,
    attachment legality). Then loop: run one SBA pass and, whenever it changes
    the board, re-derive again so the next pass — and the state visible when
    priority returns — is never checked against pre-recalculation characteristics.

    The loop always ends on a re-derive with no subsequent SBA change, so a 2/2
    that a resolving +2/+2 turns into a damaged 4/4 survives (re-derive precedes
    the lethal-damage check), a resolving -2/-2 sends a 2/2 to the graveyard
    before priority returns (re-derive precedes the zero-toughness check), and
    removing the last effect during resolution resets the permanent.

    ``resolve_state_based_actions`` is the full SBA settler (its own inner loop
    runs checks until stable and repeats while triggers are queued, per rule
    704.3); wrapping it in the re-derive loop guarantees the *first* SBA check
    each round sees freshly re-derived characteristics. The loop terminates:
    SBAs only remove permanents / decrement counters, and re-derivation is
    deterministic, so the state cannot oscillate.
    """
    from engine.combat import note_planeswalker_departures
    from engine.state_based_actions import resolve_state_based_actions

    while True:
        _rederive_continuous_effects(game)
        note_planeswalker_departures(game)
        if not resolve_state_based_actions(game):
            break


def resolve_top_of_stack(game: GameState) -> None:
    """Pop and resolve exactly one stack object, then settle the game.

    This is the single, canonical normal-game resolution primitive shared by
    the step lifecycle (:func:`engine.turn.advance`), :func:`engine.casting.resolve_top`
    (a thin delegating alias), and the test-suite stack resolver — so settlement
    behaviour is identical at every entry point.

    Sequence:

    1. Pop and resolve exactly one stack object.
    2. Re-derive continuous effects immediately (so an effect the resolution
       just registered — e.g. Adventuring Gear's landfall +2/+2 — applies now).
    3. Run state-based actions until stable, re-deriving between passes so SBAs
       never inspect stale characteristics and any board change they cause leaves
       continuous characteristics current before priority returns.

    See :func:`settle_after_resolution` for the ordering rationale.

    The effect runs as an attempt (:func:`engine.attempts.resolve`): a choice
    the engine rejects while it resolves is rolled back and asked again, the
    effect running again with every state before its first choice restored, so
    a resolution is never abandoned (see ADR-017). Priority then returns to
    the active player in the open window (rule 117.3b).
    """
    from engine import attempts

    if game.stack.is_empty():
        return
    obj = game.stack.pop()
    attempts.resolve(game, obj)
    settle_after_resolution(game)
    if game.window is not None:
        game.window.resolved(game.active_player_index)


def priority_loop(game: GameState) -> None:
    """Play out the current step's priority window through the step lifecycle
    (:func:`engine.turn.advance`).

    A step whose turn-based actions are still pending is entered first, through
    the same lifecycle, so its actions happen before anyone receives priority; a
    step already complete has no window left to play. In the window, the player
    holding priority acts or passes; a player who acts receives priority again,
    a pass moves it on, and once both players pass in succession the top of the
    stack resolves — the active player then holding priority — or, on an empty
    stack, the window closes (rule 117.4).
    """
    from engine.game_state import StepState
    from engine.turn import advance

    if game.step_state is StepState.PENDING:
        advance(game)
    while game.step_state is StepState.WINDOW and not game.is_game_over:
        advance(game)
