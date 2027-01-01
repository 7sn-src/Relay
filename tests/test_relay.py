"""Tests for message interception, webhook replacement and failure handling."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import discord  # noqa: E402

from database import Database  # noqa: E402
from relay import (  # noqa: E402
    MessageRelay,
    RelayOutcome,
    build_content,
    prepare_delivery,
    capture_payload,
    sanitize_webhook_username,
)
from tests.helpers import (  # noqa: E402
    REQUIRED_ROLE_ID,
    WEBHOOK_TOKEN,
    WEBHOOK_URL,
    FakeAttachment,
    FakeChannel,
    FakeGuild,
    FakeMember,
    FakeMessage,
    FakeRole,
    FakeWebhook,
    forbidden,
    http_exception,
    make_config,
    not_found,
)

GUILD_ID = 900000000000000001
CHANNEL_ID = 700000000000000001


class RelayTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = make_config(self._tmp.name)
        self.db = Database(self.config.database_path)
        await self.db.connect()
        self.addCleanup(self._close_db, self.db)

        self.guild = FakeGuild(GUILD_ID, roles=(FakeRole(REQUIRED_ROLE_ID),))
        self.channel = FakeChannel(CHANNEL_ID, "general")
        self.webhook = FakeWebhook()
        self.relay = self.make_relay()
        self.alice = FakeMember(1001, "Alice", name="alice")
        self.bob = FakeMember(1002, "Bob Display", name="bob")

    async def _close_db(self, db: Database) -> None:
        await db.close()

    def make_relay(self, webhook: FakeWebhook | None = None, max_bytes: int = 1024) -> MessageRelay:
        return MessageRelay(
            db=self.db,
            webhook=webhook or self.webhook,
            max_attachment_bytes=max_bytes,
            secrets=self.config.secrets,
        )

    def make_message(self, member: FakeMember, **kwargs) -> FakeMessage:
        kwargs.setdefault("guild", self.guild)
        kwargs.setdefault("channel", self.channel)
        return FakeMessage(author=member, **kwargs)


class ActivationCheckTests(RelayTestBase):
    async def test_non_activated_member_is_completely_untouched(self) -> None:
        message = self.make_message(self.alice, content="hello", attachments=(FakeAttachment("a.txt", b"data"),))
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.NOT_ACTIVE)
        self.assertEqual(self.webhook.sent, [])
        self.assertFalse(message.deleted)
        self.assertEqual(message.delete_calls, 0)
        self.assertEqual(message.attachments[0].read_calls, 0)

    async def test_activation_in_another_guild_does_not_leak(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID + 1)
        message = self.make_message(self.alice, content="hello")
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.NOT_ACTIVE)
        self.assertFalse(message.deleted)
        self.assertEqual(self.webhook.sent, [])

    async def test_bot_messages_are_never_intercepted(self) -> None:
        bot_member = FakeMember(2001, "Some Bot", bot=True)
        await self.db.activate(bot_member.id, GUILD_ID)
        message = self.make_message(bot_member, content="beep boop")
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.IGNORED)
        self.assertEqual(self.webhook.sent, [])
        self.assertFalse(message.deleted)

    async def test_webhook_messages_are_never_intercepted(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="relayed copy", webhook_id=123456)
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.IGNORED)
        self.assertEqual(self.webhook.sent, [])
        self.assertFalse(message.deleted)

    async def test_direct_messages_are_ignored(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="dm", guild=None)
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.IGNORED)
        self.assertEqual(self.webhook.sent, [])
        self.assertFalse(message.deleted)

    async def test_system_messages_are_ignored(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        for message_type in (discord.MessageType.pins_add, discord.MessageType.new_member, discord.MessageType.channel_name_change):
            with self.subTest(message_type=message_type):
                message = self.make_message(self.alice, content="system", message_type=message_type)
                outcome = await self.relay.handle_message(message)
                self.assertEqual(outcome, RelayOutcome.IGNORED)
                self.assertFalse(message.deleted)
        self.assertEqual(self.webhook.sent, [])

    async def test_duplicate_event_for_same_message_is_processed_once(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="only once")
        first = await self.relay.handle_message(message)
        second = await self.relay.handle_message(message)
        self.assertEqual(first, RelayOutcome.RELAYED)
        self.assertEqual(second, RelayOutcome.IGNORED)
        self.assertEqual(len(self.webhook.sent), 1)
        self.assertEqual(message.delete_calls, 1)

    async def test_database_error_during_lookup_keeps_message(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        await self.db.close()
        message = self.make_message(self.alice, content="db down")
        with self.assertLogs("relay", level="ERROR"):
            outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.DATABASE_ERROR)
        self.assertFalse(message.deleted)
        self.assertEqual(self.webhook.sent, [])


class InterceptionTests(RelayTestBase):
    async def test_activated_member_message_is_replaced_by_webhook_post(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="Hello **world** with *formatting*")

        with self.assertLogs("relay", level="INFO") as logs:
            outcome = await self.relay.handle_message(message)

        self.assertEqual(outcome, RelayOutcome.RELAYED)
        # Original was deleted once.
        self.assertTrue(message.deleted)
        self.assertEqual(message.delete_calls, 1)
        # Webhook replacement was posted once with the captured author identity and content.
        self.assertEqual(len(self.webhook.sent), 1)
        sent = self.webhook.sent[0]
        self.assertEqual(sent["username"], "Alice")
        self.assertEqual(sent["avatar_url"], self.alice.display_avatar.url)
        self.assertEqual(sent["content"], "Hello **world** with *formatting*")
        self.assertEqual(sent["files"], [])
        self.assertTrue(sent["wait"])
        # Mentions are never pinged from a webhook post.
        self.assertFalse(sent["allowed_mentions"].everyone)
        self.assertFalse(sent["allowed_mentions"].users)
        self.assertFalse(sent["allowed_mentions"].roles)
        self.assertIn("Alice", "\n".join(logs.output))
        self.assertIn("general", "\n".join(logs.output))

    async def test_guild_nickname_is_used_as_webhook_username(self) -> None:
        nicknamed = FakeMember(1003, "✨ Nickname ✨", name="plain_username")
        await self.db.activate(nicknamed.id, GUILD_ID)
        message = self.make_message(nicknamed, content="hi")
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.RELAYED)
        self.assertEqual(self.webhook.sent[0]["username"], "✨ Nickname ✨")

    async def test_avatar_and_channel_name_are_captured_before_deletion(self) -> None:
        payload = capture_payload(self.make_message(self.alice, content="captured"))
        self.assertEqual(payload.content, "captured")
        self.assertEqual(payload.username, "Alice")
        self.assertEqual(payload.avatar_url, self.alice.avatar_url)
        self.assertEqual(payload.channel_name, "general")
        self.assertEqual(payload.channel_id, CHANNEL_ID)
        self.assertEqual(payload.guild_id, GUILD_ID)
        self.assertEqual(payload.author_id, self.alice.id)

    async def test_display_name_containing_discord_is_sanitized(self) -> None:
        tricky = FakeMember(1004, "Discord Clyde Fan", name="x")
        await self.db.activate(tricky.id, GUILD_ID)
        message = self.make_message(tricky, content="hi")
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.RELAYED)
        username = self.webhook.sent[0]["username"]
        self.assertNotIn("discord", username.lower())
        self.assertNotIn("clyde", username.lower())
        self.assertEqual(username, "Fan")

    async def test_short_display_name_with_only_forbidden_words_falls_back(self) -> None:
        tricky = FakeMember(1005, "Discord", name="Clyde")
        await self.db.activate(tricky.id, GUILD_ID)
        message = self.make_message(tricky, content="hi")
        await self.relay.handle_message(message)
        self.assertEqual(self.webhook.sent[0]["username"], "User")

    async def test_multiple_activated_members_are_relayed_independently(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        await self.db.activate(self.bob.id, GUILD_ID)

        first = self.make_message(self.alice, content="from alice")
        second = self.make_message(self.bob, content="from bob")
        self.assertEqual(await self.relay.handle_message(first), RelayOutcome.RELAYED)
        self.assertEqual(await self.relay.handle_message(second), RelayOutcome.RELAYED)

        self.assertEqual(len(self.webhook.sent), 2)
        self.assertEqual([entry["username"] for entry in self.webhook.sent], ["Alice", "Bob Display"])
        self.assertEqual([entry["content"] for entry in self.webhook.sent], ["from alice", "from bob"])
        self.assertTrue(first.deleted and second.deleted)

    async def test_deactivation_stops_interception_immediately_for_that_member_only(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        await self.db.activate(self.bob.id, GUILD_ID)

        before = self.make_message(self.alice, content="before deactivate")
        self.assertEqual(await self.relay.handle_message(before), RelayOutcome.RELAYED)

        await self.db.deactivate(self.alice.id, GUILD_ID)

        after = self.make_message(self.alice, content="after deactivate")
        self.assertEqual(await self.relay.handle_message(after), RelayOutcome.NOT_ACTIVE)
        self.assertFalse(after.deleted)
        self.assertEqual(len(self.webhook.sent), 1)  # no new webhook post for Alice

        bob_message = self.make_message(self.bob, content="bob still active")
        self.assertEqual(await self.relay.handle_message(bob_message), RelayOutcome.RELAYED)
        self.assertEqual(len(self.webhook.sent), 2)
        self.assertEqual(self.webhook.sent[-1]["content"], "bob still active")

    async def test_reactivation_after_deactivation_works(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        await self.db.deactivate(self.alice.id, GUILD_ID)
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="back again")
        self.assertEqual(await self.relay.handle_message(message), RelayOutcome.RELAYED)
        self.assertEqual(len(self.webhook.sent), 1)


class WebhookFailureTests(RelayTestBase):
    async def test_webhook_delivery_failure_keeps_original_message(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        self.webhook.send_error = http_exception(discord.HTTPException, 500, "Internal Server Error")
        message = self.make_message(self.alice, content="must survive")

        with self.assertLogs("relay", level="ERROR"):
            outcome = await self.relay.handle_message(message)

        self.assertEqual(outcome, RelayOutcome.WEBHOOK_FAILED)
        self.assertFalse(message.deleted)
        self.assertEqual(message.delete_calls, 0)  # deletion is never even attempted
        self.assertEqual(self.webhook.sent, [])

    async def test_network_error_during_webhook_delivery_keeps_original_message(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        self.webhook.send_error = ConnectionError("connection reset")
        message = self.make_message(self.alice, content="network problem")
        with self.assertLogs("relay", level="ERROR"):
            outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.WEBHOOK_FAILED)
        self.assertFalse(message.deleted)

    async def test_webhook_failure_does_not_leak_url_or_token_into_logs(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        self.webhook.send_error = RuntimeError(f"POST {WEBHOOK_URL} failed with token {WEBHOOK_TOKEN}")
        message = self.make_message(self.alice, content="secret log check")
        with self.assertLogs("relay", level="ERROR") as logs:
            outcome = await self.relay.handle_message(message)
        output = "\n".join(logs.output)
        self.assertEqual(outcome, RelayOutcome.WEBHOOK_FAILED)
        self.assertNotIn(WEBHOOK_TOKEN, output)
        self.assertNotIn(WEBHOOK_URL, output)
        self.assertIn("[REDACTED]", output)

    async def test_failed_deletion_rolls_back_the_webhook_replacement(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="cannot delete me")
        message.delete_error = forbidden("Missing Permissions")

        with self.assertLogs("relay", level="ERROR"):
            outcome = await self.relay.handle_message(message)

        self.assertEqual(outcome, RelayOutcome.DELETE_FAILED)
        self.assertFalse(message.deleted)
        self.assertEqual(len(self.webhook.sent), 1)
        self.assertTrue(self.webhook.sent_messages[0].deleted)  # rollback removed the duplicate

    async def test_already_deleted_original_is_still_relayed(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="author deleted it")
        message.delete_error = not_found("Unknown Message")
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.RELAYED)
        self.assertFalse(self.webhook.sent_messages[0].deleted)

    async def test_rollback_failure_is_handled_without_raising(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="double failure")
        message.delete_error = RuntimeError("delete exploded")
        relay = self.make_relay(webhook=self.webhook)
        # Make the next webhook message's rollback fail too.
        original_send = self.webhook.send

        async def send_and_arm(**kwargs):
            msg = await original_send(**kwargs)
            msg.delete_error = RuntimeError("rollback exploded")
            return msg

        self.webhook.send = send_and_arm  # type: ignore[method-assign]
        with self.assertLogs("relay", level="ERROR") as logs:
            outcome = await relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.DELETE_FAILED)
        self.assertIn("Rollback failed", "\n".join(logs.output))

    async def test_webhook_message_that_is_none_does_not_crash_rollback(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)

        async def send_returning_none(**kwargs):
            self.webhook.sent.append(kwargs)
            return None

        self.webhook.send = send_returning_none  # type: ignore[method-assign]
        message = self.make_message(self.alice, content="no handle")
        message.delete_error = RuntimeError("nope")
        with self.assertLogs("relay", level="ERROR"):
            outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.DELETE_FAILED)


class AttachmentTests(RelayTestBase):
    async def test_attachments_are_reuploaded_with_same_filename_and_bytes(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        attachment = FakeAttachment("photo.png", b"\x89PNG-bytes")
        message = self.make_message(self.alice, content="See attached", attachments=(attachment,))

        outcome = await self.relay.handle_message(message)

        self.assertEqual(outcome, RelayOutcome.RELAYED)
        sent = self.webhook.sent[0]
        self.assertEqual(sent["content"], "See attached")
        self.assertEqual(len(sent["files"]), 1)
        file = sent["files"][0]
        self.assertIsInstance(file, discord.File)
        self.assertEqual(file.filename, "photo.png")
        self.assertEqual(file.fp.read(), b"\x89PNG-bytes")
        self.assertTrue(message.deleted)
        self.assertEqual(attachment.read_calls, 1)

    async def test_attachment_only_message_is_relayed_without_content(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="", attachments=(FakeAttachment("doc.txt", b"hello"),))
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.RELAYED)
        sent = self.webhook.sent[0]
        self.assertNotIn("content", sent)
        self.assertEqual(len(sent["files"]), 1)
        self.assertTrue(message.deleted)

    async def test_multiple_attachments_are_all_reuploaded(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        attachments = (
            FakeAttachment("one.txt", b"1"),
            FakeAttachment("two.txt", b"22"),
            FakeAttachment("three.txt", b"333"),
        )
        message = self.make_message(self.alice, content="three files", attachments=attachments)
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.RELAYED)
        files = self.webhook.sent[0]["files"]
        self.assertEqual([f.filename for f in files], ["one.txt", "two.txt", "three.txt"])
        self.assertEqual([f.fp.read() for f in files], [b"1", b"22", b"333"])

    async def test_oversized_attachment_is_not_uploaded_but_linked(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        big = FakeAttachment("movie.mp4", b"x" * 50, url="https://cdn.example/movie.mp4")
        relay = self.make_relay(max_bytes=10)
        message = self.make_message(self.alice, content="watch this", attachments=(big,))

        outcome = await relay.handle_message(message)

        self.assertEqual(outcome, RelayOutcome.RELAYED)
        sent = self.webhook.sent[0]
        self.assertEqual(sent["files"], [])
        self.assertEqual(big.read_calls, 0)  # rejected by size before downloading
        self.assertIn("watch this", sent["content"])
        self.assertIn("Attachment not re-uploaded", sent["content"])
        self.assertIn("movie.mp4", sent["content"])
        self.assertIn("https://cdn.example/movie.mp4", sent["content"])
        self.assertTrue(message.deleted)

    async def test_oversized_attachment_alone_becomes_the_message_content(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        big = FakeAttachment("huge.bin", b"x" * 50, url="https://cdn.example/huge.bin")
        relay = self.make_relay(max_bytes=10)
        message = self.make_message(self.alice, content="", attachments=(big,))
        outcome = await relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.RELAYED)
        content = self.webhook.sent[0]["content"]
        self.assertTrue(content.startswith("[Attachment not re-uploaded"))
        self.assertIn("https://cdn.example/huge.bin", content)

    async def test_upload_budget_is_shared_across_attachments(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        first = FakeAttachment("small.txt", b"123456", url="https://cdn.example/small.txt")
        second = FakeAttachment("medium.txt", b"123456", url="https://cdn.example/medium.txt")
        relay = self.make_relay(max_bytes=10)
        message = self.make_message(self.alice, content="", attachments=(first, second))

        outcome = await relay.handle_message(message)

        self.assertEqual(outcome, RelayOutcome.RELAYED)
        sent = self.webhook.sent[0]
        self.assertEqual([f.filename for f in sent["files"]], ["small.txt"])
        self.assertEqual(second.read_calls, 0)
        self.assertIn("medium.txt", sent["content"])
        self.assertIn("https://cdn.example/medium.txt", sent["content"])
        self.assertNotIn("small.txt", sent["content"])

    async def test_attachment_download_failure_falls_back_to_link(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        broken = FakeAttachment("broken.png", read_error=RuntimeError("CDN exploded"), url="https://cdn.example/broken.png")
        message = self.make_message(self.alice, content="try this", attachments=(broken,))

        with self.assertLogs("relay", level="WARNING"):
            outcome = await self.relay.handle_message(message)

        self.assertEqual(outcome, RelayOutcome.RELAYED)
        sent = self.webhook.sent[0]
        self.assertEqual(sent["files"], [])
        self.assertIn("broken.png", sent["content"])
        self.assertIn("download failed", sent["content"])
        self.assertIn("https://cdn.example/broken.png", sent["content"])
        self.assertTrue(message.deleted)

    async def test_only_ten_attachments_are_uploaded(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        relay = self.make_relay(max_bytes=10_000)
        attachments = tuple(FakeAttachment(f"f{i}.txt", b"x") for i in range(11))
        message = self.make_message(self.alice, content="many files", attachments=attachments)

        outcome = await relay.handle_message(message)

        self.assertEqual(outcome, RelayOutcome.RELAYED)
        sent = self.webhook.sent[0]
        self.assertEqual(len(sent["files"]), 10)
        self.assertEqual(attachments[10].read_calls, 0)
        self.assertIn("f10.txt", sent["content"])
        self.assertIn("10-file limit", sent["content"])

    async def test_long_content_with_attachment_note_stays_within_discord_limit(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        big = FakeAttachment("big.zip", b"x" * 100, url="https://cdn.example/big.zip")
        relay = self.make_relay(max_bytes=10)
        message = self.make_message(self.alice, content="a" * 2000, attachments=(big,))

        outcome = await relay.handle_message(message)

        self.assertEqual(outcome, RelayOutcome.RELAYED)
        content = self.webhook.sent[0]["content"]
        self.assertLessEqual(len(content), 2000)
        self.assertIn("Attachment not re-uploaded", content)
        self.assertIn("https://cdn.example/big.zip", content)
        self.assertIn("…", content)

    async def test_empty_message_is_not_deleted(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="", attachments=())
        outcome = await self.relay.handle_message(message)
        self.assertEqual(outcome, RelayOutcome.UNSUPPORTED_CONTENT)
        self.assertFalse(message.deleted)
        self.assertEqual(self.webhook.sent, [])

    async def test_prepare_delivery_handles_zero_byte_attachment(self) -> None:
        payload = capture_payload(
            FakeMessage(
                author=FakeMember(1, "A"),
                guild=FakeGuild(2),
                channel=FakeChannel(3, "c"),
                content="x",
                attachments=(FakeAttachment("empty.txt", b""),),
            )
        )
        delivery = await prepare_delivery(payload, max_attachment_bytes=10)
        self.assertEqual(len(delivery.files), 1)
        self.assertEqual(delivery.content, "x")


class ContentAndUsernameHelperTests(unittest.TestCase):
    def test_sanitize_webhook_username(self) -> None:
        self.assertEqual(sanitize_webhook_username("Alice"), "Alice")
        self.assertEqual(sanitize_webhook_username("  Alice \n Smith  "), "Alice Smith")
        self.assertEqual(sanitize_webhook_username("Discord Mod"), "Mod")
        self.assertEqual(sanitize_webhook_username("clyde"), "User")
        self.assertEqual(sanitize_webhook_username("Clyde", fallback="Bob"), "Bob")
        self.assertEqual(sanitize_webhook_username("", fallback=None), "User")
        self.assertEqual(len(sanitize_webhook_username("x" * 200)), 80)

    def test_build_content_without_notes_preserves_original(self) -> None:
        self.assertEqual(build_content("**bold** `code`\n> quote", []), "**bold** `code`\n> quote")

    def test_build_content_appends_notes(self) -> None:
        content = build_content("hello", ["[Attachment not re-uploaded (too big): a.bin](https://x/a.bin)"])
        self.assertTrue(content.startswith("hello\n\n[Attachment not re-uploaded"))
        self.assertLessEqual(len(content), 2000)

    def test_build_content_truncates_to_limit(self) -> None:
        note = "[Attachment not re-uploaded (too big): a.bin](https://x/a.bin)"
        content = build_content("z" * 2500, [note])
        self.assertLessEqual(len(content), 2000)
        self.assertTrue(content.endswith(note))
        self.assertEqual(build_content("z" * 2500, []), "z" * 2000)


class WebhookValidationTests(RelayTestBase):
    async def test_valid_webhook_is_enabled(self) -> None:
        webhook = FakeWebhook()
        relay = self.make_relay(webhook=webhook)
        self.assertTrue(await relay.validate_webhook())
        self.assertTrue(relay.enabled)
        self.assertEqual(webhook.fetch_calls, 1)

    async def test_unknown_webhook_disables_relay(self) -> None:
        webhook = FakeWebhook(fetch_error=not_found("Unknown Webhook"))
        relay = self.make_relay(webhook=webhook)
        with self.assertLogs("relay", level="ERROR"):
            self.assertFalse(await relay.validate_webhook())
        self.assertFalse(relay.enabled)

        # While disabled, activated members' messages are left completely untouched.
        await self.db.activate(self.alice.id, GUILD_ID)
        message = self.make_message(self.alice, content="leave me alone")
        self.assertEqual(await relay.handle_message(message), RelayOutcome.RELAY_DISABLED)
        self.assertFalse(message.deleted)
        self.assertEqual(webhook.sent, [])

    async def test_unauthorized_webhook_disables_relay(self) -> None:
        webhook = FakeWebhook(fetch_error=http_exception(discord.HTTPException, 401, "401: Unauthorized"))
        relay = self.make_relay(webhook=webhook)
        with self.assertLogs("relay", level="ERROR"):
            self.assertFalse(await relay.validate_webhook())
        self.assertFalse(relay.enabled)

    async def test_forbidden_webhook_disables_relay(self) -> None:
        webhook = FakeWebhook(fetch_error=forbidden("Missing Access"))
        relay = self.make_relay(webhook=webhook)
        with self.assertLogs("relay", level="ERROR"):
            self.assertFalse(await relay.validate_webhook())
        self.assertFalse(relay.enabled)

    async def test_transient_validation_error_keeps_relay_enabled(self) -> None:
        for error in (
            http_exception(discord.HTTPException, 503, "Service Unavailable"),
            ConnectionError("network down"),
        ):
            with self.subTest(error=type(error).__name__):
                webhook = FakeWebhook(fetch_error=error)
                relay = self.make_relay(webhook=webhook)
                with self.assertLogs("relay", level="WARNING"):
                    self.assertTrue(await relay.validate_webhook())
                self.assertTrue(relay.enabled)


class ConcurrencyTests(RelayTestBase):
    async def test_scheduled_messages_preserve_order_per_channel(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        messages = [self.make_message(self.alice, content=f"message {i}") for i in range(5)]

        # Slow down webhook delivery to make the test meaningful.
        original_send = self.webhook.send

        async def slow_send(**kwargs):
            await asyncio.sleep(0.01)
            return await original_send(**kwargs)

        self.webhook.send = slow_send  # type: ignore[method-assign]

        tasks = [self.relay.schedule(message) for message in messages]
        self.assertTrue(all(task is not None for task in tasks))
        await asyncio.gather(*(task for task in tasks if task is not None))

        self.assertEqual([entry["content"] for entry in self.webhook.sent], [f"message {i}" for i in range(5)])
        self.assertTrue(all(message.deleted for message in messages))

    async def test_schedule_returns_none_for_ineligible_messages(self) -> None:
        bot_member = FakeMember(3001, "Bot", bot=True)
        self.assertIsNone(self.relay.schedule(self.make_message(bot_member, content="ignored")))
        self.assertIsNone(self.relay.schedule(self.make_message(self.alice, content="dm", guild=None)))
        self.assertEqual(self.relay._tasks, set())

    async def test_concurrent_messages_from_multiple_members_are_all_relayed_once(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)
        await self.db.activate(self.bob.id, GUILD_ID)
        members = [self.alice, self.bob]
        messages = [
            self.make_message(members[i % 2], content=f"concurrent {i}", channel=FakeChannel(CHANNEL_ID + i, f"chan{i}"))
            for i in range(12)
        ]
        tasks = [self.relay.schedule(message) for message in messages]
        await asyncio.gather(*(task for task in tasks if task is not None))

        self.assertEqual(len(self.webhook.sent), 12)
        self.assertEqual(sorted(entry["content"] for entry in self.webhook.sent), sorted(m.content for m in messages))
        self.assertTrue(all(message.deleted for message in messages))
        self.assertEqual(self.relay._tasks, set())

    async def test_unexpected_error_in_scheduled_task_does_not_escape(self) -> None:
        await self.db.activate(self.alice.id, GUILD_ID)

        async def broken_is_active(*args, **kwargs):
            raise RuntimeError("unexpected")

        self.db.is_active = broken_is_active  # type: ignore[method-assign]
        message = self.make_message(self.alice, content="crash test")
        with self.assertLogs("relay", level="ERROR"):
            task = self.relay.schedule(message)
            assert task is not None
            await task
        self.assertFalse(message.deleted)

    async def test_shutdown_cancels_pending_tasks(self) -> None:
        relay = self.make_relay()

        async def forever(message):
            await asyncio.sleep(3600)

        relay._process = forever  # type: ignore[method-assign]
        task = relay.schedule(self.make_message(self.alice, content="pending"))
        assert task is not None
        await asyncio.sleep(0)
        await relay.shutdown()
        self.assertTrue(task.cancelled())
        self.assertEqual(relay._tasks, set())


if __name__ == "__main__":
    unittest.main()
