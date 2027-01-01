"""Tests for the /activate and /deactivate slash commands and bot wiring."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import (  # noqa: E402
    ACTIVATE_DB_ERROR_MESSAGE,
    ACTIVATE_DENIED_MESSAGE,
    ACTIVATE_NO_ROLE_MESSAGE,
    ACTIVATE_SUCCESS_MESSAGE,
    ACTIVATE_UNAVAILABLE_MESSAGE,
    DEACTIVATE_DB_ERROR_MESSAGE,
    DEACTIVATE_SUCCESS_MESSAGE,
    GUILD_ONLY_MESSAGE,
    RelayBot,
    RelayCog,
)
from tests.helpers import (  # noqa: E402
    REQUIRED_ROLE_ID,
    FakeBot,
    FakeGuild,
    FakeInteraction,
    FakeMember,
    FakeRole,
)
from tests.test_relay import GUILD_ID, RelayTestBase  # noqa: E402

OTHER_ROLE_ID = 444444444444444444
_DEFAULT_GUILD = object()  # sentinel: "use the test guild"; None means "no guild / DM"


class CommandTestBase(RelayTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.required_role = FakeRole(REQUIRED_ROLE_ID, "Relay Access")
        self.other_role = FakeRole(OTHER_ROLE_ID, "Other")
        self.guild = FakeGuild(GUILD_ID, roles=(self.required_role, self.other_role))
        self.cog = RelayCog(FakeBot(self.config, self.db, self.relay))

    async def run_activate(self, member: FakeMember, guild: object = _DEFAULT_GUILD) -> FakeInteraction:
        target = self.guild if guild is _DEFAULT_GUILD else guild
        interaction = FakeInteraction(user=member, guild=target)  # type: ignore[arg-type]
        await self.cog.activate.callback(self.cog, interaction)
        return interaction

    async def run_deactivate(self, member: FakeMember, guild: object = _DEFAULT_GUILD) -> FakeInteraction:
        target = self.guild if guild is _DEFAULT_GUILD else guild
        interaction = FakeInteraction(user=member, guild=target)  # type: ignore[arg-type]
        await self.cog.deactivate.callback(self.cog, interaction)
        return interaction


class ActivateCommandTests(CommandTestBase):
    async def test_authorized_member_activates(self) -> None:
        member = FakeMember(1001, "Alice", roles=[self.required_role])
        interaction = await self.run_activate(member)

        self.assertEqual(len(interaction.response.messages), 1)
        reply = interaction.response.messages[0]
        self.assertEqual(reply["content"], ACTIVATE_SUCCESS_MESSAGE)
        self.assertTrue(reply["ephemeral"])

        self.assertTrue(await self.db.is_active(member.id, GUILD_ID))
        activation = await self.db.get_activation(member.id, GUILD_ID)
        assert activation is not None
        self.assertTrue(activation.is_active)
        self.assertIsNotNone(activation.activated_at)

    async def test_unauthorized_member_is_rejected_ephemerally(self) -> None:
        member = FakeMember(1002, "Mallory", roles=[self.other_role])
        interaction = await self.run_activate(member)

        reply = interaction.response.messages[0]
        self.assertEqual(reply["content"], "You don't have the required role to activate this feature.")
        self.assertEqual(reply["content"], ACTIVATE_DENIED_MESSAGE)
        self.assertTrue(reply["ephemeral"])
        self.assertFalse(await self.db.is_active(member.id, GUILD_ID))
        self.assertIsNone(await self.db.get_activation(member.id, GUILD_ID))

    async def test_member_without_any_roles_is_rejected(self) -> None:
        member = FakeMember(1003, "No Roles", roles=[])
        interaction = await self.run_activate(member)
        self.assertEqual(interaction.response.messages[0]["content"], ACTIVATE_DENIED_MESSAGE)
        self.assertTrue(interaction.response.messages[0]["ephemeral"])
        self.assertFalse(await self.db.is_active(member.id, GUILD_ID))

    async def test_authorization_is_by_exact_role_id_only(self) -> None:
        impostor_role = FakeRole(REQUIRED_ROLE_ID + 1, "Administrator")
        member = FakeMember(1004, "Impostor", roles=[impostor_role, self.other_role])
        interaction = await self.run_activate(member)
        self.assertEqual(interaction.response.messages[0]["content"], ACTIVATE_DENIED_MESSAGE)
        self.assertFalse(await self.db.is_active(member.id, GUILD_ID))

    async def test_missing_role_in_guild_is_reported(self) -> None:
        guild_without_role = FakeGuild(GUILD_ID, roles=(self.other_role,))
        member = FakeMember(1005, "Alice", roles=[self.required_role])
        with self.assertLogs("relaybot", level="WARNING"):
            interaction = await self.run_activate(member, guild=guild_without_role)
        self.assertEqual(interaction.response.messages[0]["content"], ACTIVATE_NO_ROLE_MESSAGE)
        self.assertTrue(interaction.response.messages[0]["ephemeral"])
        self.assertFalse(await self.db.is_active(member.id, GUILD_ID))

    async def test_activate_outside_guild_is_rejected(self) -> None:
        member = FakeMember(1006, "DM User", roles=[self.required_role])
        interaction = await self.run_activate(member, guild=None)
        self.assertEqual(interaction.response.messages[0]["content"], GUILD_ONLY_MESSAGE)
        self.assertTrue(interaction.response.messages[0]["ephemeral"])
        self.assertFalse(await self.db.is_active(member.id, GUILD_ID))

    async def test_unauthorized_member_still_gets_denial_when_relay_is_disabled(self) -> None:
        self.relay.enabled = False
        member = FakeMember(1007, "Mallory", roles=[])
        interaction = await self.run_activate(member)
        self.assertEqual(interaction.response.messages[0]["content"], ACTIVATE_DENIED_MESSAGE)

    async def test_activation_is_refused_while_webhook_is_invalid(self) -> None:
        self.relay.enabled = False
        member = FakeMember(1008, "Alice", roles=[self.required_role])
        interaction = await self.run_activate(member)
        self.assertEqual(interaction.response.messages[0]["content"], ACTIVATE_UNAVAILABLE_MESSAGE)
        self.assertTrue(interaction.response.messages[0]["ephemeral"])
        self.assertFalse(await self.db.is_active(member.id, GUILD_ID))

    async def test_database_error_is_reported_ephemerally(self) -> None:
        await self.db.close()
        member = FakeMember(1009, "Alice", roles=[self.required_role])
        with self.assertLogs("relaybot", level="ERROR"):
            interaction = await self.run_activate(member)
        reply = interaction.response.messages[0]
        self.assertEqual(reply["content"], ACTIVATE_DB_ERROR_MESSAGE)
        self.assertTrue(reply["ephemeral"])

    async def test_activate_is_idempotent(self) -> None:
        member = FakeMember(1010, "Alice", roles=[self.required_role])
        await self.run_activate(member)
        interaction = await self.run_activate(member)
        self.assertEqual(interaction.response.messages[0]["content"], ACTIVATE_SUCCESS_MESSAGE)
        rows = await self.db.get_activations(GUILD_ID)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].is_active)

    async def test_activation_is_independent_per_guild(self) -> None:
        member = FakeMember(1011, "Alice", roles=[self.required_role])
        await self.run_activate(member, guild=self.guild)
        other_guild = FakeGuild(GUILD_ID + 1, roles=(self.required_role,))
        self.assertTrue(await self.db.is_active(member.id, GUILD_ID))
        self.assertFalse(await self.db.is_active(member.id, GUILD_ID + 1))

        interaction = await self.run_activate(member, guild=other_guild)
        self.assertEqual(interaction.response.messages[0]["content"], ACTIVATE_SUCCESS_MESSAGE)
        self.assertTrue(await self.db.is_active(member.id, GUILD_ID))
        self.assertTrue(await self.db.is_active(member.id, GUILD_ID + 1))

        await self.run_deactivate(member, guild=other_guild)
        self.assertTrue(await self.db.is_active(member.id, GUILD_ID))
        self.assertFalse(await self.db.is_active(member.id, GUILD_ID + 1))


class DeactivateCommandTests(CommandTestBase):
    async def test_active_member_deactivates(self) -> None:
        member = FakeMember(1001, "Alice", roles=[self.required_role])
        await self.run_activate(member)

        interaction = await self.run_deactivate(member)

        reply = interaction.response.messages[0]
        self.assertEqual(reply["content"], "Your message relay has been deactivated. Your messages will now appear normally.")
        self.assertEqual(reply["content"], DEACTIVATE_SUCCESS_MESSAGE)
        self.assertTrue(reply["ephemeral"])
        self.assertFalse(await self.db.is_active(member.id, GUILD_ID))

    async def test_deactivation_works_without_the_required_role(self) -> None:
        member = FakeMember(1002, "Alice", roles=[self.required_role])
        await self.run_activate(member)
        # Member loses the role later.
        member.roles = []
        interaction = await self.run_deactivate(member)
        self.assertEqual(interaction.response.messages[0]["content"], DEACTIVATE_SUCCESS_MESSAGE)
        self.assertFalse(await self.db.is_active(member.id, GUILD_ID))

    async def test_deactivation_by_member_who_never_activated_is_graceful(self) -> None:
        member = FakeMember(1003, "Never Active", roles=[])
        interaction = await self.run_deactivate(member)
        self.assertEqual(interaction.response.messages[0]["content"], DEACTIVATE_SUCCESS_MESSAGE)
        self.assertTrue(interaction.response.messages[0]["ephemeral"])

    async def test_deactivation_does_not_affect_other_members(self) -> None:
        alice = FakeMember(1004, "Alice", roles=[self.required_role])
        bob = FakeMember(1005, "Bob", roles=[self.required_role])
        await self.run_activate(alice)
        await self.run_activate(bob)

        await self.run_deactivate(alice)

        self.assertFalse(await self.db.is_active(alice.id, GUILD_ID))
        self.assertTrue(await self.db.is_active(bob.id, GUILD_ID))

    async def test_deactivation_does_not_affect_other_guilds(self) -> None:
        member = FakeMember(1006, "Alice", roles=[self.required_role])
        await self.db.activate(member.id, GUILD_ID)
        await self.db.activate(member.id, GUILD_ID + 1)

        await self.run_deactivate(member, guild=self.guild)

        self.assertFalse(await self.db.is_active(member.id, GUILD_ID))
        self.assertTrue(await self.db.is_active(member.id, GUILD_ID + 1))

    async def test_deactivate_outside_guild_is_rejected(self) -> None:
        member = FakeMember(1007, "DM User", roles=[])
        interaction = await self.run_deactivate(member, guild=None)
        self.assertEqual(interaction.response.messages[0]["content"], GUILD_ONLY_MESSAGE)

    async def test_database_error_during_deactivate_is_reported(self) -> None:
        member = FakeMember(1008, "Alice", roles=[])
        await self.db.close()
        with self.assertLogs("relaybot", level="ERROR"):
            interaction = await self.run_deactivate(member)
        reply = interaction.response.messages[0]
        self.assertEqual(reply["content"], DEACTIVATE_DB_ERROR_MESSAGE)
        self.assertTrue(reply["ephemeral"])


class WiringTests(CommandTestBase):
    async def test_slash_commands_are_registered_with_expected_names(self) -> None:
        names = sorted(command.name for command in self.cog.get_app_commands())
        self.assertEqual(names, ["activate", "deactivate"])
        for command in self.cog.get_app_commands():
            self.assertTrue(command.description)
            self.assertTrue(command.guild_only)

    async def test_on_message_listener_relays_for_activated_member(self) -> None:
        member = FakeMember(1001, "Alice", roles=[self.required_role])
        await self.run_activate(member)
        message = self.make_message(member, content="through the listener")

        await self.cog.on_message(message)  # what discord.py calls on every message event
        tasks = list(self.relay._tasks)
        self.assertEqual(len(tasks), 1)
        await asyncio.gather(*tasks)

        self.assertEqual(len(self.webhook.sent), 1)
        self.assertEqual(self.webhook.sent[0]["content"], "through the listener")
        self.assertEqual(self.webhook.sent[0]["username"], "Alice")
        self.assertTrue(message.deleted)

    async def test_on_message_listener_leaves_non_activated_members_alone(self) -> None:
        message = self.make_message(self.alice, content="not activated")
        await self.cog.on_message(message)
        tasks = list(self.relay._tasks)
        await asyncio.gather(*tasks)
        self.assertEqual(self.webhook.sent, [])
        self.assertFalse(message.deleted)

    async def test_bot_requests_the_four_required_intents(self) -> None:
        bot = RelayBot(self.config, db=self.db, relay=self.relay)
        try:
            self.assertTrue(bot.intents.guilds)
            self.assertTrue(bot.intents.members)
            self.assertTrue(bot.intents.guild_messages)
            self.assertTrue(bot.intents.message_content)
            # Nothing unrelated is requested.
            self.assertFalse(bot.intents.presences)
            self.assertFalse(bot.intents.reactions)
            self.assertFalse(bot.intents.dm_messages)
            # Exactly guilds | members | guild_messages | message_content.
            self.assertEqual(bot.intents.value, (1 << 0) | (1 << 1) | (1 << 9) | (1 << 15))
        finally:
            if bot.db is not self.db:
                await bot.db.close()

    async def test_setup_hook_registers_cog_and_handles_invalid_webhook(self) -> None:
        from tests.helpers import FakeWebhook, not_found

        webhook = FakeWebhook(fetch_error=not_found("Unknown Webhook"))
        config = self.config
        bot = RelayBot(config, db=self.db)
        # Inject a fake webhook session/relay path: patch Webhook.from_url and skip tree sync.
        import bot as bot_module

        original_from_url = bot_module.discord.Webhook.from_url
        bot_module.discord.Webhook.from_url = classmethod(lambda cls, url, session=None: webhook)  # type: ignore[assignment]

        async def no_sync():
            return None

        bot._sync_commands = no_sync  # type: ignore[method-assign]
        try:
            with self.assertLogs("relay", level="ERROR"):
                await bot.setup_hook()
            self.assertIsNotNone(bot.relay)
            assert bot.relay is not None
            self.assertFalse(bot.relay.enabled)
            cog = bot.get_cog("RelayCog")
            self.assertIsNotNone(cog)
            self.assertEqual(sorted(c.name for c in cog.get_app_commands()), ["activate", "deactivate"])
            # The cog's on_message listener is wired to the bot's event system.
            self.assertIn("on_message", bot.extra_events)
            self.assertEqual(len(bot.extra_events["on_message"]), 1)
            # Both slash commands are registered on the command tree.
            self.assertIsNotNone(bot.tree.get_command("activate"))
            self.assertIsNotNone(bot.tree.get_command("deactivate"))
        finally:
            bot_module.discord.Webhook.from_url = original_from_url  # type: ignore[assignment]
            if bot._webhook_session is not None and not bot._webhook_session.closed:
                await bot._webhook_session.close()
            bot.relay = None


if __name__ == "__main__":
    unittest.main()
