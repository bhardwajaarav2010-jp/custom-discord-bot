"""
/welcome and /leave - set up the join / leave messages from inside Discord.

Both commands open a private control panel (only the admin who ran the
command can use it). Every change is saved straight to the database, the
same one the dashboard uses, so the website and Discord always match.

main.py calls register(bot) once and uses send_welcome_or_leave() from its
on_member_join / on_member_remove events.
"""

import discord
from discord import app_commands

import welcome

KIND_NAMES = {"welcome": "Welcome", "leave": "Leave"}
MODE_NAMES = {
    "text": "Normal text only",
    "embed": "Embed only",
    "both": "Text + embed",
}
NO_PINGS = discord.AllowedMentions(everyone=False, roles=False, users=True)


# =========================
# SENDING
# =========================

async def post_message(channel, member, config):
    """Build and send the message. Returns False if there was nothing to send."""
    content, embed_data = welcome.build_message(
        config,
        welcome.member_context(member),
        avatar_url=member.display_avatar.url
    )

    if not content and not embed_data:
        return False

    await channel.send(
        content=content,
        embed=discord.Embed.from_dict(embed_data) if embed_data else None,
        allowed_mentions=NO_PINGS
    )
    return True


async def send_welcome_or_leave(member, kind):
    """Called by the bot when someone joins or leaves."""
    if member.bot:
        return

    config = welcome.get_config(member.guild.id, kind)

    if not config["saved"] or not config["enabled"] or not config["channel_id"]:
        return

    channel = member.guild.get_channel(config["channel_id"])

    if channel is None:
        return

    try:
        await post_message(channel, member, config)
    except discord.HTTPException as error:
        print(f"Could not send {kind} message in {member.guild.id}: {error}")


# =========================
# HELPERS
# =========================

def short(value, limit=250):
    value = (value or "").replace("```", "'''").strip()

    if not value:
        return "*not set*"

    if len(value) > limit:
        value = value[:limit - 1] + "…"

    return f"```{value}```"


def save_fields(guild_id, kind, **fields):
    config = welcome.get_config(guild_id, kind)
    config.update(fields)
    welcome.save_config(guild_id, kind, config)
    return config


# =========================
# MODALS
# =========================

class TextForm(discord.ui.Modal):

    def __init__(self, panel, config):
        super().__init__(title=f"{KIND_NAMES[panel.kind]} message text")
        self.panel = panel

        self.content = discord.ui.TextInput(
            label="Message text",
            style=discord.TextStyle.paragraph,
            default=config["content"][:2000],
            max_length=2000,
            required=True,
            placeholder="Welcome {user} to {server}!"
        )
        self.add_item(self.content)

    async def on_submit(self, interaction):
        save_fields(
            interaction.guild_id,
            self.panel.kind,
            content=self.content.value.strip()
        )
        await self.panel.refresh(interaction)


class EmbedForm(discord.ui.Modal):

    def __init__(self, panel, config):
        super().__init__(title=f"{KIND_NAMES[panel.kind]} embed")
        self.panel = panel

        self.title_input = discord.ui.TextInput(
            label="Title",
            default=config["embed_title"][:256],
            max_length=256,
            required=False
        )
        self.description = discord.ui.TextInput(
            label="Description",
            style=discord.TextStyle.paragraph,
            default=config["embed_description"][:4000],
            max_length=4000,
            required=False
        )
        self.color = discord.ui.TextInput(
            label="Colour (HEX)",
            default=config["embed_color"],
            max_length=7,
            required=False,
            placeholder="5865F2"
        )
        self.author = discord.ui.TextInput(
            label="Author name",
            default=config["embed_author"][:256],
            max_length=256,
            required=False
        )
        self.footer = discord.ui.TextInput(
            label="Footer",
            default=config["embed_footer"][:2048],
            max_length=2048,
            required=False
        )

        for item in (
            self.title_input, self.description, self.color,
            self.author, self.footer
        ):
            self.add_item(item)

    async def on_submit(self, interaction):
        try:
            color = welcome.normalize_color(self.color.value)
        except ValueError as error:
            await interaction.response.send_message(
                f"❌ {error} Nothing was changed.",
                ephemeral=True
            )
            return

        save_fields(
            interaction.guild_id,
            self.panel.kind,
            embed_title=self.title_input.value.strip(),
            embed_description=self.description.value.strip(),
            embed_color=color,
            embed_author=self.author.value.strip(),
            embed_footer=self.footer.value.strip()
        )
        await self.panel.refresh(interaction)


class ImagesForm(discord.ui.Modal):

    def __init__(self, panel, config):
        super().__init__(title=f"{KIND_NAMES[panel.kind]} embed images")
        self.panel = panel

        self.thumbnail = discord.ui.TextInput(
            label="Thumbnail URL (replaces the avatar)",
            default=config["embed_thumbnail"],
            max_length=500,
            required=False,
            placeholder="https://..."
        )
        self.image = discord.ui.TextInput(
            label="Main image URL",
            default=config["embed_image"],
            max_length=500,
            required=False,
            placeholder="https://..."
        )
        self.add_item(self.thumbnail)
        self.add_item(self.image)

    async def on_submit(self, interaction):
        thumbnail = self.thumbnail.value.strip()
        image = self.image.value.strip()

        try:
            welcome.check_url(thumbnail)
            welcome.check_url(image)
        except ValueError as error:
            await interaction.response.send_message(
                f"❌ {error} Nothing was changed.",
                ephemeral=True
            )
            return

        save_fields(
            interaction.guild_id,
            self.panel.kind,
            embed_thumbnail=thumbnail,
            embed_image=image
        )
        await self.panel.refresh(interaction)


# =========================
# CONTROL PANEL
# =========================

class WelcomePanel(discord.ui.View):

    def __init__(self, owner_id, guild, kind):
        super().__init__(timeout=900)
        self.owner_id = owner_id
        self.guild = guild
        self.kind = kind
        self.sync(welcome.get_config(guild.id, kind))

    # ---- state -> UI ----

    def sync(self, config):
        mode = config["mode"]

        for option in self.mode_select.options:
            option.default = option.value == mode

        self.edit_text.disabled = mode == "embed"
        self.edit_embed.disabled = mode == "text"
        self.edit_images.disabled = mode == "text"
        self.avatar.disabled = mode == "text"

        self.avatar.label = (
            "Avatar thumbnail: ON" if config["use_avatar"]
            else "Avatar thumbnail: OFF"
        )
        self.avatar.style = (
            discord.ButtonStyle.success if config["use_avatar"]
            else discord.ButtonStyle.secondary
        )

        self.toggle.label = "Disable" if config["enabled"] else "Enable"
        self.toggle.style = (
            discord.ButtonStyle.danger if config["enabled"]
            else discord.ButtonStyle.success
        )

    def status_embed(self, config):
        name = KIND_NAMES[self.kind]

        embed = discord.Embed(
            title=f"{name} message setup",
            description=(
                "Use the menus and buttons below. Every change is saved "
                "instantly and also shows up on the website dashboard.\n"
                "**Placeholders:** "
                + " ".join(f"`{key}`" for key, _ in welcome.PLACEHOLDERS)
            ),
            color=0x2ECC71 if config["enabled"] else 0x95A5A6
        )

        embed.add_field(
            name="Status",
            value="✅ Enabled" if config["enabled"] else "⛔ Disabled",
            inline=True
        )
        embed.add_field(
            name="Channel",
            value=(
                f"<#{config['channel_id']}>" if config["channel_id"]
                else "*not set*"
            ),
            inline=True
        )
        embed.add_field(
            name="Type",
            value=MODE_NAMES[config["mode"]],
            inline=True
        )

        if config["mode"] in ("text", "both"):
            embed.add_field(
                name="Text",
                value=short(config["content"]),
                inline=False
            )

        if config["mode"] in ("embed", "both"):
            if config["embed_thumbnail"]:
                thumbnail = "custom URL"
            elif config["use_avatar"]:
                thumbnail = "member avatar"
            else:
                thumbnail = "none"

            embed.add_field(
                name="Embed title",
                value=short(config["embed_title"], 200),
                inline=False
            )
            embed.add_field(
                name="Embed description",
                value=short(config["embed_description"], 400),
                inline=False
            )
            embed.add_field(
                name="Embed details",
                value=(
                    f"Colour: `#{config['embed_color']}`\n"
                    f"Author: {config['embed_author'] or '*none*'}\n"
                    f"Footer: {config['embed_footer'] or '*none*'}\n"
                    f"Thumbnail: {thumbnail}\n"
                    f"Main image: {'custom URL' if config['embed_image'] else 'none'}"
                )[:1024],
                inline=False
            )

        problem = welcome.check_ready(config)

        if problem:
            embed.set_footer(text=f"⚠ {problem}")

        return embed

    async def refresh(self, interaction):
        """Re-draw the panel after a change."""
        config = welcome.get_config(self.guild.id, self.kind)
        self.sync(config)
        await interaction.response.edit_message(
            embed=self.status_embed(config),
            view=self
        )

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This panel belongs to someone else. Run the command yourself.",
                ephemeral=True
            )
            return False
        return True

    # ---- row 0 / 1: channel + type ----

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="Choose the channel",
        row=0
    )
    async def channel_select(self, interaction, select):
        channel = self.guild.get_channel(select.values[0].id)
        me = self.guild.get_member(interaction.client.user.id)

        if channel is None or me is None:
            await interaction.response.send_message(
                "❌ I couldn't look up that channel.",
                ephemeral=True
            )
            return

        perms = channel.permissions_for(me)

        if not (
            perms.view_channel and perms.send_messages and perms.embed_links
        ):
            await interaction.response.send_message(
                f"❌ I need **View Channel**, **Send Messages** and "
                f"**Embed Links** in {channel.mention}.",
                ephemeral=True
            )
            return

        save_fields(self.guild.id, self.kind, channel_id=channel.id)
        await self.refresh(interaction)

    @discord.ui.select(
        placeholder="Message type",
        row=1,
        options=[
            discord.SelectOption(label="Normal text only", value="text"),
            discord.SelectOption(label="Embed only", value="embed"),
            discord.SelectOption(label="Text + embed", value="both"),
        ]
    )
    async def mode_select(self, interaction, select):
        save_fields(self.guild.id, self.kind, mode=select.values[0])
        await self.refresh(interaction)

    # ---- row 2: editors ----

    @discord.ui.button(
        label="Edit text", style=discord.ButtonStyle.primary, row=2
    )
    async def edit_text(self, interaction, button):
        config = welcome.get_config(self.guild.id, self.kind)
        await interaction.response.send_modal(TextForm(self, config))

    @discord.ui.button(
        label="Edit embed", style=discord.ButtonStyle.primary, row=2
    )
    async def edit_embed(self, interaction, button):
        config = welcome.get_config(self.guild.id, self.kind)
        await interaction.response.send_modal(EmbedForm(self, config))

    @discord.ui.button(
        label="Edit images", style=discord.ButtonStyle.primary, row=2
    )
    async def edit_images(self, interaction, button):
        config = welcome.get_config(self.guild.id, self.kind)
        await interaction.response.send_modal(ImagesForm(self, config))

    # ---- row 3: toggles + preview + test ----

    @discord.ui.button(label="Avatar thumbnail", row=3)
    async def avatar(self, interaction, button):
        config = welcome.get_config(self.guild.id, self.kind)
        save_fields(
            self.guild.id, self.kind,
            use_avatar=0 if config["use_avatar"] else 1
        )
        await self.refresh(interaction)

    @discord.ui.button(label="Enable", row=3)
    async def toggle(self, interaction, button):
        config = welcome.get_config(self.guild.id, self.kind)

        if not config["enabled"]:
            problem = welcome.check_ready(config)

            if problem:
                await interaction.response.send_message(
                    f"❌ Can't enable yet: {problem}",
                    ephemeral=True
                )
                return

        save_fields(
            self.guild.id, self.kind,
            enabled=0 if config["enabled"] else 1
        )
        await self.refresh(interaction)

    @discord.ui.button(
        label="Preview", style=discord.ButtonStyle.secondary, row=3
    )
    async def preview(self, interaction, button):
        config = welcome.get_config(self.guild.id, self.kind)
        content, embed_data = welcome.build_message(
            config,
            welcome.member_context(interaction.user),
            avatar_url=interaction.user.display_avatar.url
        )

        if not content and not embed_data:
            await interaction.response.send_message(
                "There is nothing to preview yet.",
                ephemeral=True
            )
            return

        await interaction.response.send_message(
            content=content,
            embed=discord.Embed.from_dict(embed_data) if embed_data else None,
            ephemeral=True
        )

    @discord.ui.button(
        label="Send test", style=discord.ButtonStyle.secondary, row=3
    )
    async def test(self, interaction, button):
        config = welcome.get_config(self.guild.id, self.kind)
        problem = welcome.check_ready(config)

        if problem:
            await interaction.response.send_message(
                f"❌ {problem}",
                ephemeral=True
            )
            return

        channel = self.guild.get_channel(config["channel_id"])

        if channel is None:
            await interaction.response.send_message(
                "❌ The saved channel no longer exists. Choose another one.",
                ephemeral=True
            )
            return

        try:
            await post_message(channel, interaction.user, config)
        except discord.Forbidden:
            await interaction.response.send_message(
                f"❌ I'm not allowed to send messages or embeds in "
                f"{channel.mention}.",
                ephemeral=True
            )
            return
        except discord.HTTPException as error:
            await interaction.response.send_message(
                f"❌ Discord rejected the message: {str(error)[:200]}",
                ephemeral=True
            )
            return

        await interaction.response.send_message(
            f"✅ Test message sent to {channel.mention}, using you as the sample member.",
            ephemeral=True
        )

    # ---- row 4: reset ----

    @discord.ui.button(
        label="Reset text & embed", style=discord.ButtonStyle.danger, row=4
    )
    async def reset(self, interaction, button):
        defaults = dict(welcome.DEFAULTS[self.kind])

        save_fields(
            self.guild.id, self.kind,
            **{
                key: defaults[key]
                for key in (
                    "mode", "content", "embed_title", "embed_description",
                    "embed_color", "embed_footer", "embed_author",
                    "embed_thumbnail", "embed_image", "use_avatar"
                )
            }
        )
        await self.refresh(interaction)


# =========================
# COMMANDS
# =========================

async def open_panel(interaction, kind):
    view = WelcomePanel(interaction.user.id, interaction.guild, kind)
    config = welcome.get_config(interaction.guild_id, kind)

    await interaction.response.send_message(
        embed=view.status_embed(config),
        view=view,
        ephemeral=True
    )


async def command_error(interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You need Administrator permission."
    else:
        print(f"Welcome command error: {error}")
        message = "Something went wrong opening the panel."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


def register(bot):
    """Add /welcome and /leave to the bot's command tree."""

    @bot.tree.command(
        name="welcome",
        description="Set up the message sent when someone joins"
    )
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def welcome_command(interaction: discord.Interaction):
        await open_panel(interaction, "welcome")

    @bot.tree.command(
        name="leave",
        description="Set up the message sent when someone leaves"
    )
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def leave_command(interaction: discord.Interaction):
        await open_panel(interaction, "leave")

    welcome_command.error(command_error)
    leave_command.error(command_error)
