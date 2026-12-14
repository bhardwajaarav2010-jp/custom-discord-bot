
import os
import io
import html
import discord
import database

from discord import app_commands

TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.default()


# =========================
# BOT
# =========================

class CustomBot(discord.Client):

    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        database.setup_database()

        self.add_view(TicketPanelView())
        self.add_view(TicketOpenView())
        self.add_view(TicketClosedView())

        await self.tree.sync()


bot = CustomBot()


# =========================
# DATABASE HELPERS
# =========================

def get_settings(guild_id):

    with database.get_db() as db:
        return db.execute(
            """
            SELECT staff_role_id, log_channel_id, panel_channel_id
            FROM settings WHERE guild_id = ?
            """,
            (guild_id,)
        ).fetchone()


def get_ticket(channel_id):

    with database.get_db() as db:
        return db.execute(
            """
            SELECT ticket_id, user_id, category, status, claimed_by
            FROM tickets WHERE channel_id = ?
            """,
            (channel_id,)
        ).fetchone()


def is_staff(member, settings):

    if not settings or not settings[0]:
        return False

    return any(role.id == settings[0] for role in member.roles)


# =========================
# EMBEDS
# =========================

def panel_embed():

    embed = discord.Embed(
        title="HANNIBAL SUPPORT",
        description=(
            "Welcome to our support centre.\n\n"
            "Select a button below to open a private ticket.\n\n"
            "Please avoid opening unnecessary tickets."
        ),
        color=discord.Color.dark_embed()
    )

    embed.set_footer(text="Hannibal • Ticket System")

    return embed


def ticket_embed(ticket_id, category, user):

    embed = discord.Embed(
        title=f"Ticket #{ticket_id:04d}",
        description=(
            f"**Category:** {category}\n"
            f"**Opened by:** {user.mention}\n"
            f"**Status:** Open\n\n"
            "Our staff will assist you shortly."
        ),
        color=discord.Color.blurple()
    )

    embed.set_footer(text="Hannibal • Support")

    return embed


# =========================
# TICKET MODAL
# =========================

class TicketModal(discord.ui.Modal):

    def __init__(self, category=None):

        title = (
            "General Support"
            if category is None
            else f"{category} Application"
        )

        super().__init__(title=title)

        self.fixed_category = category

        # General Support category dropdown
        if category is None:

            category_select = discord.ui.Select(
                placeholder="Choose a support category...",
                min_values=1,
                max_values=1,
                options=[
                    discord.SelectOption(
                        label="Claim Role",
                        description="Request a specific server role.",
                        emoji="👑",
                        value="Claim Role"
                    ),
                    discord.SelectOption(
                        label="Report/Appeal",
                        description="Report a user or appeal moderation.",
                        emoji="🚨",
                        value="Report/Appeal"
                    ),
                    discord.SelectOption(
                        label="Other Support",
                        description="Get help with other questions.",
                        emoji="💬",
                        value="Other Support"
                    )
                ]
            )

            self.category_field = discord.ui.Label(
                text="Support Category",
                component=category_select
            )

            self.add_item(self.category_field)

        # Subject field
        self.subject = discord.ui.Label(
            text="Subject",
            component=discord.ui.TextInput(
                placeholder="What is your ticket about?",
                max_length=100
            )
        )

        self.add_item(self.subject)

        # Details field
        self.details = discord.ui.Label(
            text="Explain your request",
            component=discord.ui.TextInput(
                placeholder="Provide all relevant details...",
                style=discord.TextStyle.paragraph,
                max_length=1000
            )
        )

        self.add_item(self.details)

    async def on_submit(self, interaction):

        if self.fixed_category is None:
            category = self.category_field.component.values[0]
        else:
            category = self.fixed_category

        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild

        if guild is None:
            await interaction.followup.send(
                "This must be used inside a server.",
                ephemeral=True
            )
            return

        settings = get_settings(guild.id)

        if not settings or not settings[0]:
            await interaction.followup.send(
                "Ticket system is not configured.",
                ephemeral=True
            )
            return

        staff_role = guild.get_role(settings[0])

        if staff_role is None:
            await interaction.followup.send(
                "The configured staff role no longer exists.",
                ephemeral=True
            )
            return

        # Prevent duplicate open tickets
        with database.get_db() as db:

            existing = db.execute(
                """
                SELECT channel_id FROM tickets
                WHERE guild_id = ? AND user_id = ?
                AND status = 'open'
                """,
                (guild.id, interaction.user.id)
            ).fetchall()

        for row in existing:

            existing_channel = guild.get_channel(row[0])

            if existing_channel:
                await interaction.followup.send(
                    f"You already have an open ticket: "
                    f"{existing_channel.mention}",
                    ephemeral=True
                )
                return

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(
                view_channel=False
            ),

            interaction.user: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True
            ),

            staff_role: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            )
        }

        channel = None

        try:

            channel = await guild.create_text_channel(
                name="ticket-creating",
                overwrites=overwrites,
                reason="Hannibal ticket creation"
            )

            ticket_id = database.create_ticket(
                guild.id,
                interaction.user.id,
                channel.id,
                category
            )

            await channel.edit(
                name=f"ticket-{ticket_id:04d}"
            )

            embed = ticket_embed(
                ticket_id,
                category,
                interaction.user
            )

            embed.add_field(
                name="Subject",
                value=self.subject.component.value,
                inline=False
            )

            embed.add_field(
                name="Details",
                value=self.details.component.value,
                inline=False
            )

            await channel.send(
                content=(
                    f"{interaction.user.mention} "
                    f"{staff_role.mention}"
                ),
                embed=embed,
                view=TicketOpenView()
            )

            await interaction.followup.send(
                f"Your ticket has been created: {channel.mention}",
                ephemeral=True
            )

        except discord.Forbidden:

            if channel:
                await channel.delete()

            await interaction.followup.send(
                "Hannibal needs Manage Channels permission "
                "and access to the ticket channel.",
                ephemeral=True
            )

        except Exception as error:

            print(f"Ticket creation error: {error}")

            if channel:
                try:
                    await channel.delete()
                except discord.HTTPException:
                    pass

            await interaction.followup.send(
                "Something went wrong creating your ticket.",
                ephemeral=True
            )


# =========================
# TICKET PANEL
# =========================

class TicketPanelView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)

    # GENERAL SUPPORT
    @discord.ui.button(
        label="General Support",
        emoji="🎫",
        style=discord.ButtonStyle.primary,
        custom_id="hannibal:general"
    )
    async def general(self, interaction, button):

        await interaction.response.send_modal(
            TicketModal()
        )

    # REPORT
    @discord.ui.button(
        label="Report",
        emoji="🚨",
        style=discord.ButtonStyle.danger,
        custom_id="hannibal:report"
    )
    async def report(self, interaction, button):

        await interaction.response.send_modal(
            TicketModal("Report")
        )

    # PARTNERSHIP
    @discord.ui.button(
        label="Partnership",
        emoji="🤝",
        style=discord.ButtonStyle.success,
        custom_id="hannibal:partnership"
    )
    async def partnership(self, interaction, button):

        await interaction.response.send_modal(
            TicketModal("Partnership")
        )


# =========================
# OPEN TICKET CONTROLS
# =========================

class TicketOpenView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)

    # CLAIM
    @discord.ui.button(
        label="Claim",
        emoji="👑",
        style=discord.ButtonStyle.success,
        custom_id="hannibal:claim"
    )
    async def claim(self, interaction, button):

        ticket = get_ticket(interaction.channel.id)
        settings = get_settings(interaction.guild.id)

        if not ticket or ticket[3] != "open":
            await interaction.response.send_message(
                "This ticket is not open.",
                ephemeral=True
            )
            return

        if not is_staff(interaction.user, settings):
            await interaction.response.send_message(
                "Only staff can claim tickets.",
                ephemeral=True
            )
            return

        if ticket[4]:
            await interaction.response.send_message(
                f"This ticket has already been claimed by "
                f"<@{ticket[4]}>.",
                ephemeral=True
            )
            return

        with database.get_db() as db:

            db.execute(
                """
                UPDATE tickets SET claimed_by = ?
                WHERE channel_id = ? AND status = 'open'
                """,
                (interaction.user.id, interaction.channel.id)
            )

        await interaction.response.send_message(
            embed=discord.Embed(
                description=(
                    f"👑 Ticket claimed by {interaction.user.mention}"
                ),
                color=discord.Color.green()
            )
        )

    # CLOSE
    @discord.ui.button(
        label="Close",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="hannibal:close"
    )
    async def close(self, interaction, button):

        ticket = get_ticket(interaction.channel.id)
        settings = get_settings(interaction.guild.id)

        if not ticket or ticket[3] != "open":
            await interaction.response.send_message(
                "This ticket is already closed or invalid.",
                ephemeral=True
            )
            return

        if (
            interaction.user.id != ticket[1]
            and not is_staff(interaction.user, settings)
        ):
            await interaction.response.send_message(
                "Only the ticket owner or staff can close this ticket.",
                ephemeral=True
            )
            return

        member = interaction.guild.get_member(ticket[1])

        try:

            if member:
                await interaction.channel.set_permissions(
                    member,
                    view_channel=True,
                    send_messages=False,
                    read_message_history=True
                )

            with database.get_db() as db:

                cursor = db.execute(
                    """
                    UPDATE tickets
                    SET status = 'closed',
                        closed_at = CURRENT_TIMESTAMP
                    WHERE channel_id = ? AND status = 'open'
                    """,
                    (interaction.channel.id,)
                )

            if cursor.rowcount == 0:
                await interaction.response.send_message(
                    "This ticket has already been closed.",
                    ephemeral=True
                )
                return

            await interaction.message.edit(
                view=TicketClosedView()
            )

            await interaction.response.send_message(
                embed=discord.Embed(
                    title="Ticket Closed",
                    description=(
                        f"Ticket closed by {interaction.user.mention}."
                    ),
                    color=discord.Color.red()
                )
            )

        except discord.Forbidden:

            await interaction.response.send_message(
                "Hannibal doesn't have permission to close this ticket.",
                ephemeral=True
            )


# =========================
# CLOSED TICKET CONTROLS
# =========================

class TicketClosedView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)

    # REOPEN
    @discord.ui.button(
        label="Reopen",
        emoji="🔓",
        style=discord.ButtonStyle.success,
        custom_id="hannibal:reopen"
    )
    async def reopen(self, interaction, button):

        ticket = get_ticket(interaction.channel.id)
        settings = get_settings(interaction.guild.id)

        if not ticket or ticket[3] != "closed":
            await interaction.response.send_message(
                "This ticket is not closed.",
                ephemeral=True
            )
            return

        if not is_staff(interaction.user, settings):
            await interaction.response.send_message(
                "Only staff can reopen tickets.",
                ephemeral=True
            )
            return

        member = interaction.guild.get_member(ticket[1])

        if member is None:
            try:
                member = await interaction.guild.fetch_member(ticket[1])
            except discord.NotFound:
                member = None

        if member:
            await interaction.channel.set_permissions(
                member,
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True
            )

        with database.get_db() as db:

            db.execute(
                """
                UPDATE tickets
                SET status = 'open', closed_at = NULL
                WHERE channel_id = ?
                """,
                (interaction.channel.id,)
            )

        await interaction.message.edit(
            view=TicketOpenView()
        )

        await interaction.response.send_message(
            "🔓 Ticket reopened."
        )

    # TRANSCRIPT
    @discord.ui.button(
        label="Transcript",
        emoji="📄",
        style=discord.ButtonStyle.primary,
        custom_id="hannibal:transcript"
    )
    async def transcript(self, interaction, button):

        settings = get_settings(interaction.guild.id)

        if not is_staff(interaction.user, settings):
            await interaction.response.send_message(
                "Only staff can generate transcripts.",
                ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        messages = []

        async for message in interaction.channel.history(
            limit=None,
            oldest_first=True
        ):

            content = html.escape(message.content or "")
            author = html.escape(str(message.author))

            attachments = "".join(
                f'<p><a href="{html.escape(a.url, quote=True)}">'
                f'{html.escape(a.filename)}</a></p>'
                for a in message.attachments
            )

            messages.append(
                f"<p><b>{author}</b>: {content}</p>{attachments}"
            )

        document = (
            "<html><head><meta charset='UTF-8'>"
            "<title>Hannibal Transcript</title></head>"
            "<body><h1>Hannibal Ticket Transcript</h1>"
            + "".join(messages)
            + "</body></html>"
        )

        file = discord.File(
            io.BytesIO(document.encode("utf-8")),
            filename=f"ticket-{interaction.channel.id}.html"
        )

        log_channel = interaction.guild.get_channel(settings[1])

        if log_channel is None:
            await interaction.followup.send(
                "Transcript log channel is not configured.",
                ephemeral=True
            )
            return

        await log_channel.send(
            content=f"📄 Transcript: {interaction.channel.name}",
            file=file
        )

        await interaction.followup.send(
            "Transcript generated successfully.",
            ephemeral=True
        )

    # DELETE
    @discord.ui.button(
        label="Delete",
        emoji="🗑️",
        style=discord.ButtonStyle.danger,
        custom_id="hannibal:delete"
    )
    async def delete(self, interaction, button):

        settings = get_settings(interaction.guild.id)

        if not is_staff(interaction.user, settings):
            await interaction.response.send_message(
                "Only staff can delete tickets.",
                ephemeral=True
            )
            return

        await interaction.response.send_message(
            "Deleting ticket...",
            ephemeral=True
        )

        await interaction.channel.delete(
            reason=f"Ticket deleted by {interaction.user}"
        )


# =========================
# PING COMMAND
# =========================

@bot.tree.command(
    name="ping",
    description="Check bot status"
)
async def ping(interaction: discord.Interaction):

    embed = discord.Embed(
        title="Pong!",
        description="Hannibal is online and operational.",
        color=discord.Color.green()
    )

    await interaction.response.send_message(embed=embed)


# =========================
# EMBED COMMAND
# =========================

@bot.tree.command(
    name="embed",
    description="Create a custom embed"
)
@app_commands.describe(
    title="Embed title",
    description="Embed description",
    color="HEX colour",
    thumbnail="Thumbnail image URL",
    image="Large banner image URL",
    footer="Custom footer text",
    author="Author name"
)
async def create_embed(
    interaction: discord.Interaction,
    title: str,
    description: str,
    color: str = "#5865F2",
    thumbnail: str = None,
    image: str = None,
    footer: str = "Hannibal • Custom Bot",
    author: str = None
):

    try:

        embed_color = discord.Color(
            int(color.replace("#", ""), 16)
        )

    except ValueError:

        await interaction.response.send_message(
            "Invalid HEX colour! Example: #5865F2",
            ephemeral=True
        )
        return

    embed = discord.Embed(
        title=title,
        description=description,
        color=embed_color,
        timestamp=discord.utils.utcnow()
    )

    if thumbnail:
        embed.set_thumbnail(url=thumbnail)

    if image:
        embed.set_image(url=image)

    if footer:
        embed.set_footer(text=footer)

    if author:
        embed.set_author(name=author)

    await interaction.response.send_message(embed=embed)


# =========================
# TICKET SETUP
# =========================

@bot.tree.command(
    name="ticket-setup",
    description="Configure Hannibal's ticket system"
)
@app_commands.describe(
    staff_role="Role allowed to manage tickets",
    log_channel="Channel for ticket transcripts",
    panel_channel="Channel where the panel will appear"
)
@app_commands.checks.has_permissions(administrator=True)
async def ticket_setup(
    interaction: discord.Interaction,
    staff_role: discord.Role,
    log_channel: discord.TextChannel,
    panel_channel: discord.TextChannel
):

    with database.get_db() as db:

        db.execute(
            """
            INSERT OR REPLACE INTO settings
            (guild_id, staff_role_id, log_channel_id, panel_channel_id)
            VALUES (?, ?, ?, ?)
            """,
            (
                interaction.guild.id,
                staff_role.id,
                log_channel.id,
                panel_channel.id
            )
        )

    await panel_channel.send(
        embed=panel_embed(),
        view=TicketPanelView()
    )

    await interaction.response.send_message(
        f"✅ Ticket panel published in {panel_channel.mention}!",
        ephemeral=True
    )


@ticket_setup.error
async def ticket_setup_error(interaction, error):

    if isinstance(error, app_commands.MissingPermissions):
        message = "You need Administrator permission."

    else:
        print(f"Ticket setup error: {error}")
        message = "Ticket setup failed. Check Hannibal's permissions."

    if interaction.response.is_done():

        await interaction.followup.send(
            message,
            ephemeral=True
        )

    else:

        await interaction.response.send_message(
            message,
            ephemeral=True
        )


# =========================
# START BOT
# =========================

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing")

bot.run(TOKEN)
