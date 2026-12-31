# Boat overflow

Overflow is opt-in on the primary OVH worker. Installing this code does not
change the installed daemon, worker configuration or production fleet. Ordinary
remote jobs still use OVH unless the operator explicitly enables an allowlist.

When OVH remains full past `after_seconds`, a queued eligible job can atomically
claim Boat as its destination. If OVH has room by then, it admits the job locally
and avoids a Boat start. The original run/request/input IDs, source manifest,
client identity, learned reservation, hard ceiling and CPU hint travel together.
A Boat-owned attempt never reenters OVH admission, including after a lost reply
or relay restart.

The initial adapter supports single remote jobs on an exclusive non-SMT eight-core,
16 GiB VM. It excludes fan-out, sessions, singleton servers and write-back. The
hard ceiling must be an existing size class at most 12,288 MiB and at least the
job's declared floor. A smaller reservation does not make a larger ceiling fit.
Commands over 195 minutes are excluded to leave room inside the provider TTL.

A fresh Boat job can need more memory than a warm OVH job. An optional
`[cold_sizes]` entry sets an explicit primary-side floor for an allowlisted job.
It raises, never lowers, its selected ceiling; an increased class reserves its
entire ceiling. The original declaration stays recorded separately. All limits
are frozen before destination claim, and the worker cannot override them.

## Operator configuration

The worker reads `<engine-root>/overflow.toml`, not a client or repository
setting. It does not read the owner's local daemon configuration for overflow.

```toml
enabled = false
url = "https://compute.example.com"
token_file = "/run/secrets/pandora_token"
allow = ["eichler:native-unit"]
# source_delta = ["eichler:native-unit"]
after_seconds = 60
max_claims = 2
dispatch_seconds = 300
# signer = "ssh-ed25519 ... pandora-overflow"

[cold_sizes]
"eichler:native-unit" = "large"
```

The installed primary worker maintenance code and clients must first be upgraded
and old processes drained. The primary's `min_engine_version` must be at least
7 before overflow can be enabled. Client bundles include frozen manifests and
an engine v7 settlement fence prevents stale reconcilers from closing Boat jobs
as generic supervisor-gone failures. Owner-operated installation remains separate
from development in this worktree.

The broker also has an explicit repository/job allowlist, shared concurrency cap,
CI priority policy, HTTPS endpoint and dedicated authentication token. The token
stays on the primary and controller; VMs receive generated per-attempt capabilities.
The primary freezes its endpoint and policy with each destination claim. Changes
to defaults do not redirect an existing attempt.

## Optional source transfer

## Optional early reservations

Set `early_reserve` to a list of allowed job names in the same format as
`allow`. The default is empty. Upgrade the broker, primary and recovery
relays before enabling it. Drain outstanding attempts before a downgrade.

A waiter blocked on memory, slots or queue order may send one metadata-only
`POST reserve` before the ordinary delay. It sends the canonical packet and
identity outside the admission gate. A reservation cannot launch work.
The broker must bind the hold to that identity for at least 60 seconds
and return version 1, the same identity, `reserved = true` and the duration
in `seconds`. A refusal or timeout leaves the job queued.

The waiter retries local admission first. It rechecks the limits, packet,
operator policy and claim count under the gate. It accepts the hold only
within ten seconds of starting the request. An unused hold gets a best-effort
`POST release` and must expire automatically. After an early claim, the relay
uses only `PUT reserved` or `PUT reserved/{base}`. The broker must reject an
expired or incompatible reservation before taking custody. A rejected upload
fails the claimed attempt. No local replay occurs.

Enable `source_delta` only for jobs in `allow`. The default is empty. The relay
offers the immutable packet to the configured broker. A compatible image can
supply paths and SHA-256 digests. The relay omits only matching regular file
bytes. It still verifies the entire frozen tree before and after packing.
The packet identity, manifest, engine and command stay unchanged. The worker
must reconstruct and verify the full tree before it starts the command.

An absent or incompatible offer keeps the full transfer. A delta upload goes
to a separate endpoint pinned to the offered image. If the endpoint is absent
or explicitly refuses that base before acceptance, the relay checks status
again before sending the full archive. It never reruns an accepted attempt.

## Worker and relay contracts

`pandora.engine.overflow_worker` validates the entire source manifest, inventory,
contents, executable modes, symlink containment and Git marks, then invokes the
existing engine with the chosen limits. It drops client-selected worker pins.
Finished exact duplicates return persisted JSON; partial or unfinished attempts
are uncertain and never execute again. It is an internal module, not a new
public `pandora` command.

`pandora.engine.overflow` owns primary routing and collection. Every broker call
binds the immutable packet identity, so a run-ID collision cannot attach to or
cancel somebody else's packet. The relay preserves logs and artifacts, checks
original result IDs, outcome/exit consistency, cleanup receipt and any expected
signature, then fsyncs files before publishing completion and acknowledging
custody. Missing or invalid evidence never fabricates a pass. Cancel requests
survive relay failure and are routed to the same durable lease.

The client learns the destination from the engine's status row. It prints
`pandora: the worker stayed full, so this run was sent to a Boat overflow VM`
once on stderr, records `destination` in the run's `meta.json`, and
`pandora stats` counts the runs sent to Boat and those that timed out before
dispatch. A run on the primary worker records no destination.

`dispatch_seconds` is how long a claimed attempt waits for the broker to
dispatch it, counted from the claim. The default is 300 and the maximum is
1800. The wait is frozen with the claim, like the rest of the policy. It does
not depend on the job's OVH queue bound, which can be as short as 120 seconds
and is mostly spent before the claim. The broker starts a Pandora VM only when
CI leaves room, so a short wait times out during CI bursts. The broker's own
wait limit still applies. A waiting attempt counts against `max_claims` until
it is dispatched or given up, so a longer wait holds a claim longer.

If the dispatch wait expires, Pandora reports a Boat VM timeout and exits 70.
It skips artifact retrieval and says no tests ran only when the broker confirms
the task was never dispatched. The run does not fall back to the local lane: a
busy pool, like a busy worker, is not a reason to run the job on the Mac.

Each Boat VM runs the worker canary before the command. Boat hosts vary in
speed and cannot be chosen, so the canary's timed checks have looser bounds
there than on the primary worker (`canary.BOAT`). If a check still fails,
nothing of the command ran: the attempt ends as `overflow-canary-failed`, and
the client resubmits it once. The retry joins the worker queue like any run.

The broker keeps source until primary acknowledgement and keeps acknowledged
results/logs for seven days. Identity tombstones remain. Primary retention keeps
unacknowledged custody records and reconciliation repairs a missing local result
from retained broker evidence without repeating execution.

## Cleanup and trust

The initial integrated policy retires the whole Pandora VM after every lease.
The patched scheduler marks it terminating while releasing the task's occupied
blocks, avoiding a window in which CI could reuse an incompletely cleaned host.
Normal successful engine cleanup still supplies its receipt. Forced kills can
leave empty Incus cgroups; retirement removes the entire host in that case.
This is more conservative and costs more starts than normal VM reuse.

Nested Incus work uses sibling VM cgroups outside Docker's task accounting while
retaining the private task PID namespace. Exclusive placement and Incus limits
are required. The worker canary runs after cold golden preparation. Source and
result archives are capped at 256 MiB compressed/1 GiB expanded. Streamed logs
preserve offsets with a fixed 64 MiB prefix; final collection includes the full
log within the archive limit.

The proxy in front of the controller refuses a body over 100 MB, below the
archive cap. When a result would be over 90 MiB, the worker drops browser traces
(`trace.zip`, `*-trace.zip` and `.playwright-artifacts-*`), largest first, until
it fits. It never drops anything else, so an oversized result without traces
still fails in delivery. `dropped_traces` in the result lists what is gone,
`traces-dropped.txt` stands in its place, and the client says so in the run log.

CI and Pandora share the trusted internal host boundary selected by the owner.
Signing is optional and uses a dedicated controller-held overflow key delivered
to the outer worker only after the canary passes. It is never mounted into the
job's source. The OVH signing key is not copied or used to re-sign results.
Pin the expected public signer on the primary and enroll it separately for CI
reuse. Without signing readiness, an ordinary result remains honestly unsigned.

See Eichler Compute's `docs/pandora-overflow.md` and `deploy/pandora*.example.toml`
for the broker/runtime setup, remote feature guard, limits and staged rollout.
