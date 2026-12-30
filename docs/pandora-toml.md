# pandora.toml

What a repository declares in `pandora.toml`, and how the daemon behaves on
fallback, queueing, write-back, retry and placement overrides.
[agents.md](agents.md) is what an agent types against it.

## Contents

* [The repository side](#the-repository-side)
  * [Ownership](#ownership)
  * [Top-level tables](#top-level-tables)
  * [Source preparation](#source-preparation)
  * [Job keys](#job-keys)
  * [Signed verdicts](#signed-verdicts)
* [Behavior tables](#behavior-tables)
  * [Fallback](#fallback)
  * [Queueing](#queueing)
  * [Write-back (`--update`)](#write-back---update)
  * [One automatic infrastructure retry](#one-automatic-infrastructure-retry)
  * [Placement override refusals](#placement-override-refusals)

## The repository side

A repository declares which commands Pandora routes in `pandora.toml` at its
root. The
loader looks there first, and uses the enrollment's `--config` path only when
the root has none. The schema is closed: an unknown key is refused with the
allowed set printed.

The file is the contract between the repository and the daemon. When the
running daemon does not understand a key or a value, for example a daemon
started before `subdirectory = "passthrough"` existed, each claimed command is
refused with exit 70 and nothing runs. The refusal names the key and the value
and gives the fix. On an installed version the fix is `git -C <source
checkout> pull && pandora upgrade`, which restarts the daemon at a safe moment.
On an older install that runs the checkout it is `git -C <checkout> pull &&
pandora daemon --restart`, once `pandora ps` shows nothing running. If the key
is a mistake, fix the file. The claim cache keeps the file's claimed forms meanwhile, so these
commands reach the refusal instead of running unmanaged. A file that is not
valid TOML, or that the daemon cannot read, claims nothing, and every command
runs as if Pandora were not installed. The reference is
[`pandora/config/examples/acme.pandora.toml`](../pandora/config/examples/acme.pandora.toml),
with the sharded surface job in
[`acme-surfaces.pandora.toml`](../pandora/config/examples/acme-surfaces.pandora.toml).
Both carry the reasoning behind each value as comments.

### Ownership

The repository owns the runner. It decides what a suite is, which arguments are
legal, how a suite is cut into shards, and what it writes. Pandora reads the
command line only as far as the job declares: the claimed prefix, the declared
options and value flags, and the `args` and `reject` rules.

Pandora owns placement, the snapshot, admission and delivery. It decides where a
command runs, freezes the worktree into a manifest, ships it into a
content-addressed source cache, admits the run against a memory budget, clones
an instance, streams the output, copies the declared paths into the worktree,
and exits with
the command's code.

Sharding has two tiers. A tier-1 job appends a shard flag, or sets shard
variables, and runs N instances.
Its result says `unverified`, because nothing describes the partition. A tier-2
job also declares a `plan` step that builds once and lists the partition. The
run is `verified` only when every shard filed a report and the observed test ids
equal the planned partition exactly.

`strategy = "queue"` is a third cut, on the same tier-2 `plan`: instead of
fixing the partition at dispatch, the engine flattens the inventory into
batches and each shard is a session that pulls them first-free-first-served.
The job's `run` command is invoked once per batch inside each shard's one
long-lived instance, and reads the batch spec at `PANDORA_BATCH_FILE` (a JSON
`{"batch": n, "testIds": [...]}`), runs those ids, and writes the report to
`PANDORA_BATCH_REPORT`, once per pull. A shard that dies holds only the batch
it was on; the parent requeues it up to `batch_attempts` times, then names it
dead, and `verified` still means every planned id was observed exactly once.
There is no `strategy` to flip on an `argv` job: a queue job's runner is
different code that implements the batch contract.
[`pandora/config/examples/acme-surface-queue.pandora.toml`](../pandora/config/examples/acme-surface-queue.pandora.toml)
is the worked version of the same job written two ways.

### Top-level tables

| Table | What it holds |
|---|---|
| `version` | `1`. |
| `[repo]` | `name`, `entrypoints` (today `["pnpm"]`), `root_markers`. A command that is not `pnpm` is claimed through `pandora run`, which sends it as `pnpm <argv>`: keep `entrypoints = ["pnpm"]` and put the program in the form, as Pandora's own [`pandora.toml`](../pandora.toml) does with `prefix = ["python3", "-m", "unittest", "discover", "-s", "pandora"]`. |
| `[matching]` | `strip_prefixes` (wrapper tokens removed before matching, such as `run` and `validate`). `subdirectory = "reroot"`, `"reject"` or `"passthrough"`: what a claimed command typed below the worktree root does. `reroot` runs it from the root unless an argument names a path, then exits 64. `reject` refuses it with exit 1. `local` is an old name for `reroot`. `passthrough` claims it only at the root, so below it the command runs unchanged, like an unclaimed one, decided in the shim with no fork. Use it when bare root forms (`test`, `build`) mean a package's own script in a subdirectory. |
| `[feedback]` | `reject_suffix`, `extra_message`: text added to refusals. |
| `[env]` | `set`, `passthrough`, `unset`, `reject_if_set`. Only the caller's variables named in `passthrough` reach the run, under `set` and the job's `run.env`. `unset` applies to all three. A declared name that is secret-shaped or describes this Mac (`PATH`, `LANG`, `NODE_OPTIONS`) is never forwarded, and is named on stderr. `reject_if_set` is checked against the caller's whole environment, so it can refuse on those names too. |
| `[secrets]` | `exclude_globs`: paths never frozen or shipped, added to the built-in secret names. A glob matches the repository-relative path or the file name. A tracked file whose name ends in `.example`, `.sample` or `.template` is never excluded by a glob, as the built-in `.env.*` and `.dev.vars.*` rules already keep it, so `**/.env.*` drops `.env.local` and keeps a tracked `.env.example`. An untracked one is excluded as the glob says: `secrets/*` drops an untracked `secrets/prod.template`. A tracked file that a rule excludes never reaches the worker, so the run's tree cannot equal a commit's and no verdict can match ([Signed verdicts](#signed-verdicts)). `pandora doctor` warns about each such file and names the rule that matched (`tracked excluded files`). |
| `[worker]` | Required. Golden toolchain, with `base_image` required: `base_image`, `packages`, `node_version`, `pnpm_version`, `service_images`, `install_command`, `source_id`, `env`, `workdir`. `workdir` sets only the canary's working directory. Routed runs ignore it. `prepare_command` is an optional per-run hook described below. It does not change the golden fingerprint. The worker also folds the Incus image that `base_image` resolves to and the sha256 of each lockfile at the repository root into the fingerprint, so a new base image or a lockfile change builds a new golden on the next run ([Goldens](worker.md#goldens)). |
| `[[worker_profiles]]` | Optional. Select a different installation and service list for named remote jobs. |
| `[fallback]` | Optional repository-wide fallback. Acme declares none on purpose. |
| `[verdicts]` | Optional. `publish` (`false` by default) and `remote` (`"origin"` by default): whether the daemon pushes a worker's signed verdict to that remote as a git ref. Described below. |
| `[[jobs]]` | One entry per routed job. |

The invoking worktree's `pandora.toml` owns its routing. An enrollment config
remains valid for the enrolled checkout. Sibling worktrees using that fallback
must contain the declared root markers and directly named runner scripts.
Otherwise ordinary commands pass through locally before submission. Explicit
remote and armed writeback requests are refused instead.

A connection lost after sending a submission has an uncertain outcome. The
client exits 70 without replaying locally. Check `pandora ps` before retrying.

### Worker profiles

Upgrade clients before adding this table. Older clients reject the new key.
Each profile inherits the base worker, including its per-run preparation.
Set all four fields. Use a distinct source ID for each profile. Assign each
remote job at most once. Keep journey and surface canary jobs on the default
worker. Jobs outside the lists use the default worker.

```toml
[[worker_profiles]]
jobs = ["typecheck"]
source_id = "example-light"
install_command = "pnpm install --frozen-lockfile"
service_images = []
```

Both primary and overflow workers use the recipe in the submitted plan.
Worker garbage collection protects each named recipe. Worker qualification
checks each distinct environment.

### Source preparation

Set `prepare_command` under `[worker]` when a repository needs to refresh
dependencies after each source transfer. It is a shell command string, for
example `prepare_command = "my-package-manager install"`. Pandora runs it once
inside each remote run's private clone, from `/work`, after injecting the frozen
source and before starting the job. It runs even when the golden is warm. The
local lane does not run it.

The hook receives the run's environment and uses the same memory ceiling and
cancellation supervision as a remote command, and a wall-time limit of its own
equal to the command's. Its output appears in the run log. A failed hook stops
the job, and the result records the preparation outcome and exit in
`evidence.preparation`. A nonzero exit, an `oom` or a timeout gives an
infrastructure result with CLI exit 70, not the job command's exit. A
cancel gives CLI exit 130. The clone is destroyed after either result.

### Job keys

| Key | Meaning |
|---|---|
| `id`, `summary`, `usage` | Name, one-line description, and the usage line printed on a refusal. |
| `forms` | The argv prefixes the job claims, such as `[{ prefix = ["journey"] }]`. |
| `where` | `remote` (default) or `local`. Local is the daemon's own lane: the same kind of queue, admission, receipt and exit contract, on the Mac. |
| `size` | `small`, `medium` (default), `large` or `xlarge`: memory ceilings of 1, 4, 8 and 12 GiB. The declared size is the starting class and the floor: the worker never runs a job in a smaller class. On the worker, after 3 clean runs under the current declaration since the last `oom`, the class becomes the smallest one whose ceiling holds the largest of those clean peaks (the newest 50) times 1.25, and never one below the declared class. The largest peak, not p95: a job with a rare heavy run, such as a cold build cache, keeps a ceiling that fits it. One old outlier therefore keeps the class up until that run leaves the 50-run window. That is intended, because a loose ceiling costs no budget; only the reservation does. A fan-out's plan step and its shards learn separately. The class sets the ceiling, which is the hard cap. A worker run is throttled at `memory.high`, 90% of the ceiling, so that is the limit an over-limit run meets first: one that stays stalled in reclaim there for 15 s is killed by the watchdog as `oom`, and its evidence records `memory_high`, `memory_max` and a `memory.stat` breakdown (`memory_stat`, in bytes). The reservation, which is what the run holds against the worker's budget, is p95 of the job's recent peaks times 1.25, capped at that ceiling, or the whole ceiling for its first 3 runs. An `oom` resets the class to the declared one, and learning starts again after 3 more clean runs. A change prints `pandora: size for <job>: <old> -> <new> (largest clean peak N MiB over K runs)`, and `pandora result --json` records `size_declared` and `size_used`. A changed `size` restarts learning from the new value. The declared size also decides fallback. |
| `args` | `none` (default), `required` or `optional`. `on_extra = { action = "local" }` lets extra arguments fall out of the claim instead of being refused. A refusal exits 1. |
| `validate` | `{ argv, timeout_ms, cwd, env }`: the repository's own pre-flight check, run in the worktree before anything is frozen or queued. `timeout_ms` defaults to 5000, range 50 to 60000. Exit 0 means "I would run this". Anything else is the repository's refusal, shown as is, with the validator's own exit code. |
| `run` | `{ argv, env, unset, cwd }`: the command. `{args}` places the caller's arguments. `cwd` applies to local runs only. A remote run always starts in `/work`, the worktree root. |
| `local` | Optional `{ argv, env, unset, cwd }` for a remote job: a complete local command for explicit local placement and permitted fallback. Its environment replaces `run.env` and `run.unset`, while retaining the repository base environment. |
| `outputs` | Entries `{ kind, paths, requires_option }`. `kind` is `artifacts` (remote paths brought home), `writeback` (files an armed option may rewrite, described below) or `evidence` (local jobs only: paths the receipt records as present or absent). A `writeback` output must name a `requires_option` that a `writeback = true` option sets. A path may carry `{argN}`, the Nth positional argument of the command being claimed, so `test:surface <app>` can declare `apps/{arg1}/test-results`; a command that does not supply the argument is refused, and a declared path the run did not produce is reported missing rather than ignored. |
| `options` | `{ name, sets, forward, writeback }`. `writeback = true` arms the job's `writeback` outputs when the option is typed. Acme's `--update` is one. |
| `value_flags` | Flags whose value is not a path, so the subdirectory rule does not check it. |
| `shards` | `strategy` (`argv`, `env` or `queue`), `template` (`--shard={i}/{n}`), `env` (required with `strategy = "env"`), `default`, `max`, and for tier 2 `plan`, `expect_flag`, `report`, `plan_outputs`. `report` and `plan_outputs` may also carry `{argN}`. `queue` needs `plan` and takes `batch_size` (0: about four pulls per shard) and `batch_attempts` (default 2); `template`, `report` and `expect_flag` do not apply to it. Every shard also gets `PANDORA_SHARD_INDEX` and `PANDORA_SHARD_TOTAL`. Remote only. |
| `singleton` | One at a time on this Mac across every worktree. Local only. For a job that holds ports, such as a dev stack. It does not take its worktree's `one_active_per_worktree` slot, so other local jobs still run there while it lives. |
| `reject` | `[{ args, message }]`: arguments the job refuses, with the reason. Exit 1. |
| `reject_if_set` | Environment variables that make the job refuse. Exit 1. |
| `drift` | `off`, `warn` or `fail` for a local run whose worktree changed meanwhile. Local runs only. It loads on a remote job and has no effect there. Use `off` for `small` jobs. Freezing a 4,900-file worktree twice costs more than they do. |
| `cancel` | `{ signal, grace_ms }`: `SIGINT`, `SIGTERM` (default), `SIGHUP` or `SIGQUIT`, then SIGKILL after the grace (default 15,000 ms). |
| `fallback` | `local` or `refuse`, or the long form `{ action, on, notice }`. Undeclared means the size class decides. |
| `git` | `none` (default) or `synthetic`: the worker builds a one-commit repository over the tree, indexed as this worktree's tracked set, for suites that ask git what is tracked or changed. About 3 s per run. Remote only. |
| `timeout_minutes` | Wall-clock limit for the local lane, 1 to 1440. Default 30. Remote runs are capped at 30 minutes today, whatever this says. |
| `tool`, `on_extra` | Accepted at job level. |

A write-back path may glob only its last component, below a directory:
`fixtures/*.ledger.jsonl` loads. `*.json` and `fixtures/**/x.json` are refused.

### Signed verdicts

A worker signs a run's verdict when the run passed, ran whole (not a shard),
ran on a worker whose ready state is `ready`, declared `git = "synthetic"`, so
the worker knows the git tree it ran over, and ran on a worker that has not
drifted from its manifest. The signed payload names that tree, the job, the argv and the golden.
`result.json` carries `tree`, `verdict` (`payload`, `signature`, `signer`) and
`verdict_skipped`, the first condition that failed: `not_passed`, `not_whole`,
`worker_not_ready`, `no_synthetic_git`, `tree_failed:<reason>` or `worker_drifted`.

```toml
[verdicts]
publish = true          # default false
remote = "origin"       # default
```

| Key | Meaning |
|---|---|
| `publish` | `true` pushes each signed verdict to `remote` after the run exits. Default `false`: the verdict stays in `result.json` and nothing is pushed. |
| `remote` | The worktree's git remote. Default `origin`. A name that starts with `-` is refused. |

The ref is `refs/pandora/verdicts/<tree>/<job>`. It points at a parentless
commit with a fixed author (`pandora <pandora@localhost>`), a fixed date
(`1 +0000`) and the message `pandora verdict <tree> <job>`. Its tree holds
exactly `payload.json`, `verdict.sig` and `signer`. The same verdict always
makes the same commit. The daemon builds it in the worktree's object store with
`git hash-object`, `git mktree` and `git commit-tree`. It does not check out,
touch the index or change a file. When the remote already has the ref, nothing
is pushed. A CI job for the same tree reads the ref, verifies the signature
against signers it trusts, and may skip the work.

The ref names the tree and the job, and nothing else. The first verdict
published for a tree stays until someone deletes the ref. For a job that takes
arguments (`args = "optional"` or `"required"`), a later run of the same tree
with other arguments finds the ref present and pushes nothing, and a CI job
that compares the signed argv with its own then refuses the verdict and runs
the work. Publication is therefore most useful for jobs with `args = "none"`.

Publication ignores the client's final exit code and the write-back state on
purpose. The signed claim is about the tree the worker ran over, and a
write-back that fails at home, or an exit code it changes, does not make that
claim false.

The push runs on a thread of its own after the command has exited. It never
delays the exit and never changes the exit code. It has 60 s for every git
command it runs, and git cannot prompt for credentials
([operations.md](operations.md#signed-verdict-publication)). Without
`publish = true`, without that remote in the worktree, or without a verdict,
nothing happens and nothing is logged. Otherwise one line is appended to the
run's log, which `pandora logs <id>` shows and a live caller does not see:

* `pandora: verdict published refs/pandora/verdicts/<tree>/<job>`
* `pandora: verdict published refs/pandora/verdicts/<tree>/<job> (already on the remote)`
* `pandora: verdict not published: <reason>`

A daemon older than this table refuses the file, as for any key it does not
understand. The table needs v0.3.12 or newer on every client Mac. The setup in
a consuming repository, its CI step and its rollout are in
[docs/verdicts.md](verdicts.md).


## Behavior tables

### Fallback

The daemon sends `accepted` only after the worker has admitted and named the
run. Before `accepted`, the command may run here instead, but only once the
daemon knows the worker has not started it. After `accepted`, the command never
runs here. `decide()` in `pandora/client/fallback.py` answers for every cause
the daemon sees. The two `daemon-unreachable` rows are the shim's (`no_daemon`
in `pandora/client/shim.py`).

A `worker-down` reading skips the submission only when the job then runs in the
local lane. A job that would be refused instead (`large`, `xlarge`, `--update`,
`--remote`) is still submitted, because a health poll can time out against a
worker that is up. If that submission fails, the refusal names its cause.

| Cause | `small` / `medium` | `large` / `xlarge` | with `--update` |
|---|---|---|---|
| `worker-down` (known from the health poll), `worker-unreachable`, `snapshot-failed`, `transfer-failed`, `engine-error` (any other worker refusal, such as the disk floor) | local lane | refuse, 70 | refuse, 70 |
| the worker is full (memory or slots), or a queued run finds the pool below the disk floor | queues on the worker, 70 after the bound (`queue-timeout`) | queues, 70 after the bound | queues, 70 after the bound |
| `admission-refused`: the reservation is larger than the worker's whole budget | refuse, 70 | refuse, 70 | refuse, 70 |
| `engine-version`: this client's bundle is older than the worker's `min_engine_version` | refuse, 70 | refuse, 70 | refuse, 70 |
| `daemon-unreachable`, the daemon installed here (the client configuration exists) | 70 after a 5 s wait, with the doctor hint | 70 | 70 |
| `daemon-unreachable`, never installed here (no client configuration) | passthrough: runs here as if Pandora were not installed, no slot, one notice | passthrough | passthrough (writes in place) |
| the `submit` call fails and the worker cannot then be asked whether it started the run | 70 | 70 | 70 |
| any failure after `accepted` | 70 | 70 | 70 |

A failed `submit` call is not a refusal: the worker may have started the run
and lost only the reply. The daemon asks the worker once, by request id. A run
the worker started is attached to as if `accepted` had arrived. A request the
worker never received is fenced, so a late copy cannot start, and falls back as
above. A worker that cannot be asked ends the run with exit 70 and the message
"execution is uncertain; check `pandora ps` before retrying".

A job's `fallback = "local"` or `"refuse"` overrides the size column, except
for a busy worker: `admission-refused` and `queue-timeout` refuse whatever the
job declares. The local
lane is the same kind of queue, memory admission and receipt as any local job, recorded
as `fallback:<cause>`. A refusal prints the cause and the next step, and
nothing runs. An `engine-version` refusal's next step is `pandora upgrade`,
not a lane. Otherwise the next step is "retry, or run it in the local queue with
`PANDORA_WHERE=local`" when the job can run in the local lane. Only for a job
that cannot (a sharded one) does it name `PANDORA_OFF=1`, as a last resort. A
local run refused by the memory-pressure gate says to wait and retry, and not to
bypass it.

### Queueing

When the worker's memory or its run slots (8 at once) are full, the worker
queues the run, and it waits there before `accepted`. The caller sees
`pandora: queued on the worker behind 3 runs (position 2), ~4m10s;
gives up after 10m00s`, then at most once a minute `still queued behind N
(position P)`. The heartbeat continues under the wait, so the client does not
time out. The worker has one queue for every client, every job and every shard, in
arrival order. The oldest waiting run is admitted first. A large run at the
head blocks smaller runs behind it, even when they would fit. There is no
priority and no per-client share.

The wait is bounded by the job's own history, not by a configuration key:
`max(120 s, min(1800 s, 3 x p50))` of how long the job's last runs held the
worker, from admission to finish. With fewer than 3 such runs, the bound is
600 s. At the bound the run ends `infra_failed`, cause `queue-timeout`, exit 70.
It never falls back and is never retried. `pandora cancel` withdraws a queued
run. A daemon restart that drains withdraws it too, and the caller submits it
again at the back of the queue. A daemon that crashes leaves the run queued on
the worker, and the next daemon adopts it. The original command exits 70, and
`pandora wait <id>` follows the run. A queued write-back run is stopped
instead. A reservation larger than the worker's
whole budget still refuses at once with exit 70, because waiting cannot fix it.
The disk floor also refuses a new run at once, single or sharded. The client
treats that refusal as `engine-error`, so the [Fallback](#fallback) table
decides. A run that is already queued, and a sharded run's shards, are not
refused by the floor. They wait for it in the same queue, under the same bound,
because a finished run frees its clone. A queued run's log says `queued run
waits on disk: <reason>` at most once a minute. At the bound it ends
`queue-timeout` as above, and its evidence records the pool's last reading
(`capacity`).

`pandora run --detach` returns at the first queue line with the run id. The run
stays queued. `pandora wait <id>` follows it through the queue. A drained
restart does not withdraw a detached run. The next daemon follows it.

### Write-back (`--update`)

Pandora stages and checks the whole proposal before publication. Existing files
are atomically exchanged with staged files, preserving the displaced local
versions in a private `writeback-local-*` directory beside the run's proposal.
The result prints those recovery paths. New files are created without replacing
an existing path. An edit detected before publication writes nothing. An edit
detected after an exchange stops with exit 75 and records the applied files and
preserved local versions. Review both before resolving the conflict. Pandora
does not roll back automatically because that could overwrite another edit.

A failure or crash between files can leave part of the set applied. Each recovery
directory contains `journal.json`, written before each exchange, so its files
can be inspected even if the process dies before it records the result. A journal
entry whose bytes equal the proposal may be a staged file that was never exchanged.
The run's normal retention policy also covers recovery files. Conflicted runs
are kept until resolved. Copy any recovery files you need before resolving or
before a completed run is collected.

Publication over an existing file requires atomic exchange support and a run
directory on the same filesystem as the target. If either requirement is missing,
Pandora stops with exit 70 and reports any applied prefix. It never falls back to
an overwrite that discards the local inode. Write-back never deletes declared files.

| Case | Written | Exit |
|---|---|---|
| Run passed, and every changed declared file is still as frozen here | The worker's version of each | 0 |
| Run passed and changed nothing declared | Nothing | 0 |
| A declared file the run changed was edited here during the run | Nothing | 75, with `pandora resolve <id> --keep-local` or `--take-worker` |
| A file changes after the last check, at publication | An applied prefix may remain; displaced local versions are preserved | 75, with recovery paths and `pandora resolve` |
| A declared file absent at freeze was created by the run and is still absent here | The new file | 0 |
| The same, but a file now exists here at that path | Nothing | 75, as a conflict |
| A declared file present at freeze is absent after the run | Nothing | 70 |
| A local file is already byte-equal to the proposal | Skipped for that file | 0 |
| Stale: any file outside the declared paths changed during the run | Nothing | 75. Re-run with `--update` |
| A shard failed, was never dispatched, filed no report, or the partition is unverified | Nothing from any shard | The command's own non-zero, or 70 |
| Two shards changed one declared file differently | Nothing | 75 |
| Two shards changed disjoint top-level keys of one JSON object written in a standard `json.dumps` layout | The merged file | 0 |
| Run failed or canceled | Nothing | The run's own, or 130 |
| Run ended `oom` or `timed_out` | Nothing | 70 |
| Proposed bytes arrive with the wrong digest, or the fetch fails | Nothing | 70 |
| Infrastructure failure before `accepted` | Nothing, and nothing runs here | 70 |

`--keep-local` records that the declared files as they are now are the answer,
writes nothing, and says the result was not validated. `--take-worker` publishes
the whole proposal, but only over files still exactly as the conflict report saw
them. Validate without `--update` after every update.

Replacement files keep ordinary permission bits, but have the staging user's
ownership. Ownership, ACLs, and special mode bits are not preserved.

### One automatic infrastructure retry

A remote run that ends `infra_failed` is resubmitted once, remote to remote,
only when no line of the command's own output reached the caller and the cause
is retryable. A sharded run retries the failed shard alone. Nothing on this path
runs locally.

| Cause | Retried | Why |
|---|---|---|
| `clone-failed` | yes | A clone of an existing golden is cheap and independent. |
| `instance-lost` | yes | A fresh instance shares nothing with the lost one. |
| `execution-failed` | yes | The host could not start or feed the command. |
| `supervisor-gone` | yes | Says nothing about the input. |
| `overflow-canary-failed` | yes | The Boat VM failed its startup check before the command ran. A retry never gets the same VM. |
| `prepare-failed` | no | A golden that failed to build fails again, at minutes a try. |
| `prepare-command-failed` | no | The transferred source preparation exited nonzero. The job did not start. |
| `prepare-command-execution-failed` | no | The worker could not supervise the source preparation. |
| `disk-quota` | no | The same quota refuses again. |
| `destroy-incomplete` | no | The command reached a verdict. |
| `partition-unverified` | no | The shards ran. Their reports will not change. |
| `shard-failed` | no | The shard already had its own retry. |
| `admission-timeout` | no | A retry joins the same full queue. |
| `queue-timeout` | no | The worker queue did not admit it within its bound. A retry joins the same queue. |
| `engine-error` | no | An unrecognized failure is not retried. |
| `worker-lost` | no | The run may still be executing. |

`oom`, `timed_out`, `cancelled` and `command_failed` are verdicts and are never
retried. A run whose verdict differs from the previous attempt on the same
input, argv, environment and cwd is recorded as a flaky pair, per shard for fan-outs.
Recording a flaky pair does not trigger another run. The hint and `pandora
stats` report it.

### Placement override refusals

Every refusal exits 64 before the validator, the freeze or the queue.

| Job | Override | Result |
|---|---|---|
| remote | `local` | Local lane with the job's size class. The job's `fallback` and size rules do not apply: this is not a fallback. With `--update`, the run writes its files in place. |
| remote, `shards` declared | `local` | 64: the job is a fan-out across worker instances. |
| remote | `remote` | As with no override, except that no pre-accept failure falls back: 70. |
| local | `remote` | Worker, with `git = "synthetic"` forced. Any pre-accept failure: 70. |
| local, `singleton` | `remote` | 64: it holds resources on this Mac. |
| local, `evidence` outputs | `remote` | 64: nothing brings evidence home from the worker. |
| not claimed | either | Runs unchanged, and is counted in `pandora stats`. |
| any, daemon not running | `remote` | 70. |
| any | anything but `local` or `remote` | 64. |

### A separate local command

A remote job may declare `local` with the same `argv`, `cwd`, `env`, and `unset`
fields as `run`. Its argv, cwd, env, and unset replace the corresponding
`run` fields; only the repository base environment is shared. The local command must forward `{args}` when `run` does.
Use this when the worker command depends on a shard plan or prebuilt outputs:

```toml
local = { argv = ["node", "tools/surface-runner.mjs", "run", "{args}"] }
```

`PANDORA_WHERE=local` uses this command in the local admission queue. It does
not run the worker's shard plan or add shard flags. Explicit local updates
write files in place. They do not use transactional worker write-back and do
not produce a signed worker verdict. Automatic fallback still refuses updates.
A permitted pre-accept fallback also uses this command. An uncertain worker
submission never falls back, and explicit remote placement never falls back.
Without a local declaration, sharded jobs and local updates remain refused.
`PANDORA_OFF=1` runs the original command directly, without Pandora admission.

Older clients reject the `local` key. Do not add it to a consuming repository
until all installed clients support this field. Release and upgrade the client
before enabling the declaration. A machine without Pandora runs its ordinary
commands directly.
