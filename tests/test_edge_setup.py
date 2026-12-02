"""Small original-file fixtures, never model inference or model-runtime caches."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from filelock import FileLock
import httpx
import pytest

from opendirector.edge_setup import SetupError, download_model, load_manifest, plan_install, validate_offline
from opendirector.edge_setup import downloader
from opendirector.edge_setup.manifest import BASE_REVISION, MANIFEST_SHA256, PIKA_REVISION, ModelFile, ModelManifest, parse_manifest

pytestmark = pytest.mark.cpu
DATA = b'original checkpoint bytes'
RELATIVE = f'MiniMax-H3/{BASE_REVISION}/model.safetensors'


def fixture(data=DATA, *, git=False):
    digest = hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest() if git else hashlib.sha256(data).hexdigest()
    item = ModelFile(RELATIVE, len(data), 'git_blob_sha1' if git else 'sha256', digest,
        f'https://huggingface.co/MiniMaxAI/MiniMax-H3/resolve/{BASE_REVISION}/model.safetensors')
    return ModelManifest((item,), 'a' * 64)


def partial(root, data):
    path = root / downloader.PARTS / (hashlib.sha256(RELATIVE.encode()).hexdigest() + '.part')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def download(root, response, *, manifest=None, **kwargs):
    return download_model(root, manifest=manifest or fixture(), reserve_bytes=0,
                          transport=httpx.MockTransport(response), **kwargs)


def test_trusted_manifest_and_immutable_sources():
    manifest = load_manifest()
    assert manifest.sha256 == MANIFEST_SHA256 and len(manifest.files) == 64
    assert manifest.total_bytes == 146818435769
    assert all('/resolve/' in item.url and '/main/' not in item.url for item in manifest.files)
    assert {item.algorithm for item in manifest.files} == {'sha256', 'git_blob_sha1'}
    assert sum(item.size for item in manifest.files if item.algorithm == 'sha256') > 146_000_000_000
    with pytest.raises(SetupError, match='manifest_invalid'):
        parse_manifest(b'{}')


@pytest.mark.parametrize('path', ['../escape', f'MiniMax-H3/{BASE_REVISION}/../escape',
    f'MiniMax-H3/{BASE_REVISION}/CON.bin', f'MiniMax-H3/{BASE_REVISION}/x:ads',
    f'MiniMax-H3/{BASE_REVISION}/dir\\file', f'MiniMax-H3/{BASE_REVISION}/file.',
    f'MiniMax-H3/main/model', f'/MiniMax-H3/{BASE_REVISION}/model'])
def test_manifest_rejects_unsafe_or_unpinned_paths(path):
    value = {'repo': 'Pika-Labs/Pika-H3-Flex', 'revision': PIKA_REVISION,
             'files': {path: {'size': 1, 'sha256': 'a' * 64}}}
    data = json.dumps(value).encode()
    with pytest.raises(SetupError, match='manifest_invalid'):
        parse_manifest(data, expected_sha256=hashlib.sha256(data).hexdigest())


@pytest.mark.parametrize('git', [False, True])
def test_download_then_readonly_offline_verification(tmp_path, git):
    manifest = fixture(git=git)
    progress = []
    result = download(tmp_path, lambda request: httpx.Response(200, content=DATA),
                      manifest=manifest, progress=progress.append)
    assert result['verified'] and (tmp_path / RELATIVE).read_bytes() == DATA
    before = {str(path): path.stat().st_mtime_ns for path in tmp_path.rglob('*')}
    assert validate_offline(tmp_path, manifest=manifest)['verified']
    assert before == {str(path): path.stat().st_mtime_ns for path in tmp_path.rglob('*')}
    assert not list(tmp_path.rglob('*.part'))
    assert progress[-1]['phase'] == 'verified' and progress[-1]['completedBytes'] == len(DATA)


def test_space_preflight_does_not_create_destination_or_network(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, '_free', lambda root: 2)
    destination = tmp_path / 'absent'
    plan = plan_install(destination, manifest=fixture(), reserve_bytes=0)
    assert not plan['enoughSpace'] and not destination.exists() and not plan['verified']
    with pytest.raises(SetupError, match='insufficient_space'):
        download(destination, lambda request: pytest.fail('network before space check'))
    assert not destination.exists()


def test_removed_volume_root_terminates_with_stable_error(tmp_path, monkeypatch):
    # Windows X:\\missing has parent X:\\, whose parent is itself. Model
    # this on POSIX without accessing a drive or invoking any Windows tool.
    monkeypatch.setattr(Path, 'exists', lambda self: False)
    with pytest.raises(SetupError, match='unavailable_volume'):
        downloader._free(tmp_path / 'missing' / 'models')


@pytest.mark.parametrize('status', [200, 206])
def test_resume_range_or_clean_restart_when_server_ignores_range(tmp_path, status):
    partial(tmp_path, DATA[:7])
    def response(request):
        assert request.headers['range'] == 'bytes=7-'
        assert request.headers['accept-encoding'] == 'identity'
        headers = {'content-range': f'bytes 7-{len(DATA)-1}/{len(DATA)}'} if status == 206 else {}
        return httpx.Response(status, headers=headers, content=DATA[7:] if status == 206 else DATA)
    assert download(tmp_path, response)['verified']
    assert (tmp_path / RELATIVE).read_bytes() == DATA


@pytest.mark.parametrize('kind', ['range-start', 'range-total', 'range-end', 'encoding', 'length', '416'])
def test_invalid_resume_response_preserves_original_partial(tmp_path, kind):
    part = partial(tmp_path, DATA[:7])
    headers = {'content-range': f'bytes 7-{len(DATA)-1}/{len(DATA)}', 'content-length': str(len(DATA)-7)}
    if kind == 'range-start':
        headers['content-range'] = f'bytes 0-{len(DATA)-1}/{len(DATA)}'
    elif kind == 'range-total':
        headers['content-range'] = f'bytes 7-{len(DATA)-1}/{len(DATA)+1}'
    elif kind == 'range-end':
        headers['content-range'] = f'bytes 7-{len(DATA)-2}/{len(DATA)}'
    elif kind == 'encoding':
        headers['content-encoding'] = 'gzip'
    elif kind == 'length':
        headers['content-length'] = '100'
    with pytest.raises(SetupError):
        download(tmp_path, lambda request: httpx.Response(416 if kind == '416' else 206,
            headers=headers, stream=httpx.ByteStream(DATA[7:])))
    assert part.read_bytes() == DATA[:7] and not (tmp_path / RELATIVE).exists()


def test_full_bad_partial_restarts_and_full_valid_partial_avoids_network(tmp_path):
    part = partial(tmp_path, b'x' * len(DATA))
    calls = []
    def response(request):
        calls.append(request)
        assert 'range' not in request.headers
        return httpx.Response(200, content=DATA)
    assert download(tmp_path, response)['verified'] and len(calls) == 1
    (tmp_path / RELATIVE).unlink()
    part.write_bytes(DATA)
    assert download(tmp_path, lambda request: pytest.fail('verified partial redownloaded'))['verified']


def test_bad_completed_hash_never_publishes_and_can_retry(tmp_path):
    with pytest.raises(SetupError, match='download_hash_mismatch'):
        download(tmp_path, lambda _: httpx.Response(200, content=b'x' * len(DATA)))
    assert not (tmp_path / RELATIVE).exists() and not list(tmp_path.rglob('*.part'))
    assert download(tmp_path, lambda _: httpx.Response(200, content=DATA))['verified']


def test_existing_invalid_file_never_overwritten(tmp_path):
    target = tmp_path / RELATIVE
    target.parent.mkdir(parents=True)
    target.write_bytes(b'x' * len(DATA))
    with pytest.raises(SetupError, match='existing_file_invalid'):
        download(tmp_path, lambda _: pytest.fail('existing invalid file caused a download'))
    assert target.read_bytes() == b'x' * len(DATA)
    with pytest.raises(SetupError, match='model_file_invalid'):
        validate_offline(tmp_path, manifest=fixture())


def test_redirect_drops_authorization_and_rejects_untrusted_destination(tmp_path):
    calls = []
    def response(request):
        calls.append(request)
        if request.url.host == 'huggingface.co':
            assert request.headers['authorization'] == 'Bearer secret'
            return httpx.Response(302, headers={'location': 'https://cas-bridge.xethub.hf.co/original?signature=private'})
        assert 'authorization' not in request.headers
        return httpx.Response(200, content=DATA)
    assert download(tmp_path, response, token='secret')['verified'] and len(calls) == 2
    (tmp_path / RELATIVE).unlink()
    for location in ('http://huggingface.co/x', 'https://127.0.0.1/x', 'https://huggingface.co.evil.test/x',
                     'https://hf-mirror.com.evil.test/x'):
        with pytest.raises(SetupError, match='download_redirect_rejected'):
            download(tmp_path, lambda _: httpx.Response(302, headers={'location': location}), token='secret')


def test_mainland_origin_keeps_the_pinned_path_and_withholds_the_token(tmp_path):
    def response(request):
        assert request.url.host == 'hf-mirror.com'
        assert request.url.path == f'/MiniMaxAI/MiniMax-H3/resolve/{BASE_REVISION}/model.safetensors'
        assert 'authorization' not in request.headers
        return httpx.Response(200, content=DATA)
    assert download(tmp_path, response, token='secret', origin='https://hf-mirror.com')['verified']
    assert (tmp_path / RELATIVE).read_bytes() == DATA


def test_origin_follows_mainland_china_and_an_explicit_override(monkeypatch):
    from opendirector.edge_setup import origin
    monkeypatch.delenv('OPENDIRECTOR_MODEL_ORIGIN', raising=False)
    monkeypatch.setattr(origin, '_country_code', lambda: 'CN')
    monkeypatch.setattr(origin, '_tls_reachable', lambda host: False)
    assert origin.select_origin() == origin.CHINA_ORIGIN
    monkeypatch.setattr(origin, '_country_code', lambda: '')
    monkeypatch.setattr(origin, '_tls_reachable', lambda host: host == 'hf-mirror.com')
    assert origin.select_origin() == origin.CHINA_ORIGIN
    monkeypatch.setattr(origin, '_country_code', lambda: 'HK')
    assert origin.select_origin() == origin.OFFICIAL_ORIGIN
    monkeypatch.setattr(origin, '_country_code', lambda: '')
    monkeypatch.setattr(origin, '_tls_reachable', lambda host: True)
    assert origin.select_origin() == origin.OFFICIAL_ORIGIN
    monkeypatch.setenv('OPENDIRECTOR_MODEL_ORIGIN', 'https://hf-mirror.com/')
    assert origin.select_origin() == origin.CHINA_ORIGIN
    monkeypatch.setenv('OPENDIRECTOR_MODEL_ORIGIN', 'https://example.test')
    with pytest.raises(SetupError, match='model_origin_invalid'):
        origin.select_origin()


def test_install_lock_refuses_another_process(tmp_path):
    with FileLock(tmp_path / '.opendirector-install.lock'):
        with pytest.raises(SetupError, match='install_busy'):
            download(tmp_path, lambda _: pytest.fail('concurrent download'))


def test_symlink_and_hardlink_destination_rejected(tmp_path):
    outside = tmp_path / 'outside'
    outside.write_bytes(b'private')
    root = tmp_path / 'models'
    target = root / RELATIVE
    target.parent.mkdir(parents=True)
    for link in ('symlink', 'hardlink'):
        if link == 'symlink':
            target.symlink_to(outside)
        else:
            os.link(outside, target)
        with pytest.raises(SetupError, match='unsafe_path'):
            download(root, lambda _: pytest.fail('unsafe file downloaded'))
        assert outside.read_bytes() == b'private'
        target.unlink()


def test_cancellation_retains_partial_for_verified_resume(tmp_path):
    data = b'a' * (downloader.CHUNK + 17)
    manifest = fixture(data)
    cancelled = False
    def progress(value):
        nonlocal cancelled
        if value['phase'] == 'downloading':
            cancelled = True
    with pytest.raises(SetupError, match='cancelled'):
        download(tmp_path, lambda _: httpx.Response(200, content=data), manifest=manifest,
                 progress=progress, cancelled=lambda: cancelled)
    assert not (tmp_path / RELATIVE).exists()
    part = next(tmp_path.rglob('*.part'))
    offset = part.stat().st_size
    assert 0 < offset < len(data)
    def resumed(request):
        assert request.headers['range'] == f'bytes={offset}-'
        return httpx.Response(206, headers={'content-range': f'bytes {offset}-{len(data)-1}/{len(data)}'}, content=data[offset:])
    assert download(tmp_path, resumed, manifest=manifest)['verified']


def test_cli_json_progress_and_readonly_missing_model(tmp_path):
    result = subprocess.run([sys.executable, '-B', '-m', 'opendirector.edge_setup', 'verify', '--destination', str(tmp_path)],
                            input=b'', capture_output=True, check=False)
    assert result.returncode == 1 and not result.stderr
    event = json.loads(result.stdout)
    assert event['version'] == 1 and event['type'] == 'error' and event['code'] == 'model_file_missing'
    assert list(tmp_path.iterdir()) == []
