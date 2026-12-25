"""Copiable characteristics exclude counters and continuous modifications."""

from copy import copy

from engine.card import POWER_TOUGHNESS_COUNTERS, Creature, GameObject, printed_class
from engine.continuous_effects import DURATION_PERMANENT
from engine.types import CardType

CHARACTERISTICS = ("name", "mana_cost", "rules_text", "card_types", "subtypes", "supertypes",
                   "keywords", "base_power", "base_toughness", "starting_loyalty", "colors",
                   "_original_card_types", "_original_keywords")

# What an object has been through, kept in fields that its class does not set.
OBJECT_STATE = ("was_cast", "cast_from_zone", "x_value", "chosen_targets", "colors_spent", "prepared", "prepared_copy",
                "is_card_copy", "whole_card", "adventure_face", "zone_departure_callbacks", "abilities_lost_at",
                "_controller_before_effects", "_subtypes_before_effects", "_colors_before_effects", "_game",
                "get_activated_abilities", "get_loyalty_abilities", "get_mana_abilities")
# What a permanent that stops being a copy keeps, whatever it is then.
PERMANENT_STATE = ("is_tapped", "is_token", "summoning_sick", "is_attacking", "is_blocking", "damage_marked",
                   "dealt_deathtouch_damage", "plus_one_counters", "minus_one_counters", "_base_plus_one_counters",
                   "_base_minus_one_counters", "attached_to", "owner", "controller", "object_id", "combat_damage_prevented")
KEPT_BY_A_COPY = ("owner", "controller", "attached_to")


def copiable_values(card):
    """The values a copy of *card* takes: those printed on it, or those it was
    made with if it is no printed card, whatever effects have made of them
    since (rule 707.2)."""
    new = _printed_object(card) if printed_class(card) is type(card) else None
    if new is not None:
        return {key: getattr(new, key) for key in CHARACTERISTICS if hasattr(new, key)}
    values = {key: copy(getattr(card, key)) for key in CHARACTERISTICS if hasattr(card, key)}
    values["card_types"] = set(card._original_card_types)
    values["keywords"] = card._original_keywords
    if "_subtypes_before_effects" in card.__dict__:
        values["subtypes"] = set(card.__dict__["_subtypes_before_effects"])
    if "_colors_before_effects" in card.__dict__:
        colors = card.__dict__["_colors_before_effects"]
        if colors is None:
            values.pop("colors", None)
        else:
            values["colors"] = set(colors)
    values.update({key: copy(value) for key, value in getattr(card, "_made_with", {}).items()})
    return values


def note_made_with(card):
    """Keep what an effect may write over on *card*, a permanent that is no
    printed card, as it was made."""
    card._made_with = {key: copy(getattr(card, key)) for key in ("name", "subtypes", "colors") if hasattr(card, key)}


def _printed_object(card):
    """A new object of *card*'s class, or None when the class needs arguments."""
    try:
        return type(card)()
    except TypeError:
        return None


def _unused_object(card):
    """A new object of *card*'s class or, when that needs arguments, of its
    nearest parent class that needs none."""
    for parent in type(card).__mro__:
        try:
            return parent()
        except TypeError:
            continue


def copied_object(original):
    """A new object with the copiable values of *original* and nothing it has
    been through since it was made (rule 707.2)."""
    result = copy(original)
    new = _unused_object(original)
    # A printed card's own class has its printed values; a token's has not.
    printed = printed_class(original) is type(original) is type(new)
    # What a creature has besides its characteristics is this object's own, also
    # on a permanent that an effect has made a creature.
    own = {*CHARACTERISTICS, *OBJECT_STATE, *PERMANENT_STATE, *Creature().__dict__} - set(KEPT_BY_A_COPY)
    result.__dict__ = {key: copy(value) if isinstance(value, (dict, list, set)) else value
                       for key, value in original.__dict__.items()
                       if not key.startswith(("_printed_", "_copy_")) and key not in own
                       and (not printed or key in KEPT_BY_A_COPY or key == "_grp_id")}
    result.__dict__.update(copiable_values(original))
    for key, value in new.__dict__.items():
        if key not in KEPT_BY_A_COPY and (printed or key not in CHARACTERISTICS):
            result.__dict__[key] = value
    result.object_id = GameObject._next_id
    GameObject._next_id += 1
    result._generic_counters = {}
    result._reset_characteristics()
    return result


def copy_card(card, player):
    result = copied_object(card)
    result.owner = result.controller = player
    result.is_card_copy = True
    result.is_token = False
    result.was_cast = False
    return result


def _end_copied_object(game, card):
    """Take back what *card* has as the object it is a copy of: its abilities,
    the effects of its static ones, its characteristics and its fields."""
    game.trigger_manager.unregister_own(card)
    game.replacement_manager.unregister(card)
    for effect in game.effect_manager.get_effects_by_source(card):
        if effect.duration == DURATION_PERMANENT and not effect.bound_to:
            game.effect_manager.remove(effect)
    kept = (*PERMANENT_STATE, *OBJECT_STATE)
    gained = [key for key in card.__dict__
              if key not in card._copy_original_fields and key not in kept and not key.startswith("_copy_")]
    for key in (*CHARACTERISTICS, *gained, "_printed_loyalty_method", "get_loyalty_abilities",
                "_printed_mana_method", "get_mana_abilities"):
        card.__dict__.pop(key, None)


def become_copy(game, card, target):
    # Undo layer effects first, so neither the values kept for end_copy nor the
    # ones the next recalculation starts from are an effect's.
    card._reset_characteristics()
    if not hasattr(card, "_copy_original_class"):
        card._copy_original_class = type(card)
        card._copy_original_values = copiable_values(card)
        card._copy_original_fields = frozenset(card.__dict__)
        card._copy_object_id = card.object_id
    values, copied_class, new = copiable_values(target), type(target), _printed_object(target)
    loyalty = card.counters.get("loyalty", 0)
    _end_copied_object(game, card)
    card.__class__ = copied_class
    card.__dict__.update(values)
    note_made_with(card)
    for source in (new, Creature() if CardType.CREATURE in card.card_types else None):
        for key, value in (source.__dict__ if source is not None else {}).items():
            if key not in card.__dict__:
                card.__dict__[key] = value
    if "loyalty" in card.__dict__:
        # It has the loyalty counters put on it, and none for what it copies (rule 707.2).
        card._generic_counters.pop("loyalty", None)
        card.loyalty = loyalty
    elif loyalty:
        card._generic_counters["loyalty"] = loyalty
    if CardType.CREATURE in card.card_types:
        for counter, attribute in POWER_TOUGHNESS_COUNTERS:
            amount = card._generic_counters.pop(counter, 0)
            setattr(card, attribute, getattr(card, attribute) + amount)
            setattr(card, "_base_" + attribute, getattr(card, attribute))
    card._reset_characteristics()
    card.register_triggers(game)
    card.register_replacement_effects(game)


def end_copy(card, game):
    if not hasattr(card, "_copy_original_class"):
        return
    if card.__dict__.get("_copy_object_id") != card.object_id:
        # A token copy of a permanent that was a copy copied what that
        # permanent copied (rule 707.3); the copy effect ending is not its own.
        for name in ("_copy_original_class", "_copy_original_values", "_copy_original_fields", "_copy_object_id"):
            card.__dict__.pop(name, None)
        return
    card._reset_characteristics()
    original, own_fields = card._copy_original_values, card._copy_original_fields
    loyalty = card.counters.get("loyalty", 0)
    _end_copied_object(game, card)
    card.__class__ = card._copy_original_class
    card.__dict__.update(original)
    if loyalty:
        card._generic_counters["loyalty"] = loyalty
    if CardType.CREATURE not in card.card_types:
        for counter, attribute in POWER_TOUGHNESS_COUNTERS:
            card.__dict__.pop("_base_" + attribute, None)
            if attribute in own_fields:
                continue
            amount = card.__dict__.pop(attribute, 0)
            if amount:
                card._generic_counters[counter] = amount
    for name in ("_copy_original_class", "_copy_original_values", "_copy_original_fields", "_copy_object_id"):
        card.__dict__.pop(name, None)
    card._reset_characteristics()


def refresh_copies(game):
    for player in game.players:
        player.legend_rule_suppressed = False
        for card in game.get_battlefield(player).get_all():
            end_copy(card, game)
