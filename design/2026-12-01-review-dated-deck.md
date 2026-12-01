# Review: dated deck

Status: design, decisions made 2026-12-01, not built. Builds on `review-screen` at `4dc5f2a1` (rounds of 12, USB sync).
Owner: Michael. Kill date of the fork still applies (2027-02-28).

## Problem

Today the X4 gets Repaso's 4-day pool (~45 cards) and shows it as one queue. Two things are wrong
with that:

- **Plugging in is the friction that kills the habit.** 45 cards last two or three evenings. The
  deck needs to last as long as the gap between syncs, ideally two or three weeks.
- **Without a clock, a big deck is a pile.** The X4 can't tell "due today" from "due in ten days", so
  a three-week deck would mean doing three weeks of reviews early, or picking cards at random.
  Grades are also stamped 0, so Lingua thinks every review happened at sync time.

## Decision

**Lingua stays the only scheduler. The X4 learns the date and holds cards back until their day.**

Porting FSRS to the X4 is technically easy (about 3 KB of code, 16 bytes per card on SD). It is
rejected because a second scheduler would disagree with Lingua's. Lingua has two skills per word,
the produce gate, choice cards, and the phone and PWA grading the same items. This keeps the
original spec's rule: the Mac decides what is due.

## How it works

1. **The sync sets the clock.** A new USB command hands the X4 the Mac's time. The firmware passes
   it to the existing `trustedtime::adopt()` (`lib/TrustedTime`). That module already keeps time
   through deep sleep and stores a "never earlier than" floor in the chip's own flash (NVS), so after
   one sync the clock survives sleep, and survives power-off as a lagging floor.
2. **The sync sends a dated deck.** Lingua builds a pool for `HORIZON_DAYS` (default 14). Each card
   gets a fifth column, `due`: the unix time of local midnight on the day it is due. The Mac computes
   that time, so the X4 needs no time zones. The sync sorts the deck by `due`, keeping Lingua's order
   within a day.
3. **The X4 shows today's cards in rounds of 12.** It reads the deck in order, as it does now, and
   stops at the first card whose `due` is later than now: "Done for today. N cards tomorrow." The
   round footer becomes "Round 1 of 2 today".
4. **"Again" cards come back once at the end of the round.** The X4 keeps the file offsets of
   today's "again" cards in RAM (at most 12 × 4 bytes) and shows them again before the round screen.
   Only the first grade is real to Lingua. The repeat grade carries an out-of-date `reps` and comes
   back stale. The repeat is just practice.
   **And once more the next day.** The same offsets are appended to `/review/again.bin` (u32 LE
   offsets after a u32 "day failed" stamp; at most 64 entries, 260 bytes). On the first Review of a
   later day, those cards come first, before that day's cards, and then the file is deleted. Those
   grades are also stale to Lingua: they are practice that fills the gap until the next sync gives
   the card a real date.
5. **Grades carry the real time.** `ReviewActivity` stamps grades with `trustedtime::trustedNow()`
   (0 while the clock is untrusted). The sync already uses a non-zero stamp as-is, and Lingua clamps
   it to the range from the last review to now.

### Without a trusted clock

`trustedNow()` returns 0 when the clock is untrusted: a fresh device, or one that has never been
synced. In that case the X4 behaves exactly as today, showing the whole deck in order in rounds of
12. An old deck without the `due` column behaves the same way. Nothing breaks if either side is
behind.

## Changes

### Firmware (one commit)

| File | Change | Upstream edit? |
|---|---|---|
| `src/network/UsbSerialFileTransfer.cpp` | New subcommand `C` (clock): body is an i64 LE epoch; calls `trustedtime::adopt()` and then `note()`; answers `OK` or `ERR:clock_rejected` | yes, about 15 lines in one `switch` |
| `src/util/ReviewTsv.{h,cpp}` | `Card.due` (u32, 0 = due now) parsed from an optional fifth field | no (ours) |
| `src/activities/review/ReviewActivity.*` | Stop at the first card that is not yet due; count only today's cards; keep the "again" offsets list and requeue those cards at round end; stamp grades with `trustedNow()` | no (ours) |
| (same) | `/review/again.bin` next-day repeats, cleared by the sync with `state.bin` | no (ours) |
| `lib/I18n/translations/english.yaml` | "Done for today", "%lu cards tomorrow", "Round %lu of %lu today" | yes, keys only |

Today the parser stops at four fields and ends the hint at the next tab
(`ReviewTsv.cpp:62`). Current firmware therefore ignores a fifth column, so a dated deck is safe on
the build that is flashed now.

Counting today's cards means parsing the `due` field of each remaining line rather than counting
newlines. A 14-day deck is about 170 cards, around 12 KB. That is one streaming pass with the
existing 512-byte stack buffer, on entering Review only.

### Lingua (`~/lingua`, live service, one commit)

- `GET /api/pool` accepts `days` up to 21 when it also gets `client=x4`. Everyone else keeps the
  current 1..4 limit, so the phone's offline path is unchanged. `build_pool` itself already takes any
  `days`.
- The per-day budget stays at 12 cards, 3 of them new, as on the phone. A 14-day deck is therefore at
  most 168 cards, and new words arrive 3 per day on the days they are scheduled.
- Deploy is the usual Repaso order: back up the database, ff-merge, then run
  `launchctl kickstart -k gui/$UID/com.michael.repaso`.

### Sync (`tools/x4_sync.py`, `tools/x4_usb.py`)

- `X4Usb.set_clock(epoch)` sends the new `C` command. `run_usb` calls it first. On Wi-Fi the X4
  already syncs its clock from an internet time server.
- `lingua_due_cards()` asks for `days=HORIZON_DAYS&client=x4` and turns each card's `day` into the
  local-midnight `due`.
- `due_tsv()` writes the fifth column.
- `run_usb` and `run` also delete `/review/again.bin` with `state.bin` when a new deck goes on.
- Codex writes the tests, as for the earlier changes.

## Known limits (accepted)

- **Short intervals wait for the next sync.** A card graded on the X4 gets its next date only when
  Lingua sees the grade. A new or lapsed word with a 1–3 day interval is not shown again until the
  next sync, so with a 14-day horizon it can be up to two weeks late. The end-of-round and next-day
  repeats soften this; syncing more often removes it.
- **The phone and the X4 can show the same card.** Only the first grade counts; the other comes back
  stale. Picking one device for Spanish reviews avoids the waste.
- **The clock drifts and lags.** Deep sleep runs on the chip's internal RC clock, which may drift.
  After a power-off the floor lags real time. Both make cards appear late, never early. Each sync
  corrects the clock. Measure the drift over one week on the device before relying on it.

## Checks

- **Host:**
  - `ReviewTsv` gtests for the fifth field: missing, valid, out-of-range, or junk.
  - Python tests for `set_clock`, the `due` computation across a DST change, and the sort.
- **Simulator:**
  - A deck spanning yesterday, today and tomorrow, with `due` computed from the host's real time: it
    stops after today's cards. The simulator runs on the host clock: `adopt()` skips
    `settimeofday` under `SIMULATOR`, so its clock can't be set.
  - "Again" cards come back at the end of the round.
  - With no clock it falls back to today's whole-deck behaviour.
- **Device:**
  - Sync over USB and check `trustedNow()` in the log.
  - Review today's rounds, then sleep overnight.
  - The next morning, tomorrow's cards appear without plugging in.
  - The grades in `grades.tsv` carry real times.

## Decisions (Michael, 2026-12-01)

1. **Horizon:** 14 days (`HORIZON_DAYS = 14`, at most 168 cards).
2. **"Again" cards:** repeat at the end of the round **and** once more the next day (`again.bin`).
3. **Phone overlap:** keep both. The first grade wins and duplicates come back stale; no
   device-exclusive mode.
4. **Upstream edit:** yes, add the `C` clock command to `UsbSerialFileTransfer.cpp`.
