"""Resumable deployment of original pinned files, never inference scratch.

The managed .part files contain only bytes of original checkpoints. No HF hub
cache, model conversion, derived weights, JIT output or RAM disk is created.
Offline verification performs reads only and takes no on-disk lock.
"""
import contextlib
import ctypes
import hashlib
import os
from pathlib import Path
import shutil
import stat
import sys
import time
from urllib.parse import urljoin, urlsplit

from filelock import FileLock, Timeout as LockTimeout
import httpx

from .manifest import SetupError, load_manifest
from .origin import apply_origin, select_origin

CHUNK = 1024 * 1024
MODEL_MARGIN_BYTES = 5 * 1024 ** 3
PARTS = '.opendirector-downloads'


def _cancel(cancelled):
    if cancelled and cancelled():
        raise SetupError('cancelled')


def _emit(progress, **value):
    if progress:
        progress(value)


def _root(path):
    path = Path(os.path.abspath(path))
    _safe(path)
    return path


def _safe(path):
    """Reject links/reparse points, including existing ancestors of new files."""
    for part in (*reversed(path.parents), path):
        try:
            facts = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(facts.st_mode) or getattr(facts, 'st_file_attributes', 0) & 0x400:
            raise SetupError('unsafe_path')
        if part != path and not stat.S_ISDIR(facts.st_mode):
            raise SetupError('unsafe_path')
        if part == path and not (stat.S_ISREG(facts.st_mode) or stat.S_ISDIR(facts.st_mode)):
            raise SetupError('unsafe_path')
        if stat.S_ISREG(facts.st_mode) and facts.st_nlink != 1:
            raise SetupError('unsafe_path')


def _target(root, relative):
    path = root.joinpath(*relative.split('/'))
    if not path.is_relative_to(root):
        raise SetupError('unsafe_path')
    _safe(path)
    return path


def _part(root, item):
    return _target(root, PARTS + '/' + hashlib.sha256(item.path.encode()).hexdigest() + '.part')


def _size(path):
    _safe(path)
    if not path.exists():
        return 0
    if not path.is_file():
        raise SetupError('unsafe_path')
    return path.stat().st_size


def _existing_volume_parent(root):
    probe = root
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            raise SetupError('unavailable_volume')
        probe = parent
    return probe


def _free(root):
    return shutil.disk_usage(_existing_volume_parent(root)).free


def plan_install(destination, *, manifest=None, reserve_bytes=MODEL_MARGIN_BYTES):
    """Fast space estimate; same-sized existing files remain unverified."""
    manifest, root = manifest or load_manifest(), _root(destination)
    existing = partial = 0
    for item in manifest.files:
        path = _target(root, item.path)
        if path.exists():
            if _size(path) != item.size:
                raise SetupError('existing_file_invalid', file=item.path)
            existing += item.size
        else:
            partial += min(_size(_part(root, item)), item.size)
    remaining = manifest.total_bytes - existing - partial
    free = _free(root)
    return {'verified': False, 'manifestSha256': manifest.sha256, 'files': len(manifest.files),
            'totalBytes': manifest.total_bytes, 'existingCandidateBytes': existing,
            'partialBytes': partial, 'remainingBytes': remaining, 'reserveBytes': reserve_bytes,
            'requiredFreeBytes': remaining + reserve_bytes, 'freeBytes': free,
            'enoughSpace': free >= remaining + reserve_bytes}


@contextlib.contextmanager
def _open(path, mode):
    _safe(path)
    flags = os.O_RDONLY if mode == 'rb' else os.O_WRONLY | os.O_CREAT
    if mode == 'ab':
        flags |= os.O_APPEND
    flags |= getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        actual, named = os.fstat(descriptor), path.lstat()
        if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                or (actual.st_dev, actual.st_ino) != (named.st_dev, named.st_ino)):
            raise SetupError('unsafe_path')
        # Truncate only after validating the opened descriptor, never a link.
        if mode == 'wb':
            os.ftruncate(descriptor, 0)
        with os.fdopen(descriptor, mode, buffering=0) as stream:
            descriptor = None
            yield stream
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _verify(path, item, *, progress=None, cancelled=None, completed=0, total=0):
    if _size(path) != item.size:
        return False
    digest, count, announced = item.hasher(), 0, 0
    with _open(path, 'rb') as stream:
        while chunk := stream.read(CHUNK):
            _cancel(cancelled)
            count += len(chunk)
            if count > item.size:
                return False
            digest.update(chunk)
            now = time.monotonic()
            if now - announced >= .25:
                _emit(progress, phase='verifying', file=item.path, fileBytes=count,
                      completedBytes=completed, totalBytes=total)
                announced = now
    return count == item.size and digest.hexdigest() == item.digest


def validate_offline(destination, *, manifest=None, progress=None, cancelled=None):
    """Read-only import validation; caller records/activates the verified root."""
    manifest, root = manifest or load_manifest(), _root(destination)
    completed = 0
    for item in manifest.files:
        _cancel(cancelled)
        path = _target(root, item.path)
        if not path.exists():
            raise SetupError('model_file_missing', file=item.path)
        if not _verify(path, item, progress=progress, cancelled=cancelled,
                       completed=completed, total=manifest.total_bytes):
            raise SetupError('model_file_invalid', file=item.path)
        completed += item.size
        _emit(progress, phase='verified', file=item.path, fileBytes=item.size,
              completedBytes=completed, totalBytes=manifest.total_bytes)
    return {'verified': True, 'manifestSha256': manifest.sha256,
            'files': len(manifest.files), 'totalBytes': manifest.total_bytes}


def _trusted_url(url):
    value = urlsplit(url)
    host = value.hostname or ''
    if (value.scheme != 'https' or value.username or value.password or value.fragment
            or value.port not in {None, 443}
            or not (host == 'huggingface.co' or host.endswith('.huggingface.co')
                    or host == 'hf.co' or host.endswith('.hf.co')
                    or host == 'hf-mirror.com' or host.endswith('.hf-mirror.com'))):
        raise SetupError('download_redirect_rejected')
    return host


@contextlib.contextmanager
def _response(client, url, offset, token):
    # CDN locations may be signed. Never echo or persist them, and never send
    # the Hugging Face credential to a redirected CDN origin.
    for _ in range(6):
        host = _trusted_url(url)
        headers = {'Accept-Encoding': 'identity'}
        if offset:
            headers['Range'] = f'bytes={offset}-'
        if token and host == 'huggingface.co':
            headers['Authorization'] = 'Bearer ' + token
        with client.stream('GET', url, headers=headers) as response:
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get('location')
                if not location:
                    raise SetupError('download_redirect_rejected')
                url = urljoin(url, location)
                continue
            yield response
            return
    raise SetupError('download_redirect_rejected')


def _publish(partial, target):
    _safe(partial)
    _safe(target)
    if target.exists():
        raise SetupError('destination_changed')
    # Windows rename is atomic and refuses an existing destination. Linux's
    # NOREPLACE avoids both overwrite races and a link/unlink crash window.
    if os.name == 'nt':
        os.rename(partial, target)
    elif sys.platform.startswith('linux'):
        rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
        if rename is None:
            raise SetupError('atomic_publish_unavailable')
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(partial), -100, os.fsencode(target), 1):
            raise OSError(ctypes.get_errno(), 'atomic publication failed')
    else:
        raise SetupError('atomic_publish_unavailable')


def _download_file(client, root, item, *, progress, cancelled, completed, total, token, reserve_bytes):
    target, partial = _target(root, item.path), _part(root, item)
    offset = _size(partial)
    if offset >= item.size:
        if offset == item.size and _verify(partial, item, cancelled=cancelled):
            target.parent.mkdir(parents=True, exist_ok=True)
            _publish(partial, target)
            return
        # This is our deployment partial, not an existing user model file.
        partial.unlink()
        offset = 0
    required = item.size - offset + reserve_bytes
    free = _free(root)
    if free < required:
        raise SetupError('insufficient_space', requiredFreeBytes=required, freeBytes=free)
    with _response(client, item.url, offset, token) as response:
        status = response.status_code
        if status in {401, 403}:
            raise SetupError('download_access_denied', httpStatus=status)
        if status not in {200, 206}:
            raise SetupError('download_http_error', httpStatus=status)
        if response.headers.get('content-encoding', 'identity').lower() != 'identity':
            raise SetupError('download_response_invalid')
        if status == 206:
            expected_range = f'bytes {offset}-{item.size - 1}/{item.size}'
            if response.headers.get('content-range') != expected_range:
                raise SetupError('download_response_invalid')
        else:
            # A server ignoring Range sends the entire immutable original.
            # Restart our partial; never append a 200 response to old bytes.
            offset = 0
            if 'content-range' in response.headers:
                raise SetupError('download_response_invalid')
        content_length = response.headers.get('content-length')
        if content_length is not None and content_length != str(item.size - offset):
            raise SetupError('download_response_invalid')
        partial.parent.mkdir(parents=True, exist_ok=True)
        count, announced = offset, 0
        with _open(partial, 'ab' if offset else 'wb') as output:
            # Do not wait to accumulate a megabyte before observing cancel:
            # a slow connection may keep delivering tiny packets indefinitely.
            for packet in response.iter_bytes():
                if count + len(packet) > item.size:
                    raise SetupError('download_response_invalid')
                for position in range(0, len(packet), CHUNK):
                    _cancel(cancelled)
                    remaining = memoryview(packet)[position:position + CHUNK]
                    while remaining:
                        written = output.write(remaining)
                        if not written:
                            raise SetupError('storage_error')
                        count += written
                        remaining = remaining[written:]
                    now = time.monotonic()
                    if now - announced >= .25:
                        _emit(progress, phase='downloading', file=item.path, fileBytes=count,
                              completedBytes=completed, totalBytes=total)
                        announced = now
            output.flush()
            os.fsync(output.fileno())
        if count != item.size:
            raise SetupError('download_incomplete', file=item.path)
    if not _verify(partial, item, progress=progress, cancelled=cancelled, completed=completed, total=total):
        partial.unlink()
        raise SetupError('download_hash_mismatch', file=item.path)
    _cancel(cancelled)
    target.parent.mkdir(parents=True, exist_ok=True)
    _publish(partial, target)


def download_model(destination, *, manifest=None, progress=None, cancelled=None,
                   transport=None, token=None, reserve_bytes=MODEL_MARGIN_BYTES, origin=None):
    manifest, root = manifest or load_manifest(), _root(destination)
    _cancel(cancelled)
    # Injected transports own their URLs. A live download picks the origin once.
    if origin is None and transport is None:
        origin = select_origin()
    if origin is not None:
        manifest = apply_origin(manifest, origin)
    plan = plan_install(root, manifest=manifest, reserve_bytes=reserve_bytes)
    _cancel(cancelled)
    _emit(progress, phase='planning', **plan)
    if not plan['enoughSpace']:
        raise SetupError('insufficient_space', requiredFreeBytes=plan['requiredFreeBytes'], freeBytes=plan['freeBytes'])
    try:
        root.mkdir(parents=True, exist_ok=True)
        lock_path = _target(root, '.opendirector-install.lock')
        # Cross-process lock covers verification, download and publication.
        with FileLock(lock_path, timeout=0), httpx.Client(transport=transport, follow_redirects=False,
                timeout=httpx.Timeout(30, connect=15), trust_env=False) as client:
            completed = 0
            for item in manifest.files:
                _cancel(cancelled)
                target = _target(root, item.path)
                if target.exists():
                    if not _verify(target, item, progress=progress, cancelled=cancelled,
                                   completed=completed, total=manifest.total_bytes):
                        raise SetupError('existing_file_invalid', file=item.path)
                else:
                    _download_file(client, root, item, progress=progress, cancelled=cancelled,
                        completed=completed, total=manifest.total_bytes, token=token, reserve_bytes=reserve_bytes)
                completed += item.size
                _emit(progress, phase='verified', file=item.path, fileBytes=item.size,
                      completedBytes=completed, totalBytes=manifest.total_bytes)
        return {'verified': True, 'manifestSha256': manifest.sha256,
                'files': len(manifest.files), 'totalBytes': manifest.total_bytes}
    except LockTimeout:
        raise SetupError('install_busy') from None
    except httpx.TimeoutException:
        raise SetupError('download_timeout') from None
    except httpx.HTTPError:
        raise SetupError('download_connection_failed') from None
    except OSError as error:
        raise SetupError('storage_error', errno=error.errno) from None
