"""Linux WeChat 4.x read-only backend reusing PlainSQLiteReader with WAL-aware refresh."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Protocol

from linux_reader.models import LinuxReaderConfig, LinuxReaderHealth
from wxexport_reader.parser import PlainSQLiteReader, strip_account_suffix

logger = logging.getLogger(__name__)

_SQLITE_HEADER = b"SQLite format 3\x00"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class LinuxReadBackend(Protocol):
    def health(self) -> LinuxReaderHealth: ...

    def list_sessions(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]: ...

    def list_contacts(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]: ...

    def get_chatlog(self, talker: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]: ...

    def get_chatroom(self, *, keyword: str = "") -> list[dict[str, Any]]: ...

    def close(self) -> None: ...


def discover_linux_wechat_account_dir(
    configured_root: Optional[Path] = None,
    *,
    account_hint: Optional[str] = None,
    extra_roots: Optional[list[Path]] = None,
) -> Optional[Path]:
    """Locate a Linux WeChat 4.x account directory containing ``db_storage/message/message_0.db``."""
    hint = (account_hint or "").strip().lower()
    hint_base = strip_account_suffix(hint).lower() if hint else ""

    roots: list[Path] = []
    if configured_root is not None:
        roots.append(configured_root)
    else:
        for cand in (
            Path.home() / "Documents" / "xwechat_files",
            Path.home() / ".local" / "share" / "xwechat_files",
            Path("/config/Documents/xwechat_files"),  # linuxserver/docker-weixin default mount
            Path("/config/xwechat_files"),
        ):
            if cand not in roots:
                roots.append(cand)
    for extra in extra_roots or []:
        if extra not in roots:
            roots.append(extra)

    matched: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        # Direct account directory provided
        if (root / "db_storage" / "message" / "message_0.db").is_file():
            matched.append(root)
            continue
        for child in sorted(root.iterdir()):
            if child.is_dir() and (child / "db_storage" / "message" / "message_0.db").is_file():
                matched.append(child)

    if not matched:
        return None
    if hint:
        for cand in matched:
            cname = cand.name.lower()
            if cname == hint or strip_account_suffix(cname) == hint_base:
                return cand
    return matched[0]


def _core_db_paths(root: Path) -> dict[str, Path]:
    db_storage = root / "db_storage"
    if not db_storage.is_dir():
        return {}
    out: dict[str, Path] = {}
    for rel in ("db_storage/contact/contact.db", "db_storage/session/session.db"):
        p = root / rel
        if p.is_file():
            out[rel] = p
    msg_dir = db_storage / "message"
    if msg_dir.is_dir():
        for p in sorted(msg_dir.glob("message_*.db")):
            if re.fullmatch(r"message_\d+\.db", p.name) and p.is_file():
                out[p.relative_to(root).as_posix()] = p
    return out


def _snapshot_fingerprints(db_paths: dict[str, Path]) -> dict[str, tuple[int, int, Optional[int], Optional[int]]]:
    fp: dict[str, tuple[int, int, Optional[int], Optional[int]]] = {}
    for rel, src in db_paths.items():
        try:
            st = src.stat()
        except OSError:
            continue
        wal = src.parent / (src.name + "-wal")
        wal_size: Optional[int] = None
        wal_mtime_ns: Optional[int] = None
        if wal.is_file():
            try:
                wst = wal.stat()
                wal_size = wst.st_size
                wal_mtime_ns = wst.st_mtime_ns
            except OSError:
                pass
        fp[rel] = (st.st_size, st.st_mtime_ns, wal_size, wal_mtime_ns)
    return fp


def _is_plain_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(16) == _SQLITE_HEADER
    except OSError:
        return False


def _extract_hex_key(keys_data: dict[str, Any], rel: str) -> str:
    """Resolve a 64-hex SQLCipher key for ``rel`` from flexible keys.json schemas."""
    entry = keys_data.get(rel) or keys_data.get(Path(rel).name) or keys_data.get("default")
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        for k in ("aes", "key", "enc_key", "raw_key"):
            val = str(entry.get(k) or "").strip()
            if val:
                return val
    return ""


def _decrypt_one_db_with_sqlcipher(src_db: Path, dst_db: Path, hex_key: str) -> None:
    """Decrypt a single SQLCipher 4 WeChat DB (plus its WAL if present) into ``dst_db``."""
    sqlcipher_bin = shutil.which("sqlcipher")
    if not sqlcipher_bin:
        raise RuntimeError(
            "sqlcipher CLI not found on PATH; install sqlcipher or configure LINUX_READER_DECRYPT_CMD / LINUX_READER_PLAIN_DIR"
        )
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    # Copy source DB + WAL to a temporary working copy so original WeChat files are NEVER modified
    work_dir = dst_db.parent / f".work_{dst_db.stem}"
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        work_src = work_dir / src_db.name
        shutil.copy2(src_db, work_src)
        for suffix in ("-wal", "-shm"):
            sidecar = src_db.parent / (src_db.name + suffix)
            if sidecar.is_file():
                shutil.copy2(sidecar, work_dir / sidecar.name)

        tmp_out = dst_db.with_suffix(".db.tmp")
        if tmp_out.exists():
            tmp_out.unlink()

        key_literal = hex_key if hex_key.startswith("x'") else f"x'{hex_key}'"
        escaped_out = str(tmp_out).replace("'", "''")
        script = (
            f'PRAGMA key = "{key_literal}";\n'
            "PRAGMA cipher_compatibility = 4;\n"
            "PRAGMA cipher_page_size = 4096;\n"
            "PRAGMA kdf_iter = 256000;\n"
            f"ATTACH DATABASE '{escaped_out}' AS plaintext KEY '';\n"
            "SELECT sqlcipher_export('plaintext');\n"
            "DETACH DATABASE plaintext;\n"
        )
        proc = subprocess.run(
            [sqlcipher_bin, str(work_src)],
            input=script,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        if proc.returncode != 0 or not tmp_out.is_file() or not _is_plain_sqlite(tmp_out):
            raise RuntimeError(f"sqlcipher export failed for {src_db.name}: {proc.stderr.strip() or proc.stdout.strip()[:160]}")
        tmp_out.replace(dst_db)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


class LiveLinuxReadBackend:
    """WAL-aware Linux WeChat 4.x read backend supporting plain mirror, external decryptor, or sqlcipher keys."""

    def __init__(self, config: LinuxReaderConfig) -> None:
        self.config = config
        self._lock = threading.RLock()
        self._reader: Optional[PlainSQLiteReader] = None
        self._last_fp: dict[str, tuple[int, int, Optional[int], Optional[int]]] = {}
        self._last_refresh_mono: float = 0.0
        self._last_health = LinuxReaderHealth(
            status="degraded",
            database_ready=False,
            error_code="NOT_INITIALIZED",
            detail="linux_reader has not scanned yet",
        )

    def _ensure_cache_dir(self) -> Path:
        cache_dir = self.config.cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(cache_dir, 0o700)
        except OSError:
            pass
        return cache_dir

    def _close_reader_unlocked(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None

    def _determine_mode(self) -> str:
        if self.config.plain_dir is not None:
            return "plain_dir"
        if self.config.decrypt_cmd:
            return "decrypt_cmd"
        if self.config.keys_file is not None:
            return "sqlcipher"
        return "plain_dir"

    def refresh(self, *, force: bool = False) -> LinuxReaderHealth:
        with self._lock:
            now_mono = time.monotonic()
            if (
                not force
                and self._reader is not None
                and self._last_health.database_ready
                and (now_mono - self._last_refresh_mono) < self.config.min_refresh_interval_s
            ):
                return self._last_health
            self._last_refresh_mono = now_mono
            mode = self._determine_mode()

            try:
                if mode == "plain_dir":
                    plain_root = self.config.plain_dir
                    if plain_root is None:
                        raise FileNotFoundError(
                            "Configure LINUX_READER_PLAIN_DIR (decrypted db_storage root), "
                            "LINUX_READER_DECRYPT_CMD, or LINUX_READER_KEYS_FILE + LINUX_READER_WECHAT_ROOT"
                        )
                    if not plain_root.is_dir():
                        raise FileNotFoundError(f"LINUX_READER_PLAIN_DIR not found: {plain_root}")
                    db_paths = _core_db_paths(plain_root)
                    if "db_storage/message/message_0.db" not in db_paths:
                        raise FileNotFoundError(f"message_0.db not found under {plain_root}")
                    if not _is_plain_sqlite(db_paths["db_storage/message/message_0.db"]):
                        raise RuntimeError(
                            "message_0.db under LINUX_READER_PLAIN_DIR is encrypted; "
                            "provide a decrypted mirror or configure LINUX_READER_DECRYPT_CMD / LINUX_READER_KEYS_FILE"
                        )
                    current_fp = _snapshot_fingerprints(db_paths)
                    if force or self._reader is None or current_fp != self._last_fp:
                        self._close_reader_unlocked()
                        account_id = (self.config.account or plain_root.name or "wxid_linux").strip()
                        self._reader = PlainSQLiteReader(plain_root, account_wxid=account_id)
                        self._last_fp = current_fp
                    wxid = (self.config.account or plain_root.name or "").strip()
                else:
                    src_root = discover_linux_wechat_account_dir(
                        self.config.wechat_root,
                        account_hint=self.config.account,
                    )
                    if src_root is None:
                        raise FileNotFoundError(
                            "No Linux WeChat 4.x account directory with db_storage/message/message_0.db found; "
                            "set LINUX_READER_WECHAT_ROOT"
                        )
                    src_dbs = _core_db_paths(src_root)
                    current_fp = _snapshot_fingerprints(src_dbs)
                    cache_dir = self._ensure_cache_dir()
                    plain_root = cache_dir / "plain4" / src_root.name
                    changed_rels = {rel for rel, fp in current_fp.items() if self._last_fp.get(rel) != fp}

                    if force or self._reader is None or bool(changed_rels):
                        self._close_reader_unlocked()
                        plain_root.mkdir(parents=True, exist_ok=True)
                        if mode == "decrypt_cmd":
                            formatted = self.config.decrypt_cmd.format(
                                src_root=str(src_root),
                                plain_dir=str(plain_root),
                                keys_file=str(self.config.keys_file or ""),
                            )
                            proc = subprocess.run(
                                shlex.split(formatted),
                                capture_output=True,
                                text=True,
                                timeout=60.0,
                                check=False,
                            )
                            if proc.returncode != 0:
                                raise RuntimeError(
                                    f"LINUX_READER_DECRYPT_CMD exited {proc.returncode}: "
                                    f"{(proc.stderr or proc.stdout).strip()[:240]}"
                                )
                        else:
                            if self.config.keys_file is None or not self.config.keys_file.is_file():
                                raise FileNotFoundError(f"LINUX_READER_KEYS_FILE not found: {self.config.keys_file}")
                            keys_data = json.loads(self.config.keys_file.read_text(encoding="utf-8"))
                            targets = changed_rels or set(src_dbs.keys())
                            for rel in sorted(targets):
                                src_db = src_dbs[rel]
                                dst_db = plain_root / rel
                                if _is_plain_sqlite(src_db):
                                    dst_db.parent.mkdir(parents=True, exist_ok=True)
                                    shutil.copy2(src_db, dst_db)
                                else:
                                    hex_key = _extract_hex_key(keys_data, rel)
                                    if not hex_key:
                                        raise RuntimeError(f"No SQLCipher key found for {rel} in {self.config.keys_file}")
                                    _decrypt_one_db_with_sqlcipher(src_db, dst_db, hex_key)

                        if not (plain_root / "db_storage" / "message" / "message_0.db").is_file():
                            raise FileNotFoundError(f"Decrypted message_0.db missing under {plain_root}")
                        account_id = (self.config.account or src_root.name).strip()
                        self._reader = PlainSQLiteReader(plain_root, account_wxid=account_id)
                        self._last_fp = current_fp
                    wxid = (self.config.account or src_root.name).strip()

                self_wxid = self._reader.resolve_self_wxid() if self._reader else strip_account_suffix(wxid)
                self._last_health = LinuxReaderHealth(
                    status="ok",
                    mode=mode,
                    wxid=wxid,
                    self_wxid=self_wxid,
                    database_ready=True,
                    last_scan_at=_now_iso(),
                )
            except (Exception, sqlite3.Error) as exc:
                msg = str(exc).strip() or type(exc).__name__
                low = msg.lower()
                if "not found" in low or "missing" in low:
                    err_code = "DATA_DIR_NOT_FOUND"
                elif "key" in low or "sqlcipher" in low or "encrypted" in low:
                    err_code = "DECRYPT_OR_KEY_ERROR"
                else:
                    err_code = "LINUX_READER_ERROR"
                logger.warning("linux_reader degraded (%s): %s", err_code, msg)
                self._close_reader_unlocked()
                self._last_health = LinuxReaderHealth(
                    status="degraded",
                    mode=mode,
                    wxid=self.config.account or "",
                    database_ready=False,
                    last_scan_at=_now_iso(),
                    error_code=err_code,
                    detail=msg[:300],
                )
            return self._last_health

    def _require_reader(self) -> PlainSQLiteReader:
        health = self.refresh()
        if not health.database_ready or self._reader is None:
            raise RuntimeError(f"{health.error_code or 'READER_DEGRADED'}: {health.detail}")
        return self._reader

    def health(self) -> LinuxReaderHealth:
        return self.refresh()

    def list_sessions(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return self._require_reader().list_sessions(keyword=keyword, limit=limit)

    def list_contacts(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return self._require_reader().list_contacts(keyword=keyword, limit=limit)

    def get_chatlog(self, talker: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            return self._require_reader().get_messages(talker, limit=limit, offset=offset)

    def get_chatroom(self, *, keyword: str = "") -> list[dict[str, Any]]:
        with self._lock:
            return self._require_reader().get_chatroom(keyword=keyword)

    def close(self) -> None:
        with self._lock:
            self._close_reader_unlocked()
