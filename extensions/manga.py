"""
This Source Code Form is subject to the terms of the Mozilla Public
License, v. 2.0. If a copy of the MPL was not distributed with this
file, You can obtain one at http://mozilla.org/MPL/2.0/.
"""

from __future__ import annotations

import datetime
import logging
import traceback
from textwrap import shorten
from typing import TYPE_CHECKING

import discord
import hondana
from discord import app_commands
from discord.ext import commands, tasks
from discord.utils import as_chunks
from hondana.query import FeedOrderQuery, MangaListOrderQuery, Order

from utilities.shared import formats
from utilities.shared.paste import OpenGistFile, create_gist
from utilities.shared.ui import BaseView

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine
    from typing import Self

    from bot import Mipha
    from utilities._types.config import MangaDexConfig
    from utilities.context import Context, Interaction


LOGGER = logging.getLogger(__name__)


class MangaDexEmbed(discord.Embed):
    @classmethod
    async def from_chapter(cls: type[Self], chapter: hondana.Chapter, *, nsfw_allowed: bool = False) -> Self:
        parent = chapter.manga
        assert parent is not None

        parent_title = parent.title
        if chapter.title:
            parent_title += f" - {chapter.title}"
        if chapter.chapter:
            parent_title += f" [Chapter {chapter.chapter}]"

        if parent.cover_url() is None:
            await parent.get_cover()

        self = cls(title=parent_title, colour=discord.Colour.red(), url=chapter.url)
        self.set_footer(text=chapter.id)
        self.timestamp = chapter.created_at
        self.add_field(name="Manga link is:", value=f"[here!]({parent.url})", inline=False)
        self.add_field(name="Number of pages:", value=chapter.pages, inline=False)
        if chapter.scanlator_groups:
            self.add_field(
                name="Scanlator groups:",
                value="\n".join([s.name for s in chapter.scanlator_groups]),
                inline=False,
            )
        if chapter.uploader:
            self.add_field(name="Uploader:", value=chapter.uploader.username, inline=False)

        if parent.content_rating is hondana.ContentRating.safe or (nsfw_allowed is True):
            self.set_thumbnail(url=parent.cover_url())

        return self

    @classmethod
    async def from_manga(cls: type[Self], manga: hondana.Manga, *, nsfw_allowed: bool = False) -> Self:
        self = cls(title=manga.title, colour=discord.Colour.blue(), url=manga.url)
        if manga.description:
            self.description = shorten(manga.description, width=2000)
        if manga.tags:
            self.add_field(name="Tags:", value=", ".join([tag.name for tag in manga.tags]), inline=False)
        if manga.publication_demographic:
            self.add_field(name="Publication Demographic:", value=manga.publication_demographic.value.title())
        if manga.content_rating:
            self.add_field(name="Content Rating:", value=manga.content_rating.value.title(), inline=False)
        if manga.artists:
            self.add_field(name="Attributed Artists:", value=", ".join([artist.name for artist in manga.artists]))
        if manga.authors:
            self.add_field(name="Attributed Authors:", value=", ".join([artist.name for artist in manga.authors]))
        if manga.status:
            self.add_field(name="Publication status:", value=manga.status.value.title(), inline=False)
            if manga.status is hondana.MangaStatus.completed:
                self.add_field(name="Last Volume:", value=manga.last_volume)
                self.add_field(name="Last Chapter:", value=manga.last_chapter)
        self.set_footer(text=manga.id)

        if manga.content_rating is hondana.ContentRating.safe or (nsfw_allowed is True):
            cover = manga.cover_url() or await manga.get_cover()
            if cover:
                self.set_image(url=manga.cover_url())

        return self


class MangaDexConverter(commands.Converter[hondana.Manga | hondana.Chapter | hondana.Author]):
    def lookup(
        self,
        cog: MangaCog,
        item: str,
    ) -> Callable[[str], Coroutine[None, None, hondana.Manga | hondana.Chapter | hondana.Author]] | None:
        table = {
            "title": cog.client.get_manga,
            "chapter": cog.client.get_chapter,
            "author": cog.client.get_author,
        }

        return table.get(item)

    async def convert(
        self,
        ctx: Context[MangaCog],
        argument: str,
    ) -> hondana.Manga | hondana.Chapter | hondana.Author | None:
        search = hondana.MANGADEX_URL_REGEX.search(argument)
        if search is None:
            return None

        item = self.lookup(ctx.cog, search["type"])
        if item is None:
            return None

        return await item(search["ID"])


class MangaView(BaseView):
    def __init__(self, user: discord.abc.Snowflake, cog: MangaCog, manga: list[hondana.Manga], /) -> None:
        self.user: discord.abc.Snowflake = user
        self.cog: MangaCog = cog
        self.manga_id: str | None = None
        options: list[discord.SelectOption] = []
        for idx, mango in enumerate(manga, start=1):
            options.append(
                discord.SelectOption(
                    label=f"[{idx}] {shorten(mango.title, width=95)}",
                    description=mango.id,
                    value=mango.id,
                ),
            )
        self._lookup = {m.id: m for m in manga}
        super().__init__()
        self.select.options = options

    @discord.ui.select(min_values=1, max_values=1, options=[])
    async def select(self, interaction: Interaction, item: discord.ui.Select[Self]) -> None:
        assert interaction.user is not None
        assert interaction.channel is not None

        is_nsfw = isinstance(interaction.channel, discord.abc.PrivateChannel) or interaction.channel.is_nsfw()

        embed = await MangaDexEmbed.from_manga(self._lookup[item.values[0]], nsfw_allowed=is_nsfw)
        self.manga_id = item.values[0]
        if await self.cog.bot.is_owner(interaction.user):
            self.follow.disabled = False

        await interaction.response.edit_message(content=None, embed=embed, view=self)

    @discord.ui.button(label="Follow?", disabled=True)
    async def follow(self, interaction: Interaction, _: discord.ui.Button[Self]) -> None:
        assert interaction.user is not None
        if not await self.cog.bot.is_owner(interaction.user):
            raise commands.CheckFailure("You can't follow manga unless you're Umbra.")

        assert self.manga_id is not None
        await self.cog.client.follow_manga(self.manga_id)
        await interaction.response.send_message("You now follow this!", ephemeral=True)

    async def interaction_check(self, interaction: Interaction) -> bool:
        assert interaction.user is not None
        if self.user.id != interaction.user.id:
            raise app_commands.CheckFailure("You are not the owner of this interaction.")
        return True

    async def on_error(
        self,
        interaction: Interaction,
        error: discord.app_commands.AppCommandError,
        item: discord.ui.Item[Self],
    ) -> None:
        if isinstance(error, app_commands.CheckFailure):
            await interaction.response.send_message("You can't choose someone else's Manga!", ephemeral=True)
            return None
        return await super().on_error(interaction, error, item)


class MangaCog(commands.Cog, name="Manga"):
    """
    Cog to assist with Mangadex related things.
    """

    def __init__(self, bot: Mipha, /, *, config: MangaDexConfig, webhook_url: str | None = None) -> None:
        self.bot: Mipha = bot
        feed_enabled: bool = config.pop("feed_enabled", False)  # pyright: ignore[reportAssignmentType] # popping from typed dict is a trick
        self.client = hondana.Client(**config, session=bot.session)  # pyright: ignore[reportCallIssue] # the erroneous key is popped
        if not webhook_url:
            LOGGER.warning("No webhook defined for MangaDex logging. Skipping.")
            return

        self.webhook: discord.Webhook = discord.Webhook.from_url(webhook_url, session=bot.session)
        if feed_enabled:
            self.get_personal_feed.add_exception_type(hondana.APIException)
            self.get_personal_feed.start()

    mangadex_group = app_commands.Group(name="mangadex", description="commands for interacting with MangaDex!")

    @commands.group(aliases=["dex"])
    async def mangadex(self, ctx: Context) -> None:
        """Top level group command for `mangadex`."""
        if not ctx.invoked_subcommand:
            return await ctx.send_help(self)

        return None

    @mangadex.command(name="get")
    async def get_(
        self,
        ctx: Context,
        *,
        item: hondana.Manga | hondana.Chapter | hondana.Author = commands.param(converter=MangaDexConverter),  # ruff: ignore[function-call-in-default-argument] # this is how commands.param works
    ) -> None:
        """
        This command takes a mangadex link to a chapter or manga and returns the data.
        """
        nsfw_allowed = isinstance(ctx.channel, discord.DMChannel) or ctx.channel.is_nsfw()

        if isinstance(item, hondana.Manga):
            embed = await MangaDexEmbed.from_manga(item)
        elif isinstance(item, hondana.Chapter):
            if item.chapter is None:
                await item.get_parent_manga()
            embed = await MangaDexEmbed.from_chapter(item, nsfw_allowed=nsfw_allowed)
        else:
            await ctx.send("Not found?")
            return

        await ctx.send(embed=embed)

    async def perform_search(self, search_query: str) -> list[hondana.Manga] | None:
        order = MangaListOrderQuery(relevance=Order.descending)

        collection = await self.client.manga_list(limit=5, title=search_query, order=order)

        if not collection.manga:
            return None

        return collection.manga

    @mangadex.command(name="search")
    async def search_(self, ctx: Context, *, search: str) -> None:
        """Search mangadex for a manga given it's name."""
        manga = await self.perform_search(search)
        if manga is None:
            await ctx.send("No results found!")
            return

        view = MangaView(ctx.author, self, manga)
        view.message = await ctx.send(view=view, wait=True)

    @mangadex_group.command(name="search")
    @app_commands.describe(query="The manga name to search for")
    async def slash_search(self, interaction: Interaction, query: str) -> None:
        """Search mangadex for a manga given it's name."""
        await interaction.response.defer()
        manga = await self.perform_search(query)
        if manga is None:
            await interaction.followup.send("No results found!", ephemeral=True)
            return

        view = MangaView(interaction.user, self, manga)
        await interaction.followup.send(view=view, ephemeral=True)
        view.message = await interaction.original_response()

    @search_.error
    async def search_error(self, ctx: Context, error: commands.CommandError) -> None:
        error = getattr(error, "original", error)
        if isinstance(error, ValueError):
            await ctx.send("You did not format the command flags properly.")
            return

    @tasks.loop(hours=1)
    async def get_personal_feed(self) -> None:
        """Gets the current user (me)'s manga feed.
        This is all the latest released chapters in order.
        """
        order = FeedOrderQuery(created_at=Order.ascending)
        one_h_ago = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=1)
        feed = await self.client.get_my_feed(
            limit=32,
            translated_language=["en", "ja"],
            order=order,
            created_at_since=one_h_ago,
            content_rating=[
                hondana.ContentRating.pornographic,
                hondana.ContentRating.safe,
                hondana.ContentRating.suggestive,
                hondana.ContentRating.erotica,
            ],
        )

        if not feed.chapters:
            return

        embeds: list[discord.Embed] = []
        for chapter in feed.chapters:
            if chapter.manga is None:
                await chapter.get_parent_manga()
            embed = await MangaDexEmbed.from_chapter(chapter, nsfw_allowed=True)
            embeds.append(embed)

        for chunked_embeds in as_chunks(embeds, 10):
            await self.webhook.send(
                embeds=chunked_embeds,
                allowed_mentions=discord.AllowedMentions(users=True),
            )

    @get_personal_feed.before_loop
    async def before_feed(self) -> None:
        await self.bot.wait_until_ready()

    @get_personal_feed.error
    async def on_loop_error(self, error: BaseException) -> None:
        error = getattr(error, "original", error)
        lines = traceback.format_exception(type(error), error, error.__traceback__)
        fmt = "<@!155863164544614402> \n"
        to_send = formats.to_codeblock("".join(lines), escape_md=False)

        clean = fmt + to_send
        if len(clean) >= 2000:
            token = self.bot.config.get("tokens", {}).get("paste")
            expires = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
            if token:
                paste = await create_gist(
                    files=[OpenGistFile("Manga feed error.py", clean)],
                    title="Manga feed error",
                    expiry=expires,
                    session=self.bot.session,
                    api_token=token,
                )
                clean = (
                    f"Error was too long to send in a codeblock, so I have pasted it [here]({paste})."
                    f"\nIt expires at {discord.utils.format_dt(expires, 'F')}."
                )
            else:
                self.bot.log_handler.error("[Manga] :: {Loop} -> Unable to post error to paste, here it is: %s", clean)
                clean = "Error was too long to send in a codeblock, so I have logged it to the log file."

        await self.webhook.send(clean, allowed_mentions=discord.AllowedMentions(users=True))

    def cog_unload(self) -> None:
        self.get_personal_feed.cancel()


async def setup(bot: Mipha) -> None:
    md_config = bot.config.get("mangadex")
    if not md_config:
        return

    mangadex_webhook = bot.config["webhooks"].get("mangadex")
    await bot.add_cog(MangaCog(bot, config=md_config, webhook_url=mangadex_webhook))
