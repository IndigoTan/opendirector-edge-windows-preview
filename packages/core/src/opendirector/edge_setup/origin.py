"""Pick the public model origin. The pinned paths and hashes stay the same.

Mainland China uses hf-mirror.com, which serves the same Hugging Face resolve
paths. Other regions stay on huggingface.co. ModelScope is not a substitute:
its transformer and VAE shards do not match this pinned roster.
"""
import os
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from urllib.parse import urlsplit, urlunsplit

import httpx

from .manifest import ModelManifest, SetupError

OFFICIAL_ORIGIN = 'https://huggingface.co'
CHINA_ORIGIN = 'https://hf-mirror.com'
ORIGINS = (OFFICIAL_ORIGIN, CHINA_ORIGIN)
_HUB_HOSTS = ('huggingface.co', 'hf.co', 'hf-mirror.com')


def select_origin():
    forced = os.environ.get('OPENDIRECTOR_MODEL_ORIGIN', '').strip().rstrip('/')
    if forced:
        if forced not in ORIGINS:
            raise SetupError('model_origin_invalid')
        return forced
    return CHINA_ORIGIN if in_mainland_china() else OFFICIAL_ORIGIN


def in_mainland_china():
    """True only for mainland China (country code CN), never HK, MO, or TW.

    When the country lookup is unreachable, a failed official handshake plus a
    live domestic mirror is the remaining mainland signal.
    """
    pool = ThreadPoolExecutor(max_workers=3)
    try:
        country = pool.submit(_country_code)
        official = pool.submit(_tls_reachable, 'huggingface.co')
        mirror = pool.submit(_tls_reachable, 'hf-mirror.com')
        code = country.result()
        if code == 'CN':
            return True
        if code:
            return False
        return mirror.result() and not official.result()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def apply_origin(manifest, origin):
    origin = origin.rstrip('/')
    if origin not in ORIGINS:
        raise SetupError('model_origin_invalid')
    host = urlsplit(origin).hostname
    return ModelManifest(tuple(_retarget(item, host) for item in manifest.files), manifest.sha256)


def _retarget(item, host):
    parts = urlsplit(item.url)
    current = parts.hostname or ''
    if not any(current == name or current.endswith('.' + name) for name in _HUB_HOSTS):
        return item
    return replace(item, url=urlunsplit(('https', host, parts.path, parts.query, '')))


def _country_code():
    try:
        with httpx.Client(timeout=httpx.Timeout(2, connect=2), trust_env=False, follow_redirects=False) as client:
            response = client.get('https://www.cloudflare.com/cdn-cgi/trace')
        if response.status_code != 200:
            return ''
        for line in response.text.splitlines():
            if line.startswith('loc='):
                code = line[4:].strip().upper()
                return code if len(code) == 2 and code.isalpha() else ''
    except httpx.HTTPError:
        return ''
    return ''


def _tls_reachable(host):
    context = ssl.create_default_context()
    try:
        with socket.create_connection((host, 443), 2) as sock:
            with context.wrap_socket(sock, server_hostname=host):
                return True
    except OSError:
        return False
