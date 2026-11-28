"""Check the selected install target without changing unrelated volumes."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re

from .disks import DiskInfo
from .runner import run, run_output


@dataclass(frozen=True)
class TargetInspection:
    has_metadata: bool
    # UUIDs, not names: duplicate VG names must never select another disk.
    target_vgs: tuple[str, ...] = ()
    active_vgs: tuple[str, ...] = ()
    # Every target VG is represented, including an explicitly empty set.
    expected_lvs: tuple[tuple[str, tuple[str, ...]], ...] = ()


def _inactive_lv(row: dict) -> bool:
    """Recognize a complete, explicitly inactive LVM report row.

    Debian 13 LVM reports a false binary ``lv_active`` value as an empty
    string. Its kernel device numbers are both -1 when the LV is inactive.
    Missing values, unknown state and contradictory device numbers fail.
    """
    state = row.get('lv_active')
    return (isinstance(state, str) and state in ('', 'inactive') and
            row.get('lv_kernel_major') in ('-1', -1) and
            row.get('lv_kernel_minor') in ('-1', -1))


def _report(command: list[str], section: str) -> tuple[list[dict], list[dict]]:
    data = json.loads(run_output(command, timeout=10))
    if not isinstance(data, dict) or not isinstance(data.get('report'), list):
        raise ValueError('Invalid LVM report')
    events = data.get('log', [])
    if not isinstance(events, list) or any(not isinstance(item, dict) for item in events):
        raise ValueError('Invalid LVM report log')
    reports = data['report']
    if len(reports) != 1 or not isinstance(reports[0], dict) or not isinstance(reports[0].get(section), list):
        raise ValueError('Incomplete LVM report')
    rows = reports[0][section]
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError('Invalid LVM report rows')
    return rows, [item for item in events if item.get('log_type') == 'error']


def _check_errors(events: list[dict], unrelated: set[str]) -> None:
    # LVM sometimes returns exit 0 with JSON error logs. Ignore only an error
    # explicitly attributed to a VG already proved unrelated to the target.
    for event in events:
        if event.get('log_object_group_id') not in unrelated:
            raise ValueError('LVM reported an inspection error')


def _signatures(path: str) -> list[dict]:
    data = json.loads(run_output(['wipefs', '--json', '--no-act', path], timeout=10))
    if not isinstance(data, dict) or not isinstance(data.get('signatures'), list):
        raise ValueError('Could not inspect disk signatures')
    if not all(isinstance(item, dict) for item in data['signatures']):
        raise ValueError('Invalid disk signature data')
    return data['signatures']


def validate_target(disk: DiskInfo, new_vg_name: str | None = None) -> TargetInspection:
    """Prove target VG ownership and activity before authorizing a wipe.

    No changes are made here. Only active LVM devices tied to complete VGs
    wholly on the target, with no mounts, stacked consumers or open handles,
    may be deactivated later. Incomplete or unassignable target state fails.
    """
    data = json.loads(run_output(['lsblk', '--json', '--paths', '--output',
                                  'NAME,MAJ:MIN,TYPE,MOUNTPOINTS'], timeout=10))
    roots = data.get('blockdevices') if isinstance(data, dict) else None
    if not isinstance(roots, list):
        raise ValueError('Could not inspect block-device topology')
    by_path: dict[str, str] = {}
    memberships: dict[str, set[str]] = {}
    mounted: set[str] = set()
    mappings: dict[str, str] = {}
    target_leaf_paths: set[str] = set()
    root_ids: dict[str, str] = {}
    root_types: dict[str, str] = {}
    target = os.path.realpath(disk.path)

    def walk(node: object, root: str, mapped_parent: bool = False) -> None:
        if not isinstance(node, dict):
            raise ValueError('Invalid block-device topology')
        name, ident, kind, mounts = node.get('name'), node.get('maj:min'), node.get('type'), node.get('mountpoints')
        if not isinstance(name, str) or not name.startswith('/dev/') or not isinstance(ident, str) or not re.fullmatch(r'\d+:\d+', ident) or not isinstance(kind, str):
            raise ValueError('Ambiguous block-device identity')
        if not isinstance(mounts, list) or any(x is not None and not isinstance(x, str) for x in mounts):
            raise ValueError('Unknown block-device mount state')
        path = os.path.realpath(name)
        if path in by_path and by_path[path] != ident:
            raise ValueError('Ambiguous block-device alias')
        by_path[path] = ident
        memberships.setdefault(ident, set()).add(root)
        if any(mounts):
            mounted.add(ident)
        if root == target and kind in ('disk', 'part'):
            target_leaf_paths.add(path)
        if kind not in ('disk', 'part'):
            mappings[ident] = kind
        # An LVM device used by any child is in use even if unmounted.
        if mapped_parent and root == target:
            raise ValueError('A mapped target volume has a stacked consumer')
        children = node.get('children', [])
        if not isinstance(children, list):
            raise ValueError('Invalid block-device children')
        for child in children:
            walk(child, root, mapped_parent or kind not in ('disk', 'part'))

    for root in roots:
        if not isinstance(root, dict) or not isinstance(root.get('name'), str):
            raise ValueError('Invalid root block device')
        path = os.path.realpath(root['name'])
        if path in root_ids:
            raise ValueError('Ambiguous root block device')
        root_ids[path] = root.get('maj:min')
        root_types[path] = root.get('type')
        walk(root, path)
    if target not in root_ids or not isinstance(root_ids[target], str) or root_types[target] != 'disk':
        raise ValueError('Target disk is absent from block-device topology')
    target_ids = {ident for ident, owners in memberships.items() if target in owners}
    if any(len(memberships[ident]) != 1 for ident in target_ids):
        raise ValueError('Target has a block device shared with another disk')
    if target_ids & mounted:
        raise ValueError('Target or a dependent volume is mounted or in use')
    target_mappings = target_ids & mappings.keys()
    if any(mappings[ident] != 'lvm' for ident in target_mappings):
        raise ValueError('Target has an unknown or non-LVM active mapping')

    signatures = _signatures(disk.path)
    pvs, pv_errors = _report(['pvs', '--reportformat', 'json', '-o', 'pv_name,pv_uuid,vg_uuid'], 'pv')
    pv_ids: list[tuple[str | None, str, str]] = []
    seen_pvs: set[str] = set()
    relevant_vgs: set[str] = set()
    target_has_pv = False
    for pv in pvs:
        name, uuid, vg = pv.get('pv_name'), pv.get('pv_uuid'), pv.get('vg_uuid')
        if not isinstance(name, str) or not isinstance(uuid, str) or not uuid or not isinstance(vg, str):
            raise ValueError('Incomplete physical-volume information')
        if uuid in seen_pvs:
            raise ValueError('Ambiguous physical-volume identity')
        seen_pvs.add(uuid)
        ident = by_path.get(os.path.realpath(name)) if name.startswith('/dev/') else None
        pv_ids.append((ident, vg, name))
        if ident in target_ids:
            target_has_pv = True
            if vg:
                relevant_vgs.add(vg)
    known_unrelated = {vg for ident, vg, _ in pv_ids if ident is not None and ident not in target_ids and vg}
    known_unrelated -= relevant_vgs
    _check_errors(pv_errors, known_unrelated)
    unresolved = [(vg, name) for ident, vg, name in pv_ids if ident is None]
    if any(not vg or vg not in known_unrelated for vg, _ in unresolved):
        raise ValueError('A physical-volume device is missing or ambiguous')
    if unresolved:
        # A missing PV belonging to an unrelated degraded VG is harmless only
        # if every unclaimed target disk/partition has been inspected and has
        # no LVM signature that could belong to that missing PV.
        known_target = {ident for ident, _, _ in pv_ids if ident in target_ids}
        for path in target_leaf_paths:
            if by_path[path] in known_target:
                continue
            # The whole disk was already inspected above.
            found = signatures if path == target else _signatures(path)
            if any(item.get('type') == 'LVM2_member' for item in found):
                raise ValueError('Unrecognized target LVM signature')
    for ident, vg, _ in pv_ids:
        if vg in relevant_vgs and ident not in target_ids:
            raise ValueError('A target volume group spans another disk or has missing PVs')

    vgs: list[dict] = []
    if relevant_vgs or new_vg_name:
        vgs, vg_errors = _report(['vgs', '--reportformat', 'json', '-o',
                                  'vg_name,vg_uuid,pv_count,vg_missing_pv_count,lv_count'], 'vg')
        _check_errors(vg_errors, known_unrelated)
    if any(not isinstance(row.get('vg_uuid'), str) or not row['vg_uuid'] or
           not isinstance(row.get('vg_name'), str) or not row['vg_name'] for row in vgs):
        raise ValueError('Incomplete volume-group identity')
    by_vg = {row.get('vg_uuid'): row for row in vgs}
    if len(by_vg) != len(vgs):
        raise ValueError('Ambiguous volume-group identity')
    if new_vg_name:
        for vg, row in by_vg.items():
            if row.get('vg_name') == new_vg_name and vg not in relevant_vgs:
                raise ValueError(f'Volume group {new_vg_name} already exists outside the target')
    for vg in relevant_vgs:
        if not re.fullmatch(r'[A-Za-z0-9-]+', vg):
            raise ValueError('Invalid target volume-group identifier')
        row = by_vg.get(vg)
        if not row or not isinstance(row.get('vg_name'), str) or not row['vg_name']:
            raise ValueError('Target volume-group details are missing')
        try:
            count, missing = int(row['pv_count']), int(row['vg_missing_pv_count'])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('Invalid volume-group physical-volume counts') from exc
        if missing or count != sum(1 for _, group, _ in pv_ids if group == vg):
            raise ValueError('Target volume group has missing physical volumes')

    active_ids: set[str] = set()
    active_vgs: set[str] = set()
    target_lvs: dict[str, set[str]] = {vg: set() for vg in relevant_vgs}
    if relevant_vgs or target_mappings:
        lvs, lv_errors = _report(['lvs', '--all', '--reportformat', 'json', '-o',
                                  'vg_uuid,lv_uuid,lv_path,lv_active,lv_kernel_major,lv_kernel_minor'], 'lv')
        _check_errors(lv_errors, known_unrelated)
        for lv in lvs:
            if not isinstance(lv.get('vg_uuid'), str):
                raise ValueError('Incomplete logical-volume information')
            if lv['vg_uuid'] not in relevant_vgs:
                continue
            lv_id = lv.get('lv_uuid')
            if not isinstance(lv_id, str) or not lv_id or lv_id in target_lvs[lv['vg_uuid']]:
                raise ValueError('Missing or ambiguous target logical-volume identity')
            target_lvs[lv['vg_uuid']].add(lv_id)
            state = lv.get('lv_active')
            if isinstance(state, str) and state in ('', 'inactive'):
                if not _inactive_lv(lv):
                    raise ValueError('A target logical volume has unknown or inconsistent inactivity')
                continue
            if state not in ('active', 'active locally'):
                raise ValueError('A target logical volume has unknown or remote activity')
            major, minor = str(lv.get('lv_kernel_major')), str(lv.get('lv_kernel_minor'))
            if not major.isdigit() or not minor.isdigit():
                raise ValueError('An active target volume has unknown device identity')
            ident = f'{int(major)}:{int(minor)}'
            if ident not in target_mappings or mappings[ident] != 'lvm':
                raise ValueError('An active target volume has ambiguous block-device mapping')
            output = run_output(['dmsetup', 'info', '--columns', '--noheadings', '--separator', ':',
                                 '--options', 'major,minor,open', '--major', major, '--minor', minor], timeout=10).strip()
            match = re.fullmatch(r'\s*(\d+)\s*:\s*(\d+)\s*:\s*(\d+)\s*', output)
            if not match or f'{int(match[1])}:{int(match[2])}' != ident:
                raise ValueError('Could not determine target volume use')
            if int(match[3]) != 0:
                raise ValueError('A target logical volume is open or in use')
            active_ids.add(ident)
            active_vgs.add(lv['vg_uuid'])
        if active_ids != target_mappings:
            raise ValueError('A target mapping is not a verified local logical volume')
        for vg in relevant_vgs:
            try:
                expected_lvs = int(by_vg[vg]['lv_count'])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError('Invalid volume-group logical-volume count') from exc
            if expected_lvs < 0 or sum(1 for lv in lvs if lv.get('vg_uuid') == vg) < expected_lvs:
                raise ValueError('Target logical-volume details are incomplete')
    expected_lvs = tuple((vg, tuple(sorted(target_lvs[vg]))) for vg in sorted(relevant_vgs))
    return TargetInspection(bool(signatures) or target_has_pv, tuple(sorted(relevant_vgs)),
                            tuple(sorted(active_vgs)), expected_lvs)


def prepare_target(inspection: TargetInspection) -> None:
    """Deactivate and remove only previously verified target VGs before wipe."""
    expected = dict(inspection.expected_lvs)
    if (len(expected) != len(inspection.expected_lvs) or
            set(expected) != set(inspection.target_vgs) or
            not set(inspection.active_vgs).issubset(expected)):
        raise ValueError('Target logical-volume snapshot is missing or ambiguous')
    for vg in inspection.active_vgs:
        run(['vgchange', '--activate', 'n', '--select', f'vg_uuid={vg}'], destructive=True, timeout=30, capture=True)
    # Validate every VG before removing any of them.
    for vg in inspection.target_vgs:
        rows, errors = _report(['lvs', '--all', '--reportformat', 'json', '--select', f'vg_uuid={vg}',
                                '-o', 'vg_uuid,lv_uuid,lv_active,lv_kernel_major,lv_kernel_minor'], 'lv')
        _check_errors(errors, set())
        if any(row.get('vg_uuid') != vg or not _inactive_lv(row) for row in rows):
            raise ValueError('Target volumes did not deactivate safely')
        identities = [row.get('lv_uuid') for row in rows]
        if (any(not isinstance(lv_id, str) or not lv_id for lv_id in identities) or
                len(set(identities)) != len(identities) or set(identities) != set(expected[vg])):
            raise ValueError('Target logical-volume identities changed after deactivation')
    for vg in inspection.target_vgs:
        run(['vgremove', '--yes', '--select', f'vg_uuid={vg}'], destructive=True, timeout=30, capture=True)
