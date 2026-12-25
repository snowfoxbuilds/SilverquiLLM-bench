"""Rules cases that no Audited Test covers, against the fra-hard-v2 Test Oracle Workspace: copies, control changes, targets
that become illegal, permanents that leave together, and abilities that are granted, delayed or lost. Each docstring cites the
Comprehensive Rules. Run by ``tests/test_fra_hard_v2_oracle_rules.py``.
"""

import pytest
from engine import game as rules
from engine.casting import CastMode, available_mana, cast_spell, could_pay
from engine.copying import become_copy, end_copy
from engine.stack import resolve_top_of_stack
from engine.turn import cleanup_mechanical
from engine.types import CardType, Color, Keyword, ManaCost, Phase, Zone
from engine.zones import move_to_zone
from rules_world import World, cls

# ---- what a copy takes, a delayed ability's source, deathtouch and a copy's owner

@pytest.mark.parametrize("made", ["card", "token", "copied token"])
def test_a_copy_of_an_enchanted_creature_takes_nothing_from_the_aura(made):
    """707.2: neither the name nor the types nor the colours of Witness Protection are copiable."""
    from cards.fdn.tokens import make_creature_token
    from engine.protection import get_colors
    w = World(["Hall of Echoes", "Hall of Echoes", "Vampire Gourmand"])
    hall, second, creature = w.all[:3]
    if made != "card":
        (creature,) = rules.create_token(w.g, w.me, make_creature_token("Raccoon Token", {"Raccoon"}, [Color.BLACK], 3, 3))
    if made == "copied token":
        become_copy(w.g, second, creature)
        creature = second
    expected = (creature.name, set(creature.subtypes), get_colors(creature), creature.power)
    w.enchant("Witness Protection", creature)
    assert creature.name == "Legitimate Businessperson"
    become_copy(w.g, hall, creature)
    (token,) = rules.create_token(w.g, w.me, factory=lambda: rules.mint_token_copy(creature))
    w.g.effect_manager.apply_all(w.g)
    for copied in (hall, token):
        assert (copied.name, copied.subtypes, get_colors(copied), copied.power) == expected
    end_copy(hall, w.g)
    assert (hall.name, hall.card_types, "_made_with" in hall.__dict__) == ("Hall of Echoes", {CardType.LAND}, False)


def test_a_delayed_ability_of_a_familiar_outlasts_a_second_death_and_is_its_own():
    """603.7d: its source is the Familiar, whose leaving again does not end it, and its controller stays the same."""
    w = World(["Nine-Lives Familiar"])
    cat = w.all[0]
    rules.add_counter(w.g, cat, "revival", 3)
    rules.destroy(w.g, cat)
    w.resolve()
    from engine.events import EndStepTriggeredEvent
    move_to_zone(w.g, cat, Zone.GRAVEYARD, Zone.BATTLEFIELD)
    move_to_zone(w.g, cat, Zone.BATTLEFIELD, Zone.GRAVEYARD)
    w.settle()
    w.g.trigger_manager.fire_event(w.g, EndStepTriggeredEvent())
    w.settle()
    assert [(o.source is cat, o.controller is w.me) for o in w.g.stack.objects()] == [(True, True)]
    w.resolve()
    assert w.where(cat) == [(0, Zone.GRAVEYARD)]


def _due(pact, w, turns):
    from engine.events import BeginningOfUpkeepTriggeredEvent
    w.g.active_player_index = turns
    w.g.trigger_manager.fire_event(w.g, BeginningOfUpkeepTriggeredEvent())
    w.settle()
    return w.g.stack.objects()


def test_a_stolen_pact_comes_due_for_who_cast_it():
    """The Pact is in its owner's graveyard under its owner then, and the ability is its caster's (603.7d)."""
    w = World([], ["Slaughter Pact"])
    pact = w.all[0]
    w.g.get_battlefield(w.you).remove(pact)
    w.you.zones[Zone.GRAVEYARD].add(pact)
    victim = cls("Savannah Lions")(owner=w.you, controller=w.you)
    w.g.get_battlefield(w.you).add(victim)
    pact.controller, pact.chosen_targets = w.me, [victim]
    pact.on_resolve(w.g)
    pact.controller = w.you
    assert _due(pact, w, 1) == []
    (due,) = _due(pact, w, 0)
    assert due.source is pact and due.controller is w.me and not due.is_spell


def test_deathtouch_damage_that_a_check_has_seen_kills_nobody_later_and_new_damage_does():
    w = World(["Vampire Nighthawk"], ["Serra Angel"])
    hawk, angel = w.all[:2]
    angel._original_keywords = angel.keywords = angel.keywords | Keyword.INDESTRUCTIBLE
    rules.deal_damage(w.g, hawk, angel, 1)
    w.settle()
    angel._original_keywords = angel.keywords = Keyword.FLYING
    w.settle()
    assert (w.where(angel), angel.damage_marked) == ([(1, Zone.BATTLEFIELD)], 1)
    rules.deal_damage(w.g, hawk, angel, 1)
    w.settle()
    assert w.where(angel) == [(1, Zone.GRAVEYARD)]


def test_an_adventure_that_leaves_the_stack_in_another_way_is_the_whole_card_and_can_be_cast_again():
    """715.4: whatever takes Gleam of Death off the stack, Glamdring is what other zones hold."""
    from cards.hob.hob_174.card_impl import GleamOfDeath
    from engine.faces import faces_of
    w = World([], [], ["Glamdring, Foe-hammer"], ["Time Stop"])
    glamdring, stop = w.all[:2]
    gleam = faces_of(glamdring)[1]
    w.mana(w.me, BLUE=1, COLORLESS=3)
    cast_spell(w.g, w.me, gleam)
    assert isinstance(w.me.zones[Zone.STACK].get_all()[0], GleamOfDeath)
    w.mana(w.you, BLUE=2, COLORLESS=4)
    cast_spell(w.g, w.you, stop)
    w.resolve()
    assert w.where(glamdring) == [(0, Zone.EXILE)] and glamdring.name == "Glamdring, Foe-hammer"
    move_to_zone(w.g, glamdring, Zone.EXILE, Zone.HAND)
    w.g.phase, w.g.step = Phase.PRECOMBAT_MAIN, None
    w.g.active_player_index = 0
    fresh = faces_of(glamdring)[1]
    assert fresh.whole_card is glamdring and w.where(glamdring) == [(0, Zone.HAND)]


# ---- simultaneous deaths, mana estimates, lost targets and returned sources

@pytest.mark.parametrize("first", ["the Bloodwitch", "the other"])
def test_a_stolen_bloodwitch_sees_what_dies_with_her(first):
    """603.10a: she looks back to when her controller still controlled her, whichever is moved first."""
    names = ["Savannah Lions", "Savannah Lions"]
    w = World(names, ["Vengeful Bloodwitch"]) if first == "the other" else World([], ["Vengeful Bloodwitch"])
    witch = w["Vengeful Bloodwitch"]
    w.enchant("Confiscate", witch)
    assert witch.controller is w.me
    if first == "the Bloodwitch":
        for _ in names:
            lions = cls("Savannah Lions")(owner=w.me, controller=w.me)
            w.g.get_battlefield(w.me).add(lions)
    mine = [c for c in w.g.get_battlefield(w.me).get_all() if c.name == "Savannah Lions"][0]
    theirs = cls("Savannah Lions")(owner=w.you, controller=w.you)
    w.g.get_battlefield(w.you).add(theirs)
    for creature in (witch, mine, theirs):
        creature.damage_marked = 9
    w.resolve()
    assert (w.me.life, w.you.life) == (22, 18)


def _tender_world():
    w = World(["Bloom Tender", "Vampire Gourmand", "Fanatical Firebrand"])
    for creature in w.all[:3]:
        creature.summoning_sick = False
    return w


def test_a_mana_ability_that_adds_several_colors_counts_in_full_for_a_cost():
    """601.2g: Bloom Tender beside a black and a red permanent makes three mana, so {2}{B} can be paid."""
    w = _tender_world()
    assert could_pay(w.g, w.me, ManaCost.parse("{2}{B}"))
    assert not could_pay(w.g, w.me, ManaCost.parse("{3}{B}"))
    w.all[0].is_tapped = True
    assert not could_pay(w.g, w.me, ManaCost.parse("{2}{B}"))


def test_the_pact_can_be_paid_with_a_bloom_tender():
    w = _tender_world()
    pact = cls("Slaughter Pact")(owner=w.me, controller=w.me)
    w.me.zones[Zone.GRAVEYARD].add(pact)
    victim = cls("Savannah Lions")(owner=w.you, controller=w.you)
    w.g.get_battlefield(w.you).add(victim)
    pact.chosen_targets = [victim]
    pact.on_resolve(w.g)
    _due(pact, w, 0)
    w.says = {"Pay {2}{B}": lambda q: [q.options[0]] if "true" in str(q.options[0]).lower() or "yes" in str(q.options[0]).lower() else [q.options[1]],
              "Activate a mana ability": lambda q: [q.options[0]]}
    w.resolve()
    assert w.all[0].is_tapped and not w.me.has_lost


@pytest.mark.parametrize("copied", [False, True])
def test_an_aura_whose_only_target_became_illegal_does_not_enter(copied):
    """608.2b, 303.4a: it doesn't resolve, so nothing sees it enter."""
    from engine.events import EntersBattlefieldTriggeredEvent
    from engine.stack import copy_spell
    from engine.triggers import TriggerRegistration
    w = World([], ["Savannah Lions"], ["Imprisoned in the Moon"])
    lions, moon = w.all[:2]
    w.mana(w.me, BLUE=3, COLORLESS=3)
    w.says = {"": w.pick(lions)}
    cast_spell(w.g, w.me, moon)
    if copied:
        w.g.stack.push(copy_spell(w.g, w.g.stack.objects()[-1], w.me))
    entered = []
    w.g.trigger_manager.register(TriggerRegistration(
        event_type=EntersBattlefieldTriggeredEvent, condition=lambda _g, e: entered.append(e.permanent.name),
        effect=lambda *_a: None, source=object(), controller=w.you, printed=None))
    lions._original_keywords = lions.keywords = lions.keywords | Keyword.HEXPROOF
    w.resolve()
    assert (entered, w.where(moon)) == ([], [(0, Zone.GRAVEYARD)])


@pytest.mark.parametrize("returned", ["no", "yes", "twice"])
def test_an_ability_deals_damage_as_the_object_that_was_sacrificed_for_it(returned):
    """608.2h: the Firebrand that returned meanwhile is another object."""
    from engine.abilities import activate_ability
    w = World(["Fanatical Firebrand"])
    brand = w.all[0]
    brand.summoning_sick = False
    brand._original_keywords = brand.keywords = brand.keywords | Keyword.LIFELINK
    w.says = {"any target": lambda q: [q.options[-1]]}  # the opponent
    from engine.abilities import ActivatedAbilityInstance
    (ability,) = brand.get_activated_abilities()
    fields = {f: getattr(ability, f) for f in ActivatedAbilityInstance.__dataclass_fields__ if hasattr(ability, f)}
    activate_ability(w.g, w.me, ActivatedAbilityInstance(**{**fields, "source": brand, "controller": w.me}))
    assert w.where(brand) == [(0, Zone.GRAVEYARD)]
    if returned != "no":
        move_to_zone(w.g, brand, Zone.GRAVEYARD, Zone.BATTLEFIELD)
        brand._original_keywords = brand.keywords = Keyword.HASTE
    if returned == "twice":
        move_to_zone(w.g, brand, Zone.BATTLEFIELD, Zone.GRAVEYARD)
    w.resolve()
    assert (w.me.life, w.you.life) == (21, 19)


def test_a_token_copy_of_a_class_that_needs_arguments_starts_fresh():
    from engine.card import Creature

    class Named(Creature):
        def __init__(self, name, **kwargs):
            super().__init__(name=name, base_power=2, base_toughness=2, **kwargs)

    w = World()
    original = Named("Fellow", owner=w.me, controller=w.me)
    w.g.get_battlefield(w.me).add(original)
    rules.add_counter(w.g, original, "+1/+1")
    original.damage_marked, original.is_tapped = 1, True
    (token,) = rules.create_token(w.g, w.me, factory=lambda: rules.mint_token_copy(original))
    assert (token.power, token.toughness, dict(token.counters), token.damage_marked, token.is_tapped) == (2, 2, {}, 0, False)
    assert (original.power, original.damage_marked, original.is_tapped, token.name) == (3, 1, True, "Fellow")


# ---- fresh copies, lost abilities, requirements and control

def _animated_sarkhan(w):
    sarkhan = w["Sarkhan the Masterless"]
    (animate,) = [a for a in sarkhan.get_loyalty_abilities() if a.loyalty_cost == 1]
    animate.effect(w.g, w.me)
    w.g.effect_manager.apply_all(w.g)
    assert CardType.CREATURE in sarkhan.card_types
    return sarkhan


@pytest.mark.parametrize("way", ["token", "card", "token of a token"])
def test_a_copy_of_an_animated_planeswalker_has_nothing_of_its_counters_and_damage(way):
    from engine.copying import copy_card
    w = World(["Sarkhan the Masterless"])
    sarkhan = _animated_sarkhan(w)
    rules.add_counter(w.g, sarkhan, "+1/+1", 2)
    sarkhan.damage_marked, sarkhan.is_tapped = 1, True
    before = dict(sarkhan.counters)
    copied = copy_card(sarkhan, w.me) if way == "card" else rules.mint_token_copy(sarkhan)
    if way == "token of a token":
        copied = rules.mint_token_copy(copied)
    (copied,) = rules.create_token(w.g, w.me, copied)
    assert CardType.CREATURE not in copied.card_types and {k: v for k, v in copied.counters.items() if k != "loyalty"} == {}
    assert not getattr(copied, "damage_marked", 0) and not getattr(copied, "is_tapped", False)
    (animate,) = [a for a in copied.get_loyalty_abilities() if a.loyalty_cost == 1]
    animate.effect(w.g, w.me)
    w.g.effect_manager.apply_all(w.g)
    assert (copied.power, copied.toughness, copied.damage_marked) == (4, 4, 0)
    assert dict(sarkhan.counters) == before and sarkhan.damage_marked == 1 and sarkhan.is_tapped


@pytest.mark.parametrize("aura", ["Imprisoned in the Moon", "Witness Protection"])
@pytest.mark.parametrize("how", ["alone", "with the Aura", "after the Aura"])
def test_a_creature_that_lost_its_abilities_has_no_dies_trigger(aura, how):
    """113.10b, 603.10a: what it last was on the battlefield decides."""
    from engine.zones import leaving_together
    w = World(["Vengeful Bloodwitch"])
    witch = w.all[0]
    held = w.enchant(aura, witch)
    if how == "with the Aura":
        with leaving_together(w.g, [held, witch]):
            move_to_zone(w.g, held, Zone.BATTLEFIELD, Zone.GRAVEYARD)
            move_to_zone(w.g, witch, Zone.BATTLEFIELD, Zone.GRAVEYARD)
    else:
        if how == "after the Aura":
            rules.destroy(w.g, held)
            w.settle()
        rules.sacrifice(w.g, w.me, witch)
    w.resolve()
    assert (w.me.life, w.you.life) == ((21, 19) if how == "after the Aura" else (20, 20))


def test_an_imprisoned_creature_does_not_see_another_die_and_a_plain_one_does():
    w = World(["Vengeful Bloodwitch", "Vengeful Bloodwitch", "Savannah Lions"])
    w.enchant("Imprisoned in the Moon", w.all[0])
    rules.destroy(w.g, w.all[2])
    w.resolve()
    assert (w.me.life, w.you.life) == (21, 19)


def test_a_delayed_ability_survives_the_loss_of_abilities():
    """What an earlier ability set up is no ability of the Familiar's any more (603.7a)."""
    from engine.events import EndStepTriggeredEvent
    w = World(["Nine-Lives Familiar"])
    cat = w.all[0]
    rules.add_counter(w.g, cat, "revival", 3)
    rules.destroy(w.g, cat)
    w.resolve()
    cat.abilities_lost_at = w.g.effect_manager.new_timestamp()
    w.g.trigger_manager.fire_event(w.g, EndStepTriggeredEvent())
    w.resolve()
    assert w.where(cat) == [(0, Zone.BATTLEFIELD)]


@pytest.mark.parametrize("change", ["type", "hexproof", "nothing"])
@pytest.mark.parametrize("copied", [False, True])
def test_an_aura_needs_its_target_to_be_what_it_asks_for(change, copied):
    """608.2b, 608.3b"""
    from engine.events import EntersBattlefieldTriggeredEvent
    from engine.stack import copy_spell
    from engine.triggers import TriggerRegistration
    w = World([], ["Savannah Lions"], ["Witness Protection"])
    lions, aura = w.all[:2]
    w.mana(w.me, BLUE=3)
    w.says = {"": w.pick(lions)}
    cast_spell(w.g, w.me, aura)
    if copied:
        w.g.stack.push(copy_spell(w.g, w.g.stack.objects()[-1], w.me))
    entered = []
    w.g.trigger_manager.register(TriggerRegistration(
        event_type=EntersBattlefieldTriggeredEvent, condition=lambda _g, e: entered.append(e.permanent.name),
        effect=lambda *_a: None, source=object(), controller=w.you, printed=None))
    if change == "type":
        lions._original_card_types = lions.card_types = {CardType.LAND}
    if change == "hexproof":
        lions._original_keywords = lions.keywords = Keyword.HEXPROOF
    w.resolve()
    assert entered == ([aura.name] * (1 + copied) if change == "nothing" else [])
    assert w.where(aura) == [(0, Zone.BATTLEFIELD if change == "nothing" else Zone.GRAVEYARD)]


@pytest.mark.parametrize("source", ["Bloom Tender", "Elvish Archdruid"])
@pytest.mark.parametrize("thief", ["me", "you"])
def test_stolen_permanents_count_for_who_controls_them(source, thief):
    """The estimate and the mana made agree, whoever stole what."""
    w = World([source], ["Llanowar Elves"]) if thief == "me" else World([source, "Llanowar Elves"], [])
    maker, elf = w.all[:2]
    alone = available_mana(w.g, w.me)
    w.enchant("Confiscate", elf, w.me if thief == "me" else w.you)
    for creature in (maker, elf):
        creature.summoning_sick = False
    (ability,) = maker.get_mana_abilities()
    ability.mana_produced(w.g)
    made = w.me.mana_pool.total()
    # Confiscate itself is blue, which Bloom Tender counts for its controller.
    assert made == ability.most(w.g) == {("Bloom Tender", "me"): 2, ("Bloom Tender", "you"): 1,
                                         ("Elvish Archdruid", "me"): 2, ("Elvish Archdruid", "you"): 1}[source, thief]
    assert alone >= 1


def test_authority_taps_what_enters_and_not_what_changes_control():
    w = World(["Authority of the Consuls"], ["Savannah Lions"])
    lions = w.all[1]
    w.enchant("Confiscate", lions)
    w.g.effect_manager.apply_all(w.g)
    assert not lions.is_tapped
    for player in (w.me, w.you):
        fresh = cls("Savannah Lions")(owner=player, controller=player)
        player.zones[Zone.HAND].add(fresh)
        move_to_zone(w.g, fresh, Zone.HAND, Zone.BATTLEFIELD)
        assert fresh.is_tapped is (player is w.you)


def test_claws_out_raises_a_stolen_creature_and_not_a_later_one():
    w = World([], ["Savannah Lions", "Savannah Lions"])
    stolen, theirs = w.all[:2]
    w.enchant("Confiscate", stolen)
    claws = cls("Claws Out")(owner=w.me, controller=w.me)
    claws.on_resolve(w.g)
    late = cls("Savannah Lions")(owner=w.me, controller=w.me)
    w.me.zones[Zone.HAND].add(late)
    move_to_zone(w.g, late, Zone.HAND, Zone.BATTLEFIELD)
    w.g.effect_manager.apply_all(w.g)
    assert [c.power - c.base_power for c in (stolen, theirs, late)] == [2, 0, 0]


# ---- the same rules with theft, a type change in response, a copy, or two at once

def _fire(w, event):
    w.g.trigger_manager.fire_event(w.g, event)
    w.settle()
    return w.g.stack.objects()


def test_a_stolen_land_makes_its_granted_mana_for_the_thief():
    from cards.fra.fra_1.card_impl import EmrakulTheExigentDoomAbility5
    from engine.mana_grants import grant_double_colorless
    w = World([], ["Plains", "Emrakul, the Exigent Doom"])
    land, emrakul = w.all[:2]
    move_to_zone(w.g, emrakul, Zone.BATTLEFIELD, Zone.EXILE)
    grant_double_colorless(w.g, land, emrakul, w.g.refs.zone_epoch(emrakul), EmrakulTheExigentDoomAbility5)
    assert (available_mana(w.g, w.me), available_mana(w.g, w.you)) == (0, 2)
    w.enchant("Confiscate", land)
    assert (available_mana(w.g, w.me), available_mana(w.g, w.you)) == (2, 0)


def test_two_pairs_of_legends_one_of_them_with_a_stolen_one_that_is_dying():
    w = World(["Bilbo, Thief in the Night"], ["Bilbo, Thief in the Night", "Bilbo, Thief in the Night"])
    mine, stolen, theirs = w.all[:3]
    stolen.damage_marked = 9
    w.says["legend rule"] = lambda q: [o for o in q.options if w.g.refs.object_for(o) in (mine, theirs)][:1]
    w.enchant("Confiscate", stolen)
    w.settle()
    assert [w.where(b) for b in (mine, stolen, theirs)] == [[(0, Zone.BATTLEFIELD)], [(1, Zone.GRAVEYARD)], [(1, Zone.BATTLEFIELD)]]


@pytest.mark.parametrize("reason, lost", [("library", False), ("life", True)])
def test_a_stolen_dying_herald_protects_the_thief_for_one_check(reason, lost):
    """Life of 0 is still there in the next check, the draw is not (704.3, 704.5a, 704.5b)."""
    w = World([], ["Herald of Eternal Dawn"])
    herald = w.all[0]
    w.enchant("Confiscate", herald)
    if reason == "life":
        w.me.life = 0
    else:
        w.me.drawn_from_empty_library = True
    herald.damage_marked = 99
    w.settle()
    assert (w.where(herald), w.me.has_lost, w.you.has_lost) == ([(1, Zone.GRAVEYARD)], lost, False)


def test_a_stolen_creature_that_became_an_artifact_dies_for_the_thief():
    w = World([], ["Vengeful Bloodwitch"])
    witch = w.all[0]
    w.enchant("Confiscate", witch)
    witch.card_types = witch._original_card_types = {CardType.ARTIFACT}
    rules.destroy(w.g, witch)
    w.resolve()
    assert (w.me.life, w.you.life, w.where(witch)) == (21, 19, [(1, Zone.GRAVEYARD)])


def test_a_stolen_bilbo_casts_the_thiefs_card_for_its_mana_cost():
    w = World(["Savannah Lions"], ["Bilbo, Thief in the Night"], (), (), ["Self-Reflection"])
    lions, bilbo, spell = w.all[:3]
    w.enchant("Confiscate", bilbo)
    w.mana(w.me, BLUE=2, COLORLESS=3)
    w.says["Cast a spell from your graveyard"] = w.pick(spell)
    w.says["target"] = w.pick(lions)
    w.fight({bilbo: w.you})
    w.settle()
    resolve_top_of_stack(w.g)
    assert [(o.source, o.controller) for o in w.g.stack.objects()] == [(spell, w.me)] and w.me.mana_pool.total() == 0
    w.resolve()
    assert w.where(spell) == [(0, Zone.EXILE)]


def test_a_creature_that_was_a_land_in_the_check_is_not_destroyed_later():
    w = World(["Vampire Nighthawk"], ["Serra Angel"])
    hawk, angel = w.all[:2]
    rules.deal_damage(w.g, hawk, angel, 1)
    angel.card_types = angel._original_card_types = {CardType.LAND}
    w.settle()
    angel.card_types = angel._original_card_types = {CardType.CREATURE}
    w.settle()
    assert w.where(angel) == [(1, Zone.BATTLEFIELD)]


def test_a_copy_of_an_opponents_creature_spell_is_a_token_of_the_copys_controller():
    from engine.stack import copy_spell
    w = World([], [], [], ["Savannah Lions"], start=(Phase.PRECOMBAT_MAIN, 1))
    lions = w.all[0]
    w.mana(w.you, WHITE=1)
    cast_spell(w.g, w.you, lions)
    w.g.stack.push(copy_spell(w.g, w.g.stack.objects()[0], w.me))
    w.resolve()
    (token,) = w.g.controlled_permanents(w.me)
    assert (token.owner, token.is_token, token.name) == (w.me, True, "Savannah Lions")
    assert (lions.owner, lions.controller, lions.is_token) == (w.you, w.you, False)
    aura = w.enchant("Confiscate", token, w.you)
    assert token in w.g.controlled_permanents(w.you)
    rules.destroy(w.g, aura)
    w.settle()
    assert w.g.controlled_permanents(w.me) == [token]


def test_a_pact_and_its_copy_come_due_apart_and_each_has_its_own_source():
    from engine.events import BeginningOfUpkeepTriggeredEvent
    from engine.stack import copy_spell
    w = World([], ["Savannah Lions", "Savannah Lions"], ["Slaughter Pact"])
    first, second, pact = w.all[:3]
    w.says["target"] = w.pick(first)
    cast_spell(w.g, w.me, pact)
    copied = copy_spell(w.g, w.g.stack.objects()[0], w.me, [second])
    w.g.stack.push(copied)
    w.resolve()
    assert w.where(first) == w.where(second) == [(1, Zone.GRAVEYARD)]
    move_to_zone(w.g, pact, Zone.GRAVEYARD, Zone.EXILE)
    due = _fire(w, BeginningOfUpkeepTriggeredEvent())
    assert {id(o.source) for o in due} == {id(pact), id(copied.source)} and {o.controller for o in due} == {w.me}
    w.mana(w.me, BLACK=2, COLORLESS=4)
    w.says["Pay {2}{B}"] = lambda q: [o for o in q.options if "yes" in str(o).lower() or "true" in str(o).lower()][:1]
    w.resolve()
    assert (w.me.mana_pool.total(), w.me.has_lost, _fire(w, BeginningOfUpkeepTriggeredEvent())) == (0, False, [])


def test_a_hall_that_copies_an_imprisoned_creature_is_that_creature():
    w = World(["Hall of Echoes", "Vengeful Bloodwitch", "Savannah Lions"])
    hall, witch, lions = w.all[:3]
    w.enchant("Imprisoned in the Moon", witch)
    become_copy(w.g, hall, witch)
    w.g.effect_manager.apply_all(w.g)
    assert (CardType.CREATURE in hall.card_types, hall.name, hall.subtypes) == (True, "Vengeful Bloodwitch", cls("Vengeful Bloodwitch")().subtypes)
    rules.destroy(w.g, lions)
    w.resolve()
    assert (w.me.life, w.you.life) == (21, 19)


def test_a_copy_of_an_adventure_is_nowhere_after_time_stop():
    from engine.faces import faces_of
    from engine.stack import copy_spell
    w = World([], [], ["Glamdring, Foe-hammer"], ["Time Stop"])
    glamdring, stop = w.all[:2]
    w.mana(w.me, BLUE=1, COLORLESS=3)
    cast_spell(w.g, w.me, faces_of(glamdring)[1])
    w.g.stack.push(copy_spell(w.g, w.g.stack.objects()[0], w.me))
    w.mana(w.you, BLUE=2, COLORLESS=4)
    cast_spell(w.g, w.you, stop)
    w.resolve()
    held = [(z, c.name) for p in w.g.players for z in (Zone.STACK, Zone.EXILE, Zone.GRAVEYARD) for c in p.zones[z].get_all()]
    assert (Zone.EXILE, "Glamdring, Foe-hammer") in held and [name for _, name in held if name not in (glamdring.name, stop.name)] == []
    assert len([name for _, name in held if name == glamdring.name]) == 1


def test_two_bloodwitches_that_changed_places_die_with_a_creature():
    w = World(["Vengeful Bloodwitch", "Savannah Lions"], ["Vengeful Bloodwitch"])
    mine, lions, theirs = w.all[:3]
    w.enchant("Confiscate", theirs)
    w.enchant("Confiscate", mine, w.you)
    for creature in (mine, lions, theirs):
        creature.damage_marked = 9
    w.settle()
    assert sorted(w.g.players.index(o.controller) for o in w.g.stack.objects()) == [0, 0, 1]
    w.resolve()
    assert (w.me.life, w.you.life) == (21, 19)


def test_two_tenders_add_up_and_a_sick_one_counts_nothing():
    w = World(["Bloom Tender", "Bloom Tender", "Vampire Gourmand", "Fanatical Firebrand"])
    for creature in w.all[:4]:
        creature.summoning_sick = False
    assert could_pay(w.g, w.me, ManaCost.parse("{4}{B}{B}")) and not could_pay(w.g, w.me, ManaCost.parse("{5}{B}{B}"))
    w.all[0].summoning_sick = True
    assert available_mana(w.g, w.me) == 3


def test_a_spell_whose_target_was_stolen_in_response_does_nothing_and_its_copy_for_the_thief_does():
    """"You" is who controls the spell or copy (608.2b, 707.10)."""
    from engine.stack import copy_spell
    w = World(["Savannah Lions"], [], ["Snakeskin Veil"])
    lions, veil = w.all[:2]
    w.mana(w.me, GREEN=1)
    w.says["target"] = w.pick(lions)
    cast_spell(w.g, w.me, veil)
    original = w.g.stack.objects()[0]
    w.enchant("Confiscate", lions, w.you)
    w.resolve()
    assert (dict(lions.counters), w.where(veil)) == ({}, [(0, Zone.GRAVEYARD)])
    w.g.stack.push(copy_spell(w.g, original, w.you))
    w.resolve()
    assert dict(lions.counters) == {"+1/+1": 1}


def test_a_hall_that_was_sacrificed_as_a_red_creature_deals_red_damage():
    from engine.abilities import ActivatedAbilityInstance, activate_ability
    w = World(["Hall of Echoes", "Fanatical Firebrand"], ["Savannah Lions"])
    hall, brand, lions = w.all[:3]
    become_copy(w.g, hall, brand)
    hall.summoning_sick = False
    w.says["any target"] = w.pick(lions)
    (ability,) = hall.get_activated_abilities()
    fields = {f: getattr(ability, f) for f in ActivatedAbilityInstance.__dataclass_fields__ if hasattr(ability, f)}
    activate_ability(w.g, w.me, ActivatedAbilityInstance(**{**fields, "source": hall, "controller": w.me}))
    assert w.where(hall) == [(0, Zone.GRAVEYARD)] and hall.name == "Hall of Echoes"
    seen = []
    from engine.events import DealsDamageTriggeredEvent
    from engine.protection import get_colors
    from engine.triggers import TriggerRegistration
    w.g.trigger_manager.register(TriggerRegistration(
        event_type=DealsDamageTriggeredEvent, condition=lambda _g, e: seen.append((e.source.name, get_colors(e.source))),
        effect=lambda *_a: None, source=lions, controller=w.you, printed=None))
    w.resolve()
    assert seen == [("Fanatical Firebrand", {Color.RED})]


def test_a_copy_of_an_animated_land_is_an_untapped_land():
    w = World(["Soulstone Sanctuary"])
    land = w.all[0]
    (animate,) = land.get_activated_abilities()
    animate.effect(w.g)
    w.g.effect_manager.apply_all(w.g)
    assert CardType.CREATURE in land.card_types
    rules.add_counter(w.g, land, "+1/+1")
    land.damage_marked, land.is_tapped = 1, True
    (token,) = rules.create_token(w.g, w.me, rules.mint_token_copy(land))
    assert (token.card_types, token.is_tapped, dict(token.counters), getattr(token, "damage_marked", 0)) == ({CardType.LAND}, False, {}, 0)
    assert not getattr(token, "all_creature_types", False)


def test_the_equipment_is_exiled_though_its_creature_gained_hexproof():
    """One target of two is legal, and it is judged by the creature that was chosen (608.2b)."""
    w = World(["Savannah Lions"], ["Savannah Lions"], ["Fiery Annihilation"])
    mine, lions, spell = w.all[:3]
    gear = w.enchant("Adventuring Gear", lions, w.you)
    w.mana(w.me, RED=1, COLORLESS=2)
    w.says["target"] = lambda q: [o for want in (lions, gear) for o in q.options if w.g.refs.object_for(o) is want][:1] or None
    w.says["quipment"] = w.pick(gear)
    cast_spell(w.g, w.me, spell)
    assert w.g.stack.objects()[0].targets == [lions, gear]
    lions._original_keywords = lions.keywords = Keyword.HEXPROOF
    w.resolve()
    assert (w.where(lions), w.where(gear), w.where(spell)) == ([(1, Zone.BATTLEFIELD)], [(1, Zone.EXILE)], [(0, Zone.GRAVEYARD)])


def test_a_wipe_destroys_every_creature_once_whoever_controls_it():
    w = World(["Savannah Lions", "Serra Angel"], ["Savannah Lions", "Serra Angel"])
    everyone = w.all[:4]
    first = w.enchant("Confiscate", everyone[2])
    second = w.enchant("Confiscate", everyone[1], w.you)
    listed = [c for p in w.g.players for c in w.g.get_battlefield(p).get_all()]
    assert len(listed) == len({id(c) for c in listed}) == 6
    cls("Day of Judgment")(owner=w.me, controller=w.me).on_resolve(w.g)
    w.settle()
    assert [w.where(c) for c in everyone] == [[(0, Zone.GRAVEYARD)]] * 2 + [[(1, Zone.GRAVEYARD)]] * 2
    assert w.where(first) == [(0, Zone.GRAVEYARD)] and w.where(second) == [(1, Zone.GRAVEYARD)]


def test_a_stolen_lord_raises_the_thiefs_creatures_and_no_longer_its_owners():
    w = World(["Llanowar Elves"], ["Elvish Archdruid", "Llanowar Elves"])
    mine, lord, theirs = w.all[:3]
    w.enchant("Confiscate", lord)
    assert (mine.power, theirs.power) == (2, 1)


def test_the_bonus_of_claws_out_is_gone_for_a_creature_that_left_and_affinity_counts_a_stolen_cat():
    w = World(["Savannah Lions"], ["Savannah Lions"])
    mine, stolen = w.all[:2]
    w.enchant("Confiscate", stolen)
    claws = cls("Claws Out")(owner=w.me, controller=w.me)
    assert claws.cost_reduction(w.g) == 2
    claws.on_resolve(w.g)
    move_to_zone(w.g, mine, Zone.BATTLEFIELD, Zone.HAND)
    move_to_zone(w.g, mine, Zone.HAND, Zone.BATTLEFIELD)
    w.g.effect_manager.apply_all(w.g)
    assert (mine.power - mine.base_power, stolen.power - stolen.base_power) == (0, 2)


def test_a_token_copy_of_an_attacking_creature_neither_attacks_nor_is_ready():
    w = World(["Savannah Lions"])
    lions = w.all[0]
    lions.summoning_sick = False
    w.fight({lions: w.you})
    lions.is_tapped = lions.is_attacking = True
    (token,) = rules.create_token(w.g, w.me, rules.mint_token_copy(lions))
    assert (token.is_tapped, token.is_attacking, token.summoning_sick) == (False, False, True)
    assert token not in w.g.combat_state.attackers and lions in w.g.combat_state.attackers


def test_a_hall_loses_the_ability_it_copied_until_both_auras_are_gone():
    w = World(["Hall of Echoes", "Vengeful Bloodwitch", "Savannah Lions", "Savannah Lions", "Savannah Lions"])
    hall, witch, *lions = w.all[:5]
    become_copy(w.g, hall, witch)
    move_to_zone(w.g, witch, Zone.BATTLEFIELD, Zone.EXILE)
    auras = [w.enchant("Witness Protection", hall), w.enchant("Imprisoned in the Moon", hall)]
    lives = []
    for victim, aura in zip(lions, [*auras, None]):
        rules.destroy(w.g, victim)
        w.resolve()
        lives.append(w.me.life)
        if aura is not None:
            rules.destroy(w.g, aura)
            w.g.effect_manager.apply_all(w.g)
    assert lives == [20, 20, 21]


def test_an_archdruid_raises_a_land_of_every_creature_type_from_its_three_three():
    w = World(["Elvish Archdruid", "Soulstone Sanctuary", "Llanowar Elves"])
    _, land, elf = w.all[:3]
    (animate,) = land.get_activated_abilities()
    animate.effect(w.g)
    rules.add_counter(w.g, elf, "+1/+1")
    w.g.effect_manager.apply_all(w.g)
    assert ((land.power, land.toughness), (elf.power, elf.toughness)) == ((4, 4), (3, 3))


# ---- granted and lost abilities, ways onto the battlefield, and who controls what


def _enter(w, player, name):
    """A new ``name`` of ``player`` on the battlefield."""
    card = cls(name)(owner=player, controller=player)
    player.zones[Zone.HAND].add(card)
    move_to_zone(w.g, card, Zone.HAND, Zone.BATTLEFIELD)
    return card


def _fake_death(w, creature, player=None):
    spell = cls("Fake Your Own Death")(owner=player or w.me, controller=player or w.me)
    spell.chosen_targets = [creature]
    spell.on_resolve(w.g)
    w.g.effect_manager.apply_all(w.g)


def _treasures(w):
    return [len([c for c in w.g.controlled_permanents(p) if "Treasure" in c.name]) for p in w.g.players]


@pytest.mark.parametrize("aura, order, returns", [
    ("Witness Protection", "lost, granted", True),  # a land under Imprisoned in the Moon is no legal target
    *((aura, order, order.endswith("gone"))
      for aura in ("Witness Protection", "Imprisoned in the Moon")
      for order in ("granted, lost", "granted, lost, Aura gone", "granted, lost, together")),
])
def test_a_granted_dies_ability_is_lost_unless_it_was_granted_later(aura, order, returns):
    """113.10b, 613.7, 603.10a"""
    from engine.zones import leaving_together
    w = World(["Savannah Lions"])
    lions = w.all[0]
    if order.startswith("lost"):
        held = w.enchant(aura, lions)
        _fake_death(w, lions)
    else:
        _fake_death(w, lions)
        held = w.enchant(aura, lions)
    if order.endswith("Aura gone"):
        rules.destroy(w.g, held)
        w.settle()
    if order.endswith("together"):
        with leaving_together(w.g, [held, lions]):
            for card in (held, lions):
                move_to_zone(w.g, card, Zone.BATTLEFIELD, Zone.GRAVEYARD)
    else:
        rules.sacrifice(w.g, w.me, lions)
    w.resolve()
    assert (w.where(lions), _treasures(w)) == ([(0, Zone.BATTLEFIELD if returns else Zone.GRAVEYARD)], [int(returns), 0])
    assert not returns or lions.is_tapped


def test_a_loss_between_two_grants_takes_the_first_only():
    w = World(["Savannah Lions"])
    lions = w.all[0]
    _fake_death(w, lions)
    w.enchant("Witness Protection", lions)
    _fake_death(w, lions)
    rules.destroy(w.g, lions)
    w.resolve()
    assert (w.where(lions), _treasures(w)) == ([(0, Zone.BATTLEFIELD)], [1, 0])


@pytest.mark.parametrize("ends", ["cleanup", "left and returned"])
def test_a_granted_dies_ability_ends(ends):
    """514.2, 400.7"""
    w = World(["Savannah Lions"])
    lions = w.all[0]
    _fake_death(w, lions)
    if ends == "cleanup":
        cleanup_mechanical(w.g)
    else:
        move_to_zone(w.g, lions, Zone.BATTLEFIELD, Zone.HAND)
        move_to_zone(w.g, lions, Zone.HAND, Zone.BATTLEFIELD)
    rules.destroy(w.g, lions)
    w.resolve()
    assert (w.where(lions), _treasures(w)) == ([(0, Zone.GRAVEYARD)], [0, 0])


def test_a_granted_dies_ability_works_twice_for_a_thief_and_for_a_hall_that_became_a_copy():
    """The Treasures are the last controller's, and what an effect granted is no part of what a copy replaces (707.2)."""
    w = World(["Hall of Echoes", "Savannah Lions"], ["Serra Angel"])
    hall, lions, angel = w.all[:3]
    w.enchant("Confiscate", angel)
    _fake_death(w, angel)
    _fake_death(w, angel, w.you)
    rules.destroy(w.g, angel)
    w.resolve()
    assert (w.where(angel), angel.controller, _treasures(w)) == ([(1, Zone.BATTLEFIELD)], w.you, [2, 0])
    become_copy(w.g, hall, lions)
    _fake_death(w, hall)
    become_copy(w.g, hall, angel)
    rules.destroy(w.g, hall)
    w.resolve()
    assert (w.where(hall), hall.name, _treasures(w)) == ([(0, Zone.BATTLEFIELD)], "Hall of Echoes", [3, 0])


@pytest.mark.parametrize("aura, sacrificed", [(None, True), ("kept", False), ("gone", True)])
def test_the_end_step_ability_of_an_electroduplicate_token_is_its_own(aura, sacrificed):
    from engine.events import EndStepTriggeredEvent
    w = World(["Savannah Lions"])
    spell = cls("Electroduplicate")(owner=w.me, controller=w.me)
    spell.chosen_targets = [w.all[0]]
    spell.on_resolve(w.g)
    (token,) = [c for c in w.g.controlled_permanents(w.me) if c.is_token]
    if aura:
        held = w.enchant("Witness Protection", token)
        if aura == "gone":
            rules.destroy(w.g, held)
            w.settle()
    w.g.trigger_manager.fire_event(w.g, EndStepTriggeredEvent())
    w.resolve()
    assert w.where(token) == ([] if sacrificed else [(0, Zone.BATTLEFIELD)])


def test_what_kykar_set_up_happens_though_it_lost_its_abilities():
    """A delayed ability is not its source's (603.7a)."""
    from engine.events import EndStepTriggeredEvent
    w = World(["Kykar, Zephyr Awakener", "Savannah Lions"], [], ["Think Twice"])
    kykar, lions, spell = w.all[:3]
    w.mana(w.me, BLUE=1, COLORLESS=1)
    w.says = {"mode": lambda q: [q.options[0]], "Choose one": lambda q: [q.options[0]], "": w.pick(lions)}
    cast_spell(w.g, w.me, spell)
    w.resolve()
    assert w.where(lions) == [(0, Zone.EXILE)]
    w.enchant("Witness Protection", kykar)
    w.g.trigger_manager.fire_event(w.g, EndStepTriggeredEvent())
    w.resolve()
    assert w.where(lions) == [(0, Zone.BATTLEFIELD)]


# ---- the flashback that Sphinx of Forgotten Lore gives (702.34a, 514.2, 400.7)

def _sphinx_gives_flashback(name, then="stays", attacks=1):
    """The Sphinx's attack ability has resolved for the card ``name`` in the graveyard, and the end step has begun."""
    from engine.events import AttacksTriggeredEvent, EndOfTurnTriggeredEvent, EndStepTriggeredEvent
    w = World(["Sphinx of Forgotten Lore"], [], [], (), [name])
    sphinx, card = w.all[:2]
    w.says = {"": w.pick(card)}
    for _ in range(attacks):
        w.g.trigger_manager.fire_event(w.g, AttacksTriggeredEvent(creature=sphinx, attacker=sphinx))
        w.resolve()
    if then == "leaves":
        rules.sacrifice(w.g, w.me, sphinx)
    if then == "loses its abilities":
        w.enchant("Witness Protection", sphinx)
    w.g.trigger_manager.fire_event(w.g, EndStepTriggeredEvent(player=w.me))
    w.g.trigger_manager.fire_event(w.g, EndOfTurnTriggeredEvent())
    w.settle()
    assert not len(w.g.stack)
    return w, card


def _flashes_back(w, card, **mana):
    """Whether ``card`` can be flashed back for exactly this mana, and is exiled then."""
    from engine.casting import CastingError
    w.me.mana_pool.empty()
    w.mana(w.me, **mana)
    try:
        cast_spell(w.g, w.me, card, from_zone=Zone.GRAVEYARD, mode=CastMode.FLASHBACK, ignore_timing=True)
    except CastingError:
        assert w.where(card) == [(0, Zone.GRAVEYARD)]
        return False
    w.resolve()
    assert (w.where(card), w.me.mana_pool.total()) == ([(0, Zone.EXILE)], 0)
    return True


@pytest.mark.parametrize("then", ["stays", "leaves", "loses its abilities"])
@pytest.mark.parametrize("name, mana, own", [
    ("Boltwave", {"RED": 1}, None),
    ("Think Twice", {"BLUE": 1, "COLORLESS": 1}, {"BLUE": 1, "COLORLESS": 2}),
])
def test_flashback_from_the_sphinx_lasts_through_the_end_step_and_leaves_the_cards_own(name, mana, own, then):
    from engine.priority import _graveyard_cast_mode
    for cleaned_up in (False, True):
        w, card = _sphinx_gives_flashback(name, then)
        if cleaned_up:
            cleanup_mechanical(w.g)
        flashback = not cleaned_up or own is not None
        assert _graveyard_cast_mode(w.g, w.me, card) is (CastMode.FLASHBACK if flashback else None)
        assert _flashes_back(w, card, **mana) is not cleaned_up
        if own is not None and cleaned_up:
            assert _flashes_back(w, card, **own)


@pytest.mark.parametrize("wanted, left", [(0, 0), (1, 1)])
def test_a_player_chooses_between_a_cards_own_flashback_cost_and_a_given_one(wanted, left):
    w, card = _sphinx_gives_flashback("Think Twice")
    w.mana(w.me, BLUE=1, COLORLESS=2)
    w.says = {"Choose a cost": lambda q: [q.options[wanted]]}
    cast_spell(w.g, w.me, card, from_zone=Zone.GRAVEYARD, mode=CastMode.FLASHBACK, ignore_timing=True)
    offered = [dict(o.attrs)["printed"].__name__ for q in w.asked if "Choose a cost" in q.prompt for o in q.options]
    assert offered == ["ThinkTwiceAbility2", "SphinxOfForgottenLoreAbility3"]
    assert w.me.mana_pool.total() == left
    w.resolve()
    assert w.where(card) == [(0, Zone.EXILE)]


@pytest.mark.parametrize("attacks", [1, 2])
def test_a_card_that_left_the_graveyard_and_returned_has_only_its_own_flashback(attacks):
    w, card = _sphinx_gives_flashback("Think Twice", attacks=attacks)
    move_to_zone(w.g, card, Zone.GRAVEYARD, Zone.HAND)
    move_to_zone(w.g, card, Zone.HAND, Zone.GRAVEYARD)
    assert not _flashes_back(w, card, BLUE=1, COLORLESS=1)
    assert _flashes_back(w, card, BLUE=1, COLORLESS=2)


# ---- flashback is a permission of its own (702.34a)

@pytest.mark.parametrize("blue, colorless, is_cast", [(1, 2, False), (2, 2, False), (2, 3, True)])
def test_a_card_cast_with_bilbos_trigger_costs_its_mana_cost_and_not_its_flashback_cost(blue, colorless, is_cast):
    """Self-Reflection costs {4}{U}{U}, or {3}{U} with flashback, each {1} less with Bilbo."""
    w = World(["Bilbo, Thief in the Night"], [], (), (), ["Self-Reflection"])
    bilbo, spell = w.all[:2]
    w.mana(w.me, BLUE=blue, COLORLESS=colorless)
    w.says = {"Cast a spell from your graveyard": w.pick(spell), "target": w.pick(bilbo)}
    w.fight({bilbo: w.you})
    w.settle()
    if is_cast:
        w.resolve()
    else:
        with pytest.raises(AssertionError, match="insufficient mana"):
            w.resolve()
    assert not [q for q in w.asked if q.prompt == "Choose a cost to pay"]
    assert w.where(spell) == [(0, Zone.EXILE if is_cast else Zone.GRAVEYARD)]
    assert w.me.mana_pool.total() == (0 if is_cast else blue + colorless)


@pytest.mark.parametrize("bilbo, colorless", [(True, 2), (False, 3)])
def test_bilbo_makes_a_flashback_cast_cheaper(bilbo, colorless):
    """In a main phase, by the action that priority offers."""
    from engine.casting import CastingError
    from engine.priority import _cast_and_play_offers
    w = World(["Bilbo, Thief in the Night" if bilbo else "Savannah Lions"], [], (), (), ["Self-Reflection"])
    creature, spell = w.all[:2]
    w.says = {"target": w.pick(creature)}
    ((offered, zone, cast),) = [offer for offer in _cast_and_play_offers(w.g, w.me) if offer[0] is spell]
    assert zone is Zone.GRAVEYARD
    w.mana(w.me, BLUE=1, COLORLESS=colorless - 1)
    with pytest.raises(CastingError, match="insufficient mana"):
        cast()
    w.mana(w.me, COLORLESS=1)
    cast()
    assert (w.me.mana_pool.total(), w.g.stack.objects()[-1].departure_zone) == (0, Zone.EXILE)
    w.resolve()
    assert w.where(spell) == [(0, Zone.EXILE)]


def test_no_other_permission_to_cast_from_the_graveyard_opens_the_flashback_cost():
    from engine.casting import CastingError, grant_cast_permission
    w = World(["Savannah Lions"], [], (), (), ["Self-Reflection"])
    lions, spell = w.all[:2]
    w.says = {"target": w.pick(lions)}
    grant_cast_permission(w.g, w.me, spell, from_zone=Zone.GRAVEYARD, until_turn=w.g.turn_number)
    w.mana(w.me, BLUE=2, COLORLESS=3)
    with pytest.raises(CastingError, match="insufficient mana"):
        cast_spell(w.g, w.me, spell, from_zone=Zone.GRAVEYARD)
    w.mana(w.me, COLORLESS=1)
    cast_spell(w.g, w.me, spell, from_zone=Zone.GRAVEYARD)
    assert (w.me.mana_pool.total(), w.g.stack.objects()[-1].departure_zone) == (0, None)


# ---- a copy that dies with others (603.10a)

@pytest.mark.parametrize("hall_dies", ["first", "last"])
def test_a_hall_that_copies_bloodwitch_sees_what_dies_with_it(hall_dies):
    names = ["Hall of Echoes", "Savannah Lions"][::1 if hall_dies == "first" else -1]
    w = World([*names, "Vengeful Bloodwitch"], ["Savannah Lions"])
    hall, (lions, other), witch = w["Hall of Echoes"], w["Savannah Lions"], w["Vengeful Bloodwitch"]
    w.mana(w.me, COLORLESS=5)
    w.says = {"Target creature": w.pick(witch)}
    w.use(hall, 0)
    w.resolve()
    move_to_zone(w.g, witch, Zone.BATTLEFIELD, Zone.EXILE)
    for creature in (hall, lions):
        creature.damage_marked = 9
    w.resolve()
    assert [death[0] for death in w.g.battlefield_deaths] == ([hall, lions] if hall_dies == "first" else [lions, hall])
    assert (w.me.life, w.you.life) == (22, 18)
    assert w.g.trigger_manager.get_triggers_for_source(hall) == []
    rules.destroy(w.g, other)
    w.resolve()
    assert (w.me.life, w.you.life) == (22, 18)


# ---- every way onto the battlefield is the same zone change (400.7, 603.6a, 614.1c)

def _put_in(w, name):
    """Resolve the ability of the card called ``name`` that puts a card of ``w.me`` onto the battlefield."""
    import inspect
    source = [c for c in w.all if c.name == name][0]
    source._x_value = 9
    ability = source.get_activated_abilities()[-1]
    ability.effect(*(w.g, w.me)[:len(inspect.signature(ability.effect).parameters)])


@pytest.mark.parametrize("name", ["Fiend Artisan", "Loot, Exuberant Explorer", "Reassembling Skeleton"])
@pytest.mark.parametrize("authority_of", ["me", "you"])
def test_authority_sees_a_creature_that_an_ability_puts_in(name, authority_of):
    skeleton = name == "Reassembling Skeleton"
    authority = ["Authority of the Consuls"]
    w = World([*(authority if authority_of == "me" else []), *([] if skeleton else [name, "Plains", "Plains"])], authority if authority_of == "you" else [],
              [], [], [name] if skeleton else [], [], [] if skeleton else ["Helpful Hunter"])
    new = [c for c in w.all if c.name == (name if skeleton else "Helpful Hunter")][0]
    w.says = {"": w.pick(new)}
    before = len(w.me.zones[Zone.HAND].get_all())
    _put_in(w, name)
    assert w.where(new) == [(0, Zone.BATTLEFIELD)] and new.summoning_sick
    assert new.is_tapped is (skeleton or authority_of == "you")
    w.resolve()
    assert (w.me.life, w.you.life) == ((20, 21) if authority_of == "you" else (20, 20))
    # Helpful Hunter's own "when this creature enters, draw a card" triggers once.
    assert len(w.me.zones[Zone.HAND].get_all()) - before == (0 if skeleton else 1)
    new.is_tapped = False
    w.enchant("Confiscate", new, w.you if authority_of == "me" else w.me)
    assert not new.is_tapped


@pytest.mark.parametrize("name", ["Burnished Hart", "Solemn Simulacrum"])
def test_a_land_that_an_ability_puts_in_enters_tapped_and_is_seen(name):
    from engine.events import EntersBattlefieldTriggeredEvent
    w = World([name, "Authority of the Consuls"])
    lands = w.me.zones[Zone.LIBRARY].get_all()[:1]
    entered = []
    from engine.triggers import TriggerRegistration
    w.g.trigger_manager.register(TriggerRegistration(
        event_type=EntersBattlefieldTriggeredEvent, condition=lambda _g, e: entered.append(e.permanent), effect=lambda *_a: None,
        source=object(), controller=w.me, printed=None))
    w.says = {"": w.pick(*lands)}
    if name == "Burnished Hart":
        _put_in(w, name)
    else:
        fresh = _enter(w, w.me, name)
        entered.remove(fresh)
        w.resolve()
    assert len(entered) == 1 and entered[0].is_tapped and w.where(entered[0]) == [(0, Zone.BATTLEFIELD)]
    assert w.me.life == 20


def test_every_query_about_a_side_of_the_battlefield_goes_by_control():
    w = World(["Savannah Lions"], ["Savannah Lions"])
    mine, theirs = w.all[:2]
    aura = w.enchant("Confiscate", theirs)
    sides = [w.g.get_battlefield(p) for p in w.g.players]
    for card, side in ((mine, 0), (theirs, 0), (aura, 0)):
        assert [z.contains(card) for z in sides] == [any(c is card for c in z.get_all()) for z in sides] == [side == 0, side == 1]
    assert [len(z) for z in sides] == [3, 0] and sides[0] is w.me.zones[Zone.BATTLEFIELD]
    rules.destroy(w.g, theirs)
    w.settle()
    assert w.where(theirs) == [(1, Zone.GRAVEYARD)] and [len(z) for z in sides] == [1, 0]


@pytest.mark.parametrize("steps, granted", [
    ("grant, lose", 0), ("lose, grant", 1), ("grant, lose, grant", 1), ("grant, lose, end", 1), ("lose, grant, lose", 0),
])
def test_a_mana_ability_granted_after_the_loss_stays(steps, granted):
    """613.7: Emrakul's "{T}: Add {C}{C}" and Imprisoned in the Moon apply in the order they came."""
    from cards.fdn.fdn_156.card_impl import ImprisonedInTheMoonAbility2
    from cards.fra.fra_1.card_impl import EmrakulTheExigentDoomAbility5
    from engine.mana_grants import grant_double_colorless
    w = World(["Island"])
    land = w.all[0]
    for step in steps.split(", "):
        if step == "grant":
            emrakul = cls("Emrakul, the Exigent Doom")(owner=w.me, controller=w.me)
            w.me.zones[Zone.EXILE].add(emrakul)
            grant_double_colorless(w.g, land, emrakul, w.g.refs.zone_epoch(emrakul), EmrakulTheExigentDoomAbility5)
        elif step == "lose":
            held = w.enchant("Imprisoned in the Moon", land)
        else:
            rules.destroy(w.g, held)
            w.settle()
        w.g.effect_manager.apply_all(w.g)
    printed = [ability.printed for ability in land.get_mana_abilities()]
    assert printed.count(EmrakulTheExigentDoomAbility5) == granted
    assert (ImprisonedInTheMoonAbility2 in printed) is not steps.endswith("end")


# ---- costs that are paid with life, and the mana made for them

def _exiled_by_inside_information(w, name, owner=None):
    """A ``name`` that ``w.me`` may cast from exile this turn for life."""
    from engine.casting import grant_cast_permission
    card = cls(name)(owner=owner or w.you)
    (owner or w.you).zones[Zone.EXILE].add(card)
    grant_cast_permission(w.g, w.me, card, until_turn=w.g.turn_number, life_cost=True)
    return card


@pytest.mark.parametrize("name, life, left", [("Savannah Lions", 20, 19), ("Savannah Lions", 1, 0), ("Slaughter Pact", -1, -1)])
def test_a_cast_for_life_offers_no_mana_ability(name, life, left):
    """601.2g: its total cost has no mana payment. 119.4b: 0 life can be paid at any life total."""
    w = World(["Swamp"], ["Savannah Lions"])
    w.me.life = life
    spell = _exiled_by_inside_information(w, name)
    w.me.mana_pool.last_payment_colors.clear()
    cast_spell(w.g, w.me, spell)
    assert not [q for q in w.asked if "mana ability" in q.prompt]
    assert (w.me.life, spell.colors_spent, w.where(spell)) == (left, [], [(0, Zone.STACK)])


def test_a_spell_from_hand_can_be_cast_at_a_negative_life_total():
    w = World([], [], ["Savannah Lions"])
    w.me.life = -1
    w.mana(w.me, WHITE=1)
    cast_spell(w.g, w.me, w.all[0])
    assert w.where(w.all[0]) == [(0, Zone.STACK)] and w.me.life == -1


def test_more_life_than_the_player_has_cannot_be_paid():
    from engine.casting import CastingError
    w = World()
    w.me.life = 0
    spell = _exiled_by_inside_information(w, "Savannah Lions")
    with pytest.raises(CastingError):
        cast_spell(w.g, w.me, spell)
    assert w.me.life == 0


@pytest.mark.parametrize("first, life_when_asked", [("life", 18), ("additional cost", 20), (None, 20)])
def test_the_caster_orders_the_life_and_the_discard(first, life_when_asked):
    """601.2h"""
    w = World([], [], ["Savannah Lions"])
    spell = _exiled_by_inside_information(w, "Thrill of Possibility")
    seen = []
    w.says = {
        "which cost": lambda q: [o for o in q.options if dict(o.attrs)["name"] == first] or None,
        "discard": lambda q: seen.append(w.me.life),
    }
    cast_spell(w.g, w.me, spell)
    assert (seen, w.me.life, w.where(w.all[0])) == ([life_when_asked], 18, [(0, Zone.GRAVEYARD)])


@pytest.mark.parametrize("swamps", [1, 3])
def test_mana_can_be_made_for_a_pact_that_cannot_be_paid(swamps):
    """605.3a: and what was made stays when the player stops."""
    from engine.events import BeginningOfUpkeepTriggeredEvent
    w = World(["Swamp"] * swamps, ["Savannah Lions"], ["Slaughter Pact"])
    lands, lions, pact = w.all[:swamps], w.all[swamps], w.all[swamps + 1]
    w.says = {"target": w.pick(lions)}
    cast_spell(w.g, w.me, pact)
    w.resolve()
    made = []

    def make_one(q):
        if made:
            return []
        made.append(q)
        return [q.options[0]]
    w.says = {"mana ability": make_one, "Pay {2}{B}": lambda q: [q.options[0]]}
    w.g.trigger_manager.fire_event(w.g, BeginningOfUpkeepTriggeredEvent())
    w.resolve()
    assert made and w.me.has_lost and w.me.mana_pool.total() == 1 and [land.is_tapped for land in lands].count(True) == 1


def test_a_grant_to_cast_from_the_graveyard_ends_as_the_card_leaves_it():
    """400.7: exiled from there, it is cast by the permission it has in exile."""
    from engine.priority import grant_graveyard_cast
    w = World([], [], (), (), ["Savannah Lions"])
    lions = w.all[0]
    grant_graveyard_cast(w.g, w.me, lions)
    move_to_zone(w.g, lions, Zone.GRAVEYARD, Zone.EXILE)
    from engine.casting import grant_cast_permission
    grant_cast_permission(w.g, w.me, lions, until_turn=w.g.turn_number, life_cost=True)
    cast_spell(w.g, w.me, lions, from_zone=Zone.EXILE)
    assert (w.where(lions), w.me.life) == ([(0, Zone.STACK)], 19)


def test_a_rejected_cast_leaves_the_grant_to_cast_from_the_graveyard():
    from engine.casting import CastingError
    from engine.priority import grant_graveyard_cast
    w = World(["Plains"], [], (), (), ["Savannah Lions"])
    lions = w.all[1]
    grant_graveyard_cast(w.g, w.me, lions)
    w.says = {"mana ability": lambda q: []}
    with pytest.raises(CastingError):
        cast_spell(w.g, w.me, lions, from_zone=Zone.GRAVEYARD)
    assert w.where(lions) == [(0, Zone.GRAVEYARD)]
    w.says = {"mana ability": lambda q: [q.options[0]]}
    cast_spell(w.g, w.me, lions, from_zone=Zone.GRAVEYARD)
    assert w.where(lions) == [(0, Zone.STACK)]


# ---- what a land or planeswalker keeps, or not, while it is and was a creature

def _citizen(w, permanent):
    """Witness Protection comes onto *permanent* while something else makes it a creature, and that ends."""
    if permanent.name == "Hall of Echoes":
        lions = _enter(w, w.me, "Savannah Lions")
        become_copy(w.g, permanent, lions)
        move_to_zone(w.g, lions, Zone.BATTLEFIELD, Zone.HAND)
    else:
        w.mana(w.me, COLORLESS=4 if permanent.name == "Soulstone Sanctuary" else 0)
        w.use(permanent, 0)
        w.resolve()
    aura = w.enchant("Witness Protection", permanent)
    during = set(permanent.subtypes), getattr(permanent, "all_creature_types", False)
    cleanup_mechanical(w.g)
    end_copy(permanent, w.g)
    w.g.effect_manager.apply_all(w.g)
    assert during == (set(permanent.subtypes), False) == ({"Citizen"}, False)
    return aura


def test_a_hall_keeps_its_counters_through_every_copy():
    """122.1, 306.5c, 707.2"""
    w = World(["Hall of Echoes", "Savannah Lions", "Sarkhan the Masterless", "Sanctum Lurker"])
    hall, lions, sarkhan = w.all[:3]
    become_copy(w.g, hall, sarkhan)
    rules.add_counter(w.g, hall, "loyalty", 2)
    become_copy(w.g, hall, lions)
    rules.add_counter(w.g, hall, "+1/+1", 1)
    assert (hall.counters, hall.power) == ({"loyalty": 2, "+1/+1": 1}, 3)
    become_copy(w.g, hall, sarkhan)
    assert (hall.counters, hall.loyalty) == ({"loyalty": 2, "+1/+1": 1}, 2)
    end_copy(hall, w.g)
    assert hall.counters == {"loyalty": 2, "+1/+1": 1}
    become_copy(w.g, hall, lions)
    assert hall.power == 3


@pytest.mark.parametrize("name", ["Hall of Echoes", "Soulstone Sanctuary"])
@pytest.mark.parametrize("was", ["Savannah Lions", "Sarkhan the Masterless"])
def test_a_land_that_was_a_creature_returns_with_nothing(name, was):
    """400.7, and 302.6 should it become a creature again."""
    w = World([name, was, "Sanctum Lurker"])
    land, other = w.all[:2]
    if name == "Hall of Echoes":
        become_copy(w.g, land, other)
    rules.add_counter(w.g, land, "+1/+1", 1)
    land.damage_marked = 1
    assert not land.summoning_sick
    move_to_zone(w.g, land, Zone.BATTLEFIELD, Zone.HAND)
    move_to_zone(w.g, land, Zone.HAND, Zone.BATTLEFIELD)
    assert (land.name, land.counters, land.damage_marked, land.summoning_sick) == (name, {}, 0, True)
    rules.add_counter(w.g, land, "+1/+1", 1)
    _citizen(w, land)
    assert (land.power, land.toughness) == (2, 2)


def test_counters_put_on_sarkhan_before_he_is_a_creature_count():
    """122.1a"""
    w = World(["Sarkhan the Masterless"])
    sarkhan = w.all[0]
    rules.add_counter(w.g, sarkhan, "+1/+1", 1)
    for _ in range(2):
        w.use(sarkhan, 0)
        w.resolve()
        w.g.effect_manager.apply_all(w.g)
        assert (sarkhan.power, sarkhan.toughness, sarkhan.counters["+1/+1"]) == (5, 5, 1)
        cleanup_mechanical(w.g)
        assert CardType.CREATURE not in sarkhan.card_types and sarkhan.counters["+1/+1"] == 1
        from engine.abilities import forget_loyalty_activations
        forget_loyalty_activations(sarkhan)


def test_a_second_copy_effect_keeps_the_prevention_of_combat_damage():
    """615.1: the shield is on the permanent, whatever it copies."""
    w = World(["Hall of Echoes", "Savannah Lions", "Llanowar Elves"], ["Savannah Lions"])
    hall, lions, elves, blocker = w.all[:4]
    become_copy(w.g, hall, lions)
    hall.combat_damage_prevented = True
    become_copy(w.g, hall, elves)
    w.fight({hall: w.you}, {blocker: [hall]})
    w.damage()
    assert w.where(hall) == [(0, Zone.BATTLEFIELD)] and hall.damage_marked == 0
    cleanup_mechanical(w.g)
    assert not hall.combat_damage_prevented


@pytest.mark.parametrize("name", ["Hall of Echoes", "Sarkhan the Masterless", "Soulstone Sanctuary"])
def test_what_only_an_aura_makes_a_creature_fights(name):
    """506.2, 509.1a: combat asks for the type."""
    from engine.combat import _untapped_creatures
    w = World([name], ["Savannah Lions"])
    permanent = w.all[0]
    aura = _citizen(w, permanent)
    assert _untapped_creatures(w.g, w.me) == [permanent]
    w.fight({permanent: w.you})
    w.damage()
    assert w.you.life == 19
    move_to_zone(w.g, aura, Zone.BATTLEFIELD, Zone.HAND)
    assert _untapped_creatures(w.g, w.me) == []


# ---- entering, leaving together, and what comes back

@pytest.mark.parametrize("token", [True, False])
def test_what_enters_is_seen_with_its_continuous_effects(token):
    """603.6a: a 3/3 that an anthem makes a 4/4 enters with power 4."""
    w = World(["Anthem of Champions", "Garruk's Uprising"])
    from cards.fdn.tokens import make_creature_token
    before = len(w.me.zones[Zone.HAND].get_all())
    if token:
        rules.create_token(w.g, w.me, make_creature_token("Beast", {"Beast"}, [Color.GREEN], 3, 3))
    else:
        beast = make_creature_token("Beast", {"Beast"}, [Color.GREEN], 3, 3)
        beast.is_token, beast.owner, beast.controller = False, w.me, w.me
        w.me.zones[Zone.HAND].add(beast)
        move_to_zone(w.g, beast, Zone.HAND, Zone.BATTLEFIELD)
    w.resolve()
    assert len(w.me.zones[Zone.HAND].get_all()) == before + 1


def test_day_of_judgment_destroys_all_creatures_at_once():
    """603.10a: the Bloodwitch sees each creature of her controller that dies with her."""
    w = World(["Vengeful Bloodwitch", "Savannah Lions", "Savannah Lions"])
    w.says = {"": lambda q: None}
    spell = cls("Day of Judgment")(owner=w.you, controller=w.you)
    spell.on_resolve(w.g)
    w.resolve()
    assert (w.me.life, w.you.life) == (23, 17)


def test_the_owner_arranges_what_the_ward_sends_to_their_graveyard():
    """404.3: the payer's own cards go in the order they chose, the others as their owner arranges them."""
    w = World(["Savannah Lions", "Llanowar Elves", "Swamp"], ["Emrakul, the Exigent Doom"])
    first, second, own, emrakul = w.all[:4]
    for card in (first, second):
        w.take(card, w.you)
    own_cards = w.g.controlled_permanents(w.you)
    assert first in own_cards and second in own_cards
    w.says = {"Sacrifice three": w.pick(first, second, emrakul), "Order the cards": w.pick(second, first)}
    assert emrakul.ward_cost(w.g, w.you)
    assert w.me.zones[Zone.GRAVEYARD].get_all() == [second, first]


@pytest.mark.parametrize("name", ["Herald of Eternal Dawn", "Arahbo, the First Fang"])
def test_a_static_ability_works_again_when_its_source_returns(name):
    w = World([name, "Helpful Hunter"])
    source, cat = w.all[:2]

    def works():
        w.g.effect_manager.apply_all(w.g)
        return w.me.cant_lose if name.startswith("Herald") else cat.power == 2

    assert works()
    move_to_zone(w.g, source, Zone.BATTLEFIELD, Zone.HAND)
    assert not works()
    move_to_zone(w.g, source, Zone.HAND, Zone.BATTLEFIELD)
    assert works()


@pytest.mark.parametrize("name", ["Erudite Wizard", "Homunculus Horde", "Mischievous Mystic"])
def test_the_second_draw_of_the_turn_counts_the_draws_before_it_came(name):
    w = World([])
    rules.draw_card(w.g, w.me)
    card = _enter(w, w.me, name)
    rules.draw_card(w.g, w.me)
    w.resolve()
    assert (card.counters == {"+1/+1": 1}) if name == "Erudite Wizard" else len(w.g.controlled_permanents(w.me)) == 2
    rules.draw_card(w.g, w.me)
    w.resolve()
    assert card.power == (3 if name == "Erudite Wizard" else card.base_power) and len(w.g.controlled_permanents(w.me)) <= 2


def test_the_demon_searches_for_who_controlled_its_ability():
    """603.3a: also once the Demon has gone to its owner's graveyard."""
    w = World()
    demon = _exiled_by_inside_information(w, "Rune-Scarred Demon")
    cast_spell(w.g, w.me, demon)
    resolve_top_of_stack(w.g)
    rules.destroy(w.g, demon)
    w.resolve()
    assert w.where(demon) == [(1, Zone.GRAVEYARD)]
    assert [len(p.zones[Zone.HAND].get_all()) for p in w.g.players] == [1, 0]


@pytest.mark.parametrize("illegal", [0, 1])
def test_felling_blow_without_one_of_its_targets(illegal):
    """608.2b"""
    w = World(["Savannah Lions"], ["Savannah Lions"], ["Felling Blow"])
    mine, theirs, spell = w.all[:3]
    w.mana(w.me, GREEN=3)
    w.says = {"you control": w.pick(mine), "opponent controls": w.pick(theirs)}
    cast_spell(w.g, w.me, spell)
    rules.destroy(w.g, (mine, theirs)[illegal])
    w.resolve()
    assert (mine.counters, theirs.damage_marked) == ({"+1/+1": 1} if illegal else {}, 0)


def test_celestial_armor_has_flash_in_every_zone():
    w = World([], [], ["Celestial Armor"])
    armor = w.all[0]
    assert Keyword.FLASH in armor.keywords
    w.mana(w.me, WHITE=3)
    cast_spell(w.g, w.me, armor)
    from engine.stack import move_spell_off_stack
    move_spell_off_stack(w.g, w.g.stack.objects()[0])
    assert w.where(armor) == [(0, Zone.GRAVEYARD)] and Keyword.FLASH in armor.keywords


@pytest.mark.parametrize("zone", [Zone.EXILE, Zone.GRAVEYARD, Zone.HAND])
def test_a_copy_of_a_card_ceases_to_exist_outside_the_stack_and_the_battlefield(zone):
    """704.5e; the copy of a prepared permanent stays in exile (722.3c)."""
    from engine.copying import copy_card
    w = World(["Bloodline Recollector"], [], ["Savannah Lions"])
    recollector, lions = w.all[:2]
    copy = copy_card(lions, w.me)
    w.me.zones[zone].add(copy)
    from engine.preparation import prepare
    if not getattr(recollector, "prepared", False):
        prepare(w.g, recollector, lambda **kw: cls("Savannah Lions")(**kw))
    w.settle()
    assert w.where(copy) == [] and w.where(recollector.prepared_copy) == [(0, Zone.EXILE)] and w.where(lions) == [(0, Zone.HAND)]


def test_only_a_creature_is_presented_with_power_and_toughness():
    """208.3"""
    w = World(["Hall of Echoes", "Savannah Lions", "Soulstone Sanctuary"])
    hall, lions, sanctuary = w.all[:3]

    def shown(card):
        attrs = dict(w.g.refs.object_decision(card, zone="battlefield", controller_seat=0).attrs)
        return attrs.get("power"), attrs.get("toughness")

    assert [shown(card) for card in w.all[:3]] == [(None, None), (2, 1), (None, None)]
    become_copy(w.g, hall, lions)
    assert shown(hall) == (2, 1)
