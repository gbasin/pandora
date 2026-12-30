"""The canary's plan, derived from the enrolled configurations, with no worker.

On 2026-09-23 the canary proved two toolchain files that were not the toolchain
the enrolled `pandora.toml` ran on. These pin down the derivation: the golden
it proves is the one a routed run would build, and the journey it runs is the
journey job's own argv.
"""
import contextlib
import copy
import io
import os
import shlex
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from pandora.config import loader
from pandora.engine.runner import toolchain_of
from pandora.errors import ConfigError
from pandora.executor.interface import Golden, Instance, Receipt, Result, Usage
from pandora.worker import canary, enrolled, gc

EXAMPLES = Path(__file__).resolve().parents[1] / 'config/examples'
JOURNEYS = EXAMPLES / 'acme.pandora.toml'
SURFACES = EXAMPLES / 'acme-surfaces.pandora.toml'


def load(path):
    return loader.load(path)


class CanaryTable(unittest.TestCase):
    def raw(self):
        import tomllib
        return tomllib.loads(JOURNEYS.read_text())

    def test_the_table_is_parsed_and_kept_out_of_the_golden_identity(self):
        config = load(JOURNEYS)
        self.assertEqual(config['canary']['journey'], 'S0-01')
        self.assertEqual(config['canary']['compose'], 'tools/stack/compose.yml')
        self.assertNotIn('canary', config['worker'])
        raw = self.raw()
        del raw['worker']['canary']
        self.assertEqual(toolchain_of(loader.validate(raw)['worker']).fingerprint(),
                         enrolled.fingerprint_of(config),
                         'choosing a canary journey must not mint a new golden')

    def test_an_unknown_key_is_refused(self):
        raw = self.raw()
        raw['worker']['canary']['journeys'] = 'S0-02'
        with self.assertRaisesRegex(ConfigError, 'worker.canary has unknown key journeys'):
            loader.validate(raw)

    def test_an_id_needs_a_job_that_can_take_it(self):
        raw = self.raw()
        raw['worker']['canary']['surface'] = 'desk'
        with self.assertRaisesRegex(ConfigError, 'needs a job with id surface'):
            loader.validate(raw)
        raw = self.raw()
        raw['worker']['canary'] = {'journey': 'x', 'journey_job': 'check'}
        with self.assertRaisesRegex(ConfigError, 'takes no arguments'):
            loader.validate(raw)

    def test_absent_means_no_checks(self):
        raw = self.raw()
        del raw['worker']['canary']
        config = loader.validate(raw)
        self.assertIsNone(config['canary']['journey'])
        self.assertEqual(enrolled.canary_targets([('acme', config)],
                                                 engine_root='/e')[0]['notes'][0],
                         'no [worker.canary] journey, so no journey check')


class Derivation(unittest.TestCase):
    def enrollments(self, *pairs):
        return {'repos': [{'name': name, 'root': '/code/' + name, 'config': str(path)}
                          for name, path in pairs]}

    def fake_loader(self, calls):
        def load_for(root, fallback):
            calls.append((root, fallback))
            return load(fallback)
        return load_for

    def test_configs_go_through_the_daemon_loader_per_enrollment(self):
        calls = []
        entries = enrolled.configs(self.enrollments(('acme', JOURNEYS)),
                                   load=self.fake_loader(calls))
        self.assertEqual(calls, [('/code/acme', str(JOURNEYS))])
        self.assertEqual(entries[0][0], 'acme')

    def test_an_unreadable_config_fails_the_call_and_names_the_repo(self):
        def broken(root, fallback):
            raise ConfigError('no pandora.toml at ' + root)
        with self.assertRaisesRegex(ConfigError, 'enrolled repository acme: no pandora'):
            enrolled.configs(self.enrollments(('acme', JOURNEYS)), load=broken)

    def test_the_journey_check_is_the_journey_jobs_own_argv(self):
        config = load(JOURNEYS)
        [target] = enrolled.canary_targets([('acme', config)],
                                           engine_root='/home/ubuntu/pandora-engine')
        self.assertEqual(target['fingerprint'], enrolled.fingerprint_of(config))
        self.assertEqual(target['toolchain']['source_id'], 'acme-journey-runner-proxy')
        self.assertEqual(target['source'], '/home/ubuntu/pandora-engine/src/acme/latest')
        journey = target['journey']
        self.assertEqual(journey['argv'],
                         ['node', 'tools/validation/journey-runner.mjs', 'run', 'S0-01'])
        # The environment a routed journey gets: the repo's `set`, the job's
        # own `env`, and the job's `unset` applied last.
        self.assertEqual(journey['env']['JOURNEY_REPLAY'], 'cover')
        self.assertNotIn('CI', journey['env'])
        self.assertEqual(journey['cwd'], '/work')
        self.assertEqual(journey['compose'], 'tools/stack/compose.yml')
        self.assertIsNone(target['surface'])

    def test_the_surface_check_is_the_surface_jobs_validate(self):
        [target] = enrolled.canary_targets([('acme', load(SURFACES))], engine_root='/e')
        surface = target['surface']
        self.assertEqual(surface['step'], 'validate')
        self.assertEqual(surface['argv'], ['node', 'tools/validation/surface-runner.mjs',
                                           'validate', 'web'])
        self.assertEqual(surface['env']['SURFACE_WORKERS'], '1')

    def test_without_validate_the_surface_check_is_a_one_shard_plan(self):
        config = copy.deepcopy(load(SURFACES))
        config['jobs']['surface']['validate'] = None
        surface = enrolled.surface_check(config)
        self.assertEqual(surface['step'], 'plan')
        self.assertEqual(surface['argv'][3], 'web')
        self.assertIn('1', surface['argv'])
        self.assertIn(enrolled.PLAN_PATH, surface['argv'])
        self.assertFalse(any('{' in item for item in surface['argv']))

    def test_one_target_per_distinct_fingerprint(self):
        journeys, surfaces = load(JOURNEYS), load(SURFACES)
        targets = enrolled.canary_targets(
            [('acme', journeys), ('acme-copy', journeys), ('surfaces', surfaces)],
            engine_root='/e', source='/tmp/tree')
        self.assertEqual([item['repos'] for item in targets],
                         [['acme', 'acme-copy'], ['surfaces']])
        self.assertEqual({item['source'] for item in targets}, {'/tmp/tree'})

    def test_named_fingerprints_say_which_repositories_name_them(self):
        journeys, surfaces = load(JOURNEYS), load(SURFACES)
        named = enrolled.named_fingerprints([('b', journeys), ('a', journeys),
                                             ('s', surfaces)])
        self.assertEqual(named, {enrolled.fingerprint_of(journeys): 'a,b',
                                 enrolled.fingerprint_of(surfaces): 's'})

    def test_named_families_follow_the_repo_and_the_source_id(self):
        families = enrolled.named_families([('acme', load(JOURNEYS)),
                                            ('surfaces', load(SURFACES))])
        self.assertEqual(families, {('acme', 'acme-journey-runner-proxy'),
                                    ('acme', 'acme-surfaces')})


class FakeDriver:
    """The IncusDriver surface `canary.run` touches, recording what it was asked."""

    project = 'pandora'

    def __init__(self, built=()):
        self.built = set(built)
        self.prepared, self.executed = [], []
        self.neighbor = 'closed'          # what a run sees on another run's port
        self.gateway = 'open'             # what a run sees on the bridge address
        self.offline = set()              # instances with no eth0 address
        self.probes = []

    def address(self, name):
        if name in self.offline:
            return ''
        return '10.70.0.%d' % (len(name) % 200 + 2)

    def incus(self, *args, **kwargs):
        return 0, 'pandora,\n', ''

    def capacity(self, floor_gib):
        return {'ok': True, 'free_gib': 20.0, 'total_bytes': 40 << 30}

    def golden_name(self, toolchain):
        return 'golden-' + toolchain.fingerprint()

    def exists(self, name):
        return name in self.built

    def prepare(self, toolchain, source=None, log=None):
        self.prepared.append(source)
        name = self.golden_name(toolchain)
        self.built.add(name)
        return Golden(name=name, fingerprint=toolchain.fingerprint(), snapshot='warm',
                      reused=True)

    def clone(self, golden, tag, limits=None):
        return Instance(name=tag, run_id=tag, golden=golden.name, clone_seconds=0.1)

    def usage(self, instance):
        return Usage(memory_current=8 << 20, memory_high=460 << 20, memory_max=512 << 20,
                     events={'high': 0, 'max': 0, 'oom_kill': 0},
                     pressure={'memory_full_avg10': 0.0})

    oom_reason = 'memory-thrash'

    def harden(self, instance, limits):
        pass

    def sh(self, name, script, check=False, timeout=None):
        if '/dev/tcp/' in script:
            self.probes.append((name, script))
            if '/dev/tcp/10.70.0.1/' in script or '/dev/tcp/10.70.' not in script:
                return 0, self.gateway + '\n', ''
            return 0, self.neighbor + '\n', ''
        if 'docker info' in script:
            return 0, 'overlay2 2\n', ''
        if 'up -d' in script:
            return 0, 'ok\n4\n', ''
        if 'dd if=' in script:
            if 'count=128 ' in script:
                return 1, 'dd: error writing: Disk quota exceeded\n67108864\n', ''
            return 0, 'dd: error writing: Disk quota exceeded\n', ''
        return 0, '0\n', ''

    def execute(self, instance, argv, env=None, cwd=None, limits=None):
        self.executed.append((instance.name, list(argv), dict(env or {})))
        if instance.name == 'canary-oom':
            return Result(exit_code=137, outcome='oom', seconds=1.0, usage=Usage(),
                          evidence={'reason': self.oom_reason, 'events': {'high': 15000}})
        return Result(exit_code=0, outcome='ok', seconds=1.0,
                      usage=Usage(memory_peak=3000 * 1048576))

    def settle_qgroups(self):
        return False

    def volume_bytes(self, name):
        return 4 << 30

    def destroy(self, instance):
        return Receipt(run_id=instance.run_id, instance=instance.name, seconds=0.1,
                       instance_gone=True, volume_gone=True, veth_gone=True, cgroup_gone=True)


class CanaryRun(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        patch = mock.patch.object(canary, 'connects', return_value=True)
        self.host_reaches = patch.start()
        self.addCleanup(patch.stop)
        bridge = mock.patch.object(canary.turbocache, 'bridge_address',
                                   return_value='10.70.0.1')
        bridge.start()
        self.addCleanup(bridge.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = load(JOURNEYS)
        self.missing = str(self.root / 'src/acme/latest')

    def tearDown(self):
        self.tmp.cleanup()

    def targets(self, source):
        return enrolled.canary_targets([('acme', self.config)], engine_root='/e',
                                       source=source)

    def test_a_slow_boat_vm_passes_where_a_slow_worker_fails(self):
        from unittest import mock

        class Slow(FakeDriver):
            wall = None

            def clone(self, golden, tag, limits=None):
                return Instance(name=tag, run_id=tag, golden=golden.name, clone_seconds=4.3)

            def execute(self, instance, argv, env=None, cwd=None, limits=None):
                if instance.name == 'canary-oom':
                    self.wall = limits.wall_seconds
                    clock[0] += 118
                return super().execute(instance, argv, env=env, cwd=cwd, limits=limits)

        for environ, wall, failed in (
                ({}, 120, {'clone canary-oom under 2s', 'oom verdict inside 60s'}),
                ({'PANDORA_BROKER_URL': 'https://broker'}, 300, set())):
            clock, driver = [1000.0], Slow()
            with self.subTest(environ=environ), \
                    mock.patch.dict(os.environ, environ), \
                    mock.patch.object(canary.time, 'monotonic', lambda: clock[0]):
                driver.built.add(driver.golden_name(canary.toolchain_of(
                    self.targets(self.missing)[0]['toolchain'])))
                verdict = canary.run(self.root, targets=self.targets(self.missing),
                                     driver=driver)
                names = {row['check'] for row in verdict['checks'] if not row['ok']}
                self.assertEqual(driver.wall, wall)
                self.assertEqual(verdict['ok'], not failed, names)
                self.assertLessEqual(failed, names)

    def test_boat_refuses_missing_watchdog_inputs_before_stress_and_cleans_up(self):
        from dataclasses import replace
        from unittest import mock

        for change, detail in [
                ({'pressure': {}}, 'memory.pressure'),
                ({'pressure': {'memory_full_avg10': float('nan')}}, 'memory.pressure'),
                ({'events': {'high': 0, 'max': 0}}, 'oom_kill'),
                ({'memory_current': 0}, 'memory.current'),
                ({'memory_high': 0}, 'memory.high'),
                ({'memory_max': 1024 << 20}, 'memory.max')]:
            with self.subTest(detail=detail):
                driver = FakeDriver()
                targets = self.targets(self.missing)
                driver.built.add(driver.golden_name(canary.toolchain_of(targets[0]['toolchain'])))
                driver.usage = mock.Mock(return_value=replace(driver.usage(None), **change))
                verdict = canary.run(self.root, targets=targets, driver=driver, timing=canary.BOAT)
                self.assertFalse(verdict['ok'])
                self.assertTrue(any(detail in check['detail'] and not check['ok']
                                    for check in verdict['checks']), verdict)
                self.assertFalse(any(name == 'canary-oom' for name, *_ in driver.executed))
                self.assertTrue(any(check['check'] == 'canary-oom destroy receipt clean'
                                    and check['ok'] for check in verdict['checks']))

    def test_kernel_oom_does_not_prove_the_boat_watchdog(self):
        driver = FakeDriver()
        driver.oom_reason = 'oom_kill'
        targets = self.targets(self.missing)
        driver.built.add(driver.golden_name(canary.toolchain_of(targets[0]['toolchain'])))
        verdict = canary.run(self.root, targets=targets, driver=driver, timing=canary.BOAT)
        self.assertEqual([check['check'] for check in verdict['checks'] if not check['ok']],
                         ['watchdog detected file-cache thrash'])

    def test_compact_stress_is_scoped_to_qualified_boat_probe(self):
        seen = []

        class Recording(FakeDriver):
            thrash_seconds = 15.0

            def usage(self, instance):
                from dataclasses import replace
                return replace(super().usage(instance), memory_high=int(self.cap * .9) << 20,
                               memory_max=self.cap << 20)

            def harden(self, instance, limits):
                self.cap = limits.ceiling_mib

            def execute(self, instance, argv, env=None, cwd=None, limits=None):
                if instance.name == 'canary-oom':
                    seen.append((limits.ceiling_mib, limits.wall_seconds, self.thrash_seconds,
                                 'seq 1 24' in argv[-1], cwd))
                return super().execute(instance, argv, env=env, cwd=cwd, limits=limits)

        driver = Recording(built=self.built().built)
        for timing, compact in [(canary.BOAT, True), (canary.BOAT, False), (canary.WORKER, True)]:
            verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver,
                                 timing=timing, compact_watchdog=compact)
            self.assertTrue(verdict['ok'], verdict['reason'])
            self.assertEqual(driver.thrash_seconds, 15.0)
        canary.qualify_template(driver, Golden('seed', 'id', 'probe'))
        self.assertEqual(seen, [(192, 45, 2.0, True, '/'), (512, 300, 15.0, False, '/'),
                                (512, 120, 15.0, False, '/'), (512, 300, 15.0, False, '/')])

    def test_release_rejects_bad_signal_kernel_oom_and_dirty_cleanup(self):
        from unittest import mock

        golden = Golden('seed', 'id', 'probe')
        for failure in ('pressure', 'kernel', 'cleanup'):
            driver = FakeDriver()
            driver.destroy = mock.Mock(wraps=driver.destroy)
            if failure == 'pressure':
                from dataclasses import replace
                driver.usage = mock.Mock(return_value=replace(driver.usage(None), pressure={}))
            elif failure == 'kernel':
                driver.oom_reason = 'oom_kill'
            else:
                driver.destroy.side_effect = RuntimeError('dirty')
            with self.subTest(failure=failure), self.assertRaises((RuntimeError, ValueError)):
                canary.qualify_template(driver, golden)
            driver.destroy.assert_called_once()

    def test_a_boat_vm_whose_watchdog_never_fires_still_fails(self):
        from unittest import mock

        class Stuck(FakeDriver):
            def execute(self, instance, argv, env=None, cwd=None, limits=None):
                if instance.name == 'canary-oom':
                    return Result(exit_code=-9, outcome='timeout', seconds=300.0, usage=Usage(),
                                  evidence={'reason': 'wall'})
                return super().execute(instance, argv, env=env, cwd=cwd, limits=limits)

        driver = Stuck()
        driver.built.add(driver.golden_name(canary.toolchain_of(
            self.targets(self.missing)[0]['toolchain'])))
        with mock.patch.dict(os.environ, {'PANDORA_BROKER_URL': 'https://broker'}):
            verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver)
        self.assertFalse(verdict['ok'])
        self.assertIn('file-cache thrash is killed as oom', verdict['reason'])

    def test_boat_quota_uses_live_referenced_bytes_and_demands_a_partial_write(self):
        from unittest.mock import Mock
        driver = Mock()
        driver.volume_bytes.return_value = (4 << 30) + 1
        for rc, message, size, expected in (
                (1, 'Disk quota exceeded', 64 << 20, True),
                (0, 'Disk quota exceeded', 64 << 20, False),
                (1, 'No space left on device', 64 << 20, False),
                (1, 'Permission denied', 64 << 20, False),
                (1, 'Disk quota exceeded', 0, False),
                (1, 'Disk quota exceeded', 128 << 20, False),
                (1, 'Disk quota exceeded', 'unknown', False)):
            with self.subTest(rc=rc, message=message, size=size):
                driver.sh.return_value = (rc, '%s\n%s\n' % (message, size), '')
                ok, _ = canary.boat_quota_probe(driver, 'probe')
                self.assertEqual(ok, expected)
        driver.incus.assert_called_with('config', 'device', 'set', 'probe', 'root',
                                        'size=4161MiB', timeout=60)
        self.assertIn('count=128 ', driver.sh.call_args[0][1])

    def test_boat_quota_refuses_missing_or_inconsistent_accounting(self):
        from unittest.mock import Mock
        driver = Mock()
        driver.volume_bytes.return_value = 0
        with self.assertRaisesRegex(ValueError, 'referenced bytes'):
            canary.boat_quota_probe(driver, 'probe')
        driver.settle_qgroups.side_effect = RuntimeError('inconsistent')
        with self.assertRaisesRegex(RuntimeError, 'inconsistent'):
            canary.boat_quota_probe(driver, 'probe')
        driver.incus.assert_not_called()
        driver.sh.assert_not_called()

    def test_quota_error_before_dd_summary_is_not_discarded(self):
        # GNU dd reports a refused write before the records/byte summaries.
        # Execute the actual probe shell rather than mocking its final output.
        bindir = self.root / 'bin'
        bindir.mkdir()
        dd = bindir / 'dd'
        folder = self.root

        class RealProbe(FakeDriver):
            def sh(self, name, script, check=False, timeout=None):
                if 'dd if=' not in script:
                    return super().sh(name, script, check=check, timeout=timeout)
                script = script.replace('/work/.pandora-quota-probe',
                                        shlex.quote(str(folder / 'probe')))
                proc = subprocess.run(['sh', '-c', script], capture_output=True, text=True,
                                      env={**os.environ, 'PATH': str(bindir) + os.pathsep
                                           + os.environ.get('PATH', '')}, timeout=10)
                return proc.returncode, proc.stdout, proc.stderr

        for error, refused in (('Disk quota exceeded', True),
                               ('No space left on device', True),
                               ('Permission denied', False)):
            with self.subTest(error=error):
                dd.write_text('#!/bin/sh\n' + "printf '%s\\n' "
                              + shlex.quote('dd: error writing: ' + error)
                              + " '1920+0 records out' '2013954048 bytes copied' >&2\nexit 1\n")
                dd.chmod(0o755)
                driver = RealProbe(built={'golden-' + enrolled.fingerprint_of(self.config)})
                verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver)
                self.assertEqual(verdict['ok'], refused, verdict['reason'])
                row = next(r for r in verdict['checks']
                           if r['check'] == 'disk quota refuses an over-limit write')
                self.assertEqual(row['ok'], refused)
                self.assertIn(error, row['detail'])

    def test_an_absent_source_and_no_golden_says_the_first_run_has_not_happened(self):
        driver = FakeDriver()
        verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver)
        self.assertFalse(verdict['ok'])
        [row] = [row for row in verdict['checks'] if not row['ok']]
        self.assertIn('acme source for golden-', row['check'])
        self.assertIn(self.missing + ' is absent', row['detail'])
        self.assertIn('first routed run', row['detail'])
        self.assertEqual(driver.prepared, [], 'nothing was built from a tree that is not there')

    def test_an_absent_source_is_fine_when_the_golden_is_built(self):
        name = 'golden-' + enrolled.fingerprint_of(self.config)
        driver = FakeDriver(built={name})
        verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver)
        self.assertTrue(verdict['ok'], verdict['reason'])
        self.assertEqual(set(driver.prepared), {None})
        journey = [item for item in driver.executed if item[0] == 'canary-journey'][0]
        self.assertEqual(journey[1][-1], 'S0-01')
        self.assertEqual(journey[2]['JOURNEY_REPLAY'], 'cover')
        self.assertIn('acme journey S0-01 passes', [row['check'] for row in verdict['checks']])

    def test_a_present_source_builds_the_golden(self):
        tree = self.root / 'tree'
        tree.mkdir()
        driver = FakeDriver()
        verdict = canary.run(self.root, targets=self.targets(str(tree)), driver=driver)
        self.assertTrue(verdict['ok'], verdict['reason'])
        self.assertEqual(driver.prepared[0], str(tree))

    def prepared_run(self, exit_code):
        """A `[worker]` table with a prepare_command, against a built golden."""
        self.config = copy.deepcopy(self.config)
        self.config['worker']['prepare_command'] = 'pnpm -r build'

        class Preparing(FakeDriver):
            def execute(self, instance, argv, env=None, cwd=None, limits=None):
                if instance.name == 'canary-journey' and argv[:2] == ['bash', '-c']:
                    self.executed.append((instance.name, list(argv), dict(env or {}), cwd))
                    return Result(exit_code=exit_code, outcome='ok' if exit_code == 0
                                  else 'failed', seconds=3.2, usage=Usage())
                return super().execute(instance, argv, env=env, cwd=cwd, limits=limits)
        driver = Preparing(built={'golden-' + enrolled.fingerprint_of(self.config)})
        return driver, canary.run(self.root, targets=self.targets(self.missing), driver=driver)

    def test_the_journey_clone_runs_prepare_command_first(self):
        """#88: the canary proved a journey in a clone no routed run ever gets."""
        driver, verdict = self.prepared_run(0)
        self.assertTrue(verdict['ok'], verdict['reason'])
        names = [item[0] for item in driver.executed]
        self.assertEqual(names[:2], ['canary-journey', 'canary-journey'])
        prep, journey = driver.executed[0], driver.executed[1]
        self.assertEqual(prep[1], ['bash', '-c', 'pnpm -r build'])
        self.assertEqual(prep[3], '/work')
        self.assertEqual(prep[2]['JOURNEY_REPLAY'], 'cover', 'the job env, as the runner')
        self.assertEqual(journey[1][-1], 'S0-01')
        self.assertIn('acme prepare_command in 3s',
                      [row['check'] for row in verdict['checks']])

    def test_a_failing_prepare_command_fails_the_canary(self):
        driver, verdict = self.prepared_run(2)
        self.assertFalse(verdict['ok'])
        [row] = [row for row in verdict['checks'] if not row['ok']]
        self.assertEqual(row['check'], 'acme prepare_command in 3s')
        self.assertIn('exit=2', row['detail'])
        self.assertNotIn(['node', 'tools/validation/journey-runner.mjs', 'run', 'S0-01'],
                         [item[1] for item in driver.executed])

    def test_no_prepare_command_runs_no_extra_step(self):
        name = 'golden-' + enrolled.fingerprint_of(self.config)
        driver = FakeDriver(built={name})
        verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver)
        self.assertFalse(any(item[1][:2] == ['bash', '-c'] for item in driver.executed
                             if item[0] == 'canary-journey'))
        self.assertFalse(any('prepare_command' in row['check'] for row in verdict['checks']))

    def built(self):
        return FakeDriver(built={'golden-' + enrolled.fingerprint_of(self.config)})

    def test_two_runs_that_cannot_reach_each_other_pass(self):
        """#172: a run's 0.0.0.0 port is the host's to reach, not a neighbor's."""
        driver = self.built()
        verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver)
        self.assertTrue(verdict['ok'], verdict['reason'])
        rows = {row['check']: row for row in verdict['checks']}
        self.assertTrue(rows['a run port answers the host']['ok'])
        self.assertTrue(rows['an isolated run reaches the bridge DNS']['ok'])
        self.assertTrue(rows['runs cannot reach each other on the bridge']['ok'])
        [(first, gateway), (prober, script)] = driver.probes
        self.assertEqual((first, prober), ('canary-net-b', 'canary-net-b'))
        self.assertIn('/dev/tcp/10.70.0.1/53', gateway, 'the positive probe comes first')
        self.assertIn('/dev/tcp/%s/%d' % (driver.address('canary-net-a'), canary.PROBE_PORT),
                      script)
        self.assertIn('canary-net-a destroy receipt clean', rows)
        self.assertIn('canary-net-b destroy receipt clean', rows)

    def test_a_neighbor_that_answers_fails_the_canary(self):
        driver = self.built()
        driver.neighbor = 'open'
        verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver)
        self.assertFalse(verdict['ok'])
        [row] = [row for row in verdict['checks'] if not row['ok']]
        self.assertEqual(row['check'], 'runs cannot reach each other on the bridge')
        self.assertIn('open', row['detail'])

    def test_a_listener_the_host_cannot_reach_proves_nothing(self):
        """A closed neighbor port means isolation only when the port was open."""
        from unittest import mock
        self.host_reaches.return_value = False
        driver = self.built()
        with mock.patch.object(canary, 'LISTEN_SECONDS', 0):
            verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver)
        self.assertFalse(verdict['ok'])
        [row] = [row for row in verdict['checks'] if not row['ok']]
        self.assertEqual(row['check'], 'a run port answers the host')
        self.assertNotIn('runs cannot reach each other on the bridge',
                         [row['check'] for row in verdict['checks']],
                         'no neighbor probe against an empty port')

    def test_a_second_run_with_no_network_fails_rather_than_proving_isolation(self):
        """A refused connect from a run that reaches nothing proves nothing."""
        from unittest import mock
        for broken in ('no address', 'no reach'):
            driver = self.built()
            if broken == 'no address':
                driver.offline.add('canary-net-b')
            else:
                driver.gateway = 'closed'
            with mock.patch.object(canary, 'LISTEN_SECONDS', 0.3):
                verdict = canary.run(self.root, targets=self.targets(self.missing),
                                     driver=driver)
            self.assertFalse(verdict['ok'], broken)
            checks = {row['check']: row['ok'] for row in verdict['checks']}
            self.assertFalse(checks['an isolated run reaches the bridge DNS'], broken)
            self.assertNotIn('runs cannot reach each other on the bridge', checks, broken)

    def test_an_isolated_run_still_reaches_a_serving_turbo_cache(self):
        from unittest import mock
        driver = self.built()
        served = ({'TURBO_API': 'http://10.0.0.1:4199/r/canary'}, '')
        with mock.patch.object(canary.turbocache, 'env_for', return_value=served):
            verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver)
        self.assertTrue(verdict['ok'], verdict['reason'])
        self.assertIn('an isolated run reaches the turbo cache',
                      [row['check'] for row in verdict['checks']])
        [(prober, cache), _] = driver.probes
        self.assertEqual(prober, 'canary-net-b')
        self.assertIn('/dev/tcp/10.0.0.1/4199', cache)

    def test_a_sweep_during_a_canary_removes_nothing(self):
        """#310: a canary's instances and goldens have no ledger row."""
        receipts, touched = [], []
        root = self.root

        class Swept(FakeDriver):
            def instances(self, *, check=False):
                touched.append('instances')
                return [{'name': 'run-canary-journey', 'state': 'RUNNING', 'created': ''}]

            def pool_usage(self):
                return {'ok': True}

            def qgroups(self):
                return {}

            def clone(self, golden, tag, limits=None):
                receipts.append(gc.sweep(root, self, keep=0))
                receipts.append(gc.sweep(root, self, keep=0, goldens_only=True))
                return super().clone(golden, tag, limits=limits)

        spec = self.config['worker']
        driver = Swept(built=['golden-' + toolchain_of(spec).fingerprint()])
        verdict = canary.run(self.root, targets=self.targets(self.missing), driver=driver)
        self.assertTrue(verdict['ok'], verdict['reason'])
        self.assertTrue(receipts)
        for receipt in receipts:
            self.assertFalse(receipt['ok'])
            self.assertIn('a canary or another sweep is running', receipt['reason'])
            self.assertEqual(receipt['removed'], [])
        self.assertEqual(touched, [])
        self.assertEqual(gc.sweep(self.root, driver, dry_run=True)['removed'][0]['name'],
                         'run-canary-journey', 'the lock ends with the canary')

    def test_a_canary_waits_for_a_sweep_or_another_canary(self):
        for sweeping in (True, False):
            with self.subTest(sweeping=sweeping):
                self.waits_for(sweeping)

    def waits_for(self, sweeping):
        started = threading.Event()

        class Started(FakeDriver):
            def incus(self, *args, **kwargs):
                started.set()
                return super().incus(*args, **kwargs)

        thread = threading.Thread(target=canary.run, args=(self.root,),
                                  kwargs={'targets': [], 'driver': Started()})
        with gc.canary_lock(self.root, sweeping=sweeping) as free, \
                contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertTrue(free)
            thread.start()
            self.assertFalse(started.wait(timeout=0.3))
            self.assertIn('waiting for a gc', said.getvalue())
        thread.join(timeout=10)
        self.assertTrue(started.is_set())

    def test_no_targets_is_a_failure_not_a_pass(self):
        verdict = canary.run(self.root, targets=[], driver=FakeDriver())
        self.assertFalse(verdict['ok'])
        self.assertIn('a toolchain to prove', verdict['reason'])


class GcCommand(unittest.TestCase):
    """`pandora worker gc` passes the enrolled fingerprints as `--protect`."""

    def test_the_client_protects_what_the_enrolled_configs_name(self):
        import argparse
        import contextlib
        import io
        from unittest import mock
        from pandora.worker import cli
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / 'config.toml'
            settings_path.write_text('[[repos]]\nname = "acme"\nroot = "%s"\nconfig = "%s"\n'
                                     % (tmp, JOURNEYS))
            args = argparse.Namespace(config=str(settings_path), dry_run=True, keep=1,
                                      protect=['golden-abc'], json=False)
            fingerprint = enrolled.fingerprint_of(load(JOURNEYS))
            answer = {'ok': True, 'dry_run': True, 'removed': [], 'failed': [],
                      'kept': [{'kind': 'golden', 'name': 'golden-' + fingerprint,
                                'why': 'named by acme pandora.toml'}], 'pool': {}}
            out = io.StringIO()
            with mock.patch.object(cli, 'remote_call', return_value=answer) as call, \
                    contextlib.redirect_stdout(out):
                self.assertEqual(cli.cmd_gc(args), 0)
        argv = call.call_args[0][1]
        self.assertEqual(argv[:3], ['gc', '--dry-run', '--keep'])
        self.assertIn('%s=acme' % fingerprint, argv)
        self.assertIn('abc=the command line', argv)
        self.assertIn('acme=acme-journey-runner-proxy', argv)
        # The marker that tells the worker the family list is an answer --
        # empty means "nothing is enrolled", not "nobody could say" -- and
        # the repos that scope the orphan rule to this client's enrollment.
        self.assertIn('--families-known', argv)
        self.assertEqual(argv[argv.index('--repos') + 1], 'acme')
        self.assertIn('named by acme pandora.toml', out.getvalue())

    def test_no_config_file_ships_no_enrollment_claims(self):
        """`load` of an absent config yields zero repos; that is "nobody could
        say", never the authoritative "nothing is enrolled"."""
        import argparse
        import contextlib
        import io
        from unittest import mock
        from pandora.worker import cli
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(config=str(Path(tmp) / 'absent.toml'),
                                      dry_run=True, keep=None, protect=[],
                                      json=False)
            answer = {'ok': True, 'dry_run': True, 'removed': [], 'failed': [],
                      'kept': [], 'pool': {}}
            out = io.StringIO()
            with mock.patch.object(cli, 'remote_call', return_value=answer) as call, \
                    contextlib.redirect_stdout(out):
                self.assertEqual(cli.cmd_gc(args), 0)
        argv = call.call_args[0][1]
        self.assertNotIn('--families-known', argv)
        self.assertNotIn('--family', argv)
        self.assertNotIn('--repos', argv)


if __name__ == '__main__':
    unittest.main()
