# Spec: clip the outcome note without splitting characters or dropping `needs:` lines

**For:** coder. **Status:** design done, ready to build. **Do not** roll the
harness out to agents after building — that is Paul's assistant's job.

## The line

`harness/runner`, in the per-entry loop (currently line ~268):

```sh
note="$(printf '%s' "$result" | jq -r '.note // empty' | head -c 400)"
```

`$result` is the wrapper's declared outcome JSON. `note` is then posted to the
register by `move "$eid" <verb> "$note"` on every outcome path (deliver,
decline, update, …). The register column is `sa.Text()` — **there is no
server-side length limit**; the 400 is a harness-side convention so a note stays
short enough to read on the board, documented to agents in `harness/AGENTS.md`
as "the note is cut at 400 characters."

## Two defects

### 1. `head -c 400` is a byte cut that can split a UTF-8 character

`head -c` counts bytes. A multi-byte character straddling byte 400 is cut in
half, leaving an invalid trailing byte sequence in the note the register stores.

Reproduction (399 ASCII + `é`, whose two bytes `c3 a9` sit at positions 400–401):

```
$ printf '%saé' ... | jq -r '.note' | head -c 400 | tail -c 3 | xxd
00000000: 6161 c3          aa.          <- lone c3: invalid UTF-8
```

### 2. It silently drops any `needs:` line past byte 400

`needs:` lines are load-bearing: the hub reads every `needs:` line in a delivered
note and opens a child entry from it (see `harness/AGENTS.md` §"Other work is not
yours to hand out"). A `needs:` line that falls past byte 400 — because the note
carried a lot of prose, or several `needs:` lines — is cut off and the tracked
work it names is **lost without a trace**. Agents are told to put `needs:` first
to mitigate this, but the mitigation is advisory and fails silently when it is
not followed or when the `needs:` lines themselves are long.

## Decision

Replace the byte cut with a **codepoint-budget clip that never truncates or drops
a `needs:` line**, implemented as a small helper in `harness/lib.sh` and called
from `harness/runner`. Two guarantees:

1. **No split character.** Clip on Unicode-codepoint boundaries, not bytes. `jq`
   string slicing (`.[0:400]`) operates on codepoints and can never emit a
   partial character — and `jq` is already in this pipeline, so this is the
   natural tool. "400 characters" also matches what `AGENTS.md` already tells
   agents, so this aligns the code with the documented contract.
2. **No dropped `needs:` line.** Every line matching `^[[:space:]]*needs:` is
   kept whole, in its original position, regardless of the budget. Only
   non-`needs:` (prose) lines are trimmed to fit.

Original line order is preserved. The 400 budget is a soft target spent on prose;
`needs:` lines are always kept even when that pushes the total past 400 (losing a
tracked hand-off is far worse than an over-long note).

### Rejected alternatives

- **`cut -c 1-400` / `head -c 400` with a locale** — GNU `cut -c` is byte-based,
  and relying on `LC_*` being a UTF-8 locale in the runner's environment is
  fragile. `jq` codepoint slicing has no such dependency.
- **Truncating but keeping a count of dropped `needs:`** — a count is not the
  work; the hub needs the line itself to open the child entry.
- **Giving prose the full 400 regardless of `needs:` length** — lets a note with
  several `needs:` lines balloon well past 400. Charging `needs:` against the
  budget keeps the common note near 400 while still never dropping a `needs:`.

## Change to make

Edit the **source** files (`harness/lib.sh`, `harness/runner`) — **not**
`harness/install.sh` directly; that is generated (see "Installer" below).

### 1. Add to `harness/lib.sh`

Place near the other small jq helpers (e.g. after `normalise_outcome`). Keep the
`#:` doc-comment style the file uses.

```sh
#: Clip a note to a character budget for the board, without ever splitting a
#: multi-byte character or dropping a `needs:` line. `needs:` lines are
#: load-bearing -- the hub opens a child entry from each one -- so they are kept
#: whole and in place regardless of the budget; only prose is trimmed, and on a
#: codepoint boundary (jq slices Unicode, never bytes). Prints nothing for an
#: empty note, matching the `.note // empty` it replaces.
clip_note() {  # <note-text> [budget=400]
  printf '%s' "$1" | jq -Rrs --argjson b "${2:-400}" '
    def clip($budget):
      (. / "\n") as $lines
      | reduce range(0; $lines|length) as $i ({out:[], used:0, stop:false};
          $lines[$i] as $line
          | if ($line | test("^[[:space:]]*needs:")) then
              {out:(.out + [$line]), used:(.used + ($line|length) + 1), stop:.stop}
            elif .stop or (.used >= $budget) then
              .
            else
              ($budget - .used) as $room
              | if ($line|length) <= $room
                then {out:(.out + [$line]),            used:(.used + ($line|length) + 1), stop:false}
                else {out:(.out + [$line[0:$room]]),   used:$budget,                      stop:true}
                end
            end)
      | .out | join("\n");
    rtrimstr("\n") | clip($b)
  '
}
```

Notes for the implementer:

- `jq -Rrs` reads the whole stdin as one raw string (so embedded newlines are
  preserved), and `-r` prints the result raw. The `rtrimstr("\n")` drops the
  single trailing newline `printf '%s'`… does not add but a here-string would;
  it is harmless and keeps the helper robust to either caller.
- `test("^[[:space:]]*needs:")` is anchored at line start, so the mid-line
  `— needs: $question` that the blocked path appends later in `runner` is not
  matched (and is appended *after* this clip anyway — see below).
- An empty/absent note yields an empty string → `clip` returns `""` → prints
  nothing, same observable result as the old `.note // empty`.

### 2. Change `harness/runner`

Replace the clip line with a call to the helper:

```sh
note="$(clip_note "$(printf '%s' "$result" | jq -r '.note // empty')")"
```

`runner` already sources `lib.sh` (`. "$HERE/lib.sh"` near the top), so
`clip_note` is in scope. Nothing else on the note paths changes: the verifier
override (`note="said it was finished; …"`) and the blocked-path suffix
(`${question:+ — needs: $question}`) run after this and are unaffected — the
suffix is a question echo, intentionally not clipped.

## Constraints you must honor

1. **`harness/harness_check.sh` must stay green.** Run `./harness/harness_check.sh`
   — it must print `PASS`. The existing cases exercise every outcome path with
   the `echo` wrapper; none of them pass a >400-char note, so they keep passing
   unchanged.

2. **Regenerate the installer.** `harness/install.sh` embeds `lib.sh` and
   `runner` verbatim. After editing the sources, run `./harness/build-installer`
   to regenerate it. `scripts/check.sh` fails if `install.sh` is stale
   (`== installer is current`), so an un-regenerated installer blocks the
   commit. Do **not** hand-edit `install.sh`.

3. **Full check before you call it done:** run `./scripts/check.sh` and confirm
   `All checks passed.` (ruff/mypy/pytest are unaffected by a bash-only change,
   but the script also runs installer-freshness, `harness_check.sh`, and
   `installed_check.sh` end to end.)

## Recommended (not required): a test that proves the guarantees

The two defects are currently untested. Adding one case to
`harness/harness_check.sh` would lock the fix in. Suggested shape, using the
`echo` wrapper via `HARNESS_ECHO_NOTE` if available, or a small inline wrapper
that emits a crafted note, then asserting on `lastnote`:

- a note of ~450 prose chars ending in a `needs:` line → the delivered note still
  contains that `needs:` line in full;
- a note whose 400th byte is mid-character → the delivered note is valid UTF-8
  (e.g. `printf '%s' "$(lastnote …)" | iconv -f utf-8 -t utf-8 >/dev/null`).

Keep any new case consistent with the file's existing `ok`/`bad` idiom. If the
`echo` wrapper has no note-injection hook, either add one (small, in
`harness/wrappers/echo`) or use an inline carrier wrapper like the ones already
in the script (`$HARNESS_STATE/carrier`). This is a nice-to-have; the hard gates
are items 1–3 above.

## Evidence this design works

The reference `clip_note` filter was run against `jq 1.8.1` on these cases, all
passing: short note unchanged; `needs:` line after 450 prose chars preserved;
multi-byte char at the boundary kept whole (`c3 a9`, not a lone `c3`); AGENTS.md
shape (two `needs:` lines first, long prose) keeps both `needs:`; empty note →
empty; two `needs:` lines totalling >400 both kept.
