import asyncio
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from features.users import device_groups
from foundation.web.error_model import ApiError
from tests.support.cluster_doubles import service_double


class DeviceGroupPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.previous_data_root = device_groups.runtime.data_root
        self.runtime_dir = tempfile.TemporaryDirectory()
        device_groups.runtime.get_runtime().data_root = Path(self.runtime_dir.name)

    def tearDown(self):
        device_groups.runtime.get_runtime().data_root = self.previous_data_root
        self.runtime_dir.cleanup()

    def test_user_groups_use_injected_data_root(self):
        groups = [
            {
                'id': 'lab',
                'name': 'Lab',
                'color': '#000000',
                'device_ids': ['SERIAL1'],
                'followed': False,
            }
        ]

        self.assertTrue(device_groups.save_device_groups('alice', groups))

        self.assertEqual(device_groups.load_device_groups('alice'), groups)
        self.assertTrue(
            (Path(self.runtime_dir.name) / 'user_prefs/alice/device_groups.json').is_file()
        )

    def test_unsafe_owner_names_cannot_escape_or_collide(self):
        first = device_groups._device_groups_path('../alice')
        second = device_groups._device_groups_path('..\\alice')
        root = (Path(self.runtime_dir.name) / 'user_prefs').resolve()

        self.assertIn(root, first.resolve().parents)
        self.assertIn(root, second.resolve().parents)
        self.assertNotEqual(first, second)

    def test_assign_devices_preserves_request_and_existing_order(self):
        groups = [
            {'id': 'lab', 'device_ids': ['B', 'A']},
            {'id': 'other', 'device_ids': ['C', 'D']},
        ]

        self.assertIsNone(
            device_groups._assign_devices(
                groups,
                {'id': 'lab', 'mode': 'add', 'device_ids': ['C', 'A', 'E']},
            )
        )
        self.assertEqual(groups[0]['device_ids'], ['B', 'A', 'C', 'E'])
        self.assertEqual(groups[1]['device_ids'], ['D'])

        self.assertIsNone(
            device_groups._assign_devices(
                groups,
                {'id': 'lab', 'mode': 'remove', 'device_ids': ['A', 'C']},
            )
        )
        self.assertEqual(groups[0]['device_ids'], ['B', 'E'])

    def test_invalid_persisted_shape_is_treated_as_empty(self):
        path = device_groups._device_groups_path('alice')
        path.write_text('{"groups": {"not": "a list"}}', encoding='utf-8')

        self.assertEqual(device_groups.load_device_groups('alice'), [])

    def test_invalid_group_shape_uses_shared_api_error(self):
        with self.assertRaises(ApiError) as error:
            device_groups.normalize_device_groups({"not": "an array"})
        self.assertEqual(error.exception.code, "MALFORMED_REQUEST")
        self.assertEqual(error.exception.status_code, 400)

    def test_reorder_deduplicates_ids_and_rejects_invalid_shape(self):
        groups = [
            {"id": "a", "name": "A", "device_ids": []},
            {"id": "b", "name": "B", "device_ids": []},
        ]
        self.assertTrue(device_groups.save_device_groups("alice", groups))
        response = device_groups._mutate_device_groups("alice", {"ids": 5}, "reorder")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.body)["code"], "MALFORMED_REQUEST")
        self.assertEqual([g["id"] for g in device_groups.load_device_groups("alice")], ["a", "b"])
        device_groups._mutate_device_groups("alice", {"ids": ["b", "b", "a"]}, "reorder")
        self.assertEqual([g["id"] for g in device_groups.load_device_groups("alice")], ["b", "a"])

    def test_legacy_owner_groups_are_not_imported_implicitly(self):
        old_owner = 'account.1'
        digest = hashlib.sha256(old_owner.encode()).hexdigest()[:12]
        legacy_dir = Path(self.runtime_dir.name) / 'user_prefs' / f'account_1_{digest}'
        legacy_dir.mkdir(parents=True)
        legacy_path = legacy_dir / 'device_groups.json'
        legacy_path.write_text(
            json.dumps({'groups': [{'id': 'lab', 'name': 'Lab', 'device_ids': ['SERIAL1']}]}),
            encoding='utf-8',
        )

        account_path = device_groups._device_groups_path(old_owner)
        self.assertEqual(device_groups.load_device_groups(old_owner), [])
        self.assertFalse(account_path.exists())

        current_groups = [{'id': 'current', 'name': 'Current', 'color': '#000000',
                           'device_ids': ['SERIAL2'], 'followed': False}]
        self.assertTrue(device_groups.save_device_groups(old_owner, current_groups))
        self.assertEqual(device_groups.load_device_groups(old_owner), current_groups)
        self.assertEqual(json.loads(legacy_path.read_text())['groups'][0]['id'], 'lab')

    def test_concurrent_updates_do_not_lose_groups(self):
        barrier = threading.Barrier(2)

        def create(name):
            barrier.wait()
            device_groups._mutate_device_groups(
                'alice', {'name': name}, 'create'
            )

        threads = [threading.Thread(target=create, args=(name,)) for name in ('A', 'B')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(
            {group['name'] for group in device_groups.load_device_groups('alice')},
            {'A', 'B'},
        )

    def test_cluster_properties_use_namespaced_ids_and_worker_names(self):
        repository = SimpleNamespace(
            list_devices=lambda: [
                {
                    'id': 'worker-a:ABC',
                    'worker_id': 'worker-a',
                    'state': 'available',
                    'properties': {'product': 'rk', 'android_version': '14'},
                },
                {
                    'id': 'worker-a:OFF',
                    'worker_id': 'worker-a',
                    'state': 'offline',
                    'properties': {'model': 'Offline'},
                },
                {
                    'id': 'ats-worker-controller:LOCAL',
                    'worker_id': 'ats-worker-controller',
                    'state': 'available',
                    'properties': {'model': 'Local'},
                },
            ]
        )
        service = service_double(
            effective_enabled=True,
            config=SimpleNamespace(local_worker_id='ats-worker-controller'),
            repository=repository,
            list_workers=lambda: [{'id': 'worker-a', 'name': 'Lab A'}],
        )

        properties = device_groups.cluster_device_properties(service)

        self.assertEqual(set(properties), {'worker-a:ABC'})
        self.assertEqual(properties['worker-a:ABC']['model'], 'rk')
        self.assertEqual(properties['worker-a:ABC']['source_host'], 'Lab A')

    def test_automatic_group_labels_preserve_rule_identity_and_membership(self):
        cases = [
            ('android_version', '16', 'Android 16'),
            ('android_version', 'Android 17', 'Android 17'),
            ('soc', 'RK3588', 'RK3588'),
            ('worker', 'ats-worker-244', 'ats-worker-244'),
            ('model', 'SSI 16 on ARM64', 'SSI 16 on ARM64'),
            ('android_version', '未知', '未知'),
        ]
        for dimension, value, expected in cases:
            with self.subTest(dimension=dimension, value=value):
                new = device_groups.build_automatic_device_group(dimension, value, ['SERIAL1'])
                self.assertEqual(new['name'], expected)
                legacy = {'id': new['id'], 'name': f'{dimension}: {value}',
                          'color': '#123456', 'device_ids': ['SERIAL1'], 'followed': True}
                normalized, = device_groups.normalize_device_groups([legacy])
                self.assertEqual(normalized, {
                    **legacy, 'name': expected, 'auto_dimension': dimension, 'auto_value': value,
                })
                self.assertEqual(device_groups.normalize_device_groups([normalized]), [normalized])
        manual = {'id': 'g_abc', 'name': 'android_version: 16', 'device_ids': ['SERIAL2']}
        self.assertEqual(device_groups.normalize_device_groups([manual])[0]['name'], manual['name'])
        old_renamed = {'id': 'auto_model_rk', 'name': 'Lab custom', 'device_ids': ['SERIAL3']}
        self.assertNotIn('auto_dimension', device_groups.normalize_device_groups([old_renamed])[0])

    def test_friendly_legacy_groups_keep_auto_assignment_after_reload_and_rename(self):
        original = {'id': 'auto_android_version_16', 'name': 'android_version: 16',
                    'color': '#123456', 'device_ids': ['OLD'], 'followed': True}
        self.assertTrue(device_groups.save_device_groups('alice', [original]))
        loaded, = device_groups.load_device_groups('alice')
        self.assertEqual(loaded['name'], 'Android 16')
        self.assertEqual(loaded['id'], original['id'])
        self.assertEqual(loaded['device_ids'], ['OLD'])
        self.assertTrue(loaded['followed'])
        device_groups._mutate_device_groups('alice', {'id': original['id'], 'name': 'Lab 16'}, 'update')
        updated = device_groups.auto_assign_new_devices('alice', {
            'NEW': {'android_version': '16'},
            'OTHER': {'android_version': '17'},
        })
        by_id = {group['id']: group for group in updated}
        self.assertEqual(by_id[original['id']]['name'], 'Lab 16')
        self.assertEqual(by_id[original['id']]['device_ids'], ['OLD', 'NEW'])
        self.assertEqual(by_id['auto_android_version_17']['name'], 'Android 17')
        self.assertEqual(by_id['auto_android_version_17']['device_ids'], ['OTHER'])
        self.assertEqual(device_groups.load_device_groups('alice'), updated)

    def test_remote_devices_are_continuously_added_to_automatic_groups(self):
        groups = [{
            'id': 'auto_model_rk',
            'name': 'model: rk',
            'color': '#000000',
            'device_ids': [],
            'followed': False,
        }]
        self.assertTrue(device_groups.save_device_groups('alice', groups))

        updated = device_groups.auto_assign_new_devices(
            'alice', {'worker-a:ABC': {'model': 'rk'}}
        )

        self.assertEqual(updated[0]['device_ids'], ['worker-a:ABC'])

    def test_new_worker_gets_group_after_host_auto_grouping_is_enabled(self):
        groups = [{
            'id': 'auto_worker_lab-a',
            'name': 'worker: Lab A',
            'color': '#000000',
            'device_ids': ['worker-a:ABC'],
            'followed': False,
        }]
        self.assertTrue(device_groups.save_device_groups('alice', groups))

        updated = device_groups.auto_assign_new_devices(
            'alice', {'worker-b:XYZ': {'source_host': 'Lab B'}}
        )

        lab_b = next(group for group in updated if group['name'] == 'Lab B')
        self.assertEqual(lab_b['device_ids'], ['worker-b:XYZ'])

    def test_auto_assign_concurrent_with_manual_create_keeps_both(self):
        groups = [{
            'id': 'auto_model_rk',
            'name': 'model: rk',
            'color': '#000000',
            'device_ids': [],
            'followed': False,
        }]
        self.assertTrue(device_groups.save_device_groups('alice', groups))
        barrier = threading.Barrier(2)

        def auto_assign():
            barrier.wait()
            device_groups.auto_assign_new_devices(
                'alice',
                {f'worker-a:DEV{index}': {'model': 'rk'} for index in range(20)},
            )

        def manual_create():
            barrier.wait()
            device_groups._mutate_device_groups('alice', {'name': 'Manual'}, 'create')

        threads = [
            threading.Thread(target=auto_assign),
            threading.Thread(target=manual_create),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        groups = device_groups.load_device_groups('alice')
        auto_group = next(g for g in groups if g['id'] == 'auto_model_rk')
        self.assertEqual(len(auto_group['device_ids']), 20)
        self.assertIn('Manual', {g['name'] for g in groups})

    def test_auto_assign_waits_while_mutation_lock_is_held(self):
        groups = [{
            'id': 'auto_model_rk',
            'name': 'model: rk',
            'color': '#000000',
            'device_ids': [],
            'followed': False,
        }]
        self.assertTrue(device_groups.save_device_groups('alice', groups))

        # The whole read-modify-write must sit inside _storage_lock: while
        # another mutation holds it, auto-assign cannot proceed and overwrite.
        with device_groups._storage_lock:
            thread = threading.Thread(
                target=lambda: device_groups.auto_assign_new_devices(
                    'alice', {'worker-a:ABC': {'model': 'rk'}}
                )
            )
            thread.start()
            self.assertTrue(thread.is_alive())
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

        groups = device_groups.load_device_groups('alice')
        self.assertEqual(groups[0]['device_ids'], ['worker-a:ABC'])


class MutateErrorEnvelopeContractTests(unittest.TestCase):
    """Pin every mutation error exit to the shared ApiError envelope and status."""

    def setUp(self):
        self.previous_data_root = device_groups.runtime.data_root
        self.runtime_dir = tempfile.TemporaryDirectory()
        device_groups.runtime.get_runtime().data_root = Path(self.runtime_dir.name)

    def tearDown(self):
        device_groups.runtime.get_runtime().data_root = self.previous_data_root
        self.runtime_dir.cleanup()

    def assert_error_envelope(self, response, status_code, code):
        self.assertEqual(response.status_code, status_code)
        payload = json.loads(response.body)
        self.assertFalse(payload['success'])
        self.assertEqual(payload['code'], code)
        self.assertTrue(payload['error'])
        return payload

    def test_error_exits_share_the_api_error_envelope(self):
        device_groups.save_device_groups('alice', [
            {'id': 'lab', 'name': 'Lab', 'device_ids': [], 'followed': False},
        ])
        cases = [
            ({'action': 'create', 'name': '   '}, 400, 'MALFORMED_REQUEST'),
            ({'action': 'update', 'id': 'missing', 'name': 'X'}, 404, 'NOT_FOUND'),
            ({'action': 'update', 'id': 'lab', 'name': '  '}, 400, 'MALFORMED_REQUEST'),
            (
                {'action': 'assign', 'id': 'missing', 'mode': 'remove', 'device_ids': []},
                404,
                'NOT_FOUND',
            ),
            (
                {'action': 'assign', 'id': 'lab', 'mode': 'merge', 'device_ids': []},
                400,
                'MALFORMED_REQUEST',
            ),
        ]
        for request, status_code, code in cases:
            with self.subTest(request=request):
                response = device_groups._mutate_device_groups(
                    'alice', request, request['action'],
                )
                self.assert_error_envelope(response, status_code, code)
        # Failed mutations leave the persisted layout untouched.
        self.assertEqual(
            [group['id'] for group in device_groups.load_device_groups('alice')],
            ['lab'],
        )

    def test_route_rejects_unknown_action_with_shared_envelope(self):
        # Identity resolution happens after action validation, so no Request
        # stub is needed for this rejection path.
        response = asyncio.run(
            device_groups.mutate_device_groups(object(), {'action': 'rename'})
        )
        self.assert_error_envelope(response, 400, 'MALFORMED_REQUEST')

    def test_save_failure_maps_to_dependency_unavailable(self):
        device_groups.save_device_groups('alice', [
            {'id': 'lab', 'name': 'Lab', 'device_ids': [], 'followed': False},
        ])
        with mock.patch.object(
            device_groups, 'atomic_write_json', side_effect=OSError('disk full'),
        ):
            response = device_groups._mutate_device_groups(
                'alice', {'action': 'create', 'name': 'New'}, 'create',
            )
        self.assert_error_envelope(response, 503, 'DEPENDENCY_UNAVAILABLE')
        self.assertEqual(
            [group['id'] for group in device_groups.load_device_groups('alice')],
            ['lab'],
        )


if __name__ == '__main__':
    unittest.main()
