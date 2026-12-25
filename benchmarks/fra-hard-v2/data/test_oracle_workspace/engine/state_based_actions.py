"""State-based actions checker and resolver.

State-based actions (SBAs) are game rules that are checked and applied
automatically whenever a player would receive priority.  They are checked
repeatedly until no more actions are taken, at which point triggered
abilities are placed on the stack.

References: MTG Comprehensive Rules §704.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from engine.events import CreatureDiesReplacementEvent
from engine.types import CardType, Supertype, Zone
from engine.zones import ZoneContainer

if TYPE_CHECKING:
    from engine.game_state import GameState
    from engine.player import Player


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _cant_lose(player: Player) -> bool:
    """Whether an effect such as Herald of Eternal Dawn's says *player* can't
    lose the game; in a two-player game that is also "your opponents can't
    win the game"."""
    return player.cant_lose


def _cancel_losses_that_cannot_happen(game: GameState) -> None:
    """A player who can't lose the game doesn't, whatever made them lose
    (rule 101.2): an unpaid Slaughter Pact sets ``has_lost`` like any other
    effect, and the loss never happens."""
    for player in game.players:
        if player.has_lost and _cant_lose(player):
            player.has_lost = False


def _battlefield(game: GameState, player: Player) -> ZoneContainer:
    """Return *player*'s battlefield zone."""
    return player.zones[Zone.BATTLEFIELD]


def _graveyard(game: GameState, player: Player) -> ZoneContainer:
    """Return *player*'s graveyard zone."""
    return player.zones[Zone.GRAVEYARD]


def _move_to_graveyard(game: GameState, player: Player, obj: Any) -> None:
    """Move *obj* from the battlefield to its owner's graveyard (or a
    replacement destination).

    Delegates to :func:`~engine.zones.move_to_zone` which handles
    replacement effects, event firing (``LEAVES_BATTLEFIELD``,
    ``CREATURE_DIES``), and trigger/effect unregistration.
    """
    from engine.zones import move_to_zone

    bf = _battlefield(game, player)
    if bf.contains(obj):
        controller = getattr(obj, "controller", player)
        owner = getattr(obj, "owner", controller)
        move_to_zone(
            game,
            obj,
            Zone.BATTLEFIELD,
            Zone.GRAVEYARD,
            replacement_event=CreatureDiesReplacementEvent(
                creature=obj, destination="graveyard",
                controller=controller, owner=owner,
            ),
        )



def _sba_put_into_graveyards(game: GameState) -> bool:
    """Put every permanent that a state-based action puts into a graveyard
    there, all at once (rule 704.3)."""
    from engine.zones import leaving_together

    leaving = [
        *_creatures_with_zero_toughness(game),
        *_creatures_destroyed_by_damage(game),
        *_planeswalkers_without_loyalty(game),
        *_legends_not_kept(game),
        *_auras_unattached(game),
    ]
    if not leaving:
        return False
    with leaving_together(game, [obj for _, obj in leaving]):
        for player, obj in leaving:
            _move_to_graveyard(game, player, obj)
    return True


def _owner_of(game: GameState, obj: Any) -> Player:
    """Return the owner of *obj*.

    Falls back to checking which player's battlefield contains the object,
    then defaults to the first player.
    """
    if hasattr(obj, "owner"):
        return obj.owner
    # Fallback: check each player's battlefield
    for player in game.players:
        if _battlefield(game, player).contains(obj):
            return player
    return game.players[0]


# ---------------------------------------------------------------------------
# Individual SBA checks
# ---------------------------------------------------------------------------

def _sba_player_life_zero(game: GameState) -> bool:
    """A player with 0 or less life loses the game."""
    action_taken = False
    for player in game.players:
        if player.life <= 0 and not player.has_lost and not _cant_lose(player):
            player.has_lost = True
            action_taken = True
    return action_taken


def _creatures_with_zero_toughness(game: GameState) -> list[tuple[Player, Any]]:
    """The creatures with toughness 0 or less (rule 704.5f)."""
    to_remove: list[tuple[Player, Any]] = []
    for player in game.players:
        for obj in _battlefield(game, player).get_all():
            if CardType.CREATURE in getattr(obj, "card_types", {CardType.CREATURE}) and hasattr(obj, "toughness") and obj.toughness <= 0:
                to_remove.append((player, obj))
    return to_remove


def _planeswalkers_without_loyalty(game: GameState) -> list[tuple[Player, Any]]:
    """The planeswalkers with 0 loyalty (rule 704.5i)."""
    # A permanent protects the planeswalkers its controller controls, wherever
    # the engine keeps it.
    protected = {
        id(getattr(card, "controller", None))
        for player in game.players
        for card in _battlefield(game, player).get_all()
        if getattr(card, "protects_zero_loyalty", False)
    }
    return [
        (player, obj)
        for player in game.players
        for obj in _battlefield(game, player).get_all()
        if CardType.PLANESWALKER in getattr(obj, "card_types", ()) and getattr(obj, "loyalty", 1) <= 0
        and id(getattr(obj, "controller", player)) not in protected
    ]


def _creatures_destroyed_by_damage(game: GameState) -> list[tuple[Player, Any]]:
    """The creatures with lethal damage marked on them.

    Lethal damage means ``damage_marked >= toughness`` (rule 704.5g) or the
    creature has been dealt damage by a source with deathtouch since the last
    check and has any damage marked on it (rule 704.5h).  Creatures with the ``indestructible``
    keyword are skipped.
    """
    to_remove: list[tuple[Player, Any]] = []
    for player in game.players:
        for obj in _battlefield(game, player).get_all():
            # Only since the last check (rule 704.5h).
            dealt_deathtouch_damage = getattr(obj, "dealt_deathtouch_damage", False)
            if dealt_deathtouch_damage:
                obj.dealt_deathtouch_damage = False
            if CardType.CREATURE not in getattr(obj, "card_types", {CardType.CREATURE}) or not hasattr(obj, "toughness") or not hasattr(obj, "damage_marked"):
                continue
            if obj.toughness <= 0:
                # It is put into the graveyard anyway, and not destroyed.
                continue

            # Skip indestructible creatures
            if hasattr(obj, "keywords"):
                from engine.types import Keyword

                if Keyword.INDESTRUCTIBLE in obj.keywords:
                    continue

            lethal = obj.damage_marked >= obj.toughness
            # Rule 704.5h: creature dealt damage by a deathtouch source
            deathtouch_lethal = (
                dealt_deathtouch_damage
                and obj.damage_marked > 0
            )

            if lethal or deathtouch_lethal:
                to_remove.append((player, obj))

    return to_remove


def _sba_draw_from_empty_library(game: GameState) -> bool:
    """A player who attempted to draw from an empty library loses the game."""
    action_taken = False
    for player in game.players:
        if not player.drawn_from_empty_library:
            continue
        # Rule 704.5b counts only the draws since the last check: a draw that a
        # player who can't lose survived must not cost them the game later.
        player.drawn_from_empty_library = False
        if not player.has_lost and not _cant_lose(player):
            player.has_lost = True
            action_taken = True
    return action_taken


def _legends_not_kept(game: GameState) -> list[tuple[Player, Any]]:
    """The legendary permanents the legend rule puts into a graveyard: of
    those with the same name a player controls, all but the one that player
    chooses in a Player Query (rule 704.5j). The choice may fall on one that
    another state-based action is putting there at the same time (rule 704.3)."""
    lost = []
    for player in game.players:
        if getattr(player, "legend_rule_suppressed", False):
            continue
        legendaries: dict[str, list[Any]] = defaultdict(list)
        for obj in game.controlled_permanents(player):
            if (
                hasattr(obj, "supertypes")
                and Supertype.LEGENDARY in obj.supertypes
                and hasattr(obj, "name")
            ):
                legendaries[obj.name].append(obj)
        for name, objs in legendaries.items():
            if len(objs) >= 2:
                keep = _choose_legend_keep(game, player, objs, name)
                lost += [
                    (next(p for p in game.players if _battlefield(game, p).contains(obj)), obj)
                    for obj in objs if obj is not keep
                ]
    return lost


def _choose_legend_keep(
    game: GameState, player: Any, objs: list[Any], name: str
) -> Any:
    """Raise an OBJECT Player Query for the legend rule; map back to the object."""
    from engine.queries import PlayerQuery, ask
    from engine.refs_registry import object_options

    seat = game.refs.seat_of(player)
    options, by_decision = object_options(
        game.refs, ((o, "battlefield", seat) for o in objs)
    )
    query = PlayerQuery(
        source=(game.refs.player_decision(player, seat=seat),),
        prompt=f"legend rule: choose which {name!r} to keep",
        options=options,
        min=1,
        max=1,
    )
    answer = ask(player, query)
    return by_decision[answer.selected[0]]


def _sba_token_not_on_battlefield(game: GameState) -> bool:
    """Tokens that are not on the battlefield, and copies of cards that are
    neither there nor on the stack, cease to exist (rules 704.5d-e). The copy
    that a prepared permanent keeps in exile stays (rule 722.3c).
    """
    action_taken = False
    kept = {
        id(getattr(permanent, "prepared_copy", None))
        for player in game.players
        for permanent in _battlefield(game, player).get_all()
    }
    non_battlefield_zones = [
        Zone.HAND,
        Zone.GRAVEYARD,
        Zone.LIBRARY,
        Zone.EXILE,
        Zone.STACK,
        Zone.COMMAND,
    ]
    for player in game.players:
        for zone_type in non_battlefield_zones:
            zone = player.zones[zone_type]
            tokens = [
                obj
                for obj in zone.get_all()
                if getattr(obj, "is_token", False)
                or (getattr(obj, "is_card_copy", False) and zone_type is not Zone.STACK and id(obj) not in kept)
            ]
            for token in tokens:
                zone.remove(token)
                action_taken = True
    return action_taken


def _attachment_illegal_due_to_protection(obj: Any) -> bool:
    """Return ``True`` if *obj* (aura or equipment) is illegally attached due to protection."""
    attached = getattr(obj, "attached_to", None)
    if attached is None:
        return False
    from engine.protection import has_protection_from
    return has_protection_from(attached, obj)


def _enchants_illegally(game: GameState, aura: Any) -> bool:
    """Whether *aura* is attached to something its enchant ability does not
    allow, such as a creature that has become a land (rule 704.5m)."""
    from engine.card import CardImpl
    from engine.casting import _safe_filter

    if not isinstance(aura, CardImpl) or type(aura).get_targets is CardImpl.get_targets:
        return False
    return not any(
        requirement.filter_fn is None or _safe_filter(requirement.filter_fn, aura.attached_to)
        for requirement in aura.get_targets(game)
    )


def _auras_unattached(game: GameState) -> list[tuple[Player, Any]]:
    """The Auras that are attached to nothing, to what is no longer on the
    battlefield or has protection from them, or to what they cannot enchant
    (rule 704.5m)."""
    return [
        (player, obj)
        for player in game.players
        for obj in _battlefield(game, player).get_all()
        if getattr(obj, "is_aura", False) and hasattr(obj, "attached_to") and (
            not _is_attached(game, obj)
            or _attachment_illegal_due_to_protection(obj)
            or _enchants_illegally(game, obj)
        )
    ]


def _is_attached(game: GameState, attachment: Any) -> bool:
    return attachment.attached_to is not None and any(
        _battlefield(game, player).contains(attachment.attached_to) for player in game.players
    )


def _sba_equipment_unattached(game: GameState) -> bool:
    """An Equipment stays on the battlefield but becomes unattached when its
    creature is gone, has protection from it, or has stopped being a creature,
    as a planeswalker Sarkhan animated does at end of turn (rule 704.5n)."""
    to_unattach = [
        obj
        for player in game.players
        for obj in _battlefield(game, player).get_all()
        if getattr(obj, "is_equipment", False) and getattr(obj, "attached_to", None) is not None and (
            not _is_attached(game, obj)
            or CardType.CREATURE not in getattr(obj.attached_to, "card_types", {CardType.CREATURE})
            or _attachment_illegal_due_to_protection(obj)
        )
    ]
    for obj in to_unattach:
        # Prefer the Equipment lifecycle so its buff continuous effects are
        # removed; fall back to a bare unattach for duck-typed objects.
        detach = getattr(obj, "detach", None)
        if callable(detach):
            detach(game)
        else:
            obj.attached_to = None
    return bool(to_unattach)


def _sba_counter_annihilation(game: GameState) -> bool:
    """+1/+1 and -1/-1 counters on the same permanent annihilate in pairs."""
    action_taken = False
    for player in game.players:
        for obj in _battlefield(game, player).get_all():
            if (
                hasattr(obj, "plus_one_counters")
                and hasattr(obj, "minus_one_counters")
            ):
                plus = obj.plus_one_counters
                minus = obj.minus_one_counters
                if plus > 0 and minus > 0:
                    annihilate = min(plus, minus)
                    obj.plus_one_counters -= annihilate
                    obj.minus_one_counters -= annihilate
                    # Persist the annihilation into the base shadow fields too,
                    # otherwise the reset-then-reapply cycle in apply_all would
                    # restore the annihilated counters from _base_*.
                    if hasattr(obj, "_base_plus_one_counters"):
                        obj._base_plus_one_counters = obj.plus_one_counters
                    if hasattr(obj, "_base_minus_one_counters"):
                        obj._base_minus_one_counters = obj.minus_one_counters
                    action_taken = True
    return action_taken


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def check_state_based_actions(game: GameState) -> bool:
    """Perform a single pass of all state-based actions.

    Returns ``True`` if any action was taken during this pass.  The caller
    should invoke this repeatedly until it returns ``False`` to ensure the
    game state is fully stable.
    """
    action_taken = False
    # Player with 0 or less life loses
    action_taken = _sba_player_life_zero(game) or action_taken
    # Player who drew from empty library loses, unless something that leaves
    # below keeps them from losing: all of these happen at once (rule 704.3)
    action_taken = _sba_draw_from_empty_library(game) or action_taken
    # Dead creatures, planeswalkers without loyalty, spare legends and
    # unattached Auras → graveyard
    action_taken = _sba_put_into_graveyards(game) or action_taken
    # Token not on battlefield → ceases to exist
    action_taken = _sba_token_not_on_battlefield(game) or action_taken
    # Equipment not attached to a creature → unattached
    action_taken = _sba_equipment_unattached(game) or action_taken
    # +1/+1 and -1/-1 counter annihilation
    action_taken = _sba_counter_annihilation(game) or action_taken
    return action_taken


def resolve_state_based_actions(game: GameState) -> bool:
    """Settle the game before a player would receive priority (rule 117.5,
    704.3): perform state-based actions until none apply, then put every
    triggered ability waiting since a player last received priority on the
    stack (:meth:`~engine.triggers.TriggerManager.put_pending_on_stack`), and
    repeat until neither happens. Once a pass makes a player lose, the game
    is over: settling stops there and nothing waiting goes on the stack
    (rule 104.2a).

    Returns ``True`` if any SBAs were performed during the entire process,
    ``False`` if the game state was already stable.
    """
    any_performed = False
    while not game.is_game_over:
        _cancel_losses_that_cannot_happen(game)
        sba_this_round = False
        while check_state_based_actions(game):
            sba_this_round = True
            any_performed = True
            if _someone_lost(game):
                break
        if _someone_lost(game):
            # A player who loses leaves the game at once, which ends it (rule
            # 104.2a, 104.4a): losses from one pass are simultaneous, and
            # nothing waiting is put on the stack afterwards.
            from engine.game import _check_game_over

            _check_game_over(game)
            break
        triggers_placed = game.trigger_manager.put_pending_on_stack(game)
        if not sba_this_round and not triggers_placed:
            break
    if game.is_game_over:
        game.trigger_manager.discard_pending()
    return any_performed


def _someone_lost(game: GameState) -> bool:
    return any(player.has_lost for player in game.players)
