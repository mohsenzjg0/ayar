"""Client-side encrypted secure vault for Mohsen's file manager.

The server stores ciphertext, encrypted metadata and an RSA public key only.
The RSA private key is generated in the browser and wrapped there with the
owner password and a recovery key before it is persisted.  User file bytes are
AES-256-GCM encrypted in the browser.  Wallet backups are hybrid-encrypted on
the server to the browser-generated RSA public key, so the backup file cannot
be opened by the server.

Important boundary: this protects stored vault blobs and wallet-backup files at
rest.  The operational Telegram wallet database still needs WALLET_ENC_KEY in
the running server in order to sign withdrawals.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import time
from typing import Any

from mohsen_storage import StorageError, StorageNotFound


VAULT_CRYPTO_VERSION = 1
VAULT_MAX_FILE_SIZE = 512 * 1024 * 1024 + 16 * 1024
VAULT_UPLOAD_TTL = 24 * 60 * 60
VAULT_SHARE_MAX_FILES = 250
VAULT_SHARE_MAX_MANIFEST = 2 * 1024 * 1024
VAULT_PUBLIC_KEY_MAX = 16 * 1024
VAULT_WRAP_MAX = 128 * 1024


def _json_text(value: Any, *, max_bytes: int) -> str:
    if isinstance(value, str):
        text = value
        # Validate now so malformed JSON cannot become durable state.
        json.loads(text)
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > max_bytes:
        raise ValueError("vault metadata is too large")
    return text


def _safe_name(value: Any, limit: int = 120) -> str:
    text = str(value or "").replace("\x00", "").replace("/", "").replace("\\", "")
    text = " ".join(text.split()).strip()
    return text[:limit]


def _decode_b64(value: Any, label: str, *, min_bytes=1, max_bytes=1024 * 1024) -> bytes:
    text = str(value or "").strip()
    try:
        decoded = base64.b64decode(text, validate=True)
    except Exception as exc:
        raise ValueError("invalid %s" % label) from exc
    if len(decoded) < min_bytes or len(decoded) > max_bytes:
        raise ValueError("invalid %s" % label)
    return decoded


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


class VaultService:
    def __init__(self, db_path, files_dir, tmp_dir, storage, now_iso=None):
        self.db_path = str(db_path)
        self.files_dir = Path(files_dir)
        self.tmp_dir = Path(tmp_dir)
        self.storage = storage
        self.now_iso = now_iso or _now_iso
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    def db(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self):
        conn = self.db()
        try:
            cur = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vault_config (
                    id INTEGER PRIMARY KEY CHECK(id = 1),
                    key_version INTEGER NOT NULL DEFAULT 1,
                    public_key_spki TEXT NOT NULL,
                    private_key_wrap_json TEXT NOT NULL,
                    recovery_key_wrap_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vault_folders (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    name_cipher TEXT NOT NULL DEFAULT '',
                    parent_id TEXT,
                    kind TEXT NOT NULL DEFAULT 'user',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vault_files (
                    id TEXT PRIMARY KEY,
                    folder_id TEXT,
                    stored_name TEXT NOT NULL,
                    storage_backend TEXT NOT NULL DEFAULT 'local',
                    storage_key TEXT,
                    storage_etag TEXT,
                    cipher_size INTEGER NOT NULL,
                    plain_size INTEGER NOT NULL,
                    name_cipher TEXT NOT NULL,
                    content_type_cipher TEXT,
                    file_key_wrap TEXT NOT NULL,
                    crypto_json TEXT NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'user',
                    source_ref TEXT,
                    cipher_sha256 TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vault_upload_sessions (
                    upload_id TEXT PRIMARY KEY,
                    temp_name TEXT NOT NULL,
                    expected_size INTEGER NOT NULL,
                    received_bytes INTEGER NOT NULL DEFAULT 0,
                    plain_size INTEGER NOT NULL,
                    folder_id TEXT,
                    name_cipher TEXT NOT NULL,
                    content_type_cipher TEXT,
                    file_key_wrap TEXT NOT NULL,
                    crypto_json TEXT NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'user',
                    source_ref TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vault_shares (
                    id TEXT PRIMARY KEY,
                    token TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    manifest_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    revoked_at TEXT
                )
            """)
            folder_columns = {
                row[1]
                for row in cur.execute(
                    "PRAGMA table_info(vault_folders)"
                ).fetchall()
            }
            if "name_cipher" not in folder_columns:
                cur.execute(
                    "ALTER TABLE vault_folders "
                    "ADD COLUMN name_cipher TEXT NOT NULL DEFAULT ''"
                )

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_vault_files_folder
                ON vault_files(folder_id, deleted_at, created_at)
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_vault_folders_parent
                ON vault_folders(parent_id, deleted_at, created_at)
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_vault_shares_target
                ON vault_shares(kind, target_id, revoked_at)
            """)
            # Mapping is deliberately separate from tg_wallets so the vault can be
            # removed/rebuilt without changing wallet operation rows.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vault_wallet_backups (
                    wallet_id INTEGER PRIMARY KEY,
                    wallet_code TEXT NOT NULL,
                    file_id TEXT,
                    status TEXT NOT NULL,
                    error TEXT,
                    key_version INTEGER,
                    verified_at TEXT,
                    last_audit_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            backup_columns = {
                row[1]
                for row in cur.execute(
                    "PRAGMA table_info(vault_wallet_backups)"
                ).fetchall()
            }
            if "verified_at" not in backup_columns:
                cur.execute(
                    "ALTER TABLE vault_wallet_backups "
                    "ADD COLUMN verified_at TEXT"
                )
            if "last_audit_at" not in backup_columns:
                cur.execute(
                    "ALTER TABLE vault_wallet_backups "
                    "ADD COLUMN last_audit_at TEXT"
                )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vault_recovery_challenges (
                    challenge_id TEXT PRIMARY KEY,
                    wallet_id INTEGER NOT NULL,
                    file_id TEXT NOT NULL,
                    challenge_b64 TEXT NOT NULL,
                    cipher_sha256 TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    used_at INTEGER,
                    created_at TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_vault_recovery_challenge_expiry
                ON vault_recovery_challenges(expires_at, used_at)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vault_orphans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    storage_backend TEXT NOT NULL,
                    storage_key TEXT NOT NULL,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                )
            """)
            conn.commit()
        finally:
            conn.close()

    # ---------- configuration / key material ----------

    def config_row(self):
        conn = self.db()
        try:
            return conn.execute("SELECT * FROM vault_config WHERE id=1").fetchone()
        finally:
            conn.close()

    def status(self):
        row = self.config_row()
        conn = self.db()
        try:
            file_count = conn.execute(
                "SELECT COUNT(*) FROM vault_files WHERE deleted_at IS NULL"
            ).fetchone()[0]
            folder_count = conn.execute(
                "SELECT COUNT(*) FROM vault_folders WHERE deleted_at IS NULL"
            ).fetchone()[0]
            active_shares = conn.execute(
                "SELECT expires_at FROM vault_shares WHERE revoked_at IS NULL"
            ).fetchall()
            share_count = sum(
                1 for share in active_shares
                if not share["expires_at"] or not self._is_expired(share["expires_at"])
            )
            backup_rows = conn.execute(
                "SELECT status, COUNT(*) n FROM vault_wallet_backups GROUP BY status"
            ).fetchall()
            verified_count = conn.execute(
                "SELECT COUNT(*) FROM vault_wallet_backups "
                "WHERE status='ready' AND verified_at IS NOT NULL"
            ).fetchone()[0]
        finally:
            conn.close()
        return {
            "configured": bool(row),
            "keyVersion": int(row["key_version"]) if row else None,
            "publicKeySpki": row["public_key_spki"] if row else None,
            "privateKeyWrap": json.loads(row["private_key_wrap_json"]) if row else None,
            "recoveryKeyWrap": json.loads(row["recovery_key_wrap_json"]) if row else None,
            "createdAt": row["created_at"] if row else None,
            "fileCount": int(file_count),
            "folderCount": int(folder_count),
            "activeShareCount": int(share_count),
            "walletBackups": {r["status"]: int(r["n"]) for r in backup_rows},
            "walletBackupsVerified": int(verified_count),
            "cryptoVersion": VAULT_CRYPTO_VERSION,
            "maxFileSize": VAULT_MAX_FILE_SIZE,
        }

    def setup(self, public_key_spki, private_wrap, recovery_wrap):
        public_key_spki = str(public_key_spki or "").strip()
        if not public_key_spki or len(public_key_spki) > VAULT_PUBLIC_KEY_MAX:
            raise ValueError("invalid vault public key")
        der = _decode_b64(
            public_key_spki, "vault public key", min_bytes=256, max_bytes=4096
        )
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            parsed_key = serialization.load_der_public_key(der)
        except Exception as exc:
            raise ValueError("invalid vault public key") from exc
        if not isinstance(parsed_key, rsa.RSAPublicKey) or parsed_key.key_size < 3072:
            raise ValueError("vault public key must be RSA-3072 or stronger")

        private_text = _json_text(private_wrap, max_bytes=VAULT_WRAP_MAX)
        recovery_text = _json_text(recovery_wrap, max_bytes=VAULT_WRAP_MAX)
        private_obj = json.loads(private_text)
        recovery_obj = json.loads(recovery_text)
        for label, obj, expected_aad in (
            ("private", private_obj, "mohsen-vault-private-v1"),
            ("recovery", recovery_obj, "mohsen-vault-recovery-v1"),
        ):
            if not isinstance(obj, dict) or int(obj.get("version") or 0) != 1:
                raise ValueError("invalid %s key wrapper" % label)
            if obj.get("aad") != expected_aad:
                raise ValueError("invalid %s key wrapper" % label)
            _decode_b64(obj.get("iv"), "%s wrapper IV" % label, min_bytes=12, max_bytes=12)
            _decode_b64(
                obj.get("ciphertext"), "%s wrapper ciphertext" % label,
                min_bytes=128, max_bytes=VAULT_WRAP_MAX,
            )
        if private_obj.get("kdf") != "PBKDF2-SHA256":
            raise ValueError("invalid private key KDF")
        if int(private_obj.get("iterations") or 0) < 600000:
            raise ValueError("private key KDF is too weak")
        _decode_b64(private_obj.get("salt"), "private key salt", min_bytes=16, max_bytes=64)
        if recovery_obj.get("kdf") != "RAW-256":
            raise ValueError("invalid recovery key wrapper")
        now = self.now_iso()
        conn = self.db()
        try:
            existing = conn.execute("SELECT 1 FROM vault_config WHERE id=1").fetchone()
            if existing:
                raise ValueError("secure vault is already configured")
            conn.execute(
                "INSERT INTO vault_config "
                "(id,key_version,public_key_spki,private_key_wrap_json,"
                "recovery_key_wrap_json,created_at,updated_at) "
                "VALUES (1,1,?,?,?,?,?)",
                (public_key_spki, private_text, recovery_text, now, now),
            )
            self._ensure_wallet_folder(conn)
            conn.commit()
        finally:
            conn.close()
        return self.status()

    # ---------- folders / list ----------

    def _folder_exists(self, conn, folder_id):
        if folder_id is None:
            return True
        return conn.execute(
            "SELECT 1 FROM vault_folders WHERE id=? AND deleted_at IS NULL",
            (folder_id,),
        ).fetchone() is not None

    def _ensure_wallet_folder(self, conn):
        row = conn.execute(
            "SELECT id FROM vault_folders WHERE kind='wallet' AND deleted_at IS NULL "
            "ORDER BY created_at LIMIT 1"
        ).fetchone()
        if row:
            return row["id"]
        folder_id = "vf_" + secrets.token_hex(10)
        now = self.now_iso()
        conn.execute(
            "INSERT INTO vault_folders "
            "(id,name,name_cipher,parent_id,kind,created_at,updated_at,deleted_at) "
            "VALUES (?,'','',NULL,'wallet',?,?,NULL)",
            (folder_id, now, now),
        )
        return folder_id

    def create_folder(self, name_cipher, parent_id=None, kind="user"):
        name_cipher = str(name_cipher or "").strip()
        if not name_cipher or len(name_cipher) > 8 * 1024:
            raise ValueError("encrypted folder name is required")
        try:
            decoded = base64.b64decode(name_cipher, validate=True)
        except Exception as exc:
            raise ValueError("invalid encrypted folder name") from exc
        if len(decoded) < 128 or len(decoded) > 1024:
            raise ValueError("invalid encrypted folder name")
        if kind not in ("user", "wallet"):
            kind = "user"
        conn = self.db()
        try:
            if not self._folder_exists(conn, parent_id):
                raise ValueError("parent folder not found")
            folder_id = "vf_" + secrets.token_hex(10)
            now = self.now_iso()
            conn.execute(
                "INSERT INTO vault_folders "
                "(id,name,name_cipher,parent_id,kind,created_at,updated_at,deleted_at) "
                "VALUES (?,'',?,?,?,?,?,NULL)",
                (folder_id, name_cipher, parent_id, kind, now, now),
            )
            conn.commit()
            return self.get_folder(folder_id)
        finally:
            conn.close()

    def get_folder(self, folder_id):
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT * FROM vault_folders WHERE id=? AND deleted_at IS NULL",
                (folder_id,),
            ).fetchone()
            return self.folder_public(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def folder_public(row):
        return {
            "id": row["id"],
            "nameCipher": row["name_cipher"],
            "parentId": row["parent_id"],
            "kind": row["kind"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    @staticmethod
    def file_public(row):
        return {
            "id": row["id"],
            "folderId": row["folder_id"],
            "cipherSize": int(row["cipher_size"] or 0),
            "plainSize": int(row["plain_size"] or 0),
            "nameCipher": row["name_cipher"],
            "contentTypeCipher": row["content_type_cipher"],
            "fileKeyWrap": row["file_key_wrap"],
            "crypto": json.loads(row["crypto_json"]),
            "sourceKind": row["source_kind"],
            "sourceRef": row["source_ref"],
            "cipherSha256": row["cipher_sha256"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def list_items(self, folder_id=None):
        conn = self.db()
        try:
            if not self._folder_exists(conn, folder_id):
                raise ValueError("folder not found")
            if folder_id is None:
                folders = conn.execute(
                    "SELECT * FROM vault_folders WHERE parent_id IS NULL "
                    "AND deleted_at IS NULL ORDER BY kind DESC, created_at"
                ).fetchall()
                files = conn.execute(
                    "SELECT * FROM vault_files WHERE folder_id IS NULL "
                    "AND deleted_at IS NULL ORDER BY created_at DESC"
                ).fetchall()
            else:
                folders = conn.execute(
                    "SELECT * FROM vault_folders WHERE parent_id=? "
                    "AND deleted_at IS NULL ORDER BY kind DESC, created_at",
                    (folder_id,),
                ).fetchall()
                files = conn.execute(
                    "SELECT * FROM vault_files WHERE folder_id=? "
                    "AND deleted_at IS NULL ORDER BY created_at DESC",
                    (folder_id,),
                ).fetchall()
            return {
                "folderId": folder_id,
                "folders": [self.folder_public(r) for r in folders],
                "files": [self.file_public(r) for r in files],
                "breadcrumb": self._breadcrumb(conn, folder_id),
            }
        finally:
            conn.close()

    def _breadcrumb(self, conn, folder_id):
        out = []
        seen = set()
        current = folder_id
        while current and current not in seen:
            seen.add(current)
            row = conn.execute(
                "SELECT * FROM vault_folders WHERE id=? AND deleted_at IS NULL",
                (current,),
            ).fetchone()
            if not row:
                break
            out.append(self.folder_public(row))
            current = row["parent_id"]
        return list(reversed(out))

    # ---------- ciphertext upload ----------

    def cleanup_sessions(self):
        cutoff = time.time() - VAULT_UPLOAD_TTL
        conn = self.db()
        try:
            rows = conn.execute("SELECT * FROM vault_upload_sessions").fetchall()
            for row in rows:
                try:
                    stamp = __import__("datetime").datetime.fromisoformat(
                        row["updated_at"].replace("Z", "+00:00")
                    ).timestamp()
                except Exception:
                    stamp = 0
                if stamp < cutoff:
                    try:
                        (self.tmp_dir / row["temp_name"]).unlink()
                    except FileNotFoundError:
                        pass
                    conn.execute(
                        "DELETE FROM vault_upload_sessions WHERE upload_id=?",
                        (row["upload_id"],),
                    )
            conn.commit()
        finally:
            conn.close()

    def upload_init(self, payload):
        self.cleanup_sessions()
        if not self.config_row():
            raise ValueError("secure vault is not configured")
        try:
            expected = int(payload.get("cipherSize"))
            plain_size = int(payload.get("plainSize"))
        except Exception as exc:
            raise ValueError("invalid file size") from exc
        if expected < 16 or expected > VAULT_MAX_FILE_SIZE:
            raise ValueError("encrypted file size is outside the allowed range")
        if plain_size < 0 or plain_size > VAULT_MAX_FILE_SIZE:
            raise ValueError("plain file size is outside the allowed range")
        folder_id = payload.get("folderId") or None
        # Browser uploads can only create ordinary user vault files. Wallet
        # backups use the dedicated server-side public-key encryption path.
        source_kind = "user"
        source_ref = None
        name_cipher = str(payload.get("nameCipher") or "")
        content_type_cipher = str(payload.get("contentTypeCipher") or "")
        file_key_wrap = str(payload.get("fileKeyWrap") or "")
        crypto_text = _json_text(payload.get("crypto") or {}, max_bytes=64 * 1024)
        if not name_cipher or len(name_cipher) > 128 * 1024:
            raise ValueError("encrypted filename is missing")
        try:
            name_obj = json.loads(name_cipher)
        except Exception as exc:
            raise ValueError("invalid encrypted filename") from exc
        if not isinstance(name_obj, dict) or name_obj.get("aad") != "mohsen-vault-meta-v1":
            raise ValueError("invalid encrypted filename")
        _decode_b64(name_obj.get("iv"), "filename IV", min_bytes=12, max_bytes=12)
        _decode_b64(
            name_obj.get("ciphertext"), "encrypted filename", min_bytes=16, max_bytes=128 * 1024
        )
        wrapped_key = _decode_b64(
            file_key_wrap, "encrypted file key", min_bytes=384, max_bytes=1024
        )
        if len(wrapped_key) not in (384, 512):
            raise ValueError("invalid encrypted file key")
        crypto_obj = json.loads(crypto_text)
        if not isinstance(crypto_obj, dict):
            raise ValueError("invalid file encryption metadata")
        if int(crypto_obj.get("version") or 0) != 1:
            raise ValueError("invalid file encryption metadata")
        if crypto_obj.get("algorithm") != "AES-256-GCM-CHUNKED":
            raise ValueError("invalid file encryption algorithm")
        try:
            chunk_size = int(crypto_obj.get("chunkSize"))
            tag_bytes = int(crypto_obj.get("tagBytes"))
            crypto_plain_size = int(crypto_obj.get("plainSize"))
        except Exception as exc:
            raise ValueError("invalid file encryption metadata") from exc
        if chunk_size < 64 * 1024 or chunk_size > 8 * 1024 * 1024:
            raise ValueError("invalid encrypted chunk size")
        if tag_bytes != 16 or crypto_plain_size != plain_size:
            raise ValueError("invalid file encryption metadata")
        _decode_b64(crypto_obj.get("noncePrefix"), "nonce prefix", min_bytes=8, max_bytes=8)
        client_file_id = str(crypto_obj.get("clientFileId") or "")
        if not client_file_id or len(client_file_id) > 200:
            raise ValueError("invalid file encryption metadata")
        chunk_count = max(1, (plain_size + chunk_size - 1) // chunk_size)
        if expected != plain_size + (chunk_count * tag_bytes):
            raise ValueError("encrypted file size does not match its metadata")
        conn = self.db()
        try:
            if not self._folder_exists(conn, folder_id):
                raise ValueError("vault folder not found")
            upload_id = "vu_" + secrets.token_hex(16)
            temp_name = upload_id + ".part"
            path = self.tmp_dir / temp_name
            path.touch(mode=0o600, exist_ok=False)
            now = self.now_iso()
            conn.execute(
                "INSERT INTO vault_upload_sessions "
                "(upload_id,temp_name,expected_size,received_bytes,plain_size,"
                "folder_id,name_cipher,content_type_cipher,file_key_wrap,crypto_json,"
                "source_kind,source_ref,created_at,updated_at) "
                "VALUES (?,?,?,0,?,?,?,?,?,?,?,?,?,?)",
                (upload_id, temp_name, expected, plain_size, folder_id, name_cipher,
                 content_type_cipher, file_key_wrap, crypto_text, source_kind,
                 source_ref, now, now),
            )
            conn.commit()
            return {"uploadId": upload_id, "chunkSize": 2 * 1024 * 1024}
        finally:
            conn.close()

    def upload_status(self, upload_id):
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT * FROM vault_upload_sessions WHERE upload_id=?",
                (upload_id,),
            ).fetchone()
            if not row:
                return None
            path = self.tmp_dir / row["temp_name"]
            actual = path.stat().st_size if path.exists() else 0
            return {
                "uploadId": upload_id,
                "received": actual,
                "expected": int(row["expected_size"]),
            }
        finally:
            conn.close()

    def append_chunk(self, upload_id, offset, body_reader, content_length):
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT * FROM vault_upload_sessions WHERE upload_id=?",
                (upload_id,),
            ).fetchone()
            if not row:
                raise FileNotFoundError("vault upload session not found")
            path = self.tmp_dir / row["temp_name"]
            written = 0
            # MS-07: the offset check and the append must be atomic.  Two
            # concurrent POSTs carrying the same offset both passed the old
            # stat-then-append check and both appended.  Hold an exclusive lock
            # on the part file across check and write, and re-measure the size
            # from the locked descriptor rather than from a prior stat().
            with open(path, "ab", buffering=0) as out:
                fcntl.flock(out.fileno(), fcntl.LOCK_EX)
                try:
                    actual = os.fstat(out.fileno()).st_size
                    if int(offset) != actual:
                        return {"ok": False, "code": "offset_mismatch",
                                "received": actual}
                    remaining = int(row["expected_size"]) - actual
                    if content_length < 0 or content_length > remaining:
                        raise ValueError("invalid encrypted chunk length")
                    while written < content_length:
                        piece = body_reader(min(256 * 1024, content_length - written))
                        if not piece:
                            break
                        out.write(piece)
                        written += len(piece)
                    if written != content_length:
                        raise ValueError("encrypted chunk was truncated")
                    new_size = os.fstat(out.fileno()).st_size
                finally:
                    fcntl.flock(out.fileno(), fcntl.LOCK_UN)
            conn.execute(
                "UPDATE vault_upload_sessions SET received_bytes=?,updated_at=? "
                "WHERE upload_id=?",
                (new_size, self.now_iso(), upload_id),
            )
            conn.commit()
            return {"ok": True, "received": new_size}
        finally:
            conn.close()

    def upload_complete(self, upload_id):
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT * FROM vault_upload_sessions WHERE upload_id=?",
                (upload_id,),
            ).fetchone()
            if not row:
                raise FileNotFoundError("vault upload session not found")
            path = self.tmp_dir / row["temp_name"]
            actual = path.stat().st_size if path.exists() else 0
            if actual != int(row["expected_size"]):
                return {
                    "ok": False,
                    "code": "incomplete",
                    "received": actual,
                    "expected": int(row["expected_size"]),
                }
            cipher_sha = hashlib.sha256(path.read_bytes()).hexdigest() if actual <= 8 * 1024 * 1024 else self._sha256_file(path)
            file_id = "vx_" + secrets.token_hex(12)
            stored_name = secrets.token_hex(20) + ".mvault"
            backend = "r2" if getattr(self.storage, "r2_configured", False) else "local"
            storage_key = "admin/vault/" + stored_name if backend == "r2" else stored_name
            uploaded = False
            try:
                info = self.storage.upload_file(
                    path, backend, storage_key, "application/octet-stream"
                )
                uploaded = True
                now = self.now_iso()
                conn.execute(
                    "INSERT INTO vault_files "
                    "(id,folder_id,stored_name,storage_backend,storage_key,storage_etag,"
                    "cipher_size,plain_size,name_cipher,content_type_cipher,file_key_wrap,"
                    "crypto_json,source_kind,source_ref,cipher_sha256,created_at,updated_at,deleted_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                    (file_id, row["folder_id"], stored_name, backend, storage_key,
                     info.get("etag"), actual, int(row["plain_size"]), row["name_cipher"],
                     row["content_type_cipher"], row["file_key_wrap"], row["crypto_json"],
                     row["source_kind"], row["source_ref"], cipher_sha, now, now),
                )
                conn.execute(
                    "DELETE FROM vault_upload_sessions WHERE upload_id=?", (upload_id,)
                )
                saved = conn.execute(
                    "SELECT * FROM vault_files WHERE id=?", (file_id,)
                ).fetchone()
                conn.commit()
            except Exception:
                conn.rollback()
                if uploaded:
                    try:
                        self.storage.delete(backend, storage_key)
                    except Exception:
                        pass
                raise
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return {"ok": True, "file": self.file_public(saved)}
        finally:
            conn.close()

    @staticmethod
    def _sha256_file(path):
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            while True:
                block = handle.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
        return digest.hexdigest()

    def upload_abort(self, upload_id):
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT * FROM vault_upload_sessions WHERE upload_id=?", (upload_id,)
            ).fetchone()
            if row:
                try:
                    (self.tmp_dir / row["temp_name"]).unlink()
                except FileNotFoundError:
                    pass
                conn.execute(
                    "DELETE FROM vault_upload_sessions WHERE upload_id=?", (upload_id,)
                )
                conn.commit()
            return True
        finally:
            conn.close()

    # ---------- files / downloads / deletion ----------

    def file_row(self, file_id):
        conn = self.db()
        try:
            return conn.execute(
                "SELECT * FROM vault_files WHERE id=? AND deleted_at IS NULL",
                (file_id,),
            ).fetchone()
        finally:
            conn.close()

    def delete_file(self, file_id):
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT * FROM vault_files WHERE id=? AND deleted_at IS NULL",
                (file_id,),
            ).fetchone()
            if not row:
                return False
            if row["source_kind"] == "wallet":
                raise ValueError("wallet backup files cannot be deleted from the generic file action")
            self.storage.delete(row["storage_backend"], row["storage_key"] or row["stored_name"])
            now = self.now_iso()
            conn.execute(
                "UPDATE vault_files SET deleted_at=?,updated_at=? WHERE id=?",
                (now, now, file_id),
            )
            conn.execute(
                "UPDATE vault_wallet_backups SET status='deleted',updated_at=? "
                "WHERE file_id=?",
                (now, file_id),
            )
            conn.commit()
            return True
        finally:
            conn.close()

    # ---------- password-protected public sharing ----------

    def create_share(self, kind, target_id, manifest, expires_at=None):
        if kind not in ("file", "folder"):
            raise ValueError("invalid share target")
        manifest_text = _json_text(manifest, max_bytes=VAULT_SHARE_MAX_MANIFEST)
        parsed = json.loads(manifest_text)
        if not isinstance(parsed, dict) or int(parsed.get("version") or 0) != 1:
            raise ValueError("invalid encrypted share manifest")
        if parsed.get("kdf") != "PBKDF2-SHA256":
            raise ValueError("invalid encrypted share manifest")
        try:
            iterations = int(parsed.get("iterations"))
        except Exception as exc:
            raise ValueError("invalid encrypted share manifest") from exc
        if iterations < 600000 or iterations > 2000000:
            raise ValueError("invalid encrypted share KDF")
        _decode_b64(parsed.get("salt"), "share salt", min_bytes=16, max_bytes=64)

        files = parsed.get("files")
        if not isinstance(files, list) or not files or len(files) > VAULT_SHARE_MAX_FILES:
            raise ValueError("invalid encrypted share manifest")
        submitted = {}
        for item in files:
            if not isinstance(item, dict):
                raise ValueError("invalid encrypted share manifest")
            file_id = str(item.get("id") or "")
            if not file_id or file_id in submitted:
                raise ValueError("invalid encrypted share manifest")
            submitted[file_id] = item

        expected_ids = set(self._target_file_ids(kind, target_id))
        if not expected_ids or set(submitted) != expected_ids:
            raise ValueError("share manifest does not match the selected vault items")

        conn = self.db()
        try:
            marks = ",".join("?" for _ in expected_ids)
            rows = conn.execute(
                "SELECT * FROM vault_files WHERE id IN (%s) AND deleted_at IS NULL" % marks,
                tuple(expected_ids),
            ).fetchall()
        finally:
            conn.close()
        row_map = {row["id"]: row for row in rows}
        if set(row_map) != expected_ids:
            raise ValueError("share target changed; refresh and try again")
        if any(row["source_kind"] == "wallet" for row in rows):
            raise ValueError("wallet backup files can never be shared")

        for file_id, item in submitted.items():
            row = row_map[file_id]
            if int(item.get("plainSize") or -1) != int(row["plain_size"]):
                raise ValueError("share manifest file size mismatch")
            if str(item.get("nameCipher") or "") != str(row["name_cipher"]):
                raise ValueError("share manifest metadata mismatch")
            if item.get("crypto") != json.loads(row["crypto_json"]):
                raise ValueError("share manifest crypto metadata mismatch")
            wrapper = item.get("fileKeyPasswordWrap")
            if not isinstance(wrapper, dict):
                raise ValueError("invalid shared file key")
            if wrapper.get("aad") != "mohsen-vault-share-key-v1:" + file_id:
                raise ValueError("invalid shared file key")
            _decode_b64(wrapper.get("iv"), "shared file key IV", min_bytes=12, max_bytes=12)
            _decode_b64(
                wrapper.get("ciphertext"), "shared file key", min_bytes=48, max_bytes=48
            )

        if expires_at:
            from datetime import datetime, timezone
            try:
                expires = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            except Exception as exc:
                raise ValueError("invalid share expiry") from exc
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            now_dt = datetime.fromisoformat(self.now_iso().replace("Z", "+00:00"))
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
            if expires <= now_dt:
                raise ValueError("share expiry must be in the future")
            expires_at = expires.astimezone(timezone.utc).isoformat()
        else:
            expires_at = None

        token = secrets.token_urlsafe(32)
        share_id = "vs_" + secrets.token_hex(12)
        now = self.now_iso()
        conn = self.db()
        try:
            conn.execute(
                "INSERT INTO vault_shares "
                "(id,token,kind,target_id,manifest_json,created_at,expires_at,revoked_at) "
                "VALUES (?,?,?,?,?,?,?,NULL)",
                (share_id, token, kind, target_id, manifest_text, now, expires_at),
            )
            conn.commit()
        finally:
            conn.close()
        return {"id": share_id, "token": token, "createdAt": now, "expiresAt": expires_at}

    def _target_file_ids(self, kind, target_id):
        conn = self.db()
        try:
            if kind == "file":
                row = conn.execute(
                    "SELECT id FROM vault_files WHERE id=? AND deleted_at IS NULL",
                    (target_id,),
                ).fetchone()
                return [row["id"]] if row else []
            folders = self._folder_subtree(conn, target_id)
            if not folders:
                return []
            marks = ",".join("?" for _ in folders)
            return [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM vault_files WHERE deleted_at IS NULL AND folder_id IN (%s) "
                    "ORDER BY created_at" % marks,
                    folders,
                ).fetchall()
            ]
        finally:
            conn.close()

    def _folder_subtree(self, conn, folder_id):
        if not self._folder_exists(conn, folder_id):
            return []
        out = [folder_id]
        seen = {folder_id}
        queue = [folder_id]
        while queue:
            current = queue.pop(0)
            rows = conn.execute(
                "SELECT id FROM vault_folders WHERE parent_id=? AND deleted_at IS NULL",
                (current,),
            ).fetchall()
            for row in rows:
                if row["id"] not in seen:
                    seen.add(row["id"])
                    out.append(row["id"])
                    queue.append(row["id"])
        return out

    @staticmethod
    def _parse_instant(value):
        """Parse an ISO-8601 timestamp into an aware UTC datetime, or None."""
        if not value:
            return None
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @classmethod
    def _is_expired(cls, value, now=None):
        """True when value is in the past, or cannot be parsed (fail closed)."""
        parsed = cls._parse_instant(value)
        if parsed is None:
            return True
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return parsed <= current

    def share_row(self, token):
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT * FROM vault_shares WHERE token=? AND revoked_at IS NULL",
                (token,),
            ).fetchone()
            if not row:
                return None
            # MS-11: compare instants, not ISO strings.  A value written with a
            # different offset ( +03:30 ), a "Z" suffix or different fractional
            # precision compares wrongly as text.  Unparseable values fail
            # closed (treated as expired).
            if row["expires_at"] and self._is_expired(row["expires_at"]):
                return None
            return row
        finally:
            conn.close()

    def public_share(self, token):
        row = self.share_row(token)
        if not row:
            return None
        manifest = json.loads(row["manifest_json"])
        return {
            "token": row["token"],
            "kind": row["kind"],
            "createdAt": row["created_at"],
            "expiresAt": row["expires_at"],
            "manifest": manifest,
        }

    def share_file_row(self, token, file_id):
        row = self.share_row(token)
        if not row:
            return None
        manifest = json.loads(row["manifest_json"])
        allowed = {
            str(item.get("id") or "")
            for item in manifest.get("files") or []
            if isinstance(item, dict)
        }
        if file_id not in allowed:
            return None
        return self.file_row(file_id)

    def revoke_share(self, share_id):
        conn = self.db()
        try:
            now = self.now_iso()
            cur = conn.execute(
                "UPDATE vault_shares SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                (now, share_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def active_shares(self):
        conn = self.db()
        try:
            rows = conn.execute(
                "SELECT id,token,kind,target_id,created_at,expires_at FROM vault_shares "
                "WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?) "
                "ORDER BY created_at DESC",
                (self.now_iso(),),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    # ---------- wallet backup ----------

    def wallet_backup(self, *, wallet_id, wallet_code, chain, family, address,
                      secret_plain, created_at):
        """Create one .mwallet ciphertext encrypted to the vault RSA public key.

        The caller still owns the operational wallet secret. This function only
        creates an additional owner-only encrypted recovery copy.
        """
        config = self.config_row()
        now = self.now_iso()
        previous_file_id = None
        check = self.db()
        try:
            prior = check.execute(
                "SELECT file_id FROM vault_wallet_backups WHERE wallet_id=?",
                (int(wallet_id),),
            ).fetchone()
            previous_file_id = prior["file_id"] if prior else None
        finally:
            check.close()
        if not config:
            self._wallet_backup_state(
                wallet_id, wallet_code, previous_file_id, "vault_not_configured",
                "Initialize Secure Vault in the file manager", None, now,
            )
            return {"ok": False, "status": "vault_not_configured"}
        new_file_id = None
        new_file_row_committed = False
        uploaded_ref = None
        try:
            container = self._encrypt_wallet_payload(
                config["public_key_spki"],
                {
                    "format": "mohsen-wallet-backup-v1",
                    "wallet_code": wallet_code,
                    "wallet_id": int(wallet_id),
                    "chain": chain,
                    "family": family,
                    "address": address,
                    "private_key": secret_plain,
                    "created_at": created_at,
                    "backed_up_at": now,
                },
            )
            payload = json.dumps(container, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            conn = self.db()
            try:
                folder_id = self._ensure_wallet_folder(conn)
                file_id = "vx_" + secrets.token_hex(12)
                new_file_id = file_id
                stored_name = secrets.token_hex(20) + ".mwallet"
                backend = "r2" if getattr(self.storage, "r2_configured", False) else "local"
                storage_key = "admin/vault/wallet/" + stored_name if backend == "r2" else stored_name
                tmp = tempfile.NamedTemporaryFile(
                    prefix="wallet-vault-", suffix=".tmp", dir=str(self.tmp_dir), delete=False
                )
                tmp_path = Path(tmp.name)
                try:
                    tmp.write(payload)
                    tmp.close()
                    info = self.storage.upload_file(
                        tmp_path, backend, storage_key, "application/json"
                    )
                    uploaded_ref = (backend, storage_key)
                finally:
                    try:
                        tmp.close()
                    except Exception:
                        pass
                    try:
                        tmp_path.unlink()
                    except FileNotFoundError:
                        pass
                # Wallet backup payload is itself the encrypted container. The
                # metadata below is deliberately generic and non-sensitive.
                meta = base64.b64encode(json.dumps({
                    "version": 1,
                    "kind": "wallet-backup",
                    "walletCode": wallet_code,
                }, separators=(",", ":")).encode()).decode()
                conn.execute(
                    "INSERT INTO vault_files "
                    "(id,folder_id,stored_name,storage_backend,storage_key,storage_etag,"
                    "cipher_size,plain_size,name_cipher,content_type_cipher,file_key_wrap,"
                    "crypto_json,source_kind,source_ref,cipher_sha256,created_at,updated_at,deleted_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                    (file_id, folder_id, stored_name, backend, storage_key, info.get("etag"),
                     len(payload), len(payload), meta, "", "wallet-container",
                     json.dumps({"version": 1, "algorithm": "RSA-OAEP-3072+AES-256-GCM"}),
                     "wallet", wallet_code, hashlib.sha256(payload).hexdigest(), now, now),
                )
                conn.commit()
                new_file_row_committed = True
            finally:
                conn.close()
            self._wallet_backup_state(
                wallet_id, wallet_code, file_id, "ready", None,
                int(config["key_version"]), now,
            )
            if previous_file_id and previous_file_id != file_id:
                self._retire_wallet_backup_file(
                    previous_file_id, reason="replaced_after_successful_repair"
                )
            return {"ok": True, "status": "ready", "file_id": file_id}
        except Exception as exc:
            # A create-first repair must never discard the mapping to the old
            # backup merely because creating its replacement failed.  Retire any
            # newly inserted partial candidate, then preserve the previous file id
            # as the auditable recovery record.
            if new_file_id and new_file_id != previous_file_id:
                try:
                    if new_file_row_committed:
                        self._retire_wallet_backup_file(
                            new_file_id, reason="failed_replacement_candidate"
                        )
                    elif uploaded_ref:
                        backend, key = uploaded_ref
                        try:
                            self.storage.delete(backend, key)
                        except StorageNotFound:
                            pass
                        except Exception as delete_exc:
                            orphan_conn = self.db()
                            try:
                                self._record_orphan(
                                    orphan_conn, backend, key, delete_exc
                                )
                                orphan_conn.commit()
                            finally:
                                orphan_conn.close()
                except Exception as cleanup_exc:
                    print("vault: failed to retire replacement candidate:", cleanup_exc)
            self._wallet_backup_state(
                wallet_id, wallet_code, previous_file_id, "error", str(exc)[:300],
                int(config["key_version"]), now,
            )
            return {"ok": False, "status": "error", "error": str(exc)[:300]}

    def _wallet_backup_state(self, wallet_id, wallet_code, file_id, status,
                             error, key_version, now):
        conn = self.db()
        try:
            conn.execute(
                "INSERT INTO vault_wallet_backups "
                "(wallet_id,wallet_code,file_id,status,error,key_version,verified_at,"
                "last_audit_at,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,NULL,NULL,?,?) "
                "ON CONFLICT(wallet_id) DO UPDATE SET "
                "wallet_code=excluded.wallet_code,file_id=excluded.file_id,"
                "status=excluded.status,error=excluded.error,key_version=excluded.key_version,"
                # MS-13: an attestation is invalidated only when the stored
                # container actually changes.  A benign re-backfill that keeps
                # the same file_id must not silently regress the verified
                # counter, and audit history is independent of the file.
                "verified_at=CASE WHEN vault_wallet_backups.file_id IS excluded.file_id "
                "THEN vault_wallet_backups.verified_at ELSE NULL END,"
                "last_audit_at=vault_wallet_backups.last_audit_at,"
                "updated_at=excluded.updated_at",
                (int(wallet_id), wallet_code, file_id, status, error,
                 key_version, now, now),
            )
            conn.commit()
        finally:
            conn.close()

    def _record_orphan(self, conn, backend, key, error):
        """Track a stored object that could not be deleted."""
        conn.execute(
            "INSERT INTO vault_orphans "
            "(storage_backend,storage_key,error,created_at,resolved_at) "
            "VALUES (?,?,?,?,NULL)",
            (backend, key, str(error)[:500], self.now_iso()),
        )

    def _retire_wallet_backup_file(self, file_id, reason="retired"):
        """Soft-retire a superseded backup, deleting storage only after replacement.

        Database history is retained.  A failed object delete is recorded for later
        reconciliation rather than being silently forgotten.
        """
        if not file_id:
            return True
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT id,storage_backend,storage_key,stored_name,deleted_at "
                "FROM vault_files WHERE id=?",
                (str(file_id),),
            ).fetchone()
            if not row:
                return True
            backend = row["storage_backend"] or "local"
            key = row["stored_name"] if backend == "local" else row["storage_key"]
            delete_error = None
            if key:
                try:
                    self.storage.delete(backend, key)
                except StorageNotFound:
                    pass
                except Exception as exc:
                    delete_error = exc
                    self._record_orphan(conn, backend, key, exc)
                    print(
                        "vault: orphaned retired wallet backup object",
                        backend, key, "delete failed:", exc,
                    )
            conn.execute(
                "UPDATE vault_files SET deleted_at=COALESCE(deleted_at,?),updated_at=? "
                "WHERE id=?",
                (self.now_iso(), self.now_iso(), str(file_id)),
            )
            conn.commit()
            return delete_error is None
        finally:
            conn.close()

    def purge_wallet_backup(self, wallet_id):
        """Explicit rollback cleanup; never used by automatic maintenance."""
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT b.file_id FROM vault_wallet_backups b WHERE b.wallet_id=?",
                (int(wallet_id),),
            ).fetchone()
            file_id = row["file_id"] if row else None
            conn.execute(
                "DELETE FROM vault_wallet_backups WHERE wallet_id=?",
                (int(wallet_id),),
            )
            conn.commit()
        finally:
            conn.close()
        if file_id:
            self._retire_wallet_backup_file(file_id, reason="explicit_rollback")
        return True

    # MS-03: reasons that describe the stored object as genuinely absent or
    # wrong.  Anything outside this set (notably "storage_unavailable" and
    # "metadata_mismatch") must never trigger a destructive repair.
    PURGEABLE_AUDIT_REASONS = frozenset({
        "missing", "vault_file_missing", "stored_object_missing",
        "stored_size_mismatch",
    })

    @staticmethod
    def _storage_error_is_missing(exc):
        """True only for the typed, positive object-not-found condition."""
        return isinstance(exc, (FileNotFoundError, StorageNotFound))

    def wallet_backup_audit(self, mark_unhealthy=False):
        """Verify that every wallet has a ready backup object of the expected size.

        Every storage HEAD happens with NO write open; the audit's own writes
        are collected and applied in one short transaction at the end. They
        used to be executed inside the loop, so the first UPDATE opened the
        write and the next 87 R2 round-trips ran inside it — about 15 seconds
        of the one writer slot, at every boot and every six hours, which is
        exactly how «موزیک» failed to save a play position with «database is
        locked» 34 seconds after the 2026-09-19 deploy
        (sqlite-single-writer-trap).
        """
        conn = self.db()
        now = self.now_iso()
        issues = []
        ready = 0
        verified = 0
        writes = []
        try:
            try:
                rows = conn.execute(
                    "SELECT w.id wallet_id,w.wallet_code,w.address,"
                    "b.file_id,b.status,b.verified_at,"
                    "f.id vault_file_id,f.storage_backend,f.storage_key,f.stored_name,"
                    "f.cipher_size,f.deleted_at,f.source_kind,f.source_ref "
                    "FROM tg_wallets w "
                    "LEFT JOIN vault_wallet_backups b ON b.wallet_id=w.id "
                    "LEFT JOIN vault_files f ON f.id=b.file_id "
                    "ORDER BY w.id"
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table: tg_wallets" not in str(exc):
                    raise
                rows = []
            for row in rows:
                code = row["wallet_code"] or "W%06d" % row["wallet_id"]
                reason = None
                if row["status"] != "ready":
                    reason = row["status"] or "missing"
                elif not row["vault_file_id"] or row["deleted_at"] is not None:
                    reason = "vault_file_missing"
                elif row["source_kind"] != "wallet" or row["source_ref"] != code:
                    reason = "metadata_mismatch"
                else:
                    backend = row["storage_backend"] or "local"
                    key = row["stored_name"] if backend == "local" else row["storage_key"]
                    try:
                        info = self.storage.head(backend, key)
                        if int(info.get("size") or -1) != int(row["cipher_size"] or 0):
                            reason = "stored_size_mismatch"
                    except Exception as exc:
                        # MS-03: a HEAD failure is not proof that the object is
                        # gone.  R2 timeouts, 5xx responses, throttling and
                        # expired credentials all raise StorageError here, and
                        # callers purge on "stored_object_missing".  Only a
                        # definite not-found may be reported as missing.
                        reason = ("stored_object_missing"
                                  if self._storage_error_is_missing(exc)
                                  else "storage_unavailable")
                if reason:
                    issues.append({
                        "walletId": int(row["wallet_id"]),
                        "walletCode": code,
                        "reason": reason,
                    })
                    if mark_unhealthy:
                        if reason == "storage_unavailable":
                            # An unreachable backend is an inconclusive audit, not
                            # evidence that the backup or its verification vanished.
                            writes.append((
                                "UPDATE vault_wallet_backups SET error=?,last_audit_at=?,"
                                "updated_at=? WHERE wallet_id=?",
                                (reason, now, now, int(row["wallet_id"])),
                            ))
                        else:
                            writes.append((
                                "INSERT INTO vault_wallet_backups "
                                "(wallet_id,wallet_code,file_id,status,error,key_version,verified_at,"
                                "last_audit_at,created_at,updated_at) "
                                "VALUES (?,?,?,'error',?,NULL,NULL,?,?,?) "
                                "ON CONFLICT(wallet_id) DO UPDATE SET "
                                "status='error',error=excluded.error,verified_at=NULL,"
                                "last_audit_at=excluded.last_audit_at,updated_at=excluded.updated_at",
                                (int(row["wallet_id"]), code, row["file_id"], reason,
                                 now, now, now),
                            ))
                else:
                    ready += 1
                    if row["verified_at"]:
                        verified += 1
                    writes.append((
                        "UPDATE vault_wallet_backups SET last_audit_at=?,error=NULL "
                        "WHERE wallet_id=?",
                        (now, int(row["wallet_id"])),
                    ))
            for sql, params in writes:
                conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()
        return {
            "total": len(rows),
            "ready": ready,
            "verified": verified,
            "unhealthy": len(issues),
            "issues": issues[:100],
            "auditedAt": now,
        }

    def create_wallet_recovery_challenge(self, *, file_id, wallet_id):
        """Issue a short-lived proof challenge bound to one backup container."""
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT w.id,b.file_id,b.status,f.cipher_sha256 "
                "FROM tg_wallets w JOIN vault_wallet_backups b ON b.wallet_id=w.id "
                "JOIN vault_files f ON f.id=b.file_id AND f.deleted_at IS NULL "
                "WHERE w.id=? AND b.file_id=?",
                (int(wallet_id), str(file_id)),
            ).fetchone()
            if not row or row["status"] != "ready":
                raise ValueError("wallet backup is not ready")
            challenge_id = "vrc_" + secrets.token_hex(16)
            challenge = os.urandom(32)
            now_epoch = int(time.time())
            conn.execute(
                "DELETE FROM vault_recovery_challenges "
                "WHERE used_at IS NOT NULL OR expires_at<?",
                (now_epoch,),
            )
            conn.execute(
                "INSERT INTO vault_recovery_challenges "
                "(challenge_id,wallet_id,file_id,challenge_b64,cipher_sha256,"
                "expires_at,used_at,created_at) VALUES (?,?,?,?,?,?,NULL,?)",
                (
                    challenge_id,
                    int(wallet_id),
                    str(file_id),
                    base64.b64encode(challenge).decode("ascii"),
                    str(row["cipher_sha256"] or ""),
                    now_epoch + 300,
                    self.now_iso(),
                ),
            )
            conn.commit()
            return {
                "challengeId": challenge_id,
                "challenge": base64.b64encode(challenge).decode("ascii"),
                "expiresIn": 300,
                "cipherSha256": str(row["cipher_sha256"] or ""),
            }
        finally:
            conn.close()

    @staticmethod
    def _recovery_proof_message(challenge_id, challenge_b64, wallet_id,
                                file_id, cipher_sha256):
        return (
            "mohsen-wallet-recovery-proof-v1\n%s\n%s\n%s\n%s\n%s"
            % (
                challenge_id,
                challenge_b64,
                int(wallet_id),
                file_id,
                cipher_sha256,
            )
        ).encode("utf-8")

    def verify_wallet_recovery_proof(self, *, challenge_id, proof_b64):
        """Verify proof derived from the actually decrypted wallet private key."""
        import crypto_wallet

        try:
            supplied = base64.b64decode(str(proof_b64 or ""), validate=True)
        except Exception as exc:
            raise ValueError("invalid recovery proof") from exc
        if len(supplied) != 32:
            raise ValueError("invalid recovery proof")

        conn = self.db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT c.*,w.wallet_code,w.address,w.secret_enc,b.status,"
                "f.source_kind,f.source_ref,f.deleted_at "
                "FROM vault_recovery_challenges c "
                "JOIN tg_wallets w ON w.id=c.wallet_id "
                "JOIN vault_wallet_backups b ON b.wallet_id=w.id AND b.file_id=c.file_id "
                "JOIN vault_files f ON f.id=c.file_id "
                "WHERE c.challenge_id=?",
                (str(challenge_id),),
            ).fetchone()
            now_epoch = int(time.time())
            if (
                not row
                or row["used_at"] is not None
                or int(row["expires_at"]) < now_epoch
                or row["status"] != "ready"
                or row["deleted_at"] is not None
            ):
                raise ValueError("recovery challenge is invalid or expired")
            expected_code = row["wallet_code"] or "W%06d" % int(row["wallet_id"])
            if row["source_kind"] != "wallet" or row["source_ref"] != expected_code:
                raise ValueError("wallet recovery metadata does not match")
            secret = crypto_wallet.decrypt_secret(row["secret_enc"])
            proof_key = hashlib.sha256(str(secret).encode("utf-8")).digest()
            message = self._recovery_proof_message(
                row["challenge_id"], row["challenge_b64"], row["wallet_id"],
                row["file_id"], row["cipher_sha256"],
            )
            expected = hmac.new(proof_key, message, hashlib.sha256).digest()
            if not hmac.compare_digest(supplied, expected):
                raise ValueError("recovery proof did not match")
            now = self.now_iso()
            updated = conn.execute(
                "UPDATE vault_recovery_challenges SET used_at=? "
                "WHERE challenge_id=? AND used_at IS NULL",
                (now_epoch, row["challenge_id"]),
            )
            if updated.rowcount != 1:
                raise ValueError("recovery challenge was already used")
            conn.execute(
                "UPDATE vault_wallet_backups SET verified_at=?,last_audit_at=?,error=NULL "
                "WHERE wallet_id=? AND file_id=?",
                (now, now, int(row["wallet_id"]), row["file_id"]),
            )
            conn.commit()
            return {
                "walletId": int(row["wallet_id"]),
                "walletCode": expected_code,
                "verifiedAt": now,
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _encrypt_wallet_payload(public_key_spki_b64, payload):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        public_key = serialization.load_der_public_key(
            base64.b64decode(public_key_spki_b64)
        )
        if not isinstance(public_key, rsa.RSAPublicKey) or public_key.key_size < 3072:
            raise ValueError("vault public key is not RSA-3072 or stronger")
        data_key = os.urandom(32)
        nonce = os.urandom(12)
        aad = b"mohsen-wallet-backup-v1"
        plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ciphertext = AESGCM(data_key).encrypt(nonce, plaintext, aad)
        wrapped_key = public_key.encrypt(
            data_key,
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=b"mohsen-wallet-backup-v1",
            ),
        )
        return {
            "version": 1,
            "algorithm": "RSA-OAEP-3072-SHA256+AES-256-GCM",
            "wrapped_key": base64.b64encode(wrapped_key).decode(),
            "nonce": base64.b64encode(nonce).decode(),
            "ciphertext": base64.b64encode(ciphertext).decode(),
            "aad": base64.b64encode(aad).decode(),
        }
