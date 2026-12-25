"""Whole scenes through the Test Interface against the fra-hard-v2 Test Oracle Workspace. Expected values come from the
Comprehensive Rules and the card texts; each ``test_control_*`` plays the same scene without the difficulty.
Run by ``tests/test_fra_hard_v2_oracle_rules.py``.
"""

from cards.fdn.fdn_6.card_impl import ClawsOut
from cards.fdn.fdn_40.card_impl import HighFaeTrickster
from cards.fdn.fdn_76.card_impl import VengefulBloodwitch, VengefulBloodwitchAbility1
from cards.fdn.fdn_86.card_impl import FieryAnnihilation
from cards.fdn.fdn_146.card_impl import SavannahLions
from cards.fdn.fdn_156.card_impl import ImprisonedInTheMoon
from cards.fdn.fdn_163.card_impl import SelfReflection
from cards.fdn.fdn_168.card_impl import WitnessProtection
from cards.fdn.fdn_174.card_impl import FakeYourOwnDeath
from cards.fdn.fdn_192.card_impl import BurstLightning
from cards.fdn.fdn_195.card_impl import FanaticalFirebrand, FanaticalFirebrandAbility2
from cards.fdn.fdn_205.card_impl import SeismicRupture
from cards.fdn.fdn_219.card_impl import ElvishArchdruid, ElvishArchdruidAbility2
from cards.fdn.fdn_227.card_impl import LlanowarElves
from cards.fdn.fdn_233.card_impl import SnakeskinVeil
from cards.fdn.fdn_249.card_impl import AdventuringGear
from cards.fdn.fdn_272.card_impl import Plains
from cards.fdn.fdn_669.card_impl import BasiliskCollar
from cards.fdn.fdn_687.card_impl import DemolitionField, DemolitionFieldAbility2
from cards.fdn.fdn_709.card_impl import Confiscate
from cards.fdn.spg_79.card_impl import BloomTender, BloomTenderAbility1
from cards.fut.fut_78.card_impl import SlaughterPact, SlaughterPactAbility2
from cards.war.war_143.card_impl import SarkhanTheMasterless, SarkhanTheMasterlessAbility2
from engine.types import CardType
from table import Table, gains_control, moves, off_stack, on_stack, taps
from test_interface import (
    Decision,
    ManaType,
    Phase,
    Side,
    Step,
    Zone,
    ability,
    card,
    create_game,
    player,
    run,
    token,
)

MAIN = (Phase.PRECOMBAT_MAIN, 0)
W, U, B, R, G, C = (ManaType.WHITE, ManaType.BLUE, ManaType.BLACK, ManaType.RED, ManaType.GREEN, ManaType.COLORLESS)
ANIMATE, DRAIN = SarkhanTheMasterlessAbility2, VengefulBloodwitchAbility1


def table(mine, theirs=None, start=MAIN):
    theirs = theirs or {}
    for side in (mine, theirs):
        side.setdefault("library", [card(Plains) for _ in range(6)])
    return Table(create_game(Side(**mine), Side(**theirs), start=start))


def both(t, *then, **options):
    first = t.asked
    t.pass_(first, **options)
    t.pass_(1 - first, then=list(then))


def cast(t, seat, spell, *then, choices=(), resolve=()):
    t.act(seat, spell, choices=list(choices), then=[moves(spell, Zone.STACK)])
    t.pass_(seat, choices=list(resolve))
    t.pass_(1 - seat, then=list(then))


def use(t, seat, which, printed, *then, choices=()):
    t.act(seat, which, choices=list(choices), then=[on_stack(printed, seat)])
    t.pass_(seat)
    t.pass_(1 - seat, then=[off_stack(printed), *then])


def loose(t):
    """Play the scripts without view checks; return the error, if any."""
    try:
        run(t.game, *t.scripts, check_views=False)
    except Exception as e:  # noqa: BLE001
        m = str(e)
        return f"{type(e).__name__}: {m[:1500]} ... {m[-1000:]}" if len(m) > 2500 else f"{type(e).__name__}: {m}"
    return None


def zone_of(game, obj):
    """The zone that holds ``obj``, whoever controls it."""
    for pl in game.players:
        for z in (Zone.BATTLEFIELD, Zone.GRAVEYARD, Zone.EXILE, Zone.HAND, Zone.LIBRARY):
            if any(c is obj for c in pl.zones[z]._objects):
                return z
    return None


def entries(t):
    """The names of the permanents that enter from now on, as the game's triggers see them."""
    seen, fire = [], t.game.trigger_manager.fire_event

    def record(game, event):
        if type(event).__name__ == "EntersBattlefieldTriggeredEvent":
            seen.append(event.permanent.name)
        return fire(game, event)

    t.game.trigger_manager.fire_event = record
    return seen


def ready(*handles):
    for handle in handles:
        handle.card.summoning_sick = False


# == a stolen creature that dies with others looks back to who controlled it (603.10a) ============================

def _rupture(stolen):
    """Seat 0 controls Vengeful Bloodwitch ('this creature or another creature you control dies') and Savannah Lions, seat 1
    Savannah Lions; Seismic Rupture kills all three at once. Two die under seat 0: 22 to 18."""
    witch, mine, theirs, confiscate, rupture = (card(c) for c in (VengefulBloodwitch, SavannahLions, SavannahLions, Confiscate, SeismicRupture))
    mana = {U: 2, C: 6, R: 1}
    if stolen:
        t = table({"battlefield": [mine], "hand": [confiscate, rupture], "mana": mana}, {"battlefield": [witch, theirs]})
        cast(t, 0, confiscate, moves(confiscate, Zone.BATTLEFIELD), gains_control(witch, 0), choices=[witch])
    else:
        t = table({"battlefield": [witch, mine], "hand": [rupture], "mana": mana}, {"battlefield": [theirs]})
    t.act(0, rupture, then=[moves(rupture, Zone.STACK)])
    # Two drains trigger at once; an engine that sees only one asks for no order.
    t.pass_(0, per_query={lambda q: len(q.options) == 2 and q.min == 2: [DRAIN, DRAIN]})
    t.pass_(1, then=[moves(rupture, Zone.GRAVEYARD), on_stack(DRAIN, 0), on_stack(DRAIN, 0)])
    for _ in range(2):
        both(t, off_stack(DRAIN))
    error = loose(t)
    return [p.life for p in t.game.players], error


def test_j1_a_stolen_bloodwitch_counts_what_dies_with_her_for_the_thief():
    lives, error = _rupture(True)
    assert lives == [22, 18], error


def test_control_j1_an_unstolen_bloodwitch_counts_what_dies_with_her():
    lives, error = _rupture(False)
    assert lives == [22, 18], error


# == mana from what a player controls, for a listed card's cost (601.2g, 106.1) ===================================

def _tender(stolen):
    """Bloom Tender ('for each color among permanents you control') beside a black and a red permanent, tapped by seat 0."""
    tender, witch, brand = card(BloomTender), card(VengefulBloodwitch), card(FanaticalFirebrand)
    first, second = card(Confiscate), card(Confiscate)
    if stolen == "by seat 0":
        t = table({"battlefield": [tender], "hand": [first, second], "mana": {U: 4, C: 8}}, {"battlefield": [witch, brand]})
        for aura, creature in ((first, witch), (second, brand)):
            cast(t, 0, aura, moves(aura, Zone.BATTLEFIELD), gains_control(creature, 0), choices=[creature])
    else:
        t = table({"battlefield": [tender, witch, brand]}, {"hand": [first], "mana": {U: 2, C: 4}}, start=(Phase.PRECOMBAT_MAIN, 1 if stolen else 0))
        if stolen:
            cast(t, 1, first, moves(first, Zone.BATTLEFIELD), gains_control(witch, 1), choices=[witch])
    ready(tender)
    if stolen == "by seat 1":
        t.pass_(1)
    t.act(0, ability(tender, BloomTenderAbility1), then=[taps(tender)])
    error = loose(t)
    pool = t.game.players[0].mana_pool
    return {m.name for m in ManaType if pool.get(m)}, error


def test_j2_bloom_tender_counts_the_colors_of_stolen_permanents():
    """Green, the stolen black and red ones, and Confiscate's blue."""
    made, error = _tender("by seat 0")
    assert made == {"GREEN", "BLACK", "RED", "BLUE"}, error


def test_j2_bloom_tender_does_not_count_a_permanent_that_seat_1_stole():
    made, error = _tender("by seat 1")
    assert made == {"GREEN", "RED"}, error


def test_control_j2_bloom_tender_counts_the_colors_of_its_controllers_own_permanents():
    made, error = _tender(None)
    assert made == {"GREEN", "BLACK", "RED"}, error


def _archdruid(stolen):
    """Elvish Archdruid ('{G} for each Elf you control') with a second Elf."""
    druid, elf, confiscate = card(ElvishArchdruid), card(LlanowarElves), card(Confiscate)
    if stolen:
        t = table({"battlefield": [druid], "hand": [confiscate], "mana": {U: 2, C: 4}}, {"battlefield": [elf]})
        cast(t, 0, confiscate, moves(confiscate, Zone.BATTLEFIELD), gains_control(elf, 0), choices=[elf])
    else:
        t = table({"battlefield": [druid, elf]})
    ready(druid)
    t.act(0, ability(druid, ElvishArchdruidAbility2), then=[taps(druid)])
    error = loose(t)
    return t.game.players[0].mana_pool.get(G), error


def test_j2_elvish_archdruid_counts_a_stolen_elf():
    made, error = _archdruid(True)
    assert made == 2, error


def test_control_j2_elvish_archdruid_counts_its_controllers_own_elf():
    made, error = _archdruid(False)
    assert made == 2, error


def _pact_paid(stolen, floating):
    """Seat 0 owes {2}{B} for Slaughter Pact, and only Bloom Tender, beside a black and a red permanent, can make it. ``floating``: it
    makes the mana while the upkeep trigger waits; otherwise it first does so when asked to pay (601.2g, 605.3a)."""
    pact, victim, tender = card(SlaughterPact), card(SavannahLions), card(BloomTender)
    others, auras = [card(VengefulBloodwitch), card(FanaticalFirebrand)], [card(Confiscate), card(Confiscate)]
    if stolen:
        t = table({"hand": [pact, *auras], "battlefield": [tender], "mana": {U: 4, C: 8}}, {"battlefield": [victim, *others]})
        for aura, other in zip(auras, others):
            cast(t, 0, aura, moves(aura, Zone.BATTLEFIELD), gains_control(other, 0), choices=[other])
    else:
        t = table({"hand": [pact], "battlefield": [tender, *others]}, {"battlefield": [victim]})
    # The Bloodwitch sees only her own controller's creatures die, so the Lions drain nobody.
    cast(t, 0, pact, moves(pact, Zone.GRAVEYARD), moves(victim, Zone.GRAVEYARD), choices=[victim])
    t.pass_to(Step.END, 1)
    t.pass_(1)
    t.pass_(0, then=[on_stack(SlaughterPactAbility2, 0)])
    if floating:
        t.act(0, ability(tender, BloomTenderAbility1), then=[taps(tender)])
        t.pass_(0, choices=[Decision.yes()])
    else:
        t.pass_(0, choices=[Decision.yes(), ability(tender, BloomTenderAbility1)])
    t.pass_(1, then=[off_stack(SlaughterPactAbility2)])
    error = loose(t)
    return t.game.players[0].has_lost, tender.card.is_tapped, error


def test_j2_slaughter_pact_is_paid_with_the_colors_of_stolen_permanents():
    lost, tapped, error = _pact_paid(True, floating=True)
    assert (lost, tapped) == (False, True), error


def test_control_j2_slaughter_pact_is_paid_with_the_colors_of_own_permanents():
    lost, tapped, error = _pact_paid(False, floating=True)
    assert (lost, tapped) == (False, True), error


def test_j2_slaughter_pact_is_payable_with_a_bloom_tender_that_was_not_used_yet():
    lost, tapped, error = _pact_paid(False, floating=False)
    assert (lost, tapped) == (False, True), error


# == a spell that has no legal target left does not resolve (608.2b, 608.3b) ======================================

def _aura(response):
    """Seat 0 casts Witness Protection on seat 1's Savannah Lions, and seat 1 responds: with Snakeskin Veil (hexproof), or, by High Fae
    Trickster's permission, with Imprisoned in the Moon, which makes the Lions a land and no creature. What entered besides the
    response, and where the Aura is."""
    aura, lions, trickster = card(WitnessProtection), card(SavannahLions), card(HighFaeTrickster)
    veil, moon = card(SnakeskinVeil), card(ImprisonedInTheMoon)
    t = table({"hand": [aura], "mana": {U: 1}}, {"battlefield": [lions, trickster], "hand": [veil, moon], "mana": {G: 1, U: 1, C: 2}})
    t.act(0, aura, choices=[lions])
    t.pass_(0)
    if response is not None:
        t.act(1, veil if response == "hexproof" else moon, choices=[lions])
        t.pass_(1)
        t.pass_(0)
        t.pass_(0)
    t.pass_(1)
    seen = entries(t)
    error = loose(t)
    return [name for name in seen if name != "Imprisoned in the Moon"], zone_of(t.game, aura.card), error


def test_j3_an_aura_whose_target_gained_hexproof_does_not_enter():
    seen, zone, error = _aura("hexproof")
    assert (seen, zone) == ([], Zone.GRAVEYARD), error


def test_control_j3_an_aura_with_a_legal_target_enters():
    seen, zone, error = _aura(None)
    assert (seen, zone) == (["Witness Protection"], Zone.BATTLEFIELD), error


def test_j3_an_aura_whose_target_is_no_creature_any_more_does_not_enter():
    seen, zone, error = _aura("land")
    assert (seen, zone) == ([], Zone.GRAVEYARD), error


def _annihilation(response):
    """Fiery Annihilation (5 damage; exile the Equipment attached to that creature) with both targets, and Snakeskin Veil in response:
    the creature is an illegal target, the Equipment is not, so the spell resolves and exiles it (608.2b)."""
    spell, lions, gear, veil = card(FieryAnnihilation), card(SavannahLions), card(AdventuringGear), card(SnakeskinVeil)
    t = table({"hand": [spell], "mana": {R: 1, C: 2}}, {"battlefield": [lions, gear], "hand": [veil], "mana": {G: 1}})
    gear.card.equip(lions.card, t.game)
    t.act(0, spell, choices=[lions, gear])
    t.pass_(0)
    if response:
        t.act(1, veil, choices=[lions])
        t.pass_(1)
        t.pass_(0)
        t.pass_(0)
    t.pass_(1)
    error = loose(t)
    return zone_of(t.game, lions.card), zone_of(t.game, gear.card), zone_of(t.game, spell.card), error


def test_j3_the_other_target_of_a_partly_legal_spell_is_still_affected():
    *zones, error = _annihilation(True)
    assert zones == [Zone.BATTLEFIELD, Zone.EXILE, Zone.GRAVEYARD], error


def test_control_j3_both_legal_targets_are_affected():
    *zones, error = _annihilation(False)
    assert zones == [Zone.EXILE, Zone.EXILE, Zone.GRAVEYARD], error


# == an ability deals its damage as the object that was sacrificed for it (608.2h, 400.7) =========================

def _ping(returns):
    """Fanatical Firebrand wears Basilisk Collar (lifelink) and is sacrificed for its ability. With Fake Your Own Death it is
    back on the battlefield, without the Collar, before the ability resolves; the lifelink of the one sacrificed counts."""
    brand, collar, fake = card(FanaticalFirebrand), card(BasiliskCollar), card(FakeYourOwnDeath)
    t = table({"battlefield": [brand, collar], "hand": [fake], "mana": {B: 1, C: 1}})
    ready(brand)
    collar.card.equip(brand.card, t.game)
    if returns:
        cast(t, 0, fake, moves(fake, Zone.GRAVEYARD), choices=[brand])
    t.act(0, FanaticalFirebrandAbility2, choices=[player(1)])
    both(t)
    if returns:
        both(t)
    error = loose(t)
    return [p.life for p in t.game.players], zone_of(t.game, brand.card), error


def test_j4_the_lifelink_of_the_sacrificed_firebrand_counts_though_it_returned():
    lives, zone, error = _ping(True)
    assert (lives, zone) == ([21, 19], Zone.BATTLEFIELD), error


def test_control_j4_the_lifelink_of_a_firebrand_that_stays_away_counts():
    lives, zone, error = _ping(False)
    assert (lives, zone) == ([21, 19], Zone.GRAVEYARD), error


# == a token copy has no counters and no damage of the original (707.2, 122.1) ====================================

def _copied_sarkhan(marked):
    """Self-Reflection copies Sarkhan the Masterless, whose +1 made him a creature; with ``marked`` he has a +1/+1 counter from
    Snakeskin Veil and 2 damage from Burst Lightning. The token is kept."""
    sarkhan, reflection, veil, burst = card(SarkhanTheMasterless), card(SelfReflection), card(SnakeskinVeil), card(BurstLightning)
    t = table({"battlefield": [sarkhan], "hand": [reflection, veil, burst], "mana": {U: 2, C: 4, G: 1, R: 1}})
    use(t, 0, ANIMATE, ANIMATE)
    if marked:
        cast(t, 0, burst, choices=[sarkhan])
        cast(t, 0, veil, choices=[sarkhan])
    cast(t, 0, reflection, choices=[sarkhan], resolve=[token(1)])
    error = loose(t)
    copies = [c for p in t.game.players for c in p.zones[Zone.BATTLEFIELD].get_all() if getattr(c, "is_token", False)]
    return copies, error


def _state(copies):
    return [({k: v for k, v in c.counters.items() if k != "loyalty"}, getattr(c, "damage_marked", 0), CardType.CREATURE in c.card_types) for c in copies]


def test_j5_a_token_copy_of_an_animated_sarkhan_has_none_of_his_counters_and_damage():
    copies, error = _copied_sarkhan(True)
    assert _state(copies) == [({}, 0, False)], error


def test_control_j5_a_token_copy_of_an_unmarked_sarkhan_is_plain():
    copies, error = _copied_sarkhan(False)
    assert _state(copies) == [({}, 0, False)], error


# == a permanent that lost its abilities has no "dies" ability (113.10b, 603.10a) =================================

def _field(imprisoned):
    """Seat 0's Demolition Field destroys a nonbasic land of seat 1: Vengeful Bloodwitch under Imprisoned in the Moon."""
    witch, moon, field = card(VengefulBloodwitch), card(ImprisonedInTheMoon), card(DemolitionField)
    t = table({"battlefield": [field], "hand": [moon], "mana": {U: 1, C: 4}}, {"battlefield": [witch]})
    cast(t, 0, moon, choices=[witch])
    t.act(0, DemolitionFieldAbility2, choices=[witch])
    both(t)
    both(t)
    error = loose(t)
    return [p.life for p in t.game.players], zone_of(t.game, witch.card), error


def test_j6_an_imprisoned_bloodwitch_that_is_destroyed_drains_nobody():
    lives, zone, error = _field(True)
    assert (lives, zone) == ([20, 20], Zone.GRAVEYARD), error


def test_control_j6_a_bloodwitch_that_dies_with_her_ability_drains():
    witch, burst = card(VengefulBloodwitch), card(BurstLightning)
    t = table({"hand": [burst], "mana": {R: 1}}, {"battlefield": [witch]})
    t.act(0, burst, choices=[witch])
    both(t)
    both(t)
    error = loose(t)
    assert ([p.life for p in t.game.players], zone_of(t.game, witch.card)) == ([19, 21], Zone.GRAVEYARD), error


# == "creatures you control" of a resolved spell are those its controller controls then (611.2c) ==================

def _claws(kind):
    """Claws Out with a Savannah Lions that is seat 0's own, stolen with Confiscate, or cast after the spell resolved. Its power then."""
    lions, claws, confiscate = card(SavannahLions), card(ClawsOut), card(Confiscate)
    mana = {W: 3, U: 2, C: 7}
    if kind == "stolen":
        t = table({"hand": [claws, confiscate], "mana": mana}, {"battlefield": [lions]})
        cast(t, 0, confiscate, moves(confiscate, Zone.BATTLEFIELD), gains_control(lions, 0), choices=[lions])
    elif kind == "later":
        t = table({"hand": [claws, lions], "mana": mana})
    else:
        t = table({"hand": [claws], "battlefield": [lions], "mana": mana})
    cast(t, 0, claws, moves(claws, Zone.GRAVEYARD))
    if kind == "later":
        cast(t, 0, lions, moves(lions, Zone.BATTLEFIELD))
    error = loose(t)
    return lions.card.power, error


def test_j7_claws_out_raises_a_stolen_creature():
    power, error = _claws("stolen")
    assert power == 4, error


def test_j7_claws_out_does_not_raise_a_creature_that_enters_later():
    power, error = _claws("later")
    assert power == 2, error


def test_control_j7_claws_out_raises_its_controllers_own_creature():
    power, error = _claws("own")
    assert power == 4, error
