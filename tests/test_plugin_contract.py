import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from plugin_contract import read_release, runtime_ref, verify_runtime, verify_sidecar


class PluginContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.plugin = self.root / 'candidate.so'
        self.plugin.write_bytes(b'candidate plugin fixture')
        self.legacy = {
            'abi_id': 'abi-' + '0' * 64, 'lock_digest': 'sha256:' + '4' * 64,
            'packaging_revision': '5' * 40,
            'sdk': 'ghcr.io/killbus/rulego-plugin-sdk@sha256:' + '6' * 64,
            'runtime': 'ghcr.io/killbus/rulego-server@sha256:' + '7' * 64,
        }
        self.current = copy.deepcopy(self.legacy)
        self.current['runtime'] = {
            host: 'ghcr.io/killbus/rulego-server@sha256:' + value * 64
            for host, value in [('plugin', '1'), ('ai-plugin', '2'), ('all-plugin', '3')]
        }
        self.current['recipe_id'] = 'recipe-' + 'a' * 64
        self.manifest = json.dumps({
            'abi_id': self.current['abi_id'],
            'abi': {'rulego_server': {'release_version': 'v1.1.0'},
                    'go': {'targets': [{'platform': 'linux/amd64', 'goarch': 'amd64'}]}},
        }).encode()
        self.current['abi_manifest_digest'] = 'sha256:' + hashlib.sha256(self.manifest).hexdigest()

    def load(self, release):
        path = self.root / 'host.json'
        path.write_text(json.dumps(release))
        return read_release(path)

    def sidecar(self, current):
        field = 'abi_manifest_digest' if current else 'lock_digest'
        release = self.current if current else self.legacy
        return {
            'abi_id': release['abi_id'], field: release[field],
            'platform': 'linux/amd64',
            'plugin_sha256': hashlib.sha256(self.plugin.read_bytes()).hexdigest(),
        }

    def write_sidecar(self, sidecar):
        Path(str(self.plugin) + '.abi.json').write_text(json.dumps(sidecar))

    def test_legacy_remains_usable(self):
        release = self.load(self.legacy)
        self.assertEqual(runtime_ref(release), release['runtime'])
        self.write_sidecar(self.sidecar(False))
        verify_sidecar(self.plugin, release, 'linux/amd64')

    def test_current_selects_plugin_and_verifies_manifest_without_lock_sidecar(self):
        release = self.load(self.current)
        self.assertEqual(runtime_ref(release), release['runtime']['plugin'])
        self.assertNotEqual(runtime_ref(release), release['runtime']['all-plugin'])
        sidecar = self.sidecar(True)
        self.assertNotIn('lock_digest', sidecar)
        self.write_sidecar(sidecar)
        verify_sidecar(self.plugin, release, 'linux/amd64')

    def test_current_cannot_fall_back_to_legacy_sidecar(self):
        self.write_sidecar(self.sidecar(False))
        with self.assertRaisesRegex(ValueError, 'abi_manifest_digest'):
            verify_sidecar(self.plugin, self.current)

    def test_incomplete_or_mixed_host_records_are_rejected(self):
        for key in ('abi_manifest_digest', 'recipe_id', 'packaging_revision', 'lock_digest'):
            with self.subTest(key=key):
                release = copy.deepcopy(self.current)
                del release[key]
                with self.assertRaises(ValueError):
                    self.load(release)
        for host in ('plugin', 'ai-plugin', 'all-plugin'):
            with self.subTest(host=host):
                release = copy.deepcopy(self.current)
                release['runtime'][host] = 'ghcr.io/killbus/rulego-server:latest'
                with self.assertRaises(ValueError):
                    self.load(release)
        release = copy.deepcopy(self.current)
        release['runtime'] = self.legacy['runtime']
        with self.assertRaisesRegex(ValueError, 'select runtime by host'):
            self.load(release)

    def test_wrong_bytes_identity_and_architecture_are_rejected(self):
        for field, bad in [('plugin_sha256', '0' * 64), ('abi_id', 'abi-' + 'f' * 64),
                           ('abi_manifest_digest', self.current['lock_digest']),
                           ('platform', 'linux/arm64')]:
            with self.subTest(field=field):
                sidecar = self.sidecar(True)
                sidecar[field] = bad
                self.write_sidecar(sidecar)
                with self.assertRaises(ValueError):
                    verify_sidecar(self.plugin, self.current, 'linux/amd64')

    def inspection(self):
        return {'Os': 'linux', 'Architecture': 'amd64', 'Config': {'Labels': {
            'io.rulego.server.release': 'v1.1.0', 'io.rulego.image.variant': 'plugin-runtime',
            'io.rulego.host': 'plugin', 'io.rulego.host.tags': '',
            'io.rulego.abi.id': self.current['abi_id'],
            'io.rulego.abi.manifest.digest': self.current['abi_manifest_digest'],
            'io.rulego.recipe.id': self.current['recipe_id'],
            'io.rulego.abi.platform': 'linux/amd64',
        }}}

    def test_actual_runtime_manifest_and_host_are_required(self):
        verify_runtime(self.current, self.inspection(), 'linux/amd64', 'v1.1.0', self.manifest)
        for manifest in (None, self.manifest + b'\n'):
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                verify_runtime(self.current, self.inspection(), 'linux/amd64', 'v1.1.0', manifest)
        inspection = self.inspection()
        inspection['Config']['Labels']['io.rulego.host'] = 'all-plugin'
        with self.assertRaisesRegex(ValueError, 'io.rulego.host'):
            verify_runtime(self.current, inspection, 'linux/amd64', 'v1.1.0', self.manifest)


if __name__ == '__main__':
    unittest.main()
