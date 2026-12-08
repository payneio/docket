"""Waiting for an answer in one request: a requester asks, and hears the delivery
without ending its turn and being woken by it."""

import asyncio
import time

from tests.conftest import AGENT, client_as, issue, subject


async def _offer(owner) -> str:
    r = await owner.post("/entries", json={"subject": subject(), "delegate": AGENT, "terms": "q"})
    return r.json()["id"]


async def test_returns_when_the_answer_is_delivered(owner, agent):
    eid = await _offer(owner)

    async def answer() -> None:
        await asyncio.sleep(0.3)
        await agent.post(f"/entries/{eid}/moves", json={"move": "accept"})
        await agent.post(f"/entries/{eid}/moves", json={"move": "deliver", "note": "42"})

    t = time.monotonic()
    task = asyncio.create_task(answer())
    r = await owner.get(f"/entries/{eid}/wait", params={"timeout": 10})
    await task
    assert r.status_code == 200
    e = r.json()
    assert e["state"] == "delivered" and e["moves"][-1]["note"] == "42"
    assert time.monotonic() - t < 3  # woken by the move, not by the timeout


async def test_returns_at_once_if_already_there(owner, agent):
    eid = await _offer(owner)
    await agent.post(f"/entries/{eid}/moves", json={"move": "decline", "note": "no"})
    t = time.monotonic()
    r = await owner.get(f"/entries/{eid}/wait", params={"timeout": 10})
    assert r.json()["state"] == "declined"  # a terminal state ends the wait too
    assert time.monotonic() - t < 1


async def test_times_out_with_the_entry_as_it_stands(owner, agent):
    eid = await _offer(owner)
    r = await owner.get(f"/entries/{eid}/wait", params={"timeout": 0.3})
    assert r.status_code == 200 and r.json()["state"] == "offered"


async def test_other_entries_do_not_end_the_wait(owner, agent):
    eid, other = await _offer(owner), await _offer(owner)

    async def noise() -> None:
        await asyncio.sleep(0.1)
        await agent.post(f"/entries/{other}/moves", json={"move": "accept"})

    task = asyncio.create_task(noise())
    r = await owner.get(f"/entries/{eid}/wait", params={"timeout": 0.6, "until": "accepted"})
    await task
    assert r.json()["state"] == "offered"


async def test_strangers_get_404_and_bad_states_422(owner, agent):
    eid = await _offer(owner)
    async with client_as(await issue("x:stranger:1")) as stranger:
        r = await stranger.get(f"/entries/{eid}/wait", params={"timeout": 0})
        assert r.status_code == 404
    assert (await owner.get(f"/entries/{eid}/wait", params={"until": "done"})).status_code == 422


async def test_an_offer_can_wait_for_its_answer(owner, agent):
    """One call: ask, and hear the answer. The delegate must see the offer while
    the asker is still waiting, so the offer lands before the wait begins."""

    async def answerer() -> None:
        for _ in range(50):
            await asyncio.sleep(0.05)
            r = await agent.get("/entries", params={"party": AGENT, "open_only": True})
            mine = [e for e in r.json() if e["state"] == "offered"]
            if mine:
                eid = mine[0]["id"]
                await agent.post(f"/entries/{eid}/moves", json={"move": "accept"})
                await agent.post(f"/entries/{eid}/moves", json={"move": "deliver", "note": "391"})
                return

    task = asyncio.create_task(answerer())
    t = time.monotonic()
    r = await owner.post(
        "/entries", params={"wait_seconds": 10},
        json={"subject": subject(), "delegate": AGENT, "terms": "17 x 23?"},
    )
    await task
    assert r.status_code == 201
    e = r.json()
    assert e["state"] == "delivered" and e["moves"][-1]["note"] == "391"
    assert time.monotonic() - t < 5
