# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Content-addressed file storage.

Files are stored once per SHA-256, so the same plan set posted by three GCs takes the space of one.
Local disk for development; any S3-compatible bucket (Supabase Storage, AWS S3, Cloudflare R2)
in the cloud.
"""
import hashlib
import shutil
import tempfile
from pathlib import Path
from typing import BinaryIO, Iterator

from .config import get_settings


def key_for(sha256: str) -> str:
    return f"blobs/{sha256[:2]}/{sha256}"


class LocalStorage:
    def __init__(self, root: str):
        self.root = Path(root)

    def put(self, key: str, src_path: Path, content_type: str):
        dst = self.root / key
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src_path, dst)

    def exists(self, key: str) -> bool:
        return (self.root / key).exists()

    def delete(self, key: str) -> int:
        """Remove a stored file and any folders it leaves empty. Returns the bytes freed."""
        path = (self.root / key).resolve()
        root = self.root.resolve()
        if root not in path.parents or not path.is_file():
            return 0
        size = path.stat().st_size
        path.unlink()
        parent = path.parent
        while parent != root and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
        return size

    def local_path(self, key: str) -> Path | None:
        """The stored file on disk, if it's there and inside the storage folder."""
        path = (self.root / key).resolve()
        return path if self.root.resolve() in path.parents and path.is_file() else None

    def open(self, key: str) -> Iterator[bytes]:
        with open(self.root / key, "rb") as f:
            while chunk := f.read(1 << 20):
                yield chunk


class S3Storage:
    def __init__(self):
        import boto3
        s = get_settings()
        self.bucket = s.s3_bucket
        self.client = boto3.client(
            "s3", endpoint_url=s.s3_endpoint_url or None, region_name=s.s3_region,
            aws_access_key_id=s.s3_access_key_id or None,
            aws_secret_access_key=s.s3_secret_access_key or None)

    def put(self, key: str, src_path: Path, content_type: str):
        self.client.upload_file(str(src_path), self.bucket, key, ExtraArgs={"ContentType": content_type})

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception:
            return False

    def delete(self, key: str) -> int:
        try:
            size = self.client.head_object(Bucket=self.bucket, Key=key)["ContentLength"]
        except Exception:
            return 0
        self.client.delete_object(Bucket=self.bucket, Key=key)
        return size

    def open(self, key: str) -> Iterator[bytes]:
        body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"]
        yield from body.iter_chunks(1 << 20)


def get_storage():
    s = get_settings()
    return S3Storage() if s.storage_backend == "s3" else LocalStorage(s.storage_dir)


def spool(stream: BinaryIO | Iterator[bytes]) -> tuple[Path, str, int]:
    """Write a stream to a temp file while hashing it. Returns (path, sha256, size)."""
    h = hashlib.sha256()
    size = 0
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".part")
    chunks = iter(lambda: stream.read(1 << 20), b"") if hasattr(stream, "read") else stream
    with tmp:
        for chunk in chunks:
            h.update(chunk)
            size += len(chunk)
            tmp.write(chunk)
    return Path(tmp.name), h.hexdigest(), size
