"""Storage backends for Mohsen's admin file system.

ClassDrop deliberately does not use this module.  Existing admin rows default to
the local backend; newly completed admin uploads may be stored in private R2.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import tempfile


class StorageError(RuntimeError):
    """A deliberately sanitized storage failure safe to return to callers."""


class StorageNotFound(StorageError):
    """The backend positively confirmed that the requested object is absent."""


def _remote_error(exc, action):
    response = getattr(exc, "response", None) or {}
    code = str(response.get("Error", {}).get("Code", type(exc).__name__))
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode", "unknown")
    message = "%s failed (code=%s, HTTP=%s)" % (action, code[:80], status)
    if str(status) == "404" or code.lower() in {
        "404", "nosuchkey", "notfound", "no_such_key",
    }:
        return StorageNotFound(message)
    return StorageError(message)


def row_storage_ref(row):
    """Return (backend, key) while tolerating rows from pre-migration fixtures."""
    keys = set(row.keys()) if hasattr(row, "keys") else set(row)
    backend = (row["storage_backend"] if "storage_backend" in keys else None) or "local"
    if backend == "local":
        key = row["stored_name"]
    else:
        key = (row["storage_key"] if "storage_key" in keys else None) or ""
    return backend, key


@dataclass
class StorageStream:
    body: object
    total_size: int
    content_length: int
    start: int
    end: int
    content_type: str | None = None
    etag: str | None = None

    def close(self):
        close = getattr(self.body, "close", None)
        if close:
            close()


class AdminStorage:
    direct_uploads = True
    direct_downloads = True

    def __init__(self, local_root, *, client=None, bucket=None):
        self.local_root = Path(local_root)
        self._client = client
        self.bucket = bucket or os.environ.get("R2_BUCKET", "mohsen-files")

    @property
    def r2_configured(self):
        return all(os.environ.get(name) for name in (
            "R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY",
        )) and self.bucket == "mohsen-files"

    def _r2(self):
        if self._client is not None:
            return self._client
        if not self.r2_configured:
            raise StorageError("R2 storage is not configured")
        try:
            import boto3
            from botocore.config import Config
            self._client = boto3.client(
                "s3",
                endpoint_url=os.environ["R2_ENDPOINT"],
                aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                region_name=os.environ.get("R2_REGION", "auto"),
                config=Config(
                    signature_version="s3v4",
                    connect_timeout=5,
                    read_timeout=30,
                    retries={"max_attempts": 3, "mode": "standard"},
                    max_pool_connections=16,
                ),
            )
            return self._client
        except StorageError:
            raise
        except Exception as exc:
            raise StorageError("R2 client initialization failed (%s)" % type(exc).__name__)

    def _local_path(self, key):
        if not key or Path(key).name != key:
            raise StorageError("invalid local storage key")
        root = self.local_root.resolve()
        path = (root / key).resolve()
        if path.parent != root:
            raise StorageError("invalid local storage key")
        return path

    @staticmethod
    def _r2_key(key):
        if not key or key.startswith("/") or ".." in key.split("/"):
            raise StorageError("invalid R2 storage key")
        return key

    def upload_file(self, source_path, backend, key, content_type):
        source = Path(source_path)
        expected = source.stat().st_size
        if backend == "local":
            target = self._local_path(key)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            info = self.head(backend, key)
        elif backend == "r2":
            key = self._r2_key(key)
            args = {"ContentType": content_type or "application/octet-stream"}
            try:
                self._r2().upload_file(str(source), self.bucket, key, ExtraArgs=args)
            except Exception as exc:
                raise _remote_error(exc, "R2 upload")
            try:
                info = self.head(backend, key)
            except StorageError:
                try:
                    self.delete(backend, key)
                except StorageError:
                    pass
                raise
        else:
            raise StorageError("unsupported storage backend")
        if info["size"] != expected:
            try:
                self.delete(backend, key)
            except StorageError:
                pass
            raise StorageError("uploaded object size verification failed")
        return info

    def head(self, backend, key):
        if backend == "local":
            path = self._local_path(key)
            try:
                st = path.stat()
            except FileNotFoundError:
                raise StorageNotFound("stored object not found")
            if not path.is_file():
                raise StorageNotFound("stored object not found")
            return {"size": st.st_size, "etag": None, "content_type": None}
        if backend != "r2":
            raise StorageError("unsupported storage backend")
        key = self._r2_key(key)
        try:
            response = self._r2().head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            raise _remote_error(exc, "R2 head")
        return {
            "size": int(response.get("ContentLength", 0)),
            "etag": str(response.get("ETag") or "").strip('"') or None,
            "content_type": response.get("ContentType"),
        }

    def exists(self, backend, key):
        try:
            self.head(backend, key)
            return True
        except StorageError:
            return False

    def size(self, backend, key):
        return self.head(backend, key)["size"]

    def presign_put(self, key, content_type, *, expires=900):
        key = self._r2_key(key)
        try:
            return self._r2().generate_presigned_url(
                "put_object",
                Params={"Bucket": self.bucket, "Key": key,
                        "ContentType": content_type or "application/octet-stream"},
                ExpiresIn=expires,
            )
        except Exception as exc:
            raise _remote_error(exc, "R2 upload authorization")

    def create_multipart(self, key, content_type):
        key = self._r2_key(key)
        try:
            response = self._r2().create_multipart_upload(
                Bucket=self.bucket, Key=key,
                ContentType=content_type or "application/octet-stream")
            upload_id = str(response.get("UploadId") or "")
            if not upload_id:
                raise StorageError("R2 multipart initialization failed")
            return upload_id
        except StorageError:
            raise
        except Exception as exc:
            raise _remote_error(exc, "R2 multipart initialization")

    def upload_part_bytes(self, key, upload_id, part_number, data):
        """Upload one already-in-memory part.

        The browser uploader presigns parts and PUTs them itself; the bot has
        no browser — it holds a slice of a pipe. Keeping the bytes in RAM is
        the whole point: a streamed download must never need a disk copy.
        """
        key = self._r2_key(key)
        try:
            part_number = int(part_number)
            if not 1 <= part_number <= 10000:
                raise ValueError
        except (TypeError, ValueError):
            raise StorageError("invalid multipart part number")
        try:
            response = self._r2().upload_part(
                Bucket=self.bucket, Key=key, UploadId=upload_id,
                PartNumber=part_number, Body=data)
        except Exception as exc:
            raise _remote_error(exc, "R2 part upload")
        etag = str(response.get("ETag") or "")
        if not etag:
            raise StorageError("R2 part upload returned no ETag")
        return {"PartNumber": part_number, "ETag": etag, "Size": len(data)}

    def presign_part(self, key, upload_id, part_number, *, expires=900):
        key = self._r2_key(key)
        try:
            part_number = int(part_number)
            if not 1 <= part_number <= 10000:
                raise ValueError
        except (TypeError, ValueError):
            raise StorageError("invalid multipart part number")
        try:
            return self._r2().generate_presigned_url(
                "upload_part",
                Params={"Bucket": self.bucket, "Key": key,
                        "UploadId": upload_id, "PartNumber": part_number},
                ExpiresIn=expires,
            )
        except Exception as exc:
            raise _remote_error(exc, "R2 part authorization")

    def list_parts(self, key, upload_id):
        key = self._r2_key(key)
        parts = []
        marker = 0
        try:
            while True:
                response = self._r2().list_parts(
                    Bucket=self.bucket, Key=key, UploadId=upload_id,
                    PartNumberMarker=marker)
                for part in response.get("Parts") or []:
                    parts.append({"PartNumber": int(part["PartNumber"]),
                                  "ETag": str(part["ETag"]),
                                  "Size": int(part.get("Size", 0))})
                if not response.get("IsTruncated"):
                    break
                marker = int(response.get("NextPartNumberMarker") or 0)
            return sorted(parts, key=lambda p: p["PartNumber"])
        except Exception as exc:
            raise _remote_error(exc, "R2 multipart status")

    def complete_multipart(self, key, upload_id, expected_size):
        key = self._r2_key(key)
        parts = self.list_parts(key, upload_id)
        if not parts or [p["PartNumber"] for p in parts] != list(range(1, len(parts) + 1)):
            raise StorageError("R2 multipart upload is incomplete")
        if sum(p["Size"] for p in parts) != int(expected_size):
            raise StorageError("R2 multipart size verification failed")
        try:
            self._r2().complete_multipart_upload(
                Bucket=self.bucket, Key=key, UploadId=upload_id,
                MultipartUpload={"Parts": [
                    {"PartNumber": p["PartNumber"], "ETag": p["ETag"]}
                    for p in parts
                ]})
        except Exception as exc:
            raise _remote_error(exc, "R2 multipart completion")
        info = self.head("r2", key)
        if info["size"] != int(expected_size):
            try:
                self.delete("r2", key)
            except StorageError:
                pass
            raise StorageError("uploaded object size verification failed")
        return info

    def abort_multipart(self, key, upload_id):
        if not upload_id:
            return
        try:
            self._r2().abort_multipart_upload(
                Bucket=self.bucket, Key=self._r2_key(key), UploadId=upload_id)
        except Exception as exc:
            response = getattr(exc, "response", None) or {}
            code = str(response.get("Error", {}).get("Code", ""))
            if code not in ("NoSuchUpload", "NoSuchKey"):
                raise _remote_error(exc, "R2 multipart cleanup")

    def presign_get(self, key, content_type, disposition, *, expires=300):
        key = self._r2_key(key)
        try:
            return self._r2().generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": key,
                        "ResponseContentType": content_type,
                        "ResponseContentDisposition": disposition},
                ExpiresIn=expires,
            )
        except Exception as exc:
            raise _remote_error(exc, "R2 download authorization")

    def stream(self, backend, key, start=None, end=None):
        info = self.head(backend, key)
        total = info["size"]
        if total <= 0:
            start, end = 0, -1
        else:
            start = 0 if start is None else int(start)
            end = total - 1 if end is None else min(int(end), total - 1)
            if start < 0 or start > end or start >= total:
                raise StorageError("invalid byte range")
        length = max(0, end - start + 1)
        if backend == "local":
            body = open(self._local_path(key), "rb")
            body.seek(start)
            return StorageStream(body, total, length, start, end,
                                 info.get("content_type"), info.get("etag"))
        key = self._r2_key(key)
        kwargs = {"Bucket": self.bucket, "Key": key}
        if total > 0 and (start != 0 or end != total - 1):
            kwargs["Range"] = "bytes=%d-%d" % (start, end)
        try:
            response = self._r2().get_object(**kwargs)
        except Exception as exc:
            raise _remote_error(exc, "R2 download")
        return StorageStream(
            response["Body"], total, int(response.get("ContentLength", length)),
            start, end, response.get("ContentType"),
            str(response.get("ETag") or "").strip('"') or info.get("etag"),
        )

    def delete(self, backend, key):
        if backend == "local":
            try:
                self._local_path(key).unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise StorageError("local delete failed (%s)" % type(exc).__name__)
            return
        if backend != "r2":
            raise StorageError("unsupported storage backend")
        try:
            self._r2().delete_object(Bucket=self.bucket, Key=self._r2_key(key))
        except Exception as exc:
            raise _remote_error(exc, "R2 delete")

    @contextmanager
    def download_to_temp(self, backend, key, *, max_bytes, temp_dir):
        if backend == "local":
            path = self._local_path(key)
            if self.size(backend, key) > max_bytes:
                raise StorageError("stored object exceeds temporary-file limit")
            yield path
            return
        info = self.head(backend, key)
        if info["size"] > max_bytes:
            raise StorageError("stored object exceeds temporary-file limit")
        tmp = tempfile.NamedTemporaryFile(
            prefix="r2-stage-", suffix=".tmp", dir=str(temp_dir), delete=False)
        path = Path(tmp.name)
        stream = None
        try:
            stream = self.stream(backend, key)
            written = 0
            while written < info["size"]:
                chunk = stream.body.read(min(1024 * 1024, info["size"] - written))
                if not chunk:
                    break
                tmp.write(chunk)
                written += len(chunk)
            tmp.close()
            if written != info["size"]:
                raise StorageError("temporary download size verification failed")
            yield path
        finally:
            if stream is not None:
                stream.close()
            try:
                tmp.close()
            except Exception:
                pass
            try:
                path.unlink()
            except FileNotFoundError:
                pass
