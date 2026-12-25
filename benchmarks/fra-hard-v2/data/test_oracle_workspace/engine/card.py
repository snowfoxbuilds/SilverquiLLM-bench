"""Card base classes, CardImpl interface, and supporting dataclasses.

Provides the core class hierarchy for all Magic: The Gathering card types:

- ``GameObject`` — base for anything that can exist in zones.
- ``CardImpl(GameObject)`` — abstract card implementation with hooks for
  casting, resolution, targeting, triggers, and abilities.
- Concrete subclasses: ``Creature``, ``Instant``, ``Sorcery``,
  ``Enchantment``, ``Aura``, ``Artifact``, ``ArtifactCreature``,
  ``Planeswalker``, ``Land``.
- Supporting dataclasses: ``ActivatedAbility``, ``LoyaltyAbility``,
  ``ManaAbility``, ``ContinuousEffect``, ``Mode``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

from engine.types import CardType, Keyword, ManaCost, Supertype

if TYPE_CHECKING:
    from engine.game_state import GameState
    from engine.player import Player


# ---------------------------------------------------------------------------
# Supporting dataclasses
# ---------------------------------------------------------------------------

@dataclass
class Mode:
    """Represents a single mode of a modal spell or ability.

    Attributes:
        name: Short label for this mode (e.g. ``"Destroy target creature"``).
        description: Detailed rules text for the mode.
        printed: The predefined class of the printed mode (see ADR-017).
    """

    name: str = ""
    description: str = ""
    printed: type | None = None


@dataclass
class PredictedOutcome:
    """A declarative, side-effect-free prediction of what an activated ability
    would do to the surfaces the replay validator compares.

    Used ONLY by the replay executor (Phase M) to disambiguate a source that
    exposes more than one activated ability: the executor evaluates each
    candidate's prediction against the observed prev->curr GRE delta and drives
    the ability only when exactly one candidate's prediction matches. The engine
    itself never consults it — activation still runs the real ``cost``/``effect``.

    Every field is optional; an empty ``PredictedOutcome`` predicts no change on
    any compared surface (e.g. a subtype-only ability). A ``predicted_outcome``
    callable returns ``None`` to signal the ability is **not currently
    applicable** (its own gate would no-op), which excludes it from
    disambiguation entirely — distinct from returning an empty prediction.

    The prediction must be PURE: it reads game state and returns this value, and
    must not mutate anything (the closures capture live objects, so a mutation
    here would corrupt the real game — a deep-copy sandbox was rejected for the
    same reason).

    Attributes:
        taps: engine objects the ability would tap.
        leaves_battlefield: engine objects the ability would move off the
            battlefield (sacrifice/exile/destroy) — matched by identity.
        life_deltas: ``player -> signed life delta`` (negative = loses life).
        pt_sets: ``object -> (power, toughness)`` the ability sets an object to.
        counter_deltas: ``(object, counter_type) -> signed delta``.
    """

    taps: list[Any] = None  # type: ignore[assignment]
    leaves_battlefield: list[Any] = None  # type: ignore[assignment]
    life_deltas: dict[Any, int] = None  # type: ignore[assignment]
    pt_sets: dict[Any, tuple[int, int]] = None  # type: ignore[assignment]
    counter_deltas: dict[Any, int] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        # Mutable defaults are normalised here so callers can pass only the
        # fields they predict without sharing a single class-level list/dict.
        if self.taps is None:
            self.taps = []
        if self.leaves_battlefield is None:
            self.leaves_battlefield = []
        if self.life_deltas is None:
            self.life_deltas = {}
        if self.pt_sets is None:
            self.pt_sets = {}
        if self.counter_deltas is None:
            self.counter_deltas = {}


@dataclass
class ActivatedAbility:
    """An activated ability on a permanent.

    Attributes:
        cost: A callable that checks/pays the cost given the game state.
        effect: A callable that applies the effect. For an untargeted ability
            it is invoked ``effect(game)``; for a *targeted* ability (``targeting``
            is set) it is invoked ``effect(game, targets, context)`` with the
            targets chosen at activation and stored on the stack object, and the
            :class:`~engine.stack.ActivationContext` captured at activation.
        targeting: Optional callable ``(game, source, controller) -> list | None``
            run **at activation, before costs are paid** (rule 602.2b/2c). It
            returns the chosen targets (a list; may be empty for a modal choice
            that needs none) or ``None`` to signal there is no legal target — in
            which case the ability cannot be activated and no cost is spent. The
            returned targets are stored on the :class:`~engine.stack.StackObject`
            and are **not** re-selected at resolution. When
            set, the effect is invoked ``effect(game, targets, context)`` with the
            :class:`~engine.stack.ActivationContext` captured at activation.
        can_activate: Optional callable ``(game, source, controller) -> bool``
            verifying source-zone and timing restrictions with no side effects.
            Checked **before** any target query or cost payment (rule 602.2a), so
            an illegal activation raises no query and spends nothing.
        predicted_outcome: Optional pure callable ``(game, source) ->
            PredictedOutcome | None`` used only by the replay executor to
            disambiguate a multi-ability source (Phase M). Returns a declarative
            :class:`PredictedOutcome` on the compared surfaces, or ``None`` when
            the ability is not currently applicable. Must not mutate game state.
        description: Human-readable description of the ability.
        printed: The predefined class of the printed ability (see ADR-017).
        zone: The zone the ability functions from — the battlefield unless the
            ability says otherwise (rule 113.6b), e.g. ``Zone.HAND`` for "Exile
            this card from your hand: …".
    """

    cost: Callable[..., Any]
    effect: Callable[..., Any]
    description: str = ""
    targeting: Callable[..., Any] | None = None
    can_activate: Callable[..., Any] | None = None
    predicted_outcome: Callable[..., Any] | None = None
    printed: type | None = None
    zone: Any = None


@dataclass
class LoyaltyAbility:
    """A planeswalker loyalty ability.

    Mirrors the :class:`ActivatedAbility` targeting contract (Phase D): a loyalty
    ability may carry a ``targeting`` hook chosen at activation, before the
    loyalty cost is paid, with the same legality-before-query-before-payment
    ordering Phase C established for activated abilities.

    Attributes:
        loyalty_cost: The loyalty cost (positive for ``+``, negative for ``−``).
        effect: A callable that applies the ability's effect. For an untargeted
            ability it is invoked ``effect(game)``; for a *targeted* ability
            (``targeting`` is set) it is invoked ``effect(game, targets, context)``
            with the targets chosen at activation and stored on the stack object,
            and the :class:`~engine.stack.ActivationContext` captured at activation.
        description: Human-readable description.
        targeting: Optional callable ``(game, source, controller) -> list | None``
            run **at activation, before the loyalty cost is paid**. Returns the
            chosen targets (a list; may be empty for an "up to one target" ability
            with no chosen/legal target — the ability still activates) or ``None``
            to signal a *required* target has no legal choice, in which case the
            ability cannot be activated. The result is stored on the stack object
            and passed to ``effect`` at resolution — never re-selected.
        printed: The predefined class of the printed ability (see ADR-017).
    """

    loyalty_cost: int
    effect: Callable[..., Any]
    description: str = ""
    targeting: Callable[..., Any] | None = None
    printed: type | None = None


@dataclass
class ManaAbility:
    """A mana ability (does not use the stack).

    Attributes:
        cost: A callable that checks/pays the cost.
        mana_produced: A callable that returns the mana added.
        description: Human-readable description.
        printed: The predefined class of the printed ability (see ADR-017).
        most: A callable ``(game)`` that returns how much mana it adds, for an
            ability that adds more than one.
        granted: Whether *printed* is the ability that grants this one, whose
            text quotes it, and not this one's own text.
    """

    cost: Callable[..., Any]
    mana_produced: Callable[..., Any]
    description: str = ""
    printed: type | None = None
    most: Callable[[Any], int] = lambda _game: 1
    granted: bool = False


@dataclass
class ContinuousEffect:
    """A continuous effect applied by an enchantment or other source.

    Attributes:
        apply: A callable that applies the effect to the game state.
        remove: A callable that removes the effect from the game state.
        description: Human-readable description.
    """

    apply: Callable[..., Any]
    remove: Callable[..., Any]
    description: str = ""


# ---------------------------------------------------------------------------
# GameObject — base class for zone-resident objects
# ---------------------------------------------------------------------------

class GameObject:
    """Base class for anything that can exist in a zone.

    Each instance receives a unique ``object_id`` via a class-level
    auto-incrementing counter.

    Attributes:
        object_id: Unique integer identifier (auto-assigned).
        owner: The player who owns this object.
        controller: The player who currently controls this object.
        printed_as: The predefined class a copy stands for — set on an object
            built as a copy of another, so it presents the copied card's class.
    """

    _next_id: int = 1
    printed_as: type | None = None

    def __init__(self, owner: Player | None = None, controller: Player | None = None) -> None:
        self.object_id: int = GameObject._next_id
        GameObject._next_id += 1
        self.owner: Player | None = owner
        self.controller: Player | None = controller if controller is not None else owner

    @classmethod
    def reset_id_counter(cls) -> None:
        """Reset the auto-incrementing counter (useful in tests)."""
        cls._next_id = 1


def printed_class(obj: Any) -> type | None:
    """The predefined class ``obj`` stands for, or ``None`` if it has none.

    A copy stands for what it copies; any other object for its own class, unless
    that class is one of this module's generic card types (a token built from a
    bare ``Creature``), which stand for no printed card (see ADR-017).
    """
    copied = getattr(obj, "printed_as", None)
    if copied is not None:
        return copied
    cls = type(obj)
    if not issubclass(cls, GameObject) or cls.__module__ == __name__:
        return None
    return cls


# ---------------------------------------------------------------------------
# CardImpl — abstract card implementation
# ---------------------------------------------------------------------------

# The counters that change power and toughness, and the fields that hold them.
POWER_TOUGHNESS_COUNTERS = (("+1/+1", "plus_one_counters"), ("-1/-1", "minus_one_counters"))


class CardImpl(GameObject):
    """Abstract base for all card implementations.

    Subclasses should override the ``can_cast``, ``on_cast``, ``on_resolve``,
    and other hook methods to implement card-specific behaviour.

    Attributes:
        name: Card name.
        mana_cost: The card's mana cost.
        card_types: Set of :class:`~engine.types.CardType` values.
        subtypes: Set of subtype strings (e.g. ``{"Elf", "Warrior"}``).
        supertypes: Set of :class:`~engine.types.Supertype` values.
        keywords: Combination of :class:`~engine.types.Keyword` flags.
        rules_text: The card's rules text string.
        alternative_cost_printed: The predefined classes of the printed
            abilities granting :meth:`alternative_costs`, in the same order.
    """

    alternative_cost_printed: tuple[type, ...] = ()

    def __init__(
        self,
        name: str = "",
        mana_cost: ManaCost | None = None,
        card_types: set[CardType] | None = None,
        subtypes: set[str] | None = None,
        supertypes: set[Supertype] | None = None,
        keywords: Keyword | None = None,
        rules_text: str = "",
        owner: Player | None = None,
        controller: Player | None = None,
    ) -> None:
        super().__init__(owner=owner, controller=controller)
        self.name: str = name
        self.mana_cost: ManaCost = mana_cost if mana_cost is not None else ManaCost()
        self.card_types: set[CardType] = card_types if card_types is not None else set()
        self.subtypes: set[str] = subtypes if subtypes is not None else set()
        self.supertypes: set[Supertype] = supertypes if supertypes is not None else set()
        self.keywords: Keyword = keywords if keywords is not None else Keyword(0)
        self.rules_text: str = rules_text
        # Snapshot original characteristics for continuous-effect reset.
        self._original_card_types: frozenset[CardType] = frozenset(self.card_types)
        self._original_keywords: Keyword = self.keywords
        # Generic (non-P/T) counter storage — e.g. "charge", "stash", "oil".
        # +1/+1 and -1/-1 counters live in dedicated fields on Creature.
        # Mutate via engine.game.add_counter / remove_counter, never by
        # writing the read-only ``counters`` view. This dict is not reset by
        # ``_reset_characteristics`` — generic counters persist across the
        # continuous-effect recalculation, unlike layer-derived stats.
        self._generic_counters: dict[str, int] = {}
        # Whether it has been under its controller's control continuously since
        # their most recent turn began, whatever it is now: an effect may make
        # it a creature later (rule 302.6).
        self.summoning_sick: bool = True

    # ------------------------------------------------------------------
    # Continuous-effect reset support
    # ------------------------------------------------------------------

    def _reset_characteristics(self) -> None:
        """Reset mutable characteristics to their original (pre-effect) values.

        Called by :meth:`EffectManager.apply_all` before reapplying effects
        so that the recalculation is idempotent.
        """
        self.card_types = set(self._original_card_types)
        self.keywords = self._original_keywords
        # What an effect on "enchanted creature" still writes to in the moment
        # before its Aura or Equipment falls off what is no creature any more.
        self.modified_power = self.modified_toughness = 0
        # Reset combat-restriction flags set by continuous effects (e.g. Pacifism).
        # These are reapplied by active effects during apply_all().
        self._cant_attack: bool = False
        self._cant_block: bool = False
        self._cant_be_blocked: bool = False
        self._cant_activate: bool = False
        self._max_attackers_blocked: int = 1
        # Clear granted protections so they are reapplied by active effects.
        if hasattr(self, "protections"):
            self.protections = []
        # The timestamp of the last layer 6 effect that makes this lose all its abilities.
        self.abilities_lost_at: int | None = None
        # A layer 4 or 5 effect that changes subtypes or colors keeps what it
        # found under these keys, so each recalculation starts from the values
        # it would have without the effect — whatever they have become since.
        if "_subtypes_before_effects" in self.__dict__:
            self.subtypes = self.__dict__.pop("_subtypes_before_effects")
        if "_colors_before_effects" in self.__dict__:
            colors = self.__dict__.pop("_colors_before_effects")
            if colors is None:
                self.__dict__.pop("colors", None)
            else:
                self.colors = colors

    @property
    def lost_abilities(self) -> bool:
        """Whether an effect has made this lose all its abilities."""
        return self.abilities_lost_at is not None

    def lose_abilities(self, game: GameState) -> None:
        """Lose all abilities to the continuous effect that is being applied;
        one granted later stays (rules 613.1f, 613.7)."""
        self.keywords = Keyword(0)
        self.abilities_lost_at = game.effect_manager.applying_timestamp

    def reset_for_zone_change(self) -> None:
        """Forget everything this object accumulated on the battlefield.

        An object that leaves the battlefield becomes a new object with no
        memory of its previous existence (rule 400.7): its counters (122.2),
        status (110.5d), controller (108.4a) and the choices made casting it
        are gone. Its state as it last existed is kept separately as
        last-known information (``engine.last_known``). Subclasses that hold
        more per-object state override this and call ``super()``.
        """
        self._generic_counters = {}
        self.__dict__.pop("_controller_before_effects", None)
        self.controller = self.owner
        if hasattr(self, "is_tapped"):
            self.is_tapped = False
        self.combat_damage_prevented = False
        self.summoning_sick = True
        if hasattr(self, "x_value"):
            self.x_value = 0
        if hasattr(self, "chosen_targets"):
            self.chosen_targets = []
        if hasattr(self, "colors_spent"):
            del self.colors_spent
        self._reset_characteristics()

    @property
    def counters(self) -> dict[str, int]:
        """Return a read-only view of its counters (type → count).

        Merges the generic counter dict with the ``+1/+1`` / ``-1/-1`` fields of
        what is, or has been, a creature. Only positive counts appear. Mutate
        counters through :func:`engine.game.add_counter` /
        :func:`~engine.game.remove_counter` — writing to the returned dict has
        no effect on the object.
        """
        result = {k: v for k, v in self._generic_counters.items() if v > 0}
        for kind, field in POWER_TOUGHNESS_COUNTERS:
            amount = getattr(self, field, 0)
            if amount > 0:
                result[kind] = result.get(kind, 0) + amount
        return result

    # ------------------------------------------------------------------
    # Hook methods — override in subclasses / card definitions
    # ------------------------------------------------------------------

    def can_cast(self, game: GameState) -> bool:
        """Return ``True`` if this card can currently be cast."""
        return True

    def cast_offers(
        self, game: GameState, player: Player, from_zone: Any, mode: Any
    ) -> list[tuple[Any, Callable[[], Any]]]:
        """The objects a Priority Query offers for casting this card, each with
        the call that casts it once chosen.

        The default offers the card itself, cast from *from_zone* in *mode*
        (an :class:`~engine.casting.CastMode`), when its timing allows casting
        it now. A multi-face card may offer one object per face, or offer the
        card and ask which face while casting it, judging each face's timing by
        that face's characteristics (CR 715.3a; see ADR-017). Offers never
        check costs, targets or :meth:`can_cast`: casting does, and a rejected
        cast is rolled back.
        """
        from engine import faces as card_faces
        from engine.casting import (
            can_cast_at_instant_speed,
            cast_permission,
            cast_spell,
            is_sorcery_speed,
        )

        permission = cast_permission(game, player, self)
        faces = (
            [self] if permission is not None and permission["normal_face_only"]
            else card_faces.faces_of(self)
        )
        faces = [
            face for face in faces
            if can_cast_at_instant_speed(face, player) or is_sorcery_speed(game, player)
        ]
        return card_faces.cast_offers(
            game, player, self, faces,
            lambda face: cast_spell(game, player, face, from_zone=from_zone, mode=mode),
        )

    def cost_reduction(self, game: GameState, targets: list[Any] | None = None) -> int:
        """Return this card's *self* generic-mana reduction for casting it.

        Override in subclasses to implement self-reduction mechanics
        (e.g. Embercleave costs {1} less for each attacking creature).
        *targets* carries the already-chosen targets so target-conditional
        reductions ("costs {3} less if it targets a tapped creature") can be
        expressed; it is ``None`` for cards that don't care. The returned
        value is clamped so generic mana cannot go below 0 — colored costs are
        never reduced. Reductions from *other* permanents come through
        :meth:`spell_cost_reduction`, not this hook.

        Returns:
            Non-negative integer representing generic mana to subtract.
        """
        return 0

    def spell_cost_reduction(
        self, game: GameState, spell: "CardImpl", caster: Player
    ) -> int:
        """Return the generic-mana reduction this permanent grants to *spell*.

        Override on a permanent (e.g. Archmage of Runes: "instant and sorcery
        spells you cast cost {1} less") to reduce the cost of *other* spells.
        The casting pipeline sweeps every battlefield permanent's hook when
        computing a spell's cost. Return 0 when the reduction does not apply.
        """
        return 0

    def alternative_costs(self, game: GameState) -> list[ManaCost]:
        """Return alternative mana costs the caster may pay instead of the
        normal mana cost (rule 118.9), e.g. Blasphemous Edict's "you may pay
        {B} rather than pay this spell's mana cost".

        Each entry fully replaces the mana cost when chosen. Return an empty
        list (the default) when no alternative is available — the caster is
        only offered a choice when this is non-empty. Each entry's printed
        ability is the matching entry of :attr:`alternative_cost_printed`.
        """
        return []

    def additional_costs(self, game: GameState) -> list[Any]:
        """Return this spell's additional costs (rule 118.8), each an
        :class:`~engine.additional_costs.AdditionalCost` listing the
        alternatives the caster may pay, e.g. Eaten Alive's "sacrifice a
        creature or pay {3}{B}". They are owed even when the spell is cast
        without paying its mana cost (rule 118.9d).
        """
        return []

    def on_cast(self, game: GameState) -> None:
        """Called when the card is cast (before it goes on the stack)."""

    def on_resolve(self, game: GameState) -> None:
        """Called when the spell resolves from the stack.

        Targets are available via ``self.chosen_targets`` — set at
        resolve-time by :func:`~engine.casting._resolve_spell` from
        :attr:`StackObject.targets`, or directly by test code.
        """

    def get_targets(self, game: GameState) -> list[Any]:
        """Return a list of legal targets for this card."""
        return []

    def register_triggers(self, game: GameState) -> None:
        """Register any triggered abilities this card provides."""

    def register_replacement_effects(self, game: GameState) -> None:
        """Register any replacement effects this card provides."""

    def get_activated_abilities(self) -> list[ActivatedAbility]:
        """Return activated abilities this card provides."""
        return []

    def get_modes(self) -> list[Mode]:
        """Return available modes for modal spells/abilities.

        Non-modal cards return an empty list by default.
        """
        return []


# ---------------------------------------------------------------------------
# Creature
# ---------------------------------------------------------------------------

class Creature(CardImpl):
    """A creature card.

    Attributes:
        base_power: The printed power value (rule 208.1). Immutable after init.
        base_toughness: The printed toughness value. Immutable after init.
        modified_power: Current power after continuous effects (Layer 7c), before counters.
            Reset to ``base_power`` each effect cycle; continuous effects write here.
        modified_toughness: Current toughness after continuous effects, before counters.
        damage_marked: Amount of damage currently marked on this creature.
        is_tapped: Whether the creature is tapped.
        summoning_sick: Whether the creature has summoning sickness.
        is_attacking: Combat flag — currently declared as an attacker.
        is_blocking: Combat flag — currently declared as a blocker.
        plus_one_counters: Number of +1/+1 counters.
        minus_one_counters: Number of -1/-1 counters.
        is_token: Whether this object is a token (for SBA checks).
    """

    def __init__(
        self,
        name: str = "",
        mana_cost: ManaCost | None = None,
        card_types: set[CardType] | None = None,
        subtypes: set[str] | None = None,
        supertypes: set[Supertype] | None = None,
        keywords: Keyword | None = None,
        rules_text: str = "",
        owner: Player | None = None,
        controller: Player | None = None,
        base_power: int = 0,
        base_toughness: int = 0,
    ) -> None:
        # Always include CREATURE in card_types.
        card_types = (card_types or set()) | {CardType.CREATURE}
        super().__init__(
            name=name,
            mana_cost=mana_cost,
            card_types=card_types,
            subtypes=subtypes,
            supertypes=supertypes,
            keywords=keywords,
            rules_text=rules_text,
            owner=owner,
            controller=controller,
        )
        self.base_power: int = base_power
        self.base_toughness: int = base_toughness
        self.modified_power: int = base_power
        self.modified_toughness: int = base_toughness
        self.damage_marked: int = 0
        self.is_tapped: bool = False
        self.is_attacking: bool = False
        self.is_blocking: bool = False
        self.plus_one_counters: int = 0
        self.minus_one_counters: int = 0
        self.is_token: bool = False
        self.dealt_deathtouch_damage: bool = False
        self._base_plus_one_counters: int = 0
        self._base_minus_one_counters: int = 0

    def _reset_characteristics(self) -> None:
        """Reset creature characteristics to pre-effect values."""
        super()._reset_characteristics()
        self.modified_power = self.base_power
        self.modified_toughness = self.base_toughness
        self.plus_one_counters = self._base_plus_one_counters
        self.minus_one_counters = self._base_minus_one_counters

    def reset_for_zone_change(self) -> None:
        self.plus_one_counters = 0
        self.minus_one_counters = 0
        self._base_plus_one_counters = 0
        self._base_minus_one_counters = 0
        self.damage_marked = 0
        self.dealt_deathtouch_damage = False
        self.is_attacking = False
        self.is_blocking = False
        super().reset_for_zone_change()

    @property
    def power(self) -> int:
        """Current power including counter modifications. What is no creature
        has no power or toughness (rule 208.3)."""
        if CardType.CREATURE not in self.card_types:
            return 0
        return self.modified_power + self.plus_one_counters - self.minus_one_counters

    @property
    def toughness(self) -> int:
        """Current toughness including counter modifications."""
        if CardType.CREATURE not in self.card_types:
            return 0
        return self.modified_toughness + self.plus_one_counters - self.minus_one_counters


# ---------------------------------------------------------------------------
# Instant / Sorcery
# ---------------------------------------------------------------------------

class Instant(CardImpl):
    """An instant spell — no extra fields beyond CardImpl."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs["card_types"] = (kwargs.get("card_types") or set()) | {CardType.INSTANT}
        super().__init__(**kwargs)


class Sorcery(CardImpl):
    """A sorcery spell — no extra fields beyond CardImpl."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs["card_types"] = (kwargs.get("card_types") or set()) | {CardType.SORCERY}
        super().__init__(**kwargs)


# ---------------------------------------------------------------------------
# Enchantment
# ---------------------------------------------------------------------------

class Enchantment(CardImpl):
    """An enchantment card.

    For auras, use the :class:`Aura` subclass which sets ``is_aura = True``.
    The base ``Enchantment`` class retains the ``attached_to`` attribute for
    backwards compatibility but marks ``is_aura = False`` so that state-based
    actions do not treat a non-aura enchantment as an unattached aura.

    Attributes:
        attached_to: The object this enchantment is attached to (``None``
            if not an aura or not yet attached).
        is_aura: ``False`` for regular enchantments; ``True`` for auras.
    """

    is_aura: bool = False

    def __init__(self, attached_to: Any | None = None, **kwargs: Any) -> None:
        kwargs["card_types"] = (kwargs.get("card_types") or set()) | {CardType.ENCHANTMENT}
        super().__init__(**kwargs)
        self.attached_to: Any | None = attached_to

    def reset_for_zone_change(self) -> None:
        self.attached_to = None
        super().reset_for_zone_change()

    def apply_continuous_effect(self, game: GameState) -> None:
        """Apply the enchantment's continuous effect to the game."""

    def on_enchant(self, game: GameState) -> None:
        """Called when this enchantment becomes attached to an object."""

    def on_detach(self, game: GameState) -> None:
        """Called when this enchantment is detached from its object."""


class Aura(Enchantment):
    """An Aura enchantment — attaches to a permanent on the battlefield.

    Sets ``is_aura = True`` so that state-based actions correctly identify
    this as an aura (and move it to the graveyard when unattached).

    Attributes:
        is_aura: Always ``True`` for auras.
    """

    is_aura: bool = True

    def __init__(self, attached_to: Any | None = None, **kwargs: Any) -> None:
        super().__init__(attached_to=attached_to, **kwargs)


# ---------------------------------------------------------------------------
# Artifact / ArtifactCreature
# ---------------------------------------------------------------------------

class Artifact(CardImpl):
    """An artifact card.

    Attributes:
        is_tapped: Whether the artifact is currently tapped.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs["card_types"] = (kwargs.get("card_types") or set()) | {CardType.ARTIFACT}
        super().__init__(**kwargs)
        self.is_tapped: bool = False


class ArtifactCreature(Creature):
    """An artifact creature — combines Artifact and Creature types.

    Inherits creature combat stats and behaviour from :class:`Creature`.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs["card_types"] = (kwargs.get("card_types") or set()) | {CardType.ARTIFACT, CardType.CREATURE}
        super().__init__(**kwargs)


def _obj_on_battlefield(game: GameState, obj: Any) -> bool:
    """Return ``True`` if *obj* is on any player's battlefield."""
    for player in game.players:
        if game.get_battlefield(player).contains(obj):
            return True
    return False


def _on_battlefield_same_stint(game: GameState, obj: Any, stint_id: Any) -> bool:
    """Return ``True`` if *obj* is on the battlefield in the *same* stint as
    *stint_id* (the battlefield instance id captured at activation).

    ``False`` when *obj* has left the battlefield, or when it left and returned
    (a new stint, hence a new instance id). ``stint_id`` of ``None`` — the object
    was not on the battlefield at activation — is never a match.
    """
    from engine.types import Zone

    if stint_id is None:
        return False
    for player in game.players:
        if game.get_battlefield(player).contains(obj):
            return game.refs.instance_id(obj, Zone.BATTLEFIELD.value) == stint_id
    return False


class Equipment(Artifact):
    """An Equipment artifact (rule 301.5) — a first-class attachment type.

    Equipment attaches to a creature its controller controls via a
    sorcery-speed equip ability and buffs that creature through continuous
    effects registered on attach and removed on detach. Lifecycle cleanup is
    fully engine-driven:

    * **Equipment leaves the battlefield** — ``move_to_zone`` removes every
      continuous effect keyed to this source, so the buff vanishes.
    * **Equipped creature leaves** — the attachment state-based action
      (``_sba_aura_unattached``) detaches this Equipment, which removes the
      effects.

    Subclasses declare the buff by overriding :meth:`make_equip_effects`
    (and may add triggers via ``register_triggers``). They pass ``equip_cost``
    as a real :class:`~engine.types.ManaCost` — colored pips included, no
    generic-mana approximation.

    Attributes:
        is_equipment: Always ``True`` (consulted by the attachment SBA and the
            replacement of the historical ``getattr(..., "is_equipment")``
            duck-type).
        attached_to: The creature this Equipment is attached to, or ``None``.
        equip_cost: The mana cost of the equip activated ability.
        equip_printed: The predefined class of the printed equip ability.
    """

    is_equipment: bool = True
    equip_printed: type | None = None

    def __init__(self, *, equip_cost: ManaCost | None = None, **kwargs: Any) -> None:
        kwargs["subtypes"] = (kwargs.get("subtypes") or set()) | {"Equipment"}
        super().__init__(**kwargs)
        self.attached_to: Any | None = None
        self.equip_cost: ManaCost = equip_cost if equip_cost is not None else ManaCost()
        self._equip_effect_refs: list[Any] = []

    # ------------------------------------------------------------------
    # Attach / detach lifecycle
    # ------------------------------------------------------------------

    def reset_for_zone_change(self) -> None:
        self.attached_to = None
        self._equip_effect_refs = []
        super().reset_for_zone_change()

    def make_equip_effects(self, game: GameState) -> list[Any]:
        """Return the continuous effects that buff ``self.attached_to``.

        Called at attach time with ``attached_to`` already set. Override in
        subclasses. Each returned effect must use ``source=self`` and should
        self-guard via :meth:`is_equip_active` so it no-ops in the window
        between the equipped creature dying and the SBA detaching.
        """
        return []

    def is_equip_active(self, game: GameState) -> bool:
        """``True`` if both this Equipment and its equipped creature are on the
        battlefield — the condition under which the buff applies. What has
        stopped being a creature is not equipped (rule 301.5c)."""
        creature = self.attached_to
        if creature is None or CardType.CREATURE not in getattr(creature, "card_types", {CardType.CREATURE}):
            return False
        return _obj_on_battlefield(game, self) and _obj_on_battlefield(game, creature)

    def _legal_equip_targets(
        self, game: GameState, controller: Any | None = None
    ) -> list[Any]:
        """Creatures *controller* controls that this Equipment may target — the
        legal equip targets (rule 702.6e).

        Evaluated relative to *controller* (the equip ability's controller), not
        the Equipment's possibly-changed current controller; defaults to the
        Equipment's current controller when not supplied. Creatures with
        protection from this Equipment are excluded from the option set (the T in
        DEBT — a protected creature cannot be equipped).
        """
        from engine.protection import has_protection_from

        if controller is None:
            controller = getattr(self, "controller", None)
        if controller is None:
            return []
        return [
            obj
            for obj in game.controlled_permanents(controller)
            if CardType.CREATURE in getattr(obj, "card_types", set())
            and not has_protection_from(obj, self)
        ]

    def _is_legal_equip_target_for(
        self, game: GameState, target: Any, controller: Any
    ) -> bool:
        """``True`` if *target* is (still) a legal equip target for *controller*
        — a creature that player controls, on the battlefield, without protection
        from this Equipment. Used to revalidate the activation-time target
        against the *ability's* controller when the equip ability resolves."""
        return target is not None and target in self._legal_equip_targets(
            game, controller
        )

    def equip(self, target: Any, game: GameState) -> None:
        """Attach to *target* (detaching from any previous creature first) and
        register the buff effects. Re-derives continuous effects so the buff
        takes hold immediately."""
        if target is None or self.attached_to is target:
            return
        # An Equipment attaches to only one creature at a time.
        self._remove_equip_effects(game)
        self.attached_to = target
        self.on_attach(game)
        self._register_equip_effects(game)
        self._rederive(game)

    def detach(self, game: GameState) -> None:
        """Detach from the equipped creature and remove the buff effects."""
        had_target = self.attached_to is not None
        self._remove_equip_effects(game)
        self.attached_to = None
        if had_target:
            self.on_detach(game)
            self._rederive(game)

    def on_attach(self, game: GameState) -> None:
        """Hook after this Equipment attaches (before its effects register)."""

    def on_detach(self, game: GameState) -> None:
        """Hook after this Equipment detaches."""

    def _register_equip_effects(self, game: GameState) -> None:
        mgr = getattr(game, "effect_manager", None)
        if mgr is None:
            return
        for eff in self.make_equip_effects(game):
            self._equip_effect_refs.append(mgr.add(eff))

    def _remove_equip_effects(self, game: GameState) -> None:
        mgr = getattr(game, "effect_manager", None)
        if mgr is not None:
            for eff in self._equip_effect_refs:
                mgr.remove(eff)
        self._equip_effect_refs = []

    def _rederive(self, game: GameState) -> None:
        # Always re-derive: detach may have just removed the last effect, and a
        # skipped reset would leave the departed buff baked into modified stats.
        # equip/detach are infrequent, so the full pass is cheap here.
        mgr = getattr(game, "effect_manager", None)
        if mgr is not None:
            mgr.apply_all(game)

    # ------------------------------------------------------------------
    # Equip activated ability (sorcery speed, target creature you control)
    # ------------------------------------------------------------------

    def get_activated_abilities(self) -> list[ActivatedAbility]:
        return [self._make_equip_ability()]

    def _make_equip_ability(self) -> ActivatedAbility:
        equipment = self

        def _can_activate(game: GameState, source: Any, controller: Any) -> bool:
            # Activation legality (rule 602.2a), checked before any target query
            # or payment: the equip ability may only be activated by the player
            # who currently controls the Equipment (rule 602.2 — a player may
            # activate an activated ability only if they control its source),
            # while the Equipment is on the battlefield, and at sorcery speed
            # (rule 702.6e).
            from engine.casting import is_sorcery_speed

            if controller is None:
                return False
            if not _obj_on_battlefield(game, source):
                return False
            # The activation-time controller must currently control the
            # Equipment — a control change away from that player makes the equip
            # ability unavailable to them (and stops another player activating an
            # Equipment they do not control).
            if getattr(source, "controller", None) is not controller:
                return False
            return is_sorcery_speed(game, controller)

        def _cost(game: GameState, source: Any) -> bool:
            from engine.casting import is_sorcery_speed, pay_mana

            controller = getattr(source, "controller", None)
            if controller is None:
                return False
            # Equip is sorcery speed (rule 702.6e).
            if not is_sorcery_speed(game, controller):
                return False
            return pay_mana(game, controller, equipment.equip_cost, source)

        def _targeting(game: GameState, source: Any, controller: Any) -> list[Any] | None:
            # Choose the equip target at activation, before costs are paid,
            # relative to the activating controller. Return None when no legal
            # target exists so the ability cannot be activated and no mana is
            # spent (rule 602.2b — no legal target). Protected creatures are
            # already excluded from the legal-target set.
            from engine.card_queries import choose_object

            legal = equipment._legal_equip_targets(game, controller)
            if not legal:
                return None
            target = choose_object(
                game,
                controller,
                legal,
                "Choose a creature to equip",
                source_card=equipment,
            )
            if target is None:
                return None
            return [target]

        def _effect(
            game: GameState, targets: list[Any], context: Any = None
        ) -> None:
            # Resolve using the target chosen at activation (stored on the stack
            # object) — never re-select here, never retarget (rule 608.2b/608.2c).
            # Revalidate against the activation-time context: the Equipment and
            # the target must both still be on the battlefield in the *same*
            # stint they were at activation (a leave-and-return is a new object),
            # and the target must still be a legal equip target for the ability's
            # controller (creature you control, no protection). Any failure and
            # the ability resolves without attaching and without registering
            # effects.
            target = targets[0] if targets else None
            if target is None or context is None:
                return
            # Source stint: the Equipment must be the same battlefield permanent.
            if not _on_battlefield_same_stint(
                game, equipment, context.source_instance_id
            ):
                return
            # Target stint: the target must be the same battlefield permanent.
            target_stint = (
                context.target_instance_ids[0]
                if context.target_instance_ids
                else None
            )
            if not _on_battlefield_same_stint(game, target, target_stint):
                return
            # Legality relative to the ability's controller (not the Equipment's
            # possibly-changed current controller), including protection.
            if not equipment._is_legal_equip_target_for(
                game, target, context.controller
            ):
                return
            equipment.equip(target, game)

        return ActivatedAbility(
            cost=_cost,
            effect=_effect,
            targeting=_targeting,
            can_activate=_can_activate,
            description=f"Equip {equipment.equip_cost}",
            printed=equipment.equip_printed,
        )


# ---------------------------------------------------------------------------
# Planeswalker
# ---------------------------------------------------------------------------

class Planeswalker(CardImpl):
    """A planeswalker card.

    Attributes:
        starting_loyalty: The starting loyalty printed on the card.
        loyalty: Current loyalty counter value.
    """

    def __init__(
        self,
        starting_loyalty: int = 0,
        **kwargs: Any,
    ) -> None:
        kwargs["card_types"] = (kwargs.get("card_types") or set()) | {CardType.PLANESWALKER}
        super().__init__(**kwargs)
        self.starting_loyalty: int = starting_loyalty
        self.loyalty: int = starting_loyalty

    def reset_for_zone_change(self) -> None:
        self.loyalty = self.starting_loyalty
        for name in ("damage_marked", "plus_one_counters", "minus_one_counters"):
            if name in self.__dict__:
                self.__dict__[name] = 0
        for name in ("dealt_deathtouch_damage", "is_attacking", "is_blocking"):
            self.__dict__.pop(name, None)
        super().reset_for_zone_change()

    @property
    def counters(self) -> dict[str, int]:
        """Every counter it has, the ``+1/+1`` counters it got as a creature
        and, on the battlefield, its loyalty counters included."""
        from engine.types import Zone

        result = super().counters
        # Off the battlefield its loyalty is the printed number (rule 306.5a).
        if self.loyalty > 0 and any(
            player is not None and player.zones[Zone.BATTLEFIELD].contains(self)
            for player in (self.owner, self.controller)
        ):
            result["loyalty"] = self.loyalty
        return result

    def _reset_characteristics(self) -> None:
        """A planeswalker an effect made a creature (Sarkhan the Masterless) is
        one only while that effect reapplies: its power and toughness go away
        with the effect, its creature types and colors return to the printed
        ones."""
        super()._reset_characteristics()
        for name in ("base_power", "base_toughness"):
            self.__dict__.pop(name, None)

    def become_creature(self, *creature_types: str) -> None:
        """Layer 4: it becomes a creature of ``creature_types`` and nothing
        else — no longer a planeswalker, with no other subtypes — but keeps
        its supertypes, abilities and counters (rule 205.1a–b). It has the
        0/0 base a type change gives a permanent that has no printed power and
        toughness, until effects in layer 7 set them."""
        self.__dict__.setdefault("_subtypes_before_effects", set(self.subtypes))
        self.card_types = {CardType.CREATURE}
        self.subtypes = set(creature_types)
        self.base_power = self.base_toughness = 0
        self.modified_power = self.modified_toughness = 0
        for kind, name in POWER_TOUGHNESS_COUNTERS:
            # Those put on it before it was a creature count too (rule 122.1a).
            self.__dict__[name] = self.__dict__.get(name, 0) + self._generic_counters.pop(kind, 0)
        self.__dict__.setdefault("damage_marked", 0)
        self.__dict__.setdefault("dealt_deathtouch_damage", False)

    def set_colors(self, colors: set[Any]) -> None:
        """Layer 5: its colors become ``colors``."""
        self.__dict__.setdefault("_colors_before_effects", getattr(self, "colors", None))
        self.colors = set(colors)

    @property
    def power(self) -> int:
        return self.modified_power + self.plus_one_counters - self.minus_one_counters

    @property
    def toughness(self) -> int:
        return self.modified_toughness + self.plus_one_counters - self.minus_one_counters

    def get_loyalty_abilities(self) -> list[LoyaltyAbility]:
        """Return the planeswalker's loyalty abilities."""
        return []


# ---------------------------------------------------------------------------
# Land
# ---------------------------------------------------------------------------

class Land(CardImpl):
    """A land card.

    Lands are not cast — they are played via a special action. ``can_cast``
    always returns ``False``.

    Attributes:
        is_tapped: Whether the land is currently tapped.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs["card_types"] = (kwargs.get("card_types") or set()) | {CardType.LAND}
        super().__init__(**kwargs)
        self.is_tapped: bool = False

    def can_cast(self, game: GameState) -> bool:
        """Lands cannot be cast; they are played as a special action."""
        return False

    def get_mana_abilities(self) -> list[ManaAbility]:
        """Return the land's mana abilities."""
        return []


class CreatureLand(Land):
    """A land that has an ability which makes it a creature for a while. It has
    the state of a creature all the time, so that whatever makes it one later
    finds the counters it got before."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.base_power: int = 0
        self.base_toughness: int = 0
        self.modified_power: int = 0
        self.modified_toughness: int = 0
        self._begin_creature_state()

    def _begin_creature_state(self) -> None:
        self.plus_one_counters: int = 0
        self.minus_one_counters: int = 0
        self.damage_marked: int = 0
        self.dealt_deathtouch_damage: bool = False
        self.is_attacking: bool = False
        self.is_blocking: bool = False

    def reset_for_zone_change(self) -> None:
        self._begin_creature_state()
        super().reset_for_zone_change()

    @property
    def power(self) -> int:
        return self.modified_power + self.plus_one_counters - self.minus_one_counters

    @property
    def toughness(self) -> int:
        return self.modified_toughness + self.plus_one_counters - self.minus_one_counters
