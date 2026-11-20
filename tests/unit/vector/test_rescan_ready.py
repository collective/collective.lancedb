"""A comparison of the chunks with the documents keeps the table answering.

The state is ``building`` only while the chunks table is filled from
empty; a comparison of a table that answers runs with the state left at
``ready`` (spec 11, 4.9.2, M4-7). Chunks of an older body that it finds
are not answered by the readers' check of the body version, not by taking
the table away. While the pending set is not trusted (``distrusted``,
until it is taken out), the table does not answer, as before.
"""

from __future__ import annotations

from collective.lancedb.vector.vectorize import DOCS_PER_TICK

from .conftest import World
from .conftest import gen


def changed_behind(world: World, count: int) -> list[str]:
    """``count`` documents written again without the vector side noticing."""
    uids = [f"d{number:03d}" for number in range(count)]
    world.ready(*(world.doc(uid) for uid in uids))
    world.write(*(world.doc(uid, 2) for uid in uids), tell=False)
    return uids


def test_a_rescan_leaves_the_table_answering(world: World) -> None:
    uids = changed_behind(world, 3 * DOCS_PER_TICK)
    world.state.missed = True
    states = []
    for _ in range(10):
        world.tick()
        states.append((world.state.state, world.state.scanning))
        if not world.state.scanning:
            break
    # Several ticks of comparing, all of them with the table answering.
    assert len(states) > 2
    assert {state for state, _ in states} == {"ready"}
    assert states[0][1] and not states[-1][1]
    assert world.generations() == dict.fromkeys(uids, gen(2))


def test_an_epoch_change_rescans_with_the_table_answering(world: World) -> None:
    changed_behind(world, 3 * DOCS_PER_TICK)
    world.epoch = 2
    world.tick()
    assert (world.state.state, world.state.scanning) == ("ready", True)


def test_a_distrusted_set_still_takes_the_table_away(world: World) -> None:
    # The guard stays until it is taken out (spec 11, 5.2 X5).
    changed_behind(world, 3 * DOCS_PER_TICK)
    world.state.distrust()
    world.tick()
    assert world.state.state == "building"
    world.run()
    assert (world.state.state, world.state.scanning) == ("ready", False)
    assert not world.state.distrusted


def test_filling_an_empty_table_is_building(world: World) -> None:
    world.write(
        *(world.doc(f"d{number:03d}") for number in range(3 * DOCS_PER_TICK)),
        tell=False,
    )
    world.tick()
    assert world.state.state == "building"
    # A comparison asked while filling does not make the table answer.
    world.state.missed = True
    world.tick()
    assert world.state.state == "building"
    world.run()
    assert (world.state.state, world.state.scanning) == ("ready", False)


def test_orphans_go_while_the_table_answers(world: World) -> None:
    # A tombstone was written and the process stopped before the chunks
    # hook (M4-12): only the comparison finds the chunks left behind.
    world.ready(world.doc("a"), world.doc("b"))
    world.write(world.gone("a", 2), tell=False)
    assert world.chunk_counts() == {"a": 1, "b": 1}
    world.state.missed = True
    world.tick()
    assert world.state.state == "ready"
    world.run()
    assert world.chunk_counts() == {"b": 1}
    assert (world.state.state, world.state.scanning) == ("ready", False)
