# Copyright (c) 2026 TurnKey Linux Maintainers
"""Exercise target selection and completion without accessing real disks."""

# Private wizard helpers are tested alongside the public wizard contract.
# Use stdlib unittest without adding a test framework or package.
# ruff: noqa: SLF001, PT009, PT027, INP001

from __future__ import annotations

import contextlib
import io
import runpy
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tkl_installer import interactive, ui_wrapper
from tkl_installer.lvm_safety import TargetInspection
from tkl_installer.config import InstallerConfig
from tkl_installer.disks import (
    MIN_DISK_MB_EFI,
    MIN_DISK_MB_LEGACY,
    DiskInfo,
    PartInfo,
    disk_target_error,
    get_candidate_disks,
)


def disk(name: str = "vda", size: int = 12288, **kwargs: object) -> DiskInfo:
    return DiskInfo(f"/dev/{name}", name, size, **kwargs)  # type: ignore[arg-type]


def abort(_message: str, code: int = 1, **_kwargs: object) -> None:
    raise SystemExit(code)


class TargetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ui = MagicMock()
        self.ui.fatal.side_effect = abort
        self.addCleanup(patch.stopall)
        patch.object(interactive, "ui", self.ui).start()
        self.probe = patch.object(interactive, "probe_disks").start()
        # An accidental unmocked subprocess must fail before any mutation.
        patch(
            "subprocess.run",
            side_effect=AssertionError("Unexpected system command"),
        ).start()

    def select(self, **kwargs: object) -> DiskInfo:
        cfg = InstallerConfig(**kwargs)  # type: ignore[arg-type]
        return interactive._select_disk(cfg, uefi=False)

    def test_empty_floppy_cannot_be_default(self) -> None:
        target = disk()
        self.probe.return_value = [disk("fd0", 0), target]
        self.assertIs(self.select(), target)
        self.ui.choose.assert_not_called()

    def test_unattended_target_errors_do_not_wait_for_acknowledgement(
        self,
    ) -> None:
        self.probe.return_value = [disk("fd0", 0)]
        with self.assertRaises(SystemExit):
            self.select(unattended=True)
        self.assertFalse(self.ui.fatal.call_args.kwargs["interactive"])
        ui = ui_wrapper.UI()
        with (
            patch.object(ui._d, "msgbox") as message,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            self.assertRaises(SystemExit) as result,
        ):
            ui.fatal("No usable targets", interactive=False)
        self.assertEqual(result.exception.code, 1)
        self.assertIn("No usable targets", stderr.getvalue())
        message.assert_not_called()
        self.ui.confirm.assert_not_called()

    def test_minimum_size_boundary_in_both_boot_modes(self) -> None:
        for uefi, minimum in (
            (False, MIN_DISK_MB_LEGACY),
            (True, MIN_DISK_MB_EFI),
        ):
            with self.subTest(uefi=uefi):
                target = disk(size=minimum)
                self.assertEqual(
                    get_candidate_disks(
                        [disk("fd0", minimum - 1), target],
                        uefi,
                    ),
                    [target],
                )

    def test_live_and_virtual_excluded_but_removable_usb_allowed(self) -> None:
        usb = disk("sdb", removable=True, transport="usb")
        self.assertEqual(
            get_candidate_disks(
                [
                    disk("sda", is_live_device=True),
                    disk("loop0"),
                    disk("ram0"),
                    usb,
                ],
            ),
            [usb],
        )

    def test_invalid_explicit_target_never_falls_back(self) -> None:
        for invalid in (disk("fd0", 0), disk("sda", is_live_device=True)):
            for unattended in (False, True):
                with self.subTest(target=invalid.path, unattended=unattended):
                    self.probe.return_value = [invalid, disk()]
                    with self.assertRaises(SystemExit) as result:
                        self.select(disk=invalid.path, unattended=unattended)
                    self.assertEqual(result.exception.code, 1)
                    self.assertEqual(
                        self.ui.fatal.call_args.args[0],
                        disk_target_error(invalid),
                    )
        self.ui.choose.assert_not_called()

    def test_missing_explicit_target_is_an_error(self) -> None:
        self.probe.return_value = [disk()]
        with self.assertRaises(SystemExit) as result:
            self.select(disk="/dev/missing")
        self.assertEqual(result.exception.code, 1)
        self.assertIn("was not found", self.ui.fatal.call_args.args[0])

    def test_no_eligible_target_can_retry_after_connecting_drive(self) -> None:
        target = disk()
        self.probe.side_effect = [[disk("fd0", 0)], [disk("fd0", 0), target]]
        self.ui.choose.return_value = "retry"
        self.assertIs(self.select(), target)
        self.assertIn("minimum required", self.ui.choose.call_args.args[0])
        self.assertEqual(self.probe.call_count, 2)

    def test_no_drive_can_cancel(self) -> None:
        self.probe.return_value = []
        self.ui.choose.return_value = "cancel"
        with self.assertRaises(SystemExit) as result:
            self.select()
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(self.probe.call_count, 1)

    def test_cancel_is_not_presented_as_a_fatal_error(self) -> None:
        ui = ui_wrapper.UI()
        with (
            patch.object(ui._d, "msgbox") as message,
            self.assertRaises(SystemExit) as result,
        ):
            ui.fatal("Aborting at user request.", code=0)
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(
            message.call_args.kwargs["title"],
            "Installation cancelled",
        )

    def test_unattended_empty_or_ambiguous_targets_fail(self) -> None:
        for discovered in ([], [disk("fd0", 0)], [disk(), disk("vdb")]):
            with self.subTest(disks=discovered):
                self.probe.return_value = discovered
                with self.assertRaises(SystemExit) as result:
                    self.select(unattended=True)
                self.assertEqual(result.exception.code, 1)
        self.ui.choose.assert_not_called()

    def test_multiple_targets_preserve_explicit_selection(self) -> None:
        first, second = disk(), disk("vdb")
        self.probe.return_value = [disk("fd0", 0), first, second]
        self.ui.choose.return_value = second.path
        self.assertIs(self.select(), second)
        self.assertEqual(
            [tag for tag, _label in self.ui.choose.call_args.args[1]],
            [first.path, second.path],
        )

    def test_target_table_cancel_is_graceful(self) -> None:
        self.probe.return_value = [disk(), disk("vdb")]
        self.ui.show_table.return_value = False
        with self.assertRaises(SystemExit) as result:
            self.select()
        self.assertEqual(result.exception.code, 0)
        self.ui.choose.assert_not_called()

    def wizard(self, target: DiskInfo, **kwargs: object) -> InstallerConfig:
        self.probe.return_value = [disk("fd0", 0), target]
        patch.object(interactive, "validate_target", return_value=TargetInspection(target.is_lvm_pv)).start()
        patch.object(interactive, "assert_live_system").start()
        patch.object(interactive.os.path, "isfile", return_value=True).start()
        patch.object(interactive, "detect_uefi", return_value=False).start()
        patch.object(interactive, "_warn_swap").start()
        cfg = InstallerConfig(
            squashfs_path="root.squashfs",
            scheme_type="guided",
            separate_boot=False,
            **kwargs,  # type: ignore[arg-type]
        )
        return interactive.run_interactive(cfg)

    def test_empty_target_still_requires_final_confirmation(self) -> None:
        self.ui.confirm.return_value = False
        with self.assertRaises(SystemExit) as result:
            self.wizard(disk())
        self.assertEqual(result.exception.code, 0)
        self.ui.confirm.assert_called_once_with(
            "Begin installation?",
            default=False,
        )

    def test_existing_data_requires_wipe_permission(self) -> None:
        target = disk(partitions=[PartInfo("/dev/vda1", 4096)])
        self.ui.confirm.return_value = False
        with self.assertRaises(SystemExit):
            self.wizard(target)
        self.assertIn("DESTROYED", self.ui.confirm.call_args.args[0])
        self.assertFalse(self.ui.confirm.call_args.kwargs["default"])

    def test_unattended_lvm_requires_force_wipe(self) -> None:
        target = disk(partitions=[PartInfo("/dev/vda1", 4096)])
        with self.assertRaises(SystemExit) as result:
            self.wizard(target, disk=target.path, unattended=True)
        self.assertEqual(result.exception.code, 1)
        self.assertIn("--force-wipe", self.ui.fatal.call_args.args[0])
        cfg = self.wizard(target, disk=target.path, unattended=True, force_wipe=True)
        self.assertEqual(cfg.disk, target.path)
        self.assertTrue(cfg.wipe_disk)

    def test_partitioned_target_refuses_before_topology_probe_without_force(self) -> None:
        target = disk(partitions=[PartInfo("/dev/vda1", 4096)])
        self.probe.return_value = [target]
        patch.object(interactive, "assert_live_system").start()
        patch.object(interactive.os.path, "isfile", return_value=True).start()
        patch.object(interactive, "detect_uefi", return_value=False).start()
        with patch.object(interactive, "validate_target") as validate:
            with self.assertRaises(SystemExit):
                interactive.run_interactive(InstallerConfig(
                    disk=target.path, unattended=True, scheme_type="guided", squashfs_path="root.squashfs"))
        validate.assert_not_called()

    def test_unattended_proven_safe_lvm_target_never_tears_down_other_volumes(self) -> None:
        target = disk(is_lvm_pv=True)
        with patch.object(interactive, "_teardown_lvm") as teardown:
            cfg = self.wizard(target, disk=target.path, unattended=True, force_wipe=True)
        teardown.assert_not_called()
        self.assertEqual(cfg.disk, target.path)
        self.assertTrue(cfg.wipe_disk)

    def test_unattended_requires_explicit_disk_even_when_only_one_is_available(self) -> None:
        with self.assertRaises(SystemExit):
            self.wizard(disk(), unattended=True)
        self.assertIn("disk", self.ui.fatal.call_args.args[0])


class CompletionTests(unittest.TestCase):
    def setUp(self) -> None:
        entry = Path(__file__).resolve().parents[1] / "tkl-installer"
        self.main = runpy.run_path(str(entry))["main"]
        self.ui = MagicMock()
        self.cfg = InstallerConfig(reboot_after=True)
        self.cfg.scheme = MagicMock()
        replacements = dict.fromkeys(
            (
                "_setup_logging",
                "wipe_disk",
                "apply_scheme",
                "mount_partitions",
                "unpack_rootfs",
                "generate_fstab",
                "install_grub",
                "run_extra_commands",
                "copy_installer_log",
                "unmount_partitions",
            ),
        )
        replacements = {name: MagicMock() for name in replacements}
        replacements["run_interactive"] = MagicMock(return_value=self.cfg)
        replacements["ui"] = self.ui
        self.addCleanup(patch.stopall)
        patch.dict(self.main.__globals__, replacements).start()
        patch("sys.argv", ["tkl-installer"]).start()
        patch("os.geteuid", return_value=0).start()
        self.runner = patch.dict(
            self.main.__globals__,
            {"runner": MagicMock()},
        )
        self.runner.start()
        self.reboot_command = self.main.__globals__["runner"].run
        from tkl_installer.runner import RunError  # noqa: PLC0415

        self.main.__globals__["runner"].RunError = RunError
        patch(
            "builtins.input",
            side_effect=AssertionError("Unexpected input"),
        ).start()

    def test_reboot_without_early_eject_or_extra_input(self) -> None:
        self.assertEqual(self.main(), 0)
        self.reboot_command.assert_called_once_with(
            ["reboot"],
            destructive=True,
        )

    def test_reboot_choice_explains_late_media_removal(self) -> None:
        self.cfg.reboot_after = None
        self.assertEqual(self.main(), 0)
        self.assertIn("until shutdown asks", self.ui.confirm.call_args.args[0])

    def test_reboot_declined_returns_to_live_system(self) -> None:
        self.cfg.reboot_after = False
        self.assertEqual(self.main(), 0)
        self.reboot_command.assert_not_called()

    def test_reboot_failure_is_reported_nonzero(self) -> None:
        self.reboot_command.side_effect = OSError("reboot unavailable")
        self.assertEqual(self.main(), 1)
        self.assertIn("reboot failed", self.ui.error.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
