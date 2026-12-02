"""Portable CPU doubles; these tests do not claim live Windows/network evidence."""
import hashlib
import json
import platform
import subprocess
import sys

import httpx
import pytest

from opendirector.edge_setup.checks import network_smoke, parse_gpu_inventory, preflight
from opendirector.edge_setup.manifest import ModelFile, ModelManifest, SetupError

pytestmark = pytest.mark.cpu


def test_gpu_inventory_reports_memory_without_qualification():
    value = parse_gpu_inventory('GPU-abcd, NVIDIA GeForce RTX 4070, 12282, 581.80, 8.9\n')
    assert value == [{'uuid': 'GPU-abcd', 'name': 'NVIDIA GeForce RTX 4070',
                      'memoryBytes': 12282 * 1024 ** 2, 'driverVersion': '581.80', 'computeCapability': '8.9'}]
    assert 'gpuFitQualified' not in value[0]
    with pytest.raises(SetupError, match='gpu_inventory_invalid'):
        parse_gpu_inventory('not a device')


def test_preflight_never_invokes_gpu_tools_on_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.setattr(subprocess, 'run', lambda *args, **kwargs: pytest.fail('GPU tool invoked on Linux'))
    result = preflight(tmp_path)
    assert not result['supportedPlatform'] and not result['gpuFitQualified']
    assert not result['runtimeStorageIncluded'] and result['modelStorage']['totalBytes'] == 146818435769
    assert list(tmp_path.iterdir()) == []


def test_preflight_refuses_windows_arm64_before_driver_or_runtime_probe(tmp_path, monkeypatch):
    from opendirector.edge_setup import checks
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(platform, 'machine', lambda: 'ARM64')
    monkeypatch.setattr(checks, '_windows_facts', lambda _: pytest.fail('unsupported architecture probed'))
    monkeypatch.setattr(checks, '_gpu_inventory', lambda: pytest.fail('unsupported architecture probed'))
    result = preflight(tmp_path)
    assert result['architecture'] == 'ARM64' and not result['supportedPlatform']
    assert result['code'] == 'windows_x64_required' and not result['gpuFitQualified']


@pytest.mark.parametrize('resume_status', [200, 206])
def test_bounded_network_smoke_interrupts_and_verifies_same_original(tmp_path, resume_status):
    data = b'pinned original configuration\n' * 200
    item = ModelFile('MiniMax-H3/pinned/config.json', len(data), 'sha256', hashlib.sha256(data).hexdigest(),
                     'https://huggingface.co/MiniMaxAI/MiniMax-H3/resolve/pinned/config.json')
    manifest = ModelManifest((item,), 'a' * 64)
    calls = []
    def response(request):
        calls.append(request)
        if len(calls) == 1:
            assert 'range' not in request.headers
            return httpx.Response(200, content=data)
        assert request.headers['range'] == 'bytes=1024-'
        return httpx.Response(resume_status,
            headers={'content-range': f'bytes 1024-{len(data)-1}/{len(data)}'} if resume_status == 206 else {},
            content=data[1024:] if resume_status == 206 else data)
    result = network_smoke(tmp_path, manifest=manifest, transport=httpx.MockTransport(response),
                           origin='https://hf-mirror.com')
    assert calls[0].url.host == 'hf-mirror.com'
    assert result['verified'] and result['rangeSupported'] == (resume_status == 206)
    assert result['originalBytes'] == len(data) and len(calls) == 2
    assert list(tmp_path.iterdir()) == []


def test_cli_download_cancels_when_owner_closes_stdin(tmp_path):
    result = subprocess.run([sys.executable, '-B', '-m', 'opendirector.edge_setup', 'download',
                             '--destination', str(tmp_path / 'unused')], input=b'', capture_output=True)
    assert result.returncode == 2 and not result.stderr
    event = json.loads(result.stdout)
    assert event['code'] == 'cancelled' and not (tmp_path / 'unused').exists()
