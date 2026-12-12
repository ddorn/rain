"""Paths, environment and secret handling for rain."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path

ROOT = Path(os.environ.get("RAIN_ROOT", "/opt/rain"))
DATA = Path(os.environ.get("RAIN_DATA", ROOT / "data"))
DB_PATH = DATA / "rain.db"
CONTENT_DIR = DATA / "content"
LOG_DIR = DATA / "logs"
WORK_DIR = DATA / "work"
SECRETS_PATH = Path(os.environ.get("RAIN_SECRETS", ROOT / "secrets.env"))
# Personal, non-secret values kept out of the repository: see private.env.example and
# profile.example.md.
PRIVATE_PATH = Path(os.environ.get("RAIN_PRIVATE", ROOT / "private.env"))
PROFILE_PATH = Path(os.environ.get("RAIN_PROFILE", ROOT / "profile.md"))

# Where links and feed posts come from. Loopback by default: Readeck's port is not
# published beyond the host.
READECK_URL = os.environ.get("RAIN_READECK_URL", "http://127.0.0.1:8070").rstrip("/")
# The one vault file rain reads, for #rain and #vcard blocks. Unset = no log.
# Where the reader opens a bookmark: letter links point here when it is set.
READECK_LINK_URL = os.environ.get("RAIN_READECK_LINK_URL", "").rstrip("/")
DAILY_LOG = Path(os.environ["RAIN_DAILY_LOG"]) if os.environ.get("RAIN_DAILY_LOG") else None

CLAUDE_BIN = os.environ.get("RAIN_CLAUDE_BIN", "claude")
# Only present with an interactive login. With a `claude setup-token` token in
# CLAUDE_CODE_OAUTH_TOKEN there is no such file, and nothing reads or refreshes one.
CLAUDE_CREDENTIALS = Path(os.environ.get(
    "RAIN_CLAUDE_CREDENTIALS",
    Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / ".credentials.json"))
# The day the setup-token token stops working (YYYY-MM-DD), so the letter can warn.
CLAUDE_TOKEN_EXPIRES = os.environ.get("RAIN_CLAUDE_TOKEN_EXPIRES", "")
# Pinged after a daily run: plain on success, with /fail otherwise. Unset = no ping.
# Reading plan usage, to stop a run near the plan's limit. Off unless asked for: a token
# from `claude setup-token` is refused by the usage endpoint, and a warning that can
# never clear only teaches the reader to skip the status block.
USAGE_CAPS = os.environ.get("RAIN_USAGE_CAPS", "") == "1"
HEALTHCHECK_URL = os.environ.get("RAIN_HEALTHCHECK_URL", "").rstrip("/")

PBKDF2_ITERATIONS = 240_000


def ensure_dirs() -> None:
    for d in (DATA, CONTENT_DIR, LOG_DIR, WORK_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _read_env(path: Path) -> dict[str, str]:
    """Parse a KEY=value file. Missing file yields an empty dict."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip("'\"")
    return out


def read_secrets() -> dict[str, str]:
    return _read_env(SECRETS_PATH)


def secret(name: str) -> str | None:
    """A secret from the environment (how systemd hands them over), else secrets.env."""
    return os.environ.get(name) or read_secrets().get(name) or None


_private = _read_env(PRIVATE_PATH)
# Public URL of the site, used in letters and in the User-Agent rain fetches with.
SITE = (os.environ.get("RAIN_SITE") or _private.get("RAIN_SITE")
        or "http://localhost:8000").rstrip("/")


def read_profile(fallback: str) -> str:
    """The reader's profile from profile.md, or the example when there is none."""
    if PROFILE_PATH.exists():
        text = PROFILE_PATH.read_text(encoding="utf-8").strip()
        if text:
            return text + "\n"
    return fallback


def write_secrets(values: dict[str, str]) -> None:
    """Write secrets with owner-only permissions, merging over what is there."""
    current = read_secrets()
    current.update(values)
    SECRETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    body = "# rain secrets - keep this file readable only by root\n" + "".join(
        f"{k}={v}\n" for k, v in sorted(current.items())
    )
    # Create with restrictive permissions from the start, never world-readable.
    fd = os.open(SECRETS_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(SECRETS_PATH, 0o600)


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ITERATIONS
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), digest)


def session_secret() -> str:
    """Signing key for session cookies, generated on first use."""
    s = read_secrets()
    key = s.get("RAIN_SECRET_KEY")
    if not key:
        key = secrets.token_urlsafe(48)
        write_secrets({"RAIN_SECRET_KEY": key})
    return key


def password_hash() -> str | None:
    return read_secrets().get("RAIN_PASSWORD_HASH") or None
