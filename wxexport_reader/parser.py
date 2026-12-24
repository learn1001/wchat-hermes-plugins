"""Pure-Python SQLite/protobuf parsers for decrypted WeChat 4.x/3.x databases."""

from __future__ import annotations

import hashlib
import html
import re
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Optional

try:
    import zstandard as _zstd
except ImportError:  # pragma: no cover - optional on non-Windows test envs
    _zstd = None  # type: ignore[assignment]

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_ZSTD_MAX_OUTPUT = 64 * 1024 * 1024
_ACCOUNT_SUFFIX_RE = re.compile(r"_[0-9a-fA-F]{4}$")
_GROUP_SENDER_PREFIX_RE = re.compile(r"^([A-Za-z0-9_\-@]{3,64}):\r?\n", re.DOTALL)
_XML_TAG_RE = re.compile(r"<[^>]+>")
_APPMSG_TITLE_RE = re.compile(r"<appmsg\b[^>]*>.*?<title>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_ANY_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_APPMSG_TYPE_RE = re.compile(r"<appmsg\b[^>]*>.*?<type>\s*(\d+)\s*</type>", re.DOTALL | re.IGNORECASE)
_REFERMSG_BLOCK_RE = re.compile(r"<refermsg\b[^>]*>(.*?)</refermsg>", re.DOTALL | re.IGNORECASE)
_REFER_TAG_RE_CACHE: dict[str, re.Pattern[str]] = {}

_TYPE_HINTS: tuple[tuple[str, int], ...] = (
    ("<revokemsg", 10002),
    ("<sysmsg", 10000),
    ("<pat", 10000),
    ("<appmsg", 49),
    ("<mmreader", 49),
    ("<voicemsg", 34),
    ("<videomsg", 43),
    ("<emoji", 47),
    ("<location", 48),
    ("<img", 3),
)

_KIND_PLACEHOLDERS = {
    3: "[图片]",
    34: "[语音]",
    43: "[视频]",
    47: "[表情]",
    48: "[位置]",
    49: "[链接]",
}


def strip_account_suffix(wxid: str) -> str:
    """Strip WeChat 4.x account directory 4-hex suffix (e.g. ``wxid_abc_c3f4`` -> ``wxid_abc``)."""
    return _ACCOUNT_SUFFIX_RE.sub("", (wxid or "").strip())


def wxid_matches(candidate: str, reference: str) -> bool:
    """Match two wxids even when one carries a WeChat 4.x directory suffix (``_xxxx``)."""
    c = (candidate or "").strip().lower()
    r = (reference or "").strip().lower()
    if not c or not r:
        return False
    if c == r:
        return True
    return strip_account_suffix(c) == strip_account_suffix(r)


def decode_db_blob(value: Any) -> str:
    """Decode SQLite TEXT/BLOB column, transparently decompressing zstd payloads."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    data = bytes(value)
    if data[:4] == _ZSTD_MAGIC and _zstd is not None:
        try:
            data = _zstd.ZstdDecompressor().decompress(data)
        except Exception:
            try:
                data = _zstd.ZstdDecompressor().decompress(data, max_output_size=_ZSTD_MAX_OUTPUT)
            except Exception:
                return ""
    return data.replace(b"\x00", b"").decode("utf-8", errors="ignore")


def strip_group_sender_prefix(content: str) -> tuple[Optional[str], str]:
    """Strip WeChat group message ``wxid_xxx:\\n`` prefix if present."""
    if not content:
        return None, ""
    m = _GROUP_SENDER_PREFIX_RE.match(content)
    if not m:
        return None, content
    candidate = m.group(1).strip()
    if candidate.startswith("<") or "://" in candidate:
        return None, content
    return candidate, content[m.end() :]


def split_wechat_local_type(local_type: int) -> tuple[int, int]:
    """Unpack WeChat 4.x 64-bit composite local_type ``(sub_type << 32) | base_type``."""
    val = int(local_type or 0)
    if val < 0:
        val &= 0xFFFFFFFFFFFFFFFF
    base_type = val & 0xFFFFFFFF
    sub_type = (val >> 32) & 0xFFFFFFFF
    return base_type, sub_type


def infer_wechat_raw_type(local_type: int, content: str) -> int:
    """Infer standard WeChat base message type, handling 4.x composite types and XML payloads."""
    base_type, _sub_type = split_wechat_local_type(local_type)
    if base_type not in (0, 1):
        return base_type
    stripped = (content or "").lstrip()
    if not stripped.startswith("<"):
        return base_type or 1
    head = stripped[:512].lower()
    for marker, mapped in _TYPE_HINTS:
        if marker in head:
            return mapped
    return base_type or 1


def _regex_tag_text(xml_text: str, tag: str) -> str:
    pat = _REFER_TAG_RE_CACHE.get(tag)
    if pat is None:
        pat = re.compile(rf"<{tag}>(.*?)</{tag}>", re.DOTALL | re.IGNORECASE)
        _REFER_TAG_RE_CACHE[tag] = pat
    m = pat.search(xml_text)
    if not m:
        return ""
    raw = m.group(1)
    if raw.startswith("<![CDATA[") and raw.endswith("]]>"):
        raw = raw[9:-3]
    return html.unescape(raw).strip()


def parse_appmsg_details(content: str, *, local_sub_type: int = 0) -> dict[str, Any]:
    """Extract structured title, appmsg subtype, and quoted refermsg fields from WeChat appmsg XML."""
    text = (content or "").strip()
    if not text.startswith("<"):
        return {"title": text, "sub_type": local_sub_type}

    title = ""
    sub_type = int(local_sub_type or 0)
    reply_to_id = ""
    quoted_sender = ""
    quoted_content = ""
    has_refermsg = False

    try:
        root = ET.fromstring(text)
        title = (root.findtext(".//appmsg/title") or root.findtext(".//title") or "").strip()
        raw_sub = (root.findtext(".//appmsg/type") or "").strip()
        if raw_sub.isdigit() and not sub_type:
            sub_type = int(raw_sub)
        refer = root.find(".//appmsg/refermsg")
        if refer is None:
            refer = root.find(".//refermsg")
        if refer is not None:
            has_refermsg = True
            reply_to_id = (refer.findtext("svrid") or "").strip()
            quoted_sender = (refer.findtext("displayname") or refer.findtext("chatusr") or refer.findtext("fromusr") or "").strip()
            ref_raw_type = int((refer.findtext("type") or "1").strip()) if (refer.findtext("type") or "").strip().isdigit() else 1
            ref_body = (refer.findtext("content") or "").strip()
            if ref_body:
                quoted_content = clean_message_content(ref_raw_type, ref_body)
    except ET.ParseError:
        # Fallback for WeChat XML containing unescaped '&' or control characters
        m_title = _APPMSG_TITLE_RE.search(text) or _ANY_TITLE_RE.search(text)
        if m_title:
            raw_t = m_title.group(1)
            if raw_t.startswith("<![CDATA[") and raw_t.endswith("]]>"):
                raw_t = raw_t[9:-3]
            title = html.unescape(raw_t).strip()
        if not sub_type:
            m_type = _APPMSG_TYPE_RE.search(text)
            if m_type:
                sub_type = int(m_type.group(1))
        m_ref = _REFERMSG_BLOCK_RE.search(text)
        if m_ref:
            has_refermsg = True
            ref_xml = m_ref.group(1)
            reply_to_id = _regex_tag_text(ref_xml, "svrid")
            quoted_sender = _regex_tag_text(ref_xml, "displayname") or _regex_tag_text(ref_xml, "chatusr")
            ref_body = _regex_tag_text(ref_xml, "content")
            if ref_body:
                ref_type_s = _regex_tag_text(ref_xml, "type")
                ref_raw_type = int(ref_type_s) if ref_type_s.isdigit() else 1
                quoted_content = clean_message_content(ref_raw_type, ref_body)

    if has_refermsg and not sub_type:
        sub_type = 57
    return {
        "title": title,
        "sub_type": sub_type,
        "reply_to_id": reply_to_id,
        "quoted_sender": quoted_sender,
        "quoted_content": quoted_content[:240] if quoted_content else "",
        "is_quote": bool(has_refermsg or sub_type == 57),
    }


def clean_message_content(raw_type: int, content: str) -> str:
    """Normalize XML-backed payloads (quote/appmsg/revoke/media) into readable text."""
    base_type, sub_type = split_wechat_local_type(raw_type)
    text = (content or "").strip()
    if not text:
        return _KIND_PLACEHOLDERS.get(base_type, "")
    if not text.startswith("<"):
        return text

    if base_type == 49 or "<appmsg" in text[:512].lower():
        details = parse_appmsg_details(text, local_sub_type=sub_type)
        if details["title"]:
            return str(details["title"])
        return "[文件]" if details["sub_type"] == 6 else "[链接]"

    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        if base_type in (10000, 10002):
            cleaned = _XML_TAG_RE.sub("", text).strip()
            return cleaned or "[系统消息]"
        return _KIND_PLACEHOLDERS.get(base_type, text)

    if base_type in (10000, 10002):
        replace_msg = (root.findtext(".//revokemsg/replacemsg") or "").strip()
        if replace_msg:
            return replace_msg
        cleaned = _XML_TAG_RE.sub("", text).strip()
        return cleaned or "[系统消息]"
    return _KIND_PLACEHOLDERS.get(base_type, text)


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    n = len(buf)
    while pos < n and shift <= 63:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
    raise ValueError("truncated varint")


def _iter_proto_fields(buf: bytes) -> list[tuple[int, int, Any]]:
    fields: list[tuple[int, int, Any]] = []
    pos = 0
    n = len(buf)
    while pos < n:
        try:
            tag, pos = _read_varint(buf, pos)
        except ValueError:
            break
        field_no = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            try:
                val, pos = _read_varint(buf, pos)
            except ValueError:
                break
            fields.append((field_no, wire_type, val))
        elif wire_type == 1:
            if pos + 8 > n:
                break
            fields.append((field_no, wire_type, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            try:
                length, pos = _read_varint(buf, pos)
            except ValueError:
                break
            if pos + length > n:
                break
            fields.append((field_no, wire_type, buf[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                break
            fields.append((field_no, wire_type, buf[pos : pos + 4]))
            pos += 4
        else:
            break
    return fields


def parse_chatroom_ext_buffer(blob: Optional[bytes]) -> dict[str, str]:
    """Extract ``{username: groupNickname}`` from WeChat 4.x ``chat_room.ext_buffer`` protobuf."""
    if not blob:
        return {}
    raw = bytes(blob)
    out: dict[str, str] = {}
    for field_no, wire_type, val in _iter_proto_fields(raw):
        if field_no != 1 or wire_type != 2 or not isinstance(val, bytes):
            continue
        uname = ""
        dname = ""
        for sub_no, sub_wire, sub_val in _iter_proto_fields(val):
            if sub_wire != 2 or not isinstance(sub_val, bytes):
                continue
            decoded = sub_val.decode("utf-8", errors="ignore").strip()
            if sub_no == 1 and decoded:
                uname = decoded
            elif sub_no == 2 and decoded:
                dname = decoded
        if uname:
            out[uname] = dname
    return out


def msg_table_name(username: str) -> str:
    """Compute WeChat 4.x per-session message table name ``Msg_<md5(username)>``."""
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def _connect_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    conn.text_factory = lambda b: b.decode("utf-8", "replace")
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return bool(row)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")')}


class PlainSQLiteReader:
    """Read-only SQLite query layer over wxexport's decrypted plain4 directory."""

    def __init__(
        self,
        plain_root: Path,
        *,
        account_wxid: str,
        self_wxid: Optional[str] = None,
    ) -> None:
        self.plain_root = plain_root
        self.account_wxid = account_wxid
        self._conns: dict[Path, sqlite3.Connection] = {}
        self._self_wxid = self_wxid or ""

    def close(self) -> None:
        for conn in self._conns.values():
            try:
                conn.close()
            except Exception:
                pass
        self._conns.clear()

    def _open(self, path: Path) -> Optional[sqlite3.Connection]:
        if not path.is_file():
            return None
        conn = self._conns.get(path)
        if conn is None:
            conn = _connect_readonly(path)
            self._conns[path] = conn
        return conn

    def _contact_conn(self) -> Optional[sqlite3.Connection]:
        return self._open(self.plain_root / "db_storage" / "contact" / "contact.db")

    def _session_conn(self) -> Optional[sqlite3.Connection]:
        return self._open(self.plain_root / "db_storage" / "session" / "session.db")

    def _message_dbs(self) -> list[Path]:
        msg_dir = self.plain_root / "db_storage" / "message"
        if not msg_dir.is_dir():
            return []
        candidates = [
            p
            for p in msg_dir.glob("message_*.db")
            if re.fullmatch(r"message_\d+\.db", p.name) and p.is_file()
        ]
        return sorted(candidates, key=lambda p: int(p.stem.split("_")[1]))

    def _load_contacts_map(self) -> dict[str, dict[str, str]]:
        conn = self._contact_conn()
        if conn is None or not _table_exists(conn, "contact"):
            return {}
        cols = _table_columns(conn, "contact")
        select = ["username"]
        for col in ("nick_name", "remark", "alias"):
            select.append(col if col in cols else f"'' AS {col}")
        out: dict[str, dict[str, str]] = {}
        for username, nick_name, remark, alias in conn.execute(f"SELECT {', '.join(select)} FROM contact"):
            uname = str(username or "").strip()
            if not uname:
                continue
            out[uname] = {
                "userName": uname,
                "nickName": str(nick_name or "").strip(),
                "remark": str(remark or "").strip(),
                "alias": str(alias or "").strip(),
            }
        return out

    def _display_name_for(self, username: str, contacts: dict[str, dict[str, str]], group_nicks: Optional[dict[str, str]] = None) -> str:
        if group_nicks and group_nicks.get(username):
            return group_nicks[username]
        c = contacts.get(username)
        if c:
            return c["remark"] or c["nickName"] or c["alias"] or username
        return username

    def resolve_self_wxid(self) -> str:
        if self._self_wxid:
            return self._self_wxid
        stripped = strip_account_suffix(self.account_wxid)
        contacts = self._load_contacts_map()
        for cand in (stripped, self.account_wxid):
            if cand and cand in contacts:
                self._self_wxid = cand
                return cand
        for db_path in self._message_dbs():
            conn = self._open(db_path)
            if conn is None or not _table_exists(conn, "Name2Id"):
                continue
            names = {str(r[0]) for r in conn.execute("SELECT user_name FROM Name2Id") if r[0]}
            for cand in (stripped, self.account_wxid):
                if cand and cand in names:
                    self._self_wxid = cand
                    return cand
        self._self_wxid = stripped or self.account_wxid
        return self._self_wxid

    def _is_self(self, sender_id: str) -> bool:
        self_id = self.resolve_self_wxid()
        return wxid_matches(sender_id, self_id) or wxid_matches(sender_id, self.account_wxid)

    def _chatroom_ext_nicks(self, room_id: str) -> dict[str, str]:
        conn = self._contact_conn()
        if conn is None or not _table_exists(conn, "chat_room"):
            return {}
        cols = _table_columns(conn, "chat_room")
        if "ext_buffer" not in cols:
            return {}
        row = conn.execute(
            "SELECT ext_buffer FROM chat_room WHERE username = ?",
            (room_id,),
        ).fetchone()
        if not row or not row[0]:
            return {}
        return parse_chatroom_ext_buffer(row[0])

    def list_sessions(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        contacts = self._load_contacts_map()
        sessions: dict[str, dict[str, Any]] = {}

        sconn = self._session_conn()
        if sconn is not None and _table_exists(sconn, "SessionTable"):
            cols = _table_columns(sconn, "SessionTable")
            ts_col = "last_timestamp" if "last_timestamp" in cols else ("sort_timestamp" if "sort_timestamp" in cols else "0")
            for username, last_ts in sconn.execute(f"SELECT username, {ts_col} FROM SessionTable"):
                uname = str(username or "").strip()
                if not uname:
                    continue
                sessions[uname] = {
                    "userName": uname,
                    "nickName": self._display_name_for(uname, contacts),
                    "nTime": int(last_ts or 0),
                }

        if sconn is not None and _table_exists(sconn, "SessionNoContactInfoTable"):
            cols = _table_columns(sconn, "SessionNoContactInfoTable")
            if "username" in cols and "session_title" in cols:
                for username, title in sconn.execute("SELECT username, session_title FROM SessionNoContactInfoTable"):
                    uname = str(username or "").strip()
                    tval = str(title or "").strip()
                    if uname and tval:
                        entry = sessions.setdefault(uname, {"userName": uname, "nickName": tval, "nTime": 0})
                        if entry["nickName"] == uname:
                            entry["nickName"] = tval

        # Fallback: include active sessions present in message tables if session.db missed them
        if not sessions:
            table_map = {msg_table_name(u): u for u in contacts}
            for db_path in self._message_dbs():
                conn = self._open(db_path)
                if conn is None:
                    continue
                if _table_exists(conn, "Name2Id"):
                    for (uname,) in conn.execute("SELECT user_name FROM Name2Id"):
                        if uname:
                            table_map[msg_table_name(str(uname))] = str(uname)
                for (tname,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"):
                    uname = table_map.get(tname)
                    if not uname:
                        continue
                    row = conn.execute(f'SELECT MAX(create_time) FROM "{tname}"').fetchone()
                    ts = int(row[0] or 0) if row else 0
                    prev = sessions.get(uname)
                    if prev is None or ts > prev["nTime"]:
                        sessions[uname] = {
                            "userName": uname,
                            "nickName": self._display_name_for(uname, contacts),
                            "nTime": ts,
                        }

        kw = keyword.strip().lower()
        items = list(sessions.values())
        if kw:
            items = [
                item
                for item in items
                if kw in item["userName"].lower() or kw in item["nickName"].lower()
            ]
        items.sort(key=lambda item: (item["nTime"], item["userName"]), reverse=True)
        return items[:limit]

    def list_contacts(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        contacts = self._load_contacts_map()
        kw = keyword.strip().lower()
        items: list[dict[str, Any]] = []
        for c in contacts.values():
            display = c["remark"] or c["nickName"] or c["alias"] or c["userName"]
            if kw and not any(kw in str(v).lower() for v in (c["userName"], c["nickName"], c["remark"], c["alias"], display)):
                continue
            items.append(
                {
                    "userName": c["userName"],
                    "nickName": display,
                    "remark": c["remark"],
                    "alias": c["alias"],
                }
            )
        items.sort(key=lambda item: item["userName"])
        return items[:limit]

    def get_chatroom(self, *, keyword: str = "") -> list[dict[str, Any]]:
        conn = self._contact_conn()
        if conn is None or not _table_exists(conn, "chat_room"):
            return []

        contacts = self._load_contacts_map()
        id2uname: dict[int, str] = {}
        if _table_exists(conn, "contact"):
            c_cols = _table_columns(conn, "contact")
            if "id" in c_cols and "username" in c_cols:
                for cid, uname in conn.execute("SELECT id, username FROM contact"):
                    if uname:
                        id2uname[int(cid)] = str(uname)

        member_ids_by_room: dict[int, list[str]] = {}
        if _table_exists(conn, "chatroom_member"):
            for room_id, member_id in conn.execute("SELECT room_id, member_id FROM chatroom_member"):
                uname = id2uname.get(int(member_id), "")
                if uname:
                    member_ids_by_room.setdefault(int(room_id), []).append(uname)

        r_cols = _table_columns(conn, "chat_room")
        select = ["username"]
        select.append("id" if "id" in r_cols else "0 AS id")
        select.append("ext_buffer" if "ext_buffer" in r_cols else "NULL AS ext_buffer")

        kw = keyword.strip().lower()
        rooms: list[dict[str, Any]] = []
        for username, room_pk, ext_buf in conn.execute(f"SELECT {', '.join(select)} FROM chat_room"):
            room_name = str(username or "").strip()
            if not room_name:
                continue
            room_display = self._display_name_for(room_name, contacts)
            if kw and kw not in room_name.lower() and kw not in room_display.lower():
                continue

            ext_nicks = parse_chatroom_ext_buffer(ext_buf)
            member_usernames = list(dict.fromkeys([*member_ids_by_room.get(int(room_pk or 0), []), *ext_nicks.keys()]))
            users: list[dict[str, Any]] = []
            for m_uname in member_usernames:
                c = contacts.get(m_uname, {})
                g_nick = ext_nicks.get(m_uname, "")
                nick = c.get("nickName") or c.get("remark") or c.get("alias") or m_uname
                display = g_nick or c.get("remark") or nick
                users.append(
                    {
                        "userName": m_uname,
                        "nickName": nick,
                        "displayName": display,
                        "groupNickname": g_nick or display,
                        "isSelf": self._is_self(m_uname),
                    }
                )
            rooms.append(
                {
                    "name": room_name,
                    "userName": room_name,
                    "nickName": room_display,
                    "users": users,
                }
            )
        return rooms

    def get_messages(self, talker: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        talker_id = talker.strip()
        if not talker_id:
            return []
        table = msg_table_name(talker_id)
        contacts = self._load_contacts_map()
        is_group = talker_id.endswith("@chatroom")
        group_nicks = self._chatroom_ext_nicks(talker_id) if is_group else {}
        self_wxid = self.resolve_self_wxid()

        fetch_cap = max(1, limit + offset)
        collected: list[tuple[int, int, dict[str, Any]]] = []

        for db_path in self._message_dbs():
            conn = self._open(db_path)
            if conn is None or not _table_exists(conn, table):
                continue
            cols = _table_columns(conn, table)
            if not {"local_id", "local_type", "create_time", "message_content"} <= cols:
                continue

            name2id: dict[int, str] = {}
            if _table_exists(conn, "Name2Id"):
                for rowid, uname in conn.execute("SELECT rowid, user_name FROM Name2Id"):
                    if uname:
                        name2id[int(rowid)] = str(uname)

            select = [
                "local_id",
                "server_id" if "server_id" in cols else "0 AS server_id",
                "local_type",
                "real_sender_id" if "real_sender_id" in cols else "0 AS real_sender_id",
                "create_time",
                "sort_seq" if "sort_seq" in cols else "0 AS sort_seq",
                "message_content",
                "compress_content" if "compress_content" in cols else "NULL AS compress_content",
            ]
            sql = (
                f'SELECT {", ".join(select)} FROM "{table}" '
                "ORDER BY create_time DESC, local_id DESC LIMIT ?"
            )
            for row in conn.execute(sql, (fetch_cap,)):
                local_id, server_id, local_type, real_sender_id, create_time, sort_seq, raw_content, raw_compress = row
                local_id_int = int(local_id or 0)
                ts = int(create_time or 0)
                seq_val = int(sort_seq or 0) or (ts * 1000 + (local_id_int % 1000))
                text = decode_db_blob(raw_content)
                if not text and raw_compress is not None:
                    text = decode_db_blob(raw_compress)

                sender_id = name2id.get(int(real_sender_id or 0), "")
                if is_group:
                    prefixed_sender, stripped_text = strip_group_sender_prefix(text)
                    if prefixed_sender:
                        if not sender_id:
                            sender_id = prefixed_sender
                        text = stripped_text

                if not sender_id:
                    sender_id = talker_id

                is_self = self._is_self(sender_id)
                if is_self and self_wxid:
                    sender_id = self_wxid

                local_type_int = int(local_type or 1)
                _base_lt, local_sub_type = split_wechat_local_type(local_type_int)
                raw_type = infer_wechat_raw_type(local_type_int, text)
                appmsg_details: dict[str, Any] = {}
                if raw_type == 49 and text.lstrip().startswith("<"):
                    appmsg_details = parse_appmsg_details(text, local_sub_type=local_sub_type)
                    cleaned = str(appmsg_details.get("title") or "").strip() or (
                        "[文件]" if appmsg_details.get("sub_type") == 6 else "[链接]"
                    )
                else:
                    cleaned = clean_message_content(raw_type, text)

                svr_str = str(server_id).strip() if server_id not in (None, "", 0, "0") else ""
                stable_id = svr_str or f"{db_path.stem}:{local_id_int}:{ts}"
                sender_name = self._display_name_for(sender_id, contacts, group_nicks)

                item: dict[str, Any] = {
                    "id": stable_id,
                    "localId": local_id_int,
                    "seq": seq_val,
                    "time": ts,
                    "sender": sender_id,
                    "senderName": sender_name,
                    "isSelf": is_self,
                    "type": raw_type,
                    "content": cleaned,
                }
                effective_sub = int(appmsg_details.get("sub_type") or local_sub_type or 0)
                if effective_sub:
                    item["subType"] = effective_sub
                if appmsg_details.get("reply_to_id"):
                    item["replyToId"] = appmsg_details["reply_to_id"]
                if appmsg_details.get("quoted_sender"):
                    item["quotedSender"] = appmsg_details["quoted_sender"]
                if appmsg_details.get("quoted_content"):
                    item["quotedContent"] = appmsg_details["quoted_content"]
                collected.append((ts, local_id_int, item))

        # Sort newest-first to apply offset/limit cleanly, then return chronological order.
        collected.sort(key=lambda entry: (entry[0], entry[1], entry[2]["id"]), reverse=True)
        sliced = collected[offset : offset + limit]
        sliced.reverse()
        return [entry[2] for entry in sliced]
