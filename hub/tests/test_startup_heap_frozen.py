"""F1115, HSB-9 -- a Hub's start-up heap is frozen out of every full garbage collection.

A full collection walks every tracked object on whichever thread triggered it, holding the GIL and
so the event loop. Almost all of a running Hub's objects are what its imports and start-up built:
~265,000, a 60 ms collection idle and 140-200 ms under a retention pass on the operator's copy,
the only loop stalls over 100 ms left in the backlog drive (`history-stays-bounded`, FR-11).

Held at the real `lifespan()`: by the time it yields, what start-up built is frozen.
"""

from __future__ import annotations

import gc

from hub.main import create_app, lifespan


async def test_lifespan_freezes_the_heap_its_start_up_built() -> None:
    gc.unfreeze()  # whatever an earlier test froze is not this start-up's
    assert gc.get_freeze_count() == 0
    built_before = object.__new__(type("BuiltAtStartUp", (), {}))
    try:
        async with lifespan(create_app()):
            frozen = gc.get_freeze_count()
            tracked = len(gc.get_objects())
            assert frozen > 0, "lifespan yielded with nothing frozen"
            # The collector's generations hold only what was made since: the heap is out of them.
            assert frozen > tracked, (frozen, tracked)
            assert not any(o is built_before for o in gc.get_objects())
    finally:
        gc.unfreeze()
