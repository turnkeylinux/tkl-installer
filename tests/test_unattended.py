"""Unattended installer contract, without changing any disk or live system."""
from __future__ import annotations

import contextlib
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tkl_installer import interactive, ui_wrapper
from tkl_installer.config import InstallerConfig
from tkl_installer.disks import DiskInfo, PartInfo
from tkl_installer import partitioner
from tkl_installer.lvm_safety import TargetInspection

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / 'tkl-installer'


class UnattendedTests(unittest.TestCase):
    def test_probe_runs_without_root_or_dialog_and_does_not_touch_disk(self):
        ns = runpy.run_path(str(ENTRY))
        with patch('sys.argv', ['tkl-installer', '--management-capabilities']), \
             patch('os.geteuid', side_effect=AssertionError('root probe')), \
             patch.object(ui_wrapper, 'UI', side_effect=AssertionError('dialog')), \
             patch.object(ns['runner'], 'require_commands', side_effect=AssertionError('system probe')), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ns['main'](), 0)
        self.assertEqual(json.loads(out.getvalue()), {'unattended': 1})

    def test_plain_ui_never_prompts_and_reports_to_stderr(self):
        with patch.object(ui_wrapper.dialog, 'Dialog', side_effect=AssertionError('dialog')), \
             contextlib.redirect_stderr(io.StringIO()) as out:
            ui = ui_wrapper.UnattendedUI()
            ui.app_start()
            ui.warn('example warning')
            with self.assertRaises(SystemExit) as result:
                ui.confirm('unexpected')
        self.assertNotEqual(result.exception.code, 0)
        self.assertIn('example warning', out.getvalue())
        self.assertIn('interactive prompt', out.getvalue())

    def test_nonlive_error_uses_plain_ui(self):
        from tkl_installer import live
        ui = ui_wrapper.UnattendedUI()
        with patch.object(live, 'is_live_system', return_value=False), \
             patch.object(ui_wrapper.dialog, 'Dialog', side_effect=AssertionError('dialog')), \
             contextlib.redirect_stderr(io.StringIO()) as out, self.assertRaises(SystemExit) as result:
            live.assert_live_system(fatal_handler=ui.fatal)
        self.assertEqual(result.exception.code, 2)
        self.assertIn('live system', out.getvalue())

    def test_wizard_requires_squashfs_before_disk_probe(self):
        cfg = InstallerConfig(unattended=True, disk='/dev/vda', scheme_type='guided')
        with patch.object(interactive, 'ui', ui_wrapper.UnattendedUI()), \
             patch.object(interactive, 'assert_live_system'), \
             patch.object(interactive, 'detect_uefi', return_value=False), \
             patch.object(interactive, 'probe_disks') as probe, \
             patch.object(ui_wrapper.dialog, 'Dialog', side_effect=AssertionError('dialog invoked')), \
             contextlib.redirect_stderr(io.StringIO()) as out, self.assertRaises(SystemExit):
            interactive.run_interactive(cfg)
        probe.assert_not_called()
        self.assertIn('squashfs', out.getvalue())

    def test_unknown_lvm_state_fails_before_disk_change(self):
        from tkl_installer.runner import RunError
        cfg = InstallerConfig(unattended=True, disk='/dev/vda', scheme_type='guided',
                              squashfs_path='/fake/root.squashfs')
        with patch.object(interactive, 'ui', ui_wrapper.UnattendedUI()), \
             patch.object(interactive, 'assert_live_system'), \
             patch.object(interactive, 'detect_uefi', return_value=False), \
             patch.object(interactive.os.path, 'isfile', return_value=True), \
             patch.object(interactive, 'probe_disks', return_value=[DiskInfo('/dev/vda', 'vda', 16384)]), \
             patch.object(interactive, 'validate_target', side_effect=RunError(['pvs'], 127, 'missing')), \
             contextlib.redirect_stderr(io.StringIO()) as out, self.assertRaises(SystemExit):
            interactive.run_interactive(cfg)
        self.assertIn('Cannot safely use target', out.getvalue())

    def test_target_pv_detected_by_exact_partition_not_prefix(self):
        target = DiskInfo('/dev/vda', 'vda', 16384, partitions=[PartInfo('/dev/vda1', 10000)])
        cfg = InstallerConfig(unattended=True, disk=target.path, scheme_type='guided',
                              squashfs_path='/fake/root.squashfs', force_wipe=True)
        with patch.object(interactive, 'ui', ui_wrapper.UnattendedUI()), \
             patch.object(interactive, 'assert_live_system'), \
             patch.object(interactive, 'detect_uefi', return_value=False), \
             patch.object(interactive.os.path, 'isfile', return_value=True), \
             patch.object(interactive, 'probe_disks', return_value=[target]), \
             patch.object(interactive, 'validate_target', side_effect=ValueError('target volume group spans another disk')), \
             contextlib.redirect_stderr(io.StringIO()) as out, self.assertRaises(SystemExit):
            interactive.run_interactive(cfg)
        self.assertIn('spans another disk', out.getvalue())

    def test_lvm_failure_does_not_teardown_other_devices(self):
        target = DiskInfo('/dev/vda', 'vda', 16384)
        scheme = partitioner.calculate_default_scheme(target, False, 'guided-lvm')
        with patch.object(partitioner, '_write_partition_table'), \
             patch.object(partitioner, '_settle'), \
             patch.object(partitioner, '_setup_lvm', side_effect=RuntimeError('failure')), \
             patch.object(partitioner, '_teardown_lvm') as teardown, \
             self.assertRaisesRegex(RuntimeError, 'partial volumes may remain'):
            partitioner.apply_scheme(scheme, unattended=True)
        teardown.assert_not_called()

    def test_interactive_lvm_cleanup_behavior_is_retained(self):
        target = DiskInfo('/dev/vda', 'vda', 16384)
        scheme = partitioner.calculate_default_scheme(target, False, 'guided-lvm')
        with patch.object(partitioner, '_write_partition_table'), \
             patch.object(partitioner, '_settle'), \
             patch.object(partitioner, '_setup_lvm', side_effect=RuntimeError('failure')), \
             patch.object(partitioner, '_teardown_lvm') as teardown, \
             self.assertRaisesRegex(RuntimeError, 'failure'):
            partitioner.apply_scheme(scheme)
        teardown.assert_called_once_with(check=False)

    def test_existing_mount_check_matches_only_target_tree(self):
        ns = runpy.run_path(str(ENTRY))
        probe = ns['_mount_root_in_use']
        with patch('builtins.open', return_value=io.StringIO(
                'none /mnt/target-other ext4 rw 0 0\n'
                'none /mnt/target\\040space/child ext4 rw 0 0\n')):
            self.assertFalse(probe('/mnt/target'))
        with patch('builtins.open', return_value=io.StringIO(
                'none /mnt/target/child ext4 rw 0 0\n')):
            self.assertTrue(probe('/mnt/target'))

    def test_cleanup_excludes_prefix_sibling_mounts(self):
        scheme = partitioner.calculate_default_scheme(DiskInfo('/dev/vda', 'vda', 16384), False, 'guided')
        with patch('builtins.open', return_value=io.StringIO(
                '/dev/a /mnt/target ext4 rw 0 0\n'
                '/dev/b /mnt/target/boot ext4 rw 0 0\n'
                '/dev/c /mnt/target-other ext4 rw 0 0\n')), \
             patch.object(partitioner, 'run') as run, \
             patch.object(partitioner, 'ismount', return_value=False):
            partitioner.unmount_partitions(scheme, '/mnt/target')
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(['umount', '-l', '/mnt/target'], commands)
        self.assertIn(['umount', '-l', '/mnt/target/boot'], commands)
        self.assertNotIn(['umount', '-l', '/mnt/target-other'], commands)

    def test_existing_mount_rejected_before_install(self):
        ns = runpy.run_path(str(ENTRY))
        with patch('sys.argv', ['tkl-installer', '--unattended']), \
             contextlib.redirect_stderr(io.StringIO()):
            # Use the real main and inject the mount observation before the
            # installer reaches root checks, live checks, or disk operations.
            with patch.dict(ns['main'].__globals__, {'_mount_root_in_use': lambda _root: True}), \
                 patch.object(ns['runner'], 'require_commands') as commands, \
                 self.assertRaises(SystemExit) as result:
                ns['main']()
        self.assertNotEqual(result.exception.code, 0)
        commands.assert_not_called()

    def run_main_with_wizard(self, arguments, wizard):
        ns = runpy.run_path(str(ENTRY))
        calls = {}
        for name in ('wipe_disk', 'apply_scheme', 'mount_partitions', 'unpack_rootfs',
                     'generate_fstab', 'install_grub', 'run_extra_commands',
                     'copy_installer_log', 'unmount_partitions'):
            calls[name] = MagicMock(name=name)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(ns['main'].__globals__, calls))
            stack.enter_context(patch.dict(ns['main'].__globals__, {'run_interactive': wizard}))
            stack.enter_context(patch('sys.argv', ['tkl-installer', *arguments]))
            stack.enter_context(patch('os.geteuid', return_value=0))
            stack.enter_context(patch.object(ns['runner'], 'require_commands'))
            stack.enter_context(patch.object(ns['runner'], 'run'))
            stack.enter_context(patch.object(ns['runner'], 'DRY_RUN', False))
            stack.enter_context(patch.object(interactive, 'ui', None))
            stack.enter_context(patch.object(ui_wrapper.dialog, 'Dialog', side_effect=AssertionError('dialog invoked')))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            rc = ns['main']()
            return rc, calls, ns['runner'].run.call_args_list

    def test_unattended_default_does_not_reboot_and_explicit_reboot_does(self):
        def wizard(cfg):
            cfg.scheme = MagicMock()
            return cfg
        for args, expected in ((['--unattended'], False), (['--unattended', '--reboot'], True),
                               (['--unattended', '--no-reboot'], False)):
            with self.subTest(args=args):
                rc, _, calls = self.run_main_with_wizard(args, wizard)
                self.assertEqual(rc, 0)
                self.assertEqual(bool(calls), expected)
                if expected:
                    self.assertEqual(calls[0].args[0], ['reboot'])

    def test_dry_run_does_not_touch_target_or_invoke_install_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'etc').mkdir()
            (root / 'var/log').mkdir(parents=True)
            (root / 'etc/fstab').write_text('original fstab')
            (root / 'var/log/min-installer.log').write_text('original log')
            def wizard(cfg):
                cfg.scheme = MagicMock()
                return cfg
            rc, calls, run_calls = self.run_main_with_wizard(
                ['--unattended', '--dry-run', '--reboot', '--mount-root', str(root)], wizard)
            self.assertEqual(rc, 0)
            self.assertEqual((root / 'etc/fstab').read_text(), 'original fstab')
            self.assertEqual((root / 'var/log/min-installer.log').read_text(), 'original log')
            for call in calls.values():
                call.assert_not_called()
            self.assertEqual(run_calls, [])

    def test_real_wizard_dry_run_preserves_target_and_never_opens_dialog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'etc').mkdir()
            (root / 'etc/fstab').write_text('original fstab')
            squashfs = root / 'root.squashfs'
            squashfs.touch()
            ns = runpy.run_path(str(ENTRY))
            stages = {name: MagicMock() for name in ('wipe_disk', 'apply_scheme',
                      'mount_partitions', 'unpack_rootfs', 'generate_fstab',
                      'install_grub', 'copy_installer_log', 'unmount_partitions')}
            args = ['tkl-installer', '--unattended', '--dry-run', '--disk', '/dev/vda',
                    '--scheme', 'guided', '--squashfs', str(squashfs), '--mount-root', str(root)]
            with patch.dict(ns['main'].__globals__, stages), \
                 patch('sys.argv', args), patch('os.geteuid', return_value=0), \
                 patch.object(ns['runner'], 'require_commands'), \
                 patch.object(ns['runner'], 'DRY_RUN', False), \
                 patch.object(interactive, 'ui', None), \
                 patch.object(interactive, 'assert_live_system'), \
                 patch.object(interactive, 'detect_uefi', return_value=False), \
                 patch.object(interactive, 'probe_disks', return_value=[DiskInfo('/dev/vda', 'vda', 16384)]), \
                 patch.object(interactive, 'validate_target', return_value=TargetInspection(False)), \
                 patch.object(interactive, '_warn_swap'), \
                 patch.object(ui_wrapper.dialog, 'Dialog', side_effect=AssertionError('dialog invoked')), \
                 contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ns['main'](), 0)
            self.assertEqual((root / 'etc/fstab').read_text(), 'original fstab')
            for stage in stages.values():
                stage.assert_not_called()

    def test_verified_lv_snapshot_flows_from_wizard_to_prepare(self):
        with tempfile.TemporaryDirectory() as tmp:
            squashfs = Path(tmp) / 'root.squashfs'
            squashfs.touch()
            ns = runpy.run_path(str(ENTRY))
            stages = {name: MagicMock() for name in ('wipe_disk', 'apply_scheme',
                      'mount_partitions', 'unpack_rootfs', 'generate_fstab',
                      'install_grub', 'run_extra_commands', 'copy_installer_log',
                      'unmount_partitions', 'prepare_target')}
            snapshot = TargetInspection(True, ('VG-1',), ('VG-1',), (('VG-1', ('LV-1',)),))
            args = ['tkl-installer', '--unattended', '--force-wipe', '--disk', '/dev/vda',
                    '--scheme', 'guided', '--squashfs', str(squashfs), '--mount-root', tmp]
            with patch.dict(ns['main'].__globals__, {**stages, '_mount_root_in_use': lambda _root: False}), \
                 patch('sys.argv', args), patch('os.geteuid', return_value=0), \
                 patch.object(ns['runner'], 'require_commands'), \
                 patch.object(interactive, 'ui', None), \
                 patch.object(interactive, 'assert_live_system'), \
                 patch.object(interactive, 'detect_uefi', return_value=False), \
                 patch.object(interactive, 'probe_disks', return_value=[DiskInfo('/dev/vda', 'vda', 16384)]), \
                 patch.object(interactive, 'validate_target', return_value=snapshot), \
                 patch.object(interactive, '_warn_swap'), \
                 patch.object(ui_wrapper.dialog, 'Dialog', side_effect=AssertionError('dialog invoked')), \
                 contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ns['main'](), 0)
            stages['prepare_target'].assert_called_once_with(snapshot)

    def test_real_entry_missing_live_system_is_noninteractive(self):
        # Real entry point, real validation, closed stdin. Fake required command
        # names prevent host requirements from obscuring the live-system check.
        if os.geteuid() != 0:
            self.skipTest('installer requires root')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / 'dialog-called'
            for name in ('dialog', 'mkfs.vfat', 'mkfs.ext4', 'sfdisk', 'grub-install',
                         'mount', 'umount', 'partprobe', 'unsquashfs', 'udevadm',
                         'blkid', 'lsblk', 'mkswap', 'wipefs'):
                path = root / name
                path.write_text(f'#!/bin/sh\necho invoked >> "{marker}"\nexit 1\n' if name == 'dialog' else '#!/bin/sh\nexit 0\n')
                path.chmod(0o755)
            env = dict(os.environ, PATH=str(root), PYTHONPATH=str(ROOT))
            result = subprocess.run([sys.executable, str(ENTRY), '--unattended', '--disk', '/dev/does-not-exist',
                                     '--scheme', 'guided', '--squashfs', '/missing'],
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('live system', result.stderr)
            self.assertFalse(marker.exists(), 'dialog was invoked')


if __name__ == '__main__':
    unittest.main()
