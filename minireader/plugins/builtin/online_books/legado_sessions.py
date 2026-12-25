"""Persistent Legado login/session state (pure Python, per-source isolated).

Only data required to continue an authenticated session (cookies, the source's
login header and a non-secret login-info bag) is persisted.  Login form values
such as passwords are never passed to this module and are never written to
disk.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

SESSION_FILENAME = "legado_sessions.json"
SESSION_VERSION = 1
_SECRET_KEYS = frozenset({
    "password", "passwd", "pwd", "pass", "passcode", "passphrase",
    "userpassword", "loginpassword",
})
_SECRET_KEY_SUFFIXES = ("password", "passwd", "passcode", "passphrase", "pwd")


def is_secret_key(key: Any) -> bool:
    """Return whether a login-info key conventionally carries a password."""
    name = str(key or "")
    normalized = name.strip().lower().replace("-", "").replace("_", "")
    if normalized in _SECRET_KEYS or normalized.endswith(_SECRET_KEY_SUFFIXES):
        return True
    return "密码" in name or "口令" in name


def _empty_state() -> dict[str, Any]:
    return {
        "cookies": {},
        "login_header": "",
        "login_info": {},
        "login_state": {},
        "updated_at": 0.0,
    }


def _jsonable(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 8:
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v, _depth=_depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item, _depth=_depth + 1) for item in value]
    return str(value)


def _contains_secret(value: str, secrets: tuple[str, ...]) -> bool:
    for secret in secrets:
        if value == secret or (len(secret) >= 3 and secret in value):
            return True
    return False


def strip_secrets(
    value: Any,
    *,
    extra_keys: Any = (),
    secret_values: Any = (),
) -> Any:
    """Return JSON-safe data with password-like keys removed recursively.

    Tokens and cookies are not removed here: cookies are the explicit purpose of
    the session file, and OAuth/loginInfo tokens are required to resume a
    session.  Only reusable passwords are prohibited from persistence/logging.
    """
    extra = {str(key) for key in (extra_keys or ())}
    secrets = tuple(
        str(item)
        for item in (secret_values or ())
        if isinstance(item, (str, int, float)) and str(item)
    )
    result = _strip_value(value, extra, secrets)
    return "" if result is _OMIT else result


def _strip_value(value: Any, extra_keys: set[str], secrets: tuple[str, ...]) -> Any:
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if is_secret_key(name) or name in extra_keys:
                continue
            cleaned = _strip_value(item, extra_keys, secrets)
            if cleaned is _OMIT:
                continue
            result[name] = cleaned
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        cleaned_items = []
        for item in value:
            cleaned = _strip_value(item, extra_keys, secrets)
            if cleaned is not _OMIT:
                cleaned_items.append(cleaned)
        return cleaned_items
    if isinstance(value, str) and secrets and _contains_secret(value, secrets):
        return _OMIT
    return value


_OMIT = object()


@dataclass
class LegadoSourceSession:
    """Resumable, non-password session state for one Legado source."""

    source_id: str
    cookies: dict[str, str] = field(default_factory=dict, repr=False)
    login_header: str = field(default="", repr=False)
    login_info: dict[str, Any] = field(default_factory=dict, repr=False)
    login_state: dict[str, Any] = field(default_factory=dict, repr=False)
    updated_at: float = 0.0

    @property
    def has_session(self) -> bool:
        return bool(
            self.cookies
            or self.login_header
            or self.login_info
            or self.login_state
        )

    
    def safe_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "cookies": dict(self.cookies),
            "login_header": str(self.login_header or ""),
            "login_info": strip_secrets(copy.deepcopy(self.login_info)),
            "login_state": strip_secrets(copy.deepcopy(self.login_state)),
            "updated_at": float(self.updated_at or 0.0),
        }

    def status(self) -> dict[str, Any]:
        """Non-secret status suitable for UI or logging."""
        return {
            "source_id": self.source_id,
            "has_session": self.has_session,
            "cookie_count": len(self.cookies),
            "has_login_header": bool(self.login_header),
            "has_login_info": bool(self.login_info),
            "updated_at": float(self.updated_at or 0.0),
        }


class LegadoSessionStore:
    """Atomic JSON store for :class:`LegadoSourceSession` keyed by source id."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / SESSION_FILENAME
        self._lock = threading.RLock()
        self._sessions: dict[str, LegadoSourceSession] = {}
        self._load()

    # ------------------------------------------------------------- persistence
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        raw_sessions = payload.get("sessions") if isinstance(payload, Mapping) else None
        if isinstance(raw_sessions, Mapping):
            entries = list(raw_sessions.items())
        elif isinstance(raw_sessions, list):
            entries = [
                (item.get("source_id"), item)
                for item in raw_sessions
                if isinstance(item, Mapping)
            ]
        else:
            return
        for key, item in entries:
            source_id = str(key or "").strip()
            if not source_id or not isinstance(item, Mapping):
                continue
            cookies_raw = item.get("cookies")
            cookies: dict[str, str] = {}
            if isinstance(cookies_raw, Mapping):
                for url, value in cookies_raw.items():
                    url_text = str(url or "").strip()
                    if url_text and value is not None:
                        cookies[url_text] = str(value)
            try:
                updated_at = float(item.get("updated_at") or 0.0)
            except (TypeError, ValueError):
                updated_at = 0.0
            login_info = strip_secrets(item.get("login_info"))
            login_state = strip_secrets(item.get("login_state"))
            self._sessions[source_id] = LegadoSourceSession(
                source_id=source_id,
                cookies=cookies,
                login_header=str(item.get("login_header") or ""),
                login_info=login_info if isinstance(login_info, dict) else {},
                login_state=login_state if isinstance(login_state, dict) else {},
                updated_at=updated_at,
            )

    def _persist_locked(self) -> None:
        payload = {
            "version": SESSION_VERSION,
            "sessions": {
                source_id: session.safe_dict()
                for source_id, session in sorted(self._sessions.items())
            },
        }
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=".legado_sessions.", suffix=".tmp", dir=str(self.data_dir)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temp_name, self.path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------- public API
    def reload(self) -> None:
        with self._lock:
            self._sessions.clear()
            self._load()

    def get(self, source_id: str) -> LegadoSourceSession | None:
        with self._lock:
            session = self._sessions.get(str(source_id or ""))
            return copy.deepcopy(session) if session is not None else None

    get_session = get

    def get_or_create(self, source_id: str) -> LegadoSourceSession:
        sid = str(source_id or "").strip()
        if not sid:
            raise ValueError("source_id must not be empty")
        with self._lock:
            session = self._sessions.get(sid)
            if session is None:
                session = LegadoSourceSession(source_id=sid)
                self._sessions[sid] = session
            return copy.deepcopy(session)

    def _ensure(self, source_id: str) -> LegadoSourceSession:
        sid = str(source_id or "").strip()
        if not sid:
            raise ValueError("source_id must not be empty")
        session = self._sessions.get(sid)
        if session is None:
            session = LegadoSourceSession(source_id=sid)
            self._sessions[sid] = session
        return session

    def save(self, session: LegadoSourceSession) -> LegadoSourceSession:
        if not isinstance(session, LegadoSourceSession):
            raise TypeError("session must be a LegadoSourceSession")
        sid = str(session.source_id or "").strip()
        if not sid:
            raise ValueError("source_id must not be empty")
        with self._lock:
            saved = LegadoSourceSession(
                source_id=sid,
                cookies={str(k): str(v) for k, v in session.cookies.items()},
                login_header=str(session.login_header or ""),
                login_info=strip_secrets(copy.deepcopy(session.login_info)),
                login_state=strip_secrets(copy.deepcopy(session.login_state)),
                updated_at=float(session.updated_at or 0.0),
            )
            self._sessions[sid] = saved
            self._persist_locked()
            return copy.deepcopy(saved)

    save_session = save

    def update(
        self,
        source_id: str,
        *,
        cookies: Mapping[str, Any] | None = None,
        replace_cookies: bool = False,
        login_header: str | None = None,
        login_info: Mapping[str, Any] | None = None,
        login_state: Mapping[str, Any] | None = None,
        updated_at: float | None = None,
    ) -> LegadoSourceSession:
        import time as _time

        with self._lock:
            session = self._ensure(source_id)
            if replace_cookies:
                session.cookies = {}
            if cookies:
                session.cookies.update(
                    {str(k): str(v) for k, v in cookies.items() if str(k)}
                )
            if login_header is not None:
                session.login_header = str(login_header or "")
            if login_info is not None:
                clean = strip_secrets(dict(login_info))
                session.login_info = clean if isinstance(clean, dict) else {}
            if login_state is not None:
                clean_state = strip_secrets(dict(login_state))
                session.login_state = clean_state if isinstance(clean_state, dict) else {}
            session.updated_at = (
                float(updated_at) if updated_at is not None else _time.time()
            )
            self._persist_locked()
            return copy.deepcopy(session)

    def set_login_header(self, source_id: str, login_header: str) -> LegadoSourceSession:
        return self.update(source_id, login_header=login_header)

    def set_login_info(self, source_id: str, login_info: Mapping[str, Any]) -> LegadoSourceSession:
        return self.update(source_id, login_info=login_info)

    def remove_cookies(self, source_id: str) -> LegadoSourceSession | None:
        with self._lock:
            session = self._sessions.get(str(source_id or ""))
            if session is None:
                return None
            session.cookies = {}
            import time as _time

            session.updated_at = _time.time()
            self._persist_locked()
            return copy.deepcopy(session)

    def clear(self, source_id: str) -> bool:
        """Forget all persisted state and cookies for *source_id*."""
        with self._lock:
            existed = self._sessions.pop(str(source_id or ""), None) is not None
            if existed:
                self._persist_locked()
            return existed

    clear_source = clear
    logout = clear

    def all(self) -> dict[str, LegadoSourceSession]:
        with self._lock:
            return {sid: copy.deepcopy(item) for sid, item in self._sessions.items()}

    def status(self, source_id: str) -> dict[str, Any]:
        session = self.get(source_id)
        if session is None:
            return {
                "source_id": str(source_id or ""),
                "has_session": False,
                "cookie_count": 0,
                "has_login_header": False,
                "has_login_info": False,
                "updated_at": 0.0,
            }
        return session.status()


def normalize_cookie_url(url: str) -> str:
    """Validate an HTTP(S) cookie scope and strip any fragment."""
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("cookie url must be an absolute http(s) URL")
    if any(ch in text for ch in "\r\n\x00"):
        raise ValueError("cookie url contains control characters")
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, parsed.query, "")
    )
