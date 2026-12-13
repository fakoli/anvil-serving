"""Kernel custody proof for an unprivileged read-only host observer."""
import os
from pathlib import Path, PurePosixPath
import re
import stat

from .container_owner import require


_PROC = Path('/proc')
_MAX_MOUNTINFO = 4 * 1024**2
_INVALID_UID = 2**32 - 1  # Linux reserves the all-ones uid_t value.
_PSEUDO_FILESYSTEMS = {'/proc': b'proc', '/sys': b'sysfs'}


def _read_proc(process_fd, name, limit):
    def open_relative(path, flags):
        return os.open(path, flags | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=process_fd)

    with open(name, 'rb', opener=open_relative) as stream:
        data = stream.read(limit + 1)
    require(0 < len(data) <= limit and data.endswith(b'\n'))
    return data


def _identity(process_fd, pid, forbidden_uids):
    raw = _read_proc(process_fd, 'stat', 16384)
    prefix, separator, fields = raw.rpartition(b') ')
    fields = fields.split()
    require(bool(separator) and prefix.startswith(str(pid).encode() + b' (')
            and len(fields) > 19 and fields[0] in {b'R', b'S', b'D', b'T', b't', b'W', b'I'}
            and fields[19].isdigit() and int(fields[19]) > 0)
    status = {}
    required = {b'Pid', b'Uid', b'CapInh', b'CapPrm', b'CapEff', b'CapBnd', b'CapAmb', b'NoNewPrivs'}
    for line in _read_proc(process_fd, 'status', 65536).splitlines():
        key, _, value = line.partition(b':')
        if key in required:
            require(key not in status)
            status[key] = value.split()
    require(set(status) == required and status[b'Pid'] == [str(pid).encode()]
            and status[b'NoNewPrivs'] == [b'1'])
    uids = status[b'Uid']
    require(len(uids) == 4 and uids == [uids[0]] * 4 and re.fullmatch(rb'[1-9][0-9]{0,9}', uids[0]) is not None)
    observer_uid = int(uids[0])
    require(observer_uid < _INVALID_UID and observer_uid not in forbidden_uids)
    for capability in (b'CapInh', b'CapPrm', b'CapEff', b'CapBnd', b'CapAmb'):
        require(len(status[capability]) == 1 and re.fullmatch(rb'0{1,32}', status[capability][0]) is not None)
    namespace = os.stat('ns/mnt', dir_fd=process_fd)
    return int(fields[19]), observer_uid, (namespace.st_dev, namespace.st_ino)


def _mount_path(raw):
    def unescape(match):
        require(match[1] is not None)
        return bytes([int(match[1], 8)])
    decoded = os.fsdecode(re.sub(rb'\\(040|011|012|134)?', unescape, raw))
    path = PurePosixPath(decoded)
    require(path.is_absolute() and str(path) == decoded and '..' not in path.parts and not decoded.startswith('//') and '\x00' not in decoded)
    return path


def _mounts(process_fd):
    lines = _read_proc(process_fd, 'mountinfo', _MAX_MOUNTINFO).splitlines()
    require(len(lines) <= 16384)
    mounts = {}
    for line in lines:
        left, separator, right = line.partition(b' - ')
        fields, filesystem = left.split(), right.split()
        require(separator and len(fields) >= 6 and len(filesystem) == 3
                and fields[0].isdigit() and fields[1].isdigit()
                and re.fullmatch(rb'[0-9]+:[0-9]+', fields[2]) is not None)
        mount_id = int(fields[0])
        require(mount_id not in mounts)
        target = _mount_path(fields[4])
        # The root of a namespace bind may be an opaque kernel identifier.
        root = _mount_path(fields[3]) if fields[3].startswith(b'/') else os.fsdecode(fields[3])
        mounts[mount_id] = (int(fields[1]), fields[2], root, target,
                            tuple(fields[5].split(b',')), filesystem[0])
    return mounts


def _overlaps(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def _path(raw):
    require(type(raw) is str and raw.startswith('/') and not raw.startswith('//') and '\x00' not in raw)
    path = PurePosixPath(raw)
    require(path != PurePosixPath('/') and str(path) == raw and '..' not in path.parts
            and len(path.parts) <= 256)
    return path


def _visible_directory(process_fd, projected_path):
    flags = os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC
    # This is the kernel's process-root link, followed intentionally once.
    descriptor = os.open('root', flags, dir_fd=process_fd)
    try:
        for part in projected_path.parts[1:]:
            child = os.open(part, flags | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        result = os.fstat(descriptor)
        return result.st_dev, result.st_ino, result.st_mode, result.st_uid, result.st_gid
    finally:
        os.close(descriptor)


def _mount_proof(process_fd, destination, source, metadata, pseudo_mounts):
    mounts = _mounts(process_fd)
    root = PurePosixPath('/')
    projected = destination.joinpath(*source.parts[1:])
    device = f'{os.major(metadata.st_dev)}:{os.minor(metadata.st_dev)}'.encode()

    def readonly_mount(target, fstype=None):
        matches = [(mount_id, entry) for mount_id, entry in mounts.items() if entry[3] == target]
        require(len(matches) == 1)
        mount_id, (parent, observed_device, observed_root, _, options, observed_type) = matches[0]
        require(observed_root == root and b'ro' in options and b'rw' not in options
                and (observed_device == device if fstype is None else observed_type == fstype))
        return mount_id, parent, observed_device.decode()

    root_mount = readonly_mount(destination)
    for mount_id, (_, observed_device, observed_root, target, _, _) in mounts.items():
        if mount_id == root_mount[0]:
            continue
        if target == projected or target.is_relative_to(projected) or (
                target != destination and target.is_relative_to(destination) and projected.is_relative_to(target)):
            require(False)
        if observed_device == device:
            require(isinstance(observed_root, PurePosixPath) and not _overlaps(observed_root, source))
    pseudo_proof = []
    for source_name, target in sorted(pseudo_mounts.items()):
        require(not _overlaps(target, destination))
        pseudo_proof.append((source_name, str(target), readonly_mount(target, _PSEUDO_FILESYSTEMS[source_name])))
    expected = metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_uid, metadata.st_gid
    require(_visible_directory(process_fd, projected) == expected)
    return root_mount, expected, tuple(pseudo_proof)


def verify_root_observer(row, mount, source, service_uid):
    """Return the bounded kernel proof, or refuse unknown or drifting custody."""
    try:
        pid, observer_id = row.get('pid'), row.get('id')
        security = row.get('security_opt')
        cap_add = row.get('cap_add')
        require(type(pid) is int and 1 < pid < 2**31
                and type(observer_id) is str and re.fullmatch(r'[0-9a-f]{64}', observer_id) is not None
                and row.get('status') == 'running' and row.get('privileged') is False
                and row.get('readonly') is True and row.get('cap_drop') == ['ALL']
                and 'cap_add' in row and (cap_add is None or (type(cap_add) is list and not cap_add))
                and type(security) is list and len(security) in {1, 2}
                and 'no-new-privileges:true' in security and set(security) <= {'no-new-privileges:true', 'label=disable'}
                and len(set(security)) == len(security) and row.get('user') == 'nobody')
        require(isinstance(source, Path))
        protected = _path(str(source))
        require(type(service_uid) is int and 0 < service_uid < _INVALID_UID and type(row.get('mounts')) is list
                and len(row['mounts']) <= 128 and row['mounts'].count(mount) == 1
                and mount.get('Type') == 'bind' and mount.get('Source') == '/' and mount.get('RW') is False)
        destination = _path(mount.get('Destination'))
        pseudo_mounts = {}
        for item in row['mounts']:
            require(type(item) is dict)
            source_name = item.get('Source')
            if source_name in _PSEUDO_FILESYSTEMS:
                require(source_name not in pseudo_mounts and item.get('Type') == 'bind' and item.get('RW') is False)
                pseudo_mounts[source_name] = _path(item.get('Destination'))
        metadata = source.lstat()
        require(stat.S_ISDIR(metadata.st_mode) and stat.S_IMODE(metadata.st_mode) == 0o700
                and metadata.st_uid in {0, service_uid}
                and metadata.st_dev == Path('/').stat().st_dev)
        fd = os.open(_PROC / str(pid), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            identity = _identity(fd, pid, {metadata.st_uid, service_uid})
            proof = _mount_proof(fd, destination, protected, metadata, pseudo_mounts)
            require(_mount_proof(fd, destination, protected, source.lstat(), pseudo_mounts) == proof)
            require(_identity(fd, pid, {metadata.st_uid, service_uid}) == identity)
        finally:
            os.close(fd)
        return {'id': observer_id, 'pid': pid, 'process': identity, 'root_mount': proof[0],
                'workflow_directory': proof[1], 'pseudo_mounts': proof[2]}
    except (AttributeError, OSError, OverflowError, TypeError):
        require(False)
