"""The worker queue and learned size classes (rulings of 2026-09-24).

Engine side, with the real ledger, scheduler and service, and every detached
process faked: `runner.spawn` and `runner.spawn_waiter` record what they would
have started, and the waiter is driven by calling `waitlist.wait` in-process
with a fake clock. Nothing here starts a process or talks to Incus.
"""
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from pandora.engine import admission, runner, scheduler as scheduler_module, service, waitlist
from pandora.engine.ledger import Ledger
from pandora.engine.scheduler import Scheduler
from pandora.engine.admission import HISTORY
from pandora.tests.test_admission import EICHLER
from pandora.tests.test_engine import PLAN, FakeDriver, claim


class Engine(unittest.TestCase):
    """A real engine root with detached processes recorded instead of started."""

    BUDGET = '8192'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'engine'
        # Under <engine_root>/src: submit refuses a source anywhere else.
        self.source = self.root / 'src' / 'demo' / 'input-a'
        self.source.mkdir(parents=True)
        self.spawned, self.waiters = [], []
        for patch in (
                mock.patch.dict(os.environ, {'PANDORA_BUDGET_MIB': self.BUDGET}),
                mock.patch.object(runner, 'spawn', lambda root, run_id, python=None:
                                  self.spawned.append(run_id) or 4242),
                mock.patch.object(runner, 'spawn_waiter', lambda root, run_id, python=None:
                                  self.waiters.append(run_id) or 4343),
                mock.patch.object(runner, 'disk_headroom',
                                  lambda paths, driver=None: {'ok': True}),
                # Every probe fresh, so a test can move the pool across its
                # floor between two calls. `TheDiskReading` tests the cache.
                mock.patch.object(waitlist, 'DISK_CACHE_SECONDS', 0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.paths = runner.Paths(self.root).ensure()

    def call(self, *argv, stdin=''):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch('sys.stdin', io.StringIO(stdin)):
            service.main(['--root', str(self.root), *argv])
        return json.loads(out.getvalue())

    def submit(self, request_id, *, size='medium', job='suite', client=None, shards=None):
        plan = dict(PLAN, size=size, job=job, shards=shards)
        request = {'request_id': request_id, 'input_id': 'input-a',
                   'source_path': str(self.source), 'plan': plan}
        if client:
            request['client'] = client
        return self.call('submit', stdin=json.dumps(request))

    def ledger(self):
        ledger = Ledger(self.paths.ledger)
        self.addCleanup(ledger.close)
        return ledger

    def row(self, run_id):
        ledger = Ledger(self.paths.ledger)
        try:
            return dict(ledger.get(run_id))
        finally:
            ledger.close()

    def wait(self, run_id, *, now=None):
        """One pass of the waiter: it returns at once unless it would sleep."""
        clock = (lambda: now) if now is not None else time.time

        def sleep(_):
            raise StopIteration
        try:
            return waitlist.wait(self.root, run_id, clock=clock, sleep=sleep)
        except StopIteration:
            return 'waiting'

    def finish(self, run_id, seconds=None):
        """End an admitted run as a pass, as its supervisor would."""
        ledger = Ledger(self.paths.ledger)
        try:
            runner.write_result(self.paths, ledger, run_id, outcome='passed', layer='command',
                                exit_code=0, peak_mib=100, durations={}, evidence={},
                                receipt={'clean': True})
            if seconds is not None:
                row = ledger.get(run_id)
                ledger.update(run_id, finished=(row['admitted_at'] or row['created']) + seconds)
        finally:
            ledger.close()


class AFullWorkerQueues(Engine):
    def test_memory_is_the_only_obstacle_so_the_run_queues_and_starts_nothing(self):
        first = self.submit('a:suite', size='large')
        self.assertEqual(first['state'], 'admitted')
        queued = self.submit('b:suite', size='medium')
        self.assertTrue(queued['ok'])
        self.assertEqual(queued['state'], 'queued')
        self.assertEqual(queued['engine'], service.ENGINE_VERSION)
        self.assertEqual(queued['queued']['position'], 1)
        self.assertEqual(queued['queued']['running'], 1)
        self.assertEqual(queued['queued']['bound_seconds'], waitlist.BOUND_DEFAULT)
        self.assertEqual(self.spawned, [first['run_id']])
        self.assertEqual(self.waiters, [queued['run_id']])
        row = self.row(queued['run_id'])
        self.assertEqual(row['state'], 'queued')
        self.assertIsNone(row['supervisor_pid'])
        self.assertEqual(row['waiter_pid'], 4343)

    def test_the_waiter_admits_when_room_frees_and_only_then_spawns_a_supervisor(self):
        first = self.submit('a:suite', size='large')['run_id']
        queued = self.submit('b:suite', size='medium')['run_id']
        self.assertEqual(self.wait(queued), 'waiting')
        self.assertEqual(self.spawned, [first])
        self.finish(first)
        self.assertEqual(self.wait(queued), 'admitted')
        self.assertEqual(self.spawned, [first, queued])
        row = self.row(queued)
        self.assertEqual(row['state'], 'admitted')
        self.assertEqual(row['supervisor_pid'], 4242)
        self.assertIsNotNone(row['admitted_at'])
        self.assertIn('admitted after', self.paths.log(queued).read_text())

    def test_arrival_order_a_large_head_blocks_a_small_row_that_would_fit(self):
        self.submit('a:suite', size='medium', job='one')                    # 4 GiB held
        large = self.submit('b:suite', size='large', job='two')['run_id']   # needs 8
        small = self.submit('c:suite', size='small', job='three')           # 1 would fit
        self.assertEqual(small['state'], 'queued')
        self.assertEqual(small['admission']['reason'], 'queue')
        self.assertEqual(small['queued']['position'], 2)
        self.assertEqual(self.wait(small['run_id']), 'waiting')
        self.assertEqual(self.row(small['run_id'])['state'], 'queued')
        self.assertEqual(self.wait(large), 'waiting')

    def test_a_new_run_that_would_fit_still_queues_behind_a_waiting_one(self):
        self.submit('a:suite', size='medium', job='one')
        self.submit('b:suite', size='large', job='two')
        late = self.submit('c:suite', size='small', job='three')
        self.assertEqual(late['state'], 'queued')

    def test_a_row_whose_waiter_stopped_touching_it_leaves_the_queue(self):
        self.submit('a:suite', size='medium', job='one')
        large = self.submit('b:suite', size='large', job='two')['run_id']
        ledger = self.ledger()
        ledger.db.execute('UPDATE attempts SET updated=? WHERE run_id=?',
                          (time.time() - scheduler_module.QUEUE_STALE - 5, large))
        small = self.submit('c:suite', size='small', job='three')
        self.assertEqual(small['state'], 'admitted')

    def test_full_slots_queue_like_full_memory(self):
        with mock.patch.object(Scheduler, '__init__', _slots(1)):
            first = self.submit('a:suite', size='small')['run_id']
            waiting = self.submit('b:suite', size='small')
            self.assertEqual(waiting['state'], 'queued')
            self.assertEqual(waiting['admission']['reason'], 'slots')
            self.assertEqual(self.waiters, [waiting['run_id']])
            self.assertEqual(self.wait(waiting['run_id']), 'waiting')
            self.finish(first)
            self.assertEqual(self.wait(waiting['run_id']), 'admitted')

    def test_only_a_reservation_no_wait_can_fit_refuses_at_once(self):
        huge = self.submit('c:suite', size='xlarge')      # 12 GiB on an 8 GiB budget
        self.assertEqual(huge['code'], 'admission-refused')
        self.assertTrue(huge['admission']['never'])
        self.assertEqual(self.waiters, [])

    def test_admission_refuses_a_row_that_is_no_longer_queued(self):
        run = self.submit('a:suite', size='small')['run_id']
        ledger = self.ledger()
        store = admission.Store(str(self.paths.peaks))
        self.addCleanup(store.close)
        verdict = Scheduler(ledger, store, budget_mib=8192).admit(run, 'demo', 'suite', 'small')
        self.assertEqual((verdict['admitted'], verdict['reason']), (False, 'state'))
        self.assertEqual(self.spawned, [run])

    def test_the_disk_floor_still_refuses(self):
        with mock.patch.object(runner, 'disk_headroom',
                               lambda paths, driver=None: {'ok': False, 'reason': 'low'}):
            refused = self.submit('a:suite')
        self.assertEqual(refused['code'], 'disk-floor')

    SHARDS = {'strategy': 'argv', 'template': '--shard={i}/{n}',
              'default': 2, 'max': 4, 'plan': None}

    def test_a_fanned_run_is_refused_below_the_disk_floor_too(self):
        # The parent reserves no memory, so the floor is the only check it can
        # fail. Its shards check again as they are dispatched.
        with mock.patch.object(runner, 'disk_headroom',
                               lambda paths, driver=None: {'ok': False, 'reason': 'low'}):
            refused = self.submit('a:suite', shards=self.SHARDS)
        self.assertFalse(refused['ok'])
        self.assertEqual(refused['code'], 'disk-floor')
        self.assertEqual(self.spawned, [])
        row = self.row(refused['run_id'])
        self.assertEqual((row['state'], row['outcome']), ('finished', 'infra_failed'))
        result = json.loads(self.paths.result(refused['run_id']).read_text())
        self.assertEqual(result['evidence']['cause'], 'disk-floor')

    def test_a_fanned_run_over_the_floor_is_admitted_as_before(self):
        answer = self.submit('a:suite', shards=self.SHARDS)
        self.assertTrue(answer['ok'])
        self.assertTrue(answer['admission']['fanout'])
        self.assertEqual(self.spawned, [answer['run_id']])

    def test_status_says_where_a_queued_row_stands(self):
        self.submit('a:suite', size='large')
        queued = self.submit('b:suite')['run_id']
        status = self.call('status', '--run', queued)
        self.assertEqual(status['state'], 'queued')
        self.assertEqual(status['queue']['position'], 1)
        self.assertEqual(status['queue']['running'], 1)

    def test_a_duplicate_submission_of_a_queued_row_is_still_queued(self):
        self.submit('a:suite', size='large')
        first = self.submit('b:suite')
        again = self.submit('b:suite')
        self.assertTrue(again['duplicate'])
        self.assertEqual(again['state'], 'queued')
        self.assertEqual(again['queued']['position'], 1)
        self.assertEqual(self.waiters, [first['run_id']])

    def test_a_lookup_of_a_queued_row_says_attach_and_queued(self):
        self.submit('a:suite', size='large')
        self.submit('b:suite')
        found = self.call('lookup', '--request-id', 'b:suite')
        self.assertTrue(found['spawned'])
        self.assertTrue(found['queued'])
        self.assertEqual(found['state'], 'queued')

    def test_a_supervisor_never_runs_a_queued_row(self):
        self.submit('a:suite', size='large')
        queued = self.submit('b:suite')['run_id']
        with self.assertRaises(SystemExit):
            runner.supervise(self.root, queued, driver=FakeDriver())


class CancelWithdraws(Engine):
    def test_cancel_of_a_queued_row_withdraws_it_and_nothing_ran(self):
        self.submit('a:suite', size='large')
        queued = self.submit('b:suite')['run_id']
        answer = self.call('cancel', '--run', queued)
        self.assertTrue(answer['withdrawn'])
        row = self.row(queued)
        self.assertEqual((row['state'], row['outcome']), ('finished', 'cancelled'))
        result = json.loads(self.paths.result(queued).read_text())
        self.assertEqual(result['cli_exit'], 130)
        self.assertTrue(result['evidence']['withdrawn'])
        self.assertEqual(self.wait(queued), 'finished')
        self.assertNotIn(queued, self.spawned)

    def test_a_cancel_the_waiter_sees_first_is_a_withdrawal_too(self):
        self.submit('a:suite', size='large')
        queued = self.submit('b:suite')['run_id']
        self.ledger().request_cancel(queued)
        self.assertEqual(self.wait(queued), 'cancelled')
        self.assertEqual(self.row(queued)['outcome'], 'cancelled')

    def test_cancel_of_an_admitted_row_asks_its_supervisor_as_before(self):
        first = self.submit('a:suite', size='large')['run_id']
        answer = self.call('cancel', '--run', first)
        self.assertTrue(answer['requested'])
        self.assertEqual(self.row(first)['cancel_requested'], 1)


class TheBound(Engine):
    def test_no_history_waits_ten_minutes(self):
        self.assertEqual(waitlist.bound(self.ledger(), 'demo', 'suite'), 600)

    def test_three_times_the_median_run_clamped_to_two_and_thirty_minutes(self):
        for seconds, expected in ((100, 300), (20, 120), (1000, 1800)):
            with self.subTest(seconds=seconds):
                job = 'job%d' % seconds
                for index in range(3):
                    run = self.submit('%s-%d:x' % (job, index), size='small', job=job)['run_id']
                    self.finish(run, seconds=seconds)
                self.assertEqual(waitlist.bound(self.ledger(), 'demo', job), expected)

    def test_time_spent_queued_does_not_stretch_the_bound(self):
        for index in range(3):
            run = self.submit('q-%d:x' % index, size='small', job='q')['run_id']
            ledger = self.ledger()
            ledger.update(run, created=time.time() - 5000)      # queued for ages
            self.finish(run, seconds=100)
        self.assertEqual(waitlist.bound(self.ledger(), 'demo', 'q'), 300)

    def test_past_its_bound_a_queued_row_is_infra_failed_queue_timeout_exit_70(self):
        self.submit('a:suite', size='large')
        queued = self.submit('b:suite')['run_id']
        later = self.row(queued)['queue_deadline'] + 1
        self.assertEqual(self.wait(queued, now=later), 'queue-timeout')
        result = json.loads(self.paths.result(queued).read_text())
        self.assertEqual(result['outcome'], 'infra_failed')
        self.assertEqual(result['cli_exit'], 70)
        self.assertEqual(result['evidence']['cause'], 'queue-timeout')
        self.assertEqual(result['evidence']['queue']['position'], 1)
        self.assertNotIn(queued, self.spawned)
        from pandora.engine import retry
        self.assertEqual(retry.cause_of(result), 'queue-timeout')
        self.assertFalse(retry.retryable('queue-timeout')[0])
        self.assertIn('in the worker queue, its bound', self.paths.log(queued).read_text())


class PeriodicQueueExpiry(Engine):
    def test_dead_waiter_expires_without_restarting_the_worker(self):
        running = self.submit('a:suite', size='large')['run_id']
        queued = self.submit('b:suite')['run_id']
        ledger = self.ledger()
        ledger.update(queued, queue_deadline=time.time() - 1, waiter_pid=99999999)
        result = self.call('expire-queued')
        self.assertEqual(result['expired'], [queued])
        self.assertEqual(result['relays_restarted'], [])
        self.assertEqual(self.row(queued)['outcome'], 'infra_failed')
        evidence = json.loads(self.paths.result(queued).read_text())['evidence']
        self.assertEqual(evidence['cause'], 'queue-timeout')
        self.assertEqual(self.row(running)['state'], 'admitted')
        self.assertEqual(self.call('expire-queued')['expired'], [])
        self.assertEqual(self.wait(queued), 'finished')

    def test_fresh_queue_and_shards_are_left_to_their_owners(self):
        self.submit('a:suite', size='large')
        queued = self.submit('b:suite')['run_id']
        ledger = self.ledger()
        claim(ledger, request_id='shard', run_id='shard', role='shard', parent='parent')
        ledger.update('shard', queued_at=1, queue_deadline=2)
        self.assertEqual(self.call('expire-queued')['expired'], [])
        self.assertEqual(self.row(queued)['state'], 'queued')
        self.assertEqual(self.row('shard')['state'], 'queued')

    def test_admission_wins_before_the_sweep_acquires_the_gate(self):
        running = self.submit('a:suite', size='large')['run_id']
        queued = self.submit('b:suite')['run_id']
        self.finish(running)
        self.assertEqual(self.wait(queued), 'admitted')
        self.ledger().update(queued, queue_deadline=time.time() - 1)
        self.assertEqual(self.call('expire-queued')['expired'], [])
        self.assertEqual(self.row(queued)['state'], 'admitted')


class ReconcileKeepsTheQueue(Engine):
    def test_a_waiting_shard_gets_no_waiter_and_is_admitted_once(self):
        from pandora.engine import fanout
        big = self.submit('a:suite', size='large', job='big')['run_id']
        ledger = self.ledger()
        claim(ledger, request_id='p', run_id='rparent', role='parent', input_id='input-p')
        ledger.update('rparent', state='running', supervisor_pid=4141)
        claim(ledger, request_id='p:shard:1', run_id='rshard', role='shard', parent='rparent',
              source_path=str(self.source))
        plan = dict(ledger.get('rshard'))
        with mock.patch.object(fanout.time, 'sleep', side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                fanout.admit_and_spawn(self.paths, ledger, 'rshard', plan, note=lambda t: None)
        # The engine restarts; the parent's supervisor and the big run live on.
        with mock.patch.object(runner, 'alive', lambda pid: pid in (4141, 4242)):
            runner.reconcile(self.root, driver=FakeDriver())
        self.assertNotIn('rshard', self.waiters)
        self.finish(big)
        self.assertEqual(self.wait('rshard'), 'not-waitable')   # a stray waiter refuses it
        self.assertEqual(self.row('rshard')['state'], 'queued')
        fanout.admit_and_spawn(self.paths, ledger, 'rshard', plan, note=lambda t: None)
        fanout.admit_and_spawn(self.paths, ledger, 'rshard', plan, note=lambda t: None)
        self.assertEqual(self.spawned.count('rshard'), 1)

    def test_a_queued_row_whose_waiter_died_gets_a_new_one_and_keeps_its_place(self):
        self.submit('a:suite', size='large')
        queued = self.submit('b:suite')['run_id']
        before = self.row(queued)
        with mock.patch.object(runner, 'alive', lambda pid: False):
            answer = runner.reconcile(self.root, driver=FakeDriver())
        self.assertIn(queued, answer['adopted'])
        after = self.row(queued)
        self.assertEqual(after['state'], 'queued')
        self.assertEqual(after['queued_at'], before['queued_at'])
        self.assertEqual(self.waiters, [queued, queued])


class ShardsWaitOnDisk(Engine):
    """A shard below the disk floor waits for it, exactly as for memory."""

    def shard(self):
        from pandora.engine import fanout
        ledger = self.ledger()
        claim(ledger, request_id='p:shard:1', run_id='rshard', role='shard',
              source_path=str(self.source))
        return fanout, ledger, dict(ledger.get('rshard'))

    def test_a_below_floor_shard_waits_and_says_so_without_spawning(self):
        fanout, ledger, plan = self.shard()
        notes = []
        with mock.patch.object(runner, 'disk_headroom',
                               lambda paths, driver=None:
                               {'ok': False, 'reason': 'pool low'}):
            with mock.patch.object(fanout.time, 'sleep', side_effect=StopIteration):
                with self.assertRaises(StopIteration):
                    fanout.admit_and_spawn(self.paths, ledger, 'rshard', plan,
                                           note=notes.append, label='shard 1/2')
        self.assertNotIn('rshard', self.spawned)
        self.assertIsNotNone(ledger.get('rshard')['queued_at'])
        self.assertEqual(notes, ['shard 1/2 waits on disk: pool low'])

    def test_a_shard_that_never_sees_disk_times_out_with_the_floor_named(self):
        fanout, ledger, plan = self.shard()
        with mock.patch.object(runner, 'disk_headroom',
                               lambda paths, driver=None:
                               {'ok': False, 'reason': 'pool low'}):
            with self.assertRaises(fanout.AdmissionTimeout) as caught:
                fanout.admit_and_spawn(self.paths, ledger, 'rshard', plan,
                                       note=lambda text: None,
                                       deadline=time.monotonic() - 1)
        self.assertIn('disk-floor', str(caught.exception))
        self.assertNotIn('rshard', self.spawned)

    def test_a_shard_admits_the_moment_the_floor_is_met_again(self):
        fanout, ledger, plan = self.shard()
        rooms = iter([{'ok': False, 'reason': 'pool low'}, {'ok': True}])
        with mock.patch.object(runner, 'disk_headroom',
                               lambda paths, driver=None: next(rooms)):
            with mock.patch.object(fanout.time, 'sleep', lambda seconds: None):
                verdict = fanout.admit_and_spawn(self.paths, ledger, 'rshard', plan,
                                                 note=lambda text: None)
        self.assertTrue(verdict['admitted'])
        self.assertIn('rshard', self.spawned)
        self.assertEqual(self.row('rshard')['state'], 'admitted')


class QueuedRowsWaitOnDisk(Engine):
    """Issue #142: the waiter checks the disk floor before memory, as submit does."""

    LOW = {'ok': False, 'reason': 'pool low', 'free_gib': 2.0, 'floor_gib': 4}

    def queued(self):
        first = self.submit('a:suite', size='large')['run_id']
        queued = self.submit('b:suite', size='medium')['run_id']
        self.assertEqual(self.row(queued)['state'], 'queued')
        return first, queued

    def low(self):
        return mock.patch.object(runner, 'disk_headroom',
                                 lambda paths, driver=None: dict(self.LOW))

    def test_a_queued_row_with_memory_free_is_not_admitted_below_the_floor(self):
        first, queued = self.queued()
        self.finish(first)                      # memory is free again
        before = self.row(queued)
        with self.low():
            self.assertEqual(self.wait(queued), 'waiting')
        self.assertEqual(self.spawned, [first])
        after = self.row(queued)
        self.assertEqual(after['state'], 'queued')
        self.assertIsNone(after['supervisor_pid'])
        self.assertIsNone(after['reservation_mib'])
        self.assertEqual(after['queued_at'], before['queued_at'])     # keeps its place
        self.assertEqual(after['queue_deadline'], before['queue_deadline'])
        self.assertIn('queued run waits on disk: pool low',
                      self.paths.log(queued).read_text())

    def test_it_is_admitted_once_headroom_returns(self):
        first, queued = self.queued()
        self.finish(first)
        with self.low():
            self.assertEqual(self.wait(queued), 'waiting')
        self.assertEqual(self.wait(queued), 'admitted')
        self.assertEqual(self.spawned, [first, queued])
        self.assertEqual(self.row(queued)['state'], 'admitted')

    def test_the_waiter_says_so_once_a_minute_not_every_poll(self):
        first, queued = self.queued()
        self.finish(first)
        now = [time.time()]
        polls = [0]

        def sleep(seconds):
            polls[0] += 1
            now[0] += 2.0
            if polls[0] >= 40:                  # 80 s of waiting
                raise StopIteration
        with self.low(), self.assertRaises(StopIteration):
            waitlist.wait(self.root, queued, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(self.paths.log(queued).read_text().count('waits on disk'), 2)

    def test_past_its_bound_below_the_floor_it_is_queue_timeout_with_the_reading(self):
        first, queued = self.queued()
        self.finish(first)
        deadline = self.row(queued)['queue_deadline']
        times = iter([deadline - 1, deadline - 1, deadline + 1, deadline + 1, deadline + 1])

        with self.low():
            answer = waitlist.wait(self.root, queued, clock=lambda: next(times),
                                   sleep=lambda seconds: None)
        self.assertEqual(answer, 'queue-timeout')
        result = json.loads(self.paths.result(queued).read_text())
        self.assertEqual((result['outcome'], result['cli_exit']), ('infra_failed', 70))
        self.assertEqual(result['evidence']['cause'], 'queue-timeout')
        self.assertEqual(result['evidence']['capacity']['reason'], 'pool low')
        from pandora.engine import retry
        self.assertEqual(retry.cause_of(result), 'queue-timeout')
        self.assertNotIn(queued, self.spawned)
        self.assertIn('below its disk floor', self.paths.log(queued).read_text())

    def test_a_memory_only_timeout_carries_no_disk_reading(self):
        self.submit('a:suite', size='large')
        queued = self.submit('b:suite')['run_id']
        self.assertEqual(self.wait(queued, now=self.row(queued)['queue_deadline'] + 1),
                         'queue-timeout')
        result = json.loads(self.paths.result(queued).read_text())
        self.assertNotIn('capacity', result['evidence'])

    def test_submit_and_the_waiter_share_one_floor_check(self):
        calls = []
        with mock.patch.object(waitlist, 'below_floor',
                               lambda paths: calls.append('floor')):
            first, queued = self.queued()
            self.finish(first)
            self.assertEqual(self.wait(queued), 'admitted')
        self.assertEqual(calls, ['floor', 'floor', 'floor'])


class TheDiskReading(Engine):
    def test_a_probe_that_raises_fails_open_and_the_waiter_carries_on(self):
        first = self.submit('a:suite', size='large')['run_id']
        queued = self.submit('b:suite', size='medium')['run_id']
        self.finish(first)

        def broken(paths, driver=None):
            raise OSError('sudo: btrfs timed out')
        with mock.patch.object(runner, 'disk_headroom', broken):
            self.assertIsNone(waitlist.below_floor(self.paths))
            self.assertEqual(self.wait(queued), 'admitted')
        self.assertEqual(self.spawned, [first, queued])

    def test_two_reads_inside_the_window_probe_once(self):
        probes = []
        with mock.patch.object(waitlist, 'DISK_CACHE_SECONDS', 10.0), \
                mock.patch.object(runner, 'disk_headroom',
                                  lambda paths, driver=None:
                                  probes.append(1) or {'ok': False, 'reason': 'low'}):
            now = time.time()
            first = waitlist.disk_reading(self.paths, now=now)
            second = waitlist.disk_reading(self.paths, now=now + 5)
            self.assertEqual(first, second)
            self.assertEqual(len(probes), 1)
            waitlist.disk_reading(self.paths, now=now + 11)
            self.assertEqual(len(probes), 2)


class ShardsStandInTheSameLine(Engine):
    def test_a_waiting_shard_is_ahead_of_a_later_plain_run(self):
        from pandora.engine import fanout
        self.submit('a:suite', size='large', job='big')
        ledger = self.ledger()
        claim(ledger, request_id='p:shard:1', run_id='rshard', role='shard',
              source_path=str(self.source))
        plan = dict(ledger.get('rshard'))
        notes = []
        with mock.patch.object(fanout.time, 'sleep', side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                fanout.admit_and_spawn(self.paths, ledger, 'rshard', plan, note=notes.append)
        self.assertIsNotNone(ledger.get('rshard')['queued_at'])
        late = self.submit('c:suite', size='small', job='three')
        self.assertEqual(late['state'], 'queued')
        self.assertEqual(late['queued']['position'], 2)


def _slots(count):
    real = Scheduler.__init__

    def init(self, *args, **kwargs):
        kwargs['max_running'] = count
        real(self, *args, **kwargs)
    return init


class LearnedSizeClasses(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Ledger(Path(self.tmp.name) / 'ledger.db')
        self.store = admission.Store(str(Path(self.tmp.name) / 'peaks.db'))
        self.addCleanup(self.store.close)
        self.addCleanup(self.ledger.close)
        self.scheduler = Scheduler(self.ledger, self.store, budget_mib=14336, cores=4)
        claim(self.ledger, size_class='large')
        self.row = self.ledger.get('r1')

    def learn(self, peak, outcome='passed'):
        return self.scheduler.learn(self.row, peak, outcome)

    def test_the_declared_class_holds_until_three_clean_samples(self):
        claim(self.ledger, request_id='req-2', run_id='r2', size_class='medium')
        row = self.ledger.get('r2')
        for _ in range(2):
            learned = self.scheduler.learn(row, 5000, 'passed')
            self.assertEqual(learned['size_class'], 'medium')
            self.assertIsNone(learned['size_change'])
        learned = self.scheduler.learn(row, 5000, 'passed')
        self.assertEqual(learned['size_class'], 'large')        # 5000 x 1.25 fits 8 GiB
        self.assertEqual(learned['size_change']['from'], 'medium')
        self.assertEqual(learned['size_change']['max_mib'], 5000)
        self.assertEqual(learned['size_change']['p95_mib'], 5000)
        self.assertEqual(learned['size_change']['samples'], 3)

    def test_never_below_the_declared_class(self):
        # Declared large, every run 1 GiB: the ceiling stays large, the
        # reservation follows p95 down.
        for _ in range(10):
            learned = self.learn(1024)
            self.assertEqual(learned['size_class'], 'large')
            self.assertIsNone(learned['size_change'])
        reserve, ceiling, size_class, _ = self.scheduler.reservation('demo', 'suite', 'large')
        self.assertEqual((size_class, ceiling), ('large', 8192))
        self.assertEqual(reserve, 1280)                          # p95 1024 x 1.25
        self.assertEqual(self.store.size_class('demo', 'suite', 'large'), 'large')

    def test_it_learns_up_as_well_as_down(self):
        claim(self.ledger, request_id='req-2', run_id='r2', size_class='small')
        row = self.ledger.get('r2')
        for _ in range(3):
            learned = self.scheduler.learn(row, 7000, 'passed')
        self.assertEqual(learned['size_class'], 'xlarge')        # 7000 x 1.25 > 8192
        for _ in range(HISTORY):
            learned = self.scheduler.learn(row, 600, 'passed')
        # Once the big peaks leave the window, back down, to the declared floor.
        self.assertEqual(learned['size_class'], 'small')

    def test_it_rises_above_the_declared_class_on_one_clean_big_peak(self):
        for peak in (2000, 2000, 7000):
            learned = self.learn(peak)
        self.assertEqual(learned['size_class'], 'xlarge')        # 7000 x 1.25 = 8750
        self.assertEqual(learned['size_change']['max_mib'], 7000)
        self.assertEqual(learned['size_change']['p95_mib'], 7000)
        reserve, ceiling, _, _ = self.scheduler.reservation('demo', 'suite', 'large')
        self.assertEqual((reserve, ceiling), (8750, 12288))

    def test_the_eichler_window_keeps_xlarge_and_reserves_from_p95(self):
        # gbasin/pandora#194: declared large; 50 clean peaks, two cold. The old
        # rule stepped this window down to large (p95 6009 x 1.25 = 7511) and
        # every cold run after it was killed.
        for peak in reversed(EICHLER):                           # oldest first
            learned = self.learn(peak)
        self.assertEqual(self.store.clean_since_oom('demo', 'suite', 'large'), EICHLER)
        self.assertEqual(learned['size_class'], 'xlarge')
        reserve, ceiling, size_class, samples = self.scheduler.reservation(
            'demo', 'suite', 'large')
        self.assertEqual((size_class, ceiling, samples), ('xlarge', 12288, 50))
        self.assertEqual(reserve, 7512)                          # p95 6009 x 1.25
        # Warm runs after it leave the class where it is until both cold runs
        # have left the window: 10422 is 46th newest and goes after 5 more runs,
        # 10780 is 3rd newest and goes after 48.
        for count in range(1, 48):
            learned = self.learn(3000)
            self.assertEqual(learned['size_class'], 'xlarge', count)
        learned = self.learn(3000)
        self.assertEqual(learned['size_class'], 'large')         # floor: declared
        self.assertEqual(learned['size_change']['max_mib'], 3723)

    def test_a_stored_class_below_the_declared_one_is_corrected(self):
        # A store written by the old rule: learned `small` under declared `large`.
        for _ in range(3):
            self.store.record('demo', 'suite', 800, 'ok', declared='large')
        self.store.set_class('demo', 'suite', 'small', declared='large')
        reserve, ceiling, size_class, _ = self.scheduler.reservation('demo', 'suite', 'large')
        self.assertEqual((size_class, ceiling, reserve), ('large', 8192, 1000))
        learned = self.learn(800)
        self.assertEqual(learned['size_class'], 'large')
        self.assertIsNone(learned['size_change'])               # it already ran at large
        self.assertEqual(self.store.size_class('demo', 'suite', 'large'), 'large')

    def test_a_class_stored_without_a_declaration_is_corrected_too(self):
        # A store from before learning recorded `declared`: the row reads as is,
        # and the declared class still floors it.
        self.store.set_class('demo', 'suite', 'medium')
        self.assertEqual(self.scheduler.reservation('demo', 'suite', 'large')[2], 'large')

    def test_raising_size_in_the_toml_restarts_learning_from_it(self):
        for _ in range(3):
            self.learn(7000)                                     # large -> xlarge
        self.assertEqual(self.store.size_class('demo', 'suite', 'large'), 'xlarge')
        claim(self.ledger, request_id='req-x', run_id='rx', size_class='medium')
        row = self.ledger.get('rx')
        for _ in range(2):
            learned = self.scheduler.learn(row, 2600, 'passed')
            self.assertEqual(learned['size_class'], 'medium')    # old peaks do not count
        learned = self.scheduler.learn(row, 2600, 'passed')
        self.assertEqual(learned['size_class'], 'medium')        # 3 under the new one
        self.assertIsNone(learned['size_change'])

    def test_a_plan_step_and_its_shards_keep_separate_histories(self):
        claim(self.ledger, request_id='p:plan', run_id='rplan', role='plan', size_class='large')
        claim(self.ledger, request_id='p:shard:1', run_id='rs1', role='shard',
              size_class='large')
        for _ in range(3):
            self.scheduler.learn(self.ledger.get('rplan'), 7000, 'passed')
            learned = self.scheduler.learn(self.ledger.get('rs1'), 700, 'passed')
        self.assertEqual(learned['size_class'], 'large')         # never below declared
        plan = self.scheduler.reservation('demo', 'suite', 'large', 'plan')
        shard = self.scheduler.reservation('demo', 'suite', 'large', 'shard')
        self.assertEqual((plan[2], shard[2]), ('xlarge', 'large'))
        self.assertEqual((plan[0], shard[0]), (8750, 875))
        self.assertEqual(self.scheduler.reservation('demo', 'suite', 'large')[3], 0)

    def test_a_shards_stored_class_below_declared_is_corrected(self):
        self.store.set_class('demo', 'suite@shard', 'small', declared='large')
        self.assertEqual(self.scheduler.reservation('demo', 'suite', 'large', 'shard')[2],
                         'large')

    def test_an_oom_resets_to_declared_and_learning_restarts_after_it(self):
        for _ in range(3):
            self.learn(9000)
        self.assertEqual(self.store.size_class('demo', 'suite', 'large'), 'xlarge')
        learned = self.learn(8192, 'oom')
        self.assertEqual(learned['size_class'], 'large')
        self.assertEqual(learned['size_change']['reason'], 'oom')
        self.assertEqual(learned['size_change']['from'], 'xlarge')
        # The peaks before the oom chose `xlarge`; they do not choose it again.
        learned = self.learn(3000)
        self.assertEqual(learned['size_class'], 'large')
        self.learn(3000)
        self.assertEqual(self.store.size_class('demo', 'suite', 'large'), 'large')
        # After MIN_SAMPLES clean runs, the max rule applies again.
        learned = self.learn(7000)
        self.assertEqual(learned['size_class'], 'xlarge')         # 7000 x 1.25 = 8750
        self.assertEqual(learned['size_change']['max_mib'], 7000)
        self.assertEqual(learned['size_change']['samples'], 3)

    def test_an_oom_at_the_declared_class_says_nothing_about_size(self):
        learned = self.learn(8192, 'oom')
        self.assertEqual(learned['size_class'], 'large')
        self.assertIsNone(learned['size_change'])

    def test_a_timeout_or_infra_failure_teaches_nothing_about_size(self):
        for _ in range(3):
            learned = self.learn(9000, 'timed_out')
        self.assertEqual(learned['size_class'], 'large')

    def test_a_changed_declaration_starts_learning_again_from_it(self):
        for _ in range(3):
            self.learn(9000)
        self.assertEqual(self.store.size_class('demo', 'suite', 'large'), 'xlarge')
        self.assertEqual(self.store.size_class('demo', 'suite', 'medium'), 'medium')

    def test_the_change_is_one_line(self):
        from pandora.engine.scheduler import size_line
        self.assertEqual(size_line({'job': 'check', 'from': 'large', 'to': 'xlarge',
                                    'reason': 'learned', 'max_mib': 10780, 'p95_mib': 6009,
                                    'samples': 50}),
                         'size for check: large -> xlarge '
                         '(largest clean peak 10780 MiB over 50 runs)')
        # A change recorded before 2026-10-02 still renders as it was.
        self.assertEqual(size_line({'job': 'build', 'from': 'large', 'to': 'medium',
                                    'reason': 'learned', 'p95_mib': 2900, 'samples': 5}),
                         'size for build: large -> medium (p95 2900 MiB over 5 runs)')
        self.assertEqual(size_line({'job': 'build', 'from': 'xlarge', 'to': 'large',
                                    'reason': 'oom'}),
                         'size for build: xlarge -> large '
                         '(an oom resets it to the declared class)')
        self.assertIsNone(size_line(None))


class TheOomHint(unittest.TestCase):
    def test_an_oom_under_a_learned_smaller_class_says_the_declared_one_applies_again(self):
        from pandora.engine.result import hint_for
        facts = {'outcome': 'oom', 'job': 'build', 'peak_mib': 1024, 'ceiling_mib': 1024,
                 'size_declared': 'large', 'size_used': 'small', 'evidence': {}}
        hint = hint_for(facts)
        self.assertIn('learned class for job build was small', hint)
        self.assertIn('declared large applies again', hint)
        self.assertNotIn('raise', hint)
        facts.update(size_declared='small')
        self.assertIn('declare size = "medium" for job build', hint_for(facts))


class TheRunUsesTheLearnedClass(Engine):
    def test_reservation_ceiling_limits_result_and_stderr_follow_the_learned_class(self):
        # One cold 7000 MiB run among 20: the ceiling holds it, the reservation
        # is p95 of the 20, which leaves it out.
        store = admission.Store(str(self.paths.peaks))
        for peak in [7000] + [2000] * 19:
            store.record('demo', 'suite', peak, 'ok')
        store.set_class('demo', 'suite', 'xlarge', declared='large')
        store.close()
        run = self.submit('a:suite', size='large')
        self.assertEqual(run['admission']['size_class'], 'xlarge')
        self.assertEqual(run['admission']['ceiling_mib'], 12288)
        self.assertEqual(run['admission']['reservation_mib'], 2500)
        seen = {}

        class Driver(FakeDriver):
            def clone(self, golden, run_id, limits=None):
                seen['limits'] = limits
                return super().clone(golden, run_id, limits=limits)
        (self.paths.attempt(run['run_id']) / 'toolchain.json').write_text(
            json.dumps(PLAN['worker']))
        result = runner.supervise(self.root, run['run_id'], driver=Driver(peak=7000 * 1048576))
        self.assertEqual(seen['limits'].ceiling_mib, 12288)
        self.assertEqual((result['size_declared'], result['size_used']), ('large', 'xlarge'))

    def test_a_stored_class_below_the_declared_one_runs_at_the_declared_one(self):
        # State an older engine left on the worker: learned `small` under `large`.
        store = admission.Store(str(self.paths.peaks))
        for _ in range(3):
            store.record('demo', 'suite', 800, 'ok', declared='large')
        store.set_class('demo', 'suite', 'small', declared='large')
        store.close()
        run = self.submit('a:suite', size='large')
        self.assertEqual(run['admission']['size_class'], 'large')
        self.assertEqual(run['admission']['ceiling_mib'], 8192)
        self.assertEqual(run['admission']['reservation_mib'], 1000)
        (self.paths.attempt(run['run_id']) / 'toolchain.json').write_text(
            json.dumps(PLAN['worker']))
        result = runner.supervise(self.root, run['run_id'], driver=FakeDriver(peak=800 * 1048576))
        self.assertEqual((result['size_declared'], result['size_used']), ('large', 'large'))
        self.assertIsNone(result['learned']['size_change'])
        store = admission.Store(str(self.paths.peaks))
        self.addCleanup(store.close)
        self.assertEqual(store.size_class('demo', 'suite', 'large'), 'large')

    def test_a_learning_failure_never_leaves_the_run_running(self):
        run = self.submit('a:suite', size='large')['run_id']
        with mock.patch.object(Scheduler, 'learn', side_effect=RuntimeError('store locked')):
            result = runner.supervise(self.root, run, driver=FakeDriver())
        self.assertEqual(result['outcome'], 'passed')
        self.assertIn('store locked', result['evidence']['learn_error'])
        self.assertEqual(self.row(run)['state'], 'finished')

    def test_a_change_is_said_on_the_runs_stderr_before_it_finishes(self):
        store = admission.Store(str(self.paths.peaks))
        for _ in range(2):
            store.record('demo', 'suite', 2000, 'ok', declared='large')
        store.close()
        run = self.submit('a:suite', size='large')['run_id']
        (self.paths.attempt(run) / 'toolchain.json').write_text(json.dumps(PLAN['worker']))
        result = runner.supervise(self.root, run, driver=FakeDriver(peak=7000 * 1048576))
        self.assertEqual(result['learned']['size_change']['to'], 'xlarge')
        self.assertIn('pandora: size for suite: large -> xlarge '
                      '(largest clean peak 7000 MiB over 3 runs)',
                      self.paths.log(run).read_text())
        self.assertEqual(result['size_used'], 'large')      # this run already had its class


if __name__ == '__main__':
    unittest.main()
