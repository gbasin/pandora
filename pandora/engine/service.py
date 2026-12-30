"""The worker's entry point: one process per SSH call, one detached one per run.

Every subcommand reads its argument as JSON on stdin or on the command line,
prints one JSON object on stdout, and exits 0 if it *answered* -- a refusal is a
successful answer with `ok: false`, because "the engine could not be reached" and
"the engine says no" are different facts and the client acts differently on them.

The driver runs here, on the worker, rather than over SSH from the Mac. An SSH
round trip to this host is ~90 ms and the watchdog samples the cgroup twice a
second, so a remote driver would spend more time in transport than in work and
would make a 0.06 s clone unmeasurable.

    submit    admit, queue or refuse a request; start its supervisor or its waiter
    wait      (internal) the detached waiter of one queued row
    resubmit  one more attempt at a finished infra_failed attempt, same input
    lookup    what became of one request id, for a client whose submit reply was lost
    status    one attempt's row
    logs      raw log bytes from an offset
    result    the finished result JSON
    cancel    ask a running attempt to stop; withdraw a queued one
    ps        live attempts
    stats     scheduler picture plus outcome counts
    health    the cheap one the client polls: reachable, disk, canary, drift
    reconcile after a restart: adopt or fail, never fabricate
    gc-sources collect unused source snapshots
    retain    delete old attempt directories
    canary    the worker's own health gate
    cache-stats   the turbo remote cache: bytes, entries, what the server counted
    cache-clear   empty it, or one repository's share of it
    golden    the golden a routed run of a recipe would use, and whether it is warm
    supervise (internal) the detached per-run supervisor
"""
import argparse
import json
import os
import re
import statistics
import sys
import time
import uuid
from pathlib import Path

if __package__ in (None, ''):                # invoked as a file by the bootstrap
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pandora.engine import admission, runner, waitlist            # noqa: E402
from pandora.engine.ledger import Ledger, row_to_dict             # noqa: E402
from pandora.engine.scheduler import Scheduler, gate              # noqa: E402

# 3: requests carry `client`, rows and results record it, and `cancel` and
# `lookup` are scoped to it.
# 4: a full worker queues: `submit` may answer `state: queued` with a `queued`
# position, `status` of a queued row carries `queue`, `cancel` of one answers
# `withdrawn`, `lookup` says `queued`, and results record `size_declared` and
# `size_used` now that the class is learned.
# 5: a gateway may pin the caller's client through PANDORA_GATEWAY_CLIENT, ahead
# of whatever the request claims; `status`, `logs`, `result` and `wait` scope to
# the caller like `cancel`; and a provisioned `min_engine_version` floor
# refuses bundles older than it at submit, resubmit and fence.
# 6: the supervisor names the golden: it folds the base image's fingerprint and
# the source's root lockfile digests into the toolchain (`pinning`), a verdict
# payload carries `golden_pins`, and `golden` answers what a recipe resolves to.
# A v5 bundle still runs beside it (its runs use the unpinned recipe golden),
# so provision keeps the floor at 5 for now (`provision.MIN_ENGINE_FLOOR`).
# 7: sticky overflow ownership and a settlement fence in the shared ledger.
ENGINE_VERSION = 7
# `toolchain.json` keys only the worker writes; a client's are dropped.
WORKER_ONLY = ('pins', 'pin_notes', 'built_from')
CLIENT_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._@+-]{0,63}')


def client_of(value):
    """A request's client identity, or None when absent or not a plain short name."""
    if isinstance(value, str) and CLIENT_PATTERN.fullmatch(value):
        return value
    return None


def foreign(row, client):
    """True when `row` belongs to another client than `client`.

    A row with no client (from a client that predates attribution) belongs to
    nobody in particular and is anyone's; a caller that names no client may
    act only on such rows.
    """
    owner = row['client'] if 'client' in row.keys() else None
    return bool(owner) and owner != client


def pinned_client():
    """The client a gateway pinned to this connection, or None.

    A forced command sets it from the authorized_keys entry, so it outweighs
    whatever the request itself claims: a client cannot name another client.
    """
    return client_of(os.environ.get('PANDORA_GATEWAY_CLIENT'))


def caller(args=None, request=None):
    """This call's client: the gateway's pin first, then the self-reported name."""
    return pinned_client() or client_of(getattr(args, 'client', None)) \
        or client_of((request or {}).get('client'))


def version_floor(paths):
    """The lowest engine version this worker admits, per the provisioned file."""
    try:
        return int((paths.root / 'min_engine_version').read_text().strip())
    except (OSError, ValueError):
        return 0


def below_floor(paths):
    """The refusal when this bundle predates the worker's floor, else None."""
    floor = version_floor(paths)
    if floor and ENGINE_VERSION < floor:
        return {'ok': False, 'code': 'engine-version', 'have': ENGINE_VERSION,
                'want': floor,
                'detail': 'this engine bundle is version %d and the worker '
                          'requires %d. Run `pandora upgrade`, then retry.'
                          % (ENGINE_VERSION, floor)}
    return None


def outside_src(paths, source):
    """The refusal when `source` is not a directory below `<engine_root>/src`,
    else None.

    The source is mounted into the run's instance, so a source naming the
    engine root, or a symlink into it, would hand the instance the verdict
    signing key in `<engine_root>/keys`. Symlinks resolve before comparing.
    """
    if isinstance(source, str) and source:
        real = os.path.realpath(source)
        base = os.path.realpath(paths.src)
        if real.startswith(base + os.sep):
            return None
    return {'ok': False, 'code': 'source-outside', 'source_path': source,
            'detail': 'source_path must be a directory inside %s' % paths.src}


def not_yours(row):
    return emit({'ok': False, 'code': 'not-yours', 'run_id': row['run_id'],
                 'client': row['client']})


def emit(payload):
    sys.stdout.write(json.dumps(payload, sort_keys=True) + '\n')
    sys.stdout.flush()
    return 0


def open_ledger(root):
    paths = runner.Paths(root).ensure()
    return paths, Ledger(paths.ledger)


def cmd_submit(args):
    """Admit a request, or refuse it in a way the client can act on.

    Idempotent on `request_id`: a resubmission of a request the ledger already
    knows returns that attempt untouched, marked `duplicate`. That is what makes
    submission safe to retry across a connection that dropped after the worker
    had already read it.
    """
    request = json.loads(sys.stdin.read())
    paths, ledger = open_ledger(args.root)
    try:
        return submit(args, paths, ledger, request)
    finally:
        ledger.close()


def submit(args, paths, ledger, request):
    """The body of `submit`, shared with `resubmit` so a retry is admitted exactly
    as a first attempt is: same disk floor, same memory admission, same refusals."""
    refusal = below_floor(paths) or outside_src(paths, request.get('source_path'))
    if refusal:
        return emit(refusal)
    plan = request['plan']
    fanned = bool(plan.get('shards'))
    run_id = 'r' + uuid.uuid4().hex[:15]
    client = caller(request=request)
    with gate(paths.root):
        # A retry does not ship or renew the cache grace. Recheck under the
        # collector's lock: resubmit's earlier existence check can go stale.
        if request.get('retry_of') and not Path(request['source_path']).is_dir():
            return emit({'ok': False, 'code': 'source-gone',
                         'run_id': request['retry_of'],
                         'source_path': request['source_path']})
        row, created = ledger.claim(
            request['request_id'], run_id,
            repo=plan['repo'], job=plan['job'], input_id=request['input_id'],
            source_path=request['source_path'], argv=plan['argv'],
            env=plan['env'], cwd=plan['cwd'], outputs=plan['outputs'],
            size_class=plan['size'], role='parent' if fanned else 'single',
            retry_of=request.get('retry_of'), client=client)
        if not created and foreign(row, client):
            # Another client's request under the same id: never attach to its
            # run, never start a second one. Ids are random per daemon, so this
            # is a collision or a bug; the caller's fallback policy decides.
            return emit({'ok': False, 'code': 'request-collision',
                         'request_id': request['request_id'], 'engine': ENGINE_VERSION})
        if not created:
            answer = {'ok': True, 'duplicate': True, 'run_id': row['run_id'],
                      'state': row['state'], 'same_input_as': row['same_input_as'],
                      'engine': ENGINE_VERSION}
            if row['state'] == 'queued' and row['queued_at']:
                answer['queued'] = queue_place(paths, ledger, row['run_id'])
            return emit(answer)
        run_id = row['run_id']
        (paths.attempt(run_id)).mkdir(parents=True, exist_ok=True)
        # `pins`, `pin_notes` and `built_from` are the worker's to write
        # (`pinning`, `runner.record_built_from`): a client that sent them
        # would choose the golden and the `golden_pins` its verdict is signed
        # over, so they are dropped here.
        recipe = {key: value for key, value in plan['worker'].items()
                  if key not in WORKER_ONLY}
        (paths.attempt(run_id) / 'toolchain.json').write_text(json.dumps(recipe))
        (paths.attempt(run_id) / 'request.json').write_text(json.dumps(request, indent=1))
        paths.log(run_id).touch()
        # Disk is admitted before memory and by a floor rather than a
        # reservation, because nothing learns how much a run will write. A
        # fan-out is refused here too: its parent reserves nothing, so the
        # floor is the only thing standing between a submission and N shards
        # the pool has no room for -- and each shard checks the floor again as
        # it is dispatched (`fanout.admit_and_spawn`). A run already going is
        # never touched by this; only the next one is refused.
        # A row already queued waits on the floor instead (`waitlist.admit`).
        refused = waitlist.below_floor(paths)
        if refused:
            room = refused['capacity']
            runner.write_result(paths, ledger, run_id, outcome='infra_failed',
                                layer='engine', exit_code=None, peak_mib=0,
                                durations={}, evidence={'capacity': room, 'cause': 'disk-floor'},
                                receipt=None)
            return emit({'ok': False, 'code': 'disk-floor', 'run_id': run_id,
                         'capacity': room, 'engine': ENGINE_VERSION})
        if fanned:
            # A parent reserves nothing and occupies no lane: it runs no command
            # and holds no instance. Its children are admitted one at a time, by
            # the parent, as the box has room for them -- so a fan-out cannot
            # hold memory it is not using while another repository waits.
            (paths.attempt(run_id) / 'shards.json').write_text(json.dumps({
                'shards': plan['shards'], 'args': plan.get('args') or [],
                'want': request.get('want_shards'),
                'keep_going': bool(request.get('keep_going'))}, indent=1))
            ledger.update(run_id, state='admitted', reservation_mib=0, ceiling_mib=0)
            pid = runner.spawn(paths.root, run_id, python=args.python)
            ledger.update(run_id, supervisor_pid=pid)
            verdict = {'admitted': True, 'fanout': True, 'reservation_mib': 0,
                       'shards': {'default': plan['shards']['default'],
                                  'max': plan['shards']['max'],
                                  'tier': 2 if plan['shards']['plan'] else 1}}
            return emit({'ok': True, 'run_id': run_id, 'state': 'admitted',
                         'duplicate': False, 'same_input_as': row['same_input_as'],
                         'admission': verdict, 'supervisor_pid': pid,
                         'engine': ENGINE_VERSION})
        store = admission.Store(str(paths.peaks))
        try:
            scheduler = Scheduler(ledger, store, budget_mib=runner.budget_of(paths),
                                          max_running=runner.max_running_of(paths)[0],
                                          cpus_per_run=runner.cpus_per_run_of(paths)[0])
            verdict = scheduler.admit(run_id, plan['repo'], plan['job'], plan['size'])
            if (not verdict['admitted'] and verdict['reason'] in ('memory', 'queue', 'slots')
                    and not verdict.get('never')):
                # Memory or slots are short, or older rows are waiting for them:
                # the row joins the one queue and a waiter holds it there.
                # Nothing runs, so no supervisor exists yet (`waitlist`).
                waitlist.enqueue(paths, ledger, scheduler, run_id, plan['repo'], plan['job'])
                pid = runner.spawn_waiter(paths.root, run_id, python=args.python)
                ledger.update(run_id, waiter_pid=pid)
                return emit({'ok': True, 'run_id': run_id, 'state': 'queued',
                             'duplicate': False, 'same_input_as': row['same_input_as'],
                             'admission': verdict,
                             'queued': waitlist.position(ledger, scheduler, run_id),
                             'waiter_pid': pid, 'engine': ENGINE_VERSION})
        finally:
            store.close()
        if not verdict['admitted']:
            # Refused before anything ran -- a reservation no amount of
            # waiting fits -- and the row is closed so it cannot be mistaken
            # for work in progress. Not a fallback cause any more.
            runner.write_result(paths, ledger, run_id, outcome='infra_failed',
                                layer='engine', exit_code=None, peak_mib=0,
                                durations={},
                                evidence={'admission': verdict, 'cause': 'admission-refused'},
                                receipt=None)
            return emit({'ok': False, 'code': 'admission-refused', 'run_id': run_id,
                         'admission': verdict, 'engine': ENGINE_VERSION})
        pid = runner.spawn(paths.root, run_id, python=args.python)
        ledger.update(run_id, supervisor_pid=pid)
    return emit({'ok': True, 'run_id': run_id, 'state': 'admitted', 'duplicate': False,
                 'same_input_as': row['same_input_as'], 'admission': verdict,
                 'supervisor_pid': pid, 'engine': ENGINE_VERSION})


def queue_place(paths, ledger, run_id):
    """`waitlist.position` for one queued row, with its own store."""
    store = admission.Store(str(paths.peaks))
    try:
        scheduler = Scheduler(ledger, store, budget_mib=runner.budget_of(paths),
                                          max_running=runner.max_running_of(paths)[0],
                                          cpus_per_run=runner.cpus_per_run_of(paths)[0])
        return waitlist.position(ledger, scheduler, run_id)
    finally:
        store.close()


def cmd_wait(args):
    """The detached waiter of one queued row. See `waitlist.wait`."""
    paths, ledger = open_ledger(args.root)
    try:
        row = ledger.get(args.run)
        if row is not None and foreign(row, caller(args)):
            return not_yours(row)
    finally:
        ledger.close()
    return emit({'ok': True, 'run_id': args.run,
                 'became': waitlist.wait(args.root, args.run, python=args.python)})


def cmd_resubmit(args):
    """One more attempt at a finished `infra_failed` attempt, from the same input.

    The same frozen source, the same plan, the same shard request -- all read
    back from the first attempt's own `request.json`, so nothing is re-frozen
    and nothing is re-shipped, and the retry cannot test a different tree from
    the one the caller was told about. Only the request id is new, which keeps
    this idempotent across a dropped connection exactly as `submit` is.

    The engine checks what it can see: the attempt exists, it is a whole run
    rather than a shard, it ended `infra_failed`, and its source is still in the
    cache. Whether a retry is *wise* -- the cause, whether the caller has seen
    output -- is the client's decision, made before it calls this.
    """
    paths, ledger = open_ledger(args.root)
    try:
        return resubmit(args, paths, ledger)
    finally:
        ledger.close()


def resubmit(args, paths, ledger):
    refusal = below_floor(paths)
    if refusal:
        return emit(refusal)
    row = ledger.get(args.run)
    if row is None:
        return emit({'ok': False, 'code': 'stale', 'run_id': args.run})
    if (row['role'] or 'single') not in ('single', 'parent'):
        return emit({'ok': False, 'code': 'not-a-run', 'run_id': args.run,
                     'role': row['role']})
    if row['state'] != 'finished' or row['outcome'] != 'infra_failed':
        return emit({'ok': False, 'code': 'not-retryable', 'run_id': args.run,
                     'state': row['state'], 'outcome': row['outcome']})
    request = runner.submitted_request(paths, args.run)
    if request is None:
        return emit({'ok': False, 'code': 'no-request', 'run_id': args.run})
    if not Path(row['source_path']).is_dir():
        return emit({'ok': False, 'code': 'source-gone', 'run_id': args.run,
                     'source_path': row['source_path']})
    if foreign(row, caller(args)):
        return not_yours(row)
    # The retry is the caller's, even of a run from before attribution: an
    # unowned retry would be anyone's to attach to or cancel.
    request = dict(request, request_id=args.request_id, retry_of=args.run,
                   client=caller(args) or request.get('client'))
    return submit(args, paths, ledger, request)


def cmd_lookup(args):
    """What became of one `request_id`, for a client that lost `submit`'s reply.

    `submit` can claim the request and spawn its supervisor and then have its
    answer lost on the way back (ssh exits 255, the reply is not JSON). The
    client cannot tell that from a submission that never arrived, and guessing
    "never arrived" runs the command twice: on the worker and on the Mac. So it
    asks here, once, by the id it chose.

    `spawned` is the fact the client acts on: a supervisor pid in the row means
    the command may be running, and a waiter pid that it will run once
    admitted, so the client attaches (`queued` says which). A row that finished with
    no supervisor was refused before anything ran (`disk-floor`,
    `admission-refused`), and its `cause` is the refusal the lost reply carried.

    With `--fence`, an unknown id is claimed as a finished row before this
    answers. A `submit` still in flight on the worker -- the ssh session gone,
    its process not yet reaching `ledger.claim` -- then finds the id taken and
    returns a duplicate instead of spawning, so "not found" stays true after the
    client has acted on it. Taken under the admission gate, the same lock
    `submit` claims under, so the two cannot interleave.
    """
    paths, ledger = open_ledger(args.root)
    try:
        with gate(paths.root):
            row = ledger.by_request(args.request_id)
            if row is not None and foreign(row, caller(args)):
                # Not this client's request: neither attach to it nor fence it.
                return emit({'ok': False, 'code': 'request-collision',
                             'request_id': args.request_id, 'engine': ENGINE_VERSION})
            if row is None:
                if args.fence:
                    refusal = below_floor(paths)
                    if refusal:
                        return emit(refusal)
                    fence = 'f' + uuid.uuid4().hex[:15]
                    ledger.claim(args.request_id, fence, repo=args.repo or '',
                                 job=args.job or '', input_id='', source_path='', argv=[],
                                 env={}, cwd='', outputs=[], size_class='',
                                 client=caller(args))
                    ledger.finish(fence, outcome='infra_failed', exit_code=None,
                                  evidence={'cause': 'submit-lost', 'fence': True})
                return emit({'ok': True, 'found': False, 'fenced': bool(args.fence),
                             'request_id': args.request_id, 'engine': ENGINE_VERSION})
        item = row_to_dict(row)
        evidence = item.get('evidence') if isinstance(item.get('evidence'), dict) else {}
        return emit({'ok': True, 'found': True, 'request_id': args.request_id,
                     'run_id': item['run_id'], 'state': item['state'],
                     'outcome': item['outcome'],
                     # A waiter holds a queued row for admission: the engine owns
                     # it and will run it, so the client attaches as to a spawn.
                     'spawned': bool(item['supervisor_pid'] or item.get('waiter_pid')),
                     'queued': item['state'] == 'queued' and bool(item.get('queued_at')),
                     'cause': evidence.get('cause'),
                     'same_input_as': item['same_input_as'],
                     'admission': {'reservation_mib': item['reservation_mib'],
                                   'cpus_hint': item['cpus_hint']},
                     'engine': ENGINE_VERSION})
    finally:
        ledger.close()


def cmd_status(args):
    paths, ledger = open_ledger(args.root)
    row = ledger.get(args.run)
    if row is None:
        return emit({'ok': False, 'code': 'stale', 'run_id': args.run})
    if foreign(row, caller(args)):
        return not_yours(row)
    item = row_to_dict(row)
    item['log_bytes'] = paths.log(args.run).stat().st_size if paths.log(args.run).exists() else 0
    if item['state'] == 'queued' and item.get('queued_at'):
        # Where it stands, for the client's `queued behind` line and `ps`.
        item['queue'] = queue_place(paths, ledger, args.run)
    item['ok'] = True
    return emit(item)


def cmd_logs(args):
    """Raw bytes from an offset. Not JSON: the client copies them through."""
    paths, ledger = open_ledger(args.root)
    try:
        row = ledger.get(args.run)
        # A row that predates attribution is anyone's, as everywhere else.
        if row is not None and foreign(row, caller(args)):
            # A refusal cannot ride this channel -- the client streams it as
            # log bytes -- so the verdict goes to stderr with a failing exit.
            sys.stderr.write('not-yours: run %s belongs to %s\n'
                             % (args.run, row['client']))
            return 1
    finally:
        ledger.close()
    path = paths.log(args.run)
    if not path.exists():
        return 1
    with path.open('rb') as handle:
        handle.seek(args.offset)
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            sys.stdout.buffer.write(chunk)
    sys.stdout.buffer.flush()
    return 0


def cmd_result(args):
    paths, ledger = open_ledger(args.root)
    row = ledger.get(args.run)
    if row is not None and foreign(row, caller(args)):
        return not_yours(row)
    path = paths.result(args.run)
    if not path.is_file():
        return emit({'ok': False, 'code': 'not-finished' if row is not None else 'stale',
                     'run_id': args.run, 'state': row['state'] if row is not None else None})
    return emit({'ok': True, 'result': json.loads(path.read_text())})


def cmd_cancel(args):
    paths, ledger = open_ledger(args.root)
    row = ledger.get(args.run)
    if row is None:
        return emit({'ok': False, 'code': 'stale', 'run_id': args.run})
    if foreign(row, caller(args)):
        # One client never stops another's run, whatever id it was handed.
        return not_yours(row)
    if row['state'] == 'finished':
        return emit({'ok': True, 'already': row['outcome'], 'run_id': args.run})
    with gate(paths.root):
        # Under the gate the waiter admits under: a queued row is either still
        # queued here, and is withdrawn -- nothing ran, `cancelled` -- or was
        # admitted first, and its supervisor is asked to stop like any other.
        row = ledger.get(args.run)
        if row['state'] == 'queued' and row['queued_at'] and (row['role'] or 'single') == 'single':
            waitlist.withdraw(paths, ledger, args.run, 'canceled while queued; nothing ran')
            return emit({'ok': True, 'withdrawn': True, 'run_id': args.run,
                         'state': 'queued'})
        if getattr(args, 'queued_only', False):
            # A withdrawal that lost the race to admission: the run is the
            # caller's to follow now, not to stop (a daemon draining for a
            # restart asks this way).
            return emit({'ok': True, 'withdrawn': False, 'run_id': args.run,
                         'state': row['state']})
        ledger.request_cancel(args.run)
    return emit({'ok': True, 'requested': True, 'run_id': args.run, 'state': row['state']})


def cmd_ps(args):
    paths, ledger = open_ledger(args.root)
    rows = ledger.live() if args.live else ledger.recent(limit=args.limit)
    return emit({'ok': True, 'runs': [row_to_dict(row) for row in rows]})


def cmd_stats(args):
    paths, ledger = open_ledger(args.root)
    store = admission.Store(str(paths.peaks))
    scheduler = Scheduler(ledger, store, budget_mib=runner.budget_of(paths),
                                          max_running=runner.max_running_of(paths)[0],
                                          cpus_per_run=runner.cpus_per_run_of(paths)[0])
    reservations = []
    for row in ledger.recent(limit=200):
        key = (row['repo'], row['job'])
        if key in [(item['repo'], item['job']) for item in reservations]:
            continue
        reserve, ceiling, size_class, samples = scheduler.reservation(
            *key, row['size_declared'] or row['size_class'])
        reservations.append({'repo': key[0], 'job': key[1], 'reservation_mib': reserve,
                             'ceiling_mib': ceiling, 'size_class': size_class,
                             'samples': samples})
    answer = {'ok': True, 'scheduler': scheduler.snapshot(), 'outcomes': ledger.counts(),
              'reservations': reservations, 'engine': ENGINE_VERSION,
              'by_client': ledger_clients(ledger)}
    store.close()
    ledger.close()
    return emit(answer)


def ledger_clients(ledger, *, live=False):
    """`Ledger.by_client` as JSON: a row with no client counts under `(unknown)`."""
    return {client or '(unknown)': count
            for client, count in ledger.by_client(live=live).items()}


# A healthy clone starts in 0.3 s. On 2026-12-20 starts rose to 10 s and then
# 40 s, and nothing reported it for six days.
SLOW_START_SECONDS = 5.0
MIN_STARTS = 5


def recent_starts(ledger):
    """The typical container start over the last day, and whether it is slow."""
    seconds = ledger.start_seconds(since=time.time() - 86400)
    median = round(statistics.median(seconds), 2) if seconds else None
    return {'runs': len(seconds), 'median_seconds': median, 'limit_seconds': SLOW_START_SECONDS,
            'slow': len(seconds) >= MIN_STARTS and median > SLOW_START_SECONDS}


def cmd_health(args):
    """One cheap answer to "is this worker fit to take work right now".

    Deliberately not `pandora worker status`, which surveys dpkg, systemd,
    iptables and the whole manifest: that is the answer to "is this machine what
    it was made to be", it costs dozens of shell calls, and the client polls
    this every minute over one ControlMaster connection. What is here is the
    subset a client acts on -- can the pool take another run, did the last
    canary pass, is the kernel the one it passed on, and how loaded is the
    scheduler -- plus the ledger's outcome counts, so `pandora stats` needs no
    second call.

    `ok: false` means the worker answered and the answer is bad. A worker that
    cannot answer at all raises `WorkerUnreachable` on the client side, which is
    a different fact and gets a different state.
    """
    paths, ledger = open_ledger(args.root)
    from pandora.executor.incus import IncusDriver
    driver = IncusDriver(root=paths.root)
    capacity, goldens, reason = {}, [], []
    try:
        capacity = runner.disk_headroom(paths, driver=driver, timeout=5)
    except Exception as error:                        # noqa: BLE001 - a probe, never a crash
        capacity = {'ok': True, 'measured': False, 'error': str(error)[:200]}
    if not capacity.get('ok'):
        reason.append(capacity.get('reason') or 'the pool is below its floor')
    try:
        goldens = sorted(item['name'] for item in driver.instances(check=True, timeout=5)
                         if item['name'].startswith('golden-'))
    except Exception as error:                        # noqa: BLE001
        reason.append('goldens unreadable: %s' % str(error)[:120])
    state = worker_state(args.worker_root)
    canary = state.get('canary') or {}
    if state.get('state') and state['state'] != 'ready':
        reason.append('worker state is %s' % state['state'])
    if canary and not canary.get('ok'):
        reason.append('the last canary failed')
    # The same kernel rule as `facts.drift`, which `pandora worker status` and
    # verdict signing share. Kept separate on purpose: health tolerates an
    # unreadable kernel ('' is not drift here), and it is polled every minute
    # without the manifest. Change one, check the other.
    kernel = read_line('/proc/sys/kernel/osrelease')
    kernel_drift = bool(state.get('kernel') and kernel and state['kernel'] != kernel)
    if kernel_drift:
        reason.append('kernel is %s; the canary passed on %s' % (kernel, state['kernel']))
    store = admission.Store(str(paths.peaks))
    scheduler = Scheduler(ledger, store, budget_mib=runner.budget_of(paths),
                                          max_running=runner.max_running_of(paths)[0],
                                          cpus_per_run=runner.cpus_per_run_of(paths)[0])
    answer = {'ok': not reason, 'engine': ENGINE_VERSION, 'at': time.time(),
              'reason': '; '.join(reason) or None,
              'scheduler': scheduler.snapshot(), 'live': len(ledger.live()),
              'live_by_client': ledger_clients(ledger, live=True),
              'by_client': ledger_clients(ledger),
              'outcomes': ledger.counts(), 'capacity': capacity, 'goldens': goldens,
              'state': state.get('state'), 'ready_since': state.get('at_iso'),
              'canary': {'ok': canary.get('ok'), 'failures': canary.get('failures'),
                         'seconds': canary.get('seconds')} if canary else None,
              'kernel': kernel, 'canary_kernel': state.get('kernel'),
              'kernel_drift': kernel_drift, 'starts': recent_starts(ledger),
              'src_removed': None}
    store.close()
    ledger.close()
    return emit(answer)


def worker_state(root):
    """The worker's ready state, read as a file rather than by asking the worker.

    One `read_text`: the state file is what `pandora worker canary --mark`
    wrote, and re-deriving it here would be a second, slower canary.
    """
    try:
        return json.loads((Path(root).expanduser() / 'worker' / 'state.json').read_text())
    except (OSError, ValueError):
        return {}


def read_line(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ''


def cmd_reconcile(args):
    return emit({'ok': True, **runner.reconcile(args.root)})


def cmd_expire_queued(args):
    from pandora.engine import overflow
    return emit({'ok': True, 'expired': waitlist.expire_overdue(args.root),
                 'relays_restarted': overflow.restart_dead_relays(args.root)})


def cmd_gc_sources(args):
    paths, ledger = open_ledger(args.root)
    try:
        return emit({'ok': True, 'src_removed': runner.gc_sources(paths, ledger)})
    finally:
        ledger.close()


def cmd_retain(args):
    answer = runner.retain(args.root, keep_seconds=args.keep,
                           keep_failed_seconds=args.keep_failed)
    emit({'ok': not answer['failed'], **answer})
    return 1 if answer['failed'] else 0


def cmd_cache_stats(args):
    from pandora.engine import turbocache
    root = Path(args.root) / 'turbo-cache'
    store = turbocache.Store(root)
    try:
        endpoint = json.loads((root / 'endpoint.json').read_text())
    except (OSError, ValueError):
        endpoint = None
    return emit({'ok': True, **store.usage(), 'endpoint': endpoint,
                 'server': turbocache.server_counters(root)})


def cmd_cache_clear(args):
    from pandora.engine import turbocache
    store = turbocache.Store(Path(args.root) / 'turbo-cache')
    if args.repo and not turbocache.REPO.match(args.repo):
        return emit({'ok': False, 'code': 'bad-repo', 'repo': args.repo})
    return emit({'ok': True, 'repo': args.repo, **store.clear(args.repo)})


LOCKFILE_DIGEST = re.compile(r'[0-9a-f]{64}')
LOCKFILE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')


def golden_request(text):
    """(recipe, lockfiles) from a `golden` request, or raises ValueError.

    The `[worker]` table is checked against the same schema `pandora.toml` is
    loaded with, minus `pins`, `pin_notes` and `built_from`, which only the
    worker writes.
    """
    from pandora.config import loader
    from pandora.errors import PandoraError
    request = json.loads(text)
    if not isinstance(request, dict) or not isinstance(request.get('worker'), dict):
        raise ValueError('stdin must be {"worker": {...}, "lockfiles": {name: sha256}}')
    unknown = sorted(set(request) - {'worker', 'lockfiles'})
    if unknown:
        raise ValueError('unknown request key%s: %s' % ('' if len(unknown) == 1 else 's',
                                                         ', '.join(unknown)))
    worker = {key: value for key, value in request['worker'].items()
              if key not in WORKER_ONLY}
    try:
        recipe = loader.worker_table(worker)
    except PandoraError as error:
        raise ValueError(str(error)) from None
    if recipe['base_image'].startswith('-'):
        raise ValueError('worker.base_image may not start with "-"')
    lockfiles = request.get('lockfiles') or {}
    if not isinstance(lockfiles, dict) or len(lockfiles) > 64:
        raise ValueError('lockfiles must be a table of at most 64 {name: sha256 hex}')
    for name, digest in lockfiles.items():
        if not LOCKFILE_NAME.fullmatch(str(name)) or not isinstance(digest, str) \
                or not LOCKFILE_DIGEST.fullmatch(digest):
            raise ValueError('lockfiles entry %r is not a file name and a sha256 hex digest'
                             % (name,))
    return recipe, lockfiles


def cmd_golden(args):
    """The golden a routed run from this recipe would use, without running one.

    stdin is `{"worker": <[worker] table>, "lockfiles": {name: sha256}}`: the
    caller hashed the lockfiles its source will carry, because that source is
    not on the worker yet. The answer comes from the same `pinning.settle` a
    supervisor runs, over the same image cache, which this verb only reads:
    asking about a recipe must never move an alias under the routed runs. The
    selftest asks this before it borrows an enrolled golden.
    """
    from pandora.engine import pinning
    from pandora.executor.incus import IncusDriver
    try:
        recipe, lockfiles = golden_request(sys.stdin.read())
    except ValueError as error:
        return emit({'ok': False, 'code': 'bad-request', 'detail': str(error)[:400],
                     'engine': ENGINE_VERSION})
    paths = runner.Paths(args.root).ensure()
    driver = IncusDriver(root=paths.root)
    spec = pinning.settle(recipe, paths.root, driver,
                          lambda item: 'golden-' + runner.toolchain_of(item).fingerprint(),
                          digests=lockfiles, write=False)
    fingerprint = runner.toolchain_of(spec).fingerprint()
    return emit({'ok': True, 'golden': 'golden-' + fingerprint, 'fingerprint': fingerprint,
                 'recipe': runner.toolchain_of(recipe).fingerprint(),
                 'golden_pins': pinning.golden_pins(spec), 'notes': spec['pin_notes'],
                 'warm': driver.warm('golden-' + fingerprint), 'engine': ENGINE_VERSION})


def cmd_supervise(args):
    result = runner.supervise(args.root, args.run)
    if result is None:
        return emit({'ok': True, 'run_id': args.run, 'relay_already_running': True})
    return emit({'ok': True, 'run_id': args.run, 'outcome': result['outcome']})


def cmd_canary(args):
    """The checks that gate a worker image rebuild, as one JSON verdict.

    Two of them are the ones that matter and pull in opposite directions: a
    journey-sized run must cross its soft limit *without* being killed, and an
    over-ceiling run must be killed as `oom` with evidence. A watchdog that
    passes only one of those is worse than none.
    """
    from pandora.executor.incus import IncusDriver
    from pandora.executor.interface import Limits
    from pandora.executor.memtest import hog

    paths = runner.Paths(args.root).ensure()
    driver = IncusDriver(root=paths.root)
    started, checks = time.monotonic(), []

    def check(name, condition, detail=''):
        checks.append({'check': name, 'ok': bool(condition), 'detail': str(detail)[:400],
                       'at': round(time.monotonic() - started, 1)})
        return bool(condition)

    code, out, _ = driver.incus('project', 'list', '--format', 'csv', check=False)
    check('project %s exists' % driver.project, driver.project in out)
    source = args.source or str(paths.src)
    toolchain = runner.toolchain_of(json.loads(Path(args.toolchain).read_text()))
    golden = driver.prepare(toolchain, source=source if Path(source).is_dir() else None,
                            log=lambda text: None)
    check('golden %s ready' % golden.name, bool(golden.name),
          'reused' if golden.reused else 'built in %.1fs' % golden.built_seconds)

    limits = Limits(memory_mib=512, ceiling_mib=512, cpus_hint=1, wall_seconds=180)
    instance = driver.clone(golden, args.run, limits=limits)
    check('clone under 2s', instance.clone_seconds < 2.0, '%.2fs' % instance.clone_seconds)
    wrote = driver.harden(instance, limits)
    check('cgroup arrangement written',
          all(not str(value).startswith('ERR') for value in wrote.values()), json.dumps(wrote))
    result = driver.execute(instance, hog(args.hog), env={}, cwd='/work', limits=limits)
    check('over-ceiling run is killed as oom', result.outcome == 'oom',
          json.dumps({key: value for key, value in result.evidence.items()
                      if key not in ('samples',)})[:400])
    check('oom verdict inside 60s', result.seconds < 60, '%.1fs' % result.seconds)
    try:
        receipt = driver.destroy(instance)
        check('receipt clean', receipt.clean, json.dumps(receipt.__dict__, default=str)[:300])
    except Exception as error:                        # noqa: BLE001
        check('receipt clean', False, str(error))
    failures = [item for item in checks if not item['ok']]
    return emit({'ok': not failures, 'checks': checks, 'failures': len(failures),
                 'seconds': round(time.monotonic() - started, 1),
                 'oom_evidence': {key: value for key, value in result.evidence.items()
                                  if key != 'samples'}})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default=os.environ.get('PANDORA_ENGINE_ROOT',
                                                         str(Path.home() / 'pandora-engine')))
    parser.add_argument('--python', default=sys.executable)
    sub = parser.add_subparsers(dest='command', required=True)

    sub.add_parser('submit').set_defaults(func=cmd_submit)
    resubmit = sub.add_parser('resubmit')
    resubmit.add_argument('--run', required=True)
    resubmit.add_argument('--request-id', required=True)
    resubmit.add_argument('--client', default=None)
    resubmit.set_defaults(func=cmd_resubmit)
    lookup = sub.add_parser('lookup')
    lookup.add_argument('--request-id', required=True)
    lookup.add_argument('--fence', action='store_true',
                        help='claim an unknown id so a late submit of it cannot start')
    lookup.add_argument('--repo', default=None)
    lookup.add_argument('--job', default=None)
    lookup.add_argument('--client', default=None)
    lookup.set_defaults(func=cmd_lookup)
    for name, function in (('status', cmd_status), ('result', cmd_result),
                           ('cancel', cmd_cancel), ('supervise', cmd_supervise),
                           ('wait', cmd_wait)):
        node = sub.add_parser(name)
        node.add_argument('--run', required=True)
        # `supervise` and `wait` are the engine's own spawns; the flag exists
        # for when they arrive over SSH anyway.
        if name != 'supervise':
            node.add_argument('--client', default=None)
        if name == 'cancel':
            node.add_argument('--queued-only', action='store_true',
                              help='withdraw a queued row; leave an admitted one alone')
        node.set_defaults(func=function)
    logs = sub.add_parser('logs')
    logs.add_argument('--run', required=True)
    logs.add_argument('--offset', type=int, default=0)
    logs.add_argument('--client', default=None)
    logs.set_defaults(func=cmd_logs)
    ps = sub.add_parser('ps')
    ps.add_argument('--live', action='store_true')
    ps.add_argument('--limit', type=int, default=25)
    ps.set_defaults(func=cmd_ps)
    sub.add_parser('stats').set_defaults(func=cmd_stats)
    health = sub.add_parser('health')
    health.add_argument('--worker-root', default=str(Path.home() / 'pandora'),
                        help="where the worker's own state.json lives")
    health.set_defaults(func=cmd_health)
    sub.add_parser('reconcile').set_defaults(func=cmd_reconcile)
    sub.add_parser('expire-queued').set_defaults(func=cmd_expire_queued)
    sub.add_parser('gc-sources').set_defaults(func=cmd_gc_sources)
    retain = sub.add_parser('retain')
    retain.add_argument('--keep', type=int, default=86400)
    retain.add_argument('--keep-failed', type=int, default=86400)
    retain.set_defaults(func=cmd_retain)
    sub.add_parser('cache-stats').set_defaults(func=cmd_cache_stats)
    clear = sub.add_parser('cache-clear')
    clear.add_argument('--repo', default=None)
    clear.set_defaults(func=cmd_cache_clear)
    sub.add_parser('golden').set_defaults(func=cmd_golden)
    canary = sub.add_parser('canary')
    canary.add_argument('--run', default='canary')
    canary.add_argument('--toolchain', required=True)
    canary.add_argument('--source', default=None)
    canary.add_argument('--hog', default='file')
    canary.set_defaults(func=cmd_canary)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
