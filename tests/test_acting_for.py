"""Naming someone accountable commits them, so it is not taken on say-so.

`accountable` was read from the request with no check: any credential could open
an entry naming the owner accountable and commit them to it. Wild-life's S60 is
the situation — an agent nobody granted authority to opens a conversation about
the principal's task and offers the work on. A credential now carries whom it
may act for, set only by the owner, and a delegate handing on work it holds may
name the accountable it took the work from.
"""

from tests.conftest import AGENT, PAUL, client_as, issue, subject

SARA = "wild-life:person:66666666-6666-6666-6666-666666666666"
HELPER = "wild-life:person:77777777-7777-7777-7777-777777777777"


def _offer(subj: str, delegate: str = SARA, **kw: object) -> dict:
    return {"subject": subj, "delegate": delegate, "terms": "Do it", **kw}


async def test_an_agent_without_a_grant_cannot_name_you_accountable(owner, agent):
    r = await agent.post("/entries", json=_offer(subject(), accountable=PAUL))
    assert r.status_code == 403, r.text
    # Naming itself, or nobody, is its own business.
    r = await agent.post("/entries", json=_offer(subject()))
    assert r.status_code == 201, r.text
    assert r.json()["accountable"] == AGENT


async def test_a_deputy_names_you_accountable_until_the_grant_is_withdrawn(owner):
    made = (await owner.post(
        "/credentials", json={"party": AGENT, "label": "cos", "acts_for": [PAUL]}
    )).json()
    assert made["acts_for"] == [PAUL]

    async with client_as(made["token"]) as cos:
        assert (await cos.get("/me")).json()["acts_for"] == [PAUL]
        r = await cos.post("/entries", json=_offer(subject(), accountable=PAUL))
        assert r.status_code == 201, r.text
        assert r.json()["accountable"] == PAUL and r.json()["requester"] == AGENT

        # It cannot widen its own grant.
        r = await cos.put(f"/credentials/{made['id']}/acts_for", json={"acts_for": [SARA]})
        assert r.status_code == 403

    r = await owner.put(f"/credentials/{made['id']}/acts_for", json={"acts_for": []})
    assert r.status_code == 200 and r.json()["acts_for"] == []
    async with client_as(made["token"]) as cos:
        r = await cos.post("/entries", json=_offer(subject(), accountable=PAUL))
        assert r.status_code == 403, r.text


async def test_handing_on_work_you_hold_keeps_its_accountable(owner):
    """S48: accountability stays where it started, however long the chain."""
    lead = await issue(SARA, "lead")
    subj = subject()
    e = (await owner.post("/entries", json=_offer(subj))).json()

    async with client_as(lead) as sara:
        # Not yet hers: asked is not holding.
        r = await sara.post("/entries", json=_offer(subj, HELPER, accountable=PAUL))
        assert r.status_code == 403, r.text

        await sara.post(f"/entries/{e['id']}/moves", json={"move": "accept"})
        r = await sara.post("/entries", json=_offer(subj, HELPER, accountable=PAUL))
        assert r.status_code == 201, r.text
        assert r.json()["accountable"] == PAUL

        # Holding one thing of yours is not a licence for another.
        r = await sara.post("/entries", json=_offer(subject(), HELPER, accountable=PAUL))
        assert r.status_code == 403, r.text


async def test_a_ticket_carries_its_grant_to_the_credential(owner):
    ticket = (await owner.post(
        "/enrolments", json={"party": AGENT, "label": "cos", "acts_for": [PAUL]}
    )).json()
    async with client_as(ticket["token"]) as newcomer:
        got = (await newcomer.post("/enrol", json={})).json()
    async with client_as(got["token"]) as cos:
        assert (await cos.get("/me")).json()["acts_for"] == [PAUL]
    listed = (await owner.get("/credentials")).json()
    assert [c["acts_for"] for c in listed if c["id"] == got["credential_id"]] == [[PAUL]]
