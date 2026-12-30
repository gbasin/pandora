"""A routed job chooses its environment before the plan is frozen."""

import tomllib
import unittest

from pandora.config import classify, loader
from pandora.errors import ConfigError
from pandora.worker import enrolled

FILE = """
version = 1
[repo]
name = "sample"
entrypoints = ["pnpm"]
[worker]
base_image = "images:ubuntu/26.04"
source_id = "main"
node_version = "24.19.0"
service_images = ["db"]
install_command = "install-all"
prepare_command = "verify-deps"
[worker.env]
MODE = "test"
[[worker_profiles]]
jobs = ["typecheck", "lint"]
source_id = "sample-light"
install_command = "install-deps"
service_images = []
[[jobs]]
id = "typecheck"
forms = [{prefix = ["typecheck"]}]
run = {argv = ["pnpm", "typecheck"]}
[[jobs]]
id = "lint"
forms = [{prefix = ["lint"]}]
run = {argv = ["pnpm", "lint"]}
[[jobs]]
id = "browser"
forms = [{prefix = ["browser"]}]
run = {argv = ["pnpm", "browser"]}
"""


class Profiles(unittest.TestCase):
    def test_plan_receives_only_its_recipe(self):
        config = loader.validate(tomllib.loads(FILE))
        def recipe(job):
            return classify.classify(config, ['pnpm', job])['plan']['worker']
        self.assertEqual(recipe('typecheck'), dict(config['worker'], source_id='sample-light',
                                                   service_images=[], install_command='install-deps'))
        self.assertEqual(recipe('lint'), recipe('typecheck'))
        self.assertEqual(recipe('browser')['service_images'], ['db'])
        self.assertEqual(recipe('browser')['source_id'], 'main')
        self.assertEqual(recipe('browser')['prepare_command'], 'verify-deps')

    def test_gc_and_canary_see_each_profile_once(self):
        entries = [('sample', loader.validate(tomllib.loads(FILE)))]
        targets = enrolled.canary_targets(entries, engine_root='/e')
        self.assertEqual(len(targets), 2)
        self.assertEqual([t['repos'] for t in targets], [['sample'], ['sample']])
        self.assertEqual(set(enrolled.named_fingerprints(entries)),
                         {t['fingerprint'] for t in targets})
        self.assertEqual(enrolled.named_families(entries),
                         {('sample', 'main'), ('sample', 'sample-light')})

    def test_ambiguous_incomplete_or_unreachable_profile_is_refused(self):
        for change in [dict(jobs=[]), dict(jobs=['bad']), dict(jobs=['lint', 'lint']),
                       dict(source_id='main'), dict(service_images='db'),
                       dict(prepare_command='skip'), dict(install_command=1)]:
            with self.subTest(change=change), self.assertRaises(ConfigError):
                raw = tomllib.loads(FILE)
                raw['worker_profiles'][0].update(change)
                loader.validate(raw)
        raw = tomllib.loads(FILE)
        raw['worker_profiles'].append(dict(raw['worker_profiles'][0], source_id='other'))
        with self.assertRaisesRegex(ConfigError, 'multiple worker profiles'):
            loader.validate(raw)
        raw = tomllib.loads(FILE)
        raw['jobs'][0]['where'] = 'local'
        with self.assertRaisesRegex(ConfigError, 'existing remote job'):
            loader.validate(raw)
        raw = tomllib.loads(FILE)
        raw['jobs'][0]['args'] = 'optional'
        raw['jobs'][0]['run']['argv'].append('{args}')
        raw['worker']['canary'] = dict(journey='one', journey_job='typecheck')
        with self.assertRaisesRegex(ConfigError, 'default worker'):
            loader.validate(raw)

    def test_change_to_common_tool_version_invalidates_both_profiles(self):
        def fingerprints(version):
            config = loader.validate(tomllib.loads(FILE.replace('24.19.0', version)))
            return set(enrolled.named_fingerprints([('sample', config)]))
        self.assertTrue(fingerprints('24.19.0').isdisjoint(fingerprints('24.20.0')))

    def test_explicit_profile_needs_an_install_and_service_list(self):
        for key in ('jobs', 'install_command', 'service_images', 'source_id'):
            with self.subTest(key=key), self.assertRaises(ConfigError):
                raw = tomllib.loads(FILE)
                del raw['worker_profiles'][0][key]
                loader.validate(raw)
