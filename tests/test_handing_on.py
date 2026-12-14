"""Agents deliver; the hub hands work on (Paul, 2026-12-13).

The one agent-to-agent hand-off in the register (lead-engineer -> coder) sat
delivered and unsettled for ten days, and hr's three questions to finance were
never closed: an agent opens work and cannot review or settle it. A credential
without `may_hand_on` may still ask whoever gave it its work -- the harness's
question loop, which closes itself -- and nothing else. The owner can record a
move for a party that can no longer make it.
"""

from tests.conftest import PAUL, client_as, subject

HUB = "wild-life:person:11111111-1111-1111-1111-111111111111"
LEAD = "wild-life:person:22222222-2222-2222-2222-222222222222"
CODER = "wild-life:person:33333333-3333-3333-3333-333333333333"


def _offer(subj: str, delegate: str, **kw: object) -> dict:
    return {"subject": subj, "delegate": delegate, "terms": "Do it", **kw}


async def _credential(owner, party: str, **kw: object) -> dict:
    r = await owner.post("/credentials", json={"party": party, "label": "t", **kw})
    assert r.status_code == 201, r.text
    return r.json()


async def test_an_agent_cannot_hand_work_to_a_peer(owner):
    lead = await _credential(owner, LEAD, may_hand_on=False)
    async with client_as(lead["token"]) as agent:
        assert (await agent.get("/me")).json()["may_hand_on"] is False
        r = await agent.post("/entries", json=_offer(subject(), CODER))
        assert r.status_code == 403, r.text
        assert "may not hand work on" in r.json()["detail"]


async def test_an_agent_may_ask_whoever_gave_it_the_work(owner):
    hub = await _credential(owner, HUB)
    lead = await _credential(owner, LEAD, may_hand_on=False)
    subj = subject()
    async with client_as(hub["token"]) as cos:
        e = (await cos.post("/entries", json=_offer(subj, LEAD))).json()
    async with client_as(lead["token"]) as agent:
        # Asked, not yet holding: no question rights yet.
        r = await agent.post("/entries", json=_offer(subj, HUB, terms="Which branch?"))
        assert r.status_code == 403, r.text
        await agent.post(f"/entries/{e['id']}/moves", json={"move": "accept"})
        r = await agent.post("/entries", json=_offer(subj, HUB, terms="Which branch?"))
        assert r.status_code == 201, r.text
        # A question about something else, or to someone else, is handing on.
        assert (await agent.post("/entries", json=_offer(subject(), HUB))).status_code == 403
        assert (await agent.post("/entries", json=_offer(subj, CODER))).status_code == 403


async def test_an_agent_cannot_redirect_work_to_a_peer(owner):
    hub = await _credential(owner, HUB)
    lead = await _credential(owner, LEAD, may_hand_on=False)
    async with client_as(hub["token"]) as cos:
        e = (await cos.post("/entries", json=_offer(subject(), LEAD))).json()
    async with client_as(lead["token"]) as agent:
        r = await agent.post(f"/entries/{e['id']}/moves", json={"move": "redirect", "to": CODER})
        assert r.status_code == 403, r.text
        # Saying no, with why, is still its own move to make.
        r = await agent.post(
            f"/entries/{e['id']}/moves", json={"move": "decline", "note": "this is coder's"}
        )
        assert r.status_code == 200, r.text


async def test_the_owner_turns_it_off_and_tickets_start_off(owner):
    made = await _credential(owner, LEAD)
    assert made["may_hand_on"] is True, "minted by hand: a service or the hub"
    r = await owner.put(f"/credentials/{made['id']}/may_hand_on", json={"may_hand_on": False})
    assert r.status_code == 200 and r.json()["may_hand_on"] is False
    async with client_as(made["token"]) as agent:
        assert (await agent.post("/entries", json=_offer(subject(), CODER))).status_code == 403
        # It cannot give itself the right back.
        r = await agent.put(f"/credentials/{made['id']}/may_hand_on", json={"may_hand_on": True})
        assert r.status_code == 403

    ticket = (await owner.post("/enrolments", json={"party": CODER, "label": "coder"})).json()
    async with client_as(ticket["token"]) as newcomer:
        got = (await newcomer.post("/enrol", json={})).json()
    async with client_as(got["token"]) as coder:
        assert (await coder.get("/me")).json()["may_hand_on"] is False


async def test_the_owner_settles_for_a_requester_who_cannot(owner):
    """651a9196: lead-engineer held the requester side and had no way to settle."""
    lead = await _credential(owner, LEAD)
    async with client_as(lead["token"]) as agent:
        e = (await agent.post("/entries", json=_offer(subject(), CODER, accountable=LEAD))).json()
    coder = await _credential(owner, CODER)
    async with client_as(coder["token"]) as c:
        await c.post(f"/entries/{e['id']}/moves", json={"move": "accept"})
        await c.post(f"/entries/{e['id']}/moves", json={"move": "deliver", "note": "built"})

    r = await owner.post(f"/entries/{e['id']}/moves", json={"move": "settle"})
    assert r.status_code == 409, "the owner is not the requester"
    r = await owner.post(
        f"/entries/{e['id']}/moves",
        json={"move": "settle", "on_behalf_of": LEAD, "note": "closed for lead-engineer"},
    )
    assert r.status_code == 200, r.text
    last = r.json()["moves"][-1]
    assert r.json()["state"] == "settled"
    assert last["by"] == LEAD and last["recorded_by"] == PAUL, "the log says who did it"

    # Nobody else gets that reach: a stranger still cannot record a party's move.
    async with client_as(coder["token"]) as c:
        e2 = (await owner.post("/entries", json=_offer(subject(), LEAD))).json()
        r = await c.post(
            f"/entries/{e2['id']}/moves", json={"move": "withdraw", "on_behalf_of": PAUL}
        )
        assert r.status_code in (403, 404), r.text  # it cannot even see the entry
