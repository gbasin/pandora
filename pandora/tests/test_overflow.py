"""Primary-worker ownership and custody recovery, with real ledger/files."""
from contextlib import closing, redirect_stdout
import copy
import io
import json
from pathlib import Path
import fcntl
import shutil
import sqlite3
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from pandora.engine import admission, overflow, runner, service
from pandora.engine.ledger import Ledger
from pandora.engine.scheduler import Scheduler
from pandora.snapshot import freeze
from pandora.tests.test_engine import PLAN


def packed(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name);info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class OverflowRouting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.paths = runner.Paths(Path(self.tmp.name) / 'engine').ensure()
        self.source = self.paths.src / 'demo/frozen';self.source.mkdir(parents=True)
        (self.source / 'hello.py').write_text('print("hello")\n')
        self.manifest = [freeze.entry(self.source, 'hello.py')]
        self.plan = copy.deepcopy(PLAN)
        self.plan.update(repo='demo',job='suite',size='medium',where='remote')
        self.request = {'request_id':'request-original','input_id':freeze.input_id(self.manifest),
                        'manifest':self.manifest,'source_path':str(self.source),
                        'plan':self.plan,'client':'owner'}
        self.ledger = Ledger(self.paths.ledger);self.addCleanup(self.ledger.close)
        self.ledger.claim('request-original','r-original',repo='demo',job='suite',
            input_id=self.request['input_id'],source_path=str(self.source),
            argv=self.plan['argv'],env=self.plan['env'],cwd=self.plan['cwd'],
            outputs=self.plan['outputs'],size_class='medium',client='owner')
        self.ledger.update('r-original',queued_at=100,queue_deadline=600)
        self.attempt = self.paths.attempt('r-original');self.attempt.mkdir()
        runner.write_json(self.attempt / 'request.json',self.request)
        (self.paths.root / 'cpus_per_run').write_text('4')
        (self.paths.root / 'min_engine_version').write_text('7')
        self.token = Path(self.tmp.name) / 'token';self.token.write_text('scoped-primary-token')
        self.policy = {'enabled':True,'url':'http://127.0.0.1:18081',
                       'token_file':str(self.token),'after_seconds':10,'allow':['demo:suite']}
        self.enable()

    def enable(self):
        (self.paths.root / 'overflow.toml').write_text(
            'enabled = true\nurl = "http://127.0.0.1:18081"\n'
            f'token_file = "{self.token}"\nafter_seconds = 10\nallow = ["demo:suite"]\n')

    def claim(self):
        return overflow.claim_if_eligible(self.paths,self.ledger,
                                          self.ledger.get('r-original'),now=120)

    def result(self):
        row = self.ledger.get('r-original')
        result = {k:row[k] for k in ('run_id','request_id','input_id','repo','job',
                  'reservation_mib','ceiling_mib','cpus_hint','client')}
        result.update(argv=self.plan['argv'],size_used=row['size_class'],outcome='passed',
                      cli_exit=0,observed_exit=0,receipt={'clean':True},verdict=None,
                      peak_mib=123,durations={},evidence={},finished=200)
        return result

    def state(self,**values):
        identity = overflow.hashlib.sha256(overflow.verdict.canonical(
            overflow.packet_of(self.paths,self.ledger.get('r-original')))).hexdigest()
        return json.dumps(dict(identity=identity,**values)).encode()

    def blob(self, result=None, **files):
        return packed({'result.json':json.dumps(result or self.result()).encode(),
                       'log':b'actual command output\n','outputs/artifact.txt':b'evidence',**files})

    def test_delta_omits_only_matching_regular_bytes_and_still_verifies_the_tree(self):
        self.claim()
        row = self.ledger.get('r-original')
        base = {'files': {'hello.py': self.manifest[0]['sha256']}}
        def names():
            raw = overflow.input_archive(self.paths, row, base=base)
            with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
                self.assertEqual(json.load(archive.extractfile('packet.json'))['manifest'], self.manifest)
                return archive.getnames()
        self.assertNotIn('source/hello.py', names())
        base['files']['hello.py'] = '0' * 64
        self.assertIn('source/hello.py', names())
        base['files']['hello.py'] = self.manifest[0]['sha256']
        (self.source / 'hello.py').write_text('different')
        with self.assertRaises(overflow.SnapshotError):
            names()

    def test_delta_decline_rechecks_custody_before_full_upload(self):
        import urllib.error
        with (self.paths.root / 'overflow.toml').open('a') as out:
            out.write('source_delta = ["demo:suite"]\n')
        self.claim()
        calls = []
        class Broker:
            def call(inner, run, action='', method='GET', body=None):
                calls.append((method, action))
                if action == 'source-base':
                    self.assertEqual(json.loads(body)['manifest'], self.manifest)
                    return json.dumps(dict(version=1, base='a' * 64,
                        files={'hello.py':self.manifest[0]['sha256']})).encode()
                if action == 'result':return self.blob()
                if action == 'ack':return b'{}'
                if method == 'GET':
                    raise urllib.error.HTTPError('', 404, '', {}, None)
                with tarfile.open(fileobj=io.BytesIO(body)) as tar:
                    self.assertEqual('source/hello.py' in tar.getnames(), not action)
                if action:
                    raise urllib.error.HTTPError('', 415, '', {}, None)
                return self.state(result_ready=True)
        with patch.object(overflow.time, 'time', return_value=150):
            result = overflow.supervise(self.paths.root,'r-original',broker=Broker())
        self.assertEqual(result['outcome'],'passed')
        self.assertEqual(calls[:5], [('GET',''), ('POST','source-base'),
                                    ('PUT','delta/' + 'a' * 64), ('GET',''), ('PUT','')])

    def test_offers_are_optional_and_only_for_allowed_jobs(self):
        from unittest.mock import Mock
        self.claim()
        row = self.ledger.get('r-original')
        broker = Mock()
        broker.call.side_effect = [b'{}', b'not json', OSError(), b'{"version":1,"base":"../","files":{"a":"x"}}']
        for _ in range(4):
            self.assertIsNone(overflow.source_base(broker, self.paths, row))
        import urllib.error
        broker.call.side_effect = urllib.error.HTTPError('', 412, 'identity conflict', {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            overflow.source_base(broker, self.paths, row)
        with (self.paths.root / 'overflow.toml').open('a') as out:
            out.write('source_delta = ["demo:other"]\n')
        with self.assertRaises(ValueError):
            overflow.config(self.paths)

    def early(self, verdicts, *, refuse=False, concurrent=False):
        from pandora.engine import waitlist
        with (self.paths.root / 'overflow.toml').open('a') as out:
            out.write('early_reserve = ["demo:suite"]\n')
        calls = []
        def call(broker, run, action, **kwargs):
            with (self.paths.root / 'admission.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            calls.append(action)
            if action == 'release':
                return b'{}'
            self.assertIsNone(self.ledger.get(run)['destination'])
            if refuse:
                raise TimeoutError()
            if concurrent:
                self.ledger.update(run, destination='boat', state='admitted')
            return json.dumps(dict(version=1, reserved=True, identity=broker.identity,
                                   seconds=180)).encode()
        with patch.object(waitlist, 'admit', side_effect=verdicts), \
                patch.object(overflow.Broker, 'call', call), patch.object(runner, 'spawn', return_value=42):
            result = waitlist.wait(self.paths.root, 'r-original', clock=lambda: 101,
                                   sleep=lambda _: None)
        return result, calls

    def test_local_wins_during_offer_and_releases_unused_hold(self):
        busy = dict(admitted=False, reason='memory')
        self.assertEqual(self.early([busy, dict(admitted=True)]),
                         ('admitted', ['reserve', 'release']))

    def test_second_waiter_does_not_release_a_committed_reservation(self):
        busy = dict(admitted=False, reason='slots')
        self.assertEqual(self.early([busy], concurrent=True), ('admitted', ['reserve']))

    def test_unavailable_broker_keeps_local_queue_without_repeated_offers(self):
        busy = dict(admitted=False, reason='slots')
        self.assertEqual(self.early([busy, busy, dict(admitted=True)], refuse=True),
                         ('admitted', ['reserve']))
        self.assertFalse((self.attempt / 'overflow-policy.json').exists())

    def test_reserved_claim_pins_upload_across_relay_restart(self):
        import urllib.error
        self.assertEqual(self.early([dict(admitted=False, reason='queue')] * 2),
                         ('boat', ['reserve']))
        self.assertEqual(self.ledger.get('r-original')['admitted_at'], 101)
        self.enable()
        uploads = []
        class Broker:
            def call(inner, run, action='', method='GET', body=None):
                if method == 'PUT':
                    uploads.append(action)
                    return self.state(result_ready=True)
                if action == 'result':return self.blob()
                if action == 'ack':return b'{}'
                raise urllib.error.HTTPError('', 404, '', {}, None)
        with patch.object(overflow.time, 'time', return_value=150):
            result = overflow.supervise(self.paths.root, 'r-original', broker=Broker())
        self.assertEqual(result['outcome'], 'passed')
        self.assertEqual(uploads, ['reserved'])

    def test_reservation_does_not_authorize_another_packet_or_late_claim(self):
        with (self.paths.root / 'overflow.toml').open('a') as out:
            out.write('early_reserve = ["demo:suite"]\n')
        probes = []
        row = self.ledger.get('r-original')
        self.assertFalse(overflow.claim_if_eligible(self.paths, self.ledger, row, now=101,
                                                    probes=probes))
        settings, identity, body = probes[0]
        for offer in [(settings, identity, 0), (settings, 'f'*64, float('inf'))]:
            self.assertFalse(overflow.claim_if_eligible(self.paths, self.ledger, row, now=102,
                                                        reservation_offer=offer))
        self.assertTrue(self.claim())

    def test_disabled_default_and_age(self):
        self.assertFalse(overflow.claim_if_eligible(self.paths,self.ledger,
            self.ledger.get('r-original'),now=105))
        (self.paths.root / 'overflow.toml').unlink()
        self.assertFalse(self.claim())

    def test_sticky_claim_cannot_consume_or_reenter_ovh(self):
        self.assertTrue(self.claim());self.assertFalse(self.claim())
        with closing(admission.Store(str(self.paths.peaks))) as store:
            scheduler = Scheduler(self.ledger,store,budget_mib=8192)
            self.assertEqual(scheduler.held_mib(),0)
            self.assertEqual(scheduler.queue(now=120),[])
            self.assertEqual(scheduler.admit('r-original','demo','suite')['reason'],'destination')
        with patch('pandora.engine.overflow.supervise',return_value='remote') as remote:
            self.assertEqual(runner.supervise(self.paths.root,'r-original'),'remote')
        remote.assert_called_once()

    def test_large_ceiling_and_unsupported_jobs_stay_on_ovh(self):
        self.plan['size'] = 'future'
        runner.write_json(self.attempt / 'request.json',self.request)
        with patch.dict(admission.CLASSES, {'future':24576}):
            self.assertFalse(self.claim())
        self.plan['size'] = 'medium';self.plan['session'] = {'name':'server'}
        runner.write_json(self.attempt / 'request.json',self.request)
        self.assertFalse(self.claim())

    def test_freezes_fully_verified_source_and_engine(self):
        self.assertTrue(self.claim())
        raw = overflow.input_archive(self.paths,self.ledger.get('r-original'))
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            packet = json.load(tar.extractfile('packet.json'))
            self.assertEqual(packet['request']['input_id'],self.request['input_id'])
            self.assertEqual(packet['manifest'],self.manifest)
            self.assertNotIn('manifest',packet['request'])
            self.assertIn('engine/pandora/engine/overflow.py',tar.getnames())
            self.assertIn('engine/pandora/engine/bundle.py',tar.getnames())
        (self.source / 'hello.py').write_text('changed')
        with self.assertRaises(Exception):overflow.input_archive(self.paths,self.ledger.get('r-original'))

    def test_worker_accepts_the_archive_the_primary_builds(self):
        from pandora.engine import overflow_worker
        self.assertTrue(self.claim())
        raw = overflow.input_archive(self.paths,self.ledger.get('r-original'))
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            packet = json.load(tar.extractfile('packet.json'))
        root = Path(self.tmp.name).resolve() / 'boat-engine'
        source = root / 'src' / 'repo' / 'frozen-input'
        shutil.copytree(self.source, source)
        plan = packet['request']['plan']
        validated, _ = overflow_worker.validate(packet, source, root, {(plan['repo'], plan['job'])})
        self.assertEqual(validated, source)
        # Each manifest entry crosses the wire once.
        self.assertEqual(json.dumps(packet).count(self.manifest[0]['sha256']), 1)

    def test_attempt_claimed_before_format_two_keeps_its_identity(self):
        self.assertTrue(self.claim())
        (self.paths.attempt('r-original') / overflow.PACKET_FORMAT).unlink()
        row = self.ledger.get('r-original')
        legacy = {'run_id':'r-original','request':dict(self.request,client=row['client']),
                  'manifest':self.manifest,
                  'limits':{k:row[k] for k in ('reservation_mib','ceiling_mib','cpus_hint')}}
        self.assertEqual(overflow.packet_of(self.paths,row),legacy)
        raw = overflow.input_archive(self.paths,row)
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            self.assertEqual(json.load(tar.extractfile('packet.json')),legacy)

    def test_collection_preserves_original_identity_and_outputs(self):
        self.claim()
        result = overflow.receive(self.paths,self.ledger,'r-original',self.blob(),self.policy)
        self.assertEqual(self.ledger.get('r-original')['outcome'],'passed')
        self.assertEqual((self.attempt / 'outputs/artifact.txt').read_bytes(),b'evidence')
        self.assertEqual(json.loads(self.paths.result('r-original').read_text()),result)
        self.assertTrue((self.attempt / 'overflow-ack.pending').exists())

    def test_a_result_that_dropped_its_traces_is_collected(self):
        self.claim()
        dropped = [{'path': 'out/a-trace.zip', 'bytes': 9}]
        blob = self.blob(dict(self.result(), dropped_traces=dropped),
                         **{'outputs/out/traces-dropped.txt': b'gone'})
        overflow.receive(self.paths, self.ledger, 'r-original', blob, self.policy)
        saved = json.loads(self.paths.result('r-original').read_text())
        self.assertEqual((saved['outcome'], saved['dropped_traces']), ('passed', dropped))
        self.assertEqual((self.attempt / 'outputs/out/traces-dropped.txt').read_bytes(), b'gone')

    def test_wrong_identity_bad_receipt_and_unsafe_output_never_pass(self):
        self.claim()
        for changes in ({'input_id':'different'},{'receipt':{'clean':False}},
                        {'argv':['different']},{'ceiling_mib':123}):
            with self.subTest(changes=changes):
                result = self.result();result.update(changes)
                with self.assertRaises(ValueError):
                    overflow.receive(self.paths,self.ledger,'r-original',self.blob(result),self.policy)
                self.assertNotEqual(self.ledger.get('r-original')['state'],'finished')
        with self.assertRaises(ValueError):
            overflow.receive(self.paths,self.ledger,'r-original',
                             self.blob(**{'outputs/../../escape':b'bad'}),self.policy)
        self.assertFalse(self.paths.result('r-original').exists())

    def test_cancel_before_collection_wins_without_publishing_pass(self):
        self.claim();self.ledger.request_cancel('r-original')
        result = overflow.receive(self.paths,self.ledger,'r-original',self.blob(),self.policy)
        self.assertEqual(result['outcome'],'cancelled');self.assertEqual(result['cli_exit'],130)
        self.assertIsNone(result['verdict'])

    def test_reconcile_adopts_boat_and_never_fabricates_supervisor_gone(self):
        self.claim()
        with patch.object(runner,'spawn',return_value=123) as spawn:
            result = runner.reconcile(self.paths.root,driver=object())
        spawn.assert_called_once();self.assertEqual(result['infra_failed'],[])
        self.assertIsNone(self.ledger.get('r-original')['outcome'])

    def test_a_locked_ledger_does_not_end_the_relay(self):
        self.claim()
        raw = self.blob();polls = [];refused = []
        update = Ledger.update
        def locked_once(ledger, run_id, **fields):
            if fields.get('state') == 'running' and not refused:
                refused.append(1);raise sqlite3.OperationalError('database is locked')
            return update(ledger, run_id, **fields)
        class Fake:
            def call(inner, run_id, action='', **kwargs):
                if action == 'result':return raw
                if action in ('ack','log'):return b'{}'
                polls.append(1)
                return self.state(result_ready=len(polls) > 1,terminal=False)
        with patch.object(Ledger,'update',locked_once):
            result = overflow.supervise(self.paths.root,'r-original',broker=Fake(),sleep=lambda _:None)
        self.assertEqual(refused,[1]);self.assertEqual(result['outcome'],'passed')

    def locked_finish(self, broker):
        refused = [];finish = Ledger.finish
        def locked_once(ledger, *args, **fields):
            if not refused:
                refused.append(1);raise sqlite3.OperationalError('database is locked')
            return finish(ledger, *args, **fields)
        with patch.object(Ledger,'finish',locked_once):
            result = overflow.supervise(self.paths.root,'r-original',broker=broker,sleep=lambda _:None)
        self.assertEqual(refused,[1])
        self.assertEqual(self.ledger.get('r-original')['outcome'],result['outcome'])
        return result

    def test_a_lock_while_settling_is_retried_in_every_branch(self):
        import urllib.error
        class Collects:
            def call(inner, run_id, action='', **kwargs):
                return self.blob() if action == 'result' else self.state(result_ready=True,terminal=False)
        class Terminal:
            def call(inner, run_id, action='', **kwargs):
                return self.state(result_ready=False,terminal=True)
        class Conflict:
            def call(inner, run_id, action='', **kwargs):
                raise urllib.error.HTTPError('https://test',412,'conflict',{},None)
        for broker,outcome in ((Collects,'passed'),(Terminal,'infra_failed'),(Conflict,'infra_failed')):
            with self.subTest(broker.__name__):
                self.setUp();self.claim()
                self.assertEqual(self.locked_finish(broker())['outcome'],outcome)

    def test_a_format_from_a_newer_engine_is_left_alone(self):
        self.claim()
        (self.attempt / overflow.PACKET_FORMAT).write_bytes(b'3\n')
        later = self.ledger.get('r-original')['admitted_at'] + 61
        with patch.object(runner,'spawn') as spawn:
            self.assertEqual(overflow.restart_dead_relays(self.paths.root,now=later),[])
        spawn.assert_not_called()

    def test_another_ledger_error_still_ends_the_relay(self):
        self.claim()
        class Fake:
            def call(inner, run_id, action='', **kwargs):
                raise sqlite3.OperationalError('no such column: x')
        with self.assertRaises(sqlite3.OperationalError):
            overflow.supervise(self.paths.root,'r-original',broker=Fake(),sleep=lambda _:None)

    def test_a_live_boat_run_without_a_relay_gets_one(self):
        self.claim()
        claimed = self.ledger.get('r-original')['admitted_at']
        with patch.object(runner,'spawn',return_value=123) as spawn:
            self.assertEqual(overflow.restart_dead_relays(self.paths.root,now=claimed + 59),[])
            with (self.attempt / 'overflow-relay.lock').open('a') as held:
                fcntl.flock(held,fcntl.LOCK_EX)
                self.assertEqual(overflow.restart_dead_relays(self.paths.root,now=claimed + 61),[])
            spawn.assert_not_called()
            self.assertEqual(overflow.restart_dead_relays(self.paths.root,now=claimed + 61),
                             ['r-original'])
        self.assertEqual(self.ledger.get('r-original')['supervisor_pid'],123)
        self.assertEqual(self.ledger.get('r-original')['state'],'admitted')

    def test_own_and_finished_runs_get_no_relay(self):
        with patch.object(runner,'spawn') as spawn:
            self.assertEqual(overflow.restart_dead_relays(self.paths.root),[])
            self.claim()
            self.ledger.finish('r-original',outcome='passed',exit_code=0,overflow=True)
            self.assertEqual(overflow.restart_dead_relays(self.paths.root),[])
        spawn.assert_not_called()

    def test_relay_retries_ack_without_recollecting_or_reexecuting(self):
        self.claim()
        raw = self.blob();calls = []
        class Fake:
            def call(inner, run_id, action='', **kwargs):
                calls.append(action)
                if action == 'ack' and calls.count('ack') == 1:raise OSError('lost ack')
                if action == 'result':return raw
                if action == 'ack':return b'{}'
                return self.state(result_ready=True,terminal=False)
        result = overflow.supervise(self.paths.root,'r-original',broker=Fake(),sleep=lambda _:None)
        self.assertEqual(result['outcome'],'passed')
        self.assertEqual(calls.count('result'),1);self.assertEqual(calls.count('ack'),2)
        self.assertFalse((self.attempt / 'overflow-ack.pending').exists())

    def test_cancel_api_does_not_withdraw_boat_as_unexecuted(self):
        self.claim()
        with patch.object(service,'emit',side_effect=lambda x:x):
            result = service.cmd_cancel(type('Args',(),{'root':self.paths.root,
                'run':'r-original','client':'owner','queued_only':False})())
        self.assertTrue(result['requested']);self.assertNotIn('withdrawn',result)

    def test_contradictory_exit_outcomes_are_rejected(self):
        self.claim()
        for outcome,observed,cli in [('command_failed',0,0),('passed',7,7),('passed',True,True)]:
            result = self.result();result.update(outcome=outcome,observed_exit=observed,cli_exit=cli)
            with self.assertRaises(ValueError):
                overflow.receive(self.paths,self.ledger,'r-original',self.blob(result),self.policy)
        self.assertNotEqual(self.ledger.get('r-original')['state'],'finished')

    def test_permanent_staging_failure_fences_broker_before_finishing(self):
        import urllib.error
        from pandora.errors import SnapshotError
        self.claim();calls = []
        class Fake:
            canceled = False
            def call(inner, run_id, action='', **kwargs):
                calls.append(action)
                if action == 'cancel':inner.canceled = True;return b'{}'
                if action == 'ack':return b'{}'
                if inner.canceled:return self.state(terminal=True,result_ready=False)
                raise urllib.error.HTTPError('https://test',404,'unknown',{},None)
        with patch.object(overflow,'input_archive',side_effect=SnapshotError('source changed')):
            result = overflow.supervise(self.paths.root,'r-original',broker=Fake(),sleep=lambda _:None)
        self.assertEqual(result['outcome'],'infra_failed')
        self.assertIn('cancel',calls);self.assertIn('ack',calls)
        self.assertEqual(self.ledger.get('r-original')['destination'],'boat')

    def test_dispatch_timeout_preserves_terminal_broker_evidence(self):
        self.claim()
        self.ledger.update('r-original', queue_deadline=0.1)
        calls = []

        class Fake:
            canceled = False

            def call(inner, run_id, action='', **kwargs):
                calls.append(action)
                if action == 'cancel':
                    inner.canceled = True
                    return b'{}'
                if action == 'ack':
                    return b'{}'
                if action:
                    self.fail('unexpected broker action: ' + action)
                return self.state(phase='canceled' if inner.canceled else 'waiting',
                                  terminal=inner.canceled, result_ready=False,
                                  dispatched=False)

        result = overflow.supervise(self.paths.root, 'r-original', broker=Fake(),
                                    sleep=lambda _: None)
        self.assertEqual(result['outcome'], 'infra_failed')
        self.assertEqual(result['cli_exit'], 70)
        self.assertEqual(result['evidence']['cause'], 'overflow-dispatch-timeout')
        self.assertIs(result['evidence']['broker']['dispatched'], False)
        self.assertEqual(calls, ['', 'cancel', '', 'ack'])

    def test_only_a_failed_startup_check_proves_the_command_never_ran(self):
        failed = {'ok': False, 'failures': 1, 'checks': [{'check': 'oom', 'ok': False}]}
        for diagnostic, cause in ((failed, 'overflow-canary-failed'),
                                  (dict(failed, ok=True), 'overflow-no-result'),
                                  ({'reason': 'result-upload-failed'}, 'overflow-no-result'),
                                  ({'ok': False}, 'overflow-no-result'),
                                  (['ok'], 'overflow-no-result'),
                                  (None, 'overflow-no-result')):
            with self.subTest(diagnostic=diagnostic):
                self.assertEqual(overflow.no_result_cause({'diagnostic': diagnostic}), cause)
        self.claim()

        class Fake:
            def call(inner, run_id, action='', **kwargs):
                return b'{}' if action else self.state(phase='finished', terminal=True,
                                                       result_ready=False, diagnostic=failed)

        result = overflow.supervise(self.paths.root, 'r-original', broker=Fake(),
                                    sleep=lambda _: None)
        self.assertEqual(result['outcome'], 'infra_failed')
        self.assertEqual(result['evidence']['cause'], 'overflow-canary-failed')

        # The retry carries the whole request, so it can overflow in its turn.
        with patch.object(runner, 'spawn', return_value=1), redirect_stdout(io.StringIO()) as out:
            service.main(['--root', str(self.paths.root), 'resubmit', '--run', 'r-original',
                          '--request-id', 'request-original:retry', '--client', 'owner'])
        retry = json.loads(out.getvalue())['run_id']
        self.ledger.update(retry, state='queued', queued_at=100, queue_deadline=600)
        self.assertTrue(overflow.claim_if_eligible(self.paths, self.ledger,
                                                   self.ledger.get(retry), now=120))
        packet = overflow.packet_of(self.paths, self.ledger.get(retry))
        self.assertEqual((packet['run_id'], packet['manifest']), (retry, self.manifest))
        self.assertTrue(overflow.input_archive(self.paths, self.ledger.get(retry)))

    def test_dispatch_wait_runs_from_the_claim_not_the_queue_bound(self):
        # Claimed 10 s before the OVH queue bound (600) ends. The broker needs
        # 200 s to dispatch: the attempt waits for it instead of ending at 600.
        self.assertTrue(overflow.claim_if_eligible(
            self.paths, self.ledger, self.ledger.get('r-original'), now=590))
        self.assertEqual(overflow.dispatch_deadline(
            self.ledger.get('r-original'), self.policy), 890)
        clock = [590.0]
        raw = self.blob()
        calls = []

        class Fake:
            def call(inner, run_id, action='', **kwargs):
                calls.append(action)
                if action == 'result':
                    return raw
                if action == 'ack':
                    return b'{}'
                if action == 'log':
                    return b''
                if action:
                    self.fail('unexpected broker action: ' + action)
                if clock[0] < 790:
                    return self.state(phase='waiting', terminal=False,
                                      result_ready=False, dispatched=False)
                return self.state(phase='finished', terminal=True, result_ready=True,
                                  dispatched=True)

        def sleep(seconds):
            clock[0] += 50

        with patch.object(overflow.time, 'time', lambda: clock[0]):
            result = overflow.supervise(self.paths.root, 'r-original', broker=Fake(),
                                        sleep=sleep)
        self.assertEqual(result['outcome'], 'passed')
        self.assertNotIn('cancel', calls)
        self.assertGreater(clock[0], 600)

    def test_dispatch_wait_is_pinned_with_the_claim_and_expires(self):
        (self.paths.root / 'overflow.toml').write_text(
            (self.paths.root / 'overflow.toml').read_text() + 'dispatch_seconds = 40\n')
        self.claim()
        (self.paths.root / 'overflow.toml').write_text(
            (self.paths.root / 'overflow.toml').read_text().replace('= 40', '= 900'))
        policy = json.loads((self.attempt / 'overflow-policy.json').read_text())
        self.assertEqual(overflow.dispatch_deadline(self.ledger.get('r-original'), policy), 160)
        clock = [150.0]

        class Fake:
            canceled = False

            def call(inner, run_id, action='', **kwargs):
                if action == 'cancel':
                    inner.canceled = True
                return (b'{}' if action else self.state(
                    phase='canceled' if inner.canceled else 'waiting',
                    terminal=inner.canceled, result_ready=False, dispatched=False))

        def sleep(seconds):
            clock[0] += 5

        with patch.object(overflow.time, 'time', lambda: clock[0]):
            result = overflow.supervise(self.paths.root, 'r-original', broker=Fake(),
                                        sleep=sleep)
        self.assertEqual(result['evidence']['cause'], 'overflow-dispatch-timeout')
        self.assertEqual(clock[0], 160)

    def test_invalid_dispatch_wait_is_refused(self):
        base = (self.paths.root / 'overflow.toml').read_text()
        for value in ('0', '1801', '"300"', 'true', '2.5'):
            with self.subTest(value=value):
                (self.paths.root / 'overflow.toml').write_text(
                    base + 'dispatch_seconds = %s\n' % value)
                with self.assertRaises(ValueError):
                    overflow.config(self.paths)

    def test_malformed_result_fences_before_terminal_settlement(self):
        self.claim();calls = []
        raw = packed({'result.json':b'[]'})
        class Fake:
            canceled = False
            def call(inner, run_id, action='', **kwargs):
                calls.append(action)
                if action == 'cancel':inner.canceled = True;return b'{}'
                if action == 'ack':
                    self.assertTrue(inner.canceled)
                    self.assertEqual(self.ledger.get(run_id)['state'],'finished')
                    return b'{}'
                if action == 'result':return raw
                return self.state(terminal=inner.canceled,result_ready=True)
        result = overflow.supervise(self.paths.root,'r-original',broker=Fake(),sleep=lambda _:None)
        self.assertEqual(result['outcome'],'infra_failed')
        self.assertEqual(result['evidence']['cause'], 'overflow-result-rejected')
        self.assertLess(calls.index('cancel'),calls.index('ack'))
        self.assertEqual(calls.count('result'),1)
        self.assertEqual(json.loads((self.attempt / 'overflow-failure.json').read_text()),
                         {'cause':'overflow-result-rejected'})

    def test_malformed_receipt_and_verdict_are_rejected(self):
        self.claim()
        for field in ('receipt','verdict'):
            for value in ([],True,'invalid'):
                with self.subTest(field=field,value=value):
                    result = self.result();result[field] = value
                    with self.assertRaises(ValueError):
                        overflow.receive(self.paths,self.ledger,'r-original',self.blob(result),self.policy)

    def test_malformed_result_scalars_are_rejected_before_publication(self):
        self.claim()
        for field in ('observed_exit','peak_mib','finished'):
            values = ([],{},True,'invalid',float('inf'),float('nan'),10**100,-10**100)
            for value in values:
                with self.subTest(field=field,value=value):
                    result = self.result();result.update(outcome='infra_failed',cli_exit=70)
                    result[field] = value
                    with self.assertRaises(ValueError):
                        overflow.receive(self.paths,self.ledger,'r-original',self.blob(result),self.policy)
                    self.assertFalse(self.paths.result('r-original').exists())
                    self.assertNotEqual(self.ledger.get('r-original')['state'],'finished')

    def test_missing_finished_result_is_recollected_before_ack(self):
        self.claim();raw = self.blob()
        overflow.receive(self.paths,self.ledger,'r-original',raw,self.policy)
        self.paths.result('r-original').unlink()
        calls = []
        class Fake:
            def call(inner, run_id, action='', **kwargs):
                calls.append(action)
                if action == 'ack':
                    self.assertTrue(self.paths.result('r-original').is_file())
                    return b'{}'
                if action == 'result':return raw
                return self.state(terminal=True,result_ready=True)
        result = overflow.supervise(self.paths.root,'r-original',broker=Fake(),sleep=lambda _:None)
        self.assertEqual(result['outcome'],'passed')
        self.assertLess(calls.index('result'),calls.index('ack'))

    def test_detached_waiter_preserves_owner_attribution(self):
        with patch.object(runner.subprocess,'Popen') as spawn:
            spawn.return_value.pid = 123
            runner.spawn_waiter(self.paths.root,'r-original',python='python3')
        argv = spawn.call_args.args[0]
        self.assertEqual(argv[-2:],['--client','owner'])

    def test_foreign_identity_is_failed_without_cancellation_or_ack(self):
        self.claim();calls = []
        class Fake:
            def call(inner, run_id, action='', **kwargs):
                calls.append(action)
                return b'{"identity":"foreign-packet","phase":"submitted"}'
        result = overflow.supervise(self.paths.root,'r-original',broker=Fake(),sleep=lambda _:None)
        self.assertEqual(result['outcome'],'infra_failed')
        self.assertEqual(result['evidence']['cause'],'overflow-identity-conflict')
        self.assertNotIn('cancel',calls);self.assertNotIn('ack',calls)

    def test_stale_bundle_cannot_settle_an_owned_boat_attempt(self):
        import sqlite3
        self.claim()
        # Simulate the SQL a version-6 Ledger.finish would issue, even if it
        # opened this database before another process installed the fence.
        old = sqlite3.connect(self.paths.ledger)
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError,'overflow relay'):
                old.execute("UPDATE attempts SET state='finished',outcome='infra_failed' WHERE run_id='r-original'")
            old.rollback()
        finally:old.close()
        self.assertEqual(self.ledger.get('r-original')['state'],'admitted')
        overflow.receive(self.paths,self.ledger,'r-original',self.blob(),self.policy)
        self.assertEqual(self.ledger.get('r-original')['outcome'],'passed')

    def test_retention_keeps_unacknowledged_custody_and_ignores_removed_history(self):
        self.claim();overflow.receive(self.paths,self.ledger,'r-original',self.blob(),self.policy)
        with patch.object(runner,'gc_sources',return_value=[]):
            runner.retain(self.paths.root,keep_seconds=0)
        self.assertTrue(self.paths.result('r-original').exists())
        (self.attempt / 'overflow-ack.pending').unlink()
        with patch.object(runner,'gc_sources',return_value=[]):
            runner.retain(self.paths.root,keep_seconds=0)
        with patch.object(runner,'spawn') as spawn:
            runner.reconcile(self.paths.root,driver=object())
        spawn.assert_not_called()

    def test_ovh_capacity_freed_before_dispatch_prevents_paid_overflow(self):
        from pandora.engine import waitlist
        with patch.object(waitlist,'below_floor',return_value=None), \
             patch.object(runner,'budget_of',return_value=8192), \
             patch.object(runner,'spawn',return_value=123):
            self.assertEqual(waitlist.wait(self.paths.root,'r-original',clock=lambda:120),'admitted')
        self.assertIsNone(self.ledger.get('r-original')['destination'])

    def test_cold_floor_is_chosen_on_primary_and_never_shrinks_existing_ceiling(self):
        with (self.paths.root / 'overflow.toml').open('a') as f:
            f.write('\n[cold_sizes]\n"demo:suite"="large"\n')
        self.assertTrue(self.claim())
        row = self.ledger.get('r-original')
        self.assertEqual(row['size_declared'],'medium')
        self.assertEqual(row['size_class'],'large')
        self.assertEqual(row['reservation_mib'],8192)
        self.assertEqual(row['ceiling_mib'],8192)
        packet = overflow.packet_of(self.paths,row)
        self.assertEqual(packet['limits']['ceiling_mib'],8192)
        self.assertEqual(packet['request']['plan']['size'],'medium')

    def test_cold_floor_cannot_lower_an_ovh_learned_class(self):
        with (self.paths.root / 'overflow.toml').open('a') as f:
            f.write('\n[cold_sizes]\n"demo:suite"="large"\n')
        with closing(admission.Store(str(self.paths.peaks))) as store:
            store.set_class('demo','suite','xlarge',declared='medium')
        self.assertTrue(self.claim())
        self.assertEqual(self.ledger.get('r-original')['ceiling_mib'],12288)
