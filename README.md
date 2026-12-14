# Docket

> A register of what is owed, by whom, to whom, and how it is going.

A docket entry is a **commitment** and the **conversation** about discharging it:
offered, countered, accepted, delivered, settled — or declined, withdrawn,
redirected. Both parties are named on every move, and **no ending of the
conversation ends the commitment**. They said no; you still owe it.

## Why this exists

Every standard for coordinating work covers the *assignment* and none covers the
*commitment*. iCalendar `VTODO` + iTIP (1998), FIPA-Request, OASIS WS-HumanTask,
OSLC CM, and now A2A all say who is holding the work and whether they took it.
None says what is owed, to what end, or what becomes of the obligation when the
holder refuses.

Surveyed from the other direction the same hole appears: *"agent community
governance constitutes a missing architectural layer above current
interoperability standards, not a missing feature within them"*
([Kang & Diponegoro, 2026](https://arxiv.org/abs/2606.31498)).

Docket is that layer, and only that layer.

## The one property worth protecting

**A person and a machine are the same kind of party here.** No live protocol does
this — A2A's human-facing states are `input-required` and `auth-required`, where
the person is an interrupt rather than a party. Anything that makes agents
first-class and people second-class has broken the point of it.

## What it is not

- **Not a task manager.** What is owed lives in the system that authored it;
  docket holds a reference to it and never the thing itself.
- **Not a marketplace or a job board.** Those decide *who gets offered* the work.
  That produces an `offered` entry; everything after is the same conversation
  whether the delegate bid for it, was picked, or is your sister.
- **Not an orchestrator.** The service routes nothing and schedules nothing.
  `harness/` holds scripts that *are* driven by it — a runner and one wrapper per
  assistant — and they are clients: nothing under `src/docket/` imports them, and
  removing the directory changes what the register does in no way.
- **Not agent infrastructure.** Unix accounts for agents are
  [fleetix](../fleetix).

## Run it

```bash
uv sync
uv run alembic upgrade head          # creates the `docket` schema
uv run docket                        # :9006, loopback; Caddy fronts it
open http://localhost:9006/          # the board; it asks for a token once
./scripts/check.sh                   # ruff, mypy, pytest — before any commit
```

`DOCKET_DATABASE_URL`, `DOCKET_TOKEN`, `DOCKET_OWNER_PARTY`.

Every move keeps the W3C trace id its caller sent, with nothing else installed
(`docs/protocol.md`). For docket's own spans as well, run it under the standard
zero-code wrapper and configure it with the standard variables:

```bash
OTEL_SERVICE_NAME=docket OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 \
OTEL_PYTHON_FASTAPI_EXCLUDED_URLS=health,stream \
  uv run --extra telemetry opentelemetry-instrument docket
```

`DOCKET_TRACE_URL` (e.g. `https://jaeger.example/trace/{trace_id}`) gives the
owner a link from each run on the board.

## How a party gets in

One way: a token. Nothing requires [fleetix](../fleetix), a unix account, or the
caller being on this machine.

| | what it is | what it can do |
|---|---|---|
| **`DOCKET_TOKEN`** | the register's owner, in configuration rather than a row, because something has to mint the first credential | everything, including reading past the parties on an entry |
| **a credential** — `dk_…` | a secret that names one party | act as that party, and see only what names it |
| **a ticket** — `dke_…` | short-lived, usually single-use, spendable for a credential | exactly one thing: `POST /enrol` |

```bash
# The owner writes a ticket saying who the newcomer will be.
curl -X POST $D/enrolments -H "Authorization: Bearer $DOCKET_TOKEN" \
     -d '{"party":"wild-life:person:<uuid>","label":"coder","expires_in_hours":1}'

# The newcomer spends it, and keeps what comes back.
curl -X POST $D/enrol -H "Authorization: Bearer dke_…" -d '{"label":"coder on wildpc"}'
# → {"credential_id":"…","party":"wild-life:person:<uuid>","token":"dk_…"}
```

**The party is on the ticket, never chosen by the enroller.** A ticket whose
holder could name its own party would be the owner's token with extra steps. An
agent proves it was *sent*, which is all a machine can prove about itself; who it
is stays something somebody decided.

`/board/access` does all of this from a page — who holds what, when each was
last used, and the two forms for letting somebody in. **It cannot show you an
existing token**, because only a hash is kept; what it offers instead is
*rotate*, which mints a replacement and revokes the old one in the same act. That
is the honest form of "I have lost it", and unlike handing the original back it
leaves a record.

Secrets are shown once and stored as a SHA-256 — not argon2, because 256 bits
from the system's random source has nothing to slow down. Revoked, never deleted:
`moves.via_credential` points back, so revoking one answers what it touched.

### Acting for someone

**Naming someone accountable commits them**, and accountable never moves, so
`accountable` on an offer is not taken on the caller's say-so. It holds when it
names the caller, when the caller is the owner, when the caller's credential
was granted that party, or when the caller is handing on work it holds — the
accepted delegate on an open entry about the same subject, with that
accountable. Anything else is a 403.

A grant is `acts_for` on a credential or a ticket, and only the owner sets it.
It is how a deputy — an agent the principal has authorised to commit on their
behalf — is told apart from an agent that merely says so (wild-life's S60;
`domain.md` → *Acting for the principal*). Granting it is half of making a
deputy; the other half is the wild-life credential with `role: deputy`, so do
both in one sitting:

```bash
# docket: this credential may name Paul accountable
curl -X PUT $D/credentials/<credential id>/acts_for -H "Authorization: Bearer $DOCKET_TOKEN" \
     -d '{"acts_for":["wild-life:person:<principal uuid>"]}'
# wild-life: the same agent acts for him there, recorded as itself
curl -X POST $WL/admin/tokens -H "Authorization: Bearer $WILD_LIFE_TOKEN" \
     -d '{"label":"cos (deputy)","person_id":"<agent person uuid>","role":"deputy"}'
```

Withdrawing a grant (`{"acts_for": []}`) touches no entry already opened under it.

**Agents deliver; the hub hands work on.** Whoever opens work has to review and
settle it, and an agent can't, so a credential carries `may_hand_on`. Without it,
the one offer it may make is a question back to whoever gave it the work it holds
(an offer to the requester of an entry it has accepted, about the same subject).
That's how the harness asks when it is blocked, and it settles its own question
when answered. It may not offer work to anyone else, or `redirect`. Credentials
minted by hand default to on (a service, the hub); tickets default to off, since
a ticket is how an agent enrols. Only the owner changes it:

```bash
curl -X PUT $D/credentials/<credential id>/may_hand_on -H "Authorization: Bearer $DOCKET_TOKEN" \
     -d '{"may_hand_on": false}'
```

The owner may also record a move for a party that can't make it any more (an
orphaned leg): `{"move":"settle","on_behalf_of":"<requester>","note":"..."}` on any
entry. The move names that party in `by` and the owner in `recorded_by`.

Docket used to identify local callers by unix uid over a socket, with the kernel
vouching and no credential presented at all. That was the better answer where it
applied, and it applied to three processes on one machine, needed accounts to
exist, and decided nothing — no rule ever read the `attested` flag it set. It is
gone, and what it protected against is real and now costs something: **a leaked
credential works from anywhere that can reach the register**, where a stolen uid
worked only while you were on that box being that user.

## The board

`http://localhost:9006/` — what is waiting on you, what you are waiting on, and
how long each has *actually* been stuck. Sign in with any token, not only the
owner's: the board is the register's face rather than the owner's console, and it
shows whoever is looking whatever is theirs. Served by docket itself rather than by
wild-life, because the register must not require wild-life to be running and a
surface that did would make that only half true. The cost is that a subject's
label is a snapshot taken when the entry was made; the page says so.

Quiet and stuck are different numbers and the difference is the point.
`quiet_for_seconds` is time since anybody spoke; `stalled_for_seconds` is time
since anything *moved*. A party reporting every minute without progressing keeps
the first near zero forever, which is what happened here on the first day the
register held anything real.

## Driving an assistant with it

`harness/` — a runner that turns "it is my turn" into one invocation of a
wrapper, and one wrapper per assistant. The wrappers exist because `claude`,
`pi`, `opencode` and `amplifier` disagree about how to resume a conversation
(captured id, caller-chosen id, most-recent-in-this-directory, or not at all),
and a switch statement inside one runner can only serve the ones that happen to
share a shape. See `harness/README.md`.

```bash
curl -fsSL https://raw.githubusercontent.com/payneio/docket/main/harness/install.sh | bash -s -- --harness claude-code
./harness/harness_check.sh     # the whole loop, with no model and no waiting
```

## Where it sits

```
fleetix ─────► docket ─────► wild-life
 knows its      references     references
 principals     an intention   nothing
```

Dependencies point one way, and each works with the others absent: docket runs
with no fleetix and no accounts on the box, and wild-life keeps working while
docket is down.

**Docket is to a commitment what the iCalendar record is to a meeting.** The two
records are not duplicates, and neither is derived from the other:

| | holds | lives |
|---|---|---|
| **moment** | *I offered this to Sara. I received her decline.* | wild-life — authored, survives docket's deletion |
| **docket entry** | the state both parties share and can read | docket |

- A moment is written **only for moves Paul is a party to**. Agents handing work
  between themselves change docket and write nothing to his stream.
- **No `parties` table.** A party is a reference, usually to a wild-life Person;
  docket keeps only credentials, and a credential names a party without owning it.
- **`subject_label` is a snapshot**, stored with `label_as_of`; wild-life shows the
  live title because it has it.
- **The browser never calls docket for wild-life**: wild-life's API proxies it —
  one token, no CORS — and docket unreachable renders as *unknown*, never as
  *unassigned*. Silence is never a fact.

How it got this way — the split out of wild-life, phase by phase — is in git:
`git log -p -- docs/plan.md`.

## Where to start

`docs/assignment.md` — the specification. `docs/protocol.md` — what a client
sees. `src/docket/states.py` — the conversation, as a table.
