"""wxexport-backed read-only backend with WAL-aware refresh and safe failure diagnostics."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from wxexport_reader.models import ReaderConfig, ReaderHealth
from wxexport_reader.parser import PlainSQLiteReader, strip_account_suffix

logger = logging.getLogger(__name__)

_CORE_DB_RE = re.compile(
    r"^db_storage/(?:contact/contact\.db|session/session\.db|message/message_\d+\.db)$"
)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class WxExportBackend(Protocol):
    """Protocol implemented by both live wxexport backend and test fakes."""

    def health(self) -> ReaderHealth: ...

    def list_sessions(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]: ...

    def list_contacts(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]: ...

    def get_chatlog(self, talker: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]: ...

    def get_chatroom(self, *, keyword: str = "") -> list[dict[str, Any]]: ...

    def close(self) -> None: ...


class LiveWxExportBackend:
    """Delegates discovery, key capture, and SQLCipher+WAL decryption to ``wxexport``."""

    def __init__(
        self,
        config: ReaderConfig,
        *,
        process_pids_fn: Optional[Callable[[], list[int]]] = None,
        require_wechat_process: bool = True,
    ) -> None:
        self.config = config
        self._process_pids_fn = process_pids_fn
        self._require_wechat_process = require_wechat_process
        self._lock = threading.RLock()
        self._reader: Optional[PlainSQLiteReader] = None
        self._account: Any = None
        self._keys: dict[str, dict[str, Any]] = {}
        self._plain_root: Optional[Path] = None
        self._last_fp: dict[str, tuple[int, int, Optional[int], Optional[int]]] = {}
        self._last_wechat_pids: tuple[int, ...] = ()
        self._last_logged_state: tuple[str, Optional[str]] = ("", None)
        self._last_refresh_mono: float = 0.0
        self._last_health = ReaderHealth(
            status="waiting",
            wechat_running=False,
            database_ready=False,
            error_code="NOT_INITIALIZED",
            detail="Waiting for initial WeChat process check",
        )

    def _find_wechat_pids(self) -> tuple[int, ...]:
        if callable(self._process_pids_fn):
            try:
                return tuple(sorted(int(p) for p in self._process_pids_fn() if int(p) > 0))
            except Exception:
                return ()
        try:
            from wxexport.key.memory4 import find_pids

            found = find_pids(("Weixin.exe", "WeChat.exe"))
            return tuple(sorted(int(p) for p in (found or []) if int(p) > 0))
        except Exception:
            return ()

    def _log_state_transition(self, status: str, error_code: Optional[str], message: str) -> None:
        sig = (status, error_code)
        if sig == self._last_logged_state:
            return
        self._last_logged_state = sig
        if status == "ok":
            logger.info("wxexport backend ready: %s", message)
        elif status == "waiting":
            logger.info("wxexport backend waiting (%s): %s", error_code or "WAITING", message)
        else:
            logger.warning("wxexport backend degraded (%s): %s", error_code or "DEGRADED", message)

    def _ensure_cache_dir(self) -> Path:
        cache_dir = self.config.cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(cache_dir, 0o700)
            except OSError:
                pass
        return cache_dir

    @staticmethod
    def _discover_wechat_root(
        configured: Optional[Path],
        default_fn: Any,
        *,
        discover_fn: Any = None,
        account_hint: Optional[str] = None,
    ) -> Path:
        if configured is not None:
            return configured

        candidates: list[Path] = []
        default_root = Path(default_fn())
        candidates.append(default_root)
        home_modern = Path.home() / "xwechat_files"
        if home_modern not in candidates:
            candidates.append(home_modern)
        if os.name == "nt":
            for drive in ("C:", "D:", "E:", "F:", "G:"):
                cand = Path(f"{drive}\\xwechat_files")
                if cand not in candidates:
                    candidates.append(cand)

        if discover_fn is not None:
            fallback_4x: Optional[Path] = None
            for cand in candidates:
                if not cand.is_dir():
                    continue
                try:
                    found = [a for a in discover_fn(cand) if getattr(a, "version", "") == "4.x"]
                except Exception:
                    continue
                if not found:
                    continue
                if account_hint and any(getattr(a, "wxid", "") == account_hint for a in found):
                    return cand
                if fallback_4x is None:
                    fallback_4x = cand
            if fallback_4x is not None:
                return fallback_4x

        for cand in candidates:
            if cand.is_dir():
                return cand
        return default_root

    @staticmethod
    def _core_db_paths(account_root: Path) -> dict[str, Path]:
        db_storage = account_root / "db_storage"
        if not db_storage.is_dir():
            return {}
        out: dict[str, Path] = {}
        for rel in ("db_storage/contact/contact.db", "db_storage/session/session.db"):
            p = account_root / rel
            if p.is_file():
                out[rel] = p
        msg_dir = db_storage / "message"
        if msg_dir.is_dir():
            for p in sorted(msg_dir.glob("message_*.db")):
                if re.fullmatch(r"message_\d+\.db", p.name) and p.is_file():
                    rel = p.relative_to(account_root).as_posix()
                    out[rel] = p
        return out

    @staticmethod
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

    @staticmethod
    def _invalidate_changed_markers(plain_root: Path, changed_rels: set[str]) -> None:
        """Ensure wxexport decrypt_all4 re-merges WAL even when changes happen within the same second."""
        marker_path = plain_root / ".decrypted.json"
        if not changed_rels or not marker_path.is_file():
            return
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            updated = False
            for rel in changed_rels:
                if rel in marker:
                    del marker[rel]
                    updated = True
            if updated:
                marker_path.write_text(json.dumps(marker, indent=2), encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def _classify_error(exc: BaseException) -> tuple[str, str]:
        msg = str(exc).strip() or type(exc).__name__
        lower = msg.lower()
        if "未发现可用的微信数据目录" in msg or "not found" in lower or "does not exist" in lower:
            return "DATA_DIR_NOT_FOUND", msg
        if "process not running" in lower or "未检测到微信进程" in msg:
            return "WECHAT_PROCESS_NOT_FOUND", msg
        if "多个账号" in msg or "未找到账号" in msg:
            return "ACCOUNT_SELECTION_ERROR", msg
        if "未能获取" in msg or "密钥" in msg:
            return "KEY_CAPTURE_FAILED", msg
        if "wal" in lower:
            return "WAL_CORRUPT_OR_BUSY", msg
        if "permission" in lower or "winerror 32" in lower or "locked" in lower:
            return "DATABASE_BUSY_OR_MIGRATING", msg
        return "WXEXPORT_ERROR", msg

    def _close_reader_unlocked(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None

    def _capture_or_validate_keys(
        self,
        settings: Any,
        account: Any,
        db_paths: dict[str, Path],
        *,
        force_recapture: bool = False,
    ) -> dict[str, dict[str, Any]]:
        from wxexport.crypto import db_page1_ok
        from wxexport.key.memory4 import capture_keys, load_cache, save_cache

        key_path = settings.key4_path_for(account.wxid)
        valid: dict[str, dict[str, Any]] = {}

        if not force_recapture:
            cached = self._keys or load_cache(key_path)
            if not cached and settings.key4_path.exists():
                cached = load_cache(settings.key4_path)
            for rel, info in (cached or {}).items():
                if not _CORE_DB_RE.match(rel):
                    continue
                src = db_paths.get(rel)
                if src is None:
                    continue
                try:
                    aes_key = bytes.fromhex(info["aes"])
                except (KeyError, ValueError, TypeError):
                    continue
                if db_page1_ok(src, aes_key):
                    valid[rel] = info

        missing = [rel for rel in db_paths if rel not in valid]
        if missing or force_recapture:
            try:
                from wxexport.key.memory4 import find_pids

                if not find_pids(("Weixin.exe",)):
                    raise RuntimeError("WeChat 4.x process not running (Weixin.exe not found); start and log in to WeChat")
            except ImportError:
                pass
            captured = capture_keys(account.root, lambda _m: None)
            if captured:
                merged = dict(valid)
                for rel, info in captured.items():
                    if _CORE_DB_RE.match(rel):
                        merged[rel] = info
                save_cache(key_path, captured)
                valid = merged

        if "db_storage/message/message_0.db" not in valid or "db_storage/contact/contact.db" not in valid:
            raise RuntimeError(
                "Failed to obtain valid WeChat 4.x keys for message_0.db/contact.db; "
                "ensure WeChat is running and logged into the target account"
            )
        return valid

    def refresh(self, *, force: bool = False) -> ReaderHealth:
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

            wechat_pids: tuple[int, ...] = ()
            if self._require_wechat_process:
                wechat_pids = self._find_wechat_pids()
                if not wechat_pids:
                    self._close_reader_unlocked()
                    self._last_wechat_pids = ()
                    detail = "Waiting for WeChat process (Weixin.exe) to start and log in"
                    self._log_state_transition("waiting", "WECHAT_PROCESS_NOT_FOUND", detail)
                    self._last_health = ReaderHealth(
                        status="waiting",
                        wxid=getattr(self._account, "wxid", "") or (self.config.account or ""),
                        client_version=str(getattr(self._account, "client_version", "") or ""),
                        wechat_running=False,
                        database_ready=False,
                        last_scan_at=_now_iso(),
                        error_code="WECHAT_PROCESS_NOT_FOUND",
                        detail=detail,
                    )
                    return self._last_health

            pid_restarted = bool(self._last_wechat_pids and wechat_pids and wechat_pids != self._last_wechat_pids)

            try:
                from wxexport.config import Settings, default_wechat_root
                from wxexport.ops.pipeline import _auto_logged_in4, decrypt_all4
                from wxexport.source.discovery import discover, pick_account
            except ImportError as exc:
                detail = f"wxexport package is not installed: {exc}"
                self._log_state_transition("degraded", "WXEXPORT_NOT_INSTALLED", detail)
                self._last_health = ReaderHealth(
                    status="degraded",
                    wechat_running=bool(wechat_pids),
                    database_ready=False,
                    last_scan_at=_now_iso(),
                    error_code="WXEXPORT_NOT_INSTALLED",
                    detail=detail,
                )
                return self._last_health

            try:
                cache_dir = self._ensure_cache_dir()
                wechat_root = self._discover_wechat_root(
                    self.config.wechat_root,
                    default_wechat_root,
                    discover_fn=discover,
                    account_hint=self.config.account,
                )
                if not wechat_root.is_dir():
                    raise FileNotFoundError(f"WeChat data directory not found: {wechat_root}")

                settings = Settings(
                    wechat_root=wechat_root,
                    work_dir=cache_dir,
                    export_dir=cache_dir / "export",
                    account=self.config.account,
                    with_media=False,
                )
                settings.ensure_dirs()

                accounts = discover(wechat_root)
                if not accounts:
                    raise FileNotFoundError(f"No WeChat accounts found under {wechat_root}")

                if self.config.account:
                    account = pick_account(accounts, self.config.account, prompt=False)
                elif len(accounts) == 1:
                    account = accounts[0]
                else:
                    account = _auto_logged_in4(accounts, settings, lambda _m: None, persist_key=True)
                    if account is None:
                        names = ", ".join(a.wxid for a in accounts)
                        raise RuntimeError(
                            f"Multiple WeChat accounts found ({names}); could not detect active login. "
                            "Ensure WeChat is running or set WXEXPORT_ACCOUNT."
                        )

                if account.version != "4.x":
                    raise RuntimeError(
                        f"Account {account.wxid} uses WeChat {account.version}; wxexport backend targets 4.x DBs"
                    )

                account_changed = self._account is None or self._account.root != account.root
                db_paths = self._core_db_paths(account.root)
                if "db_storage/message/message_0.db" not in db_paths:
                    raise FileNotFoundError(f"message_0.db not found under {account.root}")

                current_fp = self._snapshot_fingerprints(db_paths)
                changed_rels = {
                    rel
                    for rel, fp in current_fp.items()
                    if self._last_fp.get(rel) != fp
                }

                need_decrypt = force or account_changed or pid_restarted or self._reader is None or bool(changed_rels)
                if need_decrypt:
                    # Must release plain SQLite handles BEFORE overwriting files on Windows (WinError 32).
                    self._close_reader_unlocked()
                    keys = self._capture_or_validate_keys(
                        settings,
                        account,
                        db_paths,
                        force_recapture=(account_changed or pid_restarted),
                    )
                    self._invalidate_changed_markers(settings.plain4_dir, changed_rels)
                    try:
                        plain_root = decrypt_all4(settings, account, keys, log=lambda _m: None)
                    except (Exception, SystemExit) as dec_exc:
                        # Retry once with fresh key capture in case WeChat re-logged in / rotated DB keys.
                        logger.warning("wxexport decrypt failed (%s); re-capturing keys once", dec_exc)
                        keys = self._capture_or_validate_keys(
                            settings,
                            account,
                            db_paths,
                            force_recapture=True,
                        )
                        self._invalidate_changed_markers(settings.plain4_dir, set(db_paths.keys()))
                        plain_root = decrypt_all4(settings, account, keys, log=lambda _m: None)

                    self._account = account
                    self._keys = keys
                    self._plain_root = plain_root
                    self._last_fp = current_fp
                    self._reader = PlainSQLiteReader(plain_root, account_wxid=account.wxid)

                if wechat_pids:
                    self._last_wechat_pids = wechat_pids
                self_wxid = self._reader.resolve_self_wxid() if self._reader else strip_account_suffix(account.wxid)
                self._log_state_transition("ok", None, f"account={self_wxid}, version={account.client_version or '4.x'}")
                self._last_health = ReaderHealth(
                    status="ok",
                    wxid=account.wxid,
                    self_wxid=self_wxid,
                    client_version=str(account.client_version or ""),
                    wechat_running=True,
                    database_ready=True,
                    last_scan_at=_now_iso(),
                )
            except (Exception, SystemExit) as exc:
                err_code, detail = self._classify_error(exc)
                # Process running but login/key not yet ready -> treat as quiet "waiting" state
                is_waiting = err_code in {
                    "WECHAT_PROCESS_NOT_FOUND",
                    "KEY_CAPTURE_FAILED",
                    "ACCOUNT_SELECTION_ERROR",
                    "DATA_DIR_NOT_FOUND",
                }
                status = "waiting" if is_waiting else "degraded"
                self._log_state_transition(status, err_code, detail)
                self._close_reader_unlocked()
                self._last_health = ReaderHealth(
                    status=status,
                    wxid=getattr(self._account, "wxid", "") or (self.config.account or ""),
                    client_version=str(getattr(self._account, "client_version", "") or ""),
                    wechat_running=bool(wechat_pids),
                    database_ready=False,
                    last_scan_at=_now_iso(),
                    error_code=err_code,
                    detail=detail[:300],
                )
            return self._last_health

    def _require_reader(self) -> PlainSQLiteReader:
        health = self.refresh()
        if not health.database_ready or self._reader is None:
            raise RuntimeError(f"{health.error_code or 'READER_DEGRADED'}: {health.detail}")
        return self._reader

    def health(self) -> ReaderHealth:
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
            if self.config.cleanup_plain_on_stop and self._plain_root and self._plain_root.is_dir():
                # Only remove decrypted cache created inside our own cache_dir, NEVER original WeChat data.
                try:
                    plain_resolved = self._plain_root.resolve()
                    cache_resolved = self.config.cache_dir.resolve()
                    if cache_resolved in plain_resolved.parents:
                        shutil.rmtree(plain_resolved, ignore_errors=True)
                except Exception:
                    pass
