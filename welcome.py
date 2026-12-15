"""
Welcome / leave messages.

Shared by main.py (sends the messages when someone joins or leaves) and
dashboard.py (edits the settings and sends test messages), so both always
build the exact same message.

Each server has up to two configs: kind = "welcome" and kind = "leave".

Placeholders usable in text, embed title, description, footer and author:
  {user}         mention of the member (@Name)
  {username}     the member's name
  {displayname}  the member's server nickname (or name)
  {user_id}      the member's ID
  {server}       the server name
  {membercount}  the current member count
"""

import re

import database

KINDS = ("welcome", "leave")
MODES = ("text", "embed", "both")

PLACEHOLDERS = (
    ("{user}", "mentions the member"),
    ("{username}", "member name"),
    ("{displayname}", "server nickname"),
    ("{user_id}", "member ID"),
    ("{server}", "server name"),
    ("{membercount}", "member count"),
)

LIMITS = {
    "content": 2000,
    "embed_title": 256,
    "embed_description": 4096,
    "embed_footer": 2048,
    "embed_author": 256,
}

DEFAULTS = {
    "welcome": {
        "enabled": 0,
        "channel_id": None,
        "mode": "embed",
        "content": "Welcome {user}!",
        "embed_title": "Welcome to {server}!",
        "embed_description": (
            "Glad to have you here, {user}.\n"
            "You are member **#{membercount}**."
        ),
        "embed_color": "5865F2",
        "embed_footer": "",
        "embed_author": "",
        "embed_thumbnail": "",
        "embed_image": "",
        "use_avatar": 1,
    },
    "leave": {
        "enabled": 0,
        "channel_id": None,
        "mode": "embed",
        "content": "{username} has left the server.",
        "embed_title": "Goodbye!",
        "embed_description": (
            "**{username}** left {server}.\n"
            "We are now **{membercount}** members."
        ),
        "embed_color": "ED4245",
        "embed_footer": "",
        "embed_author": "",
        "embed_thumbnail": "",
        "embed_image": "",
        "use_avatar": 1,
    },
}

FIELDS = [
    "enabled", "channel_id", "mode", "content", "embed_title",
    "embed_description", "embed_color", "embed_footer", "embed_author",
    "embed_thumbnail", "embed_image", "use_avatar",
]


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def get_config(guild_id, kind):
    """Return the saved config as a dict (defaults filled in)."""
    config = dict(DEFAULTS[kind])
    config["saved"] = False
    with database.get_db() as db:
        row = db.execute(
            f"SELECT {', '.join(FIELDS)} FROM welcome_messages "
            "WHERE guild_id = ? AND kind = ?",
            (int(guild_id), kind),
        ).fetchone()
    if row:
        config.update(dict(zip(FIELDS, row)))
        config["saved"] = True
    return config


def save_config(guild_id, kind, config):
    values = [config[f] for f in FIELDS]
    placeholders = ", ".join("?" for _ in FIELDS)
    updates = ", ".join(f"{f} = excluded.{f}" for f in FIELDS)
    with database.get_db() as db:
        db.execute(
            f"INSERT INTO welcome_messages (guild_id, kind, {', '.join(FIELDS)}) "
            f"VALUES (?, ?, {placeholders}) "
            f"ON CONFLICT(guild_id, kind) DO UPDATE SET {updates}",
            [int(guild_id), kind, *values],
        )


# ---------------------------------------------------------------------------
# Small validators (shared by the dashboard form and the Discord commands)
# ---------------------------------------------------------------------------

def normalize_color(value):
    """'#ff0000' / 'FF0000' -> 'FF0000'. Empty -> default blurple."""
    value = (value or "").strip().lstrip("#") or "5865F2"
    if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
        raise ValueError("Embed colour must be a six-digit HEX value, like 5865F2.")
    return value.upper()


def check_url(value):
    if value and not re.match(r"^https?://", value, re.I):
        raise ValueError("Image URLs must start with http:// or https://.")


def check_content(config):
    """Return a problem description, or None if the message has something to send."""
    mode = config["mode"]
    if mode in ("text", "both") and not config["content"]:
        return "Write the message text, or switch to 'Embed only'."
    if mode in ("embed", "both") and not (
        config["embed_title"] or config["embed_description"] or config["embed_image"]
    ):
        return "The embed needs a title, a description or an image."
    return None


def check_ready(config):
    """Return a problem description if the message can't be sent yet."""
    if not config["channel_id"]:
        return "Choose a channel first."
    return check_content(config)


# ---------------------------------------------------------------------------
# Validation (used by the dashboard form)
# ---------------------------------------------------------------------------

def parse_form(form, kind, valid_channel_ids):
    """Turn submitted form data into a config dict. Raises ValueError."""
    mode = form.get("mode", "embed")
    if mode not in MODES:
        raise ValueError("Pick a valid message type.")

    config = {
        "enabled": 1 if form.get("enabled") else 0,
        "mode": mode,
        "content": form.get("content", "").strip(),
        "embed_title": form.get("embed_title", "").strip(),
        "embed_description": form.get("embed_description", "").strip(),
        "embed_color": form.get("embed_color", "").strip().lstrip("#") or "5865F2",
        "embed_footer": form.get("embed_footer", "").strip(),
        "embed_author": form.get("embed_author", "").strip(),
        "embed_thumbnail": form.get("embed_thumbnail", "").strip(),
        "embed_image": form.get("embed_image", "").strip(),
        "use_avatar": 1 if form.get("use_avatar") else 0,
    }

    channel_raw = form.get("channel_id", "").strip()
    if channel_raw:
        if not channel_raw.isdigit() or int(channel_raw) not in valid_channel_ids:
            raise ValueError("Pick a text channel from this server.")
        config["channel_id"] = int(channel_raw)
    else:
        config["channel_id"] = None

    for field, limit in LIMITS.items():
        if len(config[field]) > limit:
            raise ValueError(f"{field.replace('_', ' ').capitalize()} is over {limit} characters.")

    config["embed_color"] = normalize_color(config["embed_color"])

    for field in ("embed_thumbnail", "embed_image"):
        check_url(config[field])

    problem = check_content(config)
    if problem:
        raise ValueError(problem)

    if config["enabled"] and not config["channel_id"]:
        raise ValueError("Choose a channel before enabling this message.")

    return config


# ---------------------------------------------------------------------------
# Building the message
# ---------------------------------------------------------------------------

def fill(text, ctx):
    """Replace {placeholders}. Plain replace, so stray braces are harmless."""
    if not text:
        return ""
    for key, value in ctx.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def build_message(config, ctx, avatar_url=None):
    """
    Returns (content, embed_dict_or_None).

    ctx keys: user, username, displayname, user_id, server, membercount
    """
    mode = config["mode"]
    content = None
    embed = None

    if mode in ("text", "both") and config["content"]:
        content = fill(config["content"], ctx)[:LIMITS["content"]] or None

    if mode in ("embed", "both"):
        embed = {"color": int(config["embed_color"], 16)}
        title = fill(config["embed_title"], ctx)[:LIMITS["embed_title"]]
        description = fill(config["embed_description"], ctx)[:LIMITS["embed_description"]]
        if title:
            embed["title"] = title
        if description:
            embed["description"] = description
        footer = fill(config["embed_footer"], ctx)[:LIMITS["embed_footer"]]
        if footer:
            embed["footer"] = {"text": footer}
        author = fill(config["embed_author"], ctx)[:LIMITS["embed_author"]]
        if author:
            embed["author"] = {"name": author}
        if config["embed_thumbnail"]:
            embed["thumbnail"] = {"url": config["embed_thumbnail"]}
        elif config["use_avatar"] and avatar_url:
            embed["thumbnail"] = {"url": avatar_url}
        if config["embed_image"]:
            embed["image"] = {"url": config["embed_image"]}

    return content, embed


def member_context(member):
    """Placeholder values from a discord.py Member."""
    return {
        "user": member.mention,
        "username": member.name,
        "displayname": member.display_name,
        "user_id": member.id,
        "server": member.guild.name,
        "membercount": member.guild.member_count or len(member.guild.members),
    }
