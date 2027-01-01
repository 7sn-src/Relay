"""Message interception and webhook replacement.

A candidate message goes through the same steps every time: eligibility
checks, an activation lookup for ``(author_id, guild_id)``, capturing the
message data, downloading whatever attachments fit the upload budget, posting
the webhook copy, and only then deleting the original. If the webhook post
fails the original is left alone; if deleting the original fails, the webhook
copy is removed again so nothing is lost or duplicated.
"""
from __future__ import annotations

import asyncio
import io
import logging
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional, Protocol, Sequence

import aiohttp
import discord

from config import (
    MAX_MESSAGE_CONTENT_LENGTH,
    MAX_USERNAME_LENGTH,
    MAX_WEBHOOK_FILES,
    redact_secrets,
)
from database import Database, DatabaseError

logger = logging.getLogger(__name__)

# Discord rejects webhook usernames containing these words (case-insensitive).
_DISALLOWED_WEBHOOK_NAME_PARTS = ("clyde", "discord")


class RelayOutcome(str, Enum):
    """Result of processing one message (useful for logs and tests)."""

    RELAYED = "relayed"
    NOT_ACTIVE = "not_active"
    IGNORED = "ignored"
    RELAY_DISABLED = "relay_disabled"
    DATABASE_ERROR = "database_error"
    UNSUPPORTED_CONTENT = "unsupported_content"
    WEBHOOK_FAILED = "webhook_failed"
    DELETE_FAILED = "delete_failed"


class WebhookLike(Protocol):
    """The slice of ``discord.Webhook`` that the relay relies on."""

    async def send(self, *args: Any, **kwargs: Any) -> Any: ...

    async def fetch(self, *args: Any, **kwargs: Any) -> Any: ...


def _strip_disallowed_words(name: str) -> str:
    lowered = name.lower()
    for word in _DISALLOWED_WEBHOOK_NAME_PARTS:
        while word in lowered:
            index = lowered.index(word)
            name = name[:index] + name[index + len(word):]
            lowered = name.lower()
    return name


def _clean_name(name: Optional[str]) -> str:
    # Collapse tabs/newlines/multiple spaces so the name stays a single line.
    return " ".join((name or "").split())


def sanitize_webhook_username(display_name: Optional[str], fallback: Optional[str] = None) -> str:
    """Turn a Discord display name into a valid webhook username (1-80 chars)."""
    name = _strip_disallowed_words(_clean_name(display_name)).strip()
    if not name:
        name = _strip_disallowed_words(_clean_name(fallback)).strip()
    if not name:
        name = "User"
    return name[:MAX_USERNAME_LENGTH].strip() or "User"


def is_eligible_message(message: Any) -> bool:
    """Return True only for human-authored guild messages worth considering."""
    if message.guild is None:
        return False  # DMs are not supported
    if getattr(message, "webhook_id", None) is not None:
        return False  # webhook messages (including our own replacements)
    author = message.author
    if author is None or getattr(author, "bot", False):
        return False  # bot messages: prevents relay loops
    if getattr(message, "type", None) not in (discord.MessageType.default, discord.MessageType.reply):
        return False  # system messages (joins, boosts, pins, ...) are left alone
    return True


@dataclass(slots=True)
class RelayPayload:
    """Everything captured from the original message before it is deleted."""

    message_id: int
    guild_id: int
    channel_id: int
    channel_name: str
    author_id: int
    username: str
    avatar_url: str
    content: str
    attachments: list[Any] = field(default_factory=list)


def capture_payload(message: Any) -> RelayPayload:
    """Snapshot the original message. Must be called before any deletion."""
    author = message.author
    channel = message.channel
    channel_name = getattr(channel, "name", None) or str(getattr(channel, "id", "unknown"))
    display_name = getattr(author, "display_name", None) or getattr(author, "name", None)
    avatar = getattr(author, "display_avatar", None)
    avatar_url = str(getattr(avatar, "url", "") or "")
    return RelayPayload(
        message_id=message.id,
        guild_id=message.guild.id,
        channel_id=channel.id,
        channel_name=channel_name,
        author_id=author.id,
        username=sanitize_webhook_username(display_name, getattr(author, "name", None)),
        avatar_url=avatar_url,
        content=message.content or "",
        attachments=list(message.attachments or ()),
    )


@dataclass(slots=True)
class PreparedDelivery:
    """Webhook-ready content and files for one relayed message."""

    content: str
    files: list[discord.File]
    notes: list[str]  # human-readable notes about attachments that were not re-uploaded


def build_content(original: str, notes: Sequence[str]) -> str:
    """Combine the original content with fallback notes, staying <= 2000 chars."""
    content = (original or "")[:MAX_MESSAGE_CONTENT_LENGTH]
    if not notes:
        return content

    suffix = "\n".join(notes)
    if len(suffix) > MAX_MESSAGE_CONTENT_LENGTH:
        suffix = suffix[: MAX_MESSAGE_CONTENT_LENGTH - 1] + "…"

    if not content:
        return suffix

    separator = "\n\n"
    room = MAX_MESSAGE_CONTENT_LENGTH - len(separator) - len(suffix)
    if room <= 1:
        return suffix[:MAX_MESSAGE_CONTENT_LENGTH]
    if len(content) > room:
        content = content[: room - 1].rstrip() + "…"
    return f"{content}{separator}{suffix}"


async def prepare_delivery(payload: RelayPayload, *, max_attachment_bytes: int) -> PreparedDelivery:
    """Download attachments that fit the budget; link the ones that do not."""
    files: list[discord.File] = []
    notes: list[str] = []
    remaining = max_attachment_bytes

    for attachment in payload.attachments:
        filename = getattr(attachment, "filename", None) or "attachment"
        url = str(getattr(attachment, "url", "") or "")
        try:
            size = int(getattr(attachment, "size", 0) or 0)
        except (TypeError, ValueError):
            size = 0

        reason: Optional[str] = None
        data: Optional[bytes] = None

        if len(files) >= MAX_WEBHOOK_FILES:
            reason = "Discord's 10-file limit reached"
        elif size > remaining:
            reason = "exceeds the webhook upload size limit"
        else:
            try:
                data = await attachment.read()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # download failures must never crash the relay
                logger.warning(
                    "Could not download attachment %r of message %s (%s).",
                    filename,
                    payload.message_id,
                    type(exc).__name__,
                )
                reason = "download failed"
            else:
                if len(data) > remaining:
                    reason = "exceeds the webhook upload size limit"
                    data = None

        if reason is None and data is not None:
            remaining -= len(data)
            files.append(discord.File(io.BytesIO(data), filename=filename))
        else:
            label = f"[Attachment not re-uploaded ({reason}): {filename}]"
            notes.append(f"{label}({url})" if url else label)

    return PreparedDelivery(content=build_content(payload.content, notes), files=files, notes=notes)


class MessageRelay:
    """Checks activation and replaces messages through a single webhook."""

    def __init__(
        self,
        *,
        db: Database,
        webhook: WebhookLike,
        max_attachment_bytes: int,
        secrets: Sequence[str] = (),
        max_seen_ids: int = 4096,
    ) -> None:
        self.db = db
        self.webhook = webhook
        self.max_attachment_bytes = max_attachment_bytes
        self._secrets = tuple(secret for secret in secrets if secret)
        self.enabled = True
        self._tasks: set[asyncio.Task[Any]] = set()
        self._channel_locks: dict[int, asyncio.Lock] = {}
        self._seen_message_ids: OrderedDict[int, None] = OrderedDict()
        self._max_seen_ids = max(1, max_seen_ids)

    # Helpers

    def _redact(self, text: Any) -> str:
        return redact_secrets(str(text), self._secrets)

    def _remember(self, message_id: int) -> None:
        self._seen_message_ids[message_id] = None
        while len(self._seen_message_ids) > self._max_seen_ids:
            self._seen_message_ids.popitem(last=False)

    # Startup and shutdown

    async def validate_webhook(self) -> bool:
        """Validate the configured webhook on startup.

        * Valid (or temporarily unreachable) -> relay stays enabled.
        * Clearly invalid (unknown webhook / bad token: 401/403/404) -> relay
          is disabled so messages are never deleted for a dead webhook.
        """
        try:
            fetched = await self.webhook.fetch()
        except discord.NotFound:
            self.enabled = False
            logger.error(
                "The configured webhook is invalid: Discord reports it as unknown. "
                "Relay disabled; messages will be left untouched until WEBHOOK_URL is fixed and the bot restarted."
            )
            return False
        except discord.Forbidden:
            self.enabled = False
            logger.error(
                "The configured webhook was rejected by Discord (invalid token or missing access). "
                "Relay disabled; messages will be left untouched until WEBHOOK_URL is fixed and the bot restarted."
            )
            return False
        except discord.HTTPException as exc:
            if exc.status in (401, 403, 404):
                self.enabled = False
                logger.error(
                    "The configured webhook was rejected by Discord (HTTP %s). "
                    "Relay disabled; messages will be left untouched until WEBHOOK_URL is fixed and the bot restarted.",
                    exc.status,
                )
                return False
            logger.warning(
                "Could not validate the webhook right now (HTTP %s, %s). "
                "Relay stays enabled and will retry delivery for each message.",
                exc.status,
                type(exc).__name__,
            )
            return True
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            logger.warning(
                "Could not reach Discord to validate the webhook right now (%s). "
                "Relay stays enabled and will retry delivery for each message.",
                type(exc).__name__,
            )
            return True
        except Exception as exc:
            logger.warning(
                "Unexpected error while validating the webhook (%s). "
                "Relay stays enabled and will retry delivery for each message.",
                type(exc).__name__,
            )
            return True
        else:
            self.enabled = True
            logger.info(
                "Webhook validated (webhook id %s, channel id %s).",
                getattr(fetched, "id", "unknown"),
                getattr(fetched, "channel_id", "unknown"),
            )
            return True

    def schedule(self, message: Any) -> Optional[asyncio.Task[Any]]:
        """Entry point for the ``on_message`` event: process without blocking it."""
        if not is_eligible_message(message):
            return None
        task = asyncio.create_task(self._process(message))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _process(self, message: Any) -> None:
        channel_id = getattr(message.channel, "id", 0)
        # Per-channel lock keeps messages of one channel in their original order.
        lock = self._channel_locks.setdefault(channel_id, asyncio.Lock())
        try:
            async with lock:
                await self.handle_message(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected error while processing message %s", getattr(message, "id", "?"))

    async def shutdown(self) -> None:
        """Cancel in-flight relays (called when the bot shuts down)."""
        tasks = [task for task in self._tasks if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    # Message handling

    async def handle_message(self, message: Any) -> RelayOutcome:
        """Intercept and replace one message if its author is activated."""
        if not is_eligible_message(message):
            return RelayOutcome.IGNORED
        if not self.enabled:
            return RelayOutcome.RELAY_DISABLED

        message_id = message.id
        if message_id in self._seen_message_ids:
            return RelayOutcome.IGNORED  # duplicate event for a message we already handled
        self._remember(message_id)

        try:
            active = await self.db.is_active(message.author.id, message.guild.id)
        except DatabaseError as exc:
            logger.error(
                "Database error while checking activation for message %s: %s",
                message_id,
                self._redact(exc),
            )
            return RelayOutcome.DATABASE_ERROR
        if not active:
            return RelayOutcome.NOT_ACTIVE

        # Capture everything before anything is deleted.
        payload = capture_payload(message)

        try:
            delivery = await prepare_delivery(payload, max_attachment_bytes=self.max_attachment_bytes)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "Could not prepare message %s for relay (%s: %s); original message kept.",
                message_id,
                type(exc).__name__,
                self._redact(exc),
            )
            return RelayOutcome.WEBHOOK_FAILED

        if not delivery.content.strip() and not delivery.files:
            # Nothing representable (for example a sticker-only message): keep the original.
            return RelayOutcome.UNSUPPORTED_CONTENT

        # Post the replacement first. If this fails the original stays where it is.
        webhook_kwargs: dict[str, Any] = {
            "username": payload.username,
            "files": delivery.files,
            "allowed_mentions": discord.AllowedMentions.none(),
            "wait": True,
        }
        if payload.avatar_url:
            webhook_kwargs["avatar_url"] = payload.avatar_url
        if delivery.content:
            webhook_kwargs["content"] = delivery.content

        try:
            webhook_message = await self.webhook.send(**webhook_kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Nothing has been deleted, so the original simply remains.
            logger.error(
                "Webhook delivery failed for message %s in #%s (%s: %s). Original message kept; nothing was deleted.",
                payload.message_id,
                payload.channel_name,
                type(exc).__name__,
                self._redact(exc),
            )
            return RelayOutcome.WEBHOOK_FAILED

        # The replacement is up, so the original can go.
        try:
            await message.delete()
        except discord.NotFound:
            # Already deleted (for example by its author): the replacement is in place.
            logger.info(
                "Relayed message %s from %s in #%s (original was already deleted).",
                payload.message_id,
                payload.username,
                payload.channel_name,
            )
            return RelayOutcome.RELAYED
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._rollback(webhook_message, payload, exc)
            return RelayOutcome.DELETE_FAILED

        logger.info(
            "Relayed message %s from %s in #%s.",
            payload.message_id,
            payload.username,
            payload.channel_name,
        )
        return RelayOutcome.RELAYED

    async def _rollback(self, webhook_message: Any, payload: RelayPayload, original_error: Exception) -> None:
        """Remove the webhook replacement when the original could not be deleted."""
        logger.error(
            "Could not delete original message %s in #%s (%s: %s). Rolling back the webhook replacement "
            "so the message is neither duplicated nor lost.",
            payload.message_id,
            payload.channel_name,
            type(original_error).__name__,
            self._redact(original_error),
        )
        if webhook_message is None:
            return
        try:
            await webhook_message.delete()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "Rollback failed for message %s (%s: %s). Both the original and the webhook copy may remain.",
                payload.message_id,
                type(exc).__name__,
                self._redact(exc),
            )
