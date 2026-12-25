"""Continuous effects and the 7-layer system.

Implements the MTG layer system (rule 613) for applying continuous effects
in the correct order. Effects are applied in layer order, and within the
same layer/sublayer, in timestamp order.

Phase 1 scope:
  - Layers 4 (type-changing), 6 (ability granting/removing), 7c (P/T
    modifications), and 7d (P/T from counters) are fully functional.
  - Layers 1 (copy), 2 (control), 3 (text), and 5 (color) are stubs
    that iterate effects but delegate to their ``apply`` callables.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from engine.game_state import GameState


class Layer(enum.IntEnum):
    """The 7 layers for applying continuous effects (rule 613).

    Using IntEnum so that effects are naturally sorted by layer order.
    """

    COPY = 1
    CONTROL = 2
    TEXT = 3
    TYPE = 4
    COLOR = 5
    ABILITY = 6
    POWER_TOUGHNESS = 7


class SubLayer(enum.Enum):
    """Sub-layers for layer 7 (power/toughness) effects.

    Per rule 613.4:
      - 7a: Characteristic-defining abilities that set P/T.
      - 7b: Effects that set P/T to specific values.
      - 7c: Effects that modify P/T (e.g. +2/+2).
      - 7d: P/T changes from counters.
    """

    CHARACTERISTIC_DEFINING = "7a"
    SET_PT = "7b"
    MODIFY_PT = "7c"
    COUNTERS = "7d"


# Duration constants — sentinels for ContinuousEffect.duration.
DURATION_PERMANENT = -1
"""The effect lasts as long as its source is on the battlefield."""

DURATION_END_OF_TURN = 0
"""The effect lasts until end of turn (removed during cleanup)."""


@dataclass
class ContinuousEffect:
    """A single continuous effect in the layer system.

    Attributes:
        source: The game object that creates this effect.
        layer: Which of the 7 layers this effect belongs to.
        sublayer: Sub-layer within layer 7 (``None`` for layers 1–6).
        apply: Callable ``(game: GameState) -> None`` that applies the effect.
        timestamp: Monotonically increasing integer for ordering effects
            within the same layer. Lower timestamp means earlier.
        duration: How long the effect lasts.  Use :data:`DURATION_PERMANENT`
            for static abilities, :data:`DURATION_END_OF_TURN` for until-EOT
            effects, or a positive integer representing the turn number
            on which the effect expires (removed when
            ``game.turn_number > duration``).
        bound_to: The objects an effect from a resolving spell or ability is
            locked onto (rule 611.2c), e.g. "target creature gets +3/+3".
            Each stops being affected when it leaves the battlefield, because
            it returns as a new object (400.7): :meth:`EffectManager.release`
            drops it from this list in place, and removes the effect once the
            list is empty. An effect over several objects should apply only
            to the objects still in this list. Empty for effects that are not
            locked onto objects, such as static abilities (611.3), which keep
            applying to whatever qualifies.
        controls: For a control-changing effect, a callable returning the
            object whose control it changes, or ``None`` when it changes none.
        reads_controller_of: For a control-changing effect, the object whose
            controller decides who gains control — an Aura's "you control
            enchanted permanent". A layer-2 effect that changes control of
            that object applies first (rule 613.8).
    """

    source: Any
    layer: Layer
    sublayer: SubLayer | None = None
    apply: Callable[..., Any] = field(default=lambda _game: None)
    timestamp: int = 0
    duration: int = DURATION_PERMANENT
    bound_to: list[Any] = field(default_factory=list)
    controls: Callable[[], Any] | None = None
    reads_controller_of: Any = None

    def depends_on(self, other: ContinuousEffect) -> bool:
        """Whether applying ``other`` changes what this effect does: it
        changes control of the object whose controller this effect reads
        (rule 613.8a)."""
        if self.reads_controller_of is None or other.controls is None:
            return False
        return other.controls() is self.reads_controller_of

    def _sort_key(self) -> tuple[int, int, int]:
        """Return a sort key: (layer, sublayer-ordinal, timestamp).

        Effects are sorted first by layer, then by sublayer (for layer 7),
        then by timestamp within the same (layer, sublayer).
        """
        sublayer_order = _SUBLAYER_ORDER.get(self.sublayer, 0) if self.sublayer else 0
        return (self.layer.value, sublayer_order, self.timestamp)


def _in_dependency_order(effects: list[ContinuousEffect]) -> list[ContinuousEffect]:
    """``effects``, one layer's in timestamp order, reordered so an effect
    applies after the effects it depends on (rule 613.8a).

    Dependencies inside a dependency loop are disregarded, so the loop's
    effects apply in timestamp order, while a dependency on an effect outside
    the loop still holds (rule 613.8b). The remaining order is determined again
    after each effect applies (rule 613.8c).
    """
    pending = list(effects)
    ordered: list[ContinuousEffect] = []
    while pending:
        loop_of = _dependency_loops(pending)
        ready = next(
            (
                e
                for e in pending
                if not any(
                    o is not e and e.depends_on(o) and loop_of[id(o)] is not loop_of[id(e)]
                    for o in pending
                )
            ),
            pending[0],
        )
        ordered.append(ready)
        pending.remove(ready)
    return ordered


def _dependency_loops(effects: list[ContinuousEffect]) -> dict[int, frozenset[int]]:
    """Map each effect's id to the ids of the dependency loop it belongs to — the
    strongly connected component of the "depends on" graph; an effect in no
    loop is alone in its component."""
    graph = {
        id(e): [id(o) for o in effects if o is not e and e.depends_on(o)] for e in effects
    }
    index: dict[int, int] = {}
    low: dict[int, int] = {}
    on_stack: set[int] = set()
    stack: list[int] = []
    components: dict[int, frozenset[int]] = {}

    def visit(node: int) -> None:
        index[node] = low[node] = len(index)
        stack.append(node)
        on_stack.add(node)
        for succ in graph[node]:
            if succ not in index:
                visit(succ)
                low[node] = min(low[node], low[succ])
            elif succ in on_stack:
                low[node] = min(low[node], index[succ])
        if low[node] == index[node]:
            members: set[int] = set()
            while True:
                member = stack.pop()
                on_stack.discard(member)
                members.add(member)
                if member == node:
                    break
            component = frozenset(members)
            for member in members:
                components[member] = component

    for node in graph:
        if node not in index:
            visit(node)
    return components


# Map SubLayer values to a numeric ordering so 7a < 7b < 7c < 7d.
_SUBLAYER_ORDER: dict[SubLayer, int] = {
    SubLayer.CHARACTERISTIC_DEFINING: 1,
    SubLayer.SET_PT: 2,
    SubLayer.MODIFY_PT: 3,
    SubLayer.COUNTERS: 4,
}



def set_controller(obj: Any, player: Any) -> None:
    """Apply a control-changing effect (layer 2) to *obj*: *player* controls
    it while the effect lasts. The controller it had before any such effect is
    restored each time effects are reapplied, so control reverts once the
    effect ends."""
    if _CONTROLLER_BEFORE_EFFECTS not in obj.__dict__:
        obj.__dict__[_CONTROLLER_BEFORE_EFFECTS] = obj.controller
    obj.controller = player


_CONTROLLER_BEFORE_EFFECTS = "_controller_before_effects"


class EffectManager:
    """Manages all active continuous effects and applies them in layer order.

    The manager holds a list of :class:`ContinuousEffect` objects and provides
    methods to add, remove expired effects, and apply them all to the game
    state in the correct layer/timestamp order.
    """

    def __init__(self) -> None:
        self._effects: list[ContinuousEffect] = []
        self._next_timestamp: int = 1
        self._applying: ContinuousEffect | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def add(self, effect: ContinuousEffect) -> ContinuousEffect:
        """Add a continuous effect, auto-assigning a timestamp if it's 0.

        Args:
            effect: The effect to register.

        Returns:
            The effect (with timestamp populated).
        """
        if effect.timestamp == 0:
            effect.timestamp = self._next_timestamp
            self._next_timestamp += 1
        else:
            # Keep _next_timestamp ahead of any manually assigned timestamps.
            if effect.timestamp >= self._next_timestamp:
                self._next_timestamp = effect.timestamp + 1
        self._effects.append(effect)
        return effect

    def new_timestamp(self) -> int:
        """The timestamp of something that begins now (rule 613.7)."""
        self._next_timestamp += 1
        return self._next_timestamp - 1

    @property
    def applying_timestamp(self) -> int:
        """The timestamp of the effect being applied, or else of the last one."""
        return self._applying.timestamp if self._applying is not None else self._next_timestamp - 1

    def remove(self, effect: ContinuousEffect) -> bool:
        """Remove a specific effect by identity.

        Returns:
            ``True`` if the effect was found and removed, ``False`` otherwise.
        """
        for i, e in enumerate(self._effects):
            if e is effect:
                self._effects.pop(i)
                return True
        return False

    def release(self, obj: Any) -> bool:
        """End every bound effect's hold on *obj*, which is leaving the
        battlefield (rules 400.7, 611.2c).

        *obj* is dropped from each effect's ``bound_to`` in place, so an
        effect over several objects keeps affecting the others; an effect
        left with no bound object is removed.

        Returns:
            ``True`` if any effect changed.
        """
        changed = False
        for effect in list(self._effects):
            if not any(bound is obj for bound in effect.bound_to):
                continue
            effect.bound_to[:] = [bound for bound in effect.bound_to if bound is not obj]
            if not effect.bound_to:
                self.remove(effect)
            changed = True
        return changed

    def remove_expired(self, game: GameState) -> int:
        """Remove effects whose duration has expired.

        - ``DURATION_PERMANENT`` (−1): never expires automatically.
        - ``DURATION_END_OF_TURN`` (0): removed when this method is called
          (typically during the cleanup step).
        - Positive integer *n*: removed when ``game.turn_number > n``.

        Args:
            game: The current game state (used for turn number).

        Returns:
            The number of effects removed.
        """
        before = len(self._effects)
        from engine.copying import refresh_copies
        refresh_copies(game)
        remaining: list[ContinuousEffect] = []
        for eff in self._effects:
            if eff.duration == DURATION_PERMANENT:
                remaining.append(eff)
            elif eff.duration == DURATION_END_OF_TURN:
                # End-of-turn effects are swept away.
                continue
            elif game.turn_number > eff.duration:
                # Turn-numbered expiry.
                continue
            else:
                remaining.append(eff)
        self._effects = remaining
        return before - len(self._effects)

    def apply_all(self, game: GameState) -> None:
        """Apply all active effects in layer order, then timestamp order.

        Before applying, all objects on each player's battlefield are reset
        to their original (pre-effect) characteristics so that calling this
        method multiple times is idempotent.

        Within each layer (and sublayer for layer 7), effects are applied
        in timestamp order.  This method should be called whenever the
        game state needs a fresh recalculation of continuous effects —
        for example, after state-based actions or any game event that
        could change the set of applicable effects. While permanents leave
        together (:func:`engine.zones.leaving_together`) nothing changes until
        they all have.
        """
        if game.leaving_together:
            return
        settled = {
            id(obj): (obj, obj.controller)
            for player in game.players
            for obj in game.get_battlefield(player).get_all()
            if hasattr(obj, "controller")
        }
        # Reset battlefield objects to their base characteristics so that
        # reapplying effects does not accumulate on top of stale mutations.
        self._reset_objects(game)

        sorted_effects = sorted(self._effects, key=lambda e: e._sort_key())
        control = [e for e in sorted_effects if e.layer == Layer.CONTROL]
        if control:
            first = sorted_effects.index(control[0])
            sorted_effects[first:first + len(control)] = _in_dependency_order(control)
        for self._applying in sorted_effects:
            self._applying.apply(game)
        self._applying = None
        from engine.planeswalker import refresh_granted_abilities
        refresh_granted_abilities(game)
        from engine.mana_grants import refresh_mana_grants
        refresh_mana_grants(game)

        # A permanent that came under a new controller is summoning sick for
        # them (rule 302.6); recalculating to the same controller is no change.
        for obj, before in settled.values():
            if obj.controller is not before and hasattr(obj, "summoning_sick"):
                obj.summoning_sick = True

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _reset_objects(self, game: GameState) -> None:
        """Reset all battlefield objects to their original characteristics.

        Iterates over every player's battlefield and calls
        ``_reset_characteristics()`` on any object that supports it
        (i.e. :class:`~engine.card.CardImpl` and its subclasses), and clears
        the player-level permissions effects grant.
        """
        for player in game.players:
            player.can_cast_as_flash = False
            player.cant_lose = False
            player.cant_win = False
            for obj in game.get_battlefield(player).get_all():
                if _CONTROLLER_BEFORE_EFFECTS in obj.__dict__:
                    obj.controller = obj.__dict__.pop(_CONTROLLER_BEFORE_EFFECTS)
        # Only now does each permanent count for the player it is reset for.
        for player in game.players:
            for obj in game.get_battlefield(player).get_all():
                reset = getattr(obj, "_reset_characteristics", None)
                if callable(reset):
                    reset()

    # ------------------------------------------------------------------
    # Query helpers
    # ------------------------------------------------------------------

    @property
    def effects(self) -> list[ContinuousEffect]:
        """Return a shallow copy of the current effects list."""
        return list(self._effects)

    def get_all(self) -> list[ContinuousEffect]:
        """Return a shallow copy of the current effects list."""
        return list(self._effects)

    def get_effects_for_layer(self, layer: Layer) -> list[ContinuousEffect]:
        """Return effects belonging to a specific layer, in timestamp order."""
        return sorted(
            [e for e in self._effects if e.layer == layer],
            key=lambda e: e._sort_key(),
        )

    def get_effects_by_source(self, source: Any) -> list[ContinuousEffect]:
        """Return all effects created by a given source object."""
        return [e for e in self._effects if e.source is source]

    def __contains__(self, effect: Any) -> bool:
        return any(e is effect for e in self._effects)

    def clear(self) -> None:
        """Remove all effects."""
        self._effects.clear()

    def __len__(self) -> int:
        return len(self._effects)
