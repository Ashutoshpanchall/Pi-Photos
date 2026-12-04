"""Rotating file logging with secret/PII redaction and diagnostic bundle export."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

from .paths import ServerPaths

# Redaction patterns for Bearer tokens, pairing codes, invite codes, private keys, query codes
_RE_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/=]{6,}", re.IGNORECASE)
_RE_JSON_TOKEN = re.compile(r'("(?:token|auth_token|local_admin_token|admin_token)"\s*:\s*")[^"]+(")', re.IGNORECASE)
_RE_JSON_CODE = re.compile(r'("(?:code|invite_code|pairing_code)"\s*:\s*")[^"]+(")', re.IGNORECASE)
_RE_QUERY_SECRET = re.compile(r"([?&](?:code|token|nonce)=)[^&\s\"']+", re.IGNORECASE)
_RE_PAIR_LINE = re.compile(r"(Pairing code:\s*)[A-Za-z0-9\- ]{4,}", re.IGNORECASE)
_RE_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)


def redact_text(text: str, extra_secrets: Optional[list[str]] = None) -> str:
    """Scrub secrets, tokens, pairing codes, private keys, and personal home paths."""
    if not text:
        return text
    result = _RE_PRIVATE_KEY.sub("[PRIVATE_KEY_REDACTED]", text)
    result = _RE_BEARER.sub(r"\1[REDACTED]", result)
    result = _RE_JSON_TOKEN.sub(r"\1[REDACTED]\2", result)
    result = _RE_JSON_CODE.sub(r"\1[REDACTED]\2", result)
    result = _RE_QUERY_SECRET.sub(r"\1[REDACTED]", result)
    result = _RE_PAIR_LINE.sub(r"\1[REDACTED]", result)

    if extra_secrets:
        for secret in extra_secrets:
            s = secret.strip()
            if len(s) >= 6:
                result = result.replace(s, "[REDACTED]")

    # Replace personal home directory prefix
    home_str = str(Path.home())
    if home_str and len(home_str) > 3:
        placeholder = "%USERPROFILE%" if sys.platform == "win32" else "~"
        result = result.replace(home_str, placeholder)
        result = result.replace(home_str.replace("\\", "/"), placeholder)

    username = os.environ.get("USERNAME") or os.environ.get("USER")
    if username and len(username) >= 3:
        result = re.sub(
            rf"(Users[/\\]){re.escape(username)}([/\\])",
            r"\1[USER]\2",
            result,
            flags=re.IGNORECASE,
        )

    return result


class RedactingFilter(logging.Filter):
    """Logging filter that redacts sensitive credentials from emitted log records."""

    def __init__(self, extra_secrets: Optional[list[str]] = None) -> None:
        super().__init__()
        self._extra_secrets = extra_secrets or []

    def update_secrets(self, secrets_list: list[str]) -> None:
        self._extra_secrets = [s for s in secrets_list if s and len(s.strip()) >= 6]

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            scrubbed = redact_text(rendered, extra_secrets=self._extra_secrets)
            if scrubbed != rendered:
                record.msg = scrubbed
                record.args = ()
        except Exception:
            pass
        return True


def configure_rotating_logging(
    logs_dir: Path,
    log_filename: str = "desktop.log",
    extra_secrets: Optional[list[str]] = None,
) -> RedactingFilter:
    """Attach a redacting RotatingFileHandler (5 MB x 5) if not already registered."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = (logs_dir / log_filename).resolve()

    root_logger = logging.getLogger()
    if root_logger.level == logging.NOTSET or root_logger.level > logging.INFO:
        root_logger.setLevel(logging.INFO)

    redactor = RedactingFilter(extra_secrets=extra_secrets)
    for h in root_logger.handlers:
        if isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")).resolve() == log_path:
            if not any(isinstance(f, RedactingFilter) for f in h.filters):
                h.addFilter(redactor)
            return redactor

    handler = RotatingFileHandler(
        log_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] [%(name)s]: %(message)s"))
    handler.addFilter(redactor)
    root_logger.addHandler(handler)
    return redactor


def _tail_redacted_log(log_path: Path, max_lines: int = 200, extra_secrets: Optional[list[str]] = None) -> list[str]:
    if not log_path.is_file():
        return []
    try:
        lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        return [redact_text(line, extra_secrets=extra_secrets) for line in lines[-max_lines:]]
    except Exception:
        return []


def collect_redacted_diagnostics(
    paths: ServerPaths,
    runtime_status: Optional[dict[str, Any]] = None,
    storage_summary: Optional[dict[str, Any]] = None,
    power_status: Optional[dict[str, Any]] = None,
    autostart_status: Optional[dict[str, Any]] = None,
    include_doctor: bool = True,
) -> dict[str, Any]:
    """Build a shareable diagnostics dictionary with all tokens, codes, keys, and home paths scrubbed."""
    extra_secrets: list[str] = []
    if paths.local_admin_token_path.is_file():
        try:
            tok = paths.local_admin_token_path.read_text(encoding="utf-8").strip()
            if tok:
                extra_secrets.append(tok)
        except Exception:
            pass

    cfg_redacted: dict[str, Any] = {}
    if paths.config_path.is_file():
        try:
            raw_cfg = json.loads(paths.config_path.read_text(encoding="utf-8"))
            for k, v in raw_cfg.items():
                if any(s in k.lower() for s in ("token", "secret", "password", "key", "code")):
                    cfg_redacted[k] = "[REDACTED]"
                elif isinstance(v, str):
                    cfg_redacted[k] = redact_text(v, extra_secrets=extra_secrets)
                else:
                    cfg_redacted[k] = v
        except Exception as exc:
            cfg_redacted = {"error": f"unreadable config.json: {redact_text(str(exc), extra_secrets)}"}

    doctor_report = None
    if include_doctor:
        try:
            from .doctor import ServerDoctor
            doc = ServerDoctor(paths)
            checks = doc.run_all()
            doctor_report = [
                {
                    "name": c.name,
                    "status": c.status,
                    "message": redact_text(c.message, extra_secrets=extra_secrets),
                    "fix_hint": redact_text(c.fix_hint or "", extra_secrets=extra_secrets) or None,
                }
                for c in checks
            ]
        except Exception as exc:
            doctor_report = [{"name": "doctor", "status": "WARN", "message": redact_text(str(exc), extra_secrets)}]

    raw_payload: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "app_version": "1.0.0",
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": sys.version.split()[0],
            "frozen": bool(getattr(sys, "frozen", False)),
        },
        "paths": {
            "data_dir": redact_text(str(paths.data_dir), extra_secrets=extra_secrets),
            "storage_dir": redact_text(str(paths.storage_dir), extra_secrets=extra_secrets),
            "cert_exists": paths.cert_path.is_file(),
            "key_exists": paths.key_path.is_file(),
            "db_exists": paths.db_path.is_file(),
        },
        "config": cfg_redacted,
        "runtime": runtime_status or {},
        "storage": storage_summary or {},
        "power": power_status or {},
        "autostart": autostart_status or {},
        "doctor": doctor_report,
        "logs": {
            "desktop": _tail_redacted_log(paths.logs_dir / "desktop.log", extra_secrets=extra_secrets),
            "server": _tail_redacted_log(paths.logs_dir / "server.log", extra_secrets=extra_secrets),
        },
    }

    # Final recursive sweep to ensure zero secret leaks anywhere in the serialized dict
    serialized = json.dumps(raw_payload, indent=2, default=str)
    scrubbed_json = redact_text(serialized, extra_secrets=extra_secrets)
    return json.loads(scrubbed_json)


def export_diagnostics_file(
    dest_path: Path | str,
    paths: ServerPaths,
    **kwargs: Any,
) -> Path:
    """Write redacted diagnostic report JSON to dest_path."""
    payload = collect_redacted_diagnostics(paths, **kwargs)
    out = Path(dest_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return out
