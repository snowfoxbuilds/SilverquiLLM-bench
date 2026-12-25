"""Ward triggers are independent of the object that was targeted."""

from engine.card_queries import query_yes_no
from engine.events import TriggeredEvent
from engine.stack import move_spell_off_stack, same_stint
from engine.triggers import TriggerRegistration
from engine.types import Zone


def trigger_ward(game, stack_object):
    seen = set()
    context = stack_object.activation_context
    stints = context.target_instance_ids if context is not None else ()
    for index, target in enumerate(stack_object.targets or ()):
        if id(target) in seen:
            continue
        if index < len(stints) and not same_stint(game, target, stints[index]):
            # A copy keeps the object the spell targeted, not what it has become.
            continue
        seen.add(id(target))
        cost = getattr(target, "ward_cost", None)
        if not callable(cost) or getattr(target, "lost_abilities", False):
            continue
        if target.controller is stack_object.controller:
            continue
        if not any(game.get_battlefield(player).contains(target) for player in game.players):
            continue
        payer = stack_object.controller

        def resolve(state, cost=cost, payer=payer, target=target):
            if query_yes_no(state, payer, "Pay ward?", source_card=target) and cost(state, payer):
                return
            move_spell_off_stack(state, stack_object, Zone.GRAVEYARD)

        game.trigger_manager.trigger_now(game, TriggerRegistration(
            TriggeredEvent, None, resolve, target, target.controller,
            printed=getattr(target, "ward_printed", None),
        ), target.controller)
