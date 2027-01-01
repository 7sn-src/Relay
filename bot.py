"""Discord relay bot entry point.

Commands:
    /activate   - needs the configured role; saves the member's activation for
                  the current server in SQLite.
    /deactivate - turns it off again for the current server (no role needed).

The ``on_message`` listener passes guild messages to ``MessageRelay``, which
replaces messages from activated members with a webhook post.
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Any, Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from config import Config, ConfigError, PROJECT_DIR, configure_logging, load_env_file
from database import Database, DatabaseError
from relay import MessageRelay

logger = logging.getLogger("relaybot")

ACTIVATE_DENIED_MESSAGE = "You don't have the required role to activate this feature."
ACTIVATE_SUCCESS_MESSAGE = (
    "Your message relay has been activated. Your messages in this server will now be "
    "delivered through the relay webhook."
)
ACTIVATE_UNAVAILABLE_MESSAGE = (
    "The message relay is currently unavailable because its webhook is not working. "
    "Please contact the bot administrator."
)
ACTIVATE_NO_ROLE_MESSAGE = (
    "The required role could not be found on this server. Please contact the server administrator."
)
ACTIVATE_DB_ERROR_MESSAGE = "Could not activate your message relay right now. Please try again later."
DEACTIVATE_SUCCESS_MESSAGE = (
    "Your message relay has been deactivated. Your messages will now appear normally."
)
DEACTIVATE_DB_ERROR_MESSAGE = "Could not deactivate your message relay right now. Please try again later."
GUILD_ONLY_MESSAGE = "This command can only be used in a server."
GENERIC_ERROR_MESSAGE = "Something went wrong while running that command. Please try again later."


class RelayCog(commands.Cog):
    """Slash commands that toggle per-server relay activation."""

    def __init__(self, bot: Any) -> None:
        self.bot = bot

    @staticmethod
    async def _respond(interaction: discord.Interaction, message: str) -> None:
        """Send an ephemeral response, falling back to a follow-up if needed."""
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(
        name="activate",
        description="Activate webhook message relay for your messages on this server.",
    )
    @app_commands.guild_only()
    async def activate(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        config: Config = self.bot.config

        if guild is None:
            await self._respond(interaction, GUILD_ONLY_MESSAGE)
            return

        # Role check first, before touching the database or the relay.
        required_role = guild.get_role(config.required_role_id)
        if required_role is None:
            logger.warning(
                "Required role %s does not exist in guild %s; /activate rejected.",
                config.required_role_id,
                guild.id,
            )
            await self._respond(interaction, ACTIVATE_NO_ROLE_MESSAGE)
            return

        if required_role not in getattr(member, "roles", ()):
            await self._respond(interaction, ACTIVATE_DENIED_MESSAGE)
            return

        # If the webhook is known to be broken, activating would only get messages deleted
        # without being relayed, so refuse for now.
        relay = self.bot.relay
        if relay is None or not relay.enabled:
            await self._respond(interaction, ACTIVATE_UNAVAILABLE_MESSAGE)
            return

        try:
            await self.bot.db.activate(member.id, guild.id)
        except DatabaseError as exc:
            logger.error(
                "Database error during /activate for user %s in guild %s: %s",
                member.id,
                guild.id,
                config.redact(str(exc)),
            )
            await self._respond(interaction, ACTIVATE_DB_ERROR_MESSAGE)
            return

        logger.info("Relay activated for user %s in guild %s.", member.id, guild.id)
        await self._respond(interaction, ACTIVATE_SUCCESS_MESSAGE)

    @app_commands.command(
        name="deactivate",
        description="Stop relaying your messages on this server.",
    )
    @app_commands.guild_only()
    async def deactivate(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        config: Config = self.bot.config

        if guild is None:
            await self._respond(interaction, GUILD_ONLY_MESSAGE)
            return

        # No role check here on purpose: anyone should be able to switch this off.
        try:
            was_active = await self.bot.db.deactivate(member.id, guild.id)
        except DatabaseError as exc:
            logger.error(
                "Database error during /deactivate for user %s in guild %s: %s",
                member.id,
                guild.id,
                config.redact(str(exc)),
            )
            await self._respond(interaction, DEACTIVATE_DB_ERROR_MESSAGE)
            return

        logger.info(
            "Relay deactivated for user %s in guild %s (was active: %s).",
            member.id,
            guild.id,
            was_active,
        )
        await self._respond(interaction, DEACTIVATE_SUCCESS_MESSAGE)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Listen to every message; the relay decides whether to intercept it."""
        relay = self.bot.relay
        if relay is not None:
            relay.schedule(message)


class RelayBot(commands.Bot):
    """discord.py client wiring config, database, relay and slash commands together."""

    def __init__(
        self,
        config: Config,
        *,
        db: Optional[Database] = None,
        relay: Optional[MessageRelay] = None,
        webhook_session: Optional[aiohttp.ClientSession] = None,
    ) -> None:
        # Only the intents the bot actually needs; nothing extra.
        intents = discord.Intents(
            guilds=True,
            members=True,
            guild_messages=True,
            message_content=True,
        )
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, help_command=None)
        self.config = config
        self.db: Database = db if db is not None else Database(config.database_path)
        self.relay: Optional[MessageRelay] = relay
        self._webhook_session: Optional[aiohttp.ClientSession] = webhook_session
        self._owns_session = webhook_session is None

    async def setup_hook(self) -> None:
        """Called by discord.py once before the bot connects to the gateway."""
        await self.db.connect()

        if self.relay is None:
            if self._webhook_session is None:
                self._webhook_session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=30)
                )
                self._owns_session = True
            webhook = discord.Webhook.from_url(self.config.webhook_url, session=self._webhook_session)
            self.relay = MessageRelay(
                db=self.db,
                webhook=webhook,
                max_attachment_bytes=self.config.max_attachment_bytes,
                secrets=self.config.secrets,
            )
            # A bad webhook disables relaying but shouldn't stop the bot from starting.
            await self.relay.validate_webhook()

        await self.add_cog(RelayCog(self))
        self.tree.on_error = self._on_app_command_error  # type: ignore[method-assign]
        await self._sync_commands()

    async def _sync_commands(self) -> None:
        try:
            if self.config.guild_id is not None:
                guild = discord.Object(id=self.config.guild_id)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                logger.info("Synced %d slash command(s) to guild %s.", len(synced), self.config.guild_id)
            else:
                synced = await self.tree.sync()
                logger.info(
                    "Synced %d slash command(s) globally. Discord may take up to an hour to show them.",
                    len(synced),
                )
        except discord.HTTPException as exc:
            logger.error(
                "Failed to sync slash commands (HTTP %s): %s",
                exc.status,
                self.config.redact(str(exc)),
            )
        except aiohttp.ClientError as exc:
            logger.error(
                "Failed to sync slash commands (network error: %s).",
                type(exc).__name__,
            )

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        """Last-resort handler so a failing slash command still gets a reply."""
        if isinstance(error, app_commands.NoPrivateMessage):
            message = GUILD_ONLY_MESSAGE
            logger.info("Slash command used outside a server; responded with an ephemeral notice.")
        else:
            original = getattr(error, "original", error)
            logger.error(
                "Slash command error (%s): %s",
                type(original).__name__,
                self.config.redact(str(original)),
            )
            message = GENERIC_ERROR_MESSAGE
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass

    async def close(self) -> None:
        """Release relay tasks, the HTTP session and the database cleanly."""
        try:
            if self.relay is not None:
                await self.relay.shutdown()
            if self._webhook_session is not None and self._owns_session and not self._webhook_session.closed:
                await self._webhook_session.close()
        finally:
            try:
                await self.db.close()
            finally:
                await super().close()


def build_runtime_env() -> dict[str, str]:
    """Merge ``.env`` values with real environment variables (env wins)."""
    file_values = load_env_file(PROJECT_DIR / ".env")
    return {**file_values, **os.environ}


def main() -> int:
    env = build_runtime_env()
    try:
        config = Config.from_env(env)
    except ConfigError as exc:
        configure_logging("INFO")
        logger.error("Configuration error: %s", exc)
        return 1

    configure_logging(config.log_level, secrets=config.secrets)
    bot = RelayBot(config)
    try:
        bot.run(config.token, log_handler=None)
    except discord.LoginFailure:
        logger.error(
            "Discord rejected DISCORD_TOKEN (login failed). Check the token in .env and make sure "
            "it has not been reset in the Developer Portal."
        )
        return 1
    except discord.PrivilegedIntentsRequired:
        logger.error(
            "Discord refused the gateway connection because privileged intents are disabled. In the "
            "Developer Portal open your application -> Bot -> Privileged Gateway Intents and enable "
            "'Server Members Intent' and 'Message Content Intent'."
        )
        return 1
    except DatabaseError as exc:
        logger.error("Could not start: %s", config.redact(str(exc)))
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
