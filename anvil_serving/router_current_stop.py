"""Host-only bootstrap from one completed, acknowledged current-owner stop."""
from bisect import bisect_left
import hashlib
from copy import deepcopy
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import time
import tempfile
import tomllib

from . import router_manage as lifecycle
from .control_plane.mcp.auth_file import read_private_auth_file
from .observability.dashboard.contracts import strict_json
from .operator_config import _read_bounded
from .router.container_owner import digest, docker_identity, hex_id, require, validate
from .router.maintenance import authorization, _current_observation, _current_successor


_MAX_MOUNTINFO_BYTES = 4 * 1024**2
_OBSERVER_PSEUDO_SOURCES = {'/proc', '/sys'}
_OBSERVER_PSEUDO_FILESYSTEMS = {b'proc', b'sysfs'}


def _mountinfo():
    require(sys.platform == 'linux')
    with Path('/proc/self/mountinfo').open('rb') as stream:
        return stream.read(_MAX_MOUNTINFO_BYTES + 1)


def _host_mount_table():
    def unescape(match):
        require(match[1] is not None)
        return bytes((int(match[1], 8),))

    def mount_name(field):
        return os.fsdecode(re.sub(rb'\\(040|011|012|134)?', unescape, field))

    raw = _mountinfo()
    require(0 < len(raw) <= _MAX_MOUNTINFO_BYTES and raw.endswith(b'\n'))
    lines = raw[:-1].split(b'\n')
    require(len(lines) <= 16384)
    mounts, ids = {}, set()
    for line in lines:
        left, sep, right = line.partition(b' - ')
        fields = left.split(b' ')
        filesystem = right.split(b' ')
        require(sep and len(fields) >= 6 and all(fields) and len(filesystem) == 3 and all(filesystem)
                and all(fields[index].isdigit() for index in (0, 1))
                and re.fullmatch(rb'[0-9]+:[0-9]+', fields[2]) is not None
                and fields[0] not in ids)
        ids.add(fields[0])
        # Namespace roots may be opaque labels such as net:[4026531833].
        root, target_name = mount_name(fields[3]), mount_name(fields[4])
        target = PurePosixPath(target_name)
        require(target.is_absolute() and str(target) == target_name and '..' not in target.parts
                and '\x00' not in target_name and len(target.parts) <= 256)
        mount_id, parent_id, device = (field.decode('ascii') for field in fields[:3])
        mounts.setdefault(target, []).append((mount_id, parent_id, device, root, target_name, filesystem[0]))

    require(PurePosixPath('/') in mounts)
    return mounts, sorted(str(target) for target in mounts)


def _ordinary_bind_proof(source, mounts, targets):
    path = PurePosixPath(source)
    require(path.is_absolute())
    prefix = source + '/'
    index = bisect_left(targets, prefix)
    covering = [mounts[parent] for parent in path.parents if parent in mounts]
    if (path in mounts or (index < len(targets) and targets[index].startswith(prefix))
            or not covering or not all(len(rows) == 1 and rows[0][3] == '/' for rows in covering)):
        return None
    return tuple(rows[0] for rows in covering)


def _bind_receipt(ancestry):
    # Preserve the original five-field receipt. Filesystem type is local proof only.
    return tuple(entry[:5] for entry in ancestry)


def _ordinary_bind_sources(sources):
    """Prove path ancestry is meaningful across the policy rebase's host binds."""
    mounts, targets = _host_mount_table()
    proof = []
    for source in sorted(set(sources)):
        ancestry = _ordinary_bind_proof(source, mounts, targets)
        require(ancestry is not None)
        proof.append((source, _bind_receipt(ancestry)))
    return tuple(proof)


def _protected_policy_source(source, gid):
    """Check host directory custody without following any path component."""
    path = Path(source)
    require(path.is_absolute() and str(path) == source and '..' not in path.parts)
    lineage = []
    for parent in (path, *path.parents):
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                and (not info.st_mode & 0o022 or bool(info.st_mode & stat.S_ISVTX)))
        lineage.append((str(parent), info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid))
    info = path.lstat()
    require(info.st_uid == 0 and info.st_gid == gid and stat.S_IMODE(info.st_mode) == 0o750)
    require((info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid) == lineage[0][1:])
    return tuple(lineage)


def _policy_document(rendered, service):
    mounts = rendered['services'][service]['volumes']
    source = next(m['source'] for m in mounts if m['target'] == lifecycle.DEFAULT_INSTALLED_CONFIG)
    return tomllib.loads(_read_bounded(Path(source), max_bytes=lifecycle.MAX_ROUTER_CONFIG_BYTES).decode())


def _policy_mount_delta(old, new, service):
    """Return the one authorized pair of added or removed policy mounts."""
    from .router.config import _parse_memory_policy

    before, after = _policy_document(old, service), _policy_document(new, service)
    old_policy = before.get('router', {}).pop('memory_policy', None)
    new_policy = after.get('router', {}).pop('memory_policy', None)
    require((old_policy is None) != (new_policy is None) and before == after)
    policy = _parse_memory_policy(new_policy if new_policy is not None else old_policy)
    mounted = new if new_policy is not None else old
    unmounted = old if new_policy is not None else new
    volumes = mounted['services'][service]['volumes']
    targets = (policy.directory, policy.witness_directory)
    chosen, custody = [], []
    for target in targets:
        matches = [m for m in volumes if m.get('target') == target]
        require(len(matches) == 1)
        mount = matches[0]
        require(set(mount) <= {'type', 'source', 'target', 'read_only', 'bind'}
                and mount.get('type') == 'bind' and mount.get('read_only') is True
                and mount.get('bind', {}) in ({}, {'create_host_path': False})
                and type(mount.get('source')) is str)
        custody.append(_protected_policy_source(mount['source'], policy.reader_gid))
        chosen.append(mount)
    def overlap(left, right):
        left, right = PurePosixPath(left), PurePosixPath(right)
        return left.is_relative_to(right) or right.is_relative_to(left)
    # Compare physical ancestry as well. A host bind alias can have an
    # unrelated pathname while exposing the same protected directory.
    other_mounts = volumes + unmounted['services'][service]['volumes']
    identities = {m['source']: tuple(entry[1:3] for entry in chain)
                  for m, chain in zip(chosen, custody)}
    resolved = {source: source for source in identities}
    for mount in chosen:
        own = identities[mount['source']]
        for other in other_mounts:
            if other is mount:
                continue
            require(not overlap(mount['target'], other['target']))
            if other.get('type') != 'bind':
                continue
            source = other['source']
            require(not overlap(mount['source'], source))
            if source not in identities:
                resolved[source], ancestry = lifecycle._storage_lineage(source)
                identities[source] = tuple(entry[:2] for entry in ancestry)
            lineage = identities[source]
            require(own[0] not in lineage and lineage[0] not in own)
    mount_custody = _ordinary_bind_sources(resolved.values())
    return mounted is new, chosen, (tuple(custody), mount_custody)


def _protected_workflow_source(source, uid, gid):
    """Require the router-owned private directory and safe no-link ancestry."""
    path = Path(source)
    require(path.is_absolute() and str(path) == source and '..' not in path.parts)
    lineage = []
    for parent in (path, *path.parents):
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid in {0, uid}
                and (not info.st_mode & 0o022 or bool(info.st_mode & stat.S_ISVTX)))
        lineage.append((str(parent), info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid))
    info = path.lstat()
    require(info.st_uid == uid and info.st_gid == gid and stat.S_IMODE(info.st_mode) == 0o700
            and (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid) == lineage[0][1:])
    return tuple(lineage)


def _workflow_service_identity(user):
    # Require a fixed non-root numeric identity before inspecting host paths.
    require(type(user) is str and re.fullmatch(r'[1-9][0-9]{0,9}:[1-9][0-9]{0,9}', user) is not None)
    uid, gid = map(int, user.split(':'))
    require(max(uid, gid) < 2**32 - 1)
    return uid, gid


def _workflow_mount_delta(old, new, service):
    """Bind one workflow-only settings delta to exact protected host mounts."""
    from .router.config import _parse_memory_policy

    before, after = _policy_document(old, service), _policy_document(new, service)
    old_raw, new_raw = before['router']['memory_policy'], after['router']['memory_policy']
    old_policy, new_policy = _parse_memory_policy(old_raw), _parse_memory_policy(new_raw)
    for document in (before, after):
        document['router']['memory_policy'].pop('workflow_directory', None)
        document['router']['memory_policy'].pop('bot_workflows', None)
    require(before == after and (old_policy.workflow_directory != new_policy.workflow_directory
            or old_policy.bot_workflows != new_policy.bot_workflows))
    old_path, new_path = old_policy.workflow_directory, new_policy.workflow_directory
    require(old_path is None or new_path is None or old_path == new_path)
    old_service, new_service = old['services'][service], new['services'][service]
    user = old_service.get('user')
    uid, gid = _workflow_service_identity(user)
    require(new_service.get('user') == user)
    old_mounts, new_mounts = old_service['volumes'], new_service['volumes']

    def mount(volumes, target, *, readonly):
        matches = [item for item in volumes if item.get('target') == target]
        require(len(matches) == 1)
        item = matches[0]
        require(set(item) <= {'type', 'source', 'target', 'read_only', 'bind'}
                and item.get('type') == 'bind' and item.get('read_only', False) is readonly
                and (item.get('bind', {}) in ({}, {'create_host_path': False}) if readonly
                     else type(item.get('bind')) is dict and set(item['bind']) == {'create_host_path'}
                          and item['bind']['create_host_path'] is False)
                and type(item.get('source')) is str)
        return item

    chosen, custody = [], []
    for target in (old_policy.directory, old_policy.witness_directory):
        first, second = mount(old_mounts, target, readonly=True), mount(new_mounts, target, readonly=True)
        require(first == second)
        chosen.append(first)
        custody.append(_protected_policy_source(first['source'], old_policy.reader_gid))
    workflow_target = old_path or new_path
    require(workflow_target is not None)
    selected = mount(old_mounts if old_path is not None else new_mounts, workflow_target, readonly=False)
    if old_path is not None and new_path is not None:
        require(mount(new_mounts, new_path, readonly=False) == selected)
    chosen.append(selected)
    custody.append(_protected_workflow_source(selected['source'], uid, gid))

    def overlap(left, right):
        left, right = PurePosixPath(left), PurePosixPath(right)
        return left.is_relative_to(right) or right.is_relative_to(left)

    identities = {item['source']: tuple(entry[1:3] for entry in chain)
                  for item, chain in zip(chosen, custody)}
    require(len(identities) == len(chosen))
    resolved = {source: source for source in identities}
    for item in chosen:
        own = identities[item['source']]
        for other in old_mounts + new_mounts:
            if other == item:
                continue
            require(not overlap(item['target'], other['target']))
            if other.get('type') != 'bind':
                continue
            source = other['source']
            require(not overlap(item['source'], source))
            if source not in identities:
                resolved[source], ancestry = lifecycle._storage_lineage(source)
                identities[source] = tuple(entry[:2] for entry in ancestry)
            lineage = identities[source]
            require(own[0] not in lineage and lineage[0] not in own)
    proof = _ordinary_bind_sources(resolved.values())
    changed_mounts = [selected] if (old_path is None) != (new_path is None) else []
    return old_path is None, changed_mounts, (tuple(custody), proof)


def _disjoint_workflow_mount_proof(source, lineage, workflow_lineage, workflow_mounts, mounts, targets):
    """Prove the covering filesystem and all nested mounts cannot alias workflow storage."""
    def device(entry):
        return tuple(map(int, entry[2].split(':')))

    def stat_device(entries):
        return os.major(entries[0][0]), os.minor(entries[0][0])

    workflow_device = stat_device(workflow_lineage)
    require(device(workflow_mounts[0]) == workflow_device)
    path = PurePosixPath(source)
    covering = next((mounts[parent] for parent in (path, *path.parents) if parent in mounts), None)
    require(bool(covering))
    require(stat_device(lineage) in {device(entry) for entry in covering})
    intersecting = list(covering)
    prefix = source + '/'
    for index in range(bisect_left(targets, prefix), len(targets)):
        target = targets[index]
        if not target.startswith(prefix):
            break
        intersecting.extend(mounts[PurePosixPath(target)])
    require(all(device(entry) != workflow_device for entry in intersecting))
    return tuple(intersecting)


def _workflow_writer_roster(source, *, _run, execution_env, allowed_id=None, allowed_target=None,
                            service_uid=None):
    """Reject other active writers or unproven access to a private workflow directory."""
    def read(argv):
        result = _run(argv, capture_output=True, text=True, encoding='utf-8', timeout=10, env=execution_env)
        require(result.returncode == 0 and len(result.stdout or '') <= lifecycle.MAX_COMPOSE_FILE_BYTES)
        return result.stdout or ''

    def container_ids():
        result = read(['docker', 'ps', '--all', '--quiet', '--no-trunc']).split()
        require(len(result) <= 1024 and len(set(result)) == len(result)
                and all(re.fullmatch('[a-f0-9]{64}', item) for item in result))
        return sorted(result)

    projection = ('{"id":{{json .Id}},"status":{{json .State.Status}},'
                  '"mounts":{{json .Mounts}},"pid":{{json .State.Pid}},'
                  '"privileged":{{json .HostConfig.Privileged}},'
                  '"readonly":{{json .HostConfig.ReadonlyRootfs}},'
                  '"cap_drop":{{json .HostConfig.CapDrop}},"cap_add":{{json .HostConfig.CapAdd}},'
                  '"security_opt":{{json .HostConfig.SecurityOpt}},'
                  '"user":{{json .Config.User}}}')

    def inspect(ids):
        result = read(['docker', 'inspect', '--format', projection, *ids]) if ids else ''
        return [strict_json(line.encode()) for line in result.splitlines()]

    ids = container_ids()
    rows = inspect(ids)
    require(len(rows) == len(ids) and all(type(row) is dict for row in rows)
            and {row.get('id') for row in rows} == set(ids))
    resolved, protected = lifecycle._storage_lineage(source)
    observed = {}
    observers = []
    allowed_count = 0
    for row_index, row in enumerate(rows):
        status = row.get('status')
        require(status in {'created', 'exited', 'dead', 'running', 'paused', 'restarting', 'removing'}
                and type(row.get('mounts')) is list)
        if status in {'created', 'exited', 'dead'}:
            continue
        root_bind_index = None
        has_pseudo_bind = False
        for mount_index, mount in enumerate(row['mounts']):
            require(type(mount) is dict and type(mount.get('RW')) is bool)
            if mount.get('Type') == 'tmpfs':
                continue
            physical = mount.get('Source')
            require(type(physical) is str and Path(physical).is_absolute() and '..' not in Path(physical).parts)
            readonly_bind = mount.get('Type') == 'bind' and mount['RW'] is False
            if physical == '/' and readonly_bind:
                require(root_bind_index is None)
                root_bind_index = mount_index
                continue
            if physical in _OBSERVER_PSEUDO_SOURCES:
                require(readonly_bind)
                has_pseudo_bind = True
                continue
            candidate, lineage = lifecycle._storage_lineage(physical)
            require(physical not in observed or observed[physical] == (candidate, lineage))
            observed[physical] = (candidate, lineage)
            overlap = (Path(candidate).is_relative_to(resolved) or Path(resolved).is_relative_to(candidate)
                       or lineage[0] in protected or protected[0] in lineage)
            if overlap:
                require(row['id'] == allowed_id and allowed_target is not None
                        and mount.get('Type') == 'bind' and physical == candidate == resolved
                        and mount.get('Destination') == allowed_target and mount['RW'] is True)
                allowed_count += 1
        require(root_bind_index is not None or not has_pseudo_bind)
        if root_bind_index is not None:
            observers.append((row_index, root_bind_index))
    if allowed_id is not None and allowed_target is not None:
        require(allowed_count == 1)

    def observer_proofs(containers):
        if not observers:
            return ()
        from .router.workflow_observer import verify_root_observer

        path = Path(resolved)
        uid = service_uid
        if uid is None or allowed_id is not None:
            actual_uid = path.stat().st_uid
            require(uid is None or uid == actual_uid)
            uid = actual_uid
        require(type(uid) is int and uid > 0)
        return tuple(verify_root_observer(containers[i], containers[i]['mounts'][j], path, uid)
                     for i, j in observers)

    def mount_proofs():
        mounts, targets = _host_mount_table()
        workflow_mounts = _ordinary_bind_proof(resolved, mounts, targets)
        require(workflow_mounts is not None)
        checked = []
        for physical, (candidate, lineage) in observed.items():
            ancestry = _ordinary_bind_proof(candidate, mounts, targets)
            if ancestry is None:
                ancestry = _disjoint_workflow_mount_proof(candidate, lineage, protected, workflow_mounts, mounts, targets)
            # Check the original spelling too: proc links can resolve onto an ordinary filesystem.
            original = PurePosixPath('/', *PurePosixPath(physical).parts[1:])
            original_mounts = ()
            if original != PurePosixPath(candidate):
                original_mounts = tuple(entry for target in (original, *original.parents)
                                        for entry in mounts.get(target, ()))
            require(all(entry[5] not in _OBSERVER_PSEUDO_FILESYSTEMS for entry in (*ancestry, *original_mounts)))
            checked.append((ancestry, original_mounts))
        return workflow_mounts, tuple(checked)

    observer_proof = observer_proofs(rows)
    mount_proof = mount_proofs()
    require(container_ids() == ids)
    after = inspect(ids)
    require(after == rows and observer_proofs(after) == observer_proof)
    require(lifecycle._storage_lineage(source) == (resolved, protected)
            and all(lifecycle._storage_lineage(path) == value for path, value in observed.items()))
    require(mount_proofs() == mount_proof)
    proof = {'writer': allowed_id, 'lineage': (resolved, protected),
             'mount_proof': ((resolved, _bind_receipt(mount_proof[0])),)}
    if observer_proof:
        proof['observers'] = observer_proof
    return proof


def completed_receipt(path, stopped=None):
    receipt = strict_json(read_private_auth_file(path, max_bytes=32768))
    require(type(receipt) is dict and set(receipt) == {'schema', 'authorization', 'preview',
        'acknowledged_at', 'stopped', 'death_sha256', 'local_frontier', 'remote_memory_terminal',
        'legacy_receipt_sha256', 'drained'} and receipt['schema'] == 'router-current-stop/v1'
        and receipt['local_frontier'] == 'instrumented-quiesced'
        and receipt['remote_memory_terminal'] == 'UNKNOWN' and receipt['drained'] is False
        and type(receipt['acknowledged_at']) is int
        and 0 < receipt['acknowledged_at'] <= int(time.time()))
    auth = authorization(receipt['authorization'], at=receipt['acknowledged_at'])
    require(auth['phase'] == 'current-instrumented-stop'
        and receipt['legacy_receipt_sha256'] == auth['legacy_receipt_sha256'])
    hex_id(receipt['death_sha256'])
    preview = receipt['preview']
    fields = {'schema', 'incarnation', 'native', 'compose_path', 'compose_sha256', 'successor',
              'local_frontier', 'remote_memory_terminal', 'drained'}
    require(type(preview) is dict and set(preview) in (fields, fields | {'environment'})
        and preview['schema'] == 'router-current-stop-preview/v1'
        and digest(preview) == auth['preview_sha256'] and preview['successor'] == auth['successor']
        and all(preview[k] == receipt[k] for k in ('local_frontier', 'remote_memory_terminal', 'drained')))
    old = Path(preview['compose_path'])
    require(old.is_absolute() and '..' not in old.parts)
    hex_id(preview['compose_sha256'])
    recorded_stop = docker_identity(receipt['stopped'], stopped=True)
    if stopped is not None:
        docker_identity(stopped, stopped=True)
        require(recorded_stop == stopped)
    require(all(recorded_stop[k] == v for k, v in docker_identity(preview['incarnation']).items()))
    _current_observation(preview['native'], auth, preview['incarnation'], at=receipt['acknowledged_at'])
    return receipt


def _snapshot(path, compose, service, container, stopped, *, _run, env_file, execution_env,
              rollback_to_predecessor=False, running_incarnation=None):
    receipt = completed_receipt(path, stopped)
    preview, auth = receipt['preview'], receipt['authorization']
    successor = auth['successor']
    require(service == lifecycle.DEFAULT_SERVICE and container == lifecycle.DEFAULT_CONTAINER)
    if rollback_to_predecessor:
        target = {'compose': preview['compose_path'], 'image_id': stopped['image_id'],
                  'configuration_revision': auth['expected_configuration_revision'],
                  'compose_sha256': preview['compose_sha256']}
        require(compose == target['compose'])
        expected_compose_sha256 = preview['compose_sha256']
    else:
        target = successor
        require(compose == target['compose'])
        expected_compose_sha256 = target['compose_sha256']
    environment = preview.get('environment')
    if environment is None:
        require(env_file is None)
    else:
        require(type(environment) is dict and set(environment) == {'file', 'sha256'}
            and type(environment['file']) is str and Path(environment['file']).is_absolute()
            and '..' not in Path(environment['file']).parts and env_file == environment['file'])
        hex_id(environment['sha256'])
        require(hashlib.sha256(read_private_auth_file(env_file, max_bytes=65536)).hexdigest() == environment['sha256'])
    for target_path, expected_digest in ((preview['compose_path'], preview['compose_sha256']),
                                         (compose, expected_compose_sha256)):
        require(hashlib.sha256(read_private_auth_file(target_path, max_bytes=2*1024**2)).hexdigest()
                == expected_digest)
    def read(argv):
        result = _run(argv, capture_output=True, text=True, timeout=10, env=execution_env)
        require(result.returncode == 0 and len(result.stdout or '') <= lifecycle.MAX_COMPOSE_FILE_BYTES)
        return result.stdout or ''
    candidate = _current_successor(target, preview['incarnation'], _run=_run)
    if running_incarnation is None:
        old = lifecycle._offline_compose_roster(preview['compose_path'], service, container, _run=_run,
            env_file=env_file, execution_env=execution_env, _metadata_only=True, _owner_state_only=True)
    else:
        prior_target = {'compose': preview['compose_path'], 'image_id': stopped['image_id'],
                        'configuration_revision': auth['expected_configuration_revision']}
        old_rendered = _current_successor(prior_target, preview['incarnation'], _run=_run)
        old_mounts = old_rendered['services'][service]['volumes']
        old_config = next(m for m in old_mounts if m['target'] == lifecycle.DEFAULT_INSTALLED_CONFIG)
        old_scope = lifecycle._owner_storage_scope(old_rendered, old_mounts, old_config, {}, read)
        old = {'rendered': old_rendered, 'owner_storage': old_scope}
    require(old['owner_storage']['configuration_revision'] == auth['expected_configuration_revision'])
    if rollback_to_predecessor:
        require(candidate == old['rendered'] and target['image_id'] == stopped['image_id'])
    selected = candidate['services'][service]
    # Config aliases are declared mounts of the same old/new file. Preserve
    # their exact destinations and every other runtime/mount declaration.
    def normalized(rendered):
        result = deepcopy(rendered)
        # The exact successor image is independently pinned by _current_successor.
        result['services'][service]['image'] = '<acknowledged-router-image>'
        mounts = result['services'][service]['volumes']
        source = next(m['source'] for m in mounts if m['target'] == lifecycle.DEFAULT_INSTALLED_CONFIG)
        aliases = [m for m in mounts if m.get('type') == 'bind'
                   and m.get('read_only') is True and m['source'] == source]
        require(1 <= len(aliases) <= 2 and len({m['target'] for m in aliases}) == len(aliases))
        for mount in mounts:
            if mount.get('type') == 'bind' and mount.get('read_only') is True and mount['source'] == source:
                mount['source'] = '<acknowledged-router-config>'
        return result
    normalized_old, normalized_candidate = normalized(old['rendered']), normalized(candidate)
    old_policy = _policy_document(old['rendered'], service).get('router', {}).get('memory_policy')
    new_policy = _policy_document(candidate, service).get('router', {}).get('memory_policy')
    policy_custody = None
    if old_policy != new_policy or normalized_candidate != normalized_old:
        if old_policy is not None and new_policy is not None:
            # Workflow changes are a distinct stopped configuration migration;
            # the image must already have been rolled out separately.
            from .router.config import _parse_memory_policy
            require(target['image_id'] == stopped['image_id'])
            added, policy_mounts, policy_custody = _workflow_mount_delta(old['rendered'], candidate, service)
            workflow_source = policy_custody[0][-1][0][0]
            allowed_id = running_incarnation['container_id'] if running_incarnation is not None else None
            allowed_target = _parse_memory_policy(new_policy).workflow_directory if allowed_id is not None else None
            roster = _workflow_writer_roster(workflow_source, _run=_run, execution_env=execution_env,
                                             allowed_id=allowed_id, allowed_target=allowed_target,
                                             service_uid=_workflow_service_identity(selected.get('user'))[0])
            policy_custody = (*policy_custody, roster)
        else:
            added, policy_mounts, policy_custody = _policy_mount_delta(old['rendered'], candidate, service)
        normalized_side = normalized_candidate if added else normalized_old
        target_mounts = normalized_side['services'][service]['volumes']
        for mount in policy_mounts:
            target_mounts.remove(mount)
    require(normalized_candidate == normalized_old)
    mounts = selected['volumes']
    config = next(m for m in mounts if m['target'] == lifecycle.DEFAULT_INSTALLED_CONFIG)
    scope = lifecycle._owner_storage_scope(candidate, mounts, config, {}, read)
    require(scope['configuration_revision'] == target['configuration_revision']
        and all(scope[k] == old['owner_storage'][k] for k in ('sources', 'directories', 'lineages')))
    if policy_custody is not None:
        scope = {**scope, 'policy_custody': policy_custody}
    from .router.config import _parse_server_config
    def settings(rendered):
        source = next(m['source'] for m in rendered['services'][service]['volumes']
                      if m['target'] == lifecycle.DEFAULT_INSTALLED_CONFIG)
        return _parse_server_config(tomllib.loads(_read_bounded(Path(source),
            max_bytes=lifecycle.MAX_ROUTER_CONFIG_BYTES).decode()), source, container_paths=True)
    before, after = settings(old['rendered']), settings(candidate)
    require(before.router_owner_backend == after.router_owner_backend == 'managed-container'
        and all(getattr(before, k) == getattr(after, k) for k in ('api_keys_path', 'admission_state_path',
            'router_owner_id', 'router_owner_roster', 'usage_domain_id')))
    if running_incarnation is None:
        require(lifecycle._container_incarnation(container, _run=_run, stopped=True) == stopped)
    else:
        active = lifecycle._offline_compose_roster(compose, service, container, _run=_run,
            env_file=env_file, execution_env=execution_env, live_target=True, _owner_state_only=True)
        require(active['target'] is not None
            and all(active['target'].get(k) == running_incarnation[k] for k in
                ('container_id', 'image_id', 'started_at', 'restart_count', 'compose_project', 'compose_service'))
            and all(active['owner_storage'][k] == scope[k] for k in ('sources', 'directories', 'lineages'))
            and lifecycle._container_incarnation(container, _run=_run) == running_incarnation)
    return receipt, old, candidate, scope


def require_successor(path, compose, service, container, stopped, *, _run, env_file=None, execution_env=None):
    """Read-only native proof and host CAS; never mint or rewrite custody."""
    def snapshot():
        return _snapshot(path, compose, service, container, stopped, _run=_run,
                         env_file=env_file, execution_env=execution_env)
    before = snapshot()
    receipt = before[0]
    preview, auth = receipt['preview'], receipt['authorization']
    if auth['successor']['image_id'] != stopped['image_id']:
        # An image update is bounded to unchanged config bytes. Probe the exact
        # new image with the old bind sources so generic incumbent custody stays
        # strict; the actual successor's source relocation is separately bound.
        # The predecessor image need not understand a store schema upgraded
        # under the acknowledged stop. The exact selected successor must read
        # the durable death proof through this same old-config probe instead.
        require(auth['successor']['configuration_revision'] == auth['expected_configuration_revision'])
        probe = strict_json(read_private_auth_file(preview['compose_path'], max_bytes=2*1024**2))
        probe['services'][service]['image'] = before[2]['services'][service]['image']
        from .router.maintenance import _publish
        with tempfile.TemporaryDirectory(prefix='anvil-router-successor-probe-') as directory:
            probe_path = Path(directory) / 'compose.json'
            _publish(probe_path, probe)
            _verify_unconsumed_death(receipt, stopped, _run=_run, service=service, container=container,
                env_file=env_file, execution_env=execution_env, compose=str(probe_path))
            lifecycle.require_router_offline(str(probe_path), service, container=container, _run=_run,
                env_file=env_file, execution_env=execution_env)
    else:
        _verify_unconsumed_death(receipt, stopped, _run=_run, service=service, container=container,
            env_file=env_file, execution_env=execution_env)
    require(snapshot() == before)
    return receipt


def _verify_unconsumed_death(receipt, stopped, *, _run, service, container, env_file,
                             execution_env, compose=None, verify_startup=True):
    preview, auth = receipt['preview'], receipt['authorization']
    native = preview['native']
    marker = {'schema': 'router-current-stop-permission/v1', 'authorization': auth,
              'native_sha256': digest(native)}
    # For an image successor this helper runs under the byte-pinned old-config
    # probe, so its KeyStore supports any acknowledged offline schema migration
    # while every durable path remains the predecessor's exact mount declaration.
    code = ("import json;from pathlib import Path;"
        "from anvil_serving.router.config import load_server_config;"
        "from anvil_serving.router.keys import KeyStore,_private_json;"
        "from anvil_serving.router.container_owner import binding,closure,digest,location,require,validate;"
        "from anvil_serving.router_manage import DEFAULT_INSTALLED_CONFIG,_offline_router_start;"
        "settings=load_server_config(DEFAULT_INSTALLED_CONFIG);store=KeyStore(settings.api_keys_path)\n"
        "with store._offline_custody(settings,allow_retained=True):\n"
        f" record=validate(_private_json(location(store,{native['observation']['run_id']!r})))\n"
        f" marker=_private_json(Path(str(store.path)+'.maintenance-current-stops')/({auth['operation_id']!r}+'.json'))\n"
        f" require(marker=={marker!r} and binding(store)=={native['observation']['store_binding']!r})\n"
        f" require(closure(store)['closure']=={native['observation']['closure']!r})\n"
        " require(record['death']['closure_sha256']==digest(closure(store)))\n"
        + ("_offline_router_start()\n" if verify_startup else "") + "print(json.dumps(record))\n")
    record = validate(lifecycle._offline_compose_run(compose or preview['compose_path'], service, container, code,
        _run=_run, env_file=env_file, execution_env=execution_env, _owner_state_only=True))
    require(record['phase'] == 'ready' and record['anchor'] == native['record']['anchor']
        and record['death']['stopped'] == stopped and digest(record['death']) == receipt['death_sha256']
        and record['death']['closure_generation'] == native['observation']['closure']['generation']
        and record['death']['closure_consumed'] is False)


def require_predecessor(path, compose, service, container, stopped, *, _run, env_file=None,
                        execution_env=None):
    """Validate and select only the byte-pinned predecessor as an explicit rollback."""
    before = _snapshot(path, compose, service, container, stopped, _run=_run,
        env_file=env_file, execution_env=execution_env, rollback_to_predecessor=True)
    receipt = before[0]
    _verify_unconsumed_death(receipt, stopped, _run=_run, service=service, container=container,
        env_file=env_file, execution_env=execution_env)
    lifecycle.require_router_offline(compose, service, container=container, _run=_run,
        env_file=env_file, execution_env=execution_env)
    require(_snapshot(path, compose, service, container, stopped, _run=_run,
        env_file=env_file, execution_env=execution_env, rollback_to_predecessor=True) == before)
    return receipt


def _running_successor_code(receipt, docker):
    """Return a bounded native readback for an already-started exact successor."""
    native = receipt['preview']['native']
    auth = receipt['authorization']
    old_record = native['record']
    old_closure = {'schema': 'router-admission/v1', 'owner_id': native['observation']['owner_id'],
                   'closure': native['observation']['closure']}
    marker = {'schema': 'router-current-stop-permission/v1', 'authorization': auth,
              'native_sha256': digest(native)}
    return ("import json,os;from pathlib import Path;"
        "from anvil_serving.router.config import load_server_config;"
        "from anvil_serving.router.keys import KeyStore,_private_json;"
        "from anvil_serving.router.usage_store import UsageStore;"
        "from anvil_serving.router.container_owner import binding,closure,digest,live_record,live_writer,location,require,validate;"
        "from anvil_serving.router_manage import DEFAULT_INSTALLED_CONFIG,_transition_request;"
        "settings=load_server_config(DEFAULT_INSTALLED_CONFIG);store=KeyStore(settings.api_keys_path);"
        "usage=UsageStore(store);usage.owner_config=settings\n"
        "with live_writer(store):\n"
        f" proposed=live_record(usage,{docker!r})\n"
        f" prior=validate(_private_json(location(store,{old_record['anchor']['run_id']!r})))\n"
        f" marker=_private_json(Path(str(store.path)+'.maintenance-current-stops')/({auth['operation_id']!r}+'.json'))\n"
        f" require(marker=={marker!r} and binding(store)=={native['observation']['store_binding']!r})\n"
        f" require(prior['phase']=='transferred' and prior['anchor']=={old_record['anchor']!r})\n"
        f" require(digest(prior['death'])=={receipt['death_sha256']!r} and prior['death']['stopped']=={receipt['stopped']!r})\n"
        f" require(prior['death']['closure_sha256']==digest({old_closure!r}) and prior['death']['closure_generation']=={native['observation']['closure']['generation']!r} and prior['death']['closure_consumed'] is False)\n"
        " current=closure(store)['closure']\n"
        " require(type(current) is dict and current['consumed'] is False)\n"
        " token=os.environ.get(settings.auth_env or '', '')\n"
        " require(bool(token))\n"
        " status=_transition_request('status',scope='router',router_url='http://127.0.0.1:8000',env={'ANVIL_ROUTER_TOKEN':token}).get('result',{})\n"
        " expected_counts={'chat','purpose','audio','memory','media','internal','delivery','maintenance'}\n"
        " counts=status.get('counts')\n"
        " require(status.get('state')=='quiesced' and status.get('durable') is True and status.get('cutover_pending') is False and status.get('generation')==current['generation'] and status.get('configuration_revision')==current['configuration_revision'] and status.get('roster_revision')==current['roster_revision'])\n"
        " require(type(counts) is dict and set(counts)==expected_counts and all(type(value) is int and value==0 for value in counts.values()))\n"
        " transfer=prior['transfer']\n"
        " require(transfer=={'successor_run_id':proposed['anchor']['run_id'],'successor_roster_revision':proposed['anchor']['roster_revision'],'successor_configuration_revision':proposed['anchor']['configuration_revision'],'successor_generation':current['generation']})\n"
        " require(current['generation']==(prior['death']['closure_generation'] or 0)+1 and current['roster_revision']==proposed['anchor']['roster_revision'] and current['configuration_revision']==proposed['anchor']['configuration_revision'])\n"
        " path=location(store,proposed['anchor']['run_id'])\n"
        " existing=validate(_private_json(path)) if os.path.lexists(path) else None\n"
        " phase='absent' if existing is None else existing['phase']\n"
        " require(phase in {'absent','live-pending','live'} and (existing is None or existing['anchor']==proposed['anchor']))\n"
        " print(json.dumps({'ok':True,'phase':phase,'run_id':proposed['anchor']['run_id']}),flush=True)\n")


def _verify_running_successor(receipt, incarnation, *, _run, env_file, execution_env,
                              require_live_anchor=False):
    code = _running_successor_code(receipt, incarnation)
    result = _run(['docker', 'exec', incarnation['container_id'], 'python', '-c', code],
                  capture_output=True, text=True, encoding='utf-8', timeout=15, env=execution_env)
    require(result.returncode == 0 and len(result.stdout or '') <= 1024)
    value = strict_json((result.stdout or '').encode())
    require(type(value) is dict and set(value) == {'ok', 'phase', 'run_id'} and value['ok'] is True
            and value['phase'] in {'absent', 'live-pending', 'live'}
            and (not require_live_anchor or value['phase'] == 'live'))
    from .router.usage_store import _uuid
    _uuid(value['run_id'])
    return value


def require_running_successor(path, compose, service, container, *, _run, env_file=None,
                             execution_env=None, require_live_anchor=False):
    """Validate an already-running exact successor without stopping or recreating it."""
    receipt = completed_receipt(path)
    stopped = receipt['stopped']
    auth = receipt['authorization']
    require(compose == auth['successor']['compose'] and service == lifecycle.DEFAULT_SERVICE
            and container == lifecycle.DEFAULT_CONTAINER)
    before_incarnation = lifecycle._container_incarnation(container, _run=_run)
    require(before_incarnation['image_id'] == auth['successor']['image_id'])
    before = _snapshot(path, compose, service, container, stopped, _run=_run,
        env_file=env_file, execution_env=execution_env, running_incarnation=before_incarnation)
    proof = _verify_running_successor(receipt, before_incarnation, _run=_run,
        env_file=env_file, execution_env=execution_env, require_live_anchor=require_live_anchor)
    require(_snapshot(path, compose, service, container, stopped, _run=_run,
        env_file=env_file, execution_env=execution_env, running_incarnation=before_incarnation) == before)
    return {'receipt': receipt, 'incarnation': before_incarnation, **proof}
