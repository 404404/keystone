"""Bounded inference ownership across cameras and cancellations."""

import asyncio

import pytest

from keystone.aiport_pipeline import FairInferenceGate


async def test_camera_cannot_overtake_other_waiting_cameras():
    gate = FairInferenceGate(1)
    entered = asyncio.Event()
    release = asyncio.Event()
    order = []

    async def infer(name):
        order.append(name)
        if name == "a1":
            entered.set()
            await release.wait()
        return name

    first = asyncio.create_task(gate.run("a", lambda: infer("a1")))
    await entered.wait()
    rest = [asyncio.create_task(gate.run(camera, lambda name=name: infer(name)))
            for camera, name in (("a", "a2"), ("b", "b1"), ("c", "c1"))]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, *rest)
    await gate.drain()
    assert order[0] == "a1" and order[-1] == "a2"
    assert set(order[1:3]) == {"b1", "c1"}


async def test_cancelled_caller_keeps_native_slot_until_operation_finishes():
    gate = FairInferenceGate(1)
    entered, release = asyncio.Event(), asyncio.Event()
    second_entered = asyncio.Event()

    async def first():
        entered.set()
        await release.wait()

    async def second():
        second_entered.set()

    caller = asyncio.create_task(gate.run("a", first))
    await entered.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    waiting = asyncio.create_task(gate.run("b", second))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not second_entered.is_set()
    release.set()
    await waiting
    await gate.drain()
    assert second_entered.is_set()
