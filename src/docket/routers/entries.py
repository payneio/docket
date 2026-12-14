"""The register, and the moves that change it.

Nothing but HTTP happens here: what a move *means* is in ``docket.service``, so
that the board and this router cannot come to disagree about it.
"""

import asyncio
import contextlib
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from docket import events, service, states
from docket.auth import Identity, current_identity, identity_held_briefly
from docket.db.session import AsyncSessionLocal, get_session
from docket.models.entries import Entry
from docket.schemas.entries import EntryRead, MoveCreate, OfferCreate
from docket.states import STATES, TERMINAL

router = APIRouter(prefix="/entries", tags=["entries"])

#: Longest a caller may wait in one request. Long enough for a quick delegated
#: answer (a question an agent looks up and delivers), short enough that a caller
#: notices a dead link and that no proxy idles the request out.
WAIT_MAX_SECONDS = 120.0


def _http(exc: service.Rejected) -> HTTPException:
    return HTTPException(exc.status_code, detail=exc.detail)


@router.post(
    "", response_model=EntryRead, status_code=status.HTTP_201_CREATED,
    operation_id="docket_offer",
)
async def offer(
    payload: OfferCreate,
    wait_seconds: float = Query(
        0, ge=0, le=WAIT_MAX_SECONDS,
        description="wait up to this long for the delegate to deliver (or end it), and "
        "return the entry as it then stands: ask a quick question and hear the "
        "answer in one call",
    ),
    session: AsyncSession = Depends(get_session),
    identity: Identity = Depends(current_identity),
) -> EntryRead:
    """Ask someone to discharge something. The offer *is* the entry's creation."""
    if not wait_seconds:
        try:
            entry = await service.offer(session, payload, identity)
        except service.Rejected as exc:
            raise _http(exc) from None
        return service.read_entry(entry, identity.party)
    with events.broker.subscribe() as queue:
        try:
            entry = await service.offer(session, payload, identity)
        except service.Rejected as exc:
            raise _http(exc) from None
        # The delegate can't answer an offer that hasn't landed, and the session
        # dependency would only commit (and announce it) after we return: land
        # it now. The dependency's own commit then has nothing left to do.
        await session.commit()
        events.publish_staged(session)
        return await _wait(entry.id, _wanted("delivered"), wait_seconds, identity, queue)


@router.get("", response_model=list[EntryRead], operation_id="docket_entries")
async def list_entries(
    session: AsyncSession = Depends(get_session),
    identity: Identity = Depends(current_identity),
    party: str | None = Query(None, description="entries where this URI is requester or delegate"),
    accountable: str | None = Query(
        None, description="entries this URI answers for, though it is not in them"
    ),
    subject: str | None = Query(None),
    parent_id: uuid.UUID | None = Query(None, description="the children of a redirected entry"),
    open_only: bool = Query(True, description="exclude ended conversations"),
    turn: str | None = Query(None, description="'requester' | 'delegate' | 'mine'"),
    stalled_over: float | None = Query(
        None, ge=0, description="seconds since the state last changed — the S21 filter"
    ),
    blocked: bool | None = Query(None, description="waiting on another entry that is still open"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> list[EntryRead]:
    """Entries you are a party to. The owner of the register sees all of them;
    nobody else sees a conversation they are not named on.

    ``turn`` and ``stalled_over`` are folded from the move log rather than read
    off a column, so they are filtered after the query rather than in it. That
    costs a page of rows and buys the thing this register exists for: neither
    number can be stale, because neither is ever written down.
    """
    stmt = service.scope(select(Entry), identity)
    if party:
        stmt = stmt.where((Entry.requester == party) | (Entry.delegate == party))
    if accountable:
        stmt = stmt.where(Entry.accountable == accountable)
    if subject:
        stmt = stmt.where(Entry.subject == subject)
    if parent_id:
        stmt = stmt.where(Entry.parent_id == parent_id)
    if open_only:
        stmt = stmt.where(Entry.state.notin_(tuple(states.TERMINAL)))
    stmt = stmt.order_by(Entry.updated_at.desc()).limit(limit).offset(offset)

    rows = list((await session.execute(stmt)).scalars().all())
    blockers = await service.open_blockers(session, rows)
    read = [service.read_entry(e, identity.party, blockers) for e in rows]

    if turn:
        wanted = turn
        if turn == "mine":
            read = [r for r in read if r.whose_turn is not None and r.whose_turn == r.your_role]
        else:
            read = [r for r in read if r.whose_turn == wanted]
    if stalled_over is not None:
        read = [
            r for r in read
            if r.stalled_for_seconds is not None and r.stalled_for_seconds >= stalled_over
        ]
    if blocked is not None:
        read = [r for r in read if r.is_blocked is blocked]
    return read


@router.get("/{entry_id}", response_model=EntryRead, operation_id="docket_entry")
async def get_entry(
    entry_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    identity: Identity = Depends(current_identity),
) -> EntryRead:
    entry = await session.get(Entry, entry_id)
    # 404 and not 403: telling a stranger that an entry exists but is not theirs
    # tells them somebody owes somebody something, which is the fact the
    # register holds. There is nothing left to protect after that.
    if entry is None or not service.may_read(entry, identity):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Not found")
    return service.read_entry(entry, identity.party, await service.open_blockers(session, [entry]))


def _wanted(until: str) -> set[str]:
    wanted = {s.strip() for s in until.split(",") if s.strip()} | set(TERMINAL)
    bad = wanted - set(STATES)
    if bad:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"unknown states: {sorted(bad)}")
    return wanted


async def _read(entry_id: uuid.UUID, identity: Identity) -> EntryRead:
    async with AsyncSessionLocal() as s:
        entry = await s.get(Entry, entry_id)
        if entry is None or not service.may_read(entry, identity):
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Not found")
        blockers = await service.open_blockers(s, [entry])
        return service.read_entry(entry, identity.party, blockers)


async def _wait(
    entry_id: uuid.UUID,
    wanted: set[str],
    timeout: float,
    identity: Identity,
    queue: asyncio.Queue[events.Event] | None = None,
) -> EntryRead:
    """The entry once it reaches a wanted state, or as it stands at the deadline.
    Reads in short sessions of its own and holds none while it waits."""
    with contextlib.ExitStack() as stack:
        if queue is None:
            # Subscribed before the first read, so a move between the two is
            # queued rather than missed.
            queue = stack.enter_context(events.broker.subscribe())
        current = await _read(entry_id, identity)
        deadline = time.monotonic() + timeout
        while current.state not in wanted:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                event = await asyncio.wait_for(queue.get(), timeout=left)
            except TimeoutError:
                break
            if event.entry_id == entry_id:
                current = await _read(entry_id, identity)
        return current


@router.get("/{entry_id}/wait", response_model=EntryRead, operation_id="docket_wait")
async def wait_for_entry(
    entry_id: uuid.UUID,
    until: str = Query(
        "delivered",
        description="comma-separated states to wait for; any terminal state also ends the wait",
    ),
    timeout: float = Query(60.0, ge=0, le=WAIT_MAX_SECONDS),
    identity: Identity = Depends(identity_held_briefly),
) -> EntryRead:
    """The entry, once it reaches one of `until` (or ends), or as it stands when
    `timeout` seconds pass. Lets a requester ask and hear the answer in one turn,
    instead of ending its turn and being woken by the delivery.

    A read, like the stream it is built on: it routes nothing. It reads in short
    sessions of its own and holds none while it waits -- the caller's identity
    included (`identity_held_briefly`) -- so a waiting caller costs the register
    a queue and nothing else.
    """
    return await _wait(entry_id, _wanted(until), timeout, identity)


@router.post("/{entry_id}/moves", response_model=EntryRead, operation_id="docket_move")
async def make_move(
    entry_id: uuid.UUID,
    payload: MoveCreate,
    session: AsyncSession = Depends(get_session),
    identity: Identity = Depends(current_identity),
) -> EntryRead:
    """Advance the conversation.

    Refusals are 409, not 400: the request is well formed and the caller may be
    entitled to make this move later. "You cannot deliver something you have not
    accepted" is a fact about where the conversation stands, not a malformed
    request.
    """
    # Locked for the length of the transaction. Without it two movers each read
    # the state, each decide their move is legal, and each write `max(seq) + 1`:
    # either they collide on ix_moves_entry_seq -- a 500, where the honest answer
    # is 409 -- or one party's state write disappears under the other's. Three
    # writers make this reachable rather than theoretical: two agents on a timer
    # and a person at the board.
    entry = await session.get(Entry, entry_id, with_for_update=True)
    if entry is None or not service.may_read(entry, identity):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Not found")
    try:
        entry = await service.apply_move(session, entry, payload, identity)
    except service.Rejected as exc:
        raise _http(exc) from None
    return service.read_entry(entry, identity.party, await service.open_blockers(session, [entry]))


@router.delete("/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
async def erase(
    entry_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    identity: Identity = Depends(current_identity),
) -> None:
    """Remove an entry that should never have existed.

    **This is not how a conversation ends.** Ending one is a move -- settle,
    decline, withdraw -- and those stay, because the history is the point. This
    is for an entry created in error, and for tests, which otherwise leave
    fictions in a live register.

    Owner only, and it takes the moves with it: a move belongs to its entry, and
    half-deleting would leave a log about a conversation nobody can read.
    """
    if not identity.is_operator:
        # The flag, not the carrier. `via == "bearer"` meant "the owner" only
        # while the owner's token was the only token; a credential arrives in
        # the same header and must not inherit this.
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="a party ends a conversation with a move, not by erasing it",
        )
    entry = await session.get(Entry, entry_id)
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Not found")
    await session.delete(entry)
