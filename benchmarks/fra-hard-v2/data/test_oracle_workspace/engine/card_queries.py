"""Card-facing Player Query helpers.

Card implementations raise choices through these helpers instead of calling a
player ``choose_*`` method (there is none — the Player ABC exposes only
``answer``). Each helper builds a Player Query, routes it through ``ask`` (which
boundary-validates it and validates the answer), and maps the answer back to the
chosen game object / value. ``source_card`` (the implementing card) supplies the
query's source ref — the card's instance and printed identity.
"""

from __future__ import annotations

from typing import Any, Iterable

from engine.decisions import Decision, InvalidOptionsError
from engine.queries import PlayerQuery, ask
from engine.refs_registry import object_options
from engine.types import Zone


def _source(game: Any, card: Any) -> tuple:
    """The query's source refs — the implementing card's instance and printed identity.

    A card found in no player's zone is a spell on the stack, as for the
    casting engine's own sources.
    """
    if card is None or not isinstance(getattr(card, "name", None), str):
        return ()
    zone = _player_zone(game, card) or "stack"
    return (
        game.refs.object_decision(
            card,
            zone=zone,
            controller_seat=game.refs.seat_of(getattr(card, "controller", None)),
        ),
    )


def _player_zone(game: Any, obj: Any) -> str | None:
    for player in game.players:
        for zone in Zone:
            if zone in player.zones and player.zones[zone].contains(obj):
                return zone.value
    return None


def _zone_token(game: Any, obj: Any) -> str:
    """Find which zone ``obj`` currently lives in (defaults to battlefield)."""
    return _player_zone(game, obj) or "battlefield"


def _payload(question: Any) -> tuple:
    if question is None:
        return ()
    return question if isinstance(question, tuple) else (question,)


def choose_object(
    game: Any,
    player: Any,
    candidates: Iterable[Any],
    prompt: str,
    *,
    source_card: Any = None,
    min: int = 1,
    max: int = 1,
    optional: bool = False,
    question: Any = None,
) -> Any:
    """Raise an OBJECT Player Query over ``candidates``; return chosen object(s).

    ``max == 1`` returns a single object (or ``None`` if declined / no
    candidates); ``max > 1`` returns a list. ``optional`` (or ``min == 0``)
    allows a decline. ``question`` is the query's payload when it asks for a
    specific kind of object — an object or a tuple of them, such as
    ``CardType.ARTIFACT`` (see :class:`~engine.queries.PlayerQuery`).
    """
    cands = list(candidates)
    items = [
        (c, _zone_token(game, c), game.refs.seat_of(getattr(c, "controller", None)))
        for c in cands
    ]
    options, by_decision = object_options(game.refs, items)
    lo = 0 if optional else min
    if not options:
        if lo > 0:
            # Engine-fault: a card raised a required choice with nothing to
            # choose — the impl should have skipped the query, not weakened it.
            raise InvalidOptionsError("empty options with min > 0")
        return None if max == 1 else []
    hi = max if max <= len(options) else len(options)
    query = PlayerQuery(
        source=_source(game, source_card),
        prompt=prompt,
        options=options,
        min=lo,
        max=hi,
        question=_payload(question),
    )
    answer = ask(player, query)
    chosen = [by_decision[d] for d in answer.selected]
    if max == 1:
        return chosen[0] if chosen else None
    return chosen


def choose_order(game: Any, player: Any, objects: Iterable[Any], prompt: str, *, source_card: Any = None) -> list[Any]:
    """Let ``player`` arrange ``objects``; those they leave unnamed follow in
    the offered order, so declining keeps it."""
    objects = list(objects)
    if len(objects) < 2:
        return objects
    named = choose_object(game, player, objects, prompt, source_card=source_card, max=len(objects), optional=True)
    return named + [obj for obj in objects if not any(obj is other for other in named)]


def choose_number(
    game: Any,
    player: Any,
    lo: int,
    hi: int,
    prompt: str,
    *,
    source_card: Any = None,
) -> int:
    """Raise a NUMBER Player Query over the range ``[lo, hi]``; return the choice.

    Options are offered in ascending order (the implementation-provided stable
    order), so a baseline first-offered answer picks ``lo``.
    """
    options = tuple(Decision.number(n) for n in range(lo, hi + 1))
    query = PlayerQuery(
        source=_source(game, source_card),
        prompt=prompt,
        options=options,
        min=1,
        max=1,
    )
    answer = ask(player, query)
    return dict(answer.selected[0].attrs)["value"]


def query_yes_no(game: Any, player: Any, prompt: str, *, source_card: Any = None) -> bool:
    """Raise a BOOL Player Query; return True for yes, False for no."""
    query = PlayerQuery(
        source=_source(game, source_card),
        prompt=prompt,
        options=(Decision.yes(), Decision.no()),
        min=1,
        max=1,
    )
    answer = ask(player, query)
    return ("value", True) in answer.selected[0].attrs


def choose_mode(
    game: Any,
    player: Any,
    mode_names: Iterable[Any],
    prompt: str,
    *,
    source_card: Any = None,
    printed: Iterable[type] | None = None,
) -> Any:
    """Raise a MODE Player Query over named modes; return the chosen name.

    ``printed`` lists each mode's predefined class, in ``mode_names`` order.
    """
    names = list(mode_names)
    classes = list(printed) if printed is not None else [None] * len(names)
    if len(classes) != len(names):
        raise InvalidOptionsError("choose_mode: one printed class per mode")
    options = tuple(
        Decision.mode(str(n), index=i, printed=cls)
        for i, (n, cls) in enumerate(zip(names, classes))
    )
    query = PlayerQuery(
        source=_source(game, source_card),
        prompt=prompt,
        options=options,
        min=1,
        max=1,
    )
    answer = ask(player, query)
    idx = dict(answer.selected[0].attrs)["index"]
    return names[idx]


def choose_color(
    game: Any,
    player: Any,
    prompt: str,
    *,
    colors: Iterable[str] = ("W", "U", "B", "R", "G"),
    source_card: Any = None,
) -> str:
    """Raise a COLOR Player Query; return the chosen single-letter color."""
    options = tuple(Decision.color(c) for c in colors)
    query = PlayerQuery(
        source=_source(game, source_card),
        prompt=prompt,
        options=options,
        min=1,
        max=1,
    )
    answer = ask(player, query)
    return dict(answer.selected[0].attrs)["color"]
