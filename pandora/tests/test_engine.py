"""The ledger, the scheduler and the run supervisor, without a worker.

The executor is faked here. What is being tested is the engine's own promises:
idempotent submission, an honest state line, a reservation that is learned from
observation and survives a restart, and -- the one that matters most -- that no
path through `supervise` can produce `passed` unless the command itself said so.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pandora.engine import admission, runner
from pandora.engine.ledger import Ledger
from pandora.engine.scheduler import Scheduler
from pandora.errors import StaleRun
from pandora.executor.interface import (DestroyIncomplete, Golden, Instance, Receipt,
                                        Result, Usage)

PLAN = {'repo': 'demo', 'job': 'suite', 'size': 'medium',
        'argv': ['node', 'run.mjs'], 'env': {}, 'cwd': '.',
        'outputs': [{'kind': 'artifacts', 'paths': ['reports']}],
        'worker': {'base_image': 'images:ubuntu/26.04', 'packages': [], 'node_version': '',
                   'pnpm_version': '', 'service_images': [], 'install_command': '',
                   'source_id': 'x', 'env': {}, 'workdir': '/work'}}


def claim(ledger, request_id='req-1', run_id='r1', **over):
    fields = {'repo': PLAN['repo'], 'job': PLAN['job'], 'input_id': 'input-a',
              'source_path': '/src/a', 'argv': PLAN['argv'], 'env': {}, 'cwd': '.',
              'outputs': PLAN['outputs'], 'size_class': 'medium'}
    fields.update(over)
    return ledger.claim(request_id, run_id, **fields)


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self.tmp.name) / 'ledger.db')

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def test_a_new_request_is_created_queued(self):
        row, created = claim(self.ledger)
        self.assertTrue(created)
        self.assertEqual(row['state'], 'queued')
        self.assertIsNone(row['outcome'])

    def test_the_same_request_id_never_starts_a_second_attempt(self):
        first, created = claim(self.ledger)
        second, again = claim(self.ledger, run_id='r2')
        self.assertTrue(created)
        self.assertFalse(again)
        self.assertEqual(first['run_id'], second['run_id'])

    def test_a_repeated_input_records_what_it_repeats(self):
        claim(self.ledger)
        row, _ = claim(self.ledger, request_id='req-2', run_id='r2')
        self.assertEqual(row['same_input_as'], 'r1')

    def test_a_different_input_repeats_nothing(self):
        claim(self.ledger)
        row, _ = claim(self.ledger, request_id='req-2', run_id='r2', input_id='input-b')
        self.assertIsNone(row['same_input_as'])

    def test_an_unknown_outcome_is_refused(self):
        claim(self.ledger)
        with self.assertRaises(StaleRun):
            self.ledger.finish('r1', outcome='probably_fine', exit_code=0)

    def test_an_unknown_state_is_refused(self):
        claim(self.ledger)
        with self.assertRaises(StaleRun):
            self.ledger.update('r1', state='vibing')

    def test_updating_a_run_that_is_not_there_is_an_error_not_a_silent_no_op(self):
        with self.assertRaises(StaleRun):
            self.ledger.update('nobody', state='running')

    def test_live_excludes_finished(self):
        claim(self.ledger)
        claim(self.ledger, request_id='req-2', run_id='r2')
        self.ledger.finish('r1', outcome='passed', exit_code=0)
        self.assertEqual([row['run_id'] for row in self.ledger.live()], ['r2'])


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self.tmp.name) / 'ledger.db')
        self.store = admission.Store(str(Path(self.tmp.name) / 'peaks.db'))

    def tearDown(self):
        self.store.close()
        self.ledger.close()
        self.tmp.cleanup()

    def scheduler(self, budget=12288, cores=4, cpus_per_run=None):
        return Scheduler(self.ledger, self.store, budget_mib=budget, cores=cores,
                         cpus_per_run=cpus_per_run)

    def test_a_cold_job_reserves_its_whole_ceiling(self):
        reserve, ceiling, size_class, samples = self.scheduler().reservation('demo', 'suite')
        self.assertEqual(reserve, ceiling)
        self.assertEqual(samples, 0)

    def test_three_observations_replace_the_cold_reservation(self):
        for _ in range(3):
            self.store.record('demo', 'suite', 1000, 'ok')
        reserve, ceiling, _, samples = self.scheduler().reservation('demo', 'suite')
        self.assertEqual(samples, 3)
        self.assertEqual(reserve, 1250)          # p95 1000 * 1.25
        self.assertLess(reserve, ceiling)

    def test_an_oom_peak_is_stored_and_never_learned_from(self):
        for _ in range(3):
            self.store.record('demo', 'suite', 1000, 'ok')
        before = self.scheduler().reservation('demo', 'suite')[0]
        for _ in range(5):
            self.store.record('demo', 'suite', 4096, 'oom')
        self.assertEqual(self.scheduler().reservation('demo', 'suite')[0], before)

    def test_admission_writes_its_decision_into_the_ledger(self):
        claim(self.ledger)
        verdict = self.scheduler().admit('r1', 'demo', 'suite', 'medium')
        self.assertTrue(verdict['admitted'])
        row = self.ledger.get('r1')
        self.assertEqual(row['state'], 'admitted')
        self.assertEqual(row['reservation_mib'], verdict['reservation_mib'])

    def test_held_memory_is_the_ledger_so_a_restart_does_not_forget(self):
        claim(self.ledger)
        self.scheduler().admit('r1', 'demo', 'suite', 'medium')
        # A brand new Scheduler, as a second SSH call or a restarted engine sees it.
        self.assertEqual(self.scheduler().held_mib(), 4096)

    def test_a_run_that_does_not_fit_is_refused_with_the_numbers(self):
        claim(self.ledger)
        self.scheduler(budget=5000).admit('r1', 'demo', 'suite', 'medium')
        claim(self.ledger, request_id='req-2', run_id='r2')
        verdict = self.scheduler(budget=5000).admit('r2', 'demo', 'suite', 'medium')
        self.assertFalse(verdict['admitted'])
        self.assertEqual(verdict['reason'], 'memory')
        self.assertEqual(verdict['held_mib'], 4096)

    def test_the_cpu_number_is_a_pin_not_a_share_of_the_box(self):
        scheduler = self.scheduler(cores=32, cpus_per_run=8)
        for lanes in (1, 2, 8):
            self.assertEqual(scheduler.cpus_hint(lanes), 8)

    def test_the_pin_derives_a_quarter_of_the_box_and_never_exceeds_it(self):
        self.assertEqual(self.scheduler(cores=32).cpus_hint(), 8)
        self.assertEqual(self.scheduler(cores=4).cpus_hint(), 2)
        self.assertEqual(self.scheduler(cores=4, cpus_per_run=8).cpus_hint(), 4)

    def test_two_admitted_runs_each_get_the_pin(self):
        claim(self.ledger)
        first = self.scheduler(cores=32, cpus_per_run=8).admit(
            'r1', 'demo', 'suite', 'medium')
        claim(self.ledger, request_id='req-2', run_id='r2')
        second = self.scheduler(cores=32, cpus_per_run=8).admit(
            'r2', 'demo', 'suite', 'medium')
        self.assertEqual(first['cpus_hint'], 8)
        self.assertEqual(second['cpus_hint'], 8)

    def test_learning_from_a_finished_run_lowers_the_next_reservation(self):
        claim(self.ledger)
        scheduler = self.scheduler()
        scheduler.admit('r1', 'demo', 'suite', 'medium')
        row = self.ledger.get('r1')
        for _ in range(3):
            learned = scheduler.learn(row, 900, 'passed')
        self.assertTrue(learned['learned'])
        self.assertEqual(learned['next_reservation_mib'], 1125)


class FakeDriver:
    """An executor that does what it is told, so the engine's logic is what fails."""

    def __init__(self, *, outcome='ok', exit_code=0, peak=1000 * 1048576,
                 destroy_clean=True, explode=None, log='hello\n', tree='ab' * 20):
        self.outcome, self.exit_code, self.peak = outcome, exit_code, peak
        self.destroy_clean, self.explode, self.log = destroy_clean, explode, log
        self.destroyed = []
        self.tree = tree

    def prepare(self, toolchain, source=None, log=print):
        if self.explode == 'prepare':
            from pandora.executor.interface import PrepareFailed
            raise PrepareFailed('no image')
        return Golden(name='golden-x', fingerprint='x', snapshot='warm', reused=True)

    def clone(self, golden, run_id, limits=None):
        if self.explode == 'clone':
            from pandora.executor.interface import CloneFailed
            raise CloneFailed('no space')
        return Instance(name='run-' + run_id, run_id=run_id, golden=golden.name,
                        clone_seconds=0.1, start_seconds=0.2)

    def inject(self, name, source, dest, method='device-rsync'):
        return 0.4

    def synthetic_git(self, name, dest, marks, message):
        if self.explode == 'git':
            from pandora.executor.interface import ExecutionFailed
            raise ExecutionFailed('git add failed')
        self.git = (name, dest, marks, message)
        return 2.9, self.tree, getattr(self, 'tree_failed', None)

    def harden(self, instance, limits):
        if self.explode == 'isolation':
            return {'memory.high': '1', 'eth0.port_isolation': 'ERR:veth9 not isolated'}
        return {'memory.high': '1', 'eth0.port_isolation': 'on'}

    def execute(self, instance, argv, env=None, cwd='/work', limits=None, on_log=None,
                on_tick=None, reattach=False):
        self.executed, self.env = True, dict(env or {})
        self.cwd, self.limits = cwd, limits
        if on_log:
            on_log(self.log)
        if on_tick and on_tick() == 'cancel':
            return Result(exit_code=-9, outcome='cancelled', seconds=1.0, usage=Usage())
        return Result(exit_code=self.exit_code, outcome=self.outcome, seconds=12.5,
                      usage=Usage(memory_peak=self.peak), evidence={'samples': []})

    def incus(self, *args, check=True, timeout=None):
        return 0, '', ''

    def destroy(self, instance):
        self.destroyed.append(instance.name)
        receipt = Receipt(run_id=instance.run_id, instance=instance.name, seconds=0.9,
                          instance_gone=True, volume_gone=True, veth_gone=True,
                          cgroup_gone=self.destroy_clean,
                          leftovers=() if self.destroy_clean else ('cgroup',))
        if not receipt.clean:
            raise DestroyIncomplete('left objects', receipt.__dict__)
        return receipt


class SuperviseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = runner.Paths(self.root).ensure()
        self.ledger = Ledger(self.paths.ledger)
        claim(self.ledger)
        self.paths.attempt('r1').mkdir(parents=True, exist_ok=True)
        (self.paths.attempt('r1') / 'toolchain.json').write_text(json.dumps(PLAN['worker']))
        self.ledger.update('r1', state='admitted', reservation_mib=2048, ceiling_mib=4096,
                           cpus_hint=2)

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def run_with(self, driver):
        import os
        os.environ['PANDORA_BUDGET_MIB'] = '8192'
        return runner.supervise(self.root, 'r1', driver=driver)

    def test_a_clean_zero_exit_is_the_only_way_to_pass(self):
        result = self.run_with(FakeDriver())
        self.assertEqual(result['outcome'], 'passed')
        self.assertEqual(result['cli_exit'], 0)
        self.assertEqual(result['layer'], 'command')
        self.assertEqual(result['peak_mib'], 1000)

    def request(self, **plan):
        (self.paths.attempt('r1') / 'request.json').write_text(json.dumps(
            {'plan': dict(PLAN, **plan),
             'git_marks': {'untracked': ['scratch.md'], 'ignored': []}}))

    def test_a_job_that_declares_git_gets_a_repository_before_its_command(self):
        self.request(git='synthetic')
        driver = FakeDriver()
        result = self.run_with(driver)
        self.assertEqual(result['outcome'], 'passed')
        name, dest, marks, message = driver.git
        self.assertEqual((name, dest), ('run-r1', '/work'))
        self.assertEqual(marks['untracked'], ['scratch.md'])
        self.assertIn(self.ledger.get('r1')['input_id'], message)
        self.assertEqual(result['durations']['git'], 2.9)

    def test_a_tree_that_cannot_be_computed_is_a_skip_not_a_failure(self):
        from unittest import mock
        from pandora.engine import verdict
        self.request(git='synthetic')
        driver = FakeDriver(tree=None)
        driver.tree_failed = 'lfs_pointers'
        with mock.patch.object(verdict, 'ready_state', return_value='ready'):
            result = self.run_with(driver)
        self.assertEqual(result['outcome'], 'passed')
        self.assertIsNone(result['tree'])
        self.assertEqual(result['verdict_skipped'], 'tree_failed:lfs_pointers')
        self.assertIn('synthetic git tree not computed (lfs_pointers)',
                      self.paths.log('r1').read_text())

    def test_shards_measure_source_before_grafting_generated_build_and_plan_files(self):
        self.request(git='synthetic')
        (self.paths.attempt('r1') / 'planout').mkdir()
        driver = FakeDriver()
        order = []
        inject, synthetic = driver.inject, driver.synthetic_git

        def recorded_inject(*args, **kwargs):
            order.append(kwargs.get('method'))
            return inject(*args, **kwargs)

        def recorded_git(*args, **kwargs):
            order.append('source-tree')
            return synthetic(*args, **kwargs)

        driver.inject, driver.synthetic_git = recorded_inject, recorded_git
        self.run_with(driver)
        self.assertEqual(order[:3], ['device-rsync', 'source-tree', 'device-rsync-over'])
    def test_a_job_that_does_not_declare_git_pays_nothing(self):
        self.request(git='none')
        driver = FakeDriver()
        result = self.run_with(driver)
        self.assertFalse(hasattr(driver, 'git'))
        self.assertNotIn('git', result['durations'])

    def test_a_repository_that_cannot_be_built_stops_the_run_before_it_starts(self):
        self.request(git='synthetic')
        driver = FakeDriver(explode='git')
        result = self.run_with(driver)
        self.assertEqual((result['outcome'], result['layer']), ('infra_failed', 'executor'))
        self.assertFalse(hasattr(driver, 'executed'))
        self.assertEqual(driver.destroyed, ['run-r1'])

    def test_a_run_is_pointed_at_the_workers_turbo_cache_when_it_answers(self):
        from pandora.tests.test_turbocache import Running
        running = Running(self.root / 'turbo-cache')
        try:
            driver = FakeDriver()
            result = self.run_with(driver)
        finally:
            running.stop()
        self.assertTrue(driver.env['TURBO_API'].endswith('/r/' + PLAN['repo']))
        self.assertEqual(driver.env['TURBO_CACHE'], 'remote:rw')
        self.assertEqual(result['evidence']['turbo_cache']['team'], 'linux')

    def test_a_cache_that_does_not_answer_costs_the_run_nothing_but_speed(self):
        driver = FakeDriver()
        result = self.run_with(driver)
        self.assertEqual(result['outcome'], 'passed')
        self.assertNotIn('TURBO_API', driver.env)
        self.assertIn('no cache server', result['evidence']['turbo_cache']['error'])

    def test_a_non_zero_exit_is_the_commands_failure_and_keeps_its_code(self):
        result = self.run_with(FakeDriver(outcome='failed', exit_code=7))
        self.assertEqual(result['outcome'], 'command_failed')
        self.assertEqual(result['cli_exit'], 7)
        self.assertEqual(result['layer'], 'command')

    def test_an_oom_never_reports_the_kill_signal_as_the_commands_verdict(self):
        result = self.run_with(FakeDriver(outcome='oom', exit_code=-9))
        self.assertEqual(result['outcome'], 'oom')
        self.assertEqual(result['observed_exit'], -9)
        self.assertEqual(result['cli_exit'], 70)
        self.assertEqual(result['layer'], 'watchdog')

    def test_a_timeout_is_not_a_failing_test_run(self):
        result = self.run_with(FakeDriver(outcome='timeout', exit_code=-9))
        self.assertEqual(result['outcome'], 'timed_out')
        self.assertEqual(result['cli_exit'], 70)

    def test_a_clone_failure_is_infra_and_destroys_nothing_that_was_never_made(self):
        driver = FakeDriver(explode='clone')
        result = self.run_with(driver)
        self.assertEqual(result['outcome'], 'infra_failed')
        self.assertEqual(result['layer'], 'executor')
        self.assertEqual(driver.destroyed, [])

    def test_a_run_whose_bridge_port_is_not_isolated_never_executes(self):
        """#172: refused as a retryable clone failure, and the instance destroyed."""
        driver = FakeDriver(explode='isolation')
        result = self.run_with(driver)
        self.assertEqual(result['outcome'], 'infra_failed')
        self.assertEqual(result['layer'], 'executor')
        self.assertEqual(result['evidence']['cause'], 'clone-failed')
        self.assertIn('not isolated', result['evidence']['error'])
        self.assertFalse(getattr(driver, 'executed', False))
        self.assertEqual(driver.destroyed, ['run-r1'])

    def test_a_passing_run_whose_machine_survives_destroy_is_not_a_pass(self):
        result = self.run_with(FakeDriver(destroy_clean=False))
        self.assertEqual(result['outcome'], 'infra_failed')
        self.assertFalse(result['receipt']['clean'])

    def test_a_canceled_run_exits_130(self):
        self.ledger.request_cancel('r1')
        result = self.run_with(FakeDriver())
        self.assertEqual(result['outcome'], 'cancelled')
        self.assertEqual(result['cli_exit'], 130)

    def test_the_instance_is_always_destroyed(self):
        driver = FakeDriver(outcome='failed', exit_code=1)
        self.run_with(driver)
        self.assertEqual(driver.destroyed, ['run-r1'])

    def test_the_log_is_a_file_beside_the_attempt(self):
        self.run_with(FakeDriver(log='line one\n'))
        self.assertIn('line one', self.paths.log('r1').read_text())

    def test_a_declared_output_that_produced_nothing_is_missing_not_empty(self):
        result = self.run_with(FakeDriver())
        self.assertEqual(result['evidence']['collected'], {'reports': 'missing'})

    def test_the_jobs_timeout_minutes_becomes_the_runs_wall_clock(self):
        self.request(timeout_minutes=45)
        driver = FakeDriver()
        result = self.run_with(driver)
        self.assertEqual(result['outcome'], 'passed')
        self.assertEqual(driver.limits.wall_seconds, 2700)

    def test_the_default_wall_clock_is_thirty_minutes(self):
        driver = FakeDriver()
        self.run_with(driver)
        self.assertEqual(driver.limits.wall_seconds, 1800)

    def test_a_wall_seconds_env_override_wins_over_timeout_minutes(self):
        self.request(timeout_minutes=45)
        self.ledger.update('r1', env={'PANDORA_WALL_SECONDS': '90'})
        driver = FakeDriver()
        self.run_with(driver)
        self.assertEqual(driver.limits.wall_seconds, 90)

    def test_the_command_runs_in_the_declared_cwd_under_work(self):
        self.ledger.update('r1', cwd='apps/desk')
        driver = FakeDriver()
        result = self.run_with(driver)
        self.assertEqual(result['outcome'], 'passed')
        self.assertEqual(driver.cwd, '/work/apps/desk')

    def test_the_root_cwd_stays_at_work(self):
        driver = FakeDriver()
        self.run_with(driver)
        self.assertEqual(driver.cwd, '/work')

    def test_running_it_twice_returns_the_first_result_rather_than_rerunning(self):
        first = self.run_with(FakeDriver())
        second = self.run_with(FakeDriver(outcome='failed', exit_code=1))
        self.assertEqual(first['outcome'], second['outcome'])


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = runner.Paths(self.root).ensure()
        self.ledger = Ledger(self.paths.ledger)

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def test_a_run_whose_supervisor_is_gone_becomes_infra_failed_never_passed(self):
        claim(self.ledger)
        self.ledger.update('r1', state='running', supervisor_pid=999999, instance='run-r1')
        answer = runner.reconcile(self.root, driver=FakeDriver())
        self.assertEqual(answer['infra_failed'], ['r1'])
        self.assertEqual(self.ledger.get('r1')['outcome'], 'infra_failed')

    def test_a_live_supervisor_is_adopted_and_left_alone(self):
        import os
        claim(self.ledger)
        self.ledger.update('r1', state='running', supervisor_pid=os.getpid())
        answer = runner.reconcile(self.root, driver=FakeDriver())
        self.assertEqual(answer['adopted'], ['r1'])
        self.assertEqual(self.ledger.get('r1')['state'], 'running')

    def test_the_orphans_instance_is_destroyed(self):
        claim(self.ledger)
        self.ledger.update('r1', state='running', supervisor_pid=999999, instance='run-r1')
        driver = FakeDriver()
        runner.reconcile(self.root, driver=driver)
        self.assertEqual(driver.destroyed, ['run-r1'])


class PulledFilesOwnershipTest(unittest.TestCase):
    """`incus file pull` runs under sudo, and a failed one leaves root's files."""

    ARTIFACTS = [{'kind': 'artifacts', 'paths': ['reports/web']}]

    def pulls(self, action):
        class Driver:
            def incus(self, *args, **kwargs):
                return action(Path(args[-1]))

        class Instance:
            name = 'run-r1'

        return Driver(), Instance()

    def test_a_pull_that_fails_part_way_still_takes_ownership(self):
        def partial(parent):
            (parent / 'web').mkdir()
            return 1, '', 'file vanished'

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(runner, 'take_ownership') as own:
            got = runner.collect(*self.pulls(partial), self.ARTIFACTS, tmp)
            self.assertEqual(got, {'reports/web': 'missing'})
            own.assert_called_once_with(Path(tmp))

    def test_a_pull_that_raises_still_takes_ownership(self):
        def stopped(parent):
            (parent / 'web').mkdir()
            raise TimeoutError('pull timed out')

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(runner, 'take_ownership') as own:
            with self.assertRaises(TimeoutError):
                runner.collect(*self.pulls(stopped), self.ARTIFACTS, tmp)
            own.assert_called_once_with(Path(tmp))

    def test_one_path_pulled_part_way_takes_ownership_and_is_not_a_success(self):
        def partial(into):
            (into / 'web').mkdir()
            return 1, '', 'file vanished'

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(runner, 'take_ownership') as own:
            self.assertFalse(runner.pull(*self.pulls(partial), 'reports/web', Path(tmp)))
            own.assert_called_once_with(Path(tmp))

    def test_a_pull_that_leaves_nothing_changes_no_ownership(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(runner, 'take_ownership') as own:
            got = runner.collect(*self.pulls(lambda parent: (1, '', 'not found')),
                                 self.ARTIFACTS, tmp)
            self.assertEqual(got, {'reports/web': 'missing'})
            own.assert_not_called()


class RetentionTest(unittest.TestCase):
    def test_old_attempts_go_and_recent_ones_stay(self):
        import time
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = runner.Paths(root).ensure()
            ledger = Ledger(paths.ledger)
            for name in ('old', 'new'):
                claim(ledger, request_id='req-' + name, run_id=name,
                      input_id='input-' + name)
                paths.attempt(name).mkdir(parents=True, exist_ok=True)
                ledger.finish(name, outcome='passed', exit_code=0)
            ledger.db.execute('UPDATE attempts SET finished=? WHERE run_id=?',
                              (time.time() - 200000, 'old'))
            answer = runner.retain(root, keep_seconds=3600, keep_failed_seconds=3600)
            ledger.close()
            self.assertEqual(answer['removed'], ['old'])
            self.assertTrue(paths.attempt('new').is_dir())
            self.assertFalse(paths.attempt('old').is_dir())

    def test_a_directory_that_cannot_be_deleted_does_not_stop_the_rest(self):
        import contextlib
        import io
        import shutil
        from pandora.engine import service
        with tempfile.TemporaryDirectory() as tmp:
            paths = runner.Paths(Path(tmp)).ensure()
            ledger = Ledger(paths.ledger)
            self.addCleanup(ledger.close)
            for name in ('stuck', 'roots', 'old'):
                claim(ledger, request_id='req-' + name, run_id=name, input_id='input-' + name)
                paths.attempt(name).mkdir(parents=True)
                ledger.finish(name, outcome='passed', exit_code=0)
                ledger.update(name, created=1, finished=2)
            real = shutil.rmtree
            owned = []

            def rmtree(path, *args, **kwargs):
                if Path(path).name == 'stuck' or (Path(path).name == 'roots'
                                                  and path not in owned):
                    raise PermissionError(13, 'Permission denied', str(path))
                return real(path, *args, **kwargs)

            out = io.StringIO()
            with mock.patch.object(shutil, 'rmtree', rmtree), \
                    mock.patch.object(runner, 'take_ownership', owned.append), \
                    contextlib.redirect_stdout(out):
                code = service.main(['--root', tmp, 'retain'])
            answer = json.loads(out.getvalue())
            self.assertEqual((code, answer['ok']), (1, False))
            self.assertEqual(sorted(answer['removed']), ['old', 'roots'])
            self.assertEqual(sorted(path.name for path in owned), ['roots', 'stuck'])
            self.assertEqual(list(answer['failed']), ['stuck'])
            self.assertIn('Permission denied', answer['failed']['stuck'])
            self.assertFalse(paths.attempt('old').exists())
            self.assertTrue(paths.attempt('stuck').is_dir())

    def test_retention_reaches_beyond_the_latest_ten_thousand_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = runner.Paths(Path(tmp)).ensure()
            ledger = Ledger(paths.ledger)
            self.addCleanup(ledger.close)
            claim(ledger, request_id='old', run_id='old')
            ledger.finish('old', outcome='passed', exit_code=0)
            ledger.update('old', created=1, finished=2)
            paths.attempt('old').mkdir()
            # Rows are enough to push the old directory out of recent(10000).
            ledger.db.execute('BEGIN')
            for i in range(10000):
                claim(ledger, request_id='new-%d' % i, run_id='new-%d' % i)
            ledger.db.execute('COMMIT')
            answer = runner.retain(paths.root)
            self.assertEqual(answer['removed'], ['old'])
            self.assertIsNotNone(ledger.get('old'))

    def snapshot(self, paths, repo, name, *, age):
        import os
        directory = paths.src / repo / name
        directory.mkdir(parents=True)
        (directory / 'file.txt').write_text(name)
        past = self.now - age
        os.utime(directory, (past, past))
        return directory

    def setUp(self):
        import os
        import time
        self.os, self.time = os, time
        self.now = time.time()

    def test_source_gc_keeps_latest_live_and_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = runner.Paths(Path(tmp)).ensure()
            ledger = Ledger(paths.ledger)
            # all past the grace window; s6 is the oldest collectible
            dirs = {name: self.snapshot(paths, 'repo', name, age=7200 + n * 60)
                    for n, name in enumerate(('s0', 's1', 's2', 's3', 's4', 's5', 's6'))}
            self.os.symlink(dirs['s0'], paths.src / 'repo' / 'latest')
            claim(ledger, run_id='r1', input_id='s1', source_path=str(dirs['s1']))
            fresh = self.snapshot(paths, 'repo', 'fresh', age=10)
            removed = runner.gc_sources(paths, ledger, grace_seconds=3600, keep=2,
                                        now=self.now)
            ledger.close()
            # s0 survives as latest, s1 as live, fresh by grace, s2+s3 by keep
            self.assertEqual(removed, ['s4', 's5', 's6'])
            for name in ('s0', 's1', 's2', 's3'):
                self.assertTrue(dirs[name].is_dir(), name)
            self.assertTrue(fresh.is_dir())
            for name in ('s4', 's5', 's6'):
                self.assertFalse(dirs[name].exists(), name)

    def test_gc_sources_command_keeps_live_sources_and_attempt_directories(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            paths = runner.Paths(Path(tmp)).ensure()
            ledger = Ledger(paths.ledger)
            live = self.snapshot(paths, 'repo', 'live', age=8000)
            fresh = self.snapshot(paths, 'repo', 'fresh', age=10)
            spare = [self.snapshot(paths, 'repo', 'spare-%d' % n, age=7200 + n * 60)
                     for n in range(5)]
            claim(ledger, run_id='live-run', input_id='live', source_path=str(live))
            paths.attempt('live-run').mkdir(parents=True)
            ledger.close()
            result = subprocess.run(
                [sys.executable, '-m', 'pandora.engine.service', '--root', str(paths.root),
                 'gc-sources'], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(result.stdout)['src_removed'], ['spare-4'])
            self.assertTrue(live.is_dir())
            self.assertTrue(fresh.is_dir())
            self.assertTrue(paths.attempt('live-run').is_dir())
            self.assertTrue(all(path.is_dir() for path in spare[:4]))
            self.assertFalse(spare[4].exists())

    def test_source_gc_reaps_orphaned_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = runner.Paths(Path(tmp)).ensure()
            ledger = Ledger(paths.ledger)
            old = self.snapshot(paths, 'repo', 'abc.partial.dead', age=4000)
            new = self.snapshot(paths, 'repo', 'def.partial.live', age=10)
            removed = runner.gc_sources(paths, ledger, now=self.now)
            ledger.close()
            self.assertEqual(removed, ['abc.partial.dead'])
            self.assertFalse(old.exists())
            self.assertTrue(new.is_dir())



class SourceConfinementTest(unittest.TestCase):
    """`submit` mounts `source_path` into the run's instance, so a source outside
    `<engine_root>/src` would hand the instance the engine root, keys included."""

    def setUp(self):
        import os
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'engine'
        self.paths = runner.Paths(self.root).ensure()
        (self.root / 'keys').mkdir()
        (self.root / 'keys' / 'verdict').write_text('secret')
        self.spawned = []
        for patch in (
                mock.patch.dict(os.environ, {'PANDORA_BUDGET_MIB': '8192'}),
                mock.patch.object(runner, 'spawn', lambda root, run_id, python=None:
                                  self.spawned.append(run_id) or 4242),
                mock.patch.object(runner, 'spawn_waiter',
                                  lambda root, run_id, python=None: 4343),
                mock.patch.object(runner, 'disk_headroom',
                                  lambda paths, driver=None: {'ok': True})):
            patch.start()
            self.addCleanup(patch.stop)

    def submit(self, source, request_id='req'):
        import contextlib
        import io
        from unittest import mock
        from pandora.engine import service
        request = {'request_id': request_id, 'input_id': 'input-a',
                   'source_path': source, 'plan': dict(PLAN, shards=None)}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch('sys.stdin', io.StringIO(json.dumps(request))):
            service.main(['--root', str(self.root), 'submit'])
        return json.loads(out.getvalue())

    def assertRefused(self, source):
        answer = self.submit(source)
        self.assertEqual((answer['ok'], answer['code']), (False, 'source-outside'), answer)
        self.assertEqual(self.spawned, [])

    def test_a_source_under_src_is_admitted(self):
        source = self.root / 'src' / 'demo' / 'input-a'
        source.mkdir(parents=True)
        answer = self.submit(str(source))
        self.assertTrue(answer['ok'], answer)

    def test_the_engine_root_and_its_keys_are_refused(self):
        self.assertRefused(str(self.root))
        self.assertRefused(str(self.root / 'keys'))
        self.assertRefused(str(self.root / 'src'))
        self.assertRefused(str(self.root / 'src' / '..'))
        self.assertRefused(str(self.root / 'src' / '..' / 'keys'))
        self.assertRefused('/etc')
        self.assertRefused('')
        self.assertRefused(None)

    def test_a_symlink_under_src_is_resolved_before_comparing(self):
        (self.root / 'src' / 'demo').mkdir(parents=True)
        link = self.root / 'src' / 'demo' / 'escape'
        link.symlink_to(self.root)
        self.assertRefused(str(link))
        keys = self.root / 'src' / 'demo' / 'keys'
        keys.symlink_to(self.root / 'keys')
        self.assertRefused(str(keys))


if __name__ == '__main__':
    unittest.main()
