"""Tests for configuration validation and secret redaction."""
from __future__ import annotations

import asyncio
import logging
import sys
import unittest
from pathlib import Path

import aiohttp
import discord

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import (  # noqa: E402
    DEFAULT_MAX_ATTACHMENT_BYTES,
    DEFAULT_REQUIRED_ROLE_ID,
    Config,
    ConfigError,
    RedactingFormatter,
    redact_secrets,
)
from tests.helpers import BOT_TOKEN, WEBHOOK_ID, WEBHOOK_TOKEN, WEBHOOK_URL  # noqa: E402


class ConfigTests(unittest.TestCase):
    def test_valid_environment(self) -> None:
        config = Config.from_env({"DISCORD_TOKEN": BOT_TOKEN, "WEBHOOK_URL": WEBHOOK_URL})
        self.assertEqual(config.token, BOT_TOKEN)
        self.assertEqual(config.webhook_url, WEBHOOK_URL)
        self.assertEqual(config.webhook_id, WEBHOOK_ID)
        self.assertEqual(config.webhook_token, WEBHOOK_TOKEN)
        self.assertEqual(config.required_role_id, DEFAULT_REQUIRED_ROLE_ID)
        self.assertEqual(config.required_role_id, 1439566202581028966)
        self.assertEqual(config.max_attachment_bytes, DEFAULT_MAX_ATTACHMENT_BYTES)
        self.assertIsNone(config.guild_id)

    def test_missing_token_is_rejected(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"WEBHOOK_URL": WEBHOOK_URL})
        self.assertIn("DISCORD_TOKEN", str(ctx.exception))

    def test_placeholder_token_is_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            Config.from_env({"DISCORD_TOKEN": "YOUR_BOT_TOKEN", "WEBHOOK_URL": WEBHOOK_URL})

    def test_missing_webhook_is_rejected(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"DISCORD_TOKEN": BOT_TOKEN})
        self.assertIn("WEBHOOK_URL", str(ctx.exception))

    def test_invalid_webhook_is_rejected_without_echoing_it(self) -> None:
        secret = "https://example.com/not-a-webhook/super-secret-value"
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"DISCORD_TOKEN": BOT_TOKEN, "WEBHOOK_URL": secret})
        self.assertNotIn("super-secret-value", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))

    def test_webhook_url_accepted_by_discord_py(self) -> None:
        config = Config.from_env({"DISCORD_TOKEN": BOT_TOKEN, "WEBHOOK_URL": WEBHOOK_URL})

        # The normalized URL has to parse with discord.py's own webhook parser.
        async def check() -> None:
            async with aiohttp.ClientSession() as session:
                webhook = discord.Webhook.from_url(config.webhook_url, session=session)
                self.assertEqual(webhook.id, WEBHOOK_ID)
                self.assertEqual(webhook.token, WEBHOOK_TOKEN)

        asyncio.run(check())

    def test_short_webhook_token_is_rejected_without_echoing_it(self) -> None:
        short = "https://discord.com/api/webhooks/123456789012345678/too-short-token-secret"
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"DISCORD_TOKEN": BOT_TOKEN, "WEBHOOK_URL": short})
        self.assertNotIn("too-short-token-secret", str(ctx.exception))

    def test_webhook_url_with_dots_in_token_is_accepted(self) -> None:
        token = "a" * 30 + "." + "b" * 30
        config = Config.from_env(
            {"DISCORD_TOKEN": BOT_TOKEN, "WEBHOOK_URL": f"https://discordapp.com/api/webhooks/{WEBHOOK_ID}/{token}"}
        )
        self.assertEqual(config.webhook_token, token)

    def test_webhook_url_is_normalized(self) -> None:
        config = Config.from_env(
            {
                "DISCORD_TOKEN": BOT_TOKEN,
                "WEBHOOK_URL": f"https://canary.discord.com/api/v10/webhooks/{WEBHOOK_ID}/{WEBHOOK_TOKEN}",
            }
        )
        self.assertEqual(config.webhook_url, WEBHOOK_URL)

    def test_optional_values_are_parsed(self) -> None:
        config = Config.from_env(
            {
                "DISCORD_TOKEN": BOT_TOKEN,
                "WEBHOOK_URL": WEBHOOK_URL,
                "REQUIRED_ROLE_ID": "42",
                "MAX_ATTACHMENT_BYTES": "1024",
                "LOG_LEVEL": "debug",
                "GUILD_ID": "999",
                "DATABASE_PATH": "custom/test.db",
            }
        )
        self.assertEqual(config.required_role_id, 42)
        self.assertEqual(config.max_attachment_bytes, 1024)
        self.assertEqual(config.log_level, "DEBUG")
        self.assertEqual(config.guild_id, 999)
        self.assertTrue(config.database_path.is_absolute())
        self.assertEqual(config.database_path.name, "test.db")

    def test_invalid_numbers_and_log_level_are_rejected(self) -> None:
        base = {"DISCORD_TOKEN": BOT_TOKEN, "WEBHOOK_URL": WEBHOOK_URL}
        for key, value in (
            ("REQUIRED_ROLE_ID", "abc"),
            ("REQUIRED_ROLE_ID", "0"),
            ("MAX_ATTACHMENT_BYTES", "-5"),
            ("LOG_LEVEL", "VERBOSE"),
            ("GUILD_ID", "nope"),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaises(ConfigError):
                    Config.from_env({**base, key: value})

    def test_redaction_of_secrets_and_webhook_tokens(self) -> None:
        config = Config.from_env({"DISCORD_TOKEN": BOT_TOKEN, "WEBHOOK_URL": WEBHOOK_URL})
        text = f"token={BOT_TOKEN} url={WEBHOOK_URL} partial api/webhooks/{WEBHOOK_ID}/{WEBHOOK_TOKEN}"
        redacted = config.redact(text)
        self.assertNotIn(BOT_TOKEN, redacted)
        self.assertNotIn(WEBHOOK_TOKEN, redacted)
        self.assertNotIn(WEBHOOK_URL, redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_redacting_formatter_hides_secrets_in_log_records(self) -> None:
        config = Config.from_env({"DISCORD_TOKEN": BOT_TOKEN, "WEBHOOK_URL": WEBHOOK_URL})
        formatter = RedactingFormatter("%(message)s", secrets=config.secrets)
        record = logging.LogRecord(
            "test", logging.ERROR, __file__, 1, "failed posting to %s with %s", (WEBHOOK_URL, BOT_TOKEN), None
        )
        output = formatter.format(record)
        self.assertNotIn(WEBHOOK_TOKEN, output)
        self.assertNotIn(BOT_TOKEN, output)
        self.assertIn("[REDACTED]", output)

    def test_redact_secrets_ignores_short_values(self) -> None:
        self.assertEqual(redact_secrets("abc def", ["abc"]), "abc def")


if __name__ == "__main__":
    unittest.main()
