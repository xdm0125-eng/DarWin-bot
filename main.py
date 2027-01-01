import aiohttp
import asyncio
import io
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands

# ==========================================
# DATABASE (WAL + ASYNC LOCK)
# ==========================================

DB_PATH = os.getenv("DARWIN_DB_PATH", "darwin.db")
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("PRAGMA journal_mode=WAL;")
db.execute("PRAGMA synchronous=NORMAL;")
db.execute("PRAGMA foreign_keys=ON;")

db.execute("""
CREATE TABLE IF NOT EXISTS mod_roles (
    guild_id INTEGER,
    role_id INTEGER,
    PRIMARY KEY (guild_id, role_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    user_id INTEGER,
    moderator_id INTEGER,
    reason TEXT
)
""")

# LEVELING TABLES
db.execute("""
CREATE TABLE IF NOT EXISTS level_settings (
    guild_id INTEGER PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    xp_min INTEGER NOT NULL DEFAULT 15,
    xp_max INTEGER NOT NULL DEFAULT 25,
    cooldown INTEGER NOT NULL DEFAULT 60,
    daily_xp_limit INTEGER NOT NULL DEFAULT 0,
    global_multiplier REAL NOT NULL DEFAULT 1.0,
    temp_multiplier REAL NOT NULL DEFAULT 1.0,
    temp_multiplier_until REAL NOT NULL DEFAULT 0.0,
    double_xp_until REAL NOT NULL DEFAULT 0.0,
    levelup_enabled INTEGER NOT NULL DEFAULT 1,
    levelup_mode TEXT NOT NULL DEFAULT 'current',
    levelup_channel_id INTEGER,
    reward_channel_id INTEGER,
    reward_mode TEXT NOT NULL DEFAULT 'keep',
    reward_message TEXT NOT NULL DEFAULT '🖤 {mention} unlocked **{reward}** at Level **{level}**!',
    timezone TEXT NOT NULL DEFAULT 'Europe/Paris',
    msg_title TEXT NOT NULL DEFAULT 'LEVEL UP DETECTED',
    msg_description TEXT NOT NULL DEFAULT 'Congratulations {mention}!\nYou have reached level **{level}**.\nYour progression continues. Your next objective is level **{next_level}**.\nReward: {reward}',
    msg_color INTEGER NOT NULL DEFAULT 13112862,
    msg_footer TEXT NOT NULL DEFAULT 'DarWin • Death Note Leveling',
    msg_thumbnail TEXT,
    msg_image TEXT
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS user_levels (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    xp INTEGER NOT NULL DEFAULT 0,
    level INTEGER NOT NULL DEFAULT 0,
    total_messages INTEGER NOT NULL DEFAULT 0,
    last_xp_time REAL NOT NULL DEFAULT 0.0,
    last_message_hash TEXT NOT NULL DEFAULT '',
    repeat_count INTEGER NOT NULL DEFAULT 0,
    daily_xp INTEGER NOT NULL DEFAULT 0,
    daily_key TEXT NOT NULL DEFAULT '',
    weekly_xp INTEGER NOT NULL DEFAULT 0,
    weekly_key TEXT NOT NULL DEFAULT '',
    xp_disabled INTEGER NOT NULL DEFAULT 0,
    booster_multiplier REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS level_rewards (
    guild_id INTEGER NOT NULL,
    level INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (guild_id, level)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS level_channel_mult (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    multiplier REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (guild_id, channel_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS level_role_mult (
    guild_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    multiplier REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (guild_id, role_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS level_ignored_channels (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, channel_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS level_ignored_roles (
    guild_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, role_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS level_custom_messages (
    guild_id INTEGER NOT NULL,
    level INTEGER NOT NULL,
    title TEXT,
    description TEXT,
    color INTEGER,
    footer TEXT,
    thumbnail TEXT,
    image TEXT,
    PRIMARY KEY (guild_id, level)
)
""")
db.commit()

DB_LOCK = asyncio.Lock()


async def db_execute(query: str, params: tuple = ()):
    async with DB_LOCK:
        def _run():
            cur = db.execute(query, params)
            db.commit()
            return cur
        return await asyncio.to_thread(_run)


async def db_fetchone(query: str, params: tuple = ()):
    async with DB_LOCK:
        def _run():
            return db.execute(query, params).fetchone()
        return await asyncio.to_thread(_run)


async def db_fetchall(query: str, params: tuple = ()):
    async with DB_LOCK:
        def _run():
            return db.execute(query, params).fetchall()
        return await asyncio.to_thread(_run)


# ==========================================
# BOT CONFIGURATION
# ==========================================

intents = discord.Intents.default()
intents.members = True
intents.message_content = True


class DarWinBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix="D",
            intents=intents,
            help_command=None,
            case_insensitive=True,
        )

    async def setup_hook(self):
        guild_id = os.getenv("DEV_GUILD_ID")
        if guild_id and guild_id.isdigit():
            guild = discord.Object(id=int(guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()


bot = DarWinBot()

# ==========================================
# DESIGN & SHARED HELPERS
# ==========================================

DARK_COLOR = discord.Color.from_rgb(15, 15, 18)
CRIMSON_COLOR = discord.Color.from_rgb(200, 30, 30)
MOD_COLOR = discord.Color.from_rgb(35, 35, 45)
FOOTER = "DarWin • Official System"
DN_FOOTER = "DarWin • Kira's Ledger"


def dark_embed(title: str, description: str, color: discord.Color = DARK_COLOR, footer: str = FOOTER) -> discord.Embed:
    e = discord.Embed(title=title[:256], description=description[:4000], color=color)
    e.set_footer(text=footer)
    return e


def embed(title: str, description: str) -> discord.Embed:
    e = discord.Embed(title=f"🖤 {title}"[:256], description=description[:4000], color=MOD_COLOR)
    e.set_footer(text="DarWin • Moderation System")
    return e


async def delete_command(ctx: commands.Context):
    try:
        if ctx.message:
            await ctx.message.delete()
    except (discord.Forbidden, discord.HTTPException):
        pass


async def can_moderate(member: discord.Member) -> bool:
    if member.guild_permissions.administrator:
        return True
    rows = await db_fetchall(
        "SELECT role_id FROM mod_roles WHERE guild_id = ?",
        (member.guild.id,),
    )
    allowed = {row[0] for row in rows}
    return any(role.id in allowed for role in member.roles)


async def check_mod(ctx: commands.Context) -> bool:
    if not ctx.guild or not isinstance(ctx.author, discord.Member):
        return False
    if not await can_moderate(ctx.author):
        await ctx.reply(
            embed=embed("Access denied", "❌ You don't have permission to use this command."),
            mention_author=False,
        )
        return False
    return True


async def check_mod_interaction(interaction: discord.Interaction) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    if await can_moderate(interaction.user):
        return True
    await interaction.response.send_message(
        "❌ Administrator or authorized moderator role required.",
        ephemeral=True,
    )
    return False


def valid_target(ctx: commands.Context, member: discord.Member) -> bool:
    if member.id == ctx.author.id:
        return False
    if member.id == ctx.guild.owner_id:
        return False
    if member.top_role >= ctx.author.top_role and ctx.author.id != ctx.guild.owner_id:
        return False
    if ctx.guild.me and member.top_role >= ctx.guild.me.top_role:
        return False
    return True


def is_valid_https_url(url: Optional[str]) -> bool:
    if not url:
        return False
    return bool(re.fullmatch(r"https://[^\s<>\"']+", url.strip()))


# ==========================================
# LEVELING MATH & TIME HELPERS
# ==========================================

def xp_for_level(level: int) -> int:
    """Progressive XP needed to reach `level` from 0."""
    if level <= 0:
        return 0
    return int(5 * (level ** 2) + 50 * level + 100)


def total_xp_for_level(level: int) -> int:
    """Cumulative XP required to reach `level`."""
    return sum(xp_for_level(i) for i in range(1, level + 1))


def level_from_xp(xp: int) -> int:
    level = 0
    while total_xp_for_level(level + 1) <= xp:
        level += 1
        if level > 500:
            break
    return level


def progress_bar(current: int, needed: int, length: int = 10) -> str:
    if needed <= 0:
        pct = 100
    else:
        pct = max(0, min(100, int((current / needed) * 100)))
    filled = int((pct / 100) * length)
    return f"{'█' * filled}{'░' * (length - filled)} {pct}%"


def get_tz(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo("Europe/Paris")


def get_period_keys(tz_name: str) -> tuple[str, str]:
    tz = get_tz(tz_name)
    now = datetime.now(tz)
    daily_key = now.strftime("%Y-%m-%d")
    monday = now - timedelta(days=now.weekday())
    weekly_key = monday.strftime("%Y-W%W")
    return daily_key, weekly_key


async def get_guild_settings(guild_id: int) -> dict:
    row = await db_fetchone("SELECT * FROM level_settings WHERE guild_id = ?", (guild_id,))
    if not row:
        await db_execute("INSERT OR IGNORE INTO level_settings (guild_id) VALUES (?)", (guild_id,))
        row = await db_fetchone("SELECT * FROM level_settings WHERE guild_id = ?", (guild_id,))
    cols = [d[0] for d in db.execute("SELECT * FROM level_settings LIMIT 0").description]
    return dict(zip(cols, row))


async def ensure_user_level(guild_id: int, user_id: int, tz_name: str) -> dict:
    daily_key, weekly_key = get_period_keys(tz_name)
    row = await db_fetchone(
        "SELECT * FROM user_levels WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id),
    )
    if not row:
        await db_execute(
            """
            INSERT INTO user_levels (guild_id, user_id, daily_key, weekly_key)
            VALUES (?, ?, ?, ?)
            """,
            (guild_id, user_id, daily_key, weekly_key),
        )
        row = await db_fetchone(
            "SELECT * FROM user_levels WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
    cols = [d[0] for d in db.execute("SELECT * FROM user_levels LIMIT 0").description]
    data = dict(zip(cols, row))

    updates = []
    params = []
    if data["daily_key"] != daily_key:
        data["daily_xp"] = 0
        data["daily_key"] = daily_key
        updates.extend(["daily_xp = 0", "daily_key = ?"])
        params.append(daily_key)
    if data["weekly_key"] != weekly_key:
        data["weekly_xp"] = 0
        data["weekly_key"] = weekly_key
        updates.extend(["weekly_xp = 0", "weekly_key = ?"])
        params.append(weekly_key)
    if updates:
        params.extend([guild_id, user_id])
        await db_execute(
            f"UPDATE user_levels SET {', '.join(updates)} WHERE guild_id = ? AND user_id = ?",
            tuple(params),
        )
    return data


def format_placeholders(template: str, member: discord.Member, level: int, xp: int, reward_text: str) -> str:
    replacements = {
        "{user}": member.name,
        "{username}": member.display_name,
        "{mention}": member.mention,
        "{level}": str(level),
        "{xp}": str(xp),
        "{next_level}": str(level + 1),
        "{server}": member.guild.name,
        "{reward}": reward_text,
    }
    out = template
    for k, v in replacements.items():
        out = out.replace(k, v)
    return out


async def sync_reward_roles(member: discord.Member, new_level: int, settings: dict) -> list[discord.Role]:
    guild = member.guild
    me = guild.me
    if not me or not me.guild_permissions.manage_roles:
        return []

    rows = await db_fetchall(
        "SELECT level, role_id, label FROM level_rewards WHERE guild_id = ? ORDER BY level ASC",
        (guild.id,),
    )
    if not rows:
        return []

    eligible = [(lvl, role_id, label) for lvl, role_id, label in rows if lvl <= new_level]
    if not eligible:
        return []

    awarded: list[discord.Role] = []
    reward_mode = settings.get("reward_mode", "keep")

    if reward_mode == "replace":
        _, highest_role_id, _ = eligible[-1]
        target_role = guild.get_role(highest_role_id)
        roles_to_remove = []
        for _, r_id, _ in rows:
            if r_id != highest_role_id:
                r = guild.get_role(r_id)
                if r and r in member.roles and r < me.top_role:
                    roles_to_remove.append(r)
        if roles_to_remove:
            try:
                await member.remove_roles(*roles_to_remove, reason="DarWin Leveling: replace previous reward roles")
            except (discord.Forbidden, discord.HTTPException):
                pass
        if target_role and target_role not in member.roles and target_role < me.top_role:
            try:
                await member.add_roles(target_role, reason=f"DarWin Leveling: reached level {new_level}")
                awarded.append(target_role)
            except (discord.Forbidden, discord.HTTPException):
                pass
    else:
        for _, r_id, _ in eligible:
            role = guild.get_role(r_id)
            if role and role not in member.roles and role < me.top_role:
                try:
                    await member.add_roles(role, reason=f"DarWin Leveling: reached level {new_level}")
                    awarded.append(role)
                except (discord.Forbidden, discord.HTTPException):
                    pass

    return awarded


async def send_levelup_announcement(member: discord.Member, new_level: int, total_xp: int, source_channel: discord.TextChannel, awarded_roles: list[discord.Role]):
    settings = await get_guild_settings(member.guild.id)
    if not settings["levelup_enabled"]:
        return

    custom = await db_fetchone(
        "SELECT * FROM level_custom_messages WHERE guild_id = ? AND level = ?",
        (member.guild.id, new_level),
    )

    reward_text = ", ".join(r.mention for r in awarded_roles) if awarded_roles else "None"
    if custom:
        _, _, c_title, c_desc, c_color, c_footer, c_thumb, c_img = custom
        title = c_title or settings["msg_title"]
        desc = c_desc or settings["msg_description"]
        color = discord.Color(c_color) if c_color is not None else CRIMSON_COLOR
        footer = c_footer or settings["msg_footer"]
        thumb = c_thumb or settings["msg_thumbnail"]
        img = c_img or settings["msg_image"]
    else:
        title = settings["msg_title"]
        desc = settings["msg_description"]
        color = discord.Color(settings["msg_color"]) if settings["msg_color"] is not None else CRIMSON_COLOR
        footer = settings["msg_footer"]
        thumb = settings["msg_thumbnail"]
        img = settings["msg_image"]

    emb = discord.Embed(
        title=format_placeholders(title, member, new_level, total_xp, reward_text)[:256],
        description=format_placeholders(desc, member, new_level, total_xp, reward_text)[:4000],
        color=color,
    )
    emb.set_footer(text=format_placeholders(footer, member, new_level, total_xp, reward_text)[:2048])
    if is_valid_https_url(thumb):
        emb.set_thumbnail(url=thumb)
    if is_valid_https_url(img):
        emb.set_image(url=img)

    target_channel = source_channel
    if settings["levelup_mode"] == "channel" and settings["levelup_channel_id"]:
        ch = member.guild.get_channel(settings["levelup_channel_id"])
        if isinstance(ch, discord.TextChannel):
            target_channel = ch

    try:
        await target_channel.send(content=member.mention, embed=emb)
    except (discord.Forbidden, discord.HTTPException):
        pass

    if awarded_roles and settings["reward_channel_id"]:
        rch = member.guild.get_channel(settings["reward_channel_id"])
        if isinstance(rch, discord.TextChannel):
            reward_msg = format_placeholders(
                settings["reward_message"],
                member,
                new_level,
                total_xp,
                reward_text,
            )
            try:
                await rch.send(embed=dark_embed("⚖️ REWARD UNLOCKED", reward_msg, CRIMSON_COLOR, DN_FOOTER))
            except (discord.Forbidden, discord.HTTPException):
                pass


async def apply_xp_delta(member: discord.Member, delta_xp: int, channel: Optional[discord.TextChannel] = None, track_periods: bool = True, announce: bool = True):
    settings = await get_guild_settings(member.guild.id)
    user_data = await ensure_user_level(member.guild.id, member.id, settings["timezone"])

    new_xp = max(0, user_data["xp"] + delta_xp)
    old_level = user_data["level"]
    new_level = level_from_xp(new_xp)

    new_daily = user_data["daily_xp"]
    new_weekly = user_data["weekly_xp"]
    if track_periods and delta_xp > 0:
        new_daily += delta_xp
        new_weekly += delta_xp

    await db_execute(
        """
        UPDATE user_levels
        SET xp = ?, level = ?, daily_xp = ?, weekly_xp = ?
        WHERE guild_id = ? AND user_id = ?
        """,
        (new_xp, new_level, new_daily, new_weekly, member.guild.id, member.id),
    )

    awarded_roles: list[discord.Role] = []
    if new_level > old_level:
        awarded_roles = await sync_reward_roles(member, new_level, settings)
        if announce and channel:
            await send_levelup_announcement(member, new_level, new_xp, channel, awarded_roles)

    return new_xp, old_level, new_level, awarded_roles

@bot.command(name="levelchannel")
async def levelchannel_cmd(ctx: commands.Context, channel: discord.TextChannel = None):
    if not await check_mod(ctx):
        return
    await get_guild_settings(ctx.guild.id)

    if channel is None:
        await db_execute(
            "UPDATE level_settings SET levelup_mode = 'current', levelup_channel_id = NULL WHERE guild_id = ?",
            (ctx.guild.id,),
        )
        return await ctx.reply(
            embed=dark_embed(
                "Level-Up Channel Reset",
                "Les messages de level-up seront envoyés dans le **salon actuel**.",
                CRIMSON_COLOR,
                DN_FOOTER,
            ),
            mention_author=False,
        )

    await db_execute(
        "UPDATE level_settings SET levelup_mode = 'channel', levelup_channel_id = ? WHERE guild_id = ?",
        (channel.id, ctx.guild.id),
    )
    await ctx.reply(
        embed=dark_embed(
            "Level-Up Channel Set",
            f"Les messages de level-up seront désormais envoyés dans {channel.mention}.",
            CRIMSON_COLOR,
            DN_FOOTER,
        ),
        mention_author=False,
    )


@bot.tree.command(name="levelchannel", description="Admin: définir le salon des messages de level-up")
async def slash_levelchannel(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
    if not await check_mod_interaction(interaction):
        return
    await get_guild_settings(interaction.guild.id)

    if channel is None:
        await db_execute(
            "UPDATE level_settings SET levelup_mode = 'current', levelup_channel_id = NULL WHERE guild_id = ?",
            (interaction.guild.id,),
        )
        return await interaction.response.send_message(
            embed=dark_embed(
                "Level-Up Channel Reset",
                "Les messages de level-up seront envoyés dans le **salon actuel**.",
                CRIMSON_COLOR,
                DN_FOOTER,
            ),
            ephemeral=True,
        )

    await db_execute(
        "UPDATE level_settings SET levelup_mode = 'channel', levelup_channel_id = ? WHERE guild_id = ?",
        (channel.id, interaction.guild.id),
    )
    await interaction.response.send_message(
        embed=dark_embed(
            "Level-Up Channel Set",
            f"Les messages de level-up seront désormais envoyés dans {channel.mention}.",
            CRIMSON_COLOR,
            DN_FOOTER,
        ),
        ephemeral=True,
    )

# ==========================================
# SAY COMMAND
# ==========================================

@bot.command(name="say")
async def say(ctx: commands.Context, *, message: str = None):
    if not await check_mod(ctx):
        return
    if not message:
        return await ctx.reply(embed=dark_embed("Usage", "`Dsay Your message here`"))
    await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())
    await delete_command(ctx)


# ==========================================
# CUSTOM EMBED COMMAND
# ==========================================

@bot.command(name="embedmsg", aliases=["embed"])
async def embedmsg(ctx: commands.Context, *, content: str = None):
    if not await check_mod(ctx):
        return
    if not content:
        return await ctx.reply(embed=dark_embed("Usage", "`Dembed Title | Description | #5865F2 | ThumbnailURL`"))

    parts = [p.strip() for p in content.split("|", 3)]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return await ctx.reply(embed=dark_embed("Invalid format", "Please provide a title and description."))

    title, description = parts[0], parts[1]
    color = DARK_COLOR
    if len(parts) >= 3 and parts[2]:
        hex_color = parts[2].lstrip("#")
        if not re.fullmatch(r"[0-9a-fA-F]{6}", hex_color):
            return await ctx.reply(embed=dark_embed("Invalid color", "Use a HEX color like `#5865F2`."))
        color = discord.Color(int(hex_color, 16))

    result = discord.Embed(title=title[:256], description=description[:4000], color=color)
    if len(parts) == 4 and is_valid_https_url(parts[3]):
        result.set_thumbnail(url=parts[3])
    result.set_footer(text=FOOTER)

    await ctx.send(embed=result)
    await delete_command(ctx)


# ==========================================
# TICKET SYSTEM
# ==========================================

class TicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close Ticket",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="darwin:close_ticket",
    )
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        ch = interaction.channel
        if not isinstance(ch, discord.TextChannel) or not ch.topic or not ch.topic.startswith("DarWin Ticket:"):
            return await interaction.response.send_message("This is not a DarWin ticket.", ephemeral=True)
        if not (
            isinstance(interaction.user, discord.Member)
            and (interaction.user.guild_permissions.manage_channels or ch.topic.endswith(str(interaction.user.id)))
        ):
            return await interaction.response.send_message("You cannot close this ticket.", ephemeral=True)

        await interaction.response.send_message("🔒 This ticket will be closed in 3 seconds.")
        await asyncio.sleep(3)
        try:
            await ch.delete()
        except discord.HTTPException:
            pass


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Create a Ticket",
        emoji="🎫",
        style=discord.ButtonStyle.secondary,
        custom_id="darwin:create_ticket",
    )
    async def create_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        user = interaction.user
        if not guild or not isinstance(user, discord.Member):
            return

        existing = discord.utils.find(
            lambda c: isinstance(c, discord.TextChannel) and c.topic == f"DarWin Ticket:{user.id}",
            guild.text_channels,
        )
        if existing:
            return await interaction.response.send_message(f"You already have a ticket: {existing.mention}", ephemeral=True)

        category = discord.utils.get(guild.categories, name="🎫 TICKETS")
        if category is None:
            category = await guild.create_category("🎫 TICKETS")

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            user: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True, read_message_history=True
            ),
        }

        channel = await guild.create_text_channel(
            name=f"ticket-{user.name.lower().replace(' ', '-')}"[:90],
            category=category,
            overwrites=overwrites,
            topic=f"DarWin Ticket:{user.id}",
        )

        await channel.send(
            content=user.mention,
            embed=dark_embed(
                "Support Center",
                f"Welcome {user.mention}!\n\nPlease describe your issue. A staff member will assist you shortly.\n\nUse the button below when you want to close this ticket.",
            ),
            view=TicketControlView(),
        )
        await interaction.response.send_message(f"Your ticket has been created: {channel.mention}", ephemeral=True)


bot.add_view(TicketPanelView())
bot.add_view(TicketControlView())


@bot.command(name="ticketpanel")
async def ticketpanel(ctx: commands.Context, channel: discord.TextChannel = None):
    if not await check_mod(ctx):
        return
    if channel is None:
        return await ctx.reply(embed=dark_embed("Usage", "`Dticketpanel #channel`"))

    await channel.send(
        embed=dark_embed(
            "DarWin • Support Center",
            "Need help? Open a private support ticket below.\n\nOur staff will assist you as soon as possible.",
        ),
        view=TicketPanelView(),
    )
    await ctx.reply(embed=dark_embed("Ticket Panel Created", f"Your ticket panel was sent to {channel.mention}."))


# ==========================================
# GIVEAWAY SYSTEM
# ==========================================

def parse_duration(value: str) -> Optional[int]:
    match = re.fullmatch(r"(\d+)(s|m|h|d)", value.lower())
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2)
    seconds = amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    if amount < 1 or seconds > 30 * 86400:
        return None
    return seconds


class GiveawayView(discord.ui.View):
    def __init__(self, duration: int, winners_count: int, prize: str, emoji: str):
        super().__init__(timeout=duration)
        self.entries: set[int] = set()
        self.lock = asyncio.Lock()
        self.winners_count = winners_count
        self.prize = prize
        self.message: Optional[discord.Message] = None
        self.channel: Optional[discord.TextChannel] = None

        button = discord.ui.Button(label="Enter Giveaway", emoji=emoji, style=discord.ButtonStyle.secondary)
        button.callback = self.enter
        self.add_item(button)

    async def enter(self, interaction: discord.Interaction):
        user_id = interaction.user.id
        async with self.lock:
            if user_id in self.entries:
                self.entries.remove(user_id)
                msg = "You have left the giveaway."
            else:
                self.entries.add(user_id)
                msg = "🎉 You successfully entered the giveaway!"
        await interaction.response.send_message(msg, ephemeral=True)

    async def on_timeout(self):
        if self.message is None or self.channel is None:
            return
        self.stop()
        for item in self.children:
            item.disabled = True
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass

        async with self.lock:
            entries_snapshot = list(self.entries)

        if not entries_snapshot:
            try:
                await self.channel.send(
                    embed=dark_embed("Giveaway Ended", f"**Prize:** {self.prize}\n\nNo participants entered.")
                )
            except discord.HTTPException:
                pass
            return

        winners = random.sample(entries_snapshot, min(self.winners_count, len(entries_snapshot)))
        mentions = ", ".join(f"<@{uid}>" for uid in winners)
        try:
            await self.channel.send(
                embed=dark_embed("🎉 Giveaway Ended", f"**Prize:** {self.prize}\n\n**Winner(s):** {mentions}")
            )
        except discord.HTTPException:
            pass


@bot.command(name="giveaway")
async def giveaway(
    ctx: commands.Context,
    channel: discord.TextChannel = None,
    duration: str = None,
    winners: int = 1,
    emoji: str = "🎉",
    *,
    details: str = None,
):
    if not await check_mod(ctx):
        return
    if not channel or not duration or not details:
        return await ctx.reply(
            embed=dark_embed(
                "Giveaway Usage",
                "`Dgiveaway #channel 1h 1 🎉 | Title | Description | ThumbnailURL`",
            )
        )
    seconds = parse_duration(duration)
    if seconds is None:
        return await ctx.reply(embed=dark_embed("Invalid duration", "Use `30m`, `1h`, `2d` (max 30 days)."))
    if winners < 1 or winners > 20:
        return await ctx.reply(embed=dark_embed("Invalid winners", "Choose between 1 and 20 winners."))

    parts = [p.strip() for p in details.split("|", 2)]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return await ctx.reply(embed=dark_embed("Invalid giveaway", "Provide a title and description."))

    title, description = parts[0], parts[1]
    thumbnail = parts[2] if len(parts) == 3 else None

    giveaway_embed = discord.Embed(
        title=title[:256],
        description=(
            f"{description[:3000]}\n\n"
            f"**Prize:** {title}\n"
            f"**Winners:** {winners}\n"
            f"**Hosted by:** {ctx.author.mention}\n"
            f"**Duration:** {duration}"
        ),
        color=DARK_COLOR,
    )
    if is_valid_https_url(thumbnail):
        giveaway_embed.set_thumbnail(url=thumbnail)
    giveaway_embed.set_footer(text="DarWin • Giveaway System")

    view = GiveawayView(seconds, winners, title, emoji)
    view.channel = channel
    view.message = await channel.send(embed=giveaway_embed, view=view)
    await ctx.reply(embed=dark_embed("Giveaway Created", f"Published in {channel.mention}."))
    await delete_command(ctx)


# ==========================================
# MODERATION COMMANDS
# ==========================================

class RoleSetup(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Select moderator roles",
        min_values=0,
        max_values=5,
    )
    async def select_roles(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "❌ Administrator permission required.",
                ephemeral=True,
            )
            return

        guild_id = interaction.guild.id
        await db_execute("DELETE FROM mod_roles WHERE guild_id = ?", (guild_id,))
        for role in select.values:
            await db_execute(
                "INSERT INTO mod_roles (guild_id, role_id) VALUES (?, ?)",
                (guild_id, role.id),
            )

        await interaction.response.send_message(
            embed=embed(
                "Permissions updated",
                "✅ Authorized moderator roles:\n"
                + ("\n".join(role.mention for role in select.values) if select.values else "None."),
            ),
            ephemeral=True,
        )

@bot.command(name="setup")
async def setup_cmd(ctx: commands.Context):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.reply(embed=embed("Access denied", "Administrator permission required."))
    await ctx.send(embed=embed("DarWin • Permission Center", "Select roles allowed to use moderation commands."), view=RoleSetup())


@bot.command(name="role")
async def role_cmd(ctx: commands.Context, member: discord.Member = None, role: discord.Role = None):
    if not await check_mod(ctx):
        return
    if not member or not role:
        return await ctx.reply(embed=embed("Usage", "`Drole @member @role`"))
    if not valid_target(ctx, member) or role >= ctx.guild.me.top_role or role.is_default():
        return await ctx.reply(embed=embed("Error", "❌ Invalid target or role hierarchy."))

    dangerous = (
        role.permissions.administrator
        or role.permissions.manage_guild
        or role.permissions.manage_roles
        or role.permissions.ban_members
        or role.permissions.kick_members
    )
    if dangerous:
        return await ctx.reply(embed=embed("Error", "❌ Restricted permissions."))

    try:
        await member.add_roles(role, reason=f"Assigned by {ctx.author}")
    except discord.Forbidden:
        return await ctx.reply(embed=embed("Error", "❌ Missing permissions to assign this role."))

    await ctx.reply(embed=embed("Role assigned", f"👤 {member.mention}\n🎭 {role.mention}\n🛡️ {ctx.author.mention}"))


@bot.command(name="ban")
async def ban_cmd(ctx: commands.Context, member: discord.Member = None, *, reason: str = "No reason provided"):
    if not await check_mod(ctx):
        return
    if not member:
        return await ctx.reply(embed=embed("Usage", "`Dban @member reason`"))
    if not valid_target(ctx, member):
        return await ctx.reply(embed=embed("Error", "❌ Invalid target."))
    try:
        await member.ban(reason=reason)
    except discord.Forbidden:
        return await ctx.reply(embed=embed("Error", "❌ Missing permissions to ban."))
    await ctx.reply(embed=embed("Member banned", f"👤 {member.mention}\n📝 {reason}\n🛡️ {ctx.author.mention}"))


@bot.command(name="kick")
async def kick_cmd(ctx: commands.Context, member: discord.Member = None, *, reason: str = "No reason provided"):
    if not await check_mod(ctx):
        return
    if not member:
        return await ctx.reply(embed=embed("Usage", "`Dkick @member reason`"))
    if not valid_target(ctx, member):
        return await ctx.reply(embed=embed("Error", "❌ Invalid target."))
    try:
        await member.kick(reason=reason)
    except discord.Forbidden:
        return await ctx.reply(embed=embed("Error", "❌ Missing permissions to kick."))
    await ctx.reply(embed=embed("Member kicked", f"👤 {member.mention}\n📝 {reason}\n🛡️ {ctx.author.mention}"))


@bot.command(name="mute")
async def mute_cmd(ctx: commands.Context, member: discord.Member = None, duration: str = None, *, reason: str = "No reason provided"):
    if not await check_mod(ctx):
        return
    if not member or not duration:
        return await ctx.reply(embed=embed("Usage", "`Dmute @member 10m reason`"))
    if not valid_target(ctx, member):
        return await ctx.reply(embed=embed("Error", "❌ Invalid target."))
    match = re.fullmatch(r"(\d+)(m|h|d)", duration.lower())
    if not match:
        return await ctx.reply(embed=embed("Invalid duration", "Use `10m`, `2h` or `3d`."))
    seconds = int(match.group(1)) * {"m": 60, "h": 3600, "d": 86400}[match.group(2)]
    if seconds < 60 or seconds > 28 * 86400:
        return await ctx.reply(embed=embed("Invalid duration", "Max timeout is 28 days."))
    try:
        await member.timeout(timedelta(seconds=seconds), reason=reason)
    except discord.Forbidden:
        return await ctx.reply(embed=embed("Error", "❌ Missing permissions to timeout."))
    await ctx.reply(embed=embed("Member timed out", f"👤 {member.mention}\n⏱️ {duration}\n📝 {reason}\n🛡️ {ctx.author.mention}"))


@bot.command(name="warn")
async def warn_cmd(ctx: commands.Context, member: discord.Member = None, *, reason: str = "No reason provided"):
    if not await check_mod(ctx):
        return
    if not member:
        return await ctx.reply(embed=embed("Usage", "`Dwarn @member reason`"))
    if not valid_target(ctx, member):
        return await ctx.reply(embed=embed("Error", "❌ Invalid target."))

    await db_execute(
        "INSERT INTO warnings (guild_id, user_id, moderator_id, reason) VALUES (?, ?, ?, ?)",
        (ctx.guild.id, member.id, ctx.author.id, reason),
    )
    row = await db_fetchone(
        "SELECT COUNT(*) FROM warnings WHERE guild_id = ? AND user_id = ?",
        (ctx.guild.id, member.id),
    )
    count = row[0] if row else 1
    await ctx.reply(embed=embed("Warning issued", f"👤 {member.mention}\n📝 {reason}\n⚠️ Total: {count}\n🛡️ {ctx.author.mention}"))


@bot.command(name="steal")
async def steal_cmd(ctx: commands.Context, *, args: str = ""):
    if not await check_mod(ctx):
        return
    if not ctx.guild or not ctx.guild.me or not ctx.guild.me.guild_permissions.manage_emojis_and_stickers:
        return await ctx.reply(
            embed=dark_embed(
                "Missing Permission",
                "I need **Manage Expressions / Emojis & Stickers** to do that.",
                DARK_COLOR,
                FOOTER,
            ),
            mention_author=False,
        )

    ref_msg = None
    if ctx.message.reference:
        if isinstance(ctx.message.reference.resolved, discord.Message):
            ref_msg = ctx.message.reference.resolved
        elif ctx.message.reference.message_id:
            try:
                ref_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                ref_msg = None

    search_text = f"{args} {ref_msg.content if ref_msg else ''}"
    matches = re.findall(r"<(a?):([a-zA-Z0-9_]+):(\d+)>", search_text)
    unique_matches = list(dict.fromkeys(matches))

    added_emojis = []
    failed_emojis = []

    if unique_matches:
        async with aiohttp.ClientSession() as session:
            for animated_flag, emoji_name, emoji_id in unique_matches[:15]:
                ext = "gif" if animated_flag else "png"
                url = f"https://cdn.discordapp.com/emojis/{emoji_id}.{ext}"
                try:
                    async with session.get(url) as resp:
                        if resp.status != 200:
                            failed_emojis.append(emoji_name)
                            continue
                        data = await resp.read()
                    created = await ctx.guild.create_custom_emoji(
                        name=emoji_name[:32],
                        image=data,
                        reason=f"Stolen by {ctx.author}",
                    )
                    added_emojis.append(f"{created} (`{created.name}`)")
                except (discord.Forbidden, discord.HTTPException) as e:
                    print(f"[Dsteal] emoji error ({emoji_name}): {e}")
                    failed_emojis.append(emoji_name)

        desc = ""
        if added_emojis:
            desc += "**Added:**\n" + "\n".join(added_emojis)
        if failed_emojis:
            desc += f"\n\n**Failed ({len(failed_emojis)}):** " + ", ".join(f"`{n}`" for n in failed_emojis)
        return await ctx.reply(
            embed=dark_embed("Steal Finished", desc or "Nothing added.", DARK_COLOR, FOOTER),
            mention_author=False,
        )

    stickers = list(ctx.message.stickers) + (list(ref_msg.stickers) if ref_msg else [])
    if stickers:
        st = stickers[0]
        if st.format == discord.StickerFormatType.lottie:
            return await ctx.reply(
                embed=dark_embed(
                    "Unsupported",
                    "Lottie stickers cannot be re-uploaded as images.",
                    DARK_COLOR,
                    FOOTER,
                ),
                mention_author=False,
            )
        try:
            data = await st.read()
            ext = "png" if st.format == discord.StickerFormatType.png else "gif"
            file = discord.File(io.BytesIO(data), filename=f"{st.name}.{ext}")
            created = await ctx.guild.create_sticker(
                name=st.name[:30],
                description=(st.description or "Stolen sticker")[:100],
                emoji="⭐",
                file=file,
                reason=f"Stolen by {ctx.author}",
            )
            return await ctx.reply(
                embed=dark_embed("Sticker Added", f"Added **{created.name}**", DARK_COLOR, FOOTER),
                mention_author=False,
            )
        except (discord.Forbidden, discord.HTTPException) as e:
            return await ctx.reply(
                embed=dark_embed("Error", f"Could not add sticker: `{e}`", DARK_COLOR, FOOTER),
                mention_author=False,
            )

    await ctx.reply(
        embed=dark_embed(
            "Usage",
            "`Dsteal <emoji1> <emoji2> ...` or reply to a message with emojis/stickers.",
            DARK_COLOR,
            FOOTER,
        ),
        mention_author=False,
    )
    
# ==========================================
# LEVELING: XP ENGINE (on_message)
# ==========================================

GUILD_USER_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}


def get_user_lock(guild_id: int, user_id: int) -> asyncio.Lock:
    key = (guild_id, user_id)
    if key not in GUILD_USER_LOCKS:
        GUILD_USER_LOCKS[key] = asyncio.Lock()
    return GUILD_USER_LOCKS[key]


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild or not isinstance(message.author, discord.Member):
        await bot.process_commands(message)
        return

    guild = message.guild
    member = message.author
    channel = message.channel

    if isinstance(channel, discord.TextChannel):
        settings = await get_guild_settings(guild.id)
        if settings["enabled"]:
            ignored_ch = await db_fetchone(
                "SELECT 1 FROM level_ignored_channels WHERE guild_id = ? AND channel_id = ?",
                (guild.id, channel.id),
            )
            role_ids = [r.id for r in member.roles]
            ignored_role = False
            if role_ids:
                placeholders = ",".join("?" for _ in role_ids)
                row = await db_fetchone(
                    f"SELECT 1 FROM level_ignored_roles WHERE guild_id = ? AND role_id IN ({placeholders})",
                    tuple([guild.id] + role_ids),
                )
                ignored_role = row is not None

            if not ignored_ch and not ignored_role:
                lock = get_user_lock(guild.id, member.id)
                async with lock:
                    user_data = await ensure_user_level(guild.id, member.id, settings["timezone"])
                    if not user_data["xp_disabled"]:
                        now = time.time()
                        cooldown_ok = (now - user_data["last_xp_time"]) >= settings["cooldown"]
                        content_norm = re.sub(r"\s+", " ", (message.content or "").strip().lower())
                        msg_hash = str(hash(content_norm)) if content_norm else ""
                        is_repeat = (msg_hash != "" and msg_hash == user_data["last_message_hash"])
                        repeat_count = (user_data["repeat_count"] + 1) if is_repeat else 0

                        if cooldown_ok and repeat_count < 3 and len(content_norm) >= 2:
                            base_xp = random.randint(max(1, settings["xp_min"]), max(settings["xp_min"], settings["xp_max"]))

                            mult = float(settings["global_multiplier"])
                            if now < settings["temp_multiplier_until"]:
                                mult *= float(settings["temp_multiplier"])
                            if now < settings["double_xp_until"]:
                                mult *= 2.0

                            ch_row = await db_fetchone(
                                "SELECT multiplier FROM level_channel_mult WHERE guild_id = ? AND channel_id = ?",
                                (guild.id, channel.id),
                            )
                            if ch_row:
                                mult *= float(ch_row[0])

                            if role_ids:
                                placeholders = ",".join("?" for _ in role_ids)
                                r_rows = await db_fetchall(
                                    f"SELECT multiplier FROM level_role_mult WHERE guild_id = ? AND role_id IN ({placeholders})",
                                    tuple([guild.id] + role_ids),
                                )
                                for r_row in r_rows:
                                    mult *= float(r_row[0])

                            mult *= float(user_data["booster_multiplier"])
                            if is_repeat:
                                mult *= 0.5

                            xp_gain = max(1, int(round(base_xp * mult)))
                            daily_limit = int(settings["daily_xp_limit"])
                            if daily_limit > 0:
                                remaining = max(0, daily_limit - user_data["daily_xp"])
                                xp_gain = min(xp_gain, remaining)

                            await db_execute(
                                """
                                UPDATE user_levels
                                SET total_messages = total_messages + 1,
                                    last_xp_time = ?,
                                    last_message_hash = ?,
                                    repeat_count = ?
                                WHERE guild_id = ? AND user_id = ?
                                """,
                                (now, msg_hash, repeat_count, guild.id, member.id),
                            )

                            if xp_gain > 0:
                                await apply_xp_delta(member, xp_gain, channel=channel, track_periods=True, announce=True)

    await bot.process_commands(message)


# ==========================================
# LEVELING: RANK / STATS / GUIDE EMBEDS
# ==========================================

async def build_rank_embed(member: discord.Member) -> discord.Embed:
    settings = await get_guild_settings(member.guild.id)
    data = await ensure_user_level(member.guild.id, member.id, settings["timezone"])
    xp = data["xp"]
    lvl = data["level"]
    cur_floor = total_xp_for_level(lvl)
    next_floor = total_xp_for_level(lvl + 1)
    needed = max(1, next_floor - cur_floor)
    into_lvl = max(0, xp - cur_floor)
    bar = progress_bar(into_lvl, needed)

    rows = await db_fetchall(
        "SELECT user_id FROM user_levels WHERE guild_id = ? ORDER BY xp DESC",
        (member.guild.id,),
    )
    rank_pos = next((i + 1 for i, r in enumerate(rows) if r[0] == member.id), len(rows) + 1)

    rewards = await db_fetchall(
        "SELECT level, role_id, label FROM level_rewards WHERE guild_id = ? ORDER BY level ASC",
        (member.guild.id,),
    )
    current_reward = "None"
    next_reward = "None"
    for r_lvl, r_id, label in rewards:
        role = member.guild.get_role(r_id)
        name = role.mention if role else (label or f"Role {r_id}")
        if r_lvl <= lvl:
            current_reward = f"Lv.{r_lvl} • {name}"
        elif next_reward == "None":
            next_reward = f"Lv.{r_lvl} • {name}"

    emb = discord.Embed(
        title=f"📓 DARWIN DOSSIER • {member.display_name}",
        description=(
            f"{member.mention}\n"
            f"`{bar}`\n\n"
            f"**Rank:** `#{rank_pos}` • **Level:** `{lvl}`\n"
            f"**XP:** `{xp:,}` (`{into_lvl:,}` / `{needed:,}` to Lv.{lvl + 1})\n"
            f"**Today / Week:** `{data['daily_xp']:,}` / `{data['weekly_xp']:,}` XP\n"
            f"**Current Role:** {current_reward}\n"
            f"**Next Reward:** {next_reward}"
        ),
        color=CRIMSON_COLOR,
    )
    emb.set_thumbnail(url=member.display_avatar.url)
    emb.set_footer(text=DN_FOOTER)
    return emb


class PaginatedLeaderboardView(discord.ui.View):
    def __init__(self, guild: discord.Guild, rows: list, requester_id: int, mode: str, per_page: int = 10):
        super().__init__(timeout=120)
        self.guild = guild
        self.rows = rows
        self.requester_id = requester_id
        self.mode = mode
        self.per_page = per_page
        self.page = 0
        self.max_page = max(0, (len(rows) - 1) // per_page)
        self._sync_buttons()

    def _sync_buttons(self):
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= self.max_page

    def build_embed(self) -> discord.Embed:
        start = self.page * self.per_page
        chunk = self.rows[start : start + self.per_page]
        lines = []
        for idx, row in enumerate(chunk, start=start + 1):
            uid = row[0]
            member = self.guild.get_member(uid)
            name = member.display_name if member else f"User {uid}"
            marker = " ◀" if uid == self.requester_id else ""
            if self.mode == "total":
                xp, lvl = row[1], row[2]
                lines.append(f"`#{idx:02d}` **{name}** — Lv.`{lvl}` • `{xp:,}` XP{marker}")
            elif self.mode == "daily":
                d_xp, lvl, xp = row[1], row[2], row[3]
                lines.append(f"`#{idx:02d}` **{name}** — `{d_xp:,}` XP today (Lv.`{lvl}` • `{xp:,}` total){marker}")
            else:
                w_xp, lvl, xp = row[1], row[2], row[3]
                lines.append(f"`#{idx:02d}` **{name}** — `{w_xp:,}` XP week (Lv.`{lvl}` • `{xp:,}` total){marker}")

        titles = {
            "total": "🏆 DARWIN LEADERBOARD • ALL-TIME",
            "daily": "⚡ DARWIN ACTIVITY • TODAY",
            "weekly": "🗓️ DARWIN ACTIVITY • THIS WEEK (MON–SUN)",
        }
        emb = discord.Embed(
            title=titles.get(self.mode, "LEADERBOARD"),
            description="\n".join(lines) if lines else "No activity recorded yet.",
            color=CRIMSON_COLOR,
        )
        emb.set_footer(text=f"{DN_FOOTER} • Page {self.page + 1}/{self.max_page + 1}")
        return emb

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(self.max_page, self.page + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


# ==========================================
# LEVELING: PREFIX COMMANDS (D...)
# ==========================================

@bot.command(name="rank")
async def rank_cmd(ctx: commands.Context, member: discord.Member = None):
    target = member or ctx.author
    await ctx.reply(embed=await build_rank_embed(target), mention_author=False)


@bot.command(name="level")
async def level_cmd(ctx: commands.Context, member: discord.Member = None):
    target = member or ctx.author
    await ctx.reply(embed=await build_rank_embed(target), mention_author=False)


@bot.command(name="levels")
async def levels_cmd(ctx: commands.Context):
    settings = await get_guild_settings(ctx.guild.id)
    rewards = await db_fetchall(
        "SELECT level, role_id, label FROM level_rewards WHERE guild_id = ? ORDER BY level ASC",
        (ctx.guild.id,),
    )
    total_users_row = await db_fetchone(
        "SELECT COUNT(*), COALESCE(SUM(xp), 0) FROM user_levels WHERE guild_id = ?",
        (ctx.guild.id,),
    )
    total_users, total_xp = total_users_row if total_users_row else (0, 0)

    rew_lines = []
    for lvl, r_id, label in rewards:
        role = ctx.guild.get_role(r_id)
        rew_lines.append(f"• **Level {lvl:02d}** → {role.mention if role else (label or 'Deleted Role')}")

    emb = discord.Embed(
        title="🩸 DARWIN LEVELING • OVERVIEW",
        description=(
            f"**Status:** {'Enabled' if settings['enabled'] else 'Disabled'}\n"
            f"**XP / Msg:** `{settings['xp_min']}`–`{settings['xp_max']}` • **Cooldown:** `{settings['cooldown']}s`\n"
            f"**Tracked Members:** `{total_users}` • **Server XP:** `{total_xp:,}`\n\n"
            f"**Configured Rewards:**\n" + ("\n".join(rew_lines) if rew_lines else "No rewards configured yet.")
        ),
        color=DARK_COLOR,
    )
    emb.set_footer(text=DN_FOOTER)
    await ctx.reply(embed=emb, mention_author=False)


@bot.command(name="leaderboard", aliases=["lb"])
async def leaderboard_cmd(ctx: commands.Context, sort: str = "xp"):
    order_col = "level DESC, xp DESC" if sort.lower() == "level" else "xp DESC"
    rows = await db_fetchall(
        f"SELECT user_id, xp, level FROM user_levels WHERE guild_id = ? ORDER BY {order_col}",
        (ctx.guild.id,),
    )
    view = PaginatedLeaderboardView(ctx.guild, rows, ctx.author.id, "total")
    await ctx.reply(embed=view.build_embed(), view=view, mention_author=False)


@bot.command(name="topday")
async def topday_cmd(ctx: commands.Context):
    settings = await get_guild_settings(ctx.guild.id)
    daily_key, _ = get_period_keys(settings["timezone"])
    rows = await db_fetchall(
        """
        SELECT user_id, daily_xp, level, xp
        FROM user_levels
        WHERE guild_id = ? AND daily_key = ? AND daily_xp > 0
        ORDER BY daily_xp DESC
        """,
        (ctx.guild.id, daily_key),
    )
    view = PaginatedLeaderboardView(ctx.guild, rows, ctx.author.id, "daily")
    await ctx.reply(embed=view.build_embed(), view=view, mention_author=False)


@bot.command(name="topweek")
async def topweek_cmd(ctx: commands.Context):
    settings = await get_guild_settings(ctx.guild.id)
    _, weekly_key = get_period_keys(settings["timezone"])
    rows = await db_fetchall(
        """
        SELECT user_id, weekly_xp, level, xp
        FROM user_levels
        WHERE guild_id = ? AND weekly_key = ? AND weekly_xp > 0
        ORDER BY weekly_xp DESC
        """,
        (ctx.guild.id, weekly_key),
    )
    view = PaginatedLeaderboardView(ctx.guild, rows, ctx.author.id, "weekly")
    await ctx.reply(embed=view.build_embed(), view=view, mention_author=False)


@bot.command(name="levelguide")
async def levelguide_cmd(ctx: commands.Context):
    settings = await get_guild_settings(ctx.guild.id)
    user_data = await ensure_user_level(ctx.guild.id, ctx.author.id, settings["timezone"])
    rewards = await db_fetchall(
        "SELECT level, role_id, label FROM level_rewards WHERE guild_id = ? ORDER BY level ASC",
        (ctx.guild.id,),
    )

    if rewards:
        rew_txt = []
        for lvl, r_id, label in rewards:
            role = ctx.guild.get_role(r_id)
            status = "✅ Unlocked" if user_data["level"] >= lvl else "🔒 Locked"
            rew_txt.append(f"**LEVEL {lvl:02d}** — {role.mention if role else (label or 'Deleted Role')} ({status})")
        rew_block = "\n".join(rew_txt)
    else:
        rew_block = "Administrators have not configured any rewards yet."

    emb = discord.Embed(
        title="📖 DARWIN • LEVELING GUIDE",
        description=(
            "**1. How to Earn XP**\n"
            f"Send messages to earn `{settings['xp_min']}`–`{settings['xp_max']}` XP every `{settings['cooldown']}s` (anti-spam active).\n\n"
            "**2. Level Rewards**\n"
            f"{rew_block}\n\n"
            "**3. Member Commands**\n"
            "`Drank`, `Dlevel`, `Dlevels`, `Dleaderboard`, `Dtopday`, `Dtopweek`, `Dlevelguide`, `Dlevelrewards`\n\n"
            "**4. Administration**\n"
            "`Dlevelsetup`, `Dlevelconfig`, `Dleveltoggle`, `Dleveltest`, `Dlevelmessage`, `Dlevelrole`, `Dxp`, `Dleveladd/remove/set/reset`, `Dleaderboardreset`"
        ),
        color=DARK_COLOR,
    )
    emb.set_footer(text=DN_FOOTER)
    await ctx.reply(embed=emb, mention_author=False)


@bot.command(name="levelrewards")
async def levelrewards_cmd(ctx: commands.Context):
    settings = await get_guild_settings(ctx.guild.id)
    user_data = await ensure_user_level(ctx.guild.id, ctx.author.id, settings["timezone"])
    rewards = await db_fetchall(
        "SELECT level, role_id, label FROM level_rewards WHERE guild_id = ? ORDER BY level ASC",
        (ctx.guild.id,),
    )

    next_info = "All milestones reached."
    lines = []
    for lvl, r_id, label in rewards:
        role = ctx.guild.get_role(r_id)
        r_str = role.mention if role else (label or "Deleted Role")
        if user_data["level"] >= lvl:
            lines.append(f"✅ **Lv.{lvl}** • {r_str}")
        else:
            if next_info == "All milestones reached.":
                next_info = f"Lv.{lvl} • {r_str}"
            lines.append(f"🔒 **Lv.{lvl}** • {r_str}")

    emb = discord.Embed(
        title="🎖️ DARWIN • REWARD MILESTONES",
        description=(
            f"**Your Level:** `{user_data['level']}` • **Next Reward:** {next_info}\n\n"
            + ("\n".join(lines[:25]) if lines else "No rewards configured.")
        ),
        color=CRIMSON_COLOR,
    )
    emb.set_footer(text=DN_FOOTER)
    await ctx.reply(embed=emb, mention_author=False)


@bot.command(name="levelconfig")
async def levelconfig_cmd(ctx: commands.Context):
    if not await check_mod(ctx):
        return
    s = await get_guild_settings(ctx.guild.id)
    emb = discord.Embed(
        title="⚙️ DARWIN • LEVELING CONFIG",
        description=(
            f"**Enabled:** `{bool(s['enabled'])}`\n"
            f"**XP Range:** `{s['xp_min']}`–`{s['xp_max']}` • **Cooldown:** `{s['cooldown']}s`\n"
            f"**Daily Limit:** `{s['daily_xp_limit'] or 'Unlimited'}`\n"
            f"**Multipliers:** Global `x{s['global_multiplier']}` • Temp `x{s['temp_multiplier']}`\n"
            f"**Level-Up Mode:** `{s['levelup_mode']}` (Enabled: `{bool(s['levelup_enabled'])}`)\n"
            f"**Reward Mode:** `{s['reward_mode']}`\n"
            f"**Timezone:** `{s['timezone']}`"
        ),
        color=DARK_COLOR,
    )
    emb.set_footer(text=DN_FOOTER)
    await ctx.reply(embed=emb, mention_author=False)


@bot.command(name="leveltoggle")
async def leveltoggle_cmd(ctx: commands.Context):
    if not await check_mod(ctx):
        return
    s = await get_guild_settings(ctx.guild.id)
    new_val = 0 if s["enabled"] else 1
    await db_execute("UPDATE level_settings SET enabled = ? WHERE guild_id = ?", (new_val, ctx.guild.id))
    await ctx.reply(embed=dark_embed("Leveling Toggled", f"System is now **{'ENABLED' if new_val else 'DISABLED'}**.", CRIMSON_COLOR, DN_FOOTER))


@bot.command(name="leveltest")
async def leveltest_cmd(ctx: commands.Context):
    if not await check_mod(ctx):
        return
    s = await get_guild_settings(ctx.guild.id)
    data = await ensure_user_level(ctx.guild.id, ctx.author.id, s["timezone"])
    preview_lvl = data["level"] + 1
    emb = discord.Embed(
        title=format_placeholders(s["msg_title"], ctx.author, preview_lvl, data["xp"], "@PreviewRole")[:256],
        description=format_placeholders(s["msg_description"], ctx.author, preview_lvl, data["xp"], "@PreviewRole")[:4000],
        color=CRIMSON_COLOR,
    )
    emb.set_footer(text=f"{s['msg_footer']} • PREVIEW (No XP modified)")
    await ctx.reply(embed=emb, mention_author=False)


class LevelSetupView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=180)
        self.guild_id = guild_id

    @discord.ui.button(label="Toggle System", style=discord.ButtonStyle.danger)
    async def toggle_sys(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_mod_interaction(interaction):
            return
        s = await get_guild_settings(self.guild_id)
        nv = 0 if s["enabled"] else 1
        await db_execute("UPDATE level_settings SET enabled = ? WHERE guild_id = ?", (nv, self.guild_id))
        await interaction.response.send_message(f"Leveling is now **{'ENABLED' if nv else 'DISABLED'}**.", ephemeral=True)

    @discord.ui.button(label="Reward Mode: Keep/Replace", style=discord.ButtonStyle.secondary)
    async def toggle_reward_mode(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_mod_interaction(interaction):
            return
        s = await get_guild_settings(self.guild_id)
        nm = "replace" if s["reward_mode"] == "keep" else "keep"
        await db_execute("UPDATE level_settings SET reward_mode = ? WHERE guild_id = ?", (nm, self.guild_id))
        await interaction.response.send_message(f"Reward mode set to **`{nm}`**.", ephemeral=True)

    @discord.ui.button(label="Level-Up Mode: Current/Channel", style=discord.ButtonStyle.secondary)
    async def toggle_lvl_mode(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_mod_interaction(interaction):
            return
        s = await get_guild_settings(self.guild_id)
        nm = "channel" if s["levelup_mode"] == "current" else "current"
        await db_execute("UPDATE level_settings SET levelup_mode = ? WHERE guild_id = ?", (nm, self.guild_id))
        await interaction.response.send_message(f"Level-up mode set to **`{nm}`**.", ephemeral=True)


@bot.command(name="levelsetup")
async def levelsetup_cmd(ctx: commands.Context):
    if not await check_mod(ctx):
        return
    await get_guild_settings(ctx.guild.id)
    emb = dark_embed(
        "🖤 DARWIN • LEVELING SETUP",
        "Use the controls below for quick toggles. For fine values, use `Dxp`, `Dlevelrole`, `Dlevelmessage`, or slash commands.",
        CRIMSON_COLOR,
        DN_FOOTER,
    )
    await ctx.reply(embed=emb, view=LevelSetupView(ctx.guild.id), mention_author=False)


@bot.command(name="levelmessage")
async def levelmessage_cmd(ctx: commands.Context, field: str = None, *, value: str = None):
    if not await check_mod(ctx):
        return
    await get_guild_settings(ctx.guild.id)
    allowed = {
        "title": "msg_title",
        "description": "msg_description",
        "footer": "msg_footer",
        "thumbnail": "msg_thumbnail",
        "image": "msg_image",
    }
    if not field or field.lower() not in allowed or not value:
        return await ctx.reply(
            embed=dark_embed(
                "Usage",
                "`Dlevelmessage title|description|footer|thumbnail|image <value>`\n"
                "Placeholders: `{user}`, `{username}`, `{mention}`, `{level}`, `{xp}`, `{next_level}`, `{server}`, `{reward}`",
                CRIMSON_COLOR,
                DN_FOOTER,
            )
        )
    col = allowed[field.lower()]
    if col in ("msg_thumbnail", "msg_image") and value.lower() != "none" and not is_valid_https_url(value):
        return await ctx.reply(embed=dark_embed("Invalid URL", "Use a valid `https://` URL or `none`."))
    val = None if value.lower() == "none" else value
    await db_execute(f"UPDATE level_settings SET {col} = ? WHERE guild_id = ?", (val, ctx.guild.id))
    await ctx.reply(embed=dark_embed("Updated", f"`{field.lower()}` updated.", CRIMSON_COLOR, DN_FOOTER))


@bot.command(name="levelrole")
async def levelrole_cmd(ctx: commands.Context, action: str = None, level: int = None, role: discord.Role = None):
    if not await check_mod(ctx):
        return
    if not action:
        return await ctx.reply(embed=dark_embed("Usage", "`Dlevelrole add|edit|remove|list <level> [@role]`"))
    act = action.lower()
    if act == "list":
        rows = await db_fetchall("SELECT level, role_id FROM level_rewards WHERE guild_id = ? ORDER BY level ASC", (ctx.guild.id,))
        txt = "\n".join(f"Lv.{l} → <@&{r}>" for l, r in rows) or "No rewards."
        return await ctx.reply(embed=dark_embed("Level Rewards", txt, CRIMSON_COLOR, DN_FOOTER))
    if level is None or level < 1:
        return await ctx.reply(embed=dark_embed("Error", "Provide a valid level >= 1."))
    if act == "remove":
        await db_execute("DELETE FROM level_rewards WHERE guild_id = ? AND level = ?", (ctx.guild.id, level))
        return await ctx.reply(embed=dark_embed("Removed", f"Reward for level {level} removed.", CRIMSON_COLOR, DN_FOOTER))
    if act in ("add", "edit"):
        if not role:
            return await ctx.reply(embed=dark_embed("Error", "Mention a role."))
        if ctx.guild.me and role >= ctx.guild.me.top_role:
            return await ctx.reply(embed=dark_embed("Hierarchy Error", "Role must be below DarWin's highest role."))
        await db_execute(
            "INSERT OR REPLACE INTO level_rewards (guild_id, level, role_id, label) VALUES (?, ?, ?, ?)",
            (ctx.guild.id, level, role.id, role.name),
        )
        return await ctx.reply(embed=dark_embed("Saved", f"Lv.{level} → {role.mention}", CRIMSON_COLOR, DN_FOOTER))


@bot.command(name="xp")
async def xp_cmd(ctx: commands.Context, action: str = None, member: discord.Member = None, amount: int = 0):
    if not await check_mod(ctx):
        return
    if not action or not member:
        return await ctx.reply(embed=dark_embed("Usage", "`Dxp add|remove|set|reset @member [amount]`"))
    act = action.lower()
    s = await get_guild_settings(ctx.guild.id)
    data = await ensure_user_level(ctx.guild.id, member.id, s["timezone"])

    if act == "reset":
        await db_execute(
            "UPDATE user_levels SET xp = 0, level = 0, daily_xp = 0, weekly_xp = 0 WHERE guild_id = ? AND user_id = ?",
            (ctx.guild.id, member.id),
        )
        return await ctx.reply(embed=dark_embed("XP Reset", f"Reset XP for {member.mention}.", CRIMSON_COLOR, DN_FOOTER))
    if act == "add":
        new_xp, _, new_lvl, _ = await apply_xp_delta(member, amount, ctx.channel, track_periods=False, announce=True)
    elif act == "remove":
        new_xp, _, new_lvl, _ = await apply_xp_delta(member, -abs(amount), ctx.channel, track_periods=False, announce=False)
    elif act == "set":
        delta = max(0, amount) - data["xp"]
        new_xp, _, new_lvl, _ = await apply_xp_delta(member, delta, ctx.channel, track_periods=False, announce=False)
    else:
        return await ctx.reply(embed=dark_embed("Error", "Invalid action."))
    await ctx.reply(embed=dark_embed("XP Updated", f"{member.mention}: `{new_xp:,}` XP (Lv.`{new_lvl}`)", CRIMSON_COLOR, DN_FOOTER))


@bot.command(name="leveladd")
async def leveladd_cmd(ctx: commands.Context, member: discord.Member = None, amount: int = 1):
    if not await check_mod(ctx):
        return
    if not member:
        return await ctx.reply(embed=dark_embed("Usage", "`Dleveladd @member [amount]`"))
    s = await get_guild_settings(ctx.guild.id)
    data = await ensure_user_level(ctx.guild.id, member.id, s["timezone"])
    target_lvl = max(0, data["level"] + amount)
    target_xp = total_xp_for_level(target_lvl)
    new_xp, _, new_lvl, _ = await apply_xp_delta(member, target_xp - data["xp"], ctx.channel, track_periods=False, announce=True)
    await ctx.reply(embed=dark_embed("Level Updated", f"{member.mention} → Lv.`{new_lvl}` (`{new_xp:,}` XP)", CRIMSON_COLOR, DN_FOOTER))


@bot.command(name="levelremove")
async def levelremove_cmd(ctx: commands.Context, member: discord.Member = None, amount: int = 1):
    if not await check_mod(ctx):
        return
    if not member:
        return await ctx.reply(embed=dark_embed("Usage", "`Dlevelremove @member [amount]`"))
    s = await get_guild_settings(ctx.guild.id)
    data = await ensure_user_level(ctx.guild.id, member.id, s["timezone"])
    target_lvl = max(0, data["level"] - amount)
    target_xp = total_xp_for_level(target_lvl)
    new_xp, _, new_lvl, _ = await apply_xp_delta(member, target_xp - data["xp"], ctx.channel, track_periods=False, announce=False)
    await ctx.reply(embed=dark_embed("Level Updated", f"{member.mention} → Lv.`{new_lvl}` (`{new_xp:,}` XP)", CRIMSON_COLOR, DN_FOOTER))


@bot.command(name="levelset")
async def levelset_cmd(ctx: commands.Context, member: discord.Member = None, level: int = 0):
    if not await check_mod(ctx):
        return
    if not member:
        return await ctx.reply(embed=dark_embed("Usage", "`Dlevelset @member <level>`"))
    s = await get_guild_settings(ctx.guild.id)
    data = await ensure_user_level(ctx.guild.id, member.id, s["timezone"])
    target_xp = total_xp_for_level(max(0, level))
    new_xp, _, new_lvl, _ = await apply_xp_delta(member, target_xp - data["xp"], ctx.channel, track_periods=False, announce=True)
    await ctx.reply(embed=dark_embed("Level Set", f"{member.mention} → Lv.`{new_lvl}` (`{new_xp:,}` XP)", CRIMSON_COLOR, DN_FOOTER))


@bot.command(name="levelreset")
async def levelreset_cmd(ctx: commands.Context, member: discord.Member = None):
    if not await check_mod(ctx):
        return
    if not member:
        return await ctx.reply(embed=dark_embed("Usage", "`Dlevelreset @member`"))
    await db_execute("UPDATE user_levels SET xp = 0, level = 0 WHERE guild_id = ? AND user_id = ?", (ctx.guild.id, member.id))
    await ctx.reply(embed=dark_embed("Level Reset", f"Reset level for {member.mention}.", CRIMSON_COLOR, DN_FOOTER))


@bot.command(name="leaderboardreset")
async def leaderboardreset_cmd(ctx: commands.Context):
    if not ctx.author.guild_permissions.administrator:
        return await ctx.reply(embed=embed("Access denied", "Administrator permission required."))
    await db_execute("DELETE FROM user_levels WHERE guild_id = ?", (ctx.guild.id,))
    await ctx.reply(embed=dark_embed("Leaderboard Reset", "All XP/level entries for this server were cleared.", CRIMSON_COLOR, DN_FOOTER))


# ==========================================
# SLASH COMMANDS (PARITY WITH PREFIX D)
# ==========================================

@bot.tree.command(name="rank", description="Display your DarWin rank dossier")
async def slash_rank(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    if not interaction.guild:
        return
    target = member or (interaction.user if isinstance(interaction.user, discord.Member) else None)
    if not target:
        return
    await interaction.response.send_message(embed=await build_rank_embed(target))


@bot.tree.command(name="level", description="Display a member's DarWin level")
async def slash_level(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    await slash_rank(interaction, member)


@bot.tree.command(name="leaderboard", description="Display the server XP leaderboard")
async def slash_leaderboard(interaction: discord.Interaction):
    if not interaction.guild:
        return
    rows = await db_fetchall("SELECT user_id, xp, level FROM user_levels WHERE guild_id = ? ORDER BY xp DESC", (interaction.guild.id,))
    view = PaginatedLeaderboardView(interaction.guild, rows, interaction.user.id, "total")
    await interaction.response.send_message(embed=view.build_embed(), view=view)


@bot.tree.command(name="topday", description="Display today's most active members")
async def slash_topday(interaction: discord.Interaction):
    if not interaction.guild:
        return
    s = await get_guild_settings(interaction.guild.id)
    daily_key, _ = get_period_keys(s["timezone"])
    rows = await db_fetchall(
        "SELECT user_id, daily_xp, level, xp FROM user_levels WHERE guild_id = ? AND daily_key = ? AND daily_xp > 0 ORDER BY daily_xp DESC",
        (interaction.guild.id, daily_key),
    )
    view = PaginatedLeaderboardView(interaction.guild, rows, interaction.user.id, "daily")
    await interaction.response.send_message(embed=view.build_embed(), view=view)


@bot.tree.command(name="topweek", description="Display this week's most active members (Mon–Sun)")
async def slash_topweek(interaction: discord.Interaction):
    if not interaction.guild:
        return
    s = await get_guild_settings(interaction.guild.id)
    _, weekly_key = get_period_keys(s["timezone"])
    rows = await db_fetchall(
        "SELECT user_id, weekly_xp, level, xp FROM user_levels WHERE guild_id = ? AND weekly_key = ? AND weekly_xp > 0 ORDER BY weekly_xp DESC",
        (interaction.guild.id, weekly_key),
    )
    view = PaginatedLeaderboardView(interaction.guild, rows, interaction.user.id, "weekly")
    await interaction.response.send_message(embed=view.build_embed(), view=view)


@bot.tree.command(name="leveltoggle", description="Enable or disable DarWin leveling")
async def slash_leveltoggle(interaction: discord.Interaction):
    if not await check_mod_interaction(interaction):
        return
    s = await get_guild_settings(interaction.guild.id)
    nv = 0 if s["enabled"] else 1
    await db_execute("UPDATE level_settings SET enabled = ? WHERE guild_id = ?", (nv, interaction.guild.id))
    await interaction.response.send_message(f"Leveling is now **{'ENABLED' if nv else 'DISABLED'}**.", ephemeral=True)


# ==========================================
# SLASH GROUPS & ADDITIONAL COMMANDS
# ==========================================

xp_group = app_commands.Group(name="xp", description="Admin: manage member XP")


@xp_group.command(name="add", description="Add XP to a member")
async def slash_xp_add(interaction: discord.Interaction, member: discord.Member, amount: int):
    if not await check_mod_interaction(interaction):
        return
    if amount <= 0:
        return await interaction.response.send_message("Amount must be greater than 0.", ephemeral=True)
    ch = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
    new_xp, _, new_lvl, _ = await apply_xp_delta(member, amount, ch, track_periods=False, announce=True)
    await interaction.response.send_message(
        embed=dark_embed("XP Added", f"{member.mention}: `{new_xp:,}` XP (Lv.`{new_lvl}`)", CRIMSON_COLOR, DN_FOOTER)
    )


@xp_group.command(name="remove", description="Remove XP from a member")
async def slash_xp_remove(interaction: discord.Interaction, member: discord.Member, amount: int):
    if not await check_mod_interaction(interaction):
        return
    if amount <= 0:
        return await interaction.response.send_message("Amount must be greater than 0.", ephemeral=True)
    ch = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
    new_xp, _, new_lvl, _ = await apply_xp_delta(member, -abs(amount), ch, track_periods=False, announce=False)
    await interaction.response.send_message(
        embed=dark_embed("XP Removed", f"{member.mention}: `{new_xp:,}` XP (Lv.`{new_lvl}`)", CRIMSON_COLOR, DN_FOOTER)
    )


@xp_group.command(name="set", description="Set a member's exact XP")
async def slash_xp_set(interaction: discord.Interaction, member: discord.Member, amount: int):
    if not await check_mod_interaction(interaction):
        return
    s = await get_guild_settings(interaction.guild.id)
    data = await ensure_user_level(interaction.guild.id, member.id, s["timezone"])
    delta = max(0, amount) - data["xp"]
    ch = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
    new_xp, _, new_lvl, _ = await apply_xp_delta(member, delta, ch, track_periods=False, announce=False)
    await interaction.response.send_message(
        embed=dark_embed("XP Set", f"{member.mention}: `{new_xp:,}` XP (Lv.`{new_lvl}`)", CRIMSON_COLOR, DN_FOOTER)
    )


@xp_group.command(name="reset", description="Reset a member's XP and level")
async def slash_xp_reset(interaction: discord.Interaction, member: discord.Member):
    if not await check_mod_interaction(interaction):
        return
    await db_execute(
        "UPDATE user_levels SET xp = 0, level = 0, daily_xp = 0, weekly_xp = 0 WHERE guild_id = ? AND user_id = ?",
        (interaction.guild.id, member.id),
    )
    await interaction.response.send_message(
        embed=dark_embed("XP Reset", f"Reset XP for {member.mention}.", CRIMSON_COLOR, DN_FOOTER)
    )


bot.tree.add_command(xp_group)

levelrole_group = app_commands.Group(name="levelrole", description="Admin: manage level reward roles")


@levelrole_group.command(name="add", description="Add or replace a role reward for a level")
async def slash_levelrole_add(interaction: discord.Interaction, level: int, role: discord.Role):
    if not await check_mod_interaction(interaction):
        return
    if level < 1:
        return await interaction.response.send_message("Level must be at least 1.", ephemeral=True)
    if interaction.guild.me and role >= interaction.guild.me.top_role:
        return await interaction.response.send_message("Role must be below DarWin's highest role.", ephemeral=True)
    await db_execute(
        "INSERT OR REPLACE INTO level_rewards (guild_id, level, role_id, label) VALUES (?, ?, ?, ?)",
        (interaction.guild.id, level, role.id, role.name),
    )
    await interaction.response.send_message(
        embed=dark_embed("Reward Saved", f"Lv.`{level}` → {role.mention}", CRIMSON_COLOR, DN_FOOTER)
    )


@levelrole_group.command(name="edit", description="Edit an existing role reward for a level")
async def slash_levelrole_edit(interaction: discord.Interaction, level: int, role: discord.Role):
    await slash_levelrole_add(interaction, level, role)


@levelrole_group.command(name="remove", description="Remove a role reward for a level")
async def slash_levelrole_remove(interaction: discord.Interaction, level: int):
    if not await check_mod_interaction(interaction):
        return
    await db_execute("DELETE FROM level_rewards WHERE guild_id = ? AND level = ?", (interaction.guild.id, level))
    await interaction.response.send_message(
        embed=dark_embed("Reward Removed", f"Removed reward for level `{level}`.", CRIMSON_COLOR, DN_FOOTER)
    )


@levelrole_group.command(name="list", description="List all configured level rewards")
async def slash_levelrole_list(interaction: discord.Interaction):
    rows = await db_fetchall(
        "SELECT level, role_id FROM level_rewards WHERE guild_id = ? ORDER BY level ASC",
        (interaction.guild.id,),
    )
    txt = "\n".join(f"Lv.`{l}` → <@&{r}>" for l, r in rows) if rows else "No rewards configured."
    await interaction.response.send_message(embed=dark_embed("Level Rewards", txt, CRIMSON_COLOR, DN_FOOTER))


bot.tree.add_command(levelrole_group)


@bot.tree.command(name="levelmessage", description="Admin: customize the level-up announcement embed")
@app_commands.choices(field=[
    app_commands.Choice(name="title", value="title"),
    app_commands.Choice(name="description", value="description"),
    app_commands.Choice(name="footer", value="footer"),
    app_commands.Choice(name="thumbnail", value="thumbnail"),
    app_commands.Choice(name="image", value="image"),
    app_commands.Choice(name="preview", value="preview"),
    app_commands.Choice(name="reset", value="reset"),
])
async def slash_levelmessage(interaction: discord.Interaction, field: str, value: Optional[str] = None):
    if not await check_mod_interaction(interaction):
        return
    s = await get_guild_settings(interaction.guild.id)

    if field == "preview":
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if not member:
            return
        data = await ensure_user_level(interaction.guild.id, member.id, s["timezone"])
        preview_lvl = data["level"] + 1
        emb = discord.Embed(
            title=format_placeholders(s["msg_title"], member, preview_lvl, data["xp"], "@PreviewRole")[:256],
            description=format_placeholders(s["msg_description"], member, preview_lvl, data["xp"], "@PreviewRole")[:4000],
            color=CRIMSON_COLOR,
        )
        emb.set_footer(text=f"{s['msg_footer']} • PREVIEW")
        if is_valid_https_url(s["msg_thumbnail"]):
            emb.set_thumbnail(url=s["msg_thumbnail"])
        if is_valid_https_url(s["msg_image"]):
            emb.set_image(url=s["msg_image"])
        return await interaction.response.send_message(embed=emb, ephemeral=True)

    if field == "reset":
        await db_execute("DELETE FROM level_settings WHERE guild_id = ?", (interaction.guild.id,))
        await get_guild_settings(interaction.guild.id)
        return await interaction.response.send_message(
            embed=dark_embed("Reset", "Level-up message restored to default.", CRIMSON_COLOR, DN_FOOTER),
            ephemeral=True,
        )

    allowed = {
        "title": "msg_title",
        "description": "msg_description",
        "footer": "msg_footer",
        "thumbnail": "msg_thumbnail",
        "image": "msg_image",
    }
    if not value:
        return await interaction.response.send_message("Please provide a `value` for this field.", ephemeral=True)
    col = allowed[field]
    if col in ("msg_thumbnail", "msg_image") and value.lower() != "none" and not is_valid_https_url(value):
        return await interaction.response.send_message("Use a valid `https://` URL or `none`.", ephemeral=True)
    val = None if value.lower() == "none" else value
    await db_execute(f"UPDATE level_settings SET {col} = ? WHERE guild_id = ?", (val, interaction.guild.id))
    await interaction.response.send_message(
        embed=dark_embed("Updated", f"`{field}` updated.", CRIMSON_COLOR, DN_FOOTER),
        ephemeral=True,
    )


@bot.tree.command(name="levelguide", description="Display the DarWin leveling system guide")
async def slash_levelguide(interaction: discord.Interaction):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return
    settings = await get_guild_settings(interaction.guild.id)
    user_data = await ensure_user_level(interaction.guild.id, interaction.user.id, settings["timezone"])
    rewards = await db_fetchall(
        "SELECT level, role_id, label FROM level_rewards WHERE guild_id = ? ORDER BY level ASC",
        (interaction.guild.id,),
    )
    if rewards:
        rew_txt = []
        for lvl, r_id, label in rewards:
            role = interaction.guild.get_role(r_id)
            status = "✅ Unlocked" if user_data["level"] >= lvl else "🔒 Locked"
            rew_txt.append(f"**LEVEL {lvl:02d}** — {role.mention if role else (label or 'Deleted Role')} ({status})")
        rew_block = "\n".join(rew_txt)
    else:
        rew_block = "Administrators have not configured any rewards yet."

    emb = discord.Embed(
        title="📖 DARWIN • LEVELING GUIDE",
        description=(
            "**1. How to Earn XP**\n"
            f"Send messages to earn `{settings['xp_min']}`–`{settings['xp_max']}` XP every `{settings['cooldown']}s`.\n\n"
            "**2. Level Rewards**\n"
            f"{rew_block}\n\n"
            "**3. Commands (Slash & Prefix `D`)**\n"
            "`/rank`, `/level`, `/leaderboard`, `/topday`, `/topweek`, `/levelguide`, `/levelrewards`\n\n"
            "**4. Admin**\n"
            "`/xp`, `/levelrole`, `/levelmessage`, `/leveltoggle`, `Dlevelsetup`, `Dlevelconfig`"
        ),
        color=DARK_COLOR,
    )
    emb.set_footer(text=DN_FOOTER)
    await interaction.response.send_message(embed=emb)


@bot.tree.command(name="levelrewards", description="Display your unlocked and upcoming level rewards")
async def slash_levelrewards(interaction: discord.Interaction):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return
    settings = await get_guild_settings(interaction.guild.id)
    user_data = await ensure_user_level(interaction.guild.id, interaction.user.id, settings["timezone"])
    rewards = await db_fetchall(
        "SELECT level, role_id, label FROM level_rewards WHERE guild_id = ? ORDER BY level ASC",
        (interaction.guild.id,),
    )
    next_info = "All milestones reached."
    lines = []
    for lvl, r_id, label in rewards:
        role = interaction.guild.get_role(r_id)
        r_str = role.mention if role else (label or "Deleted Role")
        if user_data["level"] >= lvl:
            lines.append(f"✅ **Lv.{lvl}** • {r_str}")
        else:
            if next_info == "All milestones reached.":
                next_info = f"Lv.{lvl} • {r_str}"
            lines.append(f"🔒 **Lv.{lvl}** • {r_str}")

    emb = discord.Embed(
        title="🎖️ DARWIN • REWARD MILESTONES",
        description=(
            f"**Your Level:** `{user_data['level']}` • **Next Reward:** {next_info}\n\n"
            + ("\n".join(lines[:25]) if lines else "No rewards configured.")
        ),
        color=CRIMSON_COLOR,
    )
    emb.set_footer(text=DN_FOOTER)
    await interaction.response.send_message(embed=emb)


# ==========================================
# DYNAMIC HELP (AUTO-INCLUDES NEW COMMANDS)
# ==========================================

CORE_MOD_NAMES = {"setup", "role", "ban", "kick", "mute", "warn", "say", "embedmsg", "ticketpanel", "giveaway", "help"}
CORE_LVL_NAMES = {
    "rank", "level", "levels", "leaderboard", "topday", "topweek",
    "levelguide", "levelrewards", "levelconfig", "leveltoggle",
    "leveltest", "levelsetup", "levelmessage", "levelrole",
    "xp", "leveladd", "levelremove", "levelset", "levelreset", "leaderboardreset",
}


@bot.command(name="help")
async def help_cmd(ctx: commands.Context):
    registered = sorted(cmd.name for cmd in bot.commands if not cmd.hidden)
    mod_cmds = [f"`D{n}`" for n in registered if n in CORE_MOD_NAMES]
    lvl_cmds = [f"`D{n}`" for n in registered if n in CORE_LVL_NAMES]
    extra_cmds = [f"`D{n}`" for n in registered if n not in CORE_MOD_NAMES and n not in CORE_LVL_NAMES]

    desc = (
        "**Moderation & Systems**\n" + " • ".join(mod_cmds) + "\n\n"
        "**Leveling & Activity**\n" + " • ".join(lvl_cmds)
    )
    if extra_cmds:
        desc += "\n\n**Other / Newly Added Commands**\n" + " • ".join(extra_cmds)

    e = embed("Command Center", desc)
    await ctx.send(embed=e)


# ==========================================
# STARTUP & ERRORS
# ==========================================

@bot.event
async def on_ready():
    print("=== DARWIN COMMANDS ===")
    for command in sorted(bot.commands, key=lambda c: c.name):
        print(f"D{command.name}")
    print("=======================")
    print(f"DarWin is online as {bot.user}")
    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name="DarWin Ranked Videos",
        )
    )


@bot.event
async def on_command_error(ctx: commands.Context, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingRequiredArgument):
        return await ctx.reply(embed=embed("Missing information", "Please check the command format."))
    if isinstance(error, commands.BotMissingPermissions):
        return await ctx.reply(embed=embed("Missing permissions", "DarWin lacks required permissions."))
    if isinstance(error, commands.Forbidden):
        return await ctx.reply(embed=embed("Action failed", "Discord denied this action. Check hierarchy and permissions."))
    await ctx.reply(embed=embed("Unexpected error", "Something went wrong. Check bot logs."))
    print(f"Error: {error}")


token = os.getenv("DISCORD_TOKEN")
if not token:
    raise RuntimeError("DISCORD_TOKEN secret is missing.")

bot.run(token)
