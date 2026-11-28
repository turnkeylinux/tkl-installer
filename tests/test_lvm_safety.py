"""Read-only topology proof and UUID-scoped actions; never access disks."""
from __future__ import annotations
import copy
import json
import unittest
from unittest.mock import patch

from tkl_installer import lvm_safety
from tkl_installer.disks import DiskInfo


def node(name, ident, kind, children=None, mounts=None):
    result = {'name': name, 'maj:min': ident, 'type': kind, 'mountpoints': mounts or [None]}
    if children is not None:
        result['children'] = children
    return result


class TopologyTests(unittest.TestCase):
    def setUp(self):
        self.target = DiskInfo('/dev/vda', 'vda', 24000)
        self.tree = {'blockdevices': [node('/dev/vda', '8:0', 'disk', [node('/dev/vda1', '8:1', 'part')]),
                                     node('/dev/vdb', '8:16', 'disk', [node('/dev/vdb1', '8:17', 'part')])]}
        self.pvs = [{'pv_name': '/dev/vda1', 'pv_uuid': 'PV-1', 'vg_uuid': 'VG-1'}]
        self.vgs = [{'vg_name': 'old', 'vg_uuid': 'VG-1', 'pv_count': '1', 'vg_missing_pv_count': '0', 'lv_count': '1'}]
        # Debian 13 LVM reports inactive as an explicitly present empty
        # string. The active -> empty transition was observed in the live VM.
        self.lvs = [{'vg_uuid': 'VG-1', 'lv_uuid': 'LV-1', 'lv_path': '/dev/old/root', 'lv_active': '',
                     'lv_kernel_major': '-1', 'lv_kernel_minor': '-1'}]
        self.calls = []
        self.dm_output = '253:0:0'
        self.pv_errors = []

    def output(self, command, **kwargs):
        self.calls.append(command)
        if command[0] == 'lsblk':
            return json.dumps(self.tree)
        if command[0] == 'wipefs':
            return json.dumps({'signatures': []})
        if command[0] == 'dmsetup':
            return self.dm_output
        name, rows = {'pvs': ('pv', self.pvs), 'vgs': ('vg', self.vgs), 'lvs': ('lv', self.lvs)}[command[0]]
        return json.dumps({'report': [{name: rows}], 'log': self.pv_errors if command[0] == 'pvs' else []})

    def check(self, new_vg_name=None):
        with patch.object(lvm_safety, 'run_output', side_effect=self.output), \
             patch.object(lvm_safety.os.path, 'realpath', side_effect=lambda p: p):
            return lvm_safety.validate_target(self.target, new_vg_name=new_vg_name)

    def active_target(self):
        self.tree['blockdevices'][0]['children'][0]['children'] = [node('/dev/mapper/old-root', '253:0', 'lvm')]
        self.lvs[0].update(lv_active='active locally', lv_kernel_major='253', lv_kernel_minor='0')

    def test_complete_inactive_single_disk_group_has_target_uuid(self):
        result = self.check()
        self.assertTrue(result.has_metadata)
        self.assertEqual(result.target_vgs, ('VG-1',))
        self.assertEqual(result.active_vgs, ())
        self.assertFalse(any(command[0] in ('vgchange', 'swapoff', 'dmsetup', 'vgremove') for command in self.calls))

    def test_active_single_disk_unused_group_is_proven_then_only_uuid_selected(self):
        self.active_target()
        result = self.check()
        self.assertEqual(result.active_vgs, ('VG-1',))
        with patch.object(lvm_safety, 'run') as run, patch.object(lvm_safety, '_report', return_value=([
                {'vg_uuid': 'VG-1', 'lv_uuid': 'LV-1', 'lv_active': '', 'lv_kernel_major': '-1', 'lv_kernel_minor': '-1'}], [])):
            lvm_safety.prepare_target(result)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands, [
            ['vgchange', '--activate', 'n', '--select', 'vg_uuid=VG-1'],
            ['vgremove', '--yes', '--select', 'vg_uuid=VG-1']])
        self.assertFalse(any('swapoff' in cmd or 'dmsetup' in cmd for cmd in commands))

    def test_debian13_vm_active_to_empty_inactive_transition(self):
        # Fields copied from run-lvm-fields-probe-01 before/after vgchange.
        vg = 'GG1n2k-Culr-aCmE-ik0I-5pzY-D7h0-8e1mgK'
        self.active_target()
        self.pvs[0]['vg_uuid'] = vg
        self.vgs[0]['vg_uuid'] = vg
        self.lvs[0].update(vg_uuid=vg, lv_active='active', lv_kernel_major='253', lv_kernel_minor='0')
        result = self.check()
        post = {'vg_uuid': vg, 'lv_uuid': 'LV-1', 'lv_active': '', 'lv_kernel_major': '-1', 'lv_kernel_minor': '-1'}
        with patch.object(lvm_safety, 'run') as run, patch.object(lvm_safety, '_report', return_value=([post], [])):
            lvm_safety.prepare_target(result)
        self.assertEqual(run.call_args_list[-1].args[0],
                         ['vgremove', '--yes', '--select', f'vg_uuid={vg}'])

    def test_active_volume_with_open_consumer_is_rejected(self):
        self.active_target()
        self.dm_output = '253:0:1'
        with self.assertRaisesRegex(ValueError, 'open or in use'):
            self.check()

    def test_active_volume_with_unknown_open_count_is_rejected(self):
        self.active_target()
        self.dm_output = 'unknown'
        with self.assertRaisesRegex(ValueError, 'Could not determine'):
            self.check()

    def test_failed_deactivation_stops_before_removal(self):
        result = lvm_safety.TargetInspection(True, ('VG-1',), ('VG-1',), (('VG-1', ('LV-1',)),))
        with patch.object(lvm_safety, 'run', side_effect=RuntimeError('deactivation failed')) as run, \
             self.assertRaisesRegex(RuntimeError, 'deactivation failed'):
            lvm_safety.prepare_target(result)
        self.assertEqual(run.call_count, 1)

    def test_empty_post_deactivation_report_never_removes_nonempty_vg(self):
        self.active_target()
        result = self.check()
        with patch.object(lvm_safety, 'run') as run, \
             patch.object(lvm_safety, '_report', return_value=([], [])), \
             self.assertRaisesRegex(ValueError, 'logical-volume.*changed'):
            lvm_safety.prepare_target(result)
        self.assertEqual([call.args[0][0] for call in run.call_args_list], ['vgchange'])

    def test_post_deactivation_identity_changes_never_remove_vg(self):
        self.active_target()
        result = self.check()
        good = {'vg_uuid': 'VG-1', 'lv_uuid': 'LV-1', 'lv_active': '',
                'lv_kernel_major': '-1', 'lv_kernel_minor': '-1'}
        for rows in ([dict(good, lv_uuid='LV-2')], [good, dict(good, lv_uuid='LV-2')],
                     [good, good], [{key: value for key, value in good.items() if key != 'lv_uuid'}]):
            with self.subTest(rows=rows), patch.object(lvm_safety, 'run') as run, \
                 patch.object(lvm_safety, '_report', return_value=(rows, [])), \
                 self.assertRaisesRegex(ValueError, 'logical-volume.*changed'):
                lvm_safety.prepare_target(result)
            self.assertEqual([call.args[0][0] for call in run.call_args_list], ['vgchange'])

    def test_post_deactivation_wrong_vg_never_removes_target(self):
        self.active_target()
        result = self.check()
        row = {'vg_uuid': 'VG-2', 'lv_uuid': 'LV-1', 'lv_active': '',
               'lv_kernel_major': '-1', 'lv_kernel_minor': '-1'}
        with patch.object(lvm_safety, 'run') as run, \
             patch.object(lvm_safety, '_report', return_value=([row], [])), \
             self.assertRaisesRegex(ValueError, 'did not deactivate safely'):
            lvm_safety.prepare_target(result)
        self.assertEqual([call.args[0][0] for call in run.call_args_list], ['vgchange'])

    def test_proven_zero_lv_vg_allows_empty_post_deactivation_report(self):
        self.vgs[0]['lv_count'] = '0'
        self.lvs = []
        result = self.check()
        self.assertEqual(result.expected_lvs, (('VG-1', ()),))
        with patch.object(lvm_safety, 'run') as run, \
             patch.object(lvm_safety, '_report', return_value=([], [])):
            lvm_safety.prepare_target(result)
        self.assertEqual([call.args[0][0] for call in run.call_args_list], ['vgremove'])

    def test_absent_lv_snapshot_and_report_failure_stop_before_removal(self):
        absent = lvm_safety.TargetInspection(True, ('VG-1',), ('VG-1',))
        with patch.object(lvm_safety, 'run') as run, self.assertRaisesRegex(ValueError, 'snapshot is missing'):
            lvm_safety.prepare_target(absent)
        run.assert_not_called()
        self.active_target()
        result = self.check()
        with patch.object(lvm_safety, 'run') as run, \
             patch.object(lvm_safety, '_report', side_effect=ValueError('bad report')), \
             self.assertRaisesRegex(ValueError, 'bad report'):
            lvm_safety.prepare_target(result)
        self.assertEqual([call.args[0][0] for call in run.call_args_list], ['vgchange'])

    def test_missing_or_duplicate_initial_lv_uuid_fails_closed(self):
        for rows in ([{key: value for key, value in self.lvs[0].items() if key != 'lv_uuid'}],
                     [self.lvs[0], self.lvs[0]]):
            with self.subTest(rows=rows):
                self.lvs = rows
                with self.assertRaisesRegex(ValueError, 'logical-volume identity'):
                    self.check()

    def test_unassigned_target_pv_requires_wipe(self):
        self.pvs[0]['vg_uuid'] = ''
        self.assertTrue(self.check().has_metadata)
        self.assertEqual([command[0] for command in self.calls], ['lsblk', 'wipefs', 'pvs'])

    def test_whole_disk_signature_counts_as_existing_data(self):
        self.pvs = []
        def output(command, **kwargs):
            if command[0] == 'wipefs':
                return json.dumps({'signatures': [{'type': 'ext4'}]})
            return self.output(command, **kwargs)
        with patch.object(lvm_safety, 'run_output', side_effect=output), \
             patch.object(lvm_safety.os.path, 'realpath', side_effect=lambda p: p):
            self.assertTrue(lvm_safety.validate_target(self.target).has_metadata)

    def test_unreadable_signature_state_fails_closed(self):
        def output(command, **kwargs):
            if command[0] == 'wipefs':
                return '{}'
            return self.output(command, **kwargs)
        with patch.object(lvm_safety, 'run_output', side_effect=output), \
             patch.object(lvm_safety.os.path, 'realpath', side_effect=lambda p: p), \
             self.assertRaisesRegex(ValueError, 'disk signatures'):
            lvm_safety.validate_target(self.target)

    def test_shared_vg_is_rejected(self):
        self.pvs.append({'pv_name': '/dev/vdb1', 'pv_uuid': 'PV-2', 'vg_uuid': 'VG-1'})
        with self.assertRaisesRegex(ValueError, 'spans another disk'):
            self.check()

    def test_missing_target_pv_is_rejected(self):
        self.pvs.append({'pv_name': '[unknown]', 'pv_uuid': 'PV-2', 'vg_uuid': 'VG-1'})
        with self.assertRaisesRegex(ValueError, 'missing or ambiguous'):
            self.check()

    def test_unrelated_degraded_vg_does_not_block_proven_target(self):
        self.pvs.extend([{'pv_name': '/dev/vdb1', 'pv_uuid': 'PV-2', 'vg_uuid': 'VG-2'},
                         {'pv_name': '[unknown]', 'pv_uuid': 'PV-3', 'vg_uuid': 'VG-2'}])
        self.pv_errors = [{'log_type': 'error', 'log_object_group_id': 'VG-2'}]
        self.assertTrue(self.check().has_metadata)

    def test_unrecognized_target_pv_signature_keeps_membership_ambiguous(self):
        self.pvs.extend([{'pv_name': '/dev/vdb1', 'pv_uuid': 'PV-2', 'vg_uuid': 'VG-2'},
                         {'pv_name': '[unknown]', 'pv_uuid': 'PV-3', 'vg_uuid': 'VG-2'}])
        def output(command, **kwargs):
            if command[0] == 'wipefs' and command[-1] == '/dev/vda':
                return json.dumps({'signatures': [{'type': 'LVM2_member'}]})
            return self.output(command, **kwargs)
        with patch.object(lvm_safety, 'run_output', side_effect=output), \
             patch.object(lvm_safety.os.path, 'realpath', side_effect=lambda p: p), \
             self.assertRaisesRegex(ValueError, 'Unrecognized target LVM signature'):
            lvm_safety.validate_target(self.target)

    def test_missing_pv_count_is_rejected(self):
        self.vgs[0].update(pv_count='2', vg_missing_pv_count='1')
        with self.assertRaisesRegex(ValueError, 'missing physical volumes'):
            self.check()

    def test_missing_logical_volume_details_fail_closed(self):
        self.lvs = []
        with self.assertRaisesRegex(ValueError, 'logical-volume details are incomplete'):
            self.check()

    def test_unknown_or_remote_lv_is_rejected(self):
        for state in ('active remotely', 'unknown', ' ', None, False, []):
            with self.subTest(state=state):
                self.lvs[0]['lv_active'] = state
                with self.assertRaisesRegex(ValueError, 'unknown or remote'):
                    self.check()

    def test_missing_lv_activity_is_not_treated_as_inactive(self):
        del self.lvs[0]['lv_active']
        with self.assertRaisesRegex(ValueError, 'unknown or remote'):
            self.check()

    def test_inactive_report_requires_unassigned_kernel_identity(self):
        for updates in ({'lv_kernel_major': '253', 'lv_kernel_minor': '0'},
                        {'lv_kernel_major': None}, {'lv_kernel_minor': None},
                        {'lv_kernel_major': 'unknown'}):
            with self.subTest(updates=updates):
                self.lvs[0].update(lv_active='', lv_kernel_major='-1', lv_kernel_minor='-1')
                self.lvs[0].update(updates)
                with self.assertRaisesRegex(ValueError, 'unknown or inconsistent'):
                    self.check()

    def test_deactivation_requires_explicit_valid_inactive_field(self):
        result = lvm_safety.TargetInspection(True, ('VG-1',), ('VG-1',), (('VG-1', ('LV-1',)),))
        for row in ({'vg_uuid': 'VG-1'}, {'vg_uuid': 'VG-1', 'lv_active': None},
                    {'vg_uuid': 'VG-1', 'lv_active': 'unknown'},
                    {'vg_uuid': 'VG-1', 'lv_active': False},
                    {'vg_uuid': 'VG-1', 'lv_active': ''},
                    {'vg_uuid': 'VG-1', 'lv_active': '', 'lv_kernel_major': '253', 'lv_kernel_minor': '0'}):
            with self.subTest(row=row), patch.object(lvm_safety, 'run') as run, \
                 patch.object(lvm_safety, '_report', return_value=([row], [])), \
                 self.assertRaisesRegex(ValueError, 'did not deactivate safely'):
                lvm_safety.prepare_target(result)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][0], 'vgchange')

    def test_mounted_and_swap_descendants_are_rejected(self):
        for mount in ('/srv/data', '[SWAP]'):
            with self.subTest(mount=mount):
                self.tree['blockdevices'][0]['children'][0]['mountpoints'] = [mount]
                with self.assertRaisesRegex(ValueError, 'mounted or in use'):
                    self.check()

    def test_nested_mapper_shared_with_another_disk_is_rejected(self):
        duplicate = node('/dev/mapper/shared', '253:0', 'crypt')
        self.tree['blockdevices'][0]['children'][0]['children'] = [copy.deepcopy(duplicate)]
        self.tree['blockdevices'][1]['children'][0]['children'] = [duplicate]
        with self.assertRaisesRegex(ValueError, 'shared with another disk'):
            self.check()

    def test_active_non_lvm_mapper_and_stacked_consumers_are_rejected(self):
        self.tree['blockdevices'][0]['children'][0]['children'] = [node('/dev/mapper/crypt', '253:0', 'crypt')]
        with self.assertRaisesRegex(ValueError, 'non-LVM active mapping'):
            self.check()
        self.active_target()
        self.tree['blockdevices'][0]['children'][0]['children'][0]['children'] = [node('/dev/mapper/child','253:1','crypt')]
        with self.assertRaisesRegex(ValueError, 'stacked consumer'):
            self.check()

    def test_ambiguous_or_missing_pv_alias_fails_closed(self):
        self.pvs[0]['pv_name'] = '/dev/mapper/unrecognized'
        with self.assertRaisesRegex(ValueError, 'missing or ambiguous'):
            self.check()

    def test_ambiguous_device_identity_fails_closed(self):
        self.tree['blockdevices'][0]['children'][0]['maj:min'] = None
        with self.assertRaisesRegex(ValueError, 'Ambiguous block-device identity'):
            self.check()

    def test_conflicting_alias_and_duplicate_pv_fail_closed(self):
        self.tree['blockdevices'][1]['children'].append(node('/dev/vda1', '8:18', 'part'))
        with self.assertRaisesRegex(ValueError, 'Ambiguous block-device alias'):
            self.check()
        self.tree['blockdevices'][1]['children'].pop()
        self.pvs.append({'pv_name': '/dev/vdb1', 'pv_uuid': 'PV-1', 'vg_uuid': 'VG-2'})
        with self.assertRaisesRegex(ValueError, 'Ambiguous physical-volume identity'):
            self.check()

    def test_lvm_json_unattributed_error_fails_even_with_success_exit(self):
        self.pv_errors = [{'log_type': 'error'}]
        with self.assertRaisesRegex(ValueError, 'inspection error'):
            self.check()

    def test_new_vg_name_conflict_and_no_lvm_scheme(self):
        target_partition = self.tree['blockdevices'][0]['children'].pop()
        self.pvs = [{'pv_name': '/dev/vdb1', 'pv_uuid': 'PV-2', 'vg_uuid': 'VG-2'}]
        self.vgs = [{'vg_name': 'turnkey', 'vg_uuid': 'VG-2', 'pv_count': '1',
                     'vg_missing_pv_count': '0', 'lv_count': '1'}]
        with self.assertRaisesRegex(ValueError, 'already exists outside'):
            self.check(new_vg_name='turnkey')
        self.assertFalse(self.check().has_metadata)
        self.tree['blockdevices'][0]['children'].append(target_partition)
        self.vgs[0]['vg_uuid'] = 'VG-1'
        self.pvs = [{'pv_name': '/dev/vda1', 'pv_uuid': 'PV-1', 'vg_uuid': 'VG-1'}]
        self.assertEqual(self.check(new_vg_name='turnkey').target_vgs, ('VG-1',))

if __name__ == '__main__':
    unittest.main()
