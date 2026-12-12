"""NSBK v1 tenant archive: encrypted, checksummed, self-describing.

The container is:

    b"NSBK1\\n"
    header JSON + b"\\n"            # format, version, scrypt parameters, salt
    frames...                      # index(4 BE) | nonce(12) | AES-256-GCM ciphertext+tag

Each frame is authenticated with its index as associated data, so frames cannot be dropped,
duplicated or reordered. Inside the encrypted stream is a gzipped tar with a manifest written last
and a SHA-256 per part. A wrong passphrase fails on the first frame; a corrupted part fails the
manifest check before any restore write.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO, cast

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"NSBK1\n"
FORMAT = "NSBK"
VERSION = 1
CHUNK = 1024 * 1024
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
KEY_BYTES = 32
NONCE_BYTES = 12


class ArchiveError(Exception):
    """The archive is unreadable, corrupt or was encrypted with another passphrase."""


def _key(passphrase: str, salt: bytes) -> bytes:
    if not passphrase:
        raise ArchiveError("A backup passphrase is required.")
    return Scrypt(salt=salt, length=KEY_BYTES, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P).derive(
        passphrase.encode()
    )


class _Writer:
    """Encrypts everything written to ``sink`` in authenticated frames."""

    def __init__(self, sink: BinaryIO, passphrase: str) -> None:
        salt = os.urandom(16)
        self._aes = AESGCM(_key(passphrase, salt))
        self._sink = sink
        self._buffer = bytearray()
        self._index = 0
        header = {
            "format": FORMAT,
            "version": VERSION,
            "kdf": {
                "name": "scrypt",
                "n": SCRYPT_N,
                "r": SCRYPT_R,
                "p": SCRYPT_P,
                "salt": base64.b64encode(salt).decode("ascii"),
            },
            "chunk_size": CHUNK,
        }
        sink.write(MAGIC)
        sink.write(json.dumps(header).encode() + b"\n")

    def write(self, data: bytes) -> int:
        self._buffer.extend(data)
        while len(self._buffer) >= CHUNK:
            self._emit(bytes(self._buffer[:CHUNK]))
            del self._buffer[:CHUNK]
        return len(data)

    def _emit(self, payload: bytes) -> None:
        nonce = os.urandom(NONCE_BYTES)
        sealed = self._aes.encrypt(nonce, payload, struct.pack(">I", self._index))
        self._sink.write(struct.pack(">I", len(sealed)))
        self._sink.write(nonce)
        self._sink.write(sealed)
        self._index += 1

    def close(self) -> None:
        self._emit(bytes(self._buffer))
        self._buffer.clear()
        self._sink.flush()


def pack(source: Path, destination: Path, passphrase: str) -> dict[str, Any]:
    """Tar and encrypt ``source`` into ``destination``. Returns size and digest."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with destination.open("wb") as raw:
        writer = _Writer(raw, passphrase)
        counting = _CountingWriter(writer, digest)
        with tarfile.open(fileobj=cast(Any, counting), mode="w|gz") as tar:
            for path in sorted(source.rglob("*")):
                tar.add(path, arcname=str(path.relative_to(source)))
        writer.close()
    return {"bytes": destination.stat().st_size, "sha256": digest.hexdigest()}


class _CountingWriter:
    def __init__(self, inner: _Writer, digest: Any) -> None:
        self._inner = inner
        self._digest = digest

    def write(self, data: bytes) -> int:
        self._digest.update(data)
        return self._inner.write(data)


def _frames(stream: BinaryIO, passphrase: str) -> Iterator[bytes]:
    if stream.read(len(MAGIC)) != MAGIC:
        raise ArchiveError("Not a NeatSprint backup archive.")
    header_line = stream.readline()
    try:
        header = json.loads(header_line)
    except json.JSONDecodeError as exc:
        raise ArchiveError("The archive header is unreadable.") from exc
    if header.get("format") != FORMAT or header.get("version") != VERSION:
        raise ArchiveError("Unsupported archive version.")
    kdf = header["kdf"]
    salt = base64.b64decode(kdf["salt"])
    key = Scrypt(
        salt=salt,
        length=KEY_BYTES,
        n=int(kdf["n"]),
        r=int(kdf["r"]),
        p=int(kdf["p"]),
    ).derive(passphrase.encode())
    aes = AESGCM(key)
    index = 0
    while True:
        size_bytes = stream.read(4)
        if not size_bytes:
            break
        if len(size_bytes) != 4:
            raise ArchiveError("The archive ends mid-frame.")
        (size,) = struct.unpack(">I", size_bytes)
        nonce = stream.read(NONCE_BYTES)
        sealed = stream.read(size)
        if len(nonce) != NONCE_BYTES or len(sealed) != size:
            raise ArchiveError("The archive ends mid-frame.")
        try:
            yield aes.decrypt(nonce, sealed, struct.pack(">I", index))
        except Exception as exc:  # noqa: BLE001 - any AEAD failure means corrupt or wrong key
            raise ArchiveError("Wrong passphrase or corrupted archive.") from exc
        index += 1


def unpack(source: Path, destination: Path, passphrase: str) -> dict[str, Any]:
    """Decrypt ``source`` into ``destination`` and return its manifest."""
    destination.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as raw, tempfile.NamedTemporaryFile(
        suffix=".tar.gz", delete=False
    ) as temp:
        try:
            for frame in _frames(raw, passphrase):
                temp.write(frame)
        finally:
            temp.close()
        temp_path = Path(temp.name)
    try:
        with tarfile.open(temp_path, "r:gz") as tar:
            for member in tar.getmembers():
                target = (destination / member.name).resolve()
                if not str(target).startswith(str(destination.resolve())):
                    raise ArchiveError("The archive contains an unsafe path.")
            tar.extractall(destination, filter="data")
    finally:
        temp_path.unlink(missing_ok=True)
    manifest_path = destination / "manifest.json"
    if not manifest_path.exists():
        raise ArchiveError("The archive has no manifest.")
    manifest = cast(
        dict[str, Any], json.loads(manifest_path.read_text(encoding="utf-8"))
    )
    verify(destination, manifest)
    return manifest


def verify(root: Path, manifest: dict[str, Any]) -> None:
    """Check every part exists and matches the manifest digest."""
    if manifest.get("format") != FORMAT or manifest.get("version") != VERSION:
        raise ArchiveError("Unsupported manifest.")
    for part in manifest.get("parts", []):
        path = root / part["file"]
        if not path.exists():
            raise ArchiveError(f"Missing archive part: {part['file']}")
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(CHUNK), b""):
                digest.update(block)
        if digest.hexdigest() != part["sha256"]:
            raise ArchiveError(f"Checksum mismatch: {part['file']}")
