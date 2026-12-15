import asyncio
import logging
from datetime import datetime, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.ext.menus import ListPageSource, MenuPages
from sqlalchemy.sql.elements import Null

from .utils.common import CommonUtil
from .utils.dm_notification_role_manager import DMNotificationRoleManager
from .utils.reaction_aggregation_manager import AggregationManager, ReactionParameter
from .utils.remind_schedule import (
    DEFAULT_REMIND_INTERVAL_DAYS,
    MAX_REMIND_INTERVAL_DAYS,
    MIN_REMIND_INTERVAL_DAYS,
    calc_next_remind_at,
    reschedule_with_new_interval,
)
from .utils.setting_manager import SettingManager

c = CommonUtil()
logger = logging.getLogger("discord")

# custom_id -> (目標値, リマインド間隔日数)
target_value_dict: dict[str, tuple[int, int]] = {}


async def app_has_bot_manager(interaction: discord.Interaction) -> bool:
    return await c.has_bot_manager(interaction.guild, interaction.user)


async def app_has_bot_user(interaction: discord.Interaction) -> bool:
    return await c.has_bot_user(interaction.guild, interaction.user)


async def context_has_bot_manager(ctx: commands.Context) -> bool:
    return await c.has_bot_manager(ctx.guild, ctx.author)


class NotSameUserError(Exception):
    """Interactionの実行者とappコマンドの実行者が異なる場合のエラー"""

    pass


class ReactionList(ListPageSource):
    def __init__(self, ctx: commands.Context, data):
        self.ctx = ctx
        super().__init__(data, per_page=10)

    async def write_page(self, menu, fields: list[ReactionParameter] = []):
        offset = (menu.current_page * self.per_page) + 1
        len_data = len(self.entries)

        embed = discord.Embed(
            title="集計中のリアクションは以下の通りです",
            description=f"本サーバーでは{len_data}件集計中",
            color=0x0088FF,
        )
        if self.ctx.guild is None or self.ctx.guild.me.avatar is None:
            return
        embed.set_thumbnail(url=self.ctx.guild.me.avatar.replace(format="png").url)

        embed.set_footer(
            text=f"{offset:,} - {min(len_data, offset + self.per_page - 1):,} of {len_data:,} records."
        )

        for num, reaction in enumerate(fields):
            # USTのreaction.created_atをJSTに変換

            time = f"<t:{int(reaction.created_at.timestamp())}:f>"

            url = c.get_msg_url_from_reaction(reaction)

            target = " ".join(
                [
                    target.mention
                    for id in reaction.ping_id
                    if (target := c.get_member_or_role(self.ctx.guild, id)) is not None
                ]
            )

            if reaction.matte:
                matte = " **待って！**"
            else:
                matte = ""

            reaction_author = self.ctx.guild.get_member(reaction.author_id)
            if reaction_author is None:
                author_mention = "不明"
            else:
                author_mention = reaction_author.mention

            if target == "":
                val = f"**ID** : {reaction.message_id} by : {author_mention} progress : {reaction.sum}/{reaction.target_value}{matte}\ntime : {time} [link.]({url})"
            else:
                val = f"**ID** : {reaction.message_id} by : {author_mention} progress : {reaction.sum}/{reaction.target_value}{matte}\ntarget: {target} time : {time} [link.]({url})"

            embed.add_field(name=f"{num + offset}番目", value=f"{val}", inline=False)

        return embed

    async def format_page(self, menu, page):
        """
        fields = []

        for entry in entries:
            fields.append((entry.brief, syntax(entry)))
        """
        return await self.write_page(menu, page)


class Select(discord.ui.RoleSelect):
    def __init__(self, cog):
        super().__init__(
            placeholder="対象を選択してください", min_values=0, max_values=25
        )
        self.aggregation_mng = AggregationManager()
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        if not isinstance(self.view, SelectView) or self.view.message is None:
            return
        # select menuを無効にする
        for item in self.view.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        await self.view.message.edit(view=self.view)

        if isinstance(interaction.message, discord.Message):
            await c.delete_after(interaction.message)

        target_value, remind_interval_days = target_value_dict.pop(self.custom_id)

        if interaction.guild is None:
            logger.warning("guild is None")
            return

        # self.valuesから自分自身を除いたidのリストを作成
        insert_roles_ids = [
            role_or_member.id
            for role_or_member in self.values
            if role_or_member.id != interaction.guild.me.id
        ]

        first_msg = (
            f"リアクション集計を行います: 目標リアクション数 : **{target_value}**"
        )

        if len(insert_roles_ids) > 0:
            mid_msg = f"指定された役職/ユーザー : {' '.join([role_or_member.mention for role_or_member in self.values])}\n"
        else:
            mid_msg = ""

        insert_roles_str = ",".join([str(id) for id in insert_roles_ids])

        last_msg = "本メッセージにリアクションをつけてください"

        await interaction.response.send_message(
            f"{first_msg}\n{mid_msg}{last_msg}",
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=True, users=True
            ),
        )
        msg = await interaction.original_response()

        now = discord.utils.utcnow()

        if interaction.guild is None:
            logger.warning("interaction.guild is None")
            return

        if interaction.channel is None:
            logger.warning("interaction.channel is None")
            return

        await self.aggregation_mng.register_aggregation(
            message_id=msg.id,
            command_id=self.view.message.id,
            guild_id=interaction.guild.id,
            channel_id=interaction.channel.id,
            target_value=target_value,
            author_id=interaction.user.id,
            created_at=now,
            ping_id=insert_roles_str,
            remind_interval_days=remind_interval_days,
        )

        # DM送信処理
        if self.cog:
            await self.cog.send_dm_notifications(
                guild=interaction.guild,
                channel=interaction.channel,
                message_id=msg.id,
                target_value=target_value,
            )


class PersonalSelect(discord.ui.UserSelect):
    def __init__(self, cog):
        super().__init__(
            placeholder="対象を選択してください", min_values=0, max_values=25
        )
        self.aggregation_mng = AggregationManager()
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        if not isinstance(self.view, PersonalSelectView) or self.view.message is None:
            return
        # select menuを無効にする
        for item in self.view.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        await self.view.message.edit(view=self.view)

        if isinstance(interaction.message, discord.Message):
            await c.delete_after(interaction.message)

        target_value, remind_interval_days = target_value_dict.pop(self.custom_id)

        if interaction.guild is None:
            logger.warning("guild is None")
            return

        # self.valuesから自分自身を除いたidのリストを作成
        insert_roles_ids = [
            role_or_member.id
            for role_or_member in self.values
            if role_or_member.id != interaction.guild.me.id
        ]

        first_msg = (
            f"リアクション集計を行います: 目標リアクション数 : **{target_value}**"
        )

        if len(insert_roles_ids) > 0:
            mid_msg = f"指定された役職/ユーザー : {' '.join([role_or_member.mention for role_or_member in self.values])}\n"
        else:
            mid_msg = ""

        insert_roles_str = ",".join([str(id) for id in insert_roles_ids])

        last_msg = "本メッセージにリアクションをつけてください"

        await interaction.response.send_message(
            f"{first_msg}\n{mid_msg}{last_msg}",
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=True, users=True
            ),
        )
        msg = await interaction.original_response()

        now = discord.utils.utcnow()

        if interaction.guild is None:
            logger.warning("interaction.guild is None")
            return

        if interaction.channel is None:
            logger.warning("interaction.channel is None")
            return

        await self.aggregation_mng.register_aggregation(
            message_id=msg.id,
            command_id=self.view.message.id,
            guild_id=interaction.guild.id,
            channel_id=interaction.channel.id,
            target_value=target_value,
            author_id=interaction.user.id,
            created_at=now,
            ping_id=insert_roles_str,
            remind_interval_days=remind_interval_days,
        )
        # DM送信処理
        if self.cog:
            await self.cog.send_dm_notifications(
                guild=interaction.guild,
                channel=interaction.channel,
                message_id=msg.id,
                target_value=target_value,
            )


class SelectView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=120)
        self.message: discord.InteractionMessage | None = None
        self.select = Select(cog)
        self.add_item(self.select)

    async def on_timeout(self):
        # タイムアウトしたら消す
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except discord.NotFound:
            pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 実行者と選択者が違ったらFalseを返す
        if interaction.message is None:
            return False

        if interaction.message.interaction_metadata is None:
            return False

        if interaction.user != interaction.message.interaction_metadata.user:
            raise NotSameUserError("実行者と選択者が違います")

        return True

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ):
        if isinstance(error, NotSameUserError):
            await interaction.response.send_message(
                "実行者と選択者が違います", ephemeral=True
            )
            return
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        await interaction.channel.send(f"エラーが発生しました。{error}")


class PersonalSelectView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=120)
        self.message: discord.InteractionMessage | None = None
        self.select = PersonalSelect(cog)
        self.add_item(self.select)

    async def on_timeout(self):
        # タイムアウトしたら消す
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except discord.NotFound:
            pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 実行者と選択者が違ったらFalseを返す
        if interaction.message is None:
            return False

        if interaction.message.interaction is None:
            return False

        if interaction.user != interaction.message.interaction.user:
            raise NotSameUserError("実行者と選択者が違います")

        return True

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ):
        if isinstance(error, NotSameUserError):
            await interaction.response.send_message(
                "実行者と選択者が違います", ephemeral=True
            )
            return
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        await interaction.channel.send(f"エラーが発生しました。{error}")


class Confirm(discord.ui.View):
    def __init__(self):
        super().__init__()
        self.value = None

    @discord.ui.button(label="はい", style=discord.ButtonStyle.green)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.send_message("はい", ephemeral=True)
        self.value = True
        self.stop()

    @discord.ui.button(label="いいえ", style=discord.ButtonStyle.grey)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("いいえ", ephemeral=True)
        self.value = False
        self.stop()


class ReactionAggregator(commands.Cog):
    """
    リアクション集計のカテゴリ
    """

    def __init__(self, bot):
        self.bot: commands.Bot = bot

        self.setting_mng = SettingManager()
        self.aggregation_mng = AggregationManager()
        self.dm_notification_mng = DMNotificationRoleManager()

        self.reaction_reminder.stop()
        self.reaction_reminder.start()

    async def setup_hook(self):
        # self.bot.tree.copy_global_to(guild=MY_GUILD)
        pass

    async def start_paginating(self, ctx: commands.Context, reaction_list_of_guild):
        if reaction_list_of_guild is None:
            await ctx.send("集計中のリアクションはありません")
        else:
            menu = MenuPages(
                source=ReactionList(ctx, reaction_list_of_guild),
                delete_message_after=True,
                timeout=60.0,
            )
            await menu.start(ctx)

    async def change_delete_msg(self, channel_id: int, message_id: int) -> None:
        """集計終了時元メッセージを変更する関数

        Args:
            channel_id (int): チャンネルID
            message_id (int): メッセージID
        """
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            return
        if isinstance(channel, discord.Thread):
            if channel.archived:
                return
        if not isinstance(channel, discord.abc.Messageable):
            return
        try:
            msg = await channel.fetch_message(message_id)
            # await msg.clear_reactions()
            await msg.edit(content="集計終了しました")
        except discord.Forbidden:
            pass
        except discord.NotFound:
            pass

    async def sanitize_reaction_targets(
        self, guild: discord.Guild, reaction: ReactionParameter
    ) -> ReactionParameter | None:
        """削除済みの対象IDを除去し、対象がなくなった集計を終了する。"""
        if len(reaction.ping_id) == 0:
            return reaction

        valid_ids = []
        for id in reaction.ping_id:
            if c.get_member_or_role(guild, id) is None:
                logger.warning(
                    f"集計対象のIDが存在しないため除去します。message_id={reaction.message_id} guild_id={reaction.guild_id} target_id={id}"
                )
            else:
                valid_ids.append(id)

        if valid_ids == reaction.ping_id:
            return reaction

        await self.aggregation_mng.set_value_to_ping_id(reaction.message_id, valid_ids)
        reaction.ping_id = valid_ids

        if len(valid_ids) == 0:
            logger.warning(
                f"集計対象がすべて削除されたため集計を終了します。message_id={reaction.message_id} guild_id={reaction.guild_id}"
            )
            await self.aggregation_mng.remove_aggregation(reaction.message_id)
            await self.change_delete_msg(reaction.channel_id, reaction.message_id)
            return None

        return reaction

    @commands.Cog.listener()
    async def on_ready(self):
        """on_ready時に発火する関数

        create_table系はreaction_reminder.before_loopに一本化している
        （on_ready・before_loopの双方から呼ぶとALTER TABLEが競合するため）。
        """
        await self.bot.tree.sync()

    @commands.Cog.listener()
    async def on_message(self, _: discord.Message):
        if not self.reaction_reminder.is_running():
            logger.warning("reaction_reminder is not running!")
            self.reaction_reminder.start()

    async def send_dm_notifications(
        self,
        guild: discord.Guild,
        channel: discord.abc.GuildChannel | discord.abc.PrivateChannel | None,
        message_id: int,
        target_value: int,
    ) -> None:
        """リアクション集計開始時にDM通知を送信する関数

        Args:
            guild: discord.Guild オブジェクト
            channel: チャンネルオブジェクト
            message_id: メッセージID
            target_value: 目標値
        """
        enabled_role_ids = (
            await self.dm_notification_mng.get_enabled_dm_notification_roles(guild.id)
        )
        if not enabled_role_ids:
            return

        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            return

        url = f"https://discord.com/channels/{guild.id}/{channel_id}/{message_id}"
        channel_name = (
            channel.name
            if isinstance(channel, (discord.TextChannel, discord.Thread))
            else "不明"
        )

        sent_users = set()
        for role_id in enabled_role_ids:
            role = guild.get_role(role_id)
            if role is None:
                continue

            for member in role.members:
                if member.bot or member.id in sent_users:
                    continue

                sent_users.add(member.id)
                try:
                    embed = discord.Embed(
                        title="リアクション集計が開始されました",
                        color=0x0088FF,
                    )
                    embed.add_field(name="サーバー", value=guild.name, inline=False)
                    embed.add_field(name="チャンネル", value=channel_name, inline=False)
                    embed.add_field(
                        name="目標数", value=str(target_value), inline=False
                    )
                    embed.add_field(
                        name="リンク", value=f"[ここをクリック]({url})", inline=False
                    )

                    await member.send(embed=embed)
                except discord.Forbidden:
                    logger.warning(f"DM送信失敗: {member.name} (権限不足)")
                except Exception as e:
                    logger.warning(f"DM送信失敗: {member.name} ({e})")
                finally:
                    await asyncio.sleep(0.1)

    async def judge_and_notice(self, message_id: int):
        reaction_data = await self.aggregation_mng.get_aggregation(message_id)
        if reaction_data is None:
            return

        guild = self.bot.get_guild(reaction_data.guild_id)
        if guild is None:
            logger.warning(
                f"guild is None @judge_and_notice guild_id={reaction_data.guild_id}"
            )
            return

        reaction_data = await self.sanitize_reaction_targets(guild, reaction_data)
        if reaction_data is None:
            return

        # もし、reaction_data.sumがreaction_data.target_valueを下回っているか、reaction_data.matteが0より大きいなら、notified_atをNoneにする
        if reaction_data.target_value > reaction_data.sum or reaction_data.matte > 0:
            await self.aggregation_mng.unset_value_to_notified(message_id=message_id)

        if (
            reaction_data.target_value <= reaction_data.sum
            and reaction_data.matte == 0
            and reaction_data.notified_at is None
        ):
            channel = self.bot.get_channel(reaction_data.channel_id)
            if channel is None:
                logger.warning(
                    f"channel is None. channel_id: {reaction_data.channel_id}, guild_id: {reaction_data.guild_id}"
                )
                return

            if not isinstance(channel, discord.abc.Messageable):
                return

            # command_msg = await channel.fetch_message(reaction_data.message_id)

            url = c.get_msg_url_from_reaction(reaction_data)

            roles = [
                target.name
                for id in reaction_data.ping_id
                if (target := c.get_member_or_role(guild, id)) is not None
            ]

            if len(roles) == 0:
                roles = "None"
            else:
                roles = " ".join(roles)

            now = discord.utils.utcnow()

            await self.aggregation_mng.set_value_to_notified(
                reaction_data.message_id, now
            )

            embed = discord.Embed(title="規定数のリアクションがたまりました")
            embed.add_field(name="終了した集計のリンク", value=f"{url}", inline=False)
            embed.add_field(
                name="集計完了時間", value=f"<t:{int(now.timestamp())}:f>", inline=False
            )
            embed.add_field(
                name="集計数",
                value=f"{reaction_data.sum}/{reaction_data.target_value}",
                inline=False,
            )
            embed.set_footer(text=f"target : {roles}")

            author = guild.get_member(reaction_data.author_id)
            if author is None:
                author_mention = "None"
            else:
                author_mention = author.mention

            try:
                await channel.send(f"{author_mention}", embed=embed)
            except discord.Forbidden:
                logger.warning(
                    f"send message is forbidden. channel_id: {channel}, guild_id: {guild}"
                )
                return

            msg = await channel.fetch_message(reaction_data.message_id)
            await msg.edit(content=msg.content + "\n\t終了しました")

        elif (
            reaction_data.notified_at is not Null
            and reaction_data.target_value > reaction_data.sum
        ):
            channel = self.bot.get_channel(reaction_data.channel_id)

            if not isinstance(channel, discord.abc.Messageable):
                return

            msg = await channel.fetch_message(reaction_data.message_id)
            await msg.edit(content=msg.content.replace("\n\t終了しました", ""))

    @app_commands.command(name="count")
    @app_commands.check(app_has_bot_user)
    @app_commands.guild_only()
    @app_commands.describe(
        target_value="集計するリアクションの数",
        remind_interval_days="リマインドの間隔(日、1-7、既定3)",
    )
    async def count(
        self,
        interaction: discord.Interaction,
        target_value: int,
        remind_interval_days: app_commands.Range[
            int, MIN_REMIND_INTERVAL_DAYS, MAX_REMIND_INTERVAL_DAYS
        ] = DEFAULT_REMIND_INTERVAL_DAYS,
    ):
        """リアクション集計を開始するコマンド"""

        if target_value <= 0:
            await interaction.response.send_message("引数を正しく入力してください")
            return
        view = SelectView(self)
        await interaction.response.send_message("対象を選択してください", view=view)

        view.message = await interaction.original_response()
        target_value_dict[view.select.custom_id] = (
            target_value,
            remind_interval_days,
        )

    @count.error
    async def count_error(self, interaction: discord.Interaction, error: Exception):
        if isinstance(error, commands.CheckFailure):
            await interaction.response.send_message(
                "このコマンドを実行する権限がありません", ephemeral=True
            )
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        await interaction.channel.send(
            f"エラーが発生しました。BOT使用者やBOT管理者は設定されていますか？{error}"
        )

    @app_commands.command(name="personal_count")
    @app_commands.check(app_has_bot_user)
    @app_commands.guild_only()
    @app_commands.describe(
        target_value="集計するリアクションの数",
        remind_interval_days="リマインドの間隔(日、1-7、既定3)",
    )
    async def personal_count(
        self,
        interaction: discord.Interaction,
        target_value: int,
        remind_interval_days: app_commands.Range[
            int, MIN_REMIND_INTERVAL_DAYS, MAX_REMIND_INTERVAL_DAYS
        ] = DEFAULT_REMIND_INTERVAL_DAYS,
    ):
        """個人向けのリアクション集計を開始するコマンド"""

        if target_value <= 0:
            await interaction.response.send_message("引数を正しく入力してください")
            return
        view = PersonalSelectView(self)
        await interaction.response.send_message("対象を選択してください", view=view)

        view.message = await interaction.original_response()
        target_value_dict[view.select.custom_id] = (
            target_value,
            remind_interval_days,
        )

    @personal_count.error
    async def personal_count_error(
        self, interaction: discord.Interaction, error: Exception
    ):
        if isinstance(error, commands.CheckFailure):
            await interaction.response.send_message(
                "このコマンドを実行する権限がありません", ephemeral=True
            )
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        await interaction.channel.send(
            f"エラーが発生しました。BOT使用者やBOT管理者は設定されていますか？{error}"
        )

    @app_commands.command(name="list_reaction")
    @app_commands.check(app_has_bot_user)
    @app_commands.guild_only()
    async def list_reaction(self, interaction: discord.Interaction, all: bool = False):
        """集計中のリアクション一覧を表示するコマンド

        Args:
            all (bool, optional): 終了済みの集計も表示するかどうか. Defaults to False.
        """
        if interaction.guild is None:
            logger.warning("guild is None @list_reaction")
            return

        reaction_list_of_guild = await self.aggregation_mng.get_guild_list(
            interaction.guild.id
        )

        if reaction_list_of_guild is None:
            await interaction.response.send_message("集計中のリアクションはありません")
            return

        sanitized_reactions = []
        for reaction in reaction_list_of_guild:
            sanitized_reaction = await self.sanitize_reaction_targets(
                interaction.guild, reaction
            )
            if sanitized_reaction is not None:
                sanitized_reactions.append(sanitized_reaction)
        reaction_list_of_guild = sanitized_reactions

        if not all:
            reaction_list_of_guild = [
                reaction
                for reaction in reaction_list_of_guild
                if reaction.notified_at is None
            ]

        if len(reaction_list_of_guild) == 0:
            await interaction.response.send_message("集計中のリアクションはありません")
            return

        await interaction.response.send_message("リアクション集計一覧を表示します")

        ctx: commands.Context = await self.bot.get_context(interaction)
        await self.start_paginating(ctx, reaction_list_of_guild)

    @list_reaction.error
    async def list_reaction_error(
        self, interaction: discord.Interaction, error: Exception
    ):
        if isinstance(error, commands.CheckFailure):
            await interaction.response.send_message(
                "このコマンドを実行する権限がありません", ephemeral=True
            )
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        try:
            await interaction.channel.send(f"エラーが発生しました。{error}")
        except discord.Forbidden:
            logger.warning(
                f"send message is forbidden. channel_id: {interaction.channel}, guild_id: {interaction.guild}"
            )

    @app_commands.command(name="remove_reaction")
    @app_commands.check(app_has_bot_manager)
    @app_commands.guild_only()
    async def remove_reaction(
        self, interaction: discord.Interaction, message_id_str: str
    ):
        """リアクション集計を削除するコマンド

        Args:
            interaction (discord.Interaction): interaction
            message_id (str): 削除するリアクション集計のメッセージID
        """

        message_id = 0
        if message_id_str.isdecimal():
            message_id = int(message_id_str)

        if message_id == 0:
            await interaction.response.send_message("引数を正しく入力してください")
            return

        if await self.aggregation_mng.is_exist(message_id):
            if interaction.channel is None:
                logger.warning("interaction.channel is None @remove_reaction")
                return

            view = Confirm()
            await interaction.response.send_message(
                f"ID : {message_id}のリアクション集計を終了し、削除しますか？",
                view=view,
            )
            await view.wait()
            if view.value is None:
                await interaction.followup.send("タイムアウトしました")
            elif view.value:
                await self.aggregation_mng.remove_aggregation(message_id)
                await interaction.followup.send(
                    f"ID : {message_id}は{interaction.user}により削除されました"
                )
                await self.change_delete_msg(interaction.channel.id, message_id)
            else:
                await interaction.followup.send(
                    f"ID : {message_id}の削除を中止しました"
                )
                notify_msg = await interaction.original_response()
                await c.delete_after(notify_msg)

        else:
            await interaction.response.send_message(
                f"ID : {message_id}はリアクション集計対象ではありません"
            )
            notify_msg = await interaction.original_response()
            await c.delete_after(notify_msg)

    @remove_reaction.error
    async def remove_reaction_error(
        self, interaction: discord.Interaction, error: Exception
    ):
        if isinstance(error, commands.CheckFailure):
            await interaction.response.send_message(
                "このコマンドを実行する権限がありません", ephemeral=True
            )
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        await interaction.channel.send(f"エラーが発生しました。{error}")

    @app_commands.command(name="remind_interval")
    @app_commands.check(app_has_bot_user)
    @app_commands.guild_only()
    @app_commands.describe(
        message_id_str="対象のリアクション集計のメッセージID",
        remind_interval_days="リマインドの間隔(日、1-7)",
    )
    async def remind_interval(
        self,
        interaction: discord.Interaction,
        message_id_str: str,
        remind_interval_days: app_commands.Range[
            int, MIN_REMIND_INTERVAL_DAYS, MAX_REMIND_INTERVAL_DAYS
        ],
    ):
        """リアクション集計のリマインド間隔を変更するコマンド"""
        if interaction.guild is None:
            return

        reaction = None
        if message_id_str.isdecimal():
            reaction = await self.aggregation_mng.get_aggregation(int(message_id_str))
        # 他サーバーの集計を変更できないようguild_idも照合する
        if reaction is None or reaction.guild_id != interaction.guild.id:
            await interaction.response.send_message(
                f"ID : {message_id_str}はリアクション集計対象ではありません",
                ephemeral=True,
            )
            return

        await self.aggregation_mng.set_value_to_remind_interval_days(
            reaction.message_id, remind_interval_days
        )
        if reaction.next_remind_at is not None:
            offset = await self.setting_mng.get_remind_hour_offset(reaction.guild_id)
            await self.aggregation_mng.set_value_to_next_remind_at(
                reaction.message_id,
                reschedule_with_new_interval(
                    reaction.next_remind_at,
                    reaction.remind_interval_days,
                    remind_interval_days,
                    discord.utils.utcnow(),
                    21 + offset,
                ),
            )
        await interaction.response.send_message(
            f"ID : {reaction.message_id}のリマインド間隔を{remind_interval_days}日に変更しました"
        )

    @remind_interval.error
    async def remind_interval_error(
        self, interaction: discord.Interaction, error: Exception
    ):
        if isinstance(error, commands.CheckFailure):
            await interaction.response.send_message(
                "このコマンドを実行する権限がありません", ephemeral=True
            )
            return
        logger.error(f"Error in remind_interval: {error}")
        if not interaction.response.is_done():
            await interaction.response.send_message(
                f"エラーが発生しました。{error}", ephemeral=True
            )

    @app_commands.command(name="add_role")
    @app_commands.check(app_has_bot_manager)
    @app_commands.guild_only()
    async def add_role(
        self,
        interaction: discord.Interaction,
        add_role: discord.Role,
        has_role: discord.Role,
    ):
        """特定の役職持ちに特定のリアクションを付与するコマンド

        Args:
            interaction (discord.Interaction): interaction
            add_role (discord.Role): 対象に付与する役職
            has_role (discord.Role): この役職を持っている人に付与する
        """

        target_members = [
            member for member in has_role.members if add_role not in member.roles
        ]

        if len(target_members) == 0:
            await interaction.response.send_message("対象者はいません")
            return

        await interaction.response.send_message(
            f"{len(target_members)}人に{add_role.name}を付与します",
        )

        msg = await interaction.original_response()

        if interaction.guild is None:
            logger.warning("guild is None @add_role")
            return

        for member in target_members:
            try:
                await member.add_roles(
                    add_role, reason=f"{interaction.guild.me}による自動付与"
                )
                msg = await interaction.followup.send(
                    f"{member.name}に{add_role.name}を付与しました", ephemeral=True
                )
                if msg is not None:
                    await c.delete_after(msg)
                await asyncio.sleep(0.3)
            except discord.Forbidden:
                msg = await interaction.followup.send(
                    f"{member.name}への{add_role}に失敗しました。権限不足です"
                )
                if msg is not None:
                    await c.delete_after(msg)
            except BaseException as e:
                msg = await interaction.followup.send(
                    f"{member.name}への{add_role}に失敗しました。{e}"
                )
                if msg is not None:
                    await c.delete_after(msg)

        await interaction.followup.send("付与が完了しました")

    @add_role.error
    async def add_role_error(self, interaction: discord.Interaction, error: Exception):
        if isinstance(error, commands.CheckFailure):
            await interaction.response.send_message(
                "このコマンドを実行する権限がありません", ephemeral=True
            )
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        await interaction.channel.send(f"エラーが発生しました。{error}")

    @app_commands.command(name="register_manage_role")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def register_manage_role(
        self,
        interaction: discord.Interaction,
        bot_manager: discord.Role,
        bot_user: discord.Role,
    ):
        """bot管理者とbot使用者を登録するコマンド、順番注意

        Args:
            interaction (discord.Interaction): interaction
            bot_manager (discord.Role): 沙雲の管理権限を持たせる役職
            bot_user (discord.Role): 沙雲の使用権限を持たせる役職
        """

        if interaction.guild is None:
            logger.warning("guild is None @sagumo_initialization")
            return

        if await self.setting_mng.is_exist(interaction.guild.id):
            await self.setting_mng.update_guild(
                guild_id=interaction.guild.id,
                bot_manager_id=bot_manager.id,
                bot_user_id=bot_user.id,
            )
            await interaction.response.send_message(
                f"{interaction.guild}のbot管理者に{bot_manager.mention}を、bot操作者に{bot_user.mention}に更新しました",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await self.setting_mng.register_guild(
                guild_id=interaction.guild.id,
                bot_manager_id=bot_manager.id,
                bot_user_id=bot_user.id,
            )
            await interaction.response.send_message(
                f"{interaction.guild}のbot管理者に{bot_manager.mention}を、bot操作者に{bot_user.mention}を登録しました",
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @register_manage_role.error
    async def register_manage_role_error(
        self, interaction: discord.Interaction, error: Exception
    ):
        if isinstance(error, commands.CheckFailure):
            await interaction.response.send_message(
                "このコマンドを実行する権限がありません", ephemeral=True
            )
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        await interaction.channel.send(f"エラーが発生しました。{error}")

    @app_commands.command(name="show_manage_role")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def show_manage_role(self, interaction: discord.Interaction):
        """bot管理者とbot使用者を表示するコマンド

        Args:
            interaction (discord.Interaction): interaction
        """
        if interaction.guild is None:
            logger.warning("guild is None @sagumo_initialization")
            return

        if guild_setting := await self.setting_mng.get_guild(interaction.guild.id):
            bot_manager = c.return_member_or_role(
                guild=interaction.guild, id=guild_setting.bot_manager_id
            )
            bot_user = c.return_member_or_role(
                guild=interaction.guild, id=guild_setting.bot_user_id
            )

            await interaction.response.send_message(
                f"{interaction.guild}のbot管理者は{bot_manager.mention}、bot操作者は{bot_user.mention}です",
                allowed_mentions=discord.AllowedMentions.none(),
            )

        else:
            await interaction.response.send_message(
                f"{interaction.guild}のbot管理者とbot操作者は登録されていません"
            )

    @show_manage_role.error
    async def show_manage_role_error(
        self, interaction: discord.Interaction, error: Exception
    ):
        if isinstance(error, commands.CheckFailure):
            await interaction.response.send_message(
                "このコマンドを実行する権限がありません", ephemeral=True
            )
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        await interaction.channel.send(f"エラーが発生しました。{error}")

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, reaction: discord.RawReactionActionEvent):
        """リアクションが追加されたときに、集計対象メッセージであれば+1する関数

        Args:
            reaction (discord.Reaction): reactionオブジェクト
        """
        if reaction.member is None or reaction.member.bot or reaction.guild_id is None:
            return
        if reaction_data := await self.aggregation_mng.get_aggregation(
            reaction.message_id
        ):
            message_id = reaction.message_id
            guild = self.bot.get_guild(reaction_data.guild_id)
            if guild is None:
                logger.warning("guild is None @on_raw_reaction_add")
                return

            reaction_data = await self.sanitize_reaction_targets(guild, reaction_data)
            if reaction_data is None:
                return

            member_role_ids = [role.id for role in reaction.member.roles]
            member_role_ids.append(reaction.user_id)
            channel = self.bot.get_channel(reaction.channel_id)
            if not isinstance(channel, discord.abc.Messageable):
                return
            message = await channel.fetch_message(message_id)

            if not isinstance(channel, discord.abc.Messageable):
                return

            if len(reaction_data.ping_id) == 0:
                pass
            elif len(set(reaction_data.ping_id) & set(member_role_ids)) == 0:
                # bot使用者からのmatteなら拒否しない
                if "matte" in reaction.emoji.name and c.has_bot_user(
                    self.bot.get_guild(reaction.guild_id), reaction.member
                ):
                    pass
                else:
                    try:
                        await message.remove_reaction(
                            str(reaction.emoji), reaction.member
                        )
                    except discord.Forbidden:
                        await channel.send("リアクションの除去に失敗しました.")
                    await channel.send(
                        f"{reaction.member.mention} 権限無しのリアクションは禁止です！"
                    )
                    return

            # messageについてるリアクションを、matteとそれ以外に分ける
            matte_reactions = 0
            other_reactions = 0

            for added_reaction in message.reactions:
                if isinstance(added_reaction.emoji, str):
                    added_reaction_name = added_reaction.emoji
                else:
                    added_reaction_name = added_reaction.emoji.name

                if "matte" in added_reaction_name:
                    matte_reactions += added_reaction.count
                else:
                    other_reactions += added_reaction.count

            if "matte" in reaction.emoji.name:
                message = await channel.fetch_message(reaction.message_id)
                await message.edit(content=message.content + "\n待ちます")

            await self.aggregation_mng.set_value_to_matte(
                message_id=message_id, val=matte_reactions
            )
            await self.aggregation_mng.set_value_to_sum(
                message_id=message_id, val=other_reactions
            )

            await self.judge_and_notice(message_id)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, reaction: discord.RawReactionActionEvent):
        """リアクションが除去されたときに、集計対象メッセージであれば-1する関数

        Args:
            reaction (discord.Reaction): reactionオブジェクト
        """
        if reaction.guild_id is None:
            return

        if reaction_data := await self.aggregation_mng.get_aggregation(
            reaction.message_id
        ):
            message_id = reaction.message_id
            guild = self.bot.get_guild(reaction_data.guild_id)
            channel = self.bot.get_channel(reaction.channel_id)
            if not isinstance(channel, discord.abc.Messageable):
                return
            message = await channel.fetch_message(message_id)

            if guild is None:
                logger.warning("guild is None @on_raw_reaction_remove")
                return

            reaction_data = await self.sanitize_reaction_targets(guild, reaction_data)
            if reaction_data is None:
                return

            remove_usr = guild.get_member(reaction.user_id)
            if remove_usr is None:
                logger.warning("remove_usr is None @on_raw_reaction_remove")
                return

            channel = self.bot.get_channel(reaction.channel_id)
            if not isinstance(channel, discord.abc.Messageable):
                logger.warning("channel is not TextChannel @on_raw_reaction_remove")
                return

            member_role_ids = [role.id for role in remove_usr.roles]
            member_role_ids.append(reaction.user_id)

            if len(reaction_data.ping_id) == 0:
                pass
            elif len(set(reaction_data.ping_id) & set(member_role_ids)) == 0:
                # bot使用者からのmatteならreturnしない
                if "matte" in reaction.emoji.name and c.has_bot_user(
                    self.bot.get_guild(reaction.guild_id), remove_usr
                ):
                    return

            # messageについてるリアクションを、matteとそれ以外に分ける
            matte_reactions = 0
            other_reactions = 0

            for added_reaction in message.reactions:
                if isinstance(added_reaction.emoji, str):
                    added_reaction_name = added_reaction.emoji
                else:
                    added_reaction_name = added_reaction.emoji.name

                if "matte" in added_reaction_name:
                    matte_reactions += added_reaction.count
                else:
                    other_reactions += added_reaction.count

            if "matte" in reaction.emoji.name:
                message = await channel.fetch_message(reaction.message_id)
                # message.contentから待ちますを削除する
                await message.edit(content=message.content.replace("\n待ちます", ""))

            await self.aggregation_mng.set_value_to_matte(
                message_id=message_id, val=matte_reactions
            )
            await self.aggregation_mng.set_value_to_sum(
                message_id=message_id, val=other_reactions
            )

            await self.judge_and_notice(message_id)

    async def delete_notified(self) -> None:
        """リアクション集計が終了してから3日以上たった時に削除する関数"""
        notified_aggregation = await self.aggregation_mng.get_notified_aggregation()

        if notified_aggregation is None:
            return

        now = discord.utils.utcnow()

        for reaction in notified_aggregation:
            if reaction.notified_at is None:
                continue
            elapsed_time = now - reaction.notified_at
            if elapsed_time.days >= 3:
                await self.aggregation_mng.remove_aggregation(reaction.message_id)
                await self.change_delete_msg(reaction.channel_id, reaction.message_id)

    async def remind(self) -> None:
        """リマインドを行う関数

        初回は集計作成から12時間後に送信し、以降は集計ごとに設定した間隔（既定3日）でギルド設定の時刻
        （既定21時、±1時間で調整可）に送る。
        """

        all_aggregation = await self.aggregation_mng.get_all_aggregation()

        if all_aggregation is None:
            return

        now = discord.utils.utcnow()

        for reaction in all_aggregation:
            if reaction.sum >= reaction.target_value:
                continue

            try:
                elapsed_time = now - reaction.created_at

                if reaction.next_remind_at is None:
                    if elapsed_time.total_seconds() < 12 * 3600:
                        continue
                    offset = await self.setting_mng.get_remind_hour_offset(
                        reaction.guild_id
                    )
                    # 送信直後の再送を防ぐため、直近21時ではなく間隔日数後を
                    # 基準にした直近21時を初回の次回予定とする
                    next_remind_at = calc_next_remind_at(
                        now + timedelta(days=reaction.remind_interval_days),
                        21 + offset,
                    )
                else:
                    if now < reaction.next_remind_at:
                        continue
                    # 2回目以降は直近hourの再計算をせず単純加算する
                    # （送信が予定時刻より遅れると繰り上がりで間隔が1日延びるため）
                    next_remind_at = reaction.next_remind_at + timedelta(
                        days=reaction.remind_interval_days
                    )

                await self.send_remind(reaction, next_remind_at, elapsed_time)
            except Exception:
                logger.exception(
                    f"リマインド処理に失敗しました。message_id={reaction.message_id} guild_id={reaction.guild_id}"
                )

    async def send_remind(
        self,
        reaction: ReactionParameter,
        next_remind_at: datetime,
        elapsed_time: timedelta,
    ) -> None:
        """リマインドを送信する関数

        Args:
            reaction (ReactionParameter): リアクション集計
        """
        channel = self.bot.get_channel(reaction.channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            logger.warning(
                f"channel is not TextChannel @send_remind guild_id={reaction.guild_id} channel_id={reaction.channel_id} message_id={reaction.message_id}"
            )
            return
        url = c.get_msg_url_from_reaction(reaction)
        guild = self.bot.get_guild(reaction.guild_id)
        if guild is None:
            logger.warning("guild is None @send_remind")
            return

        sanitized_reaction = await self.sanitize_reaction_targets(guild, reaction)
        if sanitized_reaction is None:
            return
        reaction = sanitized_reaction

        roles = [
            target
            for id in reaction.ping_id
            if (target := c.get_member_or_role(guild, id)) is not None
        ]
        if len(roles) == 0:
            roles_mention = "None"
            roles_name = "None"
        else:
            roles_mention = " ".join([member.mention for member in roles])
            roles_name = " ".join([member.name for member in roles])

        auth = guild.get_member(reaction.author_id)
        if auth is None:
            auth_name = "不明"
        else:
            auth_name = auth.name
        reaction_sum = reaction.sum
        reaction_cnt = reaction.target_value

        days = elapsed_time.days
        minutes, seconds = divmod(elapsed_time.seconds, 60)
        hours, minutes = divmod(minutes, 60)
        embed = discord.Embed(title="リマインドします")
        embed.add_field(
            name="詳細",
            value=f"ID : {reaction.message_id} by : {auth_name}\nprogress : {reaction_sum}/{reaction_cnt} [link.]({url})",
            inline=False,
        )
        embed.set_footer(
            text=f"対象 : {roles_name} 経過時間 : {days} days, {hours} hours {minutes} minutes"
        )
        if roles_mention != "None":
            await channel.send(f"{roles_mention}")
        try:
            await channel.send(embed=embed)
        except discord.Forbidden:
            logger.warning(
                f"Forbidden @send_remind guild_id : {reaction.guild_id} channel_id : {reaction.channel_id} message_id : {reaction.message_id}"
            )
            return
        await self.aggregation_mng.set_value_to_next_remind_at(
            reaction.message_id, next_remind_at
        )
        await asyncio.sleep(0.3)

    async def delete_expired_aggregation(self) -> None:
        """14日前から集計してる集計を削除する関数"""
        all_aggregation = await self.aggregation_mng.get_all_aggregation()

        if all_aggregation is None:
            return

        now = discord.utils.utcnow()

        for reaction in all_aggregation:
            elapsed_time = now - reaction.created_at
            if elapsed_time.days >= 14:
                await self.aggregation_mng.remove_aggregation(reaction.message_id)
                await self.change_delete_msg(reaction.channel_id, reaction.message_id)

    @tasks.loop(minutes=1.0)
    async def reaction_reminder(self) -> None:
        await self.delete_notified()
        await self.remind()

    @reaction_reminder.before_loop
    async def before_printer(self):
        print("reaction waiting...")
        await self.bot.wait_until_ready()
        # create_table系はここに一本化する（on_ready側と並行実行するとALTER TABLEが競合するため）
        await self.aggregation_mng.create_table()
        await self.setting_mng.create_table()
        await self.dm_notification_mng.create_table()

    @reaction_reminder.error
    async def error(self, error) -> None:
        logger.warning(error)


async def setup(bot):
    await bot.add_cog(ReactionAggregator(bot))
