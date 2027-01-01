"""Environment loading, validation and log setup.

Secrets come from environment variables or a local ``.env`` file. The bot token
and webhook URL are stripped from every log line and error message.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Optional

from dotenv import dotenv_values

PROJECT_DIR = Path(__file__).resolve().parent

# Default role allowed to use /activate. Override with REQUIRED_ROLE_ID.
DEFAULT_REQUIRED_ROLE_ID = 1439566202581028966
DEFAULT_DATABASE_PATH = "data/relay.db"
DEFAULT_MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024  # 8 MiB: Discord's base upload limit

# Discord limits that shape what a webhook replacement can look like.
MAX_MESSAGE_CONTENT_LENGTH = 2000
MAX_WEBHOOK_FILES = 10
MAX_USERNAME_LENGTH = 80

_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

# discord.com / discordapp.com webhook URLs, with an optional canary/ptb
# subdomain and API version. The id/token lengths match discord.py's parser
# (17-20 digit id, 60+ character token) so anything accepted here can't make
# ``discord.Webhook.from_url`` fail later at startup.
_WEBHOOK_URL_RE = re.compile(
    r"^https://(?P<host>(?:canary\.|ptb\.)?discord(?:app)?\.com)"
    r"/api/(?:v\d+/)?webhooks/(?P<id>\d{17,20})/(?P<token>[A-Za-z0-9._\-]{60,})$"
)

# Matches the token part of any webhook URL that might sneak into a log line.
_WEBHOOK_TOKEN_IN_TEXT_RE = re.compile(r"(api/webhooks/\d+/)[A-Za-z0-9._\-]+")


class ConfigError(ValueError):
    """Raised when configuration is missing or invalid. Never contains secrets."""


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Return ``text`` with known secrets and any webhook token redacted."""
    if not text:
        return text
    redacted = str(text)
    for secret in secrets:
        if secret and len(secret) >= 6 and secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    return _WEBHOOK_TOKEN_IN_TEXT_RE.sub(r"\1[REDACTED]", redacted)


def _parse_positive_int(env: Mapping[str, str], name: str, default: Optional[int]) -> Optional[int]:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a positive integer.") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be a positive integer.")
    return value


@dataclass(frozen=True)
class Config:
    """Validated runtime configuration."""

    token: str
    webhook_url: str
    webhook_id: int
    webhook_token: str
    required_role_id: int = DEFAULT_REQUIRED_ROLE_ID
    database_path: Path = PROJECT_DIR / DEFAULT_DATABASE_PATH
    max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES
    log_level: str = "INFO"
    guild_id: Optional[int] = None

    @property
    def secrets(self) -> tuple[str, ...]:
        """Values that must never appear in logs or Discord messages."""
        return (self.token, self.webhook_url, self.webhook_token)

    def redact(self, text: str) -> str:
        return redact_secrets(text, self.secrets)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Config":
        """Build a validated config from a mapping (defaults to ``os.environ``).

        Raises:
            ConfigError: if anything required is missing or malformed. Error
                messages never include the offending secret values.
        """
        source: Mapping[str, str] = os.environ if env is None else env

        token = (source.get("DISCORD_TOKEN") or "").strip()
        if not token or token.upper() in {"YOUR_BOT_TOKEN", "YOUR_DISCORD_TOKEN"}:
            raise ConfigError(
                "DISCORD_TOKEN is not set. Put your bot token in .env (see .env.example)."
            )

        raw_webhook = (source.get("WEBHOOK_URL") or "").strip()
        if not raw_webhook or raw_webhook.upper() == "YOUR_WEBHOOK_URL":
            raise ConfigError(
                "WEBHOOK_URL is not set. Put your Discord webhook URL in .env (see .env.example)."
            )
        match = _WEBHOOK_URL_RE.match(raw_webhook)
        if match is None:
            raise ConfigError(
                "WEBHOOK_URL is not a valid Discord webhook URL. Expected a URL like "
                "https://discord.com/api/webhooks/<id>/<token>."
            )
        webhook_id = int(match.group("id"))
        webhook_token = match.group("token")
        # Normalize host/API version so discord.py always receives a canonical URL.
        webhook_url = f"https://discord.com/api/webhooks/{webhook_id}/{webhook_token}"

        required_role_id = _parse_positive_int(source, "REQUIRED_ROLE_ID", DEFAULT_REQUIRED_ROLE_ID)
        assert required_role_id is not None

        raw_db = (source.get("DATABASE_PATH") or "").strip() or DEFAULT_DATABASE_PATH
        database_path = Path(raw_db).expanduser()
        if not database_path.is_absolute():
            database_path = PROJECT_DIR / database_path

        max_attachment_bytes = _parse_positive_int(
            source, "MAX_ATTACHMENT_BYTES", DEFAULT_MAX_ATTACHMENT_BYTES
        )
        assert max_attachment_bytes is not None

        log_level = ((source.get("LOG_LEVEL") or "").strip() or "INFO").upper()
        if log_level not in _VALID_LOG_LEVELS:
            raise ConfigError(
                f"LOG_LEVEL must be one of {', '.join(_VALID_LOG_LEVELS)}."
            )

        guild_id = _parse_positive_int(source, "GUILD_ID", None)

        return cls(
            token=token,
            webhook_url=webhook_url,
            webhook_id=webhook_id,
            webhook_token=webhook_token,
            required_role_id=required_role_id,
            database_path=database_path,
            max_attachment_bytes=max_attachment_bytes,
            log_level=log_level,
            guild_id=guild_id,
        )


def load_env_file(path: Path) -> dict[str, str]:
    """Read a ``.env`` file into a dict without leaking secrets to errors."""
    if not path.is_file():
        return {}
    values = dotenv_values(path)
    return {key: value for key, value in values.items() if value is not None}


class RedactingFormatter(logging.Formatter):
    """Formatter that strips known secrets from the final formatted record.

    Redacting the *formatted* output (including exception tracebacks) means a
    webhook token embedded in a third-party exception cannot leak into logs.
    """

    def __init__(self, fmt: Optional[str] = None, datefmt: Optional[str] = None, *, secrets: Iterable[str] = ()):
        super().__init__(fmt, datefmt)
        self._secrets = tuple(secret for secret in secrets if secret)

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        return redact_secrets(text, self._secrets)


def configure_logging(level: str = "INFO", secrets: Iterable[str] = ()) -> None:
    """Configure root logging with secret redaction."""
    formatter = RedactingFormatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        "%Y-%m-%d %H:%M:%S",
        secrets=tuple(secrets),
    )
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)

    # discord.py is chatty at INFO; keep it quiet unless the user asked for DEBUG.
    if level != "DEBUG":
        logging.getLogger("discord").setLevel(logging.WARNING)
