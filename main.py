"""
Whisper bot for game private-submission channels. One bot can serve many
Discord servers; every server's links and settings are kept separately.

Behavior:
- Each player has a unique role (e.g. a role named after them) and a private
  submission channel. Admins link the two with /linkwhisperchannel.
- Players run /whisper in their own private channel to message another player.
- The target's private channel receives the full message.
- A public channel gets a contentless log: "X is whispering Y".

Files (next to main.py):
- whisper_data.json      Every server's links, public log channel, whispers
                         on/off and dead players, in one section per server ID.
                         Host-side only, created automatically. A server's
                         section is deleted when the bot leaves that server.
                         Data saved by a different bot account (another
                         token) is never deleted by the startup cleanup.
- whisper_access.json    Bot owner user IDs. Owners can run every admin command
                         in every server. Edit by hand; changes apply
                         immediately, no restart needed.
- command_sync.json      Remembers which commands were last registered with
                         Discord. Host-side only. Delete it to force a re-register.

.env:
- DISCORD_BOT_TOKEN      Required.
- TEST_GUILD_ID          Optional, for testing only. When set, commands are
                         registered ONLY in that one server (they show up
                         instantly). Leave it out to register them for every
                         server the bot is in.
"""

import asyncio
import os
import json
import hashlib
import re
import traceback
import discord
from discord import app_commands
from discord.utils import escape_mentions
from dotenv import load_dotenv

load_dotenv()  # reads a .env file in the same directory, if present

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "PUT_YOUR_TOKEN_HERE")

TEST_GUILD_ID = int(os.environ.get("TEST_GUILD_ID", "0") or "0")

DATA_FILE = "whisper_data.json"
ACCESS_FILE = "whisper_access.json"
SYNC_FILE = "command_sync.json"

# Longest whisper allowed. Discord messages cap at 2000 characters, and the
# bot adds a prefix like "**Whisper from Name:** ", so leave room for that.
MAX_WHISPER_LENGTH = 1800

NO_MENTIONS = discord.AllowedMentions(users=False, roles=False, everyone=False)

# server_id (str) -> that server's data:
#   "links":                 role_id (str) -> channel_id (int)
#   "public_log_channel_id": channel for "X is whispering Y" and night/day messages
#   "is_night":              when true, whispers are blocked in that server
#   "dead_role_ids":         roles marked dead with /dead, shown as "(dead)" in lists
#   "host_role_id":          members with this role can run /togglewhispers. Set via /sethostrole.
guild_data: dict[str, dict] = {}


# ---------------------------------------------------------------------------
# SAVING AND LOADING
# ---------------------------------------------------------------------------


def write_json(path: str, data):
    """Save to a temp file first, then swap it in, so a crash mid-save can't
    leave a half-written file behind."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path: str, default):
    """Read a JSON file. If it is missing, return default. If it is unreadable,
    keep a copy as <name>.corrupt, warn in the console, and return default."""
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        backup = path + ".corrupt"
        try:
            os.replace(path, backup)
        except OSError:
            backup = "(could not make a backup)"
        print(f"WARNING: {path} could not be read ({e}). Saved it as {backup} and started fresh.")
        return default


def load_data():
    global guild_data
    data = read_json(DATA_FILE, {})
    guild_data = data if isinstance(data, dict) else {}


def save_data():
    write_json(DATA_FILE, guild_data)


def gdata(guild_id: int) -> dict:
    """This server's section, with every field filled in."""
    g = guild_data.setdefault(str(guild_id), {})
    g.setdefault("links", {})
    g.setdefault("public_log_channel_id", None)
    g.setdefault("is_night", False)
    g.setdefault("dead_role_ids", [])
    g.setdefault("host_role_id", None)
    if client.user:
        g.setdefault("bot_id", client.user.id)
    return g


def links(guild_id: int) -> dict[str, int]:
    """This server's role_id (str) -> channel_id (int) links."""
    return gdata(guild_id)["links"]


def dead_roles(guild_id: int) -> list[str]:
    return gdata(guild_id)["dead_role_ids"]


def public_log_channel(guild: discord.Guild):
    """This server's public log channel. Only a channel in this same server is
    ever returned, so one server's whispers can't be posted in another."""
    channel_id = gdata(guild.id)["public_log_channel_id"]
    return guild.get_channel(channel_id) if channel_id else None


def remove_dead_links(guild: discord.Guild) -> list[str]:
    """Drop this server's links whose role or channel no longer exists.
    Returns descriptions of what was removed."""
    # Only trust the cache when the server is fully loaded; otherwise every
    # link would look dead and get wiped.
    if guild is None or guild.unavailable or not guild.roles or str(guild.id) not in guild_data:
        return []
    server_links = links(guild.id)
    removed = []
    for role_id, channel_id in list(server_links.items()):
        role = guild.get_role(int(role_id))
        channel = guild.get_channel(channel_id)
        if role is None or channel is None:
            what = []
            if role is None:
                what.append("role deleted")
            if channel is None:
                what.append("channel deleted")
            label = f"**{role.name}**" if role else f"role {role_id}"
            removed.append(f"{label} ({', '.join(what)})")
            del server_links[role_id]
    if removed:
        save_data()
        print(f"Removed dead link(s) in server {guild.id}: " + "; ".join(removed))
    return removed


def forget_guild(guild_id: str, reason: str):
    """Delete everything saved for one server."""
    if guild_data.pop(str(guild_id), None) is not None:
        save_data()
        print(f"Deleted saved data for server {guild_id} ({reason}).")


def owner_ids() -> set[int]:
    """Read whisper_access.json fresh each time, so edits apply without a restart."""
    data = read_json(ACCESS_FILE, {}) if os.path.exists(ACCESS_FILE) else {}
    try:
        return {int(x) for x in data.get("owner_user_ids", [])}
    except (AttributeError, ValueError, TypeError) as e:
        print(f"Could not read {ACCESS_FILE}: {e}")
        return set()


def role_registered_to_channel(guild_id: int, channel_id: int):
    """Return the role_id (int) registered to this channel in this server, if any."""
    for role_id, cid in links(guild_id).items():
        if cid == channel_id:
            return int(role_id)
    return None


def can_admin(user) -> bool:
    """Bot owners everywhere, or anyone with Manage Server in this server."""
    if user.id in owner_ids():
        return True
    perms = getattr(user, "guild_permissions", None)
    return bool(perms and perms.manage_guild)


def is_admin():
    async def predicate(interaction: discord.Interaction) -> bool:
        if can_admin(interaction.user):
            return True
        raise app_commands.MissingPermissions(["manage_guild"])

    return app_commands.check(predicate)


def is_host(user, guild_id: int) -> bool:
    """Has this server's host role (set with /sethostrole)."""
    host_role_id = gdata(guild_id)["host_role_id"]
    return bool(host_role_id) and any(r.id == host_role_id for r in getattr(user, "roles", []))


def is_admin_or_host():
    """Admins (see can_admin) or anyone with this server's host role."""
    async def predicate(interaction: discord.Interaction) -> bool:
        if can_admin(interaction.user) or is_host(interaction.user, interaction.guild_id):
            return True
        raise app_commands.MissingPermissions(["manage_guild"])

    return app_commands.check(predicate)


NO_ACCESS_HINT = (
    "Add the bot to that channel's permissions with View Channel and Send Messages, "
    "or add it once to the channel's category."
)


def bot_can_post(channel) -> bool:
    """Whether the bot can see and send messages in this channel. Private channels
    often hide it unless the bot (or its category) is given access."""
    me = getattr(channel.guild, "me", None)
    if me is None:
        return True  # can't tell, so don't warn
    perms = channel.permissions_for(me)
    return perms.view_channel and perms.send_messages


async def safe_send(channel, content: str, label: str, **kwargs) -> bool:
    """Send a message; on failure, log to the console and return False instead of crashing."""
    try:
        await channel.send(content, **kwargs)
        return True
    except discord.HTTPException as e:
        print(f"Failed to send to {label} (channel {getattr(channel, 'id', '?')}): {e}")
        return False


class ConfirmView(discord.ui.View):
    """Confirm / Cancel buttons that only the person who ran the command can press."""

    def __init__(self, user_id: int, on_confirm, timeout: float = 60):
        super().__init__(timeout=timeout)
        self.user_id = user_id
        self.on_confirm = on_confirm

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the person who ran the command can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Working...", view=None)
        result = await self.on_confirm(interaction)
        await interaction.edit_original_response(content=result)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was changed.", view=None)


def norm(text: str) -> str:
    """Lowercase and drop spaces/punctuation, so 'Dan Private', 'dan-private' and 'danprivate' match."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def chunk_lines(lines: list[str], limit: int = 1900) -> list[str]:
    """Join lines into messages that stay under Discord's 2000-character limit."""
    chunks, current = [], ""
    for line in lines:
        if current and len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


HELP_TEXT = """**Whisper Bot Help**

__**Whispers**__
`/whisper`: use it in your own private channel. Pick a player and type your message. Whispers are blocked at night.

__**Help**__
`/whisperhelp`: this message. Only you see it."""


# ---------------------------------------------------------------------------
# BOT
# ---------------------------------------------------------------------------

# No privileged intents: Server Members and Message Content can stay OFF in the
# Developer Portal. Slash commands bring the user's roles with them, and /dead
# is given the member to take the role from.
intents = discord.Intents.default()


class WhisperClient(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        load_data()
        test_guild = discord.Object(id=TEST_GUILD_ID) if TEST_GUILD_ID else None
        if test_guild:
            self.tree.copy_global_to(guild=test_guild)

        # Only re-register commands with Discord when they changed. Discord limits
        # how often this can happen per day, and frequent restarts can hit that.
        # Delete command_sync.json on the host to force a re-register.
        fingerprint = self.command_fingerprint(test_guild)
        saved = read_json(SYNC_FILE, {})
        if isinstance(saved, dict) and saved.get("fingerprint") == fingerprint:
            print(f"Commands unchanged, skipped re-registering ({len(self.tree.get_commands(guild=test_guild))} command(s)).")
            return

        if test_guild:
            synced = await self.tree.sync(guild=test_guild)
            print(f"TEST MODE: synced {len(synced)} command(s) to test server {TEST_GUILD_ID} only.")
        else:
            synced = await self.tree.sync()
            print(f"Synced {len(synced)} command(s) for every server (the first time can take up to an hour to appear).")
        write_json(SYNC_FILE, {"fingerprint": fingerprint})

    def command_fingerprint(self, guild) -> str:
        commands = self.tree.get_commands(guild=guild)
        try:
            payload = [c.to_dict(self.tree) for c in commands]
        except TypeError:  # older discord.py
            payload = [c.to_dict() for c in commands]
        blob = json.dumps({"guild": TEST_GUILD_ID, "commands": payload}, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    async def on_ready(self):
        # Each server's section records which bot account saved it ("bot_id").
        # Startup cleanup only deletes sections saved by THIS bot for servers it
        # is no longer in. Sections saved by a different bot (for example after
        # launching with another bot's token) are always kept.
        me = self.user.id
        current = {str(g.id) for g in self.guilds}
        claimed, kept = False, 0
        for guild_id, section in list(guild_data.items()):
            if guild_id in current:
                if section.get("bot_id") != me:
                    section["bot_id"] = me  # this bot is in the server now, so it owns the data
                    claimed = True
            elif section.get("bot_id") == me:
                forget_guild(guild_id, "the bot is no longer in it")
            else:
                kept += 1
        if claimed:
            save_data()
        if kept:
            print(f"Kept saved data for {kept} server(s) saved by a different bot account.")
        for g in self.guilds:
            remove_dead_links(g)
        total = sum(len(g.get("links", {})) for g in guild_data.values())
        print(f"Ready. In {len(self.guilds)} server(s), {total} linked role(s).")

    async def on_guild_join(self, guild: discord.Guild):
        # If this server has data saved by another bot account, take it over.
        section = guild_data.get(str(guild.id))
        if section is not None and section.get("bot_id") != self.user.id:
            section["bot_id"] = self.user.id
            save_data()

    async def on_guild_remove(self, guild: discord.Guild):
        # Kicked, banned, or the server was deleted. (A Discord outage does not
        # trigger this, so data is never lost just because a server is down.)
        forget_guild(str(guild.id), "the bot was removed from it")

    async def on_guild_role_delete(self, role: discord.Role):
        remove_dead_links(role.guild)
        section = guild_data.get(str(role.guild.id))
        if section and section.get("host_role_id") == role.id:
            section["host_role_id"] = None
            save_data()
            print(f"Host role deleted in server {role.guild.id}; host role cleared.")

    async def on_guild_channel_delete(self, channel):
        remove_dead_links(channel.guild)


client = WhisperClient()


async def reply(interaction: discord.Interaction, content: str):
    """Ephemeral reply that works whether or not the interaction was already acknowledged."""
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=True)
    else:
        await interaction.response.send_message(content, ephemeral=True)


@client.tree.error
async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        await reply(interaction, "You do not have permissions")
        return
    if isinstance(error, app_commands.NoPrivateMessage):
        await reply(interaction, "This command can only be used in the server.")
        return
    print(f"Error in /{interaction.command.name if interaction.command else '?'}:")
    traceback.print_exception(type(error), error, error.__traceback__)
    try:
        await reply(interaction, "Something went wrong. Ask the host to check the bot console.")
    except discord.HTTPException:
        pass


# ---------------------------------------------------------------------------
# ADMIN COMMANDS
# ---------------------------------------------------------------------------


@client.tree.command(
    name="linkwhisperchannel",
    description="(Admin) Link a private channel to a player's role for whispering.",
)
@app_commands.describe(channel="The player's private submission channel", role="The player's unique role")
@app_commands.guild_only()
@is_admin()
async def linkwhisperchannel(
    interaction: discord.Interaction, channel: discord.TextChannel, role: discord.Role
):
    server_links = links(interaction.guild_id)
    notes = []
    # A channel can only belong to one role: drop any other role linked to it.
    for other_id, cid in list(server_links.items()):
        if cid == channel.id and other_id != str(role.id):
            other = interaction.guild.get_role(int(other_id))
            other_name = other.name if other else f"deleted role {other_id}"
            del server_links[other_id]
            notes.append(f"{channel.mention} was linked to **{other_name}**. That link was removed.")

    old_channel_id = server_links.get(str(role.id))
    if old_channel_id and old_channel_id != channel.id:
        notes.append(f"**{role.name}** was linked to <#{old_channel_id}>. It now uses {channel.mention} instead.")

    server_links[str(role.id)] = channel.id
    dead = dead_roles(interaction.guild_id)
    if str(role.id) in dead:
        dead.remove(str(role.id))
        notes.append(f"**{role.name}** was marked dead and is now back in the game.")
    save_data()
    text = f"Linked {channel.mention} to role **{role.name}**."
    if not bot_can_post(channel):
        notes.append(
            f"**Warning:** I can't see or post in {channel.mention}, so whispers to and from it will fail. "
            + NO_ACCESS_HINT
        )
    if notes:
        text += "\n" + "\n".join(notes)
    await interaction.response.send_message(text, ephemeral=True)


@client.tree.command(
    name="unlinkwhisperchannel",
    description="(Admin) Remove a role's link to its private whisper channel.",
)
@app_commands.describe(role="The player's role to unlink")
@app_commands.guild_only()
@is_admin()
async def unlinkwhisperchannel(interaction: discord.Interaction, role: discord.Role):
    server_links = links(interaction.guild_id)
    if str(role.id) not in server_links:
        await interaction.response.send_message(
            f"**{role.name}** isn't linked to any channel.", ephemeral=True
        )
        return

    del server_links[str(role.id)]
    save_data()
    await interaction.response.send_message(
        f"Unlinked **{role.name}** from its whisper channel.", ephemeral=True
    )


@client.tree.command(
    name="list",
    description="(Admin) List every role in this server linked to a whisper channel.",
)
@app_commands.guild_only()
@is_admin()
async def list_links(interaction: discord.Interaction):
    removed = remove_dead_links(interaction.guild)
    removed_note = f"\nRemoved {len(removed)} dead link(s): " + "; ".join(removed) if removed else ""

    server_links = links(interaction.guild_id)
    if not server_links:
        await interaction.response.send_message("No roles are linked." + removed_note, ephemeral=True)
        return

    lines, no_access = [], 0
    for role_id, channel_id in server_links.items():
        role = interaction.guild.get_role(int(role_id))
        channel = interaction.guild.get_channel(channel_id)
        role_text = f"**{role.name}**" if role else f"(deleted role {role_id})"
        channel_text = channel.mention if channel else f"(deleted channel {channel_id})"
        if channel and not bot_can_post(channel):
            channel_text += " (bot can't post here)"
            no_access += 1
        lines.append(f"{role_text} - {channel_text}")
    lines.sort(key=str.lower)
    header = f"Linked roles ({len(lines)}):"
    if no_access:
        lines.append(f"**{no_access} channel(s) the bot can't post in.** " + NO_ACCESS_HINT)

    # Split into chunks under Discord's 2000-character limit.
    chunks, current = [], header
    for line in lines:
        if len(current) + len(line) + 1 > 1900:
            chunks.append(current)
            current = line
        else:
            current += "\n" + line
    chunks.append(current)
    if removed_note:
        chunks.append(removed_note.strip())

    await interaction.response.send_message(chunks[0], ephemeral=True)
    for chunk in chunks[1:]:
        await interaction.followup.send(chunk, ephemeral=True)


@client.tree.command(
    name="setpubliclogchannel",
    description="(Admin) Set the public channel that logs who is whispering whom.",
)
@app_commands.describe(channel="The public channel for whisper logs and night/day announcements")
@app_commands.guild_only()
@is_admin()
async def setpubliclogchannel(interaction: discord.Interaction, channel: discord.TextChannel):
    gdata(interaction.guild_id)["public_log_channel_id"] = channel.id
    save_data()
    text = f"{channel.mention} is now the public whisper log channel."
    if not bot_can_post(channel):
        text += f"\n**Warning:** I can't see or post in {channel.mention}, so nothing will be logged there. " + NO_ACCESS_HINT
    await interaction.response.send_message(text, ephemeral=True)


@client.tree.command(
    name="sethostrole",
    description="(Admin) Set the role whose members can run /togglewhispers. Leave empty to clear it.",
)
@app_commands.describe(role="The host role. Leave empty to remove the host role.")
@app_commands.guild_only()
@is_admin()
async def sethostrole(interaction: discord.Interaction, role: discord.Role | None = None):
    gdata(interaction.guild_id)["host_role_id"] = role.id if role else None
    save_data()
    if role:
        text = f"**{role.name}** is now the host role. Members with it can use /togglewhispers."
    else:
        text = "Host role removed. Only admins can use /togglewhispers now."
    await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_MENTIONS)


@client.tree.command(name="togglewhispers", description="(Host) Toggle night/day. Whispers are blocked during the night.")
@app_commands.guild_only()
@is_admin_or_host()
async def togglewhispers(interaction: discord.Interaction):
    g = gdata(interaction.guild_id)
    g["is_night"] = not g["is_night"]
    save_data()

    announcement = "It is now nighttime." if g["is_night"] else "It is now daytime."
    # Acknowledge first so Discord's 3-second limit can't be missed.
    await interaction.response.send_message(announcement, ephemeral=True)

    public_channel = public_log_channel(interaction.guild)
    if public_channel:
        if not await safe_send(public_channel, announcement, "public log"):
            await interaction.followup.send(
                "Couldn't post the announcement in the public log channel. Check the bot's permissions there.",
                ephemeral=True,
            )
    else:
        await interaction.followup.send(
            "No public log channel is set, so nothing was announced. Use /setpubliclogchannel.",
            ephemeral=True,
        )


@client.tree.command(name="whisperhelp", description="List the bot's player commands. Only you see the answer.")
async def whisperhelp(interaction: discord.Interaction):
    chunks = chunk_lines(HELP_TEXT.split("\n"))
    await interaction.response.send_message(chunks[0], ephemeral=True)
    for chunk in chunks[1:]:
        await interaction.followup.send(chunk, ephemeral=True)


# ---------------------------------------------------------------------------
# GAME MANAGEMENT
# ---------------------------------------------------------------------------


def game_role_ids(guild_id: int) -> list[str]:
    """Roles that belong to this server's game: linked players plus players marked dead."""
    return list(dict.fromkeys([*links(guild_id), *sorted(dead_roles(guild_id))]))


async def game_role_autocomplete(interaction: discord.Interaction, current: str):
    """Only offer game roles (linked or dead), so other server roles never show up."""
    if interaction.guild is None:
        return []
    server_links, dead = links(interaction.guild_id), dead_roles(interaction.guild_id)
    q = current.lower()
    choices = []
    for role_id in game_role_ids(interaction.guild_id):
        role = interaction.guild.get_role(int(role_id))
        if role is None or q not in role.name.lower():
            continue
        label = role.name + (" (dead)" if role_id in dead and role_id not in server_links else "")
        choices.append(app_commands.Choice(name=label[:100], value=role_id))
    choices.sort(key=lambda c: c.name.lower())
    return choices[:25]


def find_game_role(guild: discord.Guild, value: str):
    """Turn an autocomplete value (role ID) or a typed name into a game role, or None."""
    value = (value or "").strip()
    ids = game_role_ids(guild.id)
    if value in ids:
        return guild.get_role(int(value))
    for role_id in ids:
        role = guild.get_role(int(role_id))
        if role and role.name.lower() == value.lower():
            return role
    return None


NOT_A_GAME_ROLE = "That isn't a game role. Pick a player from the list."


@client.tree.command(name="dead", description="(Admin) Mark a player dead: unlink their channel and remove their role.")
@app_commands.describe(
    player="The dead player's role (the role itself is kept)",
    member="The person to take the role from. Leave empty to only unlink and mark dead.",
)
@app_commands.autocomplete(player=game_role_autocomplete)
@app_commands.guild_only()
@is_admin()
async def dead(interaction: discord.Interaction, player: str, member: discord.Member | None = None):
    role = find_game_role(interaction.guild, player)
    if role is None:
        await interaction.response.send_message(NOT_A_GAME_ROLE, ephemeral=True)
        return
    if member is not None and role.id not in [r.id for r in member.roles]:
        await interaction.response.send_message(
            f"{member.display_name} doesn't have the **{role.name}** role. Check you picked the right person.",
            ephemeral=True,
        )
        return
    guild_id = interaction.guild_id
    members = [member] if member else []
    channel_id = links(guild_id).get(str(role.id))
    summary = [f"Mark **{role.name}** as dead?"]
    summary.append(f"- Unlink <#{channel_id}>" if channel_id else "- Not linked to a channel")
    if member:
        summary.append(f"- Remove the role from: {member.display_name}")
    else:
        summary.append("- No member picked, so the role is not taken from anyone")
    summary.append("The role itself is not deleted.")

    async def do_it(button_interaction: discord.Interaction) -> str:
        lines = [f"**{role.name}** is dead."]
        if links(guild_id).pop(str(role.id), None) is not None:
            lines.append("Channel unlinked.")
        dead = dead_roles(guild_id)
        if str(role.id) not in dead:
            dead.append(str(role.id))
        save_data()
        removed, failed = [], []
        for member in members:
            try:
                await member.remove_roles(role, reason=f"/dead by {interaction.user}")
                removed.append(member.display_name)
            except discord.HTTPException as e:
                print(f"/dead: could not remove {role.name} from {member}: {e}")
                failed.append(member.display_name)
        if removed:
            lines.append("Role removed from: " + ", ".join(removed))
        if failed:
            lines.append(
                "Could not remove the role from: " + ", ".join(failed) + ". The bot needs the Manage Roles "
                "permission, and its own role must be above this role in Server Settings > Roles."
            )
        return "\n".join(lines)

    await interaction.response.send_message(
        "\n".join(summary), view=ConfirmView(interaction.user.id, do_it), ephemeral=True
    )


@client.tree.command(name="resetwhisperlinks", description="(Admin) Clear this server's links and dead players, and set it to day.")
@app_commands.guild_only()
@is_admin()
async def resetwhisperlinks(interaction: discord.Interaction):
    guild_id = interaction.guild_id

    async def do_it(button_interaction: discord.Interaction) -> str:
        g = gdata(guild_id)
        count = len(g["links"])
        g["links"].clear()
        g["dead_role_ids"].clear()
        g["is_night"] = False
        save_data()
        print(f"/resetwhisperlinks by {interaction.user} in server {guild_id}: cleared {count} link(s) and dead players.")
        return f"Reset done. Removed {count} link(s) in this server, cleared dead players, and set it to day."

    await interaction.response.send_message(
        f"Reset this server? This removes all {len(links(guild_id))} link(s) in this server and the dead list, "
        "and sets it to day.\nRoles, channels and the public log channel are not touched. Other servers are not affected.",
        view=ConfirmView(interaction.user.id, do_it),
        ephemeral=True,
    )


def autolink_matches(guild: discord.Guild, category: discord.CategoryChannel | None):
    """Match private channels to player roles by name. Returns (matches, ambiguous)."""
    server_links = links(guild.id)
    linked_channels = set(server_links.values())
    roles = [
        r for r in guild.roles
        if not r.is_default() and not r.managed
        and not r.permissions.administrator and not r.permissions.manage_guild
        and str(r.id) not in server_links and len(norm(r.name)) >= 3
    ]
    channels = [
        c for c in (category.text_channels if category else guild.text_channels)
        if c.id not in linked_channels
    ]
    # Each channel picks the role whose name it equals or starts with (longest name wins).
    by_role: dict[int, list] = {}
    for channel in channels:
        cname = norm(channel.name)
        best = None
        for role in roles:
            rname = norm(role.name)
            if cname == rname or cname.startswith(rname):
                if best is None or len(rname) > len(norm(best.name)):
                    best = role
        if best:
            by_role.setdefault(best.id, []).append(channel)
    matches, ambiguous = [], []
    for role_id, chans in by_role.items():
        role = guild.get_role(role_id)
        exact = [c for c in chans if norm(c.name) == norm(role.name)]
        if len(chans) == 1:
            matches.append((role, chans[0]))
        elif len(exact) == 1:
            matches.append((role, exact[0]))
        else:
            ambiguous.append((role, chans))
    matches.sort(key=lambda m: m[0].name.lower())
    return matches, ambiguous


@client.tree.command(name="autolink", description="(Admin, experimental) Link channels to roles by matching their names.")
@app_commands.describe(category="Only look at channels in this category (recommended)")
@app_commands.guild_only()
@is_admin()
async def autolink(interaction: discord.Interaction, category: discord.CategoryChannel | None = None):
    guild_id = interaction.guild_id
    matches, ambiguous = autolink_matches(interaction.guild, category)
    if not matches:
        text = "No new matches found. Channel names need to equal or start with the role name, e.g. #dan-private for @dan."
        if ambiguous:
            text += "\nUnclear: " + "; ".join(f"**{r.name}** fits " + ", ".join(c.mention for c in cs) for r, cs in ambiguous)
        await interaction.response.send_message(text[:1990], ephemeral=True)
        return

    lines = ["**Experimental.** Link these? Check every line first."]
    lines += [f"**{r.name}** - {c.mention}" + ("" if bot_can_post(c) else " (bot can't post here)") for r, c in matches]
    no_access = sum(1 for _, c in matches if not bot_can_post(c))
    if no_access:
        lines.append(f"**{no_access} of these channel(s) the bot can't post in.** They will be linked, but whispers will fail until you fix it. " + NO_ACCESS_HINT)
    if ambiguous:
        lines.append("Skipped (more than one channel fits): " + "; ".join(
            f"**{r.name}** fits " + ", ".join(c.mention for c in cs) for r, cs in ambiguous))
    lines.append("Already linked roles and channels are left alone. Fix any mistakes afterwards with /linkwhisperchannel or /unlinkwhisperchannel.")
    text = "\n".join(lines)
    if len(text) > 1990:
        text = text[:1950] + "\n...(list cut short)"

    async def do_it(button_interaction: discord.Interaction) -> str:
        server_links = links(guild_id)
        count = 0
        for role, channel in matches:
            if str(role.id) in server_links or channel.id in server_links.values():
                continue  # changed since the preview
            server_links[str(role.id)] = channel.id
            count += 1
        save_data()
        result = f"Linked {count} role(s). Use /list to check."
        if no_access:
            result += f"\n{no_access} of them the bot can't post in yet; /list marks them."
        return result

    await interaction.response.send_message(text, view=ConfirmView(interaction.user.id, do_it), ephemeral=True)


ADMIN_HELP_TEXT = """**Whisper Bot Admin Help**

__**Setup**__
`/linkwhisperchannel`: link a player's role to their private channel.
`/unlinkwhisperchannel`: remove a link.
`/autolink`: (experimental) link channels to roles by matching names. Shows a preview first.
`/list`: show every link.
`/setpubliclogchannel`: where "X is whispering Y" and day/night messages go.
`/sethostrole`: the role whose members can use /togglewhispers. Leave it empty to remove it.
-# Tip: keep the player channels in one category and add the bot to that category's permissions once (View Channel, Send Messages). The bot warns you about any channel it can't use.

__**During the game**__
`/togglewhispers`: switch between day and night. Night blocks whispers. (Admins and the host role.)
`/dead`: unlink a dead player's channel. Pick the member too, to take the role from them (the role itself is kept). Asks to confirm.
-# For /dead to take a role away, the bot needs the Manage Roles permission, and the bot's role must be ABOVE the player roles in Server Settings > Roles.

__**After the game**__
`/resetwhisperlinks`: clear this server's links and dead players, and set it to day. Asks to confirm.

-# Everything here only affects this server. Needs the Manage Server permission, except where it says host role. Players' commands are in /whisperhelp."""


@client.tree.command(name="adminhelp", description="(Admin or host) List the admin commands.")
@app_commands.guild_only()
@is_admin_or_host()
async def adminhelp(interaction: discord.Interaction):
    await interaction.response.send_message(ADMIN_HELP_TEXT, ephemeral=True)


# ---------------------------------------------------------------------------
# WHISPER
# ---------------------------------------------------------------------------


def find_linked_role(guild: discord.Guild, value: str):
    """Turn the /whisper 'player' value into a role linked in this server.

    Normally the value is a role ID picked from the autocomplete list. If the
    player typed a name instead, match it against linked role names.
    """
    server_links = links(guild.id)
    value = value.strip()
    if value in server_links:
        return guild.get_role(int(value))
    lowered = value.lower()
    for role_id in server_links:
        role = guild.get_role(int(role_id))
        if role and role.name.lower() == lowered:
            return role
    return None


async def linked_player_autocomplete(interaction: discord.Interaction, current: str):
    """Only offer roles linked in this server (excluding the sender's own)."""
    if interaction.guild is None:
        return []
    current = current.lower()
    choices = []
    for role_id, channel_id in links(interaction.guild_id).items():
        if channel_id == interaction.channel_id:
            continue
        role = interaction.guild.get_role(int(role_id))
        if role and current in role.name.lower():
            choices.append(app_commands.Choice(name=role.name[:100], value=role_id))
    choices.sort(key=lambda c: c.name.lower())
    return choices[:25]  # Discord shows at most 25


@client.tree.command(name="whisper", description="Privately whisper another player.")
@app_commands.describe(player="The player to whisper to", message="Your message")
@app_commands.autocomplete(player=linked_player_autocomplete)
@app_commands.guild_only()
async def whisper(
    interaction: discord.Interaction,
    player: str,
    message: app_commands.Range[str, 1, MAX_WHISPER_LENGTH],
):
    guild = interaction.guild
    if gdata(guild.id)["is_night"]:
        await interaction.response.send_message(
            "Whispers cannot be sent during the night.", ephemeral=True
        )
        return

    sender = interaction.user
    channel_id = interaction.channel_id
    message = escape_mentions(message)

    sender_role_id = role_registered_to_channel(guild.id, channel_id)
    if sender_role_id is None or sender_role_id not in [r.id for r in sender.roles]:
        await interaction.response.send_message(
            "You can only whisper from your own private submission channel.",
            ephemeral=True,
        )
        return

    role = find_linked_role(guild, player)
    if role is None:
        await interaction.response.send_message(
            "That player isn't linked to a private channel. Pick a name from the list.",
            ephemeral=True,
        )
        return

    target_channel_id = links(guild.id)[str(role.id)]
    if target_channel_id == channel_id:
        await interaction.response.send_message("You can't whisper to yourself.", ephemeral=True)
        return

    target_channel = guild.get_channel(target_channel_id)
    if target_channel is None:
        await interaction.response.send_message(
            "Couldn't find the target's channel. Check the linked channel still exists.",
            ephemeral=True,
        )
        return

    # All checks passed. Acknowledge now so Discord's 3-second limit can't be missed
    # while the messages below are being sent.
    await interaction.response.defer(ephemeral=True, thinking=True)

    sender_role = guild.get_role(sender_role_id)
    sender_label = sender_role.name if sender_role else sender.display_name

    # 1. Deliver full message to the target's private channel. If this fails, stop
    #    so the logs never show a whisper that wasn't actually delivered.
    if not await safe_send(
        target_channel,
        f"**Whisper from {sender_label}:** {message}",
        "target channel",
        allowed_mentions=NO_MENTIONS,
    ):
        await interaction.followup.send(
            "Your whisper could not be delivered. Tell the host.", ephemeral=True
        )
        return

    # Target got it, so tell the sender now instead of making them wait for the copies.
    await interaction.followup.send("Whisper sent.", ephemeral=True)

    # 2-3 go out at the same time. Failures only go to the console.
    sends = []

    # 2. Public log (this server's) — no content, just the fact a whisper happened.
    public_channel = public_log_channel(guild)
    if public_channel:
        sends.append(safe_send(
            public_channel,
            f"{sender_label} is whispering {role.name}",
            "public log",
            allowed_mentions=NO_MENTIONS,
        ))

    # 3. Paper trail in the sender's own channel.
    sends.append(safe_send(
        interaction.channel,
        f"**You whispered {role.name}:** {message}",
        "sender channel",
        allowed_mentions=NO_MENTIONS,
    ))

    await asyncio.gather(*sends)


if __name__ == "__main__":
    client.run(BOT_TOKEN)
