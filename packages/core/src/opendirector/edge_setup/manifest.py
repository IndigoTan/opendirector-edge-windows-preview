"""Trusted original Pika/MiniMax checkpoint roster from Edge 6683ae689e8a."""
from dataclasses import dataclass
import hashlib
from importlib.resources import files
import json
from pathlib import PurePosixPath
import re
from urllib.parse import quote

MANIFEST_SHA256 = '61a48b3a29691a07d9f4be5d9599444dbe475ce0b764d37dbffc03f276e5dadf'
BASE_REVISION = '42ed227ee7df40d41602854ae760620d6eb651fe'
PIKA_REVISION = '0ddf55ad7067ca1e76812253bd7b4600df87f759'
SOURCES = {'MiniMax-H3': ('MiniMaxAI/MiniMax-H3', BASE_REVISION),
           'Pika-H3-Flex': ('Pika-Labs/Pika-H3-Flex', PIKA_REVISION)}


class SetupError(Exception):
    """Stable code and non-sensitive facts; presentation owns bilingual copy."""
    def __init__(self, code, **facts):
        super().__init__(code)
        self.code, self.facts = code, facts


@dataclass(frozen=True)
class ModelFile:
    path: str
    size: int
    algorithm: str
    digest: str
    url: str

    def hasher(self):
        if self.algorithm == 'sha256':
            return hashlib.sha256()
        # HF Git metadata hashes the object header, not just the file bytes.
        return hashlib.sha1(f'blob {self.size}\0'.encode('ascii'))


@dataclass(frozen=True)
class ModelManifest:
    files: tuple[ModelFile, ...]
    sha256: str

    @property
    def total_bytes(self):
        return sum(item.size for item in self.files)


def parse_manifest(data, *, expected_sha256=MANIFEST_SHA256):
    """Only bundled/pinned manifests are accepted; no remote manifest fetching."""
    if len(data) > 1024 * 1024 or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise SetupError('manifest_invalid')
    try:
        value = json.loads(data)
        if value['repo'] != SOURCES['Pika-H3-Flex'][0] or value['revision'] != PIKA_REVISION:
            raise ValueError()
        result, seen = [], set()
        for path, fact in value['files'].items():
            parts = PurePosixPath(path).parts
            if (not re.fullmatch(r'[A-Za-z0-9_./-]+', path) or len(parts) < 3
                    or any(part in {'.', '..'} or part.endswith(('.', ' '))
                           or re.fullmatch(r'(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?', part)
                           for part in path.split('/'))
                    or '/'.join(parts) != path or path.casefold() in seen):
                raise ValueError()
            repo, revision = SOURCES[parts[0]]
            if parts[1] != revision or type(fact['size']) is not int or fact['size'] <= 0:
                raise ValueError()
            algorithm = 'sha256' if 'sha256' in fact else 'git_blob_sha1'
            digest = fact[algorithm]
            if not re.fullmatch('[0-9a-f]{64}' if algorithm == 'sha256' else '[0-9a-f]{40}', digest):
                raise ValueError()
            remote_path = quote('/'.join(parts[2:]), safe='/')
            result.append(ModelFile(path, fact['size'], algorithm, digest,
                                    f'https://huggingface.co/{repo}/resolve/{revision}/{remote_path}'))
            seen.add(path.casefold())
        if not result:
            raise ValueError()
        return ModelManifest(tuple(result), expected_sha256)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise SetupError('manifest_invalid') from None


def load_manifest():
    return parse_manifest(files(__package__).joinpath('pika_manifest.json').read_bytes())
