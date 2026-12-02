"""Cheap Windows prerequisites and bounded, original-file HTTPS diagnostics.

Inventory is not a model-fit or generation-performance qualification. CUDA
execution uses the installer's separate, pinned worker-runtime probe.
"""
import csv
import ctypes
from io import StringIO
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

import httpx

from .downloader import (_cancel, _existing_volume_parent, _open, _part, _response, _root,
                         download_model, plan_install)
from .manifest import ModelManifest, SetupError, load_manifest
from .origin import apply_origin, select_origin


def _windows_facts(destination):
    from ctypes import wintypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [('length', wintypes.DWORD), ('load', wintypes.DWORD),
                   *[(name, ctypes.c_ulonglong) for name in ('total', 'available', 'pageTotal',
                      'pageAvailable', 'virtualTotal', 'virtualAvailable', 'extendedAvailable')]]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    memory = MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    kernel.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MemoryStatus)]
    kernel.GlobalMemoryStatusEx.restype = wintypes.BOOL
    volume = ctypes.create_unicode_buffer(32768)
    filesystem = ctypes.create_unicode_buffer(64)
    existing = _existing_volume_parent(destination)
    kernel.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel.GetVolumePathNameW.restype = wintypes.BOOL
    kernel.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR, wintypes.DWORD]
    kernel.GetVolumeInformationW.restype = wintypes.BOOL
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel.GetDriveTypeW.restype = wintypes.UINT
    if (not kernel.GlobalMemoryStatusEx(ctypes.byref(memory))
            or not kernel.GetVolumePathNameW(str(existing), volume, len(volume))
            or not kernel.GetVolumeInformationW(volume.value, None, 0, None, None, None, filesystem, len(filesystem))):
        raise SetupError('system_inventory_failed')
    drive_type = kernel.GetDriveTypeW(volume.value)
    return ({'totalBytes': memory.total, 'availableBytes': memory.available},
            {'fileSystem': filesystem.value, 'driveType': drive_type, 'localFixed': drive_type == 3,
             'supported': drive_type == 3 and filesystem.value.upper() == 'NTFS',
             'freeBytes': shutil.disk_usage(existing).free})


def parse_gpu_inventory(text):
    if len(text) > 65536:
        raise SetupError('gpu_inventory_invalid')
    result = []
    try:
        for row in csv.reader(StringIO(text)):
            if not row:
                continue
            if len(row) not in {4, 5} or len(result) >= 64:
                raise ValueError()
            uuid, name, memory, driver = (value.strip() for value in row[:4])
            memory_mib = int(memory)
            if not uuid.startswith('GPU-') or not name or memory_mib <= 0 or memory_mib > 1024 * 1024:
                raise ValueError()
            value = {'uuid': uuid, 'name': name, 'memoryBytes': memory_mib * 1024 * 1024, 'driverVersion': driver}
            if len(row) == 5 and row[4].strip() not in {'N/A', '[N/A]', '[Not Supported]'}:
                major, minor = row[4].strip().split('.')
                value['computeCapability'] = f'{int(major)}.{int(minor)}'
            result.append(value)
        return result
    except (ValueError, TypeError):
        raise SetupError('gpu_inventory_invalid') from None


def _gpu_inventory():
    # No caller executable, command string, PATH lookup or shell is used by
    # the elevated installer. These are the driver's standard system paths.
    paths = [Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'nvidia-smi.exe',
             Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'NVIDIA Corporation' / 'NVSMI' / 'nvidia-smi.exe']
    executable = next((path for path in paths if path.is_file()), None)
    if executable is None:
        return {'available': False, 'code': 'nvidia_driver_missing', 'devices': []}
    try:
        for fields in ('uuid,name,memory.total,driver_version,compute_cap', 'uuid,name,memory.total,driver_version'):
            result = subprocess.run([str(executable), '--query-gpu=' + fields, '--format=csv,noheader,nounits'],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=False, encoding='utf-8', errors='replace')
            if result.returncode == 0:
                devices = parse_gpu_inventory(result.stdout)
                return {'available': bool(devices), 'devices': devices, 'qualification': 'inventory_only'}
    except (OSError, subprocess.TimeoutExpired, SetupError):
        pass
    return {'available': False, 'code': 'gpu_inventory_failed', 'devices': []}


def preflight(destination, *, manifest=None):
    root = _root(destination)
    model = plan_install(root, manifest=manifest)
    result = {'schema': 'opendirector.edge-preflight/v1', 'platform': sys.platform,
              'architecture': platform.machine(), 'modelStorage': model,
              'runtimeStorageIncluded': False, 'gpuFitQualified': False}
    if sys.platform != 'win32':
        result.update(supportedPlatform=False, code='windows_required')
        return result
    if ctypes.sizeof(ctypes.c_void_p) != 8 or result['architecture'].lower() not in {'amd64', 'x86_64'}:
        result.update(supportedPlatform=False, code='windows_x64_required')
        return result
    memory, disk = _windows_facts(root)
    result.update(supportedPlatform=True,
                  memory=memory, disk=disk, gpu=_gpu_inventory())
    return result


class _RecordingTransport(httpx.BaseTransport):
    def __init__(self, base):
        self.base, self.responses = base, []

    def handle_request(self, request):
        response = self.base.handle_request(request)
        # Only protocol facts; signed CDN URLs and credentials stay private.
        if response.status_code not in {301, 302, 303, 307, 308}:
            self.responses.append({'range': request.headers.get('range'), 'status': response.status_code})
        return response

    def close(self):
        self.base.close()


def network_smoke(destination, *, manifest=None, progress=None, cancelled=None, transport=None, origin=None):
    """Fetch at most one <=64 KiB original, interrupt, resume, check its pin.

    The returned rangeSupported flag distinguishes real HTTP 206 from a
    successful full restart on HTTP 200. Small temporary *deployment* originals
    are removed afterwards; this never invokes the model or a runtime cache.
    """
    manifest, root = manifest or load_manifest(), _root(destination)
    _cancel(cancelled)
    if origin is None and transport is None:
        origin = select_origin()
    if origin is not None:
        manifest = apply_origin(manifest, origin)
    item = next((item for item in manifest.files if 4096 <= item.size <= 65536), None)
    if item is None:
        raise SetupError('network_probe_manifest_invalid')
    if not root.is_dir():
        raise SetupError('network_probe_destination_missing')
    if shutil.disk_usage(root).free < 1024 * 1024:
        raise SetupError('insufficient_space', requiredFreeBytes=1024 * 1024)
    recorder = _RecordingTransport(transport or httpx.HTTPTransport(retries=0))
    try:
        with tempfile.TemporaryDirectory(prefix='.opendirector-network-check-', dir=root) as scratch:
            scratch = Path(scratch)
            part = _part(scratch, item)
            part.parent.mkdir(parents=True)
            # Close after one kilobyte without exhausting the HTTP body, just
            # as an interrupted download. Only immutable original bytes land.
            with httpx.Client(transport=recorder, trust_env=False, timeout=15, follow_redirects=False) as client:
                with _response(client, item.url, 0, None) as response:
                    if response.status_code != 200 or response.headers.get('content-encoding', 'identity') != 'identity':
                        raise SetupError('network_probe_response_invalid')
                    if response.headers.get('content-length') not in {None, str(item.size)}:
                        raise SetupError('network_probe_response_invalid')
                    first = next(response.iter_bytes(1024), b'')
                    _cancel(cancelled)
                    if len(first) != 1024:
                        raise SetupError('network_probe_response_invalid')
                    with _open(part, 'wb') as output:
                        output.write(first)
            # HTTPTransport is recreated because the intentionally interrupted
            # client has closed its pool. Mock transports remain reusable.
            resumed = _RecordingTransport(transport or httpx.HTTPTransport(retries=0))
            result = download_model(scratch, manifest=ModelManifest((item,), manifest.sha256),
                transport=resumed, reserve_bytes=0, progress=progress, cancelled=cancelled)
            terminal = next((entry for entry in resumed.responses if entry['range']), None)
            if terminal is None:
                raise SetupError('network_probe_response_invalid')
            return {'schema': 'opendirector.edge-network-check/v1', 'verified': result['verified'],
                    'file': item.path, 'originalBytes': item.size, 'interruptedAfterBytes': 1024,
                    'resumeStatus': terminal['status'], 'rangeSupported': terminal['status'] == 206,
                    'manifestSha256': manifest.sha256}
    except httpx.TimeoutException:
        raise SetupError('download_timeout') from None
    except httpx.HTTPError:
        raise SetupError('download_connection_failed') from None
