import logging
import os
from collections.abc import Iterable

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from uglytags.db import Database
from uglytags.i18n import t
from uglytags.media import (
    BYTES_PER_MB,
    DEFAULT_MAX_MEDIA_MB,
    contains_link,
    link_status,
    parse_dead_link_days,
    parse_media_limit_mb,
    parse_positive_int,
)
from uglytags.render import REPLIES, DeleteButton, respond
from uglytags.transfer import ImportLimits
from uglytags.ui import (
    handle_prefix_delete,
    handle_prefix_edit,
    handle_prefix_message,
    is_current_edit,
    is_prefix_command,
    register_commands,
    report_error,
)

log = logging.getLogger(__name__)


def parse_owner_ids(value: str | None) -> frozenset[int]:
    if value is None or not value.strip():
        return frozenset()
    owners = set()
    for part in value.split(","):
        text = part.strip()
        if not text:
            continue
        if not (text.isascii() and text.isdigit() and 15 <= len(text) <= 21):
            raise ValueError("BOT_OWNER_IDS must be a comma-separated list of Discord user IDs")
        number = int(text)
        if number >= 2**63:
            raise ValueError("BOT_OWNER_IDS must be a comma-separated list of Discord user IDs")
        owners.add(number)
    return frozenset(owners)


class CommandTree(app_commands.CommandTree):
    async def on_error(self, interaction, error):
        if isinstance(error, app_commands.MissingPermissions):
            await interaction.response.send_message(t("error.permissions"), ephemeral=True)
        else:
            await report_error(interaction, error)


class UglyTags(discord.Client):
    def __init__(
        self,
        database_url: str,
        test_guild_id: int | None = None,
        max_media_mb: int = DEFAULT_MAX_MEDIA_MB,
        import_limits: ImportLimits | None = None,
        dead_link_days: int | None = None,
        owner_ids: Iterable[int] | None = None,
    ):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.members = True
        intents.presences = True
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.db = Database(database_url)
        self.tree = CommandTree(self)
        self.test_guild_id = test_guild_id
        self.max_media_mb = max_media_mb
        self.max_media_bytes = max_media_mb * BYTES_PER_MB
        self.import_limits = import_limits or ImportLimits()
        self.dead_link_days = dead_link_days
        self.owner_ids: frozenset[int] = frozenset(owner_ids or ())
        self.session: aiohttp.ClientSession | None = None
        register_commands(self)

    async def setup_hook(self):
        self.session = aiohttp.ClientSession()
        await self.db.open()
        self.add_dynamic_items(DeleteButton)
        if self.test_guild_id:
            guild = discord.Object(id=self.test_guild_id)
            self.tree.copy_global_to(guild=guild)
            for command in list(self.tree.get_commands(guild=guild)):
                if command.allowed_contexts and not command.allowed_contexts.guild:
                    self.tree.remove_command(
                        command.name,
                        guild=guild,
                        type=getattr(command, "type", discord.AppCommandType.chat_input),
                    )
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        self.cleanup.start()
        if self.dead_link_days:
            self.check_dead_links.start()
        else:
            log.info("DEAD_LINK_DAYS is not set; tags with dead attachment links are kept")

    async def sync_guild_info(self):
        try:
            await self.db.sync_guilds([(guild.id, guild.name) for guild in self.guilds])
        except Exception:
            log.exception("Failed to sync server names")

    async def on_ready(self):
        log.info("UglyTags connected to %s servers", len(self.guilds))
        await self.sync_guild_info()

    async def on_guild_join(self, guild: discord.Guild):
        try:
            await self.db.save_guild(guild.id, guild.name)
        except Exception:
            log.exception("Failed to record joined server %s", guild.id)

    async def on_guild_update(self, before: discord.Guild, after: discord.Guild):
        if before.name == after.name:
            return
        try:
            await self.db.save_guild(after.id, after.name)
        except Exception:
            log.exception("Failed to update server name for %s", after.id)

    async def on_guild_remove(self, guild: discord.Guild):
        try:
            await self.db.on_guild_left(guild.id, guild.name)
        except Exception:
            log.exception("Failed to update left server %s", guild.id)

    async def on_message(self, message: discord.Message):
        if is_prefix_command(message.content):
            await self.run_prefix(message, handle_prefix_message)

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        if is_current_edit(payload.message):
            before = payload.cached_message.content if payload.cached_message else None
            await self.run_prefix(payload.message, handle_prefix_edit, before)

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        await handle_prefix_delete(payload.message_id)

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        for message_id in payload.message_ids:
            await handle_prefix_delete(message_id)

    async def run_prefix(self, message: discord.Message, handler, *args):
        async with REPLIES.guard(message.id):
            try:
                await handler(self, message, *args)
            except Exception:
                log.exception("Prefix command failed")
                await respond(message, t("error.generic"))

    @tasks.loop(hours=1)
    async def cleanup(self):
        try:
            removed = await self.db.cleanup_uses()
            if removed:
                log.info("Removed %s tag use records older than a year", removed)
        except Exception:
            log.exception("Use log cleanup failed; will try again next hour")

    @tasks.loop(hours=24)
    async def check_dead_links(self):
        try:
            deleted = await self.sweep_dead_links()
            if deleted:
                log.info("Deleted %s tags whose attachment links stayed dead", deleted)
        except Exception:
            log.exception("Dead link check failed; will try again tomorrow")

    async def sweep_dead_links(self) -> int:
        deleted = set()
        for row in await self.db.dead_links(self.dead_link_days):
            if row["tag_id"] in deleted:
                continue
            if not contains_link(row["content"], row["url"]):
                await self.db.drop_dead_link(row["tag_id"], row["url"])
                continue
            try:
                status = await link_status(self.http, self.session, row["url"])
            except (aiohttp.ClientError, discord.HTTPException, TimeoutError):
                continue
            if status != 404:
                await self.db.drop_dead_link(row["tag_id"], row["url"])
            elif row["expired"]:
                await self.db.delete_matching(row["guild_id"], [row["tag_id"]])
                deleted.add(row["tag_id"])
                log.info(
                    "Deleted tag %s in server %s: an attachment link returned 404 for %s days",
                    row["tag_id"],
                    row["guild_id"],
                    self.dead_link_days,
                )
        return len(deleted)

    async def close(self):
        self.cleanup.cancel()
        self.check_dead_links.cancel()
        if self.session:
            await self.session.close()
        await self.db.close()
        await super().close()


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    token = os.environ.get("DISCORD_TOKEN")
    database_url = os.environ.get("DATABASE_URL")
    if not token or not database_url:
        raise SystemExit("DISCORD_TOKEN and DATABASE_URL must be set")
    test_guild_id = os.environ.get("DISCORD_TEST_GUILD_ID")
    try:
        max_media_mb = parse_media_limit_mb(os.environ.get("MAX_MEDIA_MB"))
        import_limits = parse_import_limits(os.environ)
        dead_link_days = parse_dead_link_days(os.environ.get("DEAD_LINK_DAYS"))
        owner_ids = parse_owner_ids(os.environ.get("BOT_OWNER_IDS"))
    except ValueError as error:
        raise SystemExit(str(error)) from error
    bot = UglyTags(
        database_url,
        int(test_guild_id) if test_guild_id else None,
        max_media_mb,
        import_limits,
        dead_link_days,
        owner_ids,
    )
    bot.run(token, log_handler=None)


def parse_import_limits(environ) -> ImportLimits:
    defaults = ImportLimits()
    return ImportLimits(
        file_bytes=parse_positive_int(
            "MAX_IMPORT_MB", environ.get("MAX_IMPORT_MB"), defaults.file_bytes // BYTES_PER_MB
        )
        * BYTES_PER_MB,
        downloads=parse_positive_int(
            "MAX_IMPORT_DOWNLOADS", environ.get("MAX_IMPORT_DOWNLOADS"), defaults.downloads
        ),
        download_bytes=parse_positive_int(
            "MAX_IMPORT_DOWNLOAD_MB",
            environ.get("MAX_IMPORT_DOWNLOAD_MB"),
            defaults.download_bytes // BYTES_PER_MB,
        )
        * BYTES_PER_MB,
    )


if __name__ == "__main__":
    main()
