"""One run, start to receipt, supervised by a process that outlives its caller.

The sequence is the executor interface's, in order, with the ledger written
between every pair of steps so that a supervisor killed anywhere leaves a row
that says what had already happened:

    prepare -> clone -> inject -> harden -> optional clone preparation -> execute
    -> collect -> destroy

Two properties this file exists to hold:

* **Nothing fabricates a pass.** A run is `passed` only when the command itself
  exited 0 *and* the executor's outcome was `ok` *and* destroy returned a clean
  receipt. Every other path lands on a named non-passing outcome. A missing
  report is `missing`, which is not the same as zero failures.
* **The supervisor is not the caller.** It is started detached, writes its log to
  a file, and the SSH call that started it returns as soon as the run is
  admitted. Killing the client, the daemon or the SSH connection does not touch
  it; only `cancel` does.
"""
import dataclasses
from contextlib import closing
import json
import os
import signal
import subprocess
import time
from pathlib import Path

from ..executor import cpuset
from ..executor.incus import IncusDriver
from ..executor.interface import (CloneFailed, DestroyIncomplete, ExecutionFailed,
                                  InstanceLost, Limits, PrepareFailed, Result, Toolchain, Usage)
from .ledger import Ledger, row_to_dict
from .result import facts_from_result, hint_named
from .scheduler import Scheduler, derived_cpus_per_run, gate, size_line
from . import batches, execution_report, shards as sharding
from . import admission, history, pinning, retry, inventory as testreports, suite, turbocache, verdict, writeback

RESULT_VERSION = 2
# Which layer reached the verdict. A reader who only trusts `passed` still wants
# to know whether a failure came from the code under test or from us.
LAYERS = ('command', 'watchdog', 'executor', 'engine', 'client')


class PreparationEnded(Exception):
    """The clone's preparation reached a verdict; the job must not start."""

    def __init__(self, result):
        self.result = result


def submitted_request(paths, run_id):
    """The request as the client sent it, from the attempt's own `request.json`."""
    try:
        return json.loads((paths.attempt(run_id) / 'request.json').read_text())
    except (OSError, ValueError):
        return None


def submitted_plan(paths, run_id):
    """The plan as the client sent it, from the attempt's own `request.json`."""
    return (submitted_request(paths, run_id) or {}).get('plan')


def toolchain_of(spec):
    return Toolchain(base_image=spec['base_image'],
                     packages=tuple(spec['packages']),
                     node_version=spec['node_version'],
                     pnpm_version=spec['pnpm_version'],
                     service_images=tuple(spec['service_images']),
                     install_command=spec['install_command'],
                     source_id=spec['source_id'],
                     env=tuple(sorted(spec['env'].items())),
                     # Absent on every toolchain written before pinning existed,
                     # and an empty `pins` fingerprints as if the field were not
                     # there, so an old attempt still names its own golden.
                     pins=tuple(sorted((spec.get('pins') or {}).items())))


class Paths:
    """Everything the engine owns on the worker, derived from one root."""

    def __init__(self, root):
        self.root = Path(root)
        self.runs = self.root / 'runs'
        self.src = self.root / 'src'
        self.ledger = self.root / 'ledger.db'
        self.peaks = self.root / 'peaks.db'

    def attempt(self, run_id):
        return self.runs / run_id

    def log(self, run_id):
        return self.attempt(run_id) / 'log'

    def result(self, run_id):
        return self.attempt(run_id) / 'result.json'

    def outputs(self, run_id):
        return self.attempt(run_id) / 'outputs'

    def planout(self, run_id):
        """What a tier-2 plan attempt produced, for its shards to mount."""
        return self.attempt(run_id) / 'planout'

    def ensure(self):
        for path in (self.runs, self.src):
            path.mkdir(parents=True, exist_ok=True)
        return self


def supervise(root, run_id, *, driver=None):
    """Run one admitted attempt to a receipt. Returns the result dictionary."""
    # Check ownership before constructing an Incus driver or touching the host.
    paths = Paths(root).ensure()
    with closing(Ledger(paths.ledger)) as owned:
        row = owned.get(run_id)
        remote = row is not None and row['destination'] == 'boat'
    if remote:
        from .overflow import supervise as supervise_overflow
        return supervise_overflow(root, run_id)
    paths = Paths(root).ensure()
    ledger = Ledger(paths.ledger)
    row = ledger.get(run_id)
    if row is None:
        raise SystemExit('no attempt %s' % run_id)
    if row['state'] == 'finished':
        return json.loads(paths.result(run_id).read_text())
    if row['state'] == 'queued':
        # Only a waiter admits a queued row (`waitlist`). A supervisor that
        # started one anyway would run a command the scheduler never made room for.
        raise SystemExit('attempt %s is queued, not admitted' % run_id)
    if (row['role'] or 'single') == 'parent':
        # A parent owns instances only through its children. Imported here
        # rather than at the top because the fan-out is written in terms of
        # this module's own steps.
        from .fanout import supervise_parent
        ledger.close()
        return supervise_parent(root, run_id, driver=driver)

    attempt = paths.attempt(run_id)
    attempt.mkdir(parents=True, exist_ok=True)
    plan = row_to_dict(row)
    driver = driver or IncusDriver(root=paths.root)
    # The ledger stores the fields it schedules on; the submitted plan is kept
    # whole beside the attempt, which is where the parts the *executor* needs but
    # the scheduler does not -- the cancel contract, the wall clock -- are read
    # from. No column, no migration, and an attempt written before this existed
    # reads as the default, which is the old behavior exactly.
    request = submitted_request(paths, run_id) or {}
    submitted = request.get('plan') or {}
    cancel = submitted.get('cancel') or {}
    # `PANDORA_WALL_SECONDS` in the run's own env remains the override: a job or
    # repository that sets it means it. Otherwise the job's declared
    # `timeout_minutes`, and thirty minutes for a plan that predates it.
    wall = plan['env'].get('PANDORA_WALL_SECONDS') or 60 * int(
        submitted.get('timeout_minutes') or 30)
    limits = Limits(memory_mib=row['reservation_mib'] or 2048,
                    ceiling_mib=row['ceiling_mib'] or 4096,
                    cpu_weight=100,
                    cpus_hint=row['cpus_hint'] or 1,
                    wall_seconds=int(wall),
                    cancel_signal=cancel.get('signal') or 'SIGKILL',
                    cancel_grace_ms=int(cancel.get('grace_ms') or 0))
    durations, marks = {}, time.monotonic()
    if row['queued_at'] and row['admitted_at']:
        # Time spent in the worker queue, kept with the other phases so `result`
        # and `stats` can say what a run waited for without the ledger.
        durations['queue'] = round(row['admitted_at'] - row['queued_at'], 2)
    log_handle = paths.log(run_id).open('a', buffering=1)
    instance = None
    outcome, layer, exit_code, evidence = 'infra_failed', 'engine', None, {}
    peak_mib, receipt_dict = 0, None
    preparing_clone = False
    # The tree the synthetic repository saw, the one a verdict names; None for
    # a job without one. `tree_failed` is why a job with one has no tree.
    tree = None
    tree_failed = None
    # None when the plan arms no write-back; otherwise always a record, so a
    # client can tell "proposed nothing" from "was never asked to".
    proposal = (writeback.incomplete('the run did not pass, so it proposes nothing', None)
                if writeback.patterns_of(plan['outputs']) else None)

    def mark(name):
        nonlocal marks
        durations[name] = round(time.monotonic() - marks, 2)
        marks = time.monotonic()

    def note(text):
        log_handle.write('pandora: ' + text + '\n')

    try:
        # The toolchain was written beside the attempt at submission time, so the
        # golden's identity is fixed by the request rather than by whatever the
        # engine happens to be configured with when the supervisor starts.
        worker = settle_toolchain(paths, run_id, row['source_path'], driver, note)
        toolchain = toolchain_of(worker)
        note('golden golden-%s: %s' % (toolchain.fingerprint(), pinning.describe(worker)))
        # `source` is used only on a cold build, to bake the toolchain's install
        # command and service images into the golden. A warm golden ignores it.
        golden = driver.prepare(toolchain, source=row['source_path'], log=note)
        record_built_from(paths, run_id, worker, golden, note)
        mark('prepare')
        ledger.update(run_id, state='running')
        limits = pin_cpus(paths, ledger, run_id, driver, limits)
        if limits.cpuset:
            evidence['cpuset'] = {'cpus': limits.cpuset, 'threads': limits.cpu_threads,
                                  'cores': limits.cpus_hint}
            note('cpu pin %s: %d core(s), %d thread(s)'
                 % (limits.cpuset, limits.cpus_hint, limits.cpu_threads))
        instance = driver.clone(golden, run_id, limits=limits)
        durations['clone'] = round(instance.clone_seconds, 2)
        durations['start'] = round(instance.start_seconds, 2)
        marks = time.monotonic()
        ledger.update(run_id, instance=instance.name)
        durations['inject'] = round(
            driver.inject(instance.name, row['source_path'], '/work', method='device-rsync'), 2)
        marks = time.monotonic()
        # Before the cache and before the command: the repository is part of
        # the source, and a job that declared it must never start without it.
        if submitted.get('git') == 'synthetic':
            seconds, tree, tree_failed = driver.synthetic_git(
                instance.name, '/work', request.get('git_marks') or {},
                'pandora %s' % row['input_id'])
            durations['git'] = round(seconds, 2)
            marks = time.monotonic()
            note('synthetic git repository in %.1fs' % durations['git'])
            if not tree:
                note('synthetic git tree not computed (%s); the run goes on, unsigned'
                     % tree_failed)
        if tree and hasattr(driver, 'input_inventory'):
            try:
                evidence['input_inventory'] = driver.input_inventory(instance.name, '/work', tree)
            except Exception as error:  # noqa: BLE001 - missing attestation disables reuse
                evidence['input_inventory_unavailable'] = type(error).__name__
        # Measure source before grafting generated plan/build files. A shard
        # must name the submitted tree, not a tree containing its plan JSON.
        graft = attempt / 'planout'
        if graft.is_dir():
            durations['graft'] = round(
                driver.inject(instance.name, graft, '/work', method='device-rsync-over'), 2)
            marks = time.monotonic()
        # turbo's remote cache, served by this worker on the runs' bridge
        # (`turbocache`). Probed, never required: a run the cache cannot serve
        # is slower, not wrong, so the reason goes in the log and the evidence.
        cache_env, why = turbocache.env_for(paths.root / 'turbo-cache', row['repo'])
        evidence['turbo_cache'] = ({'api': cache_env['TURBO_API'], 'team': cache_env['TURBO_TEAM']}
                                   if cache_env else {'error': why})
        note('turbo cache %s' % (cache_env['TURBO_API'] if cache_env else 'off: ' + why))
        evidence['cgroup'] = driver.harden(instance, limits)
        mark('harden')
        # A run whose bridge port is not isolated could reach, and be reached
        # by, every concurrent run (#172). Refused as a clone that cannot be
        # used, which is retryable, rather than run exposed.
        isolation = str((evidence['cgroup'] or {}).get('eth0.port_isolation', ''))
        if isolation.startswith('ERR'):
            raise CloneFailed('%s bridge port is not isolated: %s'
                              % (instance.name, isolation[4:]))
        canceled = {'yes': False}

        def tick():
            """One host-side check per sample: has anyone asked us to stop?"""
            if canceled['yes']:
                return 'cancel'
            fresh = ledger.get(run_id)
            if fresh is not None and fresh['cancel_requested']:
                canceled['yes'] = True
                return 'cancel'
            return None

        env = dict(plan['env'])
        env.pop('__toolchain__', None)
        if testreports.enabled(plan['outputs']):
            env['PANDORA_TEST_EVIDENCE'] = '/work/' + testreports.PATH
            env['PANDORA_TEST_EVIDENCE_RUN'] = run_id
        if execution_report.enabled(plan['outputs']):
            env['PANDORA_EXECUTION_REPORT'] = '/work/' + execution_report.PATH
            env['PANDORA_EXECUTION_RUN'] = run_id
        # The repository's own environment wins over the optional cache.
        for key, value in cache_env.items():
            env.setdefault(key, value)
        prepare_command = worker.get('prepare_command') or ''
        if prepare_command:
            # This runs in the private clone, against the transferred source.
            # It does not change the golden's fingerprint or the local lane.
            note('preparing transferred source')
            prep_limits = hint_now(paths, limits)
            if tick() == 'cancel':
                prep = Result(exit_code=-9, outcome='cancelled', seconds=0, usage=Usage())
            else:
                preparing_clone = True
                prep = driver.execute(instance, ['bash', '-c', prepare_command],
                                      env=execution_report.prepare_environment(env),
                                      cwd='/work', limits=prep_limits,
                                      on_log=log_handle.write, on_tick=tick)
                preparing_clone = False
                if prep.outcome == 'ok' and tick() == 'cancel':
                    prep = dataclasses.replace(prep, outcome='cancelled', exit_code=-9)
            durations['prepare_command'] = round(prep.seconds, 2)
            marks = time.monotonic()
            peak_mib = (prep.usage.memory_peak or 0) // 1048576
            if prep.outcome != 'ok':
                raise PreparationEnded(prep)
            note('transferred source prepared in %.1f s' % prep.seconds)
        # One line for everything between admission and the command, and the
        # sum is recorded as a phase of its own so the next estimate can use it.
        durations['boot'] = round(sum(durations.get(name, 0) for name in (
            'prepare', 'clone', 'start', 'inject', 'graft', 'git', 'harden',
            'prepare_command')), 2)
        note('instance ready in %.1f s' % durations['boot'])
        # PANDORA_CPUS is decided here, not at admission. A count pin is the
        # worker's configured count, read at the last moment so a manifest
        # change lands on the next run. The environment of a started process
        # cannot be rewritten, so the only moment this can be right is the
        # last one before the command starts. A cpuset pin was fixed at clone
        # and its physical cores are the number.
        limits = hint_now(paths, limits)
        ledger.update(run_id, cpus_hint=limits.cpus_hint)
        note(running_line(ledger, row, limits.cpus_hint))
        if execution_report.enabled(plan['outputs']):
            evidence['execution_report_cleared'] = execution_report.fresh_output(driver, instance)
            evidence['source_integrity'] = execution_report.source_integrity(
                driver, instance, evidence.get('input_inventory'))
            if not evidence['execution_report_cleared'] or not evidence['source_integrity']:
                note('generic execution reuse unavailable: report cleanup or source integrity unproven')
        queue_marker = attempt / 'batchqueue.json'
        if queue_marker.is_file():
            # A queue-fed shard is a session: claim a batch, run it, pull its
            # report, claim the next, until the parent queue drains or halts.
            result = queue_session(paths, ledger, run_id, plan, driver, instance,
                                   env=env, limits=limits, tick=tick, note=note,
                                   log=log_handle, marker=json.loads(
                                       queue_marker.read_text()))
        else:
            result = driver.execute(instance, plan['argv'], env=env,
                                    cwd=remote_cwd(plan['cwd']),
                                    limits=limits, on_log=log_handle.write,
                                    on_tick=tick)
        if execution_report.enabled(plan['outputs']):
            evidence['source_integrity'] = (evidence.get('source_integrity') is True and
                execution_report.source_integrity(driver, instance, evidence.get('input_inventory')))
        durations['execute'] = round(result.seconds, 2)
        marks = time.monotonic()
        peak_mib = max(peak_mib, (result.usage.memory_peak or 0) // 1048576)
        evidence.update({key: value for key, value in result.evidence.items()
                         if key not in ('samples', 'input_inventory', 'source_integrity', 'execution_report_cleared')})
        evidence['samples'] = result.evidence.get('samples', [])[-8:]
        exit_code = result.exit_code
        outcome, layer = {
            'ok': ('passed', 'command'),
            'failed': ('command_failed', 'command'),
            'oom': ('oom', 'watchdog'),
            'timeout': ('timed_out', 'watchdog'),
            'cancelled': ('cancelled', 'engine'),
            'lost': ('infra_failed', 'executor'),
        }[result.outcome]
        if result.outcome == 'lost':
            evidence['cause'] = 'instance-lost'

        ledger.update(run_id, state='collecting', peak_mib=peak_mib)
        collected = collect(driver, instance, plan['outputs'], paths.outputs(run_id))
        evidence['collected'] = collected
        if outcome == 'passed' and exit_code == 0:
            # Only a passing run proposes anything: a failed `--update` wrote
            # fixtures for a run that did not reach its verdict.
            # A proposal that cannot be made is a fact about the write-back,
            # not about the tests, so it never turns the verdict into a failure.
            try:
                proposal = writeback.collect(
                    lambda root, into: pull(driver, instance, root, into),
                    row['source_path'], attempt, plan['outputs']) or proposal
            except OSError as error:
                proposal = writeback.incomplete('the proposal could not be collected: %s'
                                                % error, writeback.INFRA_EXIT)
        mark('collect')
    except PreparationEnded as stopped:
        prep = stopped.result
        evidence['preparation'] = {'outcome': prep.outcome, 'exit_code': prep.exit_code,
                                   **{key: value for key, value in prep.evidence.items()
                                      if key != 'samples'}}
        evidence['samples'] = prep.evidence.get('samples', [])[-8:]
        outcome, layer, cause = {
            'failed': ('infra_failed', 'engine', 'prepare-command-failed'),
            'oom': ('oom', 'watchdog', 'prepare-command-oom'),
            'timeout': ('timed_out', 'watchdog', 'prepare-command-timeout'),
            'cancelled': ('cancelled', 'engine', 'prepare-command-cancelled'),
            'lost': ('infra_failed', 'executor', 'instance-lost'),
        }[prep.outcome]
        evidence['cause'] = cause
        evidence['error'] = 'transferred source preparation %s' % prep.outcome
        note(evidence['error'] + (' (exit %s)' % prep.exit_code
                                  if prep.exit_code is not None else ''))
    except (PrepareFailed, CloneFailed, ExecutionFailed, InstanceLost) as error:
        outcome, layer = 'infra_failed', 'executor'
        evidence['error'] = '%s: %s' % (type(error).__name__, error)
        evidence['cause'] = ('prepare-command-execution-failed' if preparing_clone
                             else retry.cause_of_exception(error))
        if preparing_clone:
            evidence['preparation'] = {'outcome': 'executor-error'}
        note(evidence['error'])
    except Exception as error:                      # noqa: BLE001 - recorded, never swallowed
        outcome, layer = 'infra_failed', 'engine'
        evidence['error'] = '%s: %s' % (type(error).__name__, error)
        evidence['cause'] = 'engine-error'
        note(evidence['error'])
    finally:
        if instance is not None:
            try:
                receipt = driver.destroy(instance)
                receipt_dict = dict(receipt.__dict__)
                receipt_dict['clean'] = receipt.clean
                durations['destroy'] = round(receipt.seconds, 2)
            except DestroyIncomplete as error:
                receipt_dict = dict(error.receipt)
                receipt_dict['clean'] = False
                # A run whose machine is still on the box has not finished, and
                # the operator must be told even if the tests passed.
                if outcome == 'passed':
                    outcome, layer = 'infra_failed', 'engine'
                    evidence['destroy_error'] = str(error)
                    evidence['cause'] = 'destroy-incomplete'
            except Exception as error:              # noqa: BLE001
                receipt_dict = {'clean': False, 'error': str(error)}
                if outcome == 'passed':
                    outcome, layer = 'infra_failed', 'engine'
                    evidence['cause'] = 'destroy-incomplete'
        log_handle.close()

    if outcome == 'passed' and exit_code != 0:
        outcome, layer = 'command_failed', 'command'
    if proposal is not None and outcome != 'passed':
        # A destroy that did not come back clean turned a pass into a failure
        # after the proposal was made. The proposal goes with the pass.
        proposal = writeback.incomplete('the run did not pass, so it proposes nothing', None)
    learned = None
    if peak_mib > 0:
        # Learned before the row finishes, not after: a class change is said on
        # this run's stderr, and a client stops reading the log once the row
        # says `finished`. Never fatal: a run whose learning failed still gets
        # its verdict, or it would stay `running` forever.
        try:
            with gate(paths.root):
                store = admission.Store(str(paths.peaks))
                try:
                    scheduler = Scheduler(ledger, store, budget_mib=budget_of(paths),
                                          max_running=max_running_of(paths)[0],
                                          cpus_per_run=cpus_per_run_of(paths)[0])
                    learned = scheduler.learn(ledger.get(run_id), peak_mib, outcome)
                finally:
                    store.close()
        except Exception as error:                  # noqa: BLE001 - recorded, never fatal
            evidence['learn_error'] = '%s: %s' % (type(error).__name__, error)
            learned = None
        line = size_line((learned or {}).get('size_change'))
        if line:
            try:
                with paths.log(run_id).open('a') as handle:
                    handle.write('pandora: ' + line + '\n')
            except OSError:
                pass
    extra = {'writeback': proposal} if proposal is not None else {}
    if learned is not None:
        extra['learned'] = learned
    # Read the final pin and finish under the same gate as a rebalance. A move
    # between those steps would otherwise leave stale evidence again.
    with gate(paths.root):
        current = ledger.get(run_id)
        if evidence.get('cpuset') and current['cpuset']:
            evidence['cpuset'] = dict(evidence['cpuset'], cpus=current['cpuset'])
        result_json = write_result(paths, ledger, run_id, outcome=outcome, layer=layer,
                                   exit_code=exit_code, peak_mib=peak_mib,
                                   durations=durations, evidence=evidence, receipt=receipt_dict,
                                   extra=extra or None, tree=tree, tree_failed=tree_failed)
    # This run's cores are free now; spread any runs that share cores onto them.
    rebalance_cpus(paths, ledger, driver)
    ledger.close()
    return result_json


def running_line(ledger, row, cpus_hint):
    """`running (typical 4m10s for check; cpus 8)`, from the ledger alone.

    The typical time is the median of this job's last few verdicts in the same
    role -- a shard is compared with shards, a whole run with whole runs -- and
    is left out entirely when there are too few of them to mean anything.
    """
    role = row['role'] or 'single'
    try:
        expected = history.typical(ledger, row['repo'], row['job'], role=role)
    except Exception:                               # noqa: BLE001 - a courtesy, never a verdict
        expected = None
    parts = []
    if expected is not None:
        parts.append('typical %s %s %s' % (history.fmt_seconds(expected),
                                           'per shard of' if role == 'shard' else 'for',
                                           row['job']))
    parts.append('cpus %d' % cpus_hint)
    return 'running (%s)' % '; '.join(parts)


def cpus_now(paths):
    """The pin's width in threads: what `nproc` reports inside a run.

    With a count pin it is also `PANDORA_CPUS`; with a cpuset pin
    (`pin_cpus`) `PANDORA_CPUS` is the physical cores in that many threads.
    One number for every run, from the manifest or a quarter of the host's
    threads. It does not move with how many siblings were admitted, which is
    what makes a run's memory appetite a property of the job and learnable.
    """
    return cpus_per_run_of(paths)[0]


def hint_now(paths, limits):
    """`limits` with the `PANDORA_CPUS` a command starting now is told.

    A cpuset pin keeps the physical cores `pin_cpus` counted: the instance is
    already pinned and the number must describe that pin. A count pin rereads
    the worker's configured count."""
    if limits.cpuset:
        return limits
    return dataclasses.replace(limits, cpus_hint=cpus_now(paths))


def pin_cpus(paths, ledger, run_id, driver, limits):
    """Choose this run's host CPUs on physical-core boundaries (#201).

    The width is the worker's pin in threads (`cpus_now`). When the driver can
    read the host's topology, the run gets whole cores, the least used by the
    other live runs' cpusets, chosen and recorded under the admission lock so
    two runs starting together do not both take the same idle cores. The
    returned limits carry the list, its width, and its physical cores as
    `PANDORA_CPUS`. When the topology is unknown, the run keeps the count pin
    Incus places, as before.
    """
    width = cpus_now(paths)
    counted = dataclasses.replace(limits, cpus_hint=width, cpuset='', cpu_threads=0)
    cores = topology_of(driver)
    if not cores:
        return counted
    with gate(paths.root):
        held = []
        for row in ledger.live():
            if row['run_id'] == run_id or not row['cpuset'] or row['state'] == 'queued':
                continue
            try:
                held.append(cpuset.parse_list(row['cpuset']))
            except ValueError:
                continue
        chosen = cpuset.allocate(cores, width, held)
        text = cpuset.format_list(chosen)
        ledger.update(run_id, cpuset=text)
    return dataclasses.replace(limits, cpuset=text, cpu_threads=len(chosen),
                               cpus_hint=cpuset.physical_cores(cores, chosen))


def topology_of(driver):
    """The driver's host cores, or None when it has no reader or it fails."""
    reader = getattr(driver, 'topology', None)
    try:
        cores = reader() if callable(reader) else None
    except Exception:                               # noqa: BLE001 - fall back, never fail a run
        return None
    return cores if cores and isinstance(cores, (tuple, list)) else None


def rebalance_cpus(paths, ledger, driver):
    """Move live runs that share cores onto cores a finished run left idle.

    A cpuset is chosen when a run starts, and Incus does not rebalance an
    explicit list the way it rebalances a count. Without this, two runs that
    started on a full host share their cores for life while the rest of the
    host idles. Called when a run ends, under the admission lock so it cannot
    interleave with `pin_cpus`. The most recently admitted sharing run moves
    first. Only rows with an instance can move (a row between `pin_cpus` and
    its clone keeps its list and counts as held). Each move is
    `limits.cpu=<list>` on the running container, then the ledger; a move that
    cannot be made leaves its run where it was and the plan continues with
    that in mind. The repin's timeout is short because the admission lock is
    held across it. Returns the moves made, {run_id: list}. Never raises.
    """
    cores = topology_of(driver)
    repin = getattr(driver, 'repin', None)
    if not cores or not callable(repin):
        return {}
    made = {}
    try:
        with gate(paths.root):
            rows = sorted((row for row in ledger.live()
                           if row['cpuset'] and row['state'] in ('admitted', 'running',
                                                                 'collecting')),
                          key=lambda row: (row['admitted_at'] or 0, row['created']))
            placed, instances, previous = [], {}, {}
            for row in rows:
                try:
                    placed.append((row['run_id'], cpuset.parse_list(row['cpuset'])))
                except ValueError:
                    continue
                instances[row['run_id']] = row['instance']
                previous[row['run_id']] = row['cpuset']

            def move(run_id, chosen):
                if not instances.get(run_id):
                    return False
                text = cpuset.format_list(chosen)
                try:
                    repin(instances[run_id], text)
                except Exception:                   # noqa: BLE001 - it keeps its old list
                    return False
                ledger.update(run_id, cpuset=text)
                made[run_id] = text
                try:
                    with paths.log(run_id).open('a') as handle:
                        handle.write('pandora: cpu repin %s -> %s\n' % (previous[run_id], text))
                except OSError:
                    pass  # The move already happened; logging cannot undo it.
                return True

            cpuset.rebalance(cores, placed, apply=move)
    except Exception:                               # noqa: BLE001 - never fails the ending run
        return made
    return made


def cpus_per_run_of(paths, threads=None):
    """The per-run core pin for this worker, and where it came from.

    `PANDORA_CPUS_PER_RUN` in the environment wins, then a positive
    `cpus_per_run` the manifest wrote into the engine root, then a quarter of
    the host's threads. Returns (pin, source)."""
    override = os.environ.get('PANDORA_CPUS_PER_RUN') or ''
    if override.isdigit() and int(override) > 0:
        return int(override), 'PANDORA_CPUS_PER_RUN'
    configured = read_text(Path(paths.root) / 'cpus_per_run') or '0'
    if configured.isdigit() and int(configured) > 0:
        return int(configured), 'manifest cpus_per_run'
    threads = threads or os.cpu_count() or 1
    return derived_cpus_per_run(threads), 'threads %d / 4' % threads


def remote_cwd(relative):
    """Where a command runs in the instance: `/work`, plus the job's `run.cwd`.

    The source is always injected at `/work`; `run.cwd` is the worktree-relative
    directory the job declared it runs from, so the remote answer is `/work`
    joined with it. The instance is the only place this string is used.
    """
    return '/work' if not relative or relative == '.' else '/work/' + relative.strip('/')


def take_ownership(into):
    """Make what `incus file pull` left at `into` this user's to read and delete.

    The pull runs under sudo, so what lands is owned by root with the instance's
    own modes. The engine runs as an ordinary user: it hands these files to
    rsync, and retention deletes them. A pull that fails part way leaves files
    too, so this runs whether or not the pull succeeded.
    """
    subprocess.run(['sudo', 'chown', '-R', '%d:%d' % (os.getuid(), os.getgid()), str(into)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    subprocess.run(['chmod', '-R', 'u+rwX', str(into)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def collect(driver, instance, outputs, into):
    """Pull every declared artifact path out of the instance.

    A declared path that produced nothing is reported as `missing`. It is never
    reported as an empty success, because "the report is not there" and "the
    report says zero failures" are different facts and only one of them is good.
    """
    into = Path(into)
    into.mkdir(parents=True, exist_ok=True)
    got, targets = {}, []
    try:
        for output in outputs:
            if output['kind'] != 'artifacts':
                continue
            for path in output['paths']:
                guest = '/work/' + path.lstrip('/')
                target = into / path
                target.parent.mkdir(parents=True, exist_ok=True)
                targets.append(target)
                code, _, err = driver.incus('file', 'pull', '-r', instance.name + guest,
                                            str(target.parent), check=False, timeout=900)
                got[path] = 'present' if code == 0 and target.exists() else 'missing'
    finally:
        if any(target.exists() for target in targets):
            take_ownership(into)
    return got


def pull(driver, instance, relative, into):
    """`/work/<relative>` out of an instance into `into`, owned by this user.

    False when the instance had nothing there. The ownership fix is the same one
    `collect` needs, for the same reason: `incus file pull` runs under sudo.
    """
    guest = '/work/' + relative.lstrip('/') if relative else '/work'
    try:
        code, _, _ = driver.incus('file', 'pull', '-r', instance.name + guest, str(into),
                                  check=False, timeout=900)
    finally:
        if Path(into).exists():
            take_ownership(into)
    return code == 0


# Worst-first, for the session's verdict over its batches.
BATCH_SEVERITY = {'cancelled': 6, 'lost': 5, 'oom': 4, 'timeout': 3, 'failed': 2, 'ok': 1}


def queue_session(paths, ledger, run_id, plan, driver, instance, *, env, limits,
                  tick, note, log, marker):
    """A shard as a session: pull batches off the parent's queue until it ends.

    Each batch is one `execute` on the same instance -- the boot is paid once --
    with its spec pushed to `.pandora/batch.json` and its report pulled back
    out per batch, so a shard that dies loses only the batch it was on. The
    runner contract is three variables: PANDORA_BATCH_FILE (the spec),
    PANDORA_BATCH_INDEX, and PANDORA_BATCH_REPORT (where the ids it ran go).
    """
    queue = batches.Queue(marker['queue'])
    batch_dir = paths.attempt(run_id) / 'batches'
    batch_dir.mkdir(exist_ok=True)
    rows, seconds, peak = [], 0.0, 0
    worst = None
    while True:
        if tick() == 'cancel':
            break
        spec = queue.claim(run_id)
        if spec is None:
            break
        seq, ids = spec['batch'], spec['testIds']
        note('batch %d: %d test%s (attempt %d)'
             % (seq, len(ids), '' if len(ids) == 1 else 's', spec['attempt']))
        spec_file = batch_dir / 'spec.json'
        spec_file.write_text(json.dumps({'batch': seq, 'testIds': ids}))
        driver.incus('file', 'push', '-p', str(spec_file),
                     instance.name + '/work/' + sharding.BATCH_PATH,
                     check=False, timeout=60)
        report_rel = sharding.batch_report(seq)
        batch_env = dict(env)
        batch_env.update({'PANDORA_BATCH_FILE': sharding.BATCH_PATH,
                          'PANDORA_BATCH_INDEX': str(seq),
                          'PANDORA_BATCH_REPORT': report_rel})
        result = driver.execute(instance, plan['argv'], env=batch_env,
                                cwd=remote_cwd(plan['cwd']), limits=limits,
                                on_log=log.write, on_tick=tick)
        seconds += result.seconds
        peak = max(peak, (result.usage.memory_peak or 0) // 1048576)
        if result.outcome == 'lost':
            # The instance is gone, so no report can exist. Leave the lease
            # open: the parent requeues it once this run's row is finished.
            rows.append({'batch': seq, 'attempt': spec['attempt'],
                         'outcome': 'lost', 'exit': result.exit_code,
                         'seconds': round(result.seconds, 2), 'tests': len(ids),
                         'report': False})
            worst = result
            break
        pulled = pull(driver, instance, report_rel, batch_dir)
        queue.complete(seq, run_id, outcome=result.outcome, report=pulled)
        rows.append({'batch': seq, 'attempt': spec['attempt'],
                     'outcome': result.outcome, 'exit': result.exit_code,
                     'seconds': round(result.seconds, 2), 'tests': len(ids),
                     'report': pulled})
        if worst is None or (BATCH_SEVERITY.get(result.outcome, 0)
                             > BATCH_SEVERITY.get(worst.outcome, 0)):
            worst = result
        if result.outcome != 'ok' and not marker.get('keep_going'):
            # Mirror the static rule -- a failure stops new dispatch -- at its
            # queue shape: this shard stops pulling, and the parent's halt
            # stops its siblings' next claims rather than their current batch.
            note('batch %d did not pass; this shard stops pulling' % seq)
            break
    if worst is None:
        # The queue drained before this shard claimed anything. That is a pass
        # -- a narrow window at the tail is normal, not a shard that ran zero.
        worst = Result(exit_code=0, outcome='ok', seconds=0.0,
                       usage=Usage(), evidence={})
    evidence = dict(worst.evidence)
    evidence['batches'] = rows
    return Result(exit_code=worst.exit_code, outcome=worst.outcome,
                  seconds=seconds, usage=Usage(memory_peak=peak * 1048576),
                  evidence=evidence)


def write_result(paths, ledger, run_id, *, outcome, layer, exit_code, peak_mib,
                 durations, evidence, receipt, extra=None, tree=None, tree_failed=None,
                 suite_report=None, overflow=False):
    # Signed before the row says `finished`, not after: a client reads the
    # result as soon as the row is finished, and signing calls `ssh-keygen`.
    finished = time.time()
    def note(text):
        with paths.log(run_id).open('a') as handle:
            handle.write('pandora: ' + text + '\n')
    golden, golden_pins = golden_and_pins(paths, run_id)
    row_before = row_to_dict(ledger.get(run_id)) or {}
    report, report_reason = testreports.load(paths.outputs(run_id), row_before.get('outputs'), run_id)
    if execution_report.enabled(row_before.get('outputs')):
        if evidence.get('execution_report_cleared') is True and evidence.get('source_integrity') is True:
            report, report_reason = execution_report.load(paths.outputs(run_id), row_before.get('outputs'), run_id)
        else:
            report, report_reason = None, 'execution_source_or_freshness_unproven'
    binding = ({key: report[key] for key in ('sha256', 'bytes')} if report else None)
    if binding is not None:
        binding['execution_seconds'] = durations.get('execute')
    signed = verdict.decide(paths.root, row_before,
                            outcome=outcome, tree=tree, finished=finished,
                            golden=golden, golden_pins=golden_pins, note=note,
                            tree_failed=tree_failed, test_evidence=binding,
                            input_inventory=evidence.get('input_inventory'),
                            source_integrity=evidence.get('source_integrity'))
    if suite_report is not None:
        try:
            if outcome != 'passed' or row_before.get('role') != 'parent':
                raise ValueError('suite_parent_not_passed')
            signature, report = suite.sign(paths.root, row_before, suite_report,
                finished=finished, golden=golden, golden_pins=golden_pins)
            signed = {'tree': suite_report['source_tree'], 'verdict': signature,
                      'verdict_skipped': None}
        except Exception as error:  # noqa: BLE001 - observations cannot fail a run
            report = None
            signed['verdict_skipped'] = 'suite_not_signed:%s' % str(error)[:120]
    row = ledger.finish(run_id, outcome=outcome, exit_code=exit_code, peak_mib=peak_mib,
                        durations=durations, evidence=evidence, receipt=receipt,
                        finished=finished, overflow=overflow)
    item = row_to_dict(row)
    result = {
        'version': RESULT_VERSION,
        'run_id': run_id,
        'request_id': item['request_id'],
        'repo': item['repo'],
        'job': item['job'],
        'input_id': item['input_id'],
        # The earlier whole attempt of this job over the same source tree. The
        # tree digest only: argv, environment and cwd are not compared, so
        # `journey S0-01` and `journey S0-01 --update` share it. Named for that.
        'same_tree_as': item['same_input_as'],
        # The pre-rename key, kept for one release so a script reading
        # `pandora result --json` does not break. Remove after v0.2.
        'same_input_as': item['same_input_as'],
        'argv': item['argv'],
        # The command's own exit, exactly as the instance reported it. -9 means
        # the watchdog or a cancel killed it; it is not the code a caller gets.
        'observed_exit': exit_code,
        # What the client exits with. The command's own code when the command
        # reached a verdict; a named Pandora code otherwise.
        'cli_exit': cli_exit(outcome, exit_code),
        'outcome': outcome,
        'layer': layer,
        'size_class': item['size_class'],
        # What `pandora.toml` declared, and the class the run was admitted in:
        # they differ once the worker has learned the job's size (`learn`).
        'size_declared': item.get('size_declared') or item['size_class'],
        'size_used': item['size_class'],
        'reservation_mib': item['reservation_mib'],
        'ceiling_mib': item['ceiling_mib'],
        'cpus_hint': item['cpus_hint'],
        'peak_mib': peak_mib,
        'instance': item['instance'],
        'receipt': receipt,
        'durations': durations,
        'evidence': evidence,
        'created': item['created'],
        'finished': item['finished'],
        'wall_seconds': round((item['finished'] or 0) - item['created'], 2),
        'role': item.get('role') or 'single',
        'shard': ('%s/%s' % (item['shard_index'], item['shard_total'])
                  if item.get('shard_index') else None),
        'parent': item.get('parent'),
        'retry_of': item.get('retry_of'),
        # Which client daemon submitted it (`user@host` or `[client] name`);
        # None from a client that predates attribution.
        'client': item.get('client'),
        # The git tree the run saw, and a signed statement that it passed over
        # it, or why there is none (`verdict`).
        'tree': signed['tree'],
        'verdict': signed['verdict'],
        'verdict_skipped': signed['verdict_skipped'],
    }
    if report is not None and signed['verdict']:
        result['test_evidence'] = report
    if report_reason is not None:
        result['test_evidence_skipped'] = report_reason
    result.update(extra or {})
    # Evidence of non-determinism, recorded where both attempts can be seen.
    # Never a reason to run anything again; only a reason to say so.
    try:
        pair = history.flaky(ledger, run_id, outcome)
    except Exception:                               # noqa: BLE001 - a courtesy, never a verdict
        pair = None
    if pair is not None:
        result['flaky'] = pair
    # Attached at collect time, from evidence already in hand. The two rules
    # that need the Mac -- a gitignored path and worktree drift -- come back as
    # None here and are filled in by the client, which has the worktree.
    named = hint_named(facts_from_result(result))
    result['hint'] = named[1] if named else None
    if named:
        result['hint_rule'] = named[0]
    paths.attempt(run_id).mkdir(parents=True, exist_ok=True)
    write_json(paths.result(run_id), result)
    if pair is not None:
        # After the file, not before: a reader that sees `finished` looks for it.
        ledger.update(run_id, flaky_with=pair['with'])
    return result


def golden_of(paths, run_id):
    """The fingerprint that names this attempt's golden (`golden-<fp>`), or None."""
    return golden_and_pins(paths, run_id)[0]


def golden_and_pins(paths, run_id):
    """(fingerprint, golden_pins) of this attempt's toolchain, (None, None) when
    it cannot be read. Both come from the one resolved `toolchain.json`, so the
    verdict names the golden `prepare` launched."""
    try:
        spec = json.loads((paths.attempt(run_id) / 'toolchain.json').read_text())
        return toolchain_of(spec).fingerprint(), pinning.golden_pins(spec)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, None


def settle_toolchain(paths, run_id, source, driver, note=lambda text: None):
    """The attempt's toolchain with its pins resolved, written back to disk.

    The client asks for a golden by recipe; this is where the worker names it
    (`pinning`). Once per attempt: a `toolchain.json` that already has `pins`
    -- a supervisor restarted, or a fan-out child that copied its parent's --
    is returned as it is, so every reader of the file sees one name.
    """
    path = paths.attempt(run_id) / 'toolchain.json'
    spec = json.loads(path.read_text())
    if 'pins' in spec:
        return spec
    settled = pinning.settle(spec, paths.root, driver,
                             lambda item: 'golden-' + toolchain_of(item).fingerprint(),
                             source=source)
    for line in settled.get('pin_notes') or ():
        note('golden pin ' + line)
    staged = path.with_name('.toolchain.json.tmp')
    staged.write_text(json.dumps(settled))
    os.replace(staged, path)
    return settled


def record_built_from(paths, run_id, spec, golden, note=lambda text: None):
    """Write `built_from` into the attempt's `toolchain.json` when the golden
    was not launched from its pinned image (the alias fallback in `prepare`),
    so the verdict's `golden_pins` says what the machine really is. It never
    changes the golden's name: `toolchain_of` does not read it."""
    built_from = getattr(golden, 'built_from', '') or ''
    pinned = (spec.get('pins') or {}).get('base_image')
    if not built_from or built_from == pinned:
        return spec
    note('golden %s was built from image %s, not its pinned image %s'
         % (golden.name, built_from[:12], (pinned or 'unresolved')[:12]))
    path = paths.attempt(run_id) / 'toolchain.json'
    updated = dict(spec, built_from=built_from)
    staged = path.with_name('.toolchain.json.tmp')
    staged.write_text(json.dumps(updated))
    os.replace(staged, path)
    return updated


def write_json(path, payload):
    """Replace a result file whole. A fan-out parent polls these while they are
    written, and a truncated file read mid-write is a JSON error it reports as
    an engine failure of a child that passed."""
    temp = Path(str(path) + '.tmp')
    temp.write_text(json.dumps(payload, indent=1, sort_keys=True) + '\n')
    temp.replace(path)


def cli_exit(outcome, exit_code):
    from ..exits import CANCELED, INFRA
    if outcome in ('passed', 'command_failed'):
        return exit_code if exit_code is not None else INFRA
    if outcome == 'cancelled':
        return CANCELED
    if outcome in ('oom', 'timed_out'):
        # The run did not produce a verdict. Reporting the command's -9 as if it
        # were its own exit would let a caller mistake a killed run for a test
        # failure, so these get the infrastructure code instead.
        return INFRA
    return INFRA


def budget_of(paths):
    """Host memory the scheduler may hand out, less a floor for the host itself."""
    override = os.environ.get('PANDORA_BUDGET_MIB')
    if override and override.isdigit():
        return int(override)
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemTotal:'):
                total = int(line.split()[1]) // 1024
                return max(admission.FLOOR_MIB, total - 1536)
    except OSError:
        pass
    return 4096


def derived_max_running(threads):
    """The run cap a host earns from its threads: every admitted run keeps at
    least two, and a tiny host still admits two so a fan-out can fan.

    Memory admission is learned per job and disk has its floor; this is the
    only thing that keeps runs from starving each other of CPU, and a
    starved browser suite does not refuse cleanly, it times out and is
    charged as a real failure."""
    return max(2, int(threads or 0) // 2)


def max_running_of(paths, threads=None):
    """The concurrent-run cap for this worker, and where it came from.

    `PANDORA_MAX_RUNNING` in the environment wins, then a positive
    `max_running` the manifest wrote into the engine root, then the host's
    threads. Returns (cap, source)."""
    override = os.environ.get('PANDORA_MAX_RUNNING') or ''
    if override.isdigit() and int(override) > 0:
        return int(override), 'PANDORA_MAX_RUNNING'
    configured = read_text(Path(paths.root) / 'max_running') or '0'
    if configured.isdigit() and int(configured) > 0:
        return int(configured), 'manifest max_running'
    threads = threads or os.cpu_count() or 1
    return derived_max_running(threads), 'threads %d / 2' % threads


def disk_headroom(paths, driver=None, *, timeout=None):
    """Whether the pool has room for another run. See `IncusDriver.capacity`.

    Memory admission has a ledger to reason with; disk has none, so this is a
    floor and nothing cleverer. The floor is the worker's, read from the
    manifest `pandora worker provision` wrote, with an environment override for
    a person who needs to open the gate by hand.
    """
    floor = os.environ.get('PANDORA_DISK_FLOOR_GIB') or ''
    if not floor.isdigit():
        floor = read_text(Path(paths.root) / 'disk_floor') or '4'
    return (driver or IncusDriver(root=paths.root)).capacity(
        floor_gib=int(floor) if floor.isdigit() else 4,
        **({'timeout': timeout} if timeout is not None else {}))


def read_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ''


def spawn(root, run_id, *, python=None):
    """Start the supervisor detached, so the SSH call that asked for it can end."""
    return detach(root, run_id, 'supervise', python=python)


def spawn_waiter(root, run_id, *, python=None):
    """Start a queued row's waiter detached (`waitlist.wait`). Same shape, other verb."""
    return detach(root, run_id, 'wait', python=python)


def detach(root, run_id, verb, *, python=None):
    paths = Paths(root).ensure()
    attempt = paths.attempt(run_id)
    attempt.mkdir(parents=True, exist_ok=True)
    stderr = (attempt / ('supervisor.err' if verb == 'supervise' else verb + '.err')).open('a')
    attribution = []
    if verb == 'wait':
        with closing(Ledger(paths.ledger)) as ledger:
            row = ledger.get(run_id)
            if row is not None and row['client']:
                attribution = ['--client', row['client']]
    proc = subprocess.Popen(
        # `--root` is a parser-level option, so it must precede the subcommand;
        # after it, argparse hands the whole thing to the subparser and refuses.
        [python or 'python3', '-m', 'pandora.engine.service',
         '--root', str(paths.root), verb, '--run', run_id, *attribution],
        stdin=subprocess.DEVNULL, stdout=stderr, stderr=stderr,
        start_new_session=True, cwd=str(Path(__file__).resolve().parents[2]))
    stderr.close()
    return proc.pid


def reconcile(root, *, driver=None):
    """After an engine restart, say honestly what happened to every live row.

    A supervisor whose pid is still alive is re-adopted and left alone. One whose
    pid is gone cannot be resumed -- its `execute` loop held the only handle on
    the instance -- so the row becomes `infra_failed` and its instance is
    destroyed. What it must never become is `passed`.
    """
    paths = Paths(root).ensure()
    ledger = Ledger(paths.ledger)
    driver = driver or IncusDriver(root=paths.root)
    adopted, failed = [], []
    for row in ledger.live():
        pid = row['supervisor_pid']
        if pid and alive(pid):
            adopted.append(row['run_id'])
            continue
        if row['destination'] == 'boat':
            # The remote command may still be running. Only its durable broker
            # may settle it; a missing local relay is never supervisor-gone.
            with gate(paths.root):
                current = ledger.get(row['run_id'])
                if current['state'] != 'finished':
                    ledger.update(row['run_id'], supervisor_pid=spawn(paths.root, row['run_id']))
            adopted.append(row['run_id'])
            continue
        if (row['state'] == 'queued' and row['queued_at'] and not pid
                and (row['role'] or 'single') == 'single' and row['queue_deadline']):
            # A queued run has started nothing, so a waiter that died with the
            # engine is simply started again: same row, same place in the
            # queue, same deadline. The waiter expires it if the bound passed.
            # Only a row `submit` queued: a waiting shard belongs to its
            # parent's loop, and a waiter of its own would admit it twice.
            waiter = row['waiter_pid']
            if not (waiter and alive(waiter)):
                ledger.update(row['run_id'], waiter_pid=spawn_waiter(paths.root, row['run_id']))
            adopted.append(row['run_id'])
            continue
        if row['state'] == 'queued' and row['parent']:
            # A shard or plan step not yet admitted: nothing of it ran, and its
            # parent's loop is what admits it. While that parent lives, the row
            # is the parent's, not an orphan.
            owner = ledger.get(row['parent'])
            if owner is not None and owner['supervisor_pid'] and alive(owner['supervisor_pid']):
                adopted.append(row['run_id'])
                continue
        evidence = {'reason': 'supervisor %s gone at engine restart' % (pid or 'never recorded'),
                    'cause': 'supervisor-gone'}
        receipt = None
        if row['instance']:
            try:
                from ..executor.interface import Instance
                gone = driver.destroy(Instance(name=row['instance'], run_id=row['run_id'],
                                               golden=''))
                receipt = dict(gone.__dict__)
                receipt['clean'] = gone.clean
            except Exception as error:               # noqa: BLE001
                receipt = {'clean': False, 'error': str(error)}
        write_result(paths, ledger, row['run_id'], outcome='infra_failed', layer='engine',
                     exit_code=None, peak_mib=row['peak_mib'] or 0,
                     durations=row_to_dict(row)['durations'], evidence=evidence,
                     receipt=receipt)
        failed.append(row['run_id'])
    for row in ledger.db.execute("SELECT * FROM attempts WHERE state='finished' AND destination='boat'"):
        if ((paths.attempt(row['run_id']) / 'overflow-policy.json').is_file()
                and ((paths.attempt(row['run_id']) / 'overflow-ack.pending').exists()
                or not paths.result(row['run_id']).is_file())
                and not (row['supervisor_pid'] and alive(row['supervisor_pid']))):
            ledger.update(row['run_id'], supervisor_pid=spawn(paths.root, row['run_id']))
            adopted.append(row['run_id'])
    ledger.close()
    return {'adopted': adopted, 'infra_failed': failed}


def alive(pid):
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    return True


def retain(root, *, keep_seconds=86400, keep_failed_seconds=86400):
    """Delete attempt directories older than the retention window.

    A stub on purpose, and named as one: it deletes directories and leaves the
    ledger rows, because the rows are what `same_tree_as` and the learned
    reservations are built on and they cost bytes rather than gigabytes.

    A supervisor killed while it copied artifacts leaves files owned by root, so
    a directory that cannot be deleted gets its ownership fixed and one more
    try. If that fails too, it goes in `failed` with its error and the rest are
    still deleted: one bad directory must not stop the disk from being freed.
    The command exits 1 when `failed` is not empty.
    """
    import shutil
    paths = Paths(root).ensure()
    ledger = Ledger(paths.ledger)
    removed, kept, failed = [], [], {}
    cutoff = time.time() - keep_seconds
    failed_cutoff = time.time() - keep_failed_seconds
    rows = ledger.db.execute(
        "SELECT run_id, state, outcome, finished, created FROM attempts WHERE state='finished'")
    for row in rows:
        directory = paths.attempt(row['run_id'])
        if not directory.is_dir() or row['state'] != 'finished':
            continue
        if (directory / 'overflow-ack.pending').exists():
            kept.append(row['run_id'])
            continue
        finished = row['finished'] or row['created']
        limit = failed_cutoff if row['outcome'] != 'passed' else cutoff
        if finished < limit:
            try:
                try:
                    shutil.rmtree(directory)
                except PermissionError:
                    take_ownership(directory)
                    shutil.rmtree(directory)
            except OSError as exc:
                if directory.exists():
                    failed[row['run_id']] = str(exc)
                    continue
            removed.append(row['run_id'])
        else:
            kept.append(row['run_id'])
    src_removed = gc_sources(paths, ledger)
    ledger.close()
    return {'removed': removed, 'kept': len(kept), 'failed': failed,
            'src_removed': src_removed}


def gc_sources(paths, ledger, *, grace_seconds=3600, keep=4,
               ship_timeout=1800, now=None):
    """Delete src snapshots nothing can still need. Returns what it removed.

    A snapshot is collectible only when all three hold: it is not the
    transfer's `latest` link-dest base, no live attempt's row names its input
    (the row is claimed at submit, before the source is ever read), and its
    directory mtime predates the grace window. Transfer refreshes that mtime
    on publication and reuse, protecting the ship-to-submit gap. Collection
    holds the admission lock across the ledger read and deletion, so a new
    claim or cache refresh cannot race that decision. A published snapshot's
    content is immutable: re-shipping the same input keeps the existing tree.

    The newest `keep` collectible snapshots survive as the re-ship cache and
    as extra link-dest bases. `.partial.` staging directories older than the
    ship timeout are orphans: a live ship cannot outlive rsync's own timeout.
    """
    with gate(paths.root):
        return _gc_sources_locked(paths, ledger, grace_seconds=grace_seconds,
                                  keep=keep, ship_timeout=ship_timeout, now=now)


def _gc_sources_locked(paths, ledger, *, grace_seconds, keep, ship_timeout, now):
    import shutil
    now = time.time() if now is None else now
    live_inputs, live_paths = set(), set()
    for row in ledger.live():
        live_inputs.add(row['input_id'])
        live_paths.add(row['source_path'])
    removed = []
    if not paths.src.is_dir():
        return removed
    for repo in sorted(paths.src.iterdir()):
        if not repo.is_dir():
            continue
        latest = os.path.realpath(repo / 'latest')
        candidates = []
        for entry in repo.iterdir():
            # Anything that vanishes mid-scan -- a concurrent pass or a ship's
            # own staging cleanup -- is simply not ours to collect.
            try:
                if not entry.is_dir() or entry.is_symlink():
                    continue
                age = now - entry.stat().st_mtime
            except OSError:
                continue
            if '.partial.' in entry.name:
                if age > ship_timeout:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed.append(entry.name)
                continue
            if (entry.name in live_inputs or str(entry) in live_paths
                    or os.path.realpath(entry) == latest or age < grace_seconds):
                continue
            candidates.append((age, entry))
        candidates.sort()
        for _, entry in candidates[keep:]:
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
    return removed


def stop_group(pid):
    try:
        os.killpg(int(pid), signal.SIGTERM)
        return True
    except (OSError, ValueError, TypeError):
        return False
