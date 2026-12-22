"""Profile-scoped configuration helpers for Weixin Bridge Hermes plugin.

Delegates credential and YAML-to-config resolution to Hermes's public
``gateway.platforms._shared`` and ``hermes_cli.config`` helpers so that
multi-profile gateway deployments never leak process ``os.environ`` values
across profiles, while retaining a clean fallback for standalone unit tests.
"""

from __future__ import annotations

import os
from typing import Any, Mapping, Optional

try:
    from gateway.platforms._shared import (
        apply_yaml_bridge as _hermes_apply_yaml_bridge,
        config_connected_extra as _hermes_config_connected_extra,
        extra_or_secret as _hermes_extra_or_secret,
        get_scoped_secret as _hermes_get_scoped_secret,
        seed_extra_from_env as _hermes_seed_extra_from_env,
    )

    _HERMES_SHARED_AVAILABLE = True
except ImportError:  # Standalone tests without hermes-agent on sys.path
    _hermes_apply_yaml_bridge = None
    _hermes_config_connected_extra = None
    _hermes_extra_or_secret = None
    _hermes_get_scoped_secret = None
    _hermes_seed_extra_from_env = None
    _HERMES_SHARED_AVAILABLE = False

YAML_BRIDGE_SPEC: tuple[tuple[str, str, str], ...] = (
    ("bridge_url", "WEIXIN_BRIDGE_URL", "str"),
    ("bridge_token", "WEIXIN_BRIDGE_TOKEN", "str"),
    ("typesafe_api_key", "TYPESAFE_API_KEY", "str"),
    ("typesafe_api_url", "TYPESAFE_API_URL", "str"),
)

_ENV_SEED_SPEC: tuple[tuple[str, str, None], ...] = (
    ("WEIXIN_BRIDGE_URL", "bridge_url", None),
    ("WEIXIN_BRIDGE_TOKEN", "bridge_token", None),
    ("TYPESAFE_API_KEY", "typesafe_api_key", None),
    ("TYPESAFE_API_URL", "typesafe_api_url", None),
)

_PROFILE_EXTRA_KEYS: tuple[str, ...] = (
    "bridge_url",
    "bridge_token",
    "typesafe_api_key",
    "typesafe_api_url",
)


def scoped_secret(name: str, default: Any = None) -> Any:
    """Read an env-backed setting through Hermes's active profile secret scope."""
    if _HERMES_SHARED_AVAILABLE and _hermes_get_scoped_secret is not None:
        return _hermes_get_scoped_secret(name, default)
    val = os.getenv(name)
    return default if val is None else val


def setting_from_extra_or_env(
    extra: Optional[Mapping[str, Any]],
    key: str,
    env_name: str,
    default: str = "",
) -> str:
    """Resolve a string setting: active profile's scoped env -> profile YAML extra -> default."""
    if _HERMES_SHARED_AVAILABLE and _hermes_extra_or_secret is not None:
        raw = _hermes_extra_or_secret(dict(extra) if extra else None, key, env_name, default)
        return str(raw if raw is not None else default).strip()

    if env_name:
        env_val = os.getenv(env_name)
        if env_val is not None and env_val.strip():
            return env_val.strip()
    val = (extra or {}).get(key)
    if val is None or (isinstance(val, str) and not val.strip()):
        return str(default).strip()
    return str(val).strip()


def seed_bridge_env_extra() -> Optional[dict[str, Any]]:
    """Seed ``PlatformConfig.extra`` from the active profile's env (fail-closed if unconfigured)."""
    url = str(scoped_secret("WEIXIN_BRIDGE_URL", "") or "").strip()
    if not url:
        return None
    if _HERMES_SHARED_AVAILABLE and _hermes_seed_extra_from_env is not None:
        seed = _hermes_seed_extra_from_env(_ENV_SEED_SPEC, home_env="WEIXIN_BRIDGE_HOME_CHANNEL")
        return seed or None

    seed: dict[str, Any] = {"bridge_url": url}
    for env_name, extra_key, _conv in _ENV_SEED_SPEC:
        raw = str(scoped_secret(env_name, "") or "").strip()
        if raw:
            seed[extra_key] = raw
    home = str(scoped_secret("WEIXIN_BRIDGE_HOME_CHANNEL", "") or "").strip()
    if home:
        seed["home_channel"] = {
            "chat_id": home,
            "name": str(scoped_secret("WEIXIN_BRIDGE_HOME_CHANNEL_NAME", "Home") or "Home"),
        }
    return seed


def apply_bridge_yaml_config(yaml_cfg: dict[str, Any], platform_cfg: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Bridge profile YAML settings into ``PlatformConfig.extra`` (and env only on launch profile)."""
    if _HERMES_SHARED_AVAILABLE and _hermes_apply_yaml_bridge is not None:
        return _hermes_apply_yaml_bridge(platform_cfg, YAML_BRIDGE_SPEC)

    seeded: dict[str, Any] = {}
    for key, _env_name, _kind in YAML_BRIDGE_SPEC:
        val = platform_cfg.get(key)
        if val not in (None, ""):
            seeded[key] = str(val)
    return seeded or None


def bridge_config_connected(config: Any) -> bool:
    """Check whether a merged PlatformConfig carries a configured bridge_url."""
    if _HERMES_SHARED_AVAILABLE and _hermes_config_connected_extra is not None:
        return bool(_hermes_config_connected_extra("bridge_url")(config))
    extra = getattr(config, "extra", None) or {}
    return bool(str(extra.get("bridge_url") or "").strip())


def _merge_platform_section(target: dict[str, Any], section: Any) -> None:
    if not isinstance(section, Mapping):
        return
    for key in _PROFILE_EXTRA_KEYS:
        val = section.get(key)
        if val is not None and str(val).strip():
            target[key] = str(val).strip()
    nested = section.get("extra")
    if isinstance(nested, Mapping):
        for key in _PROFILE_EXTRA_KEYS:
            val = nested.get(key)
            if val is not None and str(val).strip():
                target[key] = str(val).strip()


def resolve_profile_bridge_extra(ctx: Any = None) -> dict[str, Any]:
    """Read the active profile's ``weixin_bridge`` YAML config without cross-profile caching."""
    extra: dict[str, Any] = {}
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
    except Exception:
        cfg = {}

    if isinstance(cfg, Mapping):
        gateway_cfg = cfg.get("gateway")
        gateway_platforms = gateway_cfg.get("platforms") if isinstance(gateway_cfg, Mapping) else None
        platforms_cfg = cfg.get("platforms")
        candidates = (
            cfg.get("weixin_bridge"),
            gateway_cfg.get("weixin_bridge") if isinstance(gateway_cfg, Mapping) else None,
            platforms_cfg.get("weixin_bridge") if isinstance(platforms_cfg, Mapping) else None,
            gateway_platforms.get("weixin_bridge") if isinstance(gateway_platforms, Mapping) else None,
        )
        for section in candidates:
            _merge_platform_section(extra, section)

    get_cfg = getattr(ctx, "get_config", None)
    if callable(get_cfg):
        for key in _PROFILE_EXTRA_KEYS:
            try:
                val = get_cfg(key)
            except Exception:
                val = None
            if val is not None and str(val).strip():
                extra[key] = str(val).strip()
    return extra


def resolve_bridge_connection(
    extra: Optional[Mapping[str, Any]] = None,
    *,
    ctx: Any = None,
    default_url: str = "",
) -> tuple[str, str]:
    """Return ``(bridge_url, bridge_token)`` scoped to the current profile."""
    resolved_extra = resolve_profile_bridge_extra(ctx) if extra is None else extra
    url = setting_from_extra_or_env(resolved_extra, "bridge_url", "WEIXIN_BRIDGE_URL", default_url)
    token = setting_from_extra_or_env(resolved_extra, "bridge_token", "WEIXIN_BRIDGE_TOKEN", "")
    return url, token
