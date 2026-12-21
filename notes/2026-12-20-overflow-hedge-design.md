# Overflow hedge: design walk-through, not built

Status: a proposal. Nothing here is implemented. It records what a hedge
between the primary queue and Boat would need, so the decision to build it can
rest on the cases below instead of on memory.

## Why this came up

On 2026-12-19 seven overflow claims ended "Timed out waiting for a Boat VM. No
tests ran." A claim took effect late in the job's OVH queue bound and the relay
gave up at that bound, with 4 to 227 s left. The broker starts a Pandora VM only
when CI leaves room, and took 10 to 134 s to dispatch the attempts that ran that
day, 555 s in one CI burst. PR #289 gives a claimed attempt its own dispatch
wait, counted from the claim (`dispatch_seconds`, default 300).

That fix keeps the claim sticky. A claimed job leaves the OVH queue for good,
so if OVH frees a slot ten seconds after the claim, the job still waits for the
broker. A hedge would keep the job in the OVH queue until the broker dispatches
it, and take whichever comes first.

## What is true today

* `claim_if_eligible` (`pandora/engine/overflow.py`) runs under the admission
  gate, does no I/O, and sets `destination='boat', state='admitted'` in one
  ledger update. From then on `Scheduler.admit` answers `destination` for the
  row, the row holds no OVH memory, and it is not in the OVH queue.
* The relay (`overflow.supervise`) uploads the packet, polls the broker, and
  alone may finish the row. A ledger trigger, `overflow_requires_settlement`,
  refuses any other writer, which is what stops a stale engine bundle's
  reconciler from closing a Boat row as supervisor-gone.
* The broker (`eichler_compute/pandora.py`) holds an attempt as `waiting`
  until its tick finds no uncovered CI demand and free capacity, then sets
  `submitted` with a deadline and submits the lease. Tick, cancel and every
  primary request take the same broker lock, so a cancel and a dispatch of one
  attempt cannot interleave.
* The broker's `cancel` is unconditional. On a `waiting` attempt it writes a
  `canceled` tombstone and nothing ran. On a `submitted` attempt it moves to
  `canceling` and stops the lease, so the Boat task is killed.
* The identity tombstone is permanent. A run that was canceled can never be
  submitted to the broker again.

## The proposal: offer, then commit

Split today's claim in two.

1. **Offer.** Under the gate, with no I/O: the row stays `queued` with no
   destination, and records `overflow_offer_at`, the pinned policy and the
   frozen limits, as the claim does now. The relay starts and uploads the
   packet. The row keeps its place in the OVH queue. An offer counts against
   `max_claims`.
2. **Commit.** The relay sees `dispatched: true`. Under the gate, if the row
   is still `queued`, it sets `destination='boat', state='admitted'`. From here
   everything is today's sticky path.
3. **Withdraw.** The waiter finds OVH room for an offered row. It may not
   admit it yet. Under the gate it marks the row `overflow_withdrawing`, which
   keeps the queue place and makes the row inadmissible. Outside the gate the
   relay asks the broker to withdraw. Only a confirmed "never dispatched"
   clears the offer, and the row then takes the normal admission path as a
   plain queued row that can no longer overflow.
4. **Queue bound.** At `queue_deadline` an offered row is not expired. It is
   committed to Boat as in step 2 and waits out the rest of `dispatch_seconds`
   from the offer. The hedge therefore covers only the interval between the
   offer and the queue bound.

## What it needs that does not exist

* **A conditional broker verb.** `withdraw`: cancel if and only if the attempt
  is `waiting`, otherwise change nothing and report `dispatched: true`. With
  today's `cancel`, a withdraw that loses the race kills a Boat task that has
  started, and the primary would then run the job a second time after part of
  it had already executed. This is a change in eichler-compute and must ship
  first.
* **A ledger fence for old bundles.** A waiter from an engine bundle that
  predates offers would admit an offered row on OVH without a withdraw, and
  the broker could dispatch the same run: one command, two executions. This
  needs a trigger like `overflow_requires_settlement`: an offered row may
  become `admitted` only inside a transaction that holds a permit, and a new
  `min_engine_version`.
* **New ledger columns** for the offer time and the withdrawing mark, and
  reconcile rules for both.

## Cases

| Case | Outcome | Why it is safe |
|---|---|---|
| Broker dispatches first | Relay commits; sticky from then on | Local admission of an offered row always goes through withdraw, which reports `dispatched: true` |
| OVH frees room first, withdraw confirmed | Offer cleared, row admitted on OVH | The broker wrote the tombstone under its lock before answering |
| OVH frees room, broker dispatched in the same instant | Withdraw answers `dispatched: true`; relay commits; the OVH slot goes to the next row | The broker lock orders the two |
| Withdraw reply lost | Row stays `withdrawing`, inadmissible; relay asks again; `withdraw` is idempotent | Uncertainty never becomes a local run |
| Broker unreachable for a long time during withdraw | Row waits. At the dispatch deadline it is committed to Boat and reported as today once the broker answers | Same rule as today: a network error is never permission to run locally |
| Relay dies with an offer outstanding | Reconcile restarts the relay; the row is still `queued`, so the existing waiter restart applies too | Offer state is in the ledger and the attempt directory |
| Primary restarts between dispatch and commit | Relay restarts, sees `dispatched: true`, commits | Commit is idempotent |
| Caller cancels an offered row | Withdraw first; if confirmed, withdraw the queued row as today; if dispatched, commit and cancel through the relay | Cancel follows the owner of the run |
| Offered row reaches its queue bound | Committed to Boat, waits out the dispatch window | Step 4 |
| Old engine bundle's waiter tries to admit an offered row | Ledger trigger aborts the update | The fence above |

## Costs

* Every offer uploads the source archive, up to 256 MiB, including for jobs
  that end up on OVH. The broker's intake limit and disk see more traffic.
* A withdrawn run can never overflow again, because of the tombstone. A job
  withdrawn into an OVH slot that then disappears waits in the OVH queue only.
* Two more row states in the queue's state machine, in the code the last five
  overflow fixes touched.
* The documented invariant "a Boat-owned attempt never reenters OVH admission"
  stays true, because an offered row is not Boat-owned until commit. The
  module docstring and `docs/boat-overflow.md` would need that distinction.

## What is not known

How often the hedge would win. It only helps when OVH frees room between the
offer and the broker's dispatch. Neither the client nor the broker records, for
a claimed attempt, when OVH would next have admitted it.

Recommendation: after #289 is on the primary, record for each claim the time
at which the scheduler would first have admitted the row had it stayed queued
(one reading per waiter tick is enough). Build the hedge only if a meaningful
share of claims would have been admitted on OVH well before their Boat
dispatch. If almost none would, the sticky claim with its own window is the
simpler design and should stay.

## Not verified

The reconcilers and the engine v7 settlement fence were read, not exercised,
for this note. The broker's lock was confirmed for `cancel`, `ack`, `result`
and the tick; the worker-side routes were not read.
