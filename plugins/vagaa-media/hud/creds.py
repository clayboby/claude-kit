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
MAX_TOKEN_BYTES = 4096
MAX_TOKEN_FILE_BYTES = MAX_TOKEN_BYTES + 2

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SAFE_KC_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}\Z")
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


def keychain_account_for_dir(config_dir: Path | None = None) -> str:
    """Derive a deterministic, non-secret Keychain account name isolated per config_dir."""
    cdir = (config_dir or default_config_dir()).expanduser().resolve()
    digest = hashlib.sha256(str(cdir).encode("utf-8")).hexdigest()[:12]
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


def _read_host_env_credentials(*, scrub_env: bool = True) -> tuple[str, str, str]:
    """Read credentials from exactly one active host plugin prefix, then scrub env."""
    active: list[tuple[str, str, str]] = []
    for host, prefix in _HOST_PREFIXES:
        has_any = any(k.startswith(prefix) and bool(v) for k, v in os.environ.items())
        if not has_any:
            continue
        url = (
            os.environ.get(f"{prefix}MEDIA_MCP_URL", "")
            or os.environ.get(f"{prefix}media_mcp_url", "")
        ).strip()
        tok = (
            os.environ.get(f"{prefix}MEDIA_MCP_TOKEN", "")
            or os.environ.get(f"{prefix}media_mcp_token", "")
        ).strip()
        active.append((host, url, tok))

    if scrub_env:
        scrub_plugin_option_env()

    if len(active) != 1:
        return ("", "", "")

    host, raw_url, raw_tok = active[0]
    try:
        clean_url = validate_gateway_url(raw_url) if raw_url else ""
    except CredentialError:
        clean_url = ""
    clean_tok = validate_token(raw_tok)
    if clean_url and clean_tok:
        return (clean_url, clean_tok, f"env:{host}")
    return (clean_url, clean_tok, f"env:{host}" if (clean_url or clean_tok) else "")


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
    """Load unified endpoint + token_backend + keychain namespace config from endpoint.json."""
    cdir = config_dir or default_config_dir()
    raw = model.read_regular_file(cdir / "endpoint.json", max_bytes=4096)
    if not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None

    clean_url = ""
    for key in ("url", "media_mcp_url", "MEDIA_MCP_URL"):
        cand = doc.get(key)
        if isinstance(cand, str) and cand.strip():
            try:
                clean_url = validate_gateway_url(cand)
                break
            except CredentialError:
                pass
    if not clean_url:
        return None

    raw_backend = doc.get("token_backend")
    backend = raw_backend if isinstance(raw_backend, str) and raw_backend in ("file-0600", "macos-keychain", "linux-secret-tool") else ""

    raw_svc = doc.get("keychain_service")
    service = raw_svc if isinstance(raw_svc, str) and _SAFE_KC_LABEL_RE.match(raw_svc) else KEYCHAIN_SERVICE

    raw_acct = doc.get("keychain_account")
    if isinstance(raw_acct, str) and _SAFE_KC_LABEL_RE.match(raw_acct):
        account = raw_acct
    elif doc.get("schema_version") == 1 and cdir.expanduser().resolve() == default_config_dir().expanduser().resolve():
        account = KEYCHAIN_ACCOUNT
    else:
        account = keychain_account_for_dir(cdir)

    return {
        "url": clean_url,
        "token_backend": backend,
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
    if ep_cfg and ep_cfg.get("url"):
        return str(ep_cfg["url"])

    if allow_host_settings and os.environ.get("VAGAA_MEDIA_DISABLE_HOST_SETTINGS") != "1":
        for sp in (
            Path.home() / ".claude" / "settings.json",
            Path.home() / ".sema" / "settings.json",
        ):
            found = _extract_url_from_settings_file(sp)
            if found:
                return found
    return ""


def has_stored_credentials(config_dir: Path | None = None) -> bool:
    """Fast non-blocking check whether endpoint.json + bound token backend are configured."""
    cdir = config_dir or default_config_dir()
    ep_cfg = load_endpoint_config(cdir)
    if not ep_cfg:
        return False
    backend = ep_cfg.get("token_backend") or ""
    if backend == "file-0600":
        return bool(_read_strict_token_file(cdir / "token"))
    if backend in ("macos-keychain", "linux-secret-tool"):
        return os.environ.get("VAGAA_MEDIA_DISABLE_KEYCHAIN") != "1"
    return bool(_read_strict_token_file(cdir / "token"))


def save_credentials_to_keychain(
    url: str,
    token: str,
    *,
    config_dir: Path | None = None,
    use_keychain: bool = True,
    service: str = KEYCHAIN_SERVICE,
) -> dict[str, Any]:
    """Persist endpoint URL (0600) and store token in isolated OS Keychain (zero argv!) or strict 0600 file.

    On macOS, passes the hex-encoded token over stdin to ``security -i`` using ``-X <hex>``
    with a per-``config_dir`` account so the plaintext token NEVER appears in process argv (``ps``)
    and separate config directories never collide.
    On Linux, passes the token over stdin to ``secret-tool store`` with the per-``config_dir`` account.
    Verifies the newly written backend BEFORE atomically committing ``endpoint.json``, then cleans up
    any superseded backend entry.
    """
    clean_url = validate_gateway_url(url)
    clean_tok = validate_token(token)
    if not clean_tok:
        raise CredentialError("Token is empty, too long, or contains control characters")
    if not _SAFE_KC_LABEL_RE.match(service):
        raise CredentialError("Invalid keychain service identifier")

    cdir = model.ensure_secure_dir(config_dir or default_config_dir())
    account = keychain_account_for_dir(cdir)
    prev_cfg = load_endpoint_config(cdir)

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
                except (OSError, subprocess.SubprocessError):
                    stored_in_keychain = False

    if not stored_in_keychain:
        tok_path = cdir / "token"
        model.atomic_write_text(tok_path, clean_tok + "\n", mode=0o600)
        if _read_strict_token_file(tok_path) != clean_tok:
            raise CredentialError("Failed verifying written 0600 token file")
        backend = "file-0600"

    endpoint_doc = {
        "schema_version": 2,
        "url": clean_url,
        "token_backend": backend,
        "keychain_service": service,
        "keychain_account": account,
        "updated_at": round(time.time(), 3),
    }
    model.atomic_write_text(
        cdir / "endpoint.json",
        json.dumps(endpoint_doc, ensure_ascii=False, indent=2) + "\n",
        mode=0o600,
    )

    # Best-effort cleanup of superseded backend AFTER atomic commit of endpoint.json
    if backend == "file-0600":
        if prev_cfg and prev_cfg.get("token_backend") in ("macos-keychain", "linux-secret-tool"):
            _delete_keychain_token(str(prev_cfg["keychain_service"]), str(prev_cfg["keychain_account"]))
        if not prev_cfg or prev_cfg.get("keychain_account") != account or prev_cfg.get("keychain_service") != service:
            if not use_keychain:
                _delete_keychain_token(service, account)
    else:
        stale_tok = cdir / "token"
        try:
            if stale_tok.exists() and not stale_tok.is_symlink():
                os.unlink(stale_tok)
        except OSError:
            pass

    return {
        "ok": True,
        "backend": backend,
        "config_dir": str(cdir),
        "keychain_account": account,
    }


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
        raw_url = doc.get("url") or doc.get("media_mcp_url") or doc.get("MEDIA_MCP_URL") or ""
        raw_tok = doc.get("token") or doc.get("media_mcp_token") or doc.get("MEDIA_MCP_TOKEN") or ""
        clean_url = ""
        if isinstance(raw_url, str) and raw_url.strip():
            try:
                clean_url = validate_gateway_url(raw_url)
            except CredentialError:
                clean_url = ""
        return (clean_url, validate_token(raw_tok))

    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if len(lines) >= 2:
        try:
            clean_url = validate_gateway_url(lines[0])
        except CredentialError:
            clean_url = ""
        return (clean_url, validate_token(lines[1]))
    if len(lines) == 1:
        return ("", validate_token(lines[0]))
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
    """
    cdir = config_dir or default_config_dir()
    override_clean = ""
    if url_override and url_override.strip():
        try:
            override_clean = validate_gateway_url(url_override)
        except CredentialError:
            override_clean = ""

    # 1. Explicit stdin pipe takes top priority when requested
    if credentials_stdin:
        if scrub_env:
            scrub_plugin_option_env()
        stream = sys.stdin if stdin_stream is None else stdin_stream
        s_url, s_tok = _parse_stdin_credentials(stream)
        eff_url = override_clean or s_url or load_configured_url(config_dir=cdir, allow_host_settings=allow_host_settings)
        if eff_url and s_tok:
            return (eff_url, s_tok, "stdin")
        return ("", "", "none")

    # 2. Host-injected environment variables (scrubbed immediately from os.environ)
    env_url, env_tok, env_src = _read_host_env_credentials(scrub_env=scrub_env)
    eff_env_url = override_clean or env_url
    if eff_env_url and env_tok:
        return (eff_env_url, env_tok, env_src or "env")

    # 3. Unified endpoint.json + strictly bound token backend (never ignores saved token_backend!)
    ep_cfg = load_endpoint_config(cdir)
    cfg_url = eff_env_url or (str(ep_cfg["url"]) if ep_cfg else "") or load_configured_url(
        config_dir=cdir,
        allow_host_settings=allow_host_settings,
    )
    if not cfg_url:
        return ("", "", "none")

    saved_backend = str(ep_cfg.get("token_backend") or "") if ep_cfg else ""
    if saved_backend == "file-0600":
        file_tok = _read_strict_token_file(cdir / "token")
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
        if kc_tok:
            return (cfg_url, kc_tok, kc_src)
        return ("", "", "none")

    # Legacy fallback when no endpoint.json token_backend is recorded (e.g. host settings URL only)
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
