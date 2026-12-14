"""What a move does, and what an entry looks like once you have read it.

Extracted from the router so there is one implementation rather than one per
caller. The board posts HTML forms and wild-life posts JSON; both arrive here.
This is the argument ``states.moves_available`` already makes about the
transition table, applied a level up: two paths to one rule is how the two come
to disagree, and the disagreement is always discovered from the outside.

The rest of this module is the *derived* half of an entry — whose turn it is,
how long it has actually been stuck, whether the thing it is waiting on has
happened. None of it is stored. A register that wrote these down would be a
register whose facts could go stale without anybody moving anything, which is
the failure the whole design is arranged against.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from docket import events, states, tracing
from docket.auth import Identity
from docket.models.entries import Entry, Move
from docket.schemas.entries import EntryRead, MoveCreate, OfferCreate


class Rejected(Exception):
    """The register will not take this, and the status a caller should see.

    One exception rather than several because the callers are different shapes —
    a JSON router raises HTTPException, the board re-renders the page with the
    reason on it — and both need the same three facts: it failed, why, and how
    loudly.
    """

    def __init__(self, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


#: Whose move it is, before anything anybody said is taken into account.
#: Terminal states are absent: nobody's turn, because there is no turn left.
TURN_BY_STATE: dict[str, str] = {
    "offered": "delegate",
    "countered": "requester",
    "accepted": "delegate",
    "delivered": "requester",
}


# --- reading ---------------------------------------------------------------


def role_of(entry: Entry, party: str) -> str | None:
    """The caller's relation to this entry.

    Being *accountable* is not a role here and gets no moves. Accountability is
    who answers for the outcome, not who is in the conversation — conflating them
    is how a delegator ends up able to accept on someone else's behalf.
    """
    if party == entry.requester:
        return "requester"
    if entry.delegate is not None and party == entry.delegate:
        return "delegate"
    return None


def may_read(entry: Entry, identity: Identity) -> bool:
    """Whether this caller may see this entry at all.

    Being accountable reads and still does not move. The two questions are
    different: answering for an outcome you cannot see is not accountability,
    and being able to see a conversation is not being in it. ``role_of`` stays
    the narrower answer, and it is the one the transition table is asked.
    """
    if identity.is_operator:
        return True
    return identity.party in (entry.requester, entry.delegate, entry.accountable)


def scope(stmt: Select[tuple[Entry]], identity: Identity) -> Select[tuple[Entry]]:
    """``may_read`` pushed into SQL, so a listing does not read the whole
    register and then throw most of it away."""
    if identity.is_operator:
        return stmt
    return stmt.where(
        (Entry.requester == identity.party)
        | (Entry.delegate == identity.party)
        | (Entry.accountable == identity.party)
    )


@dataclass(frozen=True)
class Progress:
    """How far the conversation has actually got, as against how recently
    somebody spoke about it."""

    #: The last move that changed the state. The offer counts: it created one.
    at: datetime | None
    #: Moves since then, all of which are `update` by construction — no other
    #: move can leave the state where it was.
    updates_since: int


def progress(entry: Entry) -> Progress:
    at: datetime | None = None
    since = 0
    for m in entry.moves:
        if m.from_state != m.to_state:
            at, since = m.at, 0
        else:
            since += 1
    return Progress(at=at, updates_since=since)


def whose_turn(entry: Entry) -> str | None:
    """Which party the conversation is waiting on, or ``None`` if it has ended.

    The state says whose move it is. One thing overrides it: **a party that has
    just spoken is waiting, not stalling.** If the last move was an ``update`` by
    the very party whose turn it was, the ball is in the other court until they
    answer.

    That rule was written first in `fleetix/agent/docket.sh`, in a client, after
    an agent re-ran an accepted task every minute and posted an identical update
    each time — six model calls in six minutes to say the same thing. A rule that
    keeps the register honest cannot live in one client, because the next client
    will not have it. So it lives here, and it is *reported* rather than
    enforced: a party with something to say must always be able to say it, which
    is the entire reason `update` exists.
    """
    turn = TURN_BY_STATE.get(entry.state)
    if turn is None or not entry.moves:
        return turn
    last = entry.moves[-1]
    if last.move in states.STATE_PRESERVING and role_of(entry, last.by) == turn:
        return "delegate" if turn == "requester" else "requester"
    return turn


async def open_blockers(session: AsyncSession, entries: list[Entry]) -> set[uuid.UUID]:
    """Of the entries named by ``blocked_on``, the ones still open.

    One query for a whole listing rather than one per row. Whether a block still
    binds is derived for the same reason staleness is: nobody remembers to clear
    a flag, and a blockage that outlives its cause is worse than no record of it.
    """
    ids = {e.blocked_on for e in entries if e.blocked_on is not None}
    if not ids:
        return set()
    rows = await session.execute(
        select(Entry.id).where(
            Entry.id.in_(ids), Entry.state.notin_(tuple(states.TERMINAL))
        )
    )
    return set(rows.scalars())


def read_entry(entry: Entry, party: str, blockers: set[uuid.UUID] | None = None) -> EntryRead:
    role = role_of(entry, party)
    now = datetime.now(UTC)
    last = max((m.at for m in entry.moves), default=None)
    made = progress(entry)
    return EntryRead(
        **{c.name: getattr(entry, c.name) for c in entry.__table__.columns},
        moves=list(entry.moves),
        is_open=entry.state not in states.TERMINAL,
        quiet_for_seconds=(now - last).total_seconds() if last else None,
        last_progress_at=made.at,
        stalled_for_seconds=(now - made.at).total_seconds() if made.at else None,
        updates_since_progress=made.updates_since,
        whose_turn=whose_turn(entry),
        is_blocked=entry.blocked_on is not None and entry.blocked_on in (blockers or set()),
        available_moves=states.moves_available(entry.state, role),
        your_role=role,
    )


# --- writing ---------------------------------------------------------------


async def _next_seq(session: AsyncSession, entry_id: uuid.UUID) -> int:
    current = await session.scalar(select(Move.seq).where(Move.entry_id == entry_id)
                                   .order_by(Move.seq.desc()).limit(1))
    return (current or 0) + 1


async def _record(
    session: AsyncSession, entry: Entry, move: str, *, by: str, identity: Identity,
    before: str | None, after: str, note: str | None,
) -> Move:
    """Write the move down. Returns it so the caller can stage a stream event
    once the entry is in its final shape — the id is assigned at flush, and the
    event must describe the entry as it ended up, not as it was mid-move."""
    trace_id, span_id = tracing.current_ids()
    row = Move(
            entry_id=entry.id,
            seq=await _next_seq(session, entry.id),
            at=datetime.now(UTC),
            by=by,
            recorded_by=identity.party,
            # Which credential did it, so that revoking one answers "and what
            # did it touch". Null when the owner's own token made the move.
            via_credential=identity.credential_id,
            move=move,
            from_state=before,
            to_state=after,
            note=note,
            trace_id=trace_id,
            span_id=span_id,
    )
    session.add(row)
    tracing.annotate(entry.id, move, identity.party, after)
    return row


async def _resolve_blocker(
    session: AsyncSession, entry: Entry, blocked_on: uuid.UUID, identity: Identity
) -> None:
    if blocked_on == entry.id:
        raise Rejected("an entry cannot be waiting on itself")
    other = await session.get(Entry, blocked_on)
    if other is None or not may_read(other, identity):
        raise Rejected("no such entry to be blocked on", 404)
    entry.blocked_on = blocked_on


async def may_name_accountable(
    session: AsyncSession, identity: Identity, accountable: str, subject: str
) -> bool:
    """Whether this caller may open an entry that commits ``accountable``.

    Naming someone accountable is committing them, and it never moves again,
    so it is not taken from the request on its say-so. Four ways it holds:

    - it is the caller itself;
    - the caller is the register's owner;
    - the caller's credential was granted it — a deputy, acting for whoever
      the owner said it may act for;
    - the caller is handing on work it holds: it is the delegate on an open,
      accepted entry about the same subject, and that entry's accountable is
      the one named. Accountability stays where it started down a chain, and
      this is the register's own record, not the caller's claim.
    """
    if accountable == identity.party or identity.is_operator:
        return True
    if accountable in identity.acts_for:
        return True
    held = await session.scalar(
        select(Entry.id)
        .where(
            Entry.subject == subject,
            Entry.delegate == identity.party,
            Entry.accountable == accountable,
            Entry.state == "accepted",
        )
        .limit(1)
    )
    return held is not None


HAND_ON_REFUSED = (
    "{party} may not hand work on: it delivers what it is asked for, and the party"
    " that opens work has to review and settle it. Ask whoever gave you this work"
    " -- an offer back to them about the same subject -- or say on the entry you"
    " hold what else is needed."
)


async def is_question_up_the_chain(
    session: AsyncSession, identity: Identity, delegate: str, subject: str
) -> bool:
    """Is this offer a question to whoever gave the caller its work?

    The one offer a credential without `may_hand_on` may make: to the requester
    of an open entry the caller has accepted, about the same subject. The
    harness asks this way when it is blocked, and settles the question itself
    when it is answered, so it never leaves an entry nobody closes.
    """
    held = await session.scalar(
        select(Entry.id)
        .where(
            Entry.subject == subject,
            Entry.delegate == identity.party,
            Entry.requester == delegate,
            Entry.state == "accepted",
        )
        .limit(1)
    )
    return held is not None


async def offer(session: AsyncSession, payload: OfferCreate, identity: Identity) -> Entry:
    """Ask someone to discharge something. The offer *is* the entry's creation."""
    if payload.delegate == identity.party:
        # Something you owe yourself is an intention, and intentions live in the
        # system that authored them. The split from wild-life found 443 of 446 wild-life
        # assignments were Paul to Paul, which is what this being expressible
        # costs: a register full of rows that say nothing about anybody.
        raise Rejected("a self-offer is not an offer; that is an intention, not an assignment")
    if not (identity.is_operator or identity.may_hand_on) and not await is_question_up_the_chain(
        session, identity, payload.delegate, payload.subject
    ):
        # 2026-12-13: the one agent-to-agent hand-off in the register sat
        # delivered and unsettled for ten days, and hr's three questions to
        # finance were never closed. An agent cannot review and settle what it
        # opens; the hub can. So agents ask up the chain, and the hub hands on.
        raise Rejected(HAND_ON_REFUSED.format(party=identity.party), 403)
    accountable = payload.accountable or identity.party
    if not await may_name_accountable(session, identity, accountable, payload.subject):
        raise Rejected(
            f"{identity.party} may not name {accountable} accountable: that needs a grant"
            " from the owner, or an entry about this subject you have accepted from them",
            403,
        )
    after = states.apply(None, "offer", "requester")  # the caller is the requester by definition
    entry = Entry(
        subject=payload.subject,
        subject_label=payload.subject_label,
        label_as_of=datetime.now(UTC) if payload.subject_label else None,
        requester=identity.party,
        delegate=payload.delegate,
        accountable=accountable,
        state=after,
        terms=payload.terms,
        expected_by=payload.expected_by,
        external_ref=payload.external_ref,
    )
    session.add(entry)
    await session.flush()
    move = await _record(session, entry, "offer", by=identity.party, identity=identity,
                         before=None, after=after, note=payload.note)
    await session.flush()
    await session.refresh(entry)
    events.stage(session, events.from_move(entry, move))
    return entry


async def apply_move(
    session: AsyncSession, entry: Entry, payload: MoveCreate, identity: Identity
) -> Entry:
    """Advance the conversation. ``entry`` must already be locked by the caller."""
    # Whose move is this? Normally the caller's. A party may also write down the
    # other party's move -- somebody with no account here cannot make it
    # themselves, and "Sara declined" has to be recordable or the register can
    # only describe people who use it.
    mover = identity.party
    if payload.on_behalf_of and payload.on_behalf_of != identity.party:
        # The owner may too, on any entry: the way out when a party can no
        # longer make its own move (an agent without a credential in reach, a
        # leg orphaned by a retired agent). The move names the party it is
        # for, and `recorded_by` names the owner, so the log says who did it.
        if role_of(entry, identity.party) is None and not identity.is_operator:
            raise Rejected("only a party to this entry may record the other party's move", 403)
        mover = payload.on_behalf_of

    before = entry.state
    try:
        after = states.apply(before, payload.move, role_of(entry, mover))
    except states.Refused as exc:
        # 409 and not 400: the request is well formed and the caller may be
        # entitled to make this move later. "You cannot deliver something you
        # have not accepted" is a fact about where the conversation stands.
        raise Rejected(str(exc), 409) from None

    if payload.move == "redirect":
        if not (identity.is_operator or identity.may_hand_on):
            # A redirect makes the mover the requester of the child: handing on.
            raise Rejected(HAND_ON_REFUSED.format(party=identity.party), 403)
        if not payload.to:
            raise Rejected("redirect needs `to`")
        if payload.to == mover:
            # The child would be an offer to yourself, which `offer` refuses for
            # the same reason. Handing work to yourself is not handing it on.
            raise Rejected("cannot redirect to yourself")
    if payload.terms is not None:
        entry.terms = payload.terms
    if payload.expected_by is not None:
        entry.expected_by = payload.expected_by
    if payload.blocked_on is not None:
        await _resolve_blocker(session, entry, payload.blocked_on, identity)

    entry.state = after
    move = await _record(session, entry, payload.move, by=mover, identity=identity,
                  before=before, after=after, note=payload.note)

    child: tuple[Entry, Move] | None = None
    if payload.move == "redirect":
        # The chain: whoever is handing it on becomes the requester of the child,
        # and **accountable does not move** — that is the rule delegation exists
        # to keep, and it is why this is copied rather than reassigned.
        offered = Entry(
            subject=entry.subject,
            subject_label=entry.subject_label,
            label_as_of=entry.label_as_of,
            requester=mover,
            delegate=payload.to,
            accountable=entry.accountable,
            state=states.apply(None, "offer", "requester"),
            terms=payload.terms or entry.terms,
            expected_by=entry.expected_by,
            parent_id=entry.id,
        )
        session.add(offered)
        await session.flush()
        # The child is an offer like any other, so it opens with one. It used to
        # open with nothing: no move in its log, and no event -- the event below
        # describes the parent, whose parties do not include the new delegate,
        # so the one party who now owes something was never told. A redirect
        # was the only way to be offered work without hearing about it.
        child = (offered, await _record(
            session, offered, "offer", by=mover, identity=identity,
            before=None, after=offered.state, note=None,
        ))

    await session.flush()
    await session.refresh(entry)
    events.stage(session, events.from_move(entry, move))
    if child is not None:
        await session.refresh(child[0])
        events.stage(session, events.from_move(*child))
    return entry


async def recent_moves(
    session: AsyncSession, identity: Identity, limit: int = 100
) -> list[tuple[Move, Entry]]:
    """Everything that has happened lately, newest first.

    The register is append-only and every move is dated, so a stream is the
    shape the data already has -- what was missing was anywhere to read it. The
    per-entry log answers "how did this go"; this answers "what happened today",
    which is a different question and the one you ask when several parties are
    working at once.

    Scoped like everything else: the owner sees all of it, and nobody else sees
    a move on a conversation they are not named on.
    """
    stmt = (
        select(Move, Entry)
        .join(Entry, Move.entry_id == Entry.id)
        .order_by(Move.at.desc())
        .limit(limit)
    )
    if not identity.is_operator:
        stmt = stmt.where(
            (Entry.requester == identity.party)
            | (Entry.delegate == identity.party)
            | (Entry.accountable == identity.party)
        )
    return [(m, e) for m, e in (await session.execute(stmt)).all()]


@dataclass(frozen=True)
class Run:
    """Moves that were made together: one harness pass, one cos turn, one
    request. A move whose caller sent no trace context is a run of one, because
    nothing says what it was made alongside."""

    trace_id: str | None
    #: Newest first, like the listing it was cut from.
    moves: list[tuple[Move, Entry]]

    @property
    def entries(self) -> int:
        return len({e.id for _, e in self.moves})


def runs(moves: list[tuple[Move, Entry]]) -> list[Run]:
    """Group a listing by run, in the order each run last moved.

    Grouped across the whole listing rather than only where moves sit together,
    because two parties working at once interleave, and a run split in two by
    somebody else's move is still one run.
    """
    grouped: dict[str, Run] = {}
    out: list[Run] = []
    for m, e in moves:
        if m.trace_id is None:
            out.append(Run(trace_id=None, moves=[(m, e)]))
        elif m.trace_id in grouped:
            grouped[m.trace_id].moves.append((m, e))
        else:
            grouped[m.trace_id] = Run(trace_id=m.trace_id, moves=[(m, e)])
            out.append(grouped[m.trace_id])
    return out


async def same_run(
    session: AsyncSession, entry: Entry, identity: Identity
) -> dict[str, list[Entry]]:
    """For each run that moved this entry, the other entries it moved.

    This is the question the activity page could not answer: coder accepted
    *and* opened a question *and* updated, all in one pass, and the three moves
    sat on three pages with nothing joining them. Scoped like every other read:
    an entry you may not see is not listed, even as a neighbour.
    """
    ids = {m.trace_id for m in entry.moves if m.trace_id}
    if not ids:
        return {}
    stmt = scope(
        select(Entry).join(Move, Move.entry_id == Entry.id)
        .where(Move.trace_id.in_(ids), Entry.id != entry.id),
        identity,
    ).add_columns(Move.trace_id).distinct()
    found: dict[str, list[Entry]] = {}
    for other, trace_id in (await session.execute(stmt)).all():
        found.setdefault(trace_id, []).append(other)
    return found


async def ended(session: AsyncSession, identity: Identity, limit: int = 12) -> list[Entry]:
    """Conversations that have finished, most recently first.

    They were invisible: the board asked for open entries only, so anything
    settled, declined or withdrawn left the page entirely and there was nowhere
    to see what you finished last week. **An ended conversation is not an ended
    commitment** -- that is the register's first rule -- so hiding them was also
    hiding the cases where something is still owed and nobody is holding it.
    """
    rows = await session.execute(
        scope(select(Entry), identity)
        .where(Entry.state.in_(tuple(states.TERMINAL)))
        .order_by(Entry.updated_at.desc())
        .limit(limit)
    )
    return list(rows.scalars().all())
