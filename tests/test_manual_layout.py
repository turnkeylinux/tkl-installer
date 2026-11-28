"""Manual configuration must reach the actual partition and LVM commands."""
from __future__ import annotations

import contextlib
import io
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tkl_installer import interactive, partitioner, ui_wrapper
from tkl_installer.disks import DiskInfo
from tkl_installer.lvm_safety import TargetInspection

ROOT = Path(__file__).resolve().parents[1]


class ManualLayoutTests(unittest.TestCase):
    def _wizard_from_cli(self, extra, uefi=True):
        with tempfile.TemporaryDirectory() as temp:
            squash = Path(temp) / 'root.squashfs'
            squash.touch()
            ns = runpy.run_path(str(ROOT / 'tkl-installer'))
            main = ns['main']
            original = interactive.run_interactive
            captured = []
            def run_wizard(cfg):
                result = original(cfg)
                captured.append(result.scheme)
                return result
            args = ['tkl-installer', '--unattended', '--dry-run', '--disk', '/dev/vda',
                    '--scheme', 'manual', '--squashfs', str(squash), *extra]
            with patch('sys.argv', args), patch('os.geteuid', return_value=0), \
                 patch.dict(main.__globals__, {'run_interactive': run_wizard}), \
                 patch.object(ns['runner'], 'require_commands'), \
                 patch.object(ns['runner'], 'DRY_RUN', False), \
                 patch.object(interactive, 'ui', None), \
                 patch.object(interactive, 'assert_live_system'), \
                 patch.object(interactive, 'detect_uefi', return_value=uefi), \
                 patch.object(interactive, 'probe_disks', return_value=[DiskInfo('/dev/vda', 'vda', 24000)]), \
                 patch.object(interactive, 'validate_target', return_value=TargetInspection(False)), \
                 patch.object(interactive, '_warn_swap'), \
                 patch.object(ui_wrapper.dialog, 'Dialog', side_effect=AssertionError('dialog')), \
                 contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(), 0)
            return captured[0]

    def test_manual_lvm_cli_sizes_reach_partition_and_lv_commands(self):
        scheme = self._wizard_from_cli(['--manual-lvm', '--separate-boot', '--manual-efi-mb', '600',
                '--manual-boot-mb', '1500', '--manual-pv-mb', '12000',
                '--manual-lv-root-mb', '4096', '--manual-lv-swap-mb', '768'])
        self.assertTrue(scheme.manual_lvm)
        sizes = {p.mount or p.fs: p.size_mb for p in scheme.partitions}
        self.assertEqual(sizes, {'/boot/efi': 600, '/boot': 1500, 'lvm2pv': 12000, '/': 4096, 'swap': 768})
        self.assertFalse(scheme.last_partition_remainder)
        self.assertFalse(scheme.lvm_root_remainder)
        with patch.object(partitioner, 'run') as run:
            partitioner._write_partition_table(scheme)
            partitioner._setup_lvm(scheme)
        script = run.call_args_list[0].kwargs['input_text']
        self.assertIn('size=24576000', script)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertTrue(any(command[:3] == ['lvcreate', '-y', '-L'] and '4096M' in command for command in commands))
        self.assertTrue(any(command[:3] == ['lvcreate', '-y', '-L'] and '768M' in command for command in commands))
        self.assertFalse(any('100%FREE' in command for command in commands))

    def test_manual_plain_swap_cli_reaches_partition_table(self):
        scheme = self._wizard_from_cli(['--no-manual-lvm', '--manual-swap-mb', '1200'], uefi=False)
        self.assertFalse(scheme.manual_lvm)
        self.assertEqual(next(p.size_mb for p in scheme.partitions if p.is_swap()), 1200)
        with patch.object(partitioner, 'run') as run:
            partitioner._write_partition_table(scheme)
        self.assertIn('size=2457600', run.call_args_list[0].kwargs['input_text'])

    def test_default_lvm_allocates_swap_before_root_remainder(self):
        scheme = self._wizard_from_cli(['--manual-lvm'], uefi=False)
        with patch.object(partitioner, 'run') as run:
            partitioner._setup_lvm(scheme)
        creates = [call.args[0] for call in run.call_args_list if call.args[0][0] == 'lvcreate']
        self.assertIn('swap', creates[0])
        self.assertIn('100%FREE', creates[-1])
        self.assertIn('root', creates[-1])

    def test_incompatible_or_oversized_options_fail_before_disk_mutation(self):
        for args, uefi in ((['--manual-efi-mb', '512'], False),
                           (['--manual-boot-mb', '512'], False),
                           (['--manual-lv-root-mb', '4096'], False),
                           (['--manual-lvm', '--manual-swap-mb', '512'], False),
                           (['--manual-lvm', '--manual-pv-mb', '999999'], False),
                           (['--manual-swap-mb', '-1'], False)):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self._wizard_from_cli(args, uefi=uefi)

if __name__ == '__main__':
    unittest.main()
