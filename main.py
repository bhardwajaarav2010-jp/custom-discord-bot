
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
# TRANSCRIPT SYSTEM
# =========================

async def create_transcript(channel):

    messages = []

    async for message in channel.history(
        limit=None,
        oldest_first=True
    ):

        timestamp = message.created_at.strftime(
            "%Y-%m-%d %H:%M:%S UTC"
        )

        author = html.escape(str(message.author))
        content = html.escape(message.content or "")

        attachments = ""

        for attachment in message.attachments:
            url = html.escape(attachment.url, quote=True)
            filename = html.escape(attachment.filename)

            attachments += (
                f'<p>📎 <a href="{url}">{filename}</a></p>'
            )

        embeds = ""

        for embed in message.embeds:
            if embed.title:
                embeds += (
                    f'<p><b>Embed:</b> '
                    f'{html.escape(embed.title)}</p>'
                )

            if embed.description:
                embeds += (
                    f'<p>{html.escape(embed.description)}</p>'
                )

        messages.append(
            f"""
            <div class="message">
                <div class="meta">
                    <b>{author}</b> • {timestamp}
                </div>
                <div class="content">{content}</div>
                {attachments}
                {embeds}
            </div>
            """
        )

    document = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <title>Hannibal Ticket Transcript</title>

        <style>
            body {{
                background: #202225;
                color: #dcddde;
                font-family: Arial, sans-serif;
                padding: 25px;
            }}

            h1 {{
                color: #ffffff;
                border-bottom: 1px solid #555;
                padding-bottom: 12px;
            }}

            .message {{
                background: #2f3136;
                padding: 12px;
                margin: 12px 0;
                border-radius: 7px;
            }}

            .meta {{
                color: #b9bbbe;
                margin-bottom: 8px;
            }}

            .content {{
                white-space: pre-wrap;
                overflow-wrap: anywhere;
            }}

            a {{
                color: #00aff4;
            }}
        </style>
    </head>

    <body>
        <h1>Hannibal Ticket Transcript</h1>
        <p>Channel: {html.escape(channel.name)}</p>
        {"".join(messages)}
    </body>
    </html>
    """

    return discord.File(
        io.BytesIO(document.encode("utf-8")),
        filename=f"{channel.name}-transcript.html"
    )


async def send_ticket_log(
    guild,
    channel,
    ticket,
    closed_by=None,
    reason=None
):

    settings = get_settings(guild.id)

    if not settings or not settings[1]:
        print("Ticket logging channel is not configured.")
        return False

    log_channel = guild.get_channel(settings[1])

    if log_channel is None:
        print("Ticket logging channel could not be found.")
        return False

    try:

        transcript = await create_transcript(channel)

        embed = discord.Embed(
            title=f"Ticket #{ticket[0]:04d} • Transcript",
            color=discord.Color.dark_grey(),
            timestamp=discord.utils.utcnow()
        )

        embed.add_field(
            name="Ticket Owner",
            value=f"<@{ticket[1]}>",
            inline=True
        )

        embed.add_field(
            name="Category",
            value=ticket[2],
            inline=True
        )

        embed.add_field(
            name="Ticket Status",
            value="Closed",
            inline=True
        )

        if closed_by:
            embed.add_field(
                name="Closed By",
                value=closed_by.mention,
                inline=True
            )

        if reason:
            embed.add_field(
                name="Close Reason",
                value=reason[:1024],
                inline=False
            )

        await log_channel.send(
            embed=embed,
            file=transcript
        )

        return True

    except discord.Forbidden:
        print("Hannibal cannot send transcripts to the log channel.")
        return False

    except discord.HTTPException as error:
        print(f"Transcript upload failed: {error}")
        return False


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
# FIND TICKET MESSAGE
# =========================

async def find_ticket_message(channel):

    async for message in channel.history(limit=100):

        if message.author.id != bot.user.id:
            continue

        for embed in message.embeds:
            if embed.title and embed.title.startswith("Ticket #"):
                return message

    return None


# =========================
# CLOSE TICKET HELPER
# =========================

async def finish_ticket(
    interaction,
    ticket,
    reason,
    control_message=None
):

    guild = interaction.guild
    channel = interaction.channel

    member = guild.get_member(ticket[1])

    try:

        if member:
            await channel.set_permissions(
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
                (channel.id,)
            )

        if cursor.rowcount == 0:
            return False

        if control_message is None:
            control_message = await find_ticket_message(channel)

        if control_message:
            await control_message.edit(
                view=TicketClosedView()
            )

        closed_embed = discord.Embed(
            title="Ticket Closed",
            description=(
                f"Ticket closed by {interaction.user.mention}.\n\n"
                f"**Reason:** {reason}"
            ),
            color=discord.Color.red(),
            timestamp=discord.utils.utcnow()
        )

        await channel.send(embed=closed_embed)

        # Automatically save transcript to the log channel.
        logged = await send_ticket_log(
            guild,
            channel,
            ticket,
            closed_by=interaction.user,
            reason=reason
        )

        return logged

    except discord.Forbidden:
        print("Hannibal is missing permissions to close this ticket.")
        return False

    except discord.HTTPException as error:
        print(f"Ticket closing error: {error}")
        return False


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

        self.subject = discord.ui.Label(
            text="Subject",
            component=discord.ui.TextInput(
                placeholder="What is your ticket about?",
                max_length=100
            )
        )

        self.add_item(self.subject)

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
# CLOSE WITH REASON MODAL
# =========================

class CloseReasonModal(discord.ui.Modal):

    def __init__(self):
        super().__init__(title="Close Ticket")

        self.reason = discord.ui.Label(
            text="Reason for closing",
            component=discord.ui.TextInput(
                placeholder="Explain why this ticket is being closed...",
                style=discord.TextStyle.paragraph,
                max_length=1000,
                required=True
            )
        )

        self.add_item(self.reason)

    async def on_submit(self, interaction):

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

        await interaction.response.defer(ephemeral=True)

        reason = self.reason.component.value

        logged = await finish_ticket(
            interaction,
            ticket,
            reason
        )

        if not logged:
            await interaction.followup.send(
                "The ticket was closed, but Hannibal could not "
                "save the transcript. Check the log channel "
                "and bot permissions.",
                ephemeral=True
            )
        else:
            await interaction.followup.send(
                "Ticket closed and transcript saved successfully.",
                ephemeral=True
            )


# =========================
# TICKET PANEL
# =========================

class TicketPanelView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)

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

        await interaction.response.defer(ephemeral=True)

        logged = await finish_ticket(
            interaction,
            ticket,
            "No reason provided.",
            control_message=interaction.message
        )

        if not logged:
            await interaction.followup.send(
                "The ticket was closed, but the transcript could "
                "not be saved. Check the log channel and permissions.",
                ephemeral=True
            )
        else:
            await interaction.followup.send(
                "Ticket closed and transcript saved successfully.",
                ephemeral=True
            )

    # CLOSE WITH REASON
    @discord.ui.button(
        label="Close with Reason",
        emoji="📝",
        style=discord.ButtonStyle.danger,
        custom_id="hannibal:close_reason"
    )
    async def close_reason(self, interaction, button):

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

        await interaction.response.send_modal(
            CloseReasonModal()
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

        await interaction.response.edit_message(
            view=TicketOpenView()
        )

        await interaction.followup.send(
            "🔓 Ticket reopened."
        )

    # MANUAL TRANSCRIPT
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

        ticket = get_ticket(interaction.channel.id)

        if not ticket:
            await interaction.followup.send(
                "Ticket record not found.",
                ephemeral=True
            )
            return

        saved = await send_ticket_log(
            interaction.guild,
            interaction.channel,
            ticket,
            closed_by=interaction.user,
            reason="Manual transcript requested."
        )

        if saved:
            await interaction.followup.send(
                "Transcript saved to the ticket log channel.",
                ephemeral=True
            )
        else:
            await interaction.followup.send(
                "Could not save transcript. Check the log channel "
                "and Hannibal's permissions.",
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
    log_channel="Channel where transcripts will be saved",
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
        f"✅ Ticket panel published in {panel_channel.mention}!\n"
        f"📁 Ticket transcripts will be saved in {log_channel.mention}.",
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
