"""Zero-dependency credential & gateway URL resolver for vagaa-media CLI and HUD.

Resolves gateway URL and Bearer token safely without ever exposing secrets in argv,
stdout/stderr, or plaintext cache files:

Priority order:
  1. Explicit ``--credentials-stdin`` (anonymous pipe: JSON ``{url, token}`` or 2 lines).
  2. Host-injected env vars ``CLAUDE_PLUGIN_OPTION_*`` / ``SEMA_PLUGIN_OPTION_*`` /
     ``AGY_PLUGIN_OPTION_*`` (immediately scrubbed from ``os.environ`` after read).
  3. OS native keychain (macOS ``security`` / Linux ``secret-tool``) or strict
     ``0600`` non-symlink ``~/.config/vagaa-media/token``, paired with
     ``~/.config/vagaa-media/endpoint.json`` (or read-only host settings URL).

All file reads/writes enforce ``O_NOFOLLOW`` + owner UID checks + ``0700/0600`` modes.
All HTTP URL helpers strip trailing ``/mcp`` or ``/mcp-compact`` while preserving
reverse-proxy path prefixes, and refuse 3xx redirects so Bearer tokens never leak
cross-origin.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, TextIO
import urllib.request
from urllib.parse import urlsplit

from . import model

KEYCHAIN_SERVICE = "vagaa-media-mcp"
KEYCHAIN_ACCOUNT = "default"
MAX_CRED_BYTES = 16 * 1024
MAX_ENDPOINT_BYTES = 4096
MAX_TOKEN_BYTES = 4096
MAX_TOKEN_FILE_BYTES = MAX_TOKEN_BYTES + 2
VALID_TOKEN_BACKENDS = frozenset({"file-0600", "macos-keychain", "linux-secret-tool"})

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SAFE_KC_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}\Z")
_SAFE_GEN_RE = re.compile(r"^[a-f0-9]{12}\Z")
_SAFE_TOKEN_FILE_RE = re.compile(r"^token(?:\.[a-f0-9]{12})?\Z")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_HOST_PREFIXES = (
    ("claude", "CLAUDE_PLUGIN_OPTION_"),
    ("sema", "SEMA_PLUGIN_OPTION_"),
    ("agy", "AGY_PLUGIN_OPTION_"),
)


class CredentialError(ValueError):
    """Raised when credentials or gateway URL are malformed or unsafe."""


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all 3xx redirects so Authorization headers never cross origins."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def build_no_redirect_opener(*, bypass_proxy: bool = False) -> urllib.request.OpenerDirector:
    if bypass_proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirectHandler())
    return urllib.request.build_opener(NoRedirectHandler())


def default_config_dir() -> Path:
    override = os.environ.get("VAGAA_MEDIA_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "vagaa-media"
    return Path.home() / ".config" / "vagaa-media"


def keychain_account_for_dir(config_dir: Path | None = None, *, generation: str = "") -> str:
    """Derive a deterministic, non-secret Keychain account name isolated per config_dir (optionally generational)."""
    cdir = (config_dir or default_config_dir()).expanduser().resolve()
    digest = hashlib.sha256(str(cdir).encode("utf-8")).hexdigest()[:12]
    if generation and _SAFE_GEN_RE.match(generation):
        return f"cfg-{digest}-{generation}"
    return f"cfg-{digest}"


def validate_token(raw_token: Any) -> str:
    if not isinstance(raw_token, str):
        return ""
    tok = raw_token.strip()
    if not tok or len(tok.encode("utf-8")) > MAX_TOKEN_BYTES:
        return ""
    if _CTRL_RE.search(tok):
        return ""
    return tok


def validate_gateway_url(raw_url: Any) -> str:
    """Validate an http(s) gateway URL without userinfo, query, fragment, or control chars."""
    if not isinstance(raw_url, str):
        raise CredentialError("Gateway URL must be a string")
    cleaned = raw_url.strip()
    if not cleaned:
        raise CredentialError("Gateway URL is empty")
    if _CTRL_RE.search(cleaned):
        raise CredentialError("Gateway URL contains control characters")
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise CredentialError("Gateway URL is malformed") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise CredentialError("Gateway URL scheme must be http or https")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise CredentialError("Gateway URL must not contain userinfo")
    if parts.query or parts.fragment or "?" in cleaned or "#" in cleaned:
        raise CredentialError("Gateway URL must not contain query or fragment")
    host = (parts.hostname or "").strip()
    if not host:
        raise CredentialError("Gateway URL missing hostname")
    try:
        port = parts.port
    except ValueError as exc:
        raise CredentialError("Gateway URL has invalid port") from exc
    if port is not None and (port <= 0 or port > 65535):
        raise CredentialError("Gateway URL port out of range")
    return cleaned


def normalize_gateway_base_url(raw_url: str) -> str:
    """Strip trailing /mcp or /mcp-compact while preserving any reverse-proxy path prefix."""
    cleaned = validate_gateway_url(raw_url)
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host_fmt = f"[{host}]"
    else:
        host_fmt = host
    netloc = f"{host_fmt}:{parts.port}" if parts.port is not None else host_fmt

    path = parts.path.rstrip("/")
    if path == "/mcp-compact" or path.endswith("/mcp-compact"):
        path = path[: -len("/mcp-compact")]
    elif path == "/mcp" or path.endswith("/mcp"):
        path = path[: -len("/mcp")]
    path = path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def normalize_mcp_url(raw_url: str) -> str:
    """Ensure a valid MCP endpoint URL (keeping /mcp or /mcp-compact if already present)."""
    cleaned = validate_gateway_url(raw_url)
    parts = urlsplit(cleaned)
    path = parts.path.rstrip("/")
    if path == "/mcp" or path.endswith("/mcp") or path == "/mcp-compact" or path.endswith("/mcp-compact"):
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
        netloc = f"{host_fmt}:{parts.port}" if parts.port is not None else host_fmt
        return f"{scheme}://{netloc}{path}"
    return normalize_gateway_base_url(cleaned) + "/mcp"


def build_gateway_url(raw_url: str, sub_path: str) -> str:
    """Join a gateway sub-path onto the prefix-preserving base URL without losing subpaths."""
    base = normalize_gateway_base_url(raw_url)
    rel = "/" + sub_path.lstrip("/")
    return base + rel


def scrub_plugin_option_env(env: dict[str, str] | os._Environ[str] | None = None) -> None:
    """Erase all host plugin option variables from the process environment."""
    target = os.environ if env is None else env
    prefixes = tuple(p for _, p in _HOST_PREFIXES)
    for k in list(target.keys()):
        if k.startswith(prefixes):
            target.pop(k, None)


def _read_host_env_credentials(*, scrub_env: bool = True) -> tuple[str, str, str, bool]:
    """Read credentials from exactly one active host plugin prefix, then scrub env.

    Returns ``(clean_url, clean_tok, source, partial_or_ambiguous)``.
    ``partial_or_ambiguous`` is True when host env supplied only URL or only TOKEN
    (or invalid values / multiple competing host prefixes), forbidding any stitching
    with local stored credentials.
    """
    sema_host_hint = any(
        bool(os.environ.get(k))
        for k in ("SEMA_PLUGIN_ROOT", "SEMA_CONFIG_DIR", "SEMA_PID")
    )
    active_hosts: set[str] = set()
    by_host_raw: dict[str, tuple[str, str]] = {}
    for host, prefix in _HOST_PREFIXES:
        has_any = any(bool(v) for k, v in os.environ.items() if k.startswith(prefix))
        url_raw = (
            os.environ.get(f"{prefix}MEDIA_MCP_URL", "")
            or os.environ.get(f"{prefix}media_mcp_url", "")
        )
        tok_raw = (
            os.environ.get(f"{prefix}MEDIA_MCP_TOKEN", "")
            or os.environ.get(f"{prefix}media_mcp_token", "")
        )
        if has_any or url_raw or tok_raw:
            active_hosts.add(host)
            by_host_raw[host] = (url_raw, tok_raw)

    if scrub_env:
        scrub_plugin_option_env()

    if not active_hosts:
        return ("", "", "", False)
    if len(active_hosts) > 1:
        if (
            active_hosts == {"sema", "claude"}
            and sema_host_hint
            and by_host_raw["sema"] == by_host_raw["claude"]
        ):
            host = "sema"
            raw_url, raw_tok = by_host_raw["sema"]
        else:
            return ("", "", "", True)
    else:
        host = next(iter(active_hosts))
        raw_url, raw_tok = by_host_raw[host]
    if not raw_url.strip() and not raw_tok.strip():
        return ("", "", "", False)
    try:
        clean_url = validate_gateway_url(raw_url) if raw_url else ""
    except CredentialError:
        clean_url = ""
    clean_tok = validate_token(raw_tok)
    if clean_url and clean_tok:
        return (clean_url, clean_tok, f"env:{host}", False)
    return ("", "", f"env:{host}", True)


def _read_strict_token_file(path: Path) -> str:
    """Read a strictly 0600, non-symlink, user-owned regular token file via O_NOFOLLOW."""
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return ""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ""
        if st.st_uid != os.getuid():
            return ""
        if stat.S_IMODE(st.st_mode) != 0o600:
            return ""
        if st.st_size <= 0 or st.st_size > MAX_TOKEN_FILE_BYTES:
            return ""
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw = fh.read(MAX_TOKEN_FILE_BYTES + 1)
    except (OSError, UnicodeDecodeError):
        return ""
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw.encode("utf-8")) > MAX_TOKEN_FILE_BYTES:
        return ""
    return validate_token(raw)


def _read_keychain_token(
    service: str = KEYCHAIN_SERVICE,
    account: str = KEYCHAIN_ACCOUNT,
) -> tuple[str, str]:
    """Read Bearer token from macOS Keychain or Linux secret-tool (never touches argv with secret)."""
    if os.environ.get("VAGAA_MEDIA_DISABLE_KEYCHAIN") == "1":
        return ("", "")
    if not _SAFE_KC_LABEL_RE.match(service) or not _SAFE_KC_LABEL_RE.match(account):
        return ("", "")
    if sys.platform == "darwin":
        sec = shutil.which("security")
        if not sec:
            return ("", "")
        try:
            res = subprocess.run(
                [sec, "find-generic-password", "-s", service, "-a", account, "-w"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return ("", "")
        if res.returncode == 0:
            tok = validate_token(res.stdout)
            if tok:
                return (tok, "macos-keychain")
        return ("", "")

    st_bin = shutil.which("secret-tool")
    if st_bin:
        try:
            res = subprocess.run(
                [st_bin, "lookup", "service", service, "account", account],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return ("", "")
        if res.returncode == 0:
            tok = validate_token(res.stdout)
            if tok:
                return (tok, "linux-secret-tool")
    return ("", "")


def _delete_keychain_token(
    service: str = KEYCHAIN_SERVICE,
    account: str = KEYCHAIN_ACCOUNT,
) -> None:
    """Best-effort removal of a Keychain entry during backend migration."""
    if os.environ.get("VAGAA_MEDIA_DISABLE_KEYCHAIN") == "1":
        return
    if not _SAFE_KC_LABEL_RE.match(service) or not _SAFE_KC_LABEL_RE.match(account):
        return
    if sys.platform == "darwin":
        sec = shutil.which("security")
        if not sec:
            return
        try:
            subprocess.run(
                [sec, "delete-generic-password", "-s", service, "-a", account],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        return
    st_bin = shutil.which("secret-tool")
    if st_bin:
        try:
            subprocess.run(
                [st_bin, "clear", "service", service, "account", account],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def _extract_url_from_settings_file(path: Path) -> str:
    """Read ONLY non-sensitive media_mcp_url from host settings.json via O_NOFOLLOW."""
    raw = model.read_regular_file(path, max_bytes=256 * 1024)
    if not raw:
        return ""
    try:
        doc = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(doc, dict):
        return ""

    # Walk bounded known plugin-config containers looking only for media_mcp_url
    containers: list[Any] = [
        doc.get("pluginOptions"),
        doc.get("pluginConfigs"),
        doc.get("plugins"),
        doc.get("enabledPlugins"),
    ]
    for box in containers:
        if not isinstance(box, dict):
            continue
        for k, v in box.items():
            if not isinstance(k, str) or "vagaa-media" not in k:
                continue
            if isinstance(v, dict):
                for uk in ("media_mcp_url", "MEDIA_MCP_URL", "url"):
                    cand = v.get(uk)
                    if isinstance(cand, str) and cand.strip():
                        try:
                            return validate_gateway_url(cand)
                        except CredentialError:
                            pass
                nested = v.get("userConfig") or v.get("options") or v.get("config")
                if isinstance(nested, dict):
                    for uk in ("media_mcp_url", "MEDIA_MCP_URL", "url"):
                        cand = nested.get(uk)
                        if isinstance(cand, str) and cand.strip():
                            try:
                                return validate_gateway_url(cand)
                            except CredentialError:
                                pass
    return ""


def load_endpoint_config(config_dir: Path | None = None) -> dict[str, Any] | None:
    """Load unified endpoint + token_backend + generation binding from endpoint.json.

    Returns ``None`` ONLY when ``endpoint.json`` does not exist.
    When ``endpoint.json`` exists but is corrupted or violates schema v2 invariants
    (e.g. unknown/invalid ``token_backend``, invalid ``token_file``, missing keychain labels),
    returns ``{"valid": False, ...}`` so callers fail-closed instead of falling back to legacy.
    """
    cdir = config_dir or default_config_dir()
    ep_path = cdir / "endpoint.json"
    try:
        os.lstat(ep_path)
    except FileNotFoundError:
        return None
    except OSError:
        return {"valid": False, "schema_version": 0, "error": "Cannot stat endpoint.json"}

    raw = model.read_regular_file(ep_path, max_bytes=MAX_ENDPOINT_BYTES)
    if not raw:
        return {"valid": False, "schema_version": 0, "error": "Unreadable or unsafe endpoint.json"}
    try:
        doc = json.loads(raw)
    except ValueError:
        return {"valid": False, "schema_version": 0, "error": "Malformed JSON in endpoint.json"}
    if not isinstance(doc, dict):
        return {"valid": False, "schema_version": 0, "error": "endpoint.json root must be a JSON object"}

    sv = doc.get("schema_version")
    is_v2_plus = (isinstance(sv, int) and not isinstance(sv, bool) and sv >= 2) or ("token_backend" in doc)
    err_sv = sv if isinstance(sv, int) and not isinstance(sv, bool) else (2 if is_v2_plus else 0)

    clean_url = ""
    for key in ("url", "media_mcp_url", "MEDIA_MCP_URL"):
        if key not in doc:
            continue
        try:
            validated = validate_gateway_url(doc[key])
        except CredentialError:
            return {"valid": False, "schema_version": err_sv, "error": f"Invalid gateway URL in field {key!r}"}
        if clean_url and not _urls_same_gateway(clean_url, validated):
            return {"valid": False, "schema_version": err_sv, "error": "Conflicting gateway URLs in endpoint.json"}
        if not clean_url:
            clean_url = validated

    if not clean_url:
        return {"valid": False, "schema_version": err_sv, "error": "Missing or invalid gateway URL"}

    if is_v2_plus:
        raw_backend = doc.get("token_backend")
        if not isinstance(raw_backend, str) or raw_backend not in VALID_TOKEN_BACKENDS:
            return {
                "valid": False,
                "schema_version": sv if isinstance(sv, int) else 2,
                "url": clean_url,
                "token_backend": str(raw_backend or ""),
                "error": f"Unsupported or invalid token_backend: {raw_backend!r}",
            }

        # H1: Strictly distinguish absent `generation` key (legacy v2 compat) from explicit null/empty/invalid!
        if "generation" in doc:
            raw_gen = doc.get("generation")
            if not isinstance(raw_gen, str) or not _SAFE_GEN_RE.match(raw_gen):
                return {
                    "valid": False,
                    "schema_version": sv if isinstance(sv, int) else 2,
                    "url": clean_url,
                    "token_backend": raw_backend,
                    "error": f"Invalid generation in endpoint.json: {raw_gen!r}",
                }
            gen = raw_gen
        else:
            gen = ""

        if raw_backend == "file-0600":
            has_tf = "token_file" in doc
            raw_tf = doc.get("token_file")
            if gen:
                expected_tf = f"token.{gen}"
                if not isinstance(raw_tf, str) or raw_tf != expected_tf:
                    return {
                        "valid": False,
                        "schema_version": sv if isinstance(sv, int) else 2,
                        "url": clean_url,
                        "token_backend": raw_backend,
                        "error": f"token_file {raw_tf!r} does not match generation {gen!r}",
                    }
                token_file = raw_tf
            elif not has_tf:
                token_file = "token"
            elif isinstance(raw_tf, str) and raw_tf == "token":
                token_file = "token"
            else:
                return {
                    "valid": False,
                    "schema_version": sv if isinstance(sv, int) else 2,
                    "url": clean_url,
                    "token_backend": raw_backend,
                    "error": f"Legacy endpoint.json without generation only accepts token_file='token', got {raw_tf!r}",
                }
            return {
                "valid": True,
                "schema_version": sv if isinstance(sv, int) else 2,
                "url": clean_url,
                "token_backend": "file-0600",
                "token_file": token_file,
                "generation": gen,
                "keychain_service": KEYCHAIN_SERVICE,
                "keychain_account": keychain_account_for_dir(cdir),
            }

        # Keychain backends in schema v2+ require strictly valid service & account labels
        raw_svc = doc.get("keychain_service")
        raw_acct = doc.get("keychain_account")
        if (
            not isinstance(raw_svc, str)
            or not _SAFE_KC_LABEL_RE.match(raw_svc)
            or not isinstance(raw_acct, str)
            or not _SAFE_KC_LABEL_RE.match(raw_acct)
        ):
            return {
                "valid": False,
                "schema_version": sv if isinstance(sv, int) else 2,
                "url": clean_url,
                "token_backend": raw_backend,
                "error": "Missing or invalid keychain_service / keychain_account in endpoint.json",
            }
        if gen:
            expected_acct = keychain_account_for_dir(cdir, generation=gen)
            if raw_acct != expected_acct:
                return {
                    "valid": False,
                    "schema_version": sv if isinstance(sv, int) else 2,
                    "url": clean_url,
                    "token_backend": raw_backend,
                    "error": f"keychain_account {raw_acct!r} does not match generation {gen!r}",
                }
        else:
            expected_legacy_acct = keychain_account_for_dir(cdir)
            if raw_acct != expected_legacy_acct:
                return {
                    "valid": False,
                    "schema_version": sv if isinstance(sv, int) else 2,
                    "url": clean_url,
                    "token_backend": raw_backend,
                    "error": f"Legacy endpoint.json without generation only accepts keychain_account {expected_legacy_acct!r}, got {raw_acct!r}",
                }
        return {
            "valid": True,
            "schema_version": sv if isinstance(sv, int) else 2,
            "url": clean_url,
            "token_backend": raw_backend,
            "token_file": "",
            "generation": gen,
            "keychain_service": raw_svc,
            "keychain_account": raw_acct,
        }

    # Legacy schema v1 (no token_backend field)
    if "generation" in doc:
        return {
            "valid": False,
            "schema_version": 1,
            "url": clean_url,
            "error": "Unexpected generation field in legacy schema v1 endpoint.json",
        }
    raw_svc = doc.get("keychain_service")
    service = raw_svc if isinstance(raw_svc, str) and _SAFE_KC_LABEL_RE.match(raw_svc) else KEYCHAIN_SERVICE
    raw_acct = doc.get("keychain_account")
    expected_v1_acct = keychain_account_for_dir(cdir)
    if "keychain_account" in doc:
        if not isinstance(raw_acct, str) or raw_acct not in (expected_v1_acct, KEYCHAIN_ACCOUNT):
            return {
                "valid": False,
                "schema_version": 1,
                "url": clean_url,
                "error": f"Invalid legacy schema v1 keychain_account: {raw_acct!r}",
            }
        account = raw_acct
    elif sv == 1 and cdir.expanduser().resolve() == default_config_dir().expanduser().resolve():
        account = KEYCHAIN_ACCOUNT
    else:
        account = expected_v1_acct

    return {
        "valid": True,
        "schema_version": 1,
        "url": clean_url,
        "token_backend": "",
        "token_file": "token",
        "generation": "",
        "keychain_service": service,
        "keychain_account": account,
    }


def load_configured_url(
    *,
    config_dir: Path | None = None,
    allow_host_settings: bool = True,
) -> str:
    """Resolve non-sensitive gateway URL from endpoint.json or host settings.json."""
    cdir = config_dir or default_config_dir()
    ep_cfg = load_endpoint_config(cdir)
    if ep_cfg is not None:
        if ep_cfg.get("valid") and ep_cfg.get("url"):
            return str(ep_cfg["url"])
        return ""

    if allow_host_settings and os.environ.get("VAGAA_MEDIA_DISABLE_HOST_SETTINGS") != "1":
        cc_dir_env = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        sm_dir_env = os.environ.get("SEMA_CONFIG_DIR", "").strip()
        # When host config dir is explicitly overridden without a bound endpoint.json,
        # refuse to discover an unbound gateway URL that could be paired with old credentials.
        if cc_dir_env or sm_dir_env:
            return ""
        cc_sp = Path.home() / ".claude" / "settings.json"
        sm_sp = Path.home() / ".sema" / "settings.json"
        found_urls: list[str] = []
        found_bases: set[str] = set()
        for sp in (cc_sp, sm_sp):
            found = _extract_url_from_settings_file(sp)
            if found:
                try:
                    found_bases.add(normalize_gateway_base_url(found))
                    found_urls.append(found)
                except CredentialError:
                    continue
        if len(found_bases) > 1:
            return ""
        if found_urls:
            return found_urls[0]
    return ""


def has_stored_credentials(config_dir: Path | None = None) -> bool:
    """Fast non-blocking check whether endpoint.json + bound token backend are configured."""
    cdir = config_dir or default_config_dir()
    ep_cfg = load_endpoint_config(cdir)
    if not ep_cfg or not ep_cfg.get("valid"):
        return False
    backend = ep_cfg.get("token_backend") or ""
    if backend == "file-0600":
        tok_name = str(ep_cfg.get("token_file") or "token")
        return bool(_read_strict_token_file(cdir / tok_name))
    if backend == "macos-keychain":
        return sys.platform == "darwin" and os.environ.get("VAGAA_MEDIA_DISABLE_KEYCHAIN") != "1"
    if backend == "linux-secret-tool":
        return sys.platform != "darwin" and os.environ.get("VAGAA_MEDIA_DISABLE_KEYCHAIN") != "1"
    return bool(_read_strict_token_file(cdir / "token"))


def _unlink_regular_non_symlink(path: Path) -> None:
    try:
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            os.unlink(path)
    except OSError:
        pass


def save_credentials_to_keychain(
    url: str,
    token: str,
    *,
    config_dir: Path | None = None,
    use_keychain: bool = True,
    service: str = KEYCHAIN_SERVICE,
) -> dict[str, Any]:
    """Persist endpoint URL (0600) and store token under a unique generation ID for crash-safe atomic switch.

    Every save allocates a fresh generation ID ``gen``:
    - Keychain backend writes a brand-new generational account ``cfg-<dir_hash>-<gen>`` and verifies readback.
    - ``file-0600`` backend writes a brand-new ``0600`` generational file ``token.<gen>`` and verifies readback.
    - Only AFTER verified readback does it atomically replace ``endpoint.json`` pointing to the new generation.
    - Only AFTER ``endpoint.json`` commits does it best-effort clean up the superseded generation.
    Any crash or failure mid-way leaves the previous ``(url, token)`` generation 100% intact and consistent!
    """
    clean_url = validate_gateway_url(url)
    clean_tok = validate_token(token)
    if not clean_tok:
        raise CredentialError("Token is empty, too long, or contains control characters")
    if not _SAFE_KC_LABEL_RE.match(service):
        raise CredentialError("Invalid keychain service identifier")

    cdir = model.ensure_secure_dir(config_dir or default_config_dir())
    with model.publish_lock(cdir):
        prev_cfg = load_endpoint_config(cdir)
        gen = secrets.token_hex(6)
        account = keychain_account_for_dir(cdir, generation=gen)
        tok_filename = f"token.{gen}"

        backend = "file-0600"
        stored_in_keychain = False

        if use_keychain and os.environ.get("VAGAA_MEDIA_DISABLE_KEYCHAIN") != "1":
            if sys.platform == "darwin":
                sec = shutil.which("security")
                if sec:
                    hex_tok = clean_tok.encode("utf-8").hex()
                    cmd_line = f"add-generic-password -a {account} -s {service} -U -X {hex_tok}\n"
                    try:
                        res = subprocess.run(
                            [sec, "-i"],
                            input=cmd_line,
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        if res.returncode == 0:
                            rb_tok, rb_src = _read_keychain_token(service=service, account=account)
                            if rb_tok == clean_tok and rb_src == "macos-keychain":
                                backend = "macos-keychain"
                                stored_in_keychain = True
                            else:
                                _delete_keychain_token(service, account)
                    except (OSError, subprocess.SubprocessError):
                        stored_in_keychain = False
            else:
                st_bin = shutil.which("secret-tool")
                if st_bin:
                    try:
                        res = subprocess.run(
                            [st_bin, "store", f"--label={service}", "service", service, "account", account],
                            input=clean_tok,
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        if res.returncode == 0:
                            rb_tok, rb_src = _read_keychain_token(service=service, account=account)
                            if rb_tok == clean_tok and rb_src == "linux-secret-tool":
                                backend = "linux-secret-tool"
                                stored_in_keychain = True
                            else:
                                _delete_keychain_token(service, account)
                    except (OSError, subprocess.SubprocessError):
                        stored_in_keychain = False

        staged_tok_path: Path | None = None
        if not stored_in_keychain:
            staged_tok_path = cdir / tok_filename
            model.atomic_write_text(staged_tok_path, clean_tok + "\n", mode=0o600)
            if _read_strict_token_file(staged_tok_path) != clean_tok:
                _unlink_regular_non_symlink(staged_tok_path)
                raise CredentialError("Failed verifying written 0600 token file")
            backend = "file-0600"

        endpoint_doc: dict[str, Any] = {
            "schema_version": 2,
            "url": clean_url,
            "token_backend": backend,
            "generation": gen,
            "updated_at": round(time.time(), 3),
        }
        if backend == "file-0600":
            endpoint_doc["token_file"] = tok_filename
        else:
            endpoint_doc["keychain_service"] = service
            endpoint_doc["keychain_account"] = account

        endpoint_text = json.dumps(endpoint_doc, ensure_ascii=False, indent=2) + "\n"
        if len(endpoint_text.encode("utf-8")) > MAX_ENDPOINT_BYTES:
            if staged_tok_path is not None:
                _unlink_regular_non_symlink(staged_tok_path)
            elif stored_in_keychain:
                _delete_keychain_token(service, account)
            raise CredentialError(
                f"Serialized endpoint.json exceeds {MAX_ENDPOINT_BYTES}-byte limit"
            )

        ep_path = cdir / "endpoint.json"
        try:
            model.atomic_write_text(
                ep_path,
                endpoint_text,
                mode=0o600,
            )
        except BaseException:
            # Roll back newly staged generation; previous generation stays 100% intact!
            if staged_tok_path is not None:
                _unlink_regular_non_symlink(staged_tok_path)
            elif stored_in_keychain:
                _delete_keychain_token(service, account)
            raise

        # Re-read and validate committed endpoint.json BEFORE cleaning up any superseded generation!
        rb_raw = model.read_regular_file(ep_path, max_bytes=MAX_ENDPOINT_BYTES)
        rb_cfg = load_endpoint_config(cdir)
        if (
            not rb_raw
            or not rb_cfg
            or not rb_cfg.get("valid")
            or rb_cfg.get("url") != clean_url
            or rb_cfg.get("token_backend") != backend
            or rb_cfg.get("generation") != gen
            or (backend == "file-0600" and rb_cfg.get("token_file") != tok_filename)
            or (
                backend != "file-0600"
                and (rb_cfg.get("keychain_service") != service or rb_cfg.get("keychain_account") != account)
            )
        ):
            raise CredentialError("Failed verifying committed endpoint.json readback")

        # Best-effort cleanup of superseded generation AFTER atomic commit of endpoint.json
        if prev_cfg and prev_cfg.get("valid"):
            prev_backend = str(prev_cfg.get("token_backend") or "")
            if prev_backend in ("macos-keychain", "linux-secret-tool"):
                prev_svc = str(prev_cfg.get("keychain_service") or service)
                prev_acct = str(prev_cfg.get("keychain_account") or "")
                if prev_acct and (backend == "file-0600" or prev_acct != account or prev_svc != service):
                    _delete_keychain_token(prev_svc, prev_acct)
            elif prev_backend == "file-0600":
                prev_tf = str(prev_cfg.get("token_file") or "token")
                if backend != "file-0600" or prev_tf != tok_filename:
                    _unlink_regular_non_symlink(cdir / prev_tf)

        # Clean up legacy unversioned keychain account when explicitly disabling keychain
        if backend == "file-0600" and not use_keychain:
            _delete_keychain_token(service, keychain_account_for_dir(cdir))

        # Clean up legacy `token` file and any orphaned `token.<gen>` files other than the active one
        active_tf = tok_filename if backend == "file-0600" else ""
        if active_tf != "token":
            _unlink_regular_non_symlink(cdir / "token")
        for cand in cdir.glob("token.*"):
            if cand.name != active_tf and _SAFE_TOKEN_FILE_RE.match(cand.name):
                _unlink_regular_non_symlink(cand)

        return {
            "ok": True,
            "backend": backend,
            "config_dir": str(cdir),
            "generation": gen,
            "keychain_account": account if stored_in_keychain else keychain_account_for_dir(cdir),
            "token_file": tok_filename if backend == "file-0600" else None,
        }


def _urls_same_gateway(url_a: str, url_b: str) -> bool:
    """Return True iff both URLs normalize to the exact same gateway scheme/host/port/prefix."""
    return normalize_gateway_base_url(url_a) == normalize_gateway_base_url(url_b)


def _enforce_bound_url_override(bound_url: str, override_clean: str, *, source_label: str) -> str:
    """Forbid cross-gateway URL overrides on bound credentials (same-gateway /mcp <-> /mcp-compact allowed)."""
    if not override_clean:
        return bound_url
    if not _urls_same_gateway(override_clean, bound_url):
        raise CredentialError(
            f"Refusing to override gateway URL bound to {source_label} credentials across different gateways"
        )
    return override_clean


def _parse_stdin_credentials(stream: TextIO) -> tuple[str, str]:
    raw = stream.read(MAX_CRED_BYTES + 1)
    if not raw or len(raw.encode("utf-8")) > MAX_CRED_BYTES:
        return ("", "")
    stripped = raw.strip()
    if not stripped:
        return ("", "")
    if stripped.startswith("{"):
        try:
            doc = json.loads(stripped)
        except ValueError:
            return ("", "")
        if not isinstance(doc, dict):
            return ("", "")
        # H1: Strictly distinguish missing URL key from explicit null/empty/whitespace/non-str!
        # Whenever ANY URL key is present in stdin JSON, validate it unconditionally (fail closed,
        # NEVER skip validation and fall back to local endpoint.json!).
        clean_url = ""
        for uk in ("url", "media_mcp_url", "MEDIA_MCP_URL"):
            if uk not in doc:
                continue
            validated = validate_gateway_url(doc[uk])
            if clean_url and not _urls_same_gateway(clean_url, validated):
                raise CredentialError("Conflicting gateway URLs provided in --credentials-stdin")
            if not clean_url:
                clean_url = validated
        raw_tok = doc.get("token") or doc.get("media_mcp_token") or doc.get("MEDIA_MCP_TOKEN") or ""
        return (clean_url, validate_token(raw_tok))

    # H1: Preserve exact original line positions before any stripping!
    # NEVER call raw.strip() or drop blank lines before splitting: an empty/whitespace first line
    # in 2-line stdin format (e.g. "\ntoken\n" or "  \ntoken\n") MUST fail closed with CredentialError
    # rather than collapsing into single-line token-only and falling back to the local gateway!
    raw_lines = raw.splitlines()
    if len(raw_lines) >= 2:
        line0 = raw_lines[0].strip()
        if not line0:
            raise CredentialError("empty URL in 2-line stdin credentials")
        clean_url = validate_gateway_url(line0)
        line1 = raw_lines[1].strip()
        if not line1:
            raise CredentialError("empty token in 2-line stdin credentials")
        clean_tok = validate_token(line1)
        if not clean_tok:
            raise CredentialError("invalid token in 2-line stdin credentials")
        return (clean_url, clean_tok)
    if len(raw_lines) == 1:
        return ("", validate_token(raw_lines[0].strip()))
    return ("", "")


def resolve_credentials(
    *,
    credentials_stdin: bool = False,
    stdin_stream: TextIO | None = None,
    config_dir: Path | None = None,
    url_override: str = "",
    allow_keychain: bool = True,
    allow_host_settings: bool = True,
    scrub_env: bool = True,
) -> tuple[str, str, str]:
    """Resolve ``(gateway_url, bearer_token, source)`` according to strict priority.

    Priority:
      1. ``--credentials-stdin`` (when ``credentials_stdin=True``)
      2. Host plugin env vars (``CLAUDE/SEMA/AGY_PLUGIN_OPTION_*``) — scrubbed immediately
      3. OS native Keychain or strict ``0600`` non-symlink ``<config_dir>/token``
         paired with ``<config_dir>/endpoint.json`` (or host settings URL)

    Raises ``CredentialError`` if an explicitly provided ``url_override`` or stdin URL is
    malformed, or if ``url_override`` attempts to redirect bound credentials to a different gateway.
    """
    cdir = config_dir or default_config_dir()
    override_clean = ""
    if url_override is not None and (not isinstance(url_override, str) or url_override.strip()):
        override_clean = validate_gateway_url(url_override)

    # 1. Explicit stdin pipe takes top priority when requested
    if credentials_stdin:
        if scrub_env:
            scrub_plugin_option_env()
        stream = sys.stdin if stdin_stream is None else stdin_stream
        s_url, s_tok = _parse_stdin_credentials(stream)
        if s_url:
            eff_url = _enforce_bound_url_override(s_url, override_clean, source_label="stdin")
        else:
            eff_url = override_clean or load_configured_url(config_dir=cdir, allow_host_settings=allow_host_settings)
        if eff_url and s_tok:
            return (eff_url, s_tok, "stdin")
        return ("", "", "none")

    # 2. Host-injected environment variables (scrubbed immediately from os.environ).
    # H1: Strict complete-pair binding — NEVER stitch partial host URL/TOKEN with local stored credentials
    # and NEVER allow url_override to redirect a host-bound token to a different gateway!
    env_url, env_tok, env_src, env_partial = _read_host_env_credentials(scrub_env=scrub_env)
    if env_partial:
        return ("", "", "none")
    if env_url and env_tok:
        eff_url = _enforce_bound_url_override(env_url, override_clean, source_label="host environment")
        return (eff_url, env_tok, env_src or "env")

    # 3. Unified endpoint.json + strictly bound generational token backend (fail-closed on invalid schema v2!)
    ep_cfg = load_endpoint_config(cdir)
    if ep_cfg is not None:
        if not ep_cfg.get("valid"):
            return ("", "", "none")
        bound_url = str(ep_cfg["url"])
        cfg_url = _enforce_bound_url_override(bound_url, override_clean, source_label="stored endpoint.json")
        saved_backend = str(ep_cfg.get("token_backend") or "")
        if saved_backend == "file-0600":
            tok_name = str(ep_cfg.get("token_file") or "token")
            file_tok = _read_strict_token_file(cdir / tok_name)
            if file_tok:
                return (cfg_url, file_tok, "file-0600")
            return ("", "", "none")

        if saved_backend in ("macos-keychain", "linux-secret-tool"):
            if not allow_keychain:
                return ("", "", "none")
            kc_tok, kc_src = _read_keychain_token(
                service=str(ep_cfg["keychain_service"]),
                account=str(ep_cfg["keychain_account"]),
            )
            if kc_tok and kc_src == saved_backend:
                return (cfg_url, kc_tok, kc_src)
            return ("", "", "none")

        # Schema v1 legacy endpoint.json (no token_backend field)
        if allow_keychain:
            kc_tok, kc_src = _read_keychain_token(
                service=str(ep_cfg["keychain_service"]),
                account=str(ep_cfg["keychain_account"]),
            )
            if kc_tok:
                return (cfg_url, kc_tok, kc_src)
        file_tok = _read_strict_token_file(cdir / "token")
        if file_tok:
            return (cfg_url, file_tok, "file-0600")
        return ("", "", "none")

    # Legacy fallback ONLY when no endpoint.json exists (e.g. host settings URL only)
    configured_url = load_configured_url(
        config_dir=cdir,
        allow_host_settings=allow_host_settings,
    )
    if not configured_url:
        if override_clean:
            raise CredentialError("Refusing to pair --url override with unbound stored credentials")
        return ("", "", "none")
    cfg_url = _enforce_bound_url_override(configured_url, override_clean, source_label="configured")

    if allow_keychain:
        acct = keychain_account_for_dir(cdir)
        kc_tok, kc_src = _read_keychain_token(service=KEYCHAIN_SERVICE, account=acct)
        if kc_tok:
            return (cfg_url, kc_tok, kc_src)
        if cdir.expanduser().resolve() == default_config_dir().expanduser().resolve():
            kc_tok, kc_src = _read_keychain_token(service=KEYCHAIN_SERVICE, account=KEYCHAIN_ACCOUNT)
            if kc_tok:
                return (cfg_url, kc_tok, kc_src)

    file_tok = _read_strict_token_file(cdir / "token")
    if file_tok:
        return (cfg_url, file_tok, "file-0600")

    return ("", "", "none")
