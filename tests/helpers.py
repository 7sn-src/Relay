"""Shared fakes and helpers for the test-suite (no network, no real Discord)."""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

# Make the project modules importable no matter how the tests are launched.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import discord  # noqa: E402

from config import Config  # noqa: E402

BOT_TOKEN = "test-bot-token-abcdefghijklmnop"
WEBHOOK_ID = 123456789012345678
WEBHOOK_TOKEN = "test-webhook-token-" + "a" * 64  # Discord webhook tokens are 60+ characters
WEBHOOK_URL = f"https://discord.com/api/webhooks/{WEBHOOK_ID}/{WEBHOOK_TOKEN}"

REQUIRED_ROLE_ID = 1439566202581028966


def make_config(tmp_dir: Any, **env_overrides: str) -> Config:
    """Build a valid Config pointing at a temporary SQLite database."""
    env = {
        "DISCORD_TOKEN": BOT_TOKEN,
        "WEBHOOK_URL": WEBHOOK_URL,
        "DATABASE_PATH": str(Path(tmp_dir) / "relay.db"),
    }
    env.update(env_overrides)
    return Config.from_env(env)


class FakeAsset:
    def __init__(self, url: str) -> None:
        self.url = url


@dataclass(eq=False)
class FakeRole:
    id: int
    name: str = "Required Role"


@dataclass(eq=False)
class FakeMember:
    id: int
    display_name: str
    name: Optional[str] = None
    bot: bool = False
    roles: list[FakeRole] = field(default_factory=list)
    avatar_url: Optional[str] = None

    def __post_init__(self) -> None:
        if self.name is None:
            self.name = self.display_name
        if self.avatar_url is None:
            self.avatar_url = f"https://cdn.discordapp.com/avatars/{self.id}/avatar.png"
        self.display_avatar = FakeAsset(self.avatar_url)


class FakeChannel:
    def __init__(self, id: int, name: str) -> None:
        self.id = id
        self.name = name


class FakeGuild:
    def __init__(self, id: int, roles: tuple[FakeRole, ...] = ()) -> None:
        self.id = id
        self._roles = {role.id: role for role in roles}

    def get_role(self, role_id: int) -> Optional[FakeRole]:
        return self._roles.get(role_id)


class FakeAttachment:
    def __init__(
        self,
        filename: str,
        data: bytes = b"",
        *,
        url: Optional[str] = None,
        size: Optional[int] = None,
        read_error: Optional[Exception] = None,
    ) -> None:
        self.filename = filename
        self._data = data
        self.size = len(data) if size is None else size
        self.url = url or f"https://cdn.discordapp.com/attachments/1/2/{filename}"
        self._read_error = read_error
        self.read_calls = 0

    async def read(self) -> bytes:
        self.read_calls += 1
        if self._read_error is not None:
            raise self._read_error
        return self._data


class FakeMessage:
    _next_id = 10_000

    def __init__(
        self,
        *,
        author: FakeMember,
        guild: Optional[FakeGuild],
        channel: FakeChannel,
        content: str = "",
        attachments: tuple[Any, ...] = (),
        webhook_id: Optional[int] = None,
        message_type: Any = discord.MessageType.default,
        id: Optional[int] = None,
    ) -> None:
        if id is None:
            FakeMessage._next_id += 1
            id = FakeMessage._next_id
        self.id = id
        self.author = author
        self.guild = guild
        self.channel = channel
        self.content = content
        self.attachments = list(attachments)
        self.webhook_id = webhook_id
        self.type = message_type
        self.deleted = False
        self.delete_calls = 0
        self.delete_error: Optional[Exception] = None

    async def delete(self) -> None:
        self.delete_calls += 1
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted = True


class FakeWebhookMessage:
    _next_id = 50_000

    def __init__(self, payload: dict[str, Any]) -> None:
        FakeWebhookMessage._next_id += 1
        self.id = FakeWebhookMessage._next_id
        self.payload = payload
        self.deleted = False
        self.delete_calls = 0
        self.delete_error: Optional[Exception] = None

    async def delete(self) -> None:
        self.delete_calls += 1
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted = True


class FakeFetchedWebhook:
    def __init__(self, id: int = WEBHOOK_ID, channel_id: int = 555) -> None:
        self.id = id
        self.channel_id = channel_id


class FakeWebhook:
    """Stand-in for ``discord.Webhook`` that records calls instead of using HTTP."""

    def __init__(
        self,
        *,
        send_error: Optional[Exception] = None,
        fetch_error: Optional[Exception] = None,
        fetch_result: Optional[Any] = None,
    ) -> None:
        self.send_error = send_error
        self.fetch_error = fetch_error
        self.fetch_result = fetch_result if fetch_result is not None else FakeFetchedWebhook()
        self.sent: list[dict[str, Any]] = []
        self.sent_messages: list[FakeWebhookMessage] = []
        self.fetch_calls = 0

    async def send(self, **kwargs: Any) -> Any:
        if self.send_error is not None:
            self.send_error_raised = True
            raise self.send_error
        self.sent.append(kwargs)
        message = FakeWebhookMessage(kwargs)
        self.sent_messages.append(message)
        return message

    async def fetch(self) -> Any:
        self.fetch_calls += 1
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.fetch_result


class FakeResponse:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self._done = False

    def is_done(self) -> bool:
        return self._done

    async def send_message(self, content: Optional[str] = None, *, ephemeral: bool = False, **_: Any) -> None:
        self.messages.append({"content": content, "ephemeral": ephemeral})
        self._done = True


class FakeFollowup:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send(self, content: Optional[str] = None, *, ephemeral: bool = False, **_: Any) -> None:
        self.messages.append({"content": content, "ephemeral": ephemeral})


@dataclass(eq=False)
class FakeInteraction:
    user: FakeMember
    guild: Optional[FakeGuild]

    def __post_init__(self) -> None:
        self.response = FakeResponse()
        self.followup = FakeFollowup()


class FakeBot:
    """Minimal bot surface used by ``RelayCog``."""

    def __init__(self, config: Config, db: Any, relay: Any) -> None:
        self.config = config
        self.db = db
        self.relay = relay


class _FakeHTTPResponse:
    def __init__(self, status: int, reason: str, headers: Optional[dict[str, str]] = None) -> None:
        self.status = status
        self.reason = reason
        self.headers = headers or {}


def http_exception(
    cls: type[discord.HTTPException] = discord.HTTPException,
    status: int = 400,
    message: str = "Bad Request",
) -> discord.HTTPException:
    return cls(_FakeHTTPResponse(status, message), message)


def not_found(message: str = "Unknown Message") -> discord.HTTPException:
    return http_exception(discord.NotFound, 404, message)


def forbidden(message: str = "Missing Permissions") -> discord.HTTPException:
    return http_exception(discord.Forbidden, 403, message)
