"""Zone containers for managing game objects across game zones."""

from __future__ import annotations

import random
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Mapping

from engine.types import CardType, Zone

if TYPE_CHECKING:
    from engine.game_state import GameState


class IllegalMoveError(Exception):
    """Raised when a zone move is illegal (e.g. object not found in source zone)."""


class ZoneContainer:
    """Wraps an ordered list of game-object references for a single zone.

    Internal list convention: index 0 is the *bottom*, index -1 is the *top*.
    This matches the intuitive model where ``add(obj, position="top")``
    appends, and ``top(n)`` returns the last *n* items.

    A face of a multi-face card stands for the card only where *holds_faces*,
    on the stack; any other zone takes the card itself (rule 715.4).
    """

    def __init__(self, holds_faces: bool = False) -> None:
        self._objects: list[Any] = []
        self._holds_faces = holds_faces

    # ------------------------------------------------------------------
    # Mutators
    # ------------------------------------------------------------------

    def add(self, obj: Any, position: str = "top") -> None:
        """Add *obj* to this zone.

        Parameters:
            obj: The game object to add.
            position: ``"top"`` (default) appends to the end of the internal
                list; ``"bottom"`` inserts at position 0.
        """
        if not self._holds_faces and getattr(obj, "whole_card", None) is not None:
            face, obj = obj, obj.whole_card
            face.whole_card = None
        if position == "top":
            self._objects.append(obj)
        elif position == "bottom":
            self._objects.insert(0, obj)
        else:
            raise ValueError(f"Invalid position: {position!r}; expected 'top' or 'bottom'")

    def remove(self, obj: Any) -> None:
        """Remove *obj* from this zone (identity-based lookup).

        Raises:
            ValueError: If *obj* is not in the zone.
        """
        for i, item in enumerate(self._objects):
            if item is obj:
                del self._objects[i]
                return
        raise ValueError(f"{obj!r} not in zone")

    def shuffle(self, game: Any = None) -> None:
        """Shuffle this zone (a library) through ``game``'s chance hook, which
        sees it top first; with no game, by Python's ``random``."""
        if game is None:
            random.shuffle(self._objects)
            return
        self._objects[:] = reversed(game.shuffle(list(reversed(self._objects))))

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def contains(self, obj: Any) -> bool:
        """Return ``True`` if *obj* is in this zone (identity-based lookup)."""
        return any(item is obj for item in self._objects)

    def get_all(self) -> list[Any]:
        """Return a shallow copy of all objects in order (bottom → top)."""
        return list(self._objects)

    def top(self, n: int) -> list[Any]:
        """Return the top *n* items (last *n* in the internal list).

        If *n* >= len, returns all items.  Order is bottom-to-top (same
        orientation as the internal list).
        """
        if n <= 0:
            return []
        return self._objects[-n:]

    def bottom(self, n: int) -> list[Any]:
        """Return the bottom *n* items (first *n* in the internal list).

        If *n* >= len, returns all items.
        """
        if n <= 0:
            return []
        return self._objects[:n]

    def __len__(self) -> int:
        return len(self._objects)

    def __repr__(self) -> str:
        return f"ZoneContainer({self._objects!r})"


class Battlefield(ZoneContainer):
    """One player's part of the battlefield, which is one zone that all players
    share (rule 400.1). A permanent is stored where it entered and stays there
    when its control changes, but every query answers for who controls it.
    """

    def __init__(self, stored: ZoneContainer, player: Any, game: GameState) -> None:
        super().__init__()
        self._objects = stored._objects
        self._player = player
        self._game = game

    def stored(self) -> list[Any]:
        """The permanents that are kept here, whoever controls them: for moving
        them and for looking at each permanent once."""
        return list(self._objects)

    def remove(self, obj: Any) -> None:
        """Remove *obj*, wherever on the battlefield it is stored."""
        for player in self._game.players:
            if any(item is obj for item in player.zones[Zone.BATTLEFIELD].stored()):
                ZoneContainer.remove(player.zones[Zone.BATTLEFIELD], obj)
                return
        raise ValueError(f"{obj!r} not in zone")

    def contains(self, obj: Any) -> bool:
        """Whether this player controls *obj*."""
        return any(item is obj for item in self.get_all())

    def get_all(self) -> list[Any]:
        return self._game.controlled_permanents(self._player)

    def top(self, n: int) -> list[Any]:
        return self.get_all()[-n:] if n > 0 else []

    def bottom(self, n: int) -> list[Any]:
        return self.get_all()[:n] if n > 0 else []

    def __len__(self) -> int:
        return len(self.get_all())


class Zones:
    """Per-player collection mapping each :class:`Zone` to a :class:`ZoneContainer`."""

    def __init__(self, zones: dict[Zone, ZoneContainer]) -> None:
        self._zones = zones

    @classmethod
    def new_player(cls) -> Zones:
        """Create a fresh set of empty zones for a player."""
        return cls({zone: ZoneContainer(holds_faces=zone is Zone.STACK) for zone in Zone})

    def __getitem__(self, zone: Zone) -> ZoneContainer:
        return self._zones[zone]

    def __contains__(self, zone: Zone) -> bool:
        return zone in self._zones

    def share_battlefield(self, player: Any, game: GameState) -> None:
        """Make this player's battlefield part of the one the game's players share."""
        self._zones[Zone.BATTLEFIELD] = Battlefield(self._zones[Zone.BATTLEFIELD], player, game)

    def __repr__(self) -> str:
        return f"Zones({self._zones!r})"


def move_zone(
    obj: Any,
    from_zone: ZoneContainer,
    to_zone: ZoneContainer,
    position: str = "top",
) -> None:
    """Move *obj* from *from_zone* to *to_zone*.

    Parameters:
        obj: The game object to move.
        from_zone: Source :class:`ZoneContainer`.
        to_zone: Destination :class:`ZoneContainer`.
        position: ``"top"`` (default), ``"bottom"``, or ``"shuffle"``
            (add then shuffle the destination).

    Raises:
        IllegalMoveError: If *obj* is not in *from_zone*.
    """
    # Moving an object to the same zone it's already in is a no-op.
    if from_zone is to_zone:
        return

    if not from_zone.contains(obj):
        raise IllegalMoveError(
            f"Object {obj!r} not found in source zone"
        )

    # Validate position *before* mutating either zone so that an invalid
    # position does not leave the object removed from the source without
    # being added to the destination.
    if position not in ("top", "bottom", "shuffle"):
        raise ValueError(f"Invalid position: {position!r}; expected 'top', 'bottom', or 'shuffle'")

    from_zone.remove(obj)

    # Clear transient casting metadata when a card changes zones so that
    # stale data (e.g. colors_spent from a previous cast) does not leak.
    if hasattr(obj, "colors_spent"):
        del obj.colors_spent

    if position == "shuffle":
        to_zone.add(obj, position="top")
        to_zone.shuffle()
    else:
        to_zone.add(obj, position=position)


# Mapping from replacement-effect destination strings to Zone enum values.
_DESTINATION_ZONE_MAP: dict[str, Zone] = {
    "graveyard": Zone.GRAVEYARD,
    "exile": Zone.EXILE,
    "hand": Zone.HAND,
    "library": Zone.LIBRARY,
}


def move_to_zone(
    game: GameState,
    card: Any,
    from_zone: Zone,
    to_zone: Zone,
    *,
    replacement_event: Any | None = None,
    with_counters: Mapping[str, int] | None = None,
    position: str = "top",
) -> None:
    """High-level zone transition with trigger/replacement-effect hooks.

    Centralises the bookkeeping that was previously duplicated across
    ``destroy()``, ``sacrifice()``, ``exile()``, ``create_token()``,
    ``_move_to_graveyard()`` (SBAs), and ``_resolve_spell()`` (casting).

    Steps:
    1. Consult replacement effects for zone-change redirection (if
       *replacement_event* is supplied and the card is leaving the
       battlefield).  The replacement may change the destination zone
       (e.g. exile instead of graveyard) or set ``prevented = True`` to
       signal that it handled the zone move directly.
    2. Remove *card* from the source zone.
    3. Add *card* to the (possibly redirected) destination zone.
    4. If leaving the battlefield:
       a. Fire ``LeavesBattlefieldTriggeredEvent``.
       b. Fire ``DiesTriggeredEvent`` — for a creature its subclass
          ``CreatureDiesTriggeredEvent`` — if the final destination is
          the graveyard.
       c. Unregister triggers and replacement effects (fires happen
          **before** unregister so self-referencing triggers still match).
    5. If entering the battlefield:
       a. Register triggers (``register_triggers``) and replacement
          effects (``register_replacement_effects``).
       b. Fire ``EntersBattlefieldTriggeredEvent``.

    Parameters:
        game: The current game state.
        card: The game object being moved.
        from_zone: The :class:`Zone` the card is currently in.
        to_zone: The intended destination :class:`Zone`.
        replacement_event: Optional typed replacement-event object
            (e.g. ``CreatureDiesReplacementEvent``).  When ``None``,
            no replacement effects are consulted (useful for simple
            moves like casting resolution or exile-from-graveyard).
            A replacement may also set ``position`` (``"top"``, ``"bottom"``
            or ``"shuffle"``) for a redirection into a library.
        position: Where in the destination zone the card goes: ``"top"``,
            ``"bottom"`` or ``"shuffle"`` (a library), e.g. Condemn.
        with_counters: Extra counters the card enters the battlefield with
            (rule 614.1c), e.g. "return it with one fewer revival counter".
    """
    from engine.events import (
        CreatureDiesTriggeredEvent,
        DiesTriggeredEvent,
        EntersBattlefieldTriggeredEvent,
        LeavesBattlefieldTriggeredEvent,
    )

    controller = getattr(card, "controller", None)
    owner = getattr(card, "owner", controller)

    leaving_battlefield = from_zone == Zone.BATTLEFIELD
    entering_battlefield = to_zone == Zone.BATTLEFIELD

    # --- Determine the source player for zone lookup ---
    # When leaving the battlefield, use the controller's zone.
    # For other zones (hand, graveyard, etc.), use the owner's zone.
    if leaving_battlefield:
        source_player = controller
    else:
        source_player = owner

    # Fallback: search all players for the zone containing the card.
    # Also triggered when the inferred player's zone doesn't contain the card
    # (e.g. discarding a card that's in a different player's hand than its owner).
    if source_player is None or not source_player.zones[from_zone].contains(card):
        for player in game.players:
            if player.zones[from_zone].contains(card):
                source_player = player
                break

    if source_player is None:
        return  # Card not found anywhere

    source_container = source_player.zones[from_zone]
    if not source_container.contains(card):
        return  # Safety: card not in any player's zone

    if owner is None:
        owner = source_player

    # --- Replacement effects (zone-change redirection) ---
    dest_zone = to_zone
    if replacement_event is not None and leaving_battlefield:
        replacement_event = game.replacement_manager.apply(game, replacement_event)
        if getattr(replacement_event, "prevented", False):
            return
        destination_str = getattr(replacement_event, "destination", "graveyard")
        dest_zone = _DESTINATION_ZONE_MAP.get(destination_str, to_zone)

    # --- Last-known information: the object as it last existed (603.10a) ---
    lki = None
    if leaving_battlefield:
        from engine.last_known import lki_key, snapshot

        lki = game.leaving_together.get(id(card)) or snapshot(card, Zone.BATTLEFIELD)
        game.last_known[lki_key(card)] = lki
        # Keyed by the stint it ends, before note_zone_change below starts a
        # new one, so pending abilities of this stint can still find it.
        game.last_known_by_stint[game.refs.instance_id(card, Zone.BATTLEFIELD.value)] = lki

    leaving_types = set(getattr(card, 'card_types', ()))
    if leaving_battlefield:
        from engine.preparation import clear_preparation
        clear_preparation(game, card)

    # --- Perform the zone move ---
    source_container.remove(card)

    # Determine the destination player (always the owner for graveyard/exile/hand/library).
    if entering_battlefield:
        dest_player = controller if controller is not None else owner
    else:
        dest_player = owner

    # --- Enters-with-counters: resolve entry counters BEFORE placement ---
    # (rule 614.1c) so a 0/0 that enters with N +1/+1 counters is never a
    # transient 0/0 that dies to SBAs. The card's own registry effects are not
    # registered until after placement, so its entry counters come through the
    # direct ``enters_battlefield_with`` self-hook; third-party effects (Giada)
    # contribute via the replacement manager. The entering card is still off the
    # battlefield here, so "for each Angel you already control" counts correctly.
    enters_event = None
    if entering_battlefield:
        from engine.game import build_enters_battlefield_event

        enters_event = build_enters_battlefield_event(
            game,
            card,
            controller=dest_player,
            from_zone=from_zone,
        )
        for counter_type, amount in (with_counters or {}).items():
            enters_event.counters[counter_type] = (
                enters_event.counters.get(counter_type, 0) + amount
            )

    if replacement_event is not None and leaving_battlefield:
        position = getattr(replacement_event, "position", position)
    if position not in ("top", "bottom", "shuffle"):
        raise ValueError(f"Invalid position: {position!r}; expected 'top', 'bottom', or 'shuffle'")
    if position == "shuffle":
        dest_player.zones[dest_zone].add(card)
        dest_player.zones[dest_zone].shuffle(game)
    else:
        dest_player.zones[dest_zone].add(card, position=position)
    if dest_zone == Zone.BATTLEFIELD:
        game.record_made(game.refs.physical_card(card), Zone.BATTLEFIELD)

    # A zone change yields a new object: break instance-id continuity in the
    # refs registry even when the new stint is never observed by a query
    # (e.g. a flicker's exile leg). Minting stays lazy — the registry
    # re-mints on the next observation.
    game.refs.note_zone_change(card)
    if leaving_battlefield and dest_zone == Zone.GRAVEYARD:
        game.battlefield_deaths.append((card, game.refs.zone_epoch(card), game.turn_number,
                                       CardType.CREATURE in leaving_types))
    if from_zone != Zone.STACK:
        card.was_cast = False
    card._game = game

    if from_zone == Zone.STACK and dest_zone != Zone.BATTLEFIELD:
        _begin_new_object(card)

    # --- Leaving battlefield hooks ---
    removed_source_effects = False
    if leaving_battlefield:
        assert lki is not None
        is_creature = CardType.CREATURE in lki.card_types

        # A permanent that leaves the battlefield is removed from combat
        # (rule 506.4).
        _remove_from_combat(game, card)

        # An Equipment that itself leaves the battlefield detaches: clear
        # attached_to, clear its internal effect references, and run its detach
        # hook exactly once (rule 704.5q keeps it attached only while both are
        # on the battlefield). This leaves no stale attachment state in the
        # graveyard/hand/exile/stack copy, so the Equipment can be equipped
        # again after it is bounced, blinked, destroyed, or replayed. The
        # equipped-creature-leaves case is handled separately by the attachment
        # SBA, which detaches while the Equipment stays on the battlefield.
        if getattr(card, "is_equipment", False) and getattr(card, "attached_to", None) is not None:
            detach = getattr(card, "detach", None)
            if callable(detach):
                detach(game)
                removed_source_effects = True

        # A permanent that leaves the battlefield stops producing its
        # continuous effects immediately (rule 603/611) — remove every static
        # effect this card sources so a lord/anthem's buff vanishes without waiting
        # for the next turn-boundary cleanup. Mirrors the replay executor's
        # per-card cleanup so the executor can rely on the engine. (For an
        # Equipment the detach above already removed its buff effects; this
        # sweep catches any other effect the card still sources.)
        effect_manager = getattr(game, "effect_manager", None)
        if effect_manager is not None:
            for effect in effect_manager.get_effects_by_source(card):
                if effect.bound_to:
                    # Made by a resolved ability, it outlasts its source (rule 611.2a).
                    continue
                effect_manager.remove(effect)
                removed_source_effects = True
            # Effects locked onto this permanent stop applying to it: it
            # returns, if ever, as a new object (rules 400.7, 611.2c).
            if effect_manager.release(card):
                removed_source_effects = True

        _begin_new_object(card)

        # Fire events BEFORE unregistering, so the departing permanent's own
        # leaves/dies abilities still trigger (rule 603.10a looks back in time).
        game.trigger_manager.fire_event(
            game,
            LeavesBattlefieldTriggeredEvent(
                permanent=card, controller=controller, last_known=lki
            ),
        )
        if dest_zone == Zone.GRAVEYARD:
            # "Dies" means put into a graveyard from the battlefield (700.4).
            if is_creature:
                game.creature_died_this_turn = True
            died = CreatureDiesTriggeredEvent if is_creature else DiesTriggeredEvent
            game.trigger_manager.fire_event(
                game,
                died(creature=card, controller=controller, owner=owner, last_known=lki),
            )

        # Now unregister triggers and replacement effects.
        game.trigger_manager.unregister(card)
        game.replacement_manager.unregister(card)
        from engine.copying import end_copy
        end_copy(card, game)
        for callback in getattr(card, 'zone_departure_callbacks', []):
            callback()
        card.zone_departure_callbacks = []

    # --- Entering battlefield hooks ---
    if entering_battlefield:
        from engine.game import (
            apply_entry_counter_values,
            fire_entry_counters_added,
        )

        # Land the entry counters BEFORE registering triggers, firing the ETB
        # event, or the first SBA pass (rule 614.1c) — the permanent already
        # holds its counters, so a 0/0 "enters with N +1/+1 counters" is never a
        # transient 0/0. Values only here; the CounterAdded triggers fire below.
        landed_counters = apply_entry_counter_values(game, card, enters_event)

        # Register the card's own triggers/replacement effects *before* firing
        # the ENTERS_BATTLEFIELD event, so a permanent's own enters-trigger
        # fires on its own entry (rule 603.3a — a permanent's own
        # enters-the-battlefield ability triggers when that permanent enters).
        # An "another …"-style ability must exclude the source in its own
        # condition filter (the card-text responsibility), not rely on the
        # engine suppressing the whole event — see the Phase F subscriber audit.
        if hasattr(card, "register_triggers"):
            card.register_triggers(game)
        if hasattr(card, "register_replacement_effects"):
            card.register_replacement_effects(game)
        # What enters is seen with the continuous effects that apply to it (rule 603.6a).
        if len(game.effect_manager) > 0:
            game.effect_manager.apply_all(game)
        game.trigger_manager.fire_event(
            game,
            EntersBattlefieldTriggeredEvent(
                permanent=card,
                controller=controller if controller is not None else owner,
            ),
        )

        # Entering counters count as "put on" (rule 614.1c + 603): fire one
        # CounterAddedTriggeredEvent per type, after the ETB event.
        fire_entry_counters_added(game, card, landed_counters)

    # --- Re-derive continuous effects on any battlefield change ---
    # A lord/anthem entering mid-turn buffs the team now; a departed source's
    # effect stops applying now — not only at the next cleanup step. apply_all
    # is idempotent (reset-then-reapply). The fast-path skips the common
    # no-effects case for cheap zone churn, but a removal that empties the
    # manager still needs one reset pass to strip the departed buff.
    if leaving_battlefield or entering_battlefield:
        effect_manager = getattr(game, "effect_manager", None)
        if effect_manager is not None and (len(effect_manager) > 0 or removed_source_effects):
            effect_manager.apply_all(game)
        else:
            from engine.planeswalker import refresh_granted_abilities
            from engine.mana_grants import refresh_mana_grants
            refresh_granted_abilities(game)
            refresh_mana_grants(game)


@contextmanager
def leaving_together(game: GameState, permanents: Iterable[Any]) -> Iterator[None]:
    """For a block that moves *permanents* off the battlefield at once: each
    leaves as it was before any of them moved, and their abilities see one
    another leave (rule 603.10a)."""
    from engine.last_known import snapshot

    outer = game.leaving_together
    game.leaving_together = {id(card): snapshot(card, Zone.BATTLEFIELD) for card in permanents}
    try:
        with game.trigger_manager.hold():
            yield
    finally:
        game.leaving_together = outer
    game.effect_manager.apply_all(game)


def _remove_from_combat(game: GameState, card: Any) -> None:
    """Remove *card* from the combat state (rule 506.4)."""
    combat = getattr(game, "combat_state", None)
    if combat is None:
        return
    # Identity scans: duck-typed test objects need not be hashable.
    for mapping in (
        combat.attackers,
        combat.blockers,
        combat.attacker_blockers,
        combat.damage_assignments,
    ):
        for key in [key for key in mapping if key is card]:
            del mapping[key]
    for key in [key for key in combat.was_blocked if key is card]:
        combat.was_blocked.discard(key)
    for related in (*combat.blockers.values(), *combat.attacker_blockers.values()):
        related[:] = [obj for obj in related if obj is not card]


def _begin_new_object(card: Any) -> None:
    """Make *card* the new object it becomes on leaving the battlefield or
    the stack (rule 400.7). Its last-known information was snapshotted before the move."""
    from engine.abilities import forget_loyalty_activations

    forget_loyalty_activations(card)
    reset = getattr(card, "reset_for_zone_change", None)
    if callable(reset):
        # see ADR-016: the zone-change Known Defect is this call
        reset()


# Destination string → Zone for replacement-effect zone redirection.
_DESTINATION_ZONE_MAP: dict[str, Zone] = {
    "graveyard": Zone.GRAVEYARD,
    "exile": Zone.EXILE,
    "hand": Zone.HAND,
    "library": Zone.LIBRARY,
}


def creatures_died_this_turn(game):
    return sum(turn == game.turn_number and creature
               for card, epoch, turn, creature in game.battlefield_deaths)
