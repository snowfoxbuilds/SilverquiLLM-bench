"""Small games against the Test Oracle Workspace, set up and driven through its engine directly."""

import test_interface as ti
from engine import combat as combat_module
from engine.card import CardImpl
from engine.priority import activatable_abilities
from engine.queries import Answer
from engine.stack import resolve_top_of_stack
from engine.state_based_actions import resolve_state_based_actions
from engine.types import ManaType, Phase, Step, Zone

NAMES = {}


def cls(name):
    """The class of the card called ``name``."""
    import importlib
    import json
    from pathlib import Path

    import cards
    if not NAMES:
        for spec in Path(cards.__path__[0]).glob("*/*/card_spec.json"):
            NAMES[json.loads(spec.read_text())["name"].split(" // ")[0]] = spec.parent
    folder = NAMES[name]
    module = importlib.import_module(f"cards.{folder.parent.name}.{folder.name}.card_impl")
    for value in vars(module).values():
        if isinstance(value, type) and issubclass(value, CardImpl):
            try:
                if value().name == name:
                    return value
            except TypeError:
                pass
    raise LookupError(name)


def rejected(_context, _answer, error):
    raise AssertionError(f"answer rejected: {error}")


def _stored(zone):
    """What a zone container holds, whoever controls it."""
    return zone.stored() if hasattr(zone, "stored") else zone.get_all()


class World:
    def __init__(self, mine=(), theirs=(), hand=(), their_hand=(), graveyard=(), their_graveyard=(), library=(), start=(Phase.PRECOMBAT_MAIN, 0)):
        def cards_of(names):
            return [ti.card(cls(name)) for name in names]

        zones = [cards_of(z) for z in (mine, theirs, hand, their_hand, graveyard, their_graveyard, library)]
        self.g = ti.create_game(
            ti.Side(battlefield=zones[0], hand=zones[2], graveyard=zones[4], library=zones[6] + cards_of(["Plains"] * 8)),
            ti.Side(battlefield=zones[1], hand=zones[3], graveyard=zones[5], library=cards_of(["Plains"] * 8)), start=start)
        self.all = [h.card for zone in zones for h in zone]
        self.me, self.you = self.g.players
        self.says, self.asked = {}, []
        for player in self.g.players:
            player.answer = self.answer
            player.on_attempt_rejected = rejected
            player.on_action_ended = lambda *_a: None
            player.confirm_declaration = lambda *_a, **_k: None

    def __getitem__(self, name):
        found = [c for c in self.all if c.name == name or type(c).__name__ == name]
        return found[0] if len(found) == 1 else found

    def answer(self, q):
        self.asked.append(q)
        if len(self.asked) > 300:
            raise RuntimeError(f"still asked: {q.prompt}")
        for key, choose in self.says.items():
            if key in q.prompt:
                picked = choose(q)
                if picked is not None:
                    return Answer(tuple(picked))
        return Answer(tuple(q.options[:q.min]))

    def pick(self, *objects):
        return lambda q: [o for want in objects for o in q.options if self.g.refs.object_for(o) is want] or None

    def mana(self, player, **amounts):
        for name, amount in amounts.items():
            player.mana_pool.add(ManaType[name], amount)

    def settle(self):
        resolve_state_based_actions(self.g)

    def resolve(self):
        self.settle()
        while len(self.g.stack):
            resolve_top_of_stack(self.g)
            self.settle()

    def fight(self, attacks, blocks=()):
        self.g.phase, self.g.step = Phase.COMBAT, Step.DECLARE_ATTACKERS
        self.g.combat_state.in_combat = True
        combat_module._register_attacks(self.g, attacks)
        combat_module._register_blocks(self.g, dict(blocks))

    def damage(self):
        self.g.step = Step.COMBAT_DAMAGE
        combat_module.combat_damage_step(self.g)
        self.settle()

    def where(self, card):
        return [(self.g.players.index(p), z) for p in self.g.players for z in Zone if z in p.zones and any(c is card for c in _stored(p.zones[z]))]

    def enchant(self, name, target, player=None):
        """The Aura or Equipment ``name`` of ``player`` is attached to ``target``."""
        player = player or self.me
        card = cls(name)(owner=player, controller=player)
        self.g.get_battlefield(player).add(card)
        card.register_triggers(self.g)
        card.register_replacement_effects(self.g)
        if getattr(card, "is_equipment", False):
            card.equip(target, self.g)
        else:
            card.chosen_targets = [target]
            card.on_resolve(self.g)
        self.g.effect_manager.apply_all(self.g)
        return card

    def take(self, card, player):
        aura = self.enchant("Confiscate", card, player)
        assert card.controller is player
        return aura

    def use(self, card, index, player=None):
        """``player`` activates the ability of ``card`` at ``index``, and it stays on the stack."""
        from engine.priority import _activation
        _activation(self.g, player or self.me, card, activatable_abilities(card, self.g)[index])()


def number(*values):
    left = list(values)

    def choose(q):
        value = left.pop(0) if left else None
        return [o for o in q.options if dict(o.attrs).get("value") == value] or None
    return choose


# ---- combat
