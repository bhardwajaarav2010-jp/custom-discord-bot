
import os
import io
import re
import html
import discord
import database
import dashboard
import welcome

from discord import app_commands
from discord.ext import tasks

TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.default()
# Needed for on_member_join / on_member_remove (welcome + leave messages).
# Also enable "Server Members Intent" in the Discord Developer Portal.
intents.members = True

GIF_URL = "https://static2.klipy.com/ii/d6b0ce929193df3c242ac34b5654d2ce/ac/10/gZsQEPqV.gif"


# =========================
# CHANNEL NAME HELPERS
# =========================

def clean_channel_name(value):
    value = re.sub(r"[^a-z0-9_-]+", "-", value.lower())
    value = value.strip("-_")
    return value[:45] or "user"


def claimed_channel_name(opener, claimer):
    return (
        f"{clean_channel_name(opener.name)}-"
        f"{clean_channel_name(claimer.display_name)}"
    )[:100]


# =========================
# BOT
# =========================

class CustomBot(discord.Client):

    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        database.setup_database()
        dashboard.start_dashboard()

        self.add_view(TicketPanelView())
        self.add_view(TicketOpenView())
        self.add_view(TicketClosedView())

        await self.tree.sync()

        if not delete_expired_tickets.is_running():
            delete_expired_tickets.start()

    async def on_ready(self):
        # Refresh the server list available to the dashboard.
        dashboard.set_bot_guild_ids(
            guild.id for guild in self.guilds
        )

        print(
            f"Hannibal connected as {self.user}; "
            "dashboard guild access refreshed."
        )

    async def on_guild_join(self, guild):
        dashboard.set_bot_guild_ids(g.id for g in self.guilds)

    async def on_guild_remove(self, guild):
        dashboard.set_bot_guild_ids(g.id for g in self.guilds)

    async def on_member_join(self, member):
        await send_welcome_or_leave(member, "welcome")

    async def on_member_remove(self, member):
        await send_welcome_or_leave(member, "leave")


# =========================
# WELCOME / LEAVE MESSAGES
# =========================

async def send_welcome_or_leave(member, kind):
    if member.bot:
        return

    config = welcome.get_config(member.guild.id, kind)

    if not config["saved"] or not config["enabled"] or not config["channel_id"]:
        return

    channel = member.guild.get_channel(config["channel_id"])

    if channel is None:
        return

    content, embed_data = welcome.build_message(
        config,
        welcome.member_context(member),
        avatar_url=member.display_avatar.url
    )

    if not content and not embed_data:
        return

    try:
        await channel.send(
            content=content,
            embed=discord.Embed.from_dict(embed_data) if embed_data else None,
            allowed_mentions=discord.AllowedMentions(
                everyone=False,
                roles=False,
                users=True
            )
        )
    except discord.HTTPException as error:
        print(f"Could not send {kind} message in {member.guild.id}: {error}")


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


def get_staff_roles(guild_id):
    with database.get_db() as db:
        rows = db.execute(
            """
            SELECT role_id FROM staff_roles
            WHERE guild_id = ?
            """,
            (guild_id,)
        ).fetchall()

    return [row[0] for row in rows]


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

    if not settings:
        return False

    role_ids = get_staff_roles(member.guild.id)

    if not role_ids and settings[0]:
        role_ids = [settings[0]]

    return any(role.id in role_ids for role in member.roles)


# =========================
# AUTOMATIC DELETION
# =========================

@tasks.loop(hours=1)
async def delete_expired_tickets():

    with database.get_db() as db:
        expired = db.execute(
            """
            SELECT guild_id, channel_id
            FROM tickets
            WHERE status = 'closed'
            AND closed_at IS NOT NULL
            AND datetime(closed_at) <= datetime('now', '-3 days')
            """
        ).fetchall()

    for guild_id, channel_id in expired:

        guild = bot.get_guild(guild_id)

        if guild is None:
            continue

        channel = guild.get_channel(channel_id)

        try:

            if channel:
                await channel.delete(
                    reason="Hannibal automatic deletion after 3 days"
                )

            with database.get_db() as db:
                db.execute(
                    """
                    UPDATE tickets SET status = 'deleted'
                    WHERE channel_id = ?
                    """,
                    (channel_id,)
                )

        except discord.Forbidden:
            print(f"Cannot delete expired ticket: {channel_id}")

        except discord.HTTPException as error:
            print(f"Deletion error: {error}")


@delete_expired_tickets.before_loop
async def before_delete_expired_tickets():
    await bot.wait_until_ready()


# =========================
# EMBEDS
# =========================

def panel_embed():

    embed = discord.Embed(
        title="Ticket Interface",
        description=(
            "❕**Ticket Rules & Info** ❕\n"
            "• The buttons correspond to the type of ticket that you may want to create. Please choose the appropriate category for the issue/reason that you have.\n"
            "• The tickets will be either deleted manually by the staff or automatically in 3 days after closure.\n"
            "• Please refrain from any **Troll, NSFW or controversial** ticket creation, this may lead to warns or even bans!\n"
            "• If you do have any doubt in the server, please feel free to make a ticket or ask the members of the server!\n"
            "• If you are unsure on what ticket to make, use the **'Support'** ticket type.\n\n"
            "**🧿 More Info Below 🧿**\n\n"
            "**Crew Signup :**\n"
            "Mainly to enter the crew of either of the games listed below:\n"
            "• Blox Fruits\n"
            "• King Legacy\n"
            "• Grand Piece Online\n"
            "• Bedwars\n"
            "• Blade Ball\n"
            "• Anime Fighting Simulator\n\n"
            "**Partnership :**\n"
            "Used for joining with us as an **'Ally'** for the server.\n\n"
            "**Claim Role :**\n"
            "This ticket is to claim a role you may have won in a giveaway or by donating to the server. You can also get a **'Youtuber'** role by having a channel with 150+ subscribers.\n\n"
            "**Report/Appeal :**\n"
            "Report either the staff members or server members if they are seen breaking the rules. As for appeal, you can open that ticket type to appeal for any unjustified moderation case against you.\n\n"
            "**Support:**\n"
            "Any support regarding doubts, questions or other stuff can be added here."
        ),
        color=discord.Color(0xDEDEDE)
    )

    embed.set_footer(text="Made By Liebert")
    embed.set_image(url=GIF_URL)

    return embed


def ticket_embed(ticket_id, category, user):

    category_colours = {
        "Claim Role": 0xED4245,
        "Report/Appeal": 0xED4245,
        "Other Support": 0xED4245,
        "Crew Signup": 0x5865F2,
        "Partnership": 0x57F287
    }

    embed = discord.Embed(
        title=f"Ticket #{ticket_id:04d}",
        description=(
            f"**Category:** {category}\n"
            f"**Opened by:** {user.mention}\n"
            f"**Status:** Open\n\n"
            "Our staff will assist you shortly."
        ),
        color=category_colours.get(category, 0xDEDEDE)
    )

    embed.set_footer(text="Hannibal • Support")

    return embed


def add_long_field(embed, name, value):

    value = str(value or "Not provided")

    parts = [
        value[i:i + 1024]
        for i in range(0, len(value), 1024)
    ]

    for index, part in enumerate(parts):

        field_name = name if index == 0 else f"{name} (continued)"

        embed.add_field(
            name=field_name,
            value=part,
            inline=False
        )


# =========================
# TRANSCRIPT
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

        for item in message.embeds:

            if item.title:
                embeds += (
                    f'<p><b>Embed:</b> '
                    f'{html.escape(item.title)}</p>'
                )

            if item.description:
                embeds += (
                    f'<p>{html.escape(item.description)}</p>'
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
                color: white;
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
        return False

    log_channel = guild.get_channel(settings[1])

    if log_channel is None:
        return False

    try:

        transcript = await create_transcript(channel)

        embed = discord.Embed(
            title=f"Ticket #{ticket[0]:04d} • Closed",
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
            name="Claimed By",
            value=f"<@{ticket[4]}>" if ticket[4] else "Unclaimed",
            inline=True
        )

        embed.add_field(
            name="Closed By",
            value=closed_by.mention if closed_by else "Unknown",
            inline=True
        )

        if reason:
            add_long_field(embed, "Close Reason", reason)

        await log_channel.send(
            embed=embed,
            file=transcript
        )

        return True

    except discord.Forbidden:
        print("Cannot send transcript to log channel.")
        return False

    except discord.HTTPException as error:
        print(f"Transcript error: {error}")
        return False


# =========================
# TICKET MESSAGE LOOKUP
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
# CLOSE TICKET
# =========================

async def finish_ticket(
    interaction,
    ticket,
    reason,
    control_message=None
):

    channel = interaction.channel
    guild = interaction.guild

    try:

        member = guild.get_member(ticket[1])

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
            return None

        if control_message is None:
            control_message = await find_ticket_message(channel)

        if control_message:
            await control_message.edit(
                view=TicketClosedView()
            )

        embed = discord.Embed(
            title="Ticket Closed",
            description=(
                f"Ticket closed by {interaction.user.mention}.\n\n"
                f"**Reason:** {reason}"
            ),
            color=discord.Color.red(),
            timestamp=discord.utils.utcnow()
        )

        await channel.send(embed=embed)

        return await send_ticket_log(
            guild,
            channel,
            ticket,
            closed_by=interaction.user,
            reason=reason
        )

    except discord.Forbidden:
        print("Missing permissions while closing ticket.")
        return None

    except discord.HTTPException as error:
        print(f"Closing error: {error}")
        return None


# =========================
# TICKET MODAL
# =========================

class TicketModal(discord.ui.Modal):

    def __init__(self, form_type="general"):

        self.form_type = form_type
        self.form_fields = []

        titles = {
            "general": "General Support",
            "partnership": "Partnership Application",
            "crew": "Crew Signup"
        }

        super().__init__(title=titles[form_type])

        if form_type == "general":

            category_select = discord.ui.Select(
                placeholder="Choose a support category...",
                min_values=1,
                max_values=1,
                options=[
                    discord.SelectOption(
                        label="Claim Role",
                        description="Request a server role.",
                        emoji="👑"
                    ),
                    discord.SelectOption(
                        label="Report/Appeal",
                        description="Report a user or appeal moderation.",
                        emoji="🚨"
                    ),
                    discord.SelectOption(
                        label="Other Support",
                        description="Get help with other questions.",
                        emoji="💬"
                    )
                ]
            )

            self.category_field = discord.ui.Label(
                text="Support Category",
                component=category_select
            )

            self.add_item(self.category_field)

            self.add_field(
                "Subject",
                "What is your ticket about?",
                100
            )

            self.add_field(
                "Details",
                "Explain your request...",
                1000,
                paragraph=True
            )

        elif form_type == "partnership":

            self.add_field(
                "Server Invite Link",
                "Your server invite link (under 50 words).",
                4000
            )

            self.add_field(
                "Server Advertisement",
                "Your server ad (under 5000 words).",
                4000,
                paragraph=True
            )

            self.add_field(
                "About Your Server",
                "What's your server about? (under 1000 words).",
                4000,
                paragraph=True
            )

        elif form_type == "crew":

            self.add_field(
                "Roblox Username",
                "Enter your Roblox username.",
                100
            )

            self.add_field(
                "Game",
                "Which game are you signing up for?",
                200
            )

            self.add_field(
                "Bounty / Kills",
                "Enter your bounty or kills in that game.",
                200
            )

    def add_field(
        self,
        label,
        placeholder,
        max_length,
        paragraph=False
    ):

        field = discord.ui.Label(
            text=label,
            component=discord.ui.TextInput(
                placeholder=placeholder,
                max_length=max_length,
                style=(
                    discord.TextStyle.paragraph
                    if paragraph
                    else discord.TextStyle.short
                ),
                required=True
            )
        )

        self.add_item(field)
        self.form_fields.append((label, field))

    async def on_submit(self, interaction):

        if self.form_type == "general":
            category = self.category_field.component.values[0]

        elif self.form_type == "partnership":
            category = "Partnership"

        else:
            category = "Crew Signup"

        answers = {
            label: field.component.value
            for label, field in self.form_fields
        }

        if self.form_type == "partnership":

            limits = {
                "Server Invite Link": 49,
                "Server Advertisement": 4999,
                "About Your Server": 999
            }

            for label, limit in limits.items():

                word_count = len(answers[label].split())

                if word_count > limit:
                    await interaction.response.send_message(
                        f"{label} must be under {limit + 1} words. "
                        f"Your answer has {word_count} words.",
                        ephemeral=True
                    )
                    return

        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild

        if guild is None:
            await interaction.followup.send(
                "This must be used inside a server.",
                ephemeral=True
            )
            return

        settings = get_settings(guild.id)
        staff_role_ids = get_staff_roles(guild.id)

        if not staff_role_ids and settings and settings[0]:
            staff_role_ids = [settings[0]]

        staff_roles = [
            guild.get_role(role_id)
            for role_id in staff_role_ids
        ]

        staff_roles = [
            role for role in staff_roles if role is not None
        ]

        if not staff_roles:
            await interaction.followup.send(
                "No valid staff roles are configured. "
                "Run /ticket-setup again.",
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

        active_tickets = []

        for row in existing:

            existing_channel = guild.get_channel(row[0])

            if existing_channel:
                active_tickets.append(existing_channel)

        if len(active_tickets) >= 3:

            ticket_list = "\n".join(
                channel.mention for channel in active_tickets
            )

            await interaction.followup.send(
                "You can only have **3 open tickets** at a time.\n\n"
                f"Your existing tickets:\n{ticket_list}",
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
            )
        }

        for role in staff_roles:

            overwrites[role] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            )

        channel = None

        try:

            username = clean_channel_name(interaction.user.name)

            channel = await guild.create_text_channel(
                name=username,
                overwrites=overwrites,
                reason="Hannibal ticket creation"
            )

            ticket_id = database.create_ticket(
                guild.id,
                interaction.user.id,
                channel.id,
                category
            )

            embed = ticket_embed(
                ticket_id,
                category,
                interaction.user
            )

            for label, answer in answers.items():
                add_long_field(embed, label, answer)

            staff_mentions = " ".join(
                role.mention for role in staff_roles
            )

            await channel.send(
                content=f"{interaction.user.mention} {staff_mentions}",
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

        result = await finish_ticket(
            interaction,
            ticket,
            self.reason.component.value
        )

        if result is None:
            message = "Hannibal could not close this ticket. Check permissions."

        elif result:
            message = "Ticket closed and transcript saved successfully."

        else:
            message = (
                "Ticket closed, but transcript saving failed. "
                "Check the log channel and permissions."
            )

        await interaction.followup.send(
            message,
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
        style=discord.ButtonStyle.danger,
        custom_id="hannibal:general"
    )
    async def general(self, interaction, button):
        await interaction.response.send_modal(TicketModal("general"))

    @discord.ui.button(
        label="Crew Signup",
        emoji="⚔️",
        style=discord.ButtonStyle.primary,
        custom_id="hannibal:crew"
    )
    async def crew(self, interaction, button):
        await interaction.response.send_modal(TicketModal("crew"))

    @discord.ui.button(
        label="Partnership",
        emoji="🤝",
        style=discord.ButtonStyle.success,
        custom_id="hannibal:partnership"
    )
    async def partnership(self, interaction, button):
        await interaction.response.send_modal(TicketModal("partnership"))


# =========================
# OPEN TICKET CONTROLS
# =========================

class TicketOpenView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)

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
                f"This ticket has already been claimed by <@{ticket[4]}>.",
                ephemeral=True
            )
            return

        opener = interaction.guild.get_member(ticket[1])

        if opener is None:
            try:
                opener = await interaction.guild.fetch_member(ticket[1])
            except discord.NotFound:
                opener = None

        if opener is None:
            await interaction.response.send_message(
                "Could not find the ticket creator.",
                ephemeral=True
            )
            return

        new_name = claimed_channel_name(
            opener,
            interaction.user
        )

        try:
            await interaction.channel.edit(
                name=new_name,
                reason=f"Ticket claimed by {interaction.user}"
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "Hannibal needs Manage Channels permission to rename this ticket.",
                ephemeral=True
            )
            return

        except discord.HTTPException as error:
            print(f"Channel rename error: {error}")

            await interaction.response.send_message(
                "Could not rename this ticket channel.",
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
                title="Ticket Claimed",
                description=(
                    f"👑 **Ticket Owner:** {opener.mention}\n"
                    f"**Claimed By:** {interaction.user.mention}\n\n"
                    f"**Channel renamed to:** `{new_name}`"
                ),
                color=discord.Color.green()
            )
        )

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

        result = await finish_ticket(
            interaction,
            ticket,
            "No reason provided.",
            control_message=interaction.message
        )

        if result is None:
            message = "Hannibal could not close this ticket. Check permissions."
        elif result:
            message = "Ticket closed and transcript saved."
        else:
            message = "Ticket closed, but transcript saving failed."

        await interaction.followup.send(
            message,
            ephemeral=True
        )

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

        await interaction.followup.send("🔓 Ticket reopened.")

    @discord.ui.button(
        label="Delete",
        emoji="🗑️",
        style=discord.ButtonStyle.danger,
        custom_id="hannibal:delete"
    )
    async def delete(self, interaction, button):

        settings = get_settings(interaction.guild.id)
        ticket = get_ticket(interaction.channel.id)

        if not is_staff(interaction.user, settings):
            await interaction.response.send_message(
                "Only staff can delete tickets.",
                ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        if ticket and ticket[3] == "open":

            saved = await send_ticket_log(
                interaction.guild,
                interaction.channel,
                ticket,
                closed_by=interaction.user,
                reason="Ticket deleted while still open."
            )

            if not saved:
                await interaction.followup.send(
                    "Transcript could not be saved. Ticket was not deleted.",
                    ephemeral=True
                )
                return

        with database.get_db() as db:
            db.execute(
                """
                UPDATE tickets SET status = 'deleted'
                WHERE channel_id = ?
                """,
                (interaction.channel.id,)
            )

        await interaction.followup.send(
            "Deleting ticket...",
            ephemeral=True
        )

        await interaction.channel.delete(
            reason=f"Ticket deleted by {interaction.user}"
        )


# =========================
# PING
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
# PROFESSIONAL EMBED BUILDER
# =========================

class EmbedAppearanceForm(discord.ui.Modal):

    def __init__(self, embed_data):

        super().__init__(title="Hannibal | Embed Appearance")

        self.embed_data = embed_data

        self.thumbnail = discord.ui.TextInput(
            label="Thumbnail URL",
            placeholder="https://example.com/thumbnail.png",
            required=False,
            max_length=500
        )

        self.image = discord.ui.TextInput(
            label="Main Image URL",
            placeholder="https://example.com/image.png",
            required=False,
            max_length=500
        )

        self.channel = discord.ui.TextInput(
            label="Destination Channel",
            placeholder="Leave blank or enter #channel / channel ID",
            required=False,
            max_length=100
        )

        self.add_item(self.thumbnail)
        self.add_item(self.image)
        self.add_item(self.channel)

    async def on_submit(self, interaction):

        data = self.embed_data

        colour_text = data["color"].strip()

        if colour_text.startswith("#"):
            colour_text = colour_text[1:]

        if not re.fullmatch(r"[0-9a-fA-F]{6}", colour_text):
            await interaction.response.send_message(
                "Invalid HEX colour. Example: `#5865F2`.",
                ephemeral=True
            )
            return

        total_characters = (
            len(data["title"])
            + len(data["description"])
            + len(data["footer"])
            + len(data["author"])
        )

        if total_characters > 6000:
            await interaction.response.send_message(
                "Your embed exceeds Discord's 6000-character total limit. "
                "Shorten the title, description, footer or author.",
                ephemeral=True
            )
            return

        for label, value in (
            ("Thumbnail", self.thumbnail.value),
            ("Main image", self.image.value)
        ):

            if value.strip() and not re.match(
                r"^https?://",
                value.strip(),
                re.IGNORECASE
            ):
                await interaction.response.send_message(
                    f"{label} URL must begin with `https://` or `http://`.",
                    ephemeral=True
                )
                return

        embed = discord.Embed(
            title=data["title"],
            description=data["description"],
            color=discord.Color(int(colour_text, 16)),
            timestamp=discord.utils.utcnow()
        )

        if data["footer"]:
            embed.set_footer(text=data["footer"])
        else:
            embed.set_footer(text="Hannibal • Custom Bot")

        if data["author"]:
            embed.set_author(name=data["author"])

        if self.thumbnail.value.strip():
            embed.set_thumbnail(url=self.thumbnail.value.strip())

        if self.image.value.strip():
            embed.set_image(url=self.image.value.strip())

        guild = interaction.guild

        if guild is None:
            await interaction.response.send_message(
                "This command must be used inside a server.",
                ephemeral=True
            )
            return

        channel = interaction.channel
        channel_input = self.channel.value.strip()

        if channel_input:

            match = re.fullmatch(
                r"(?:<#(\d+)>|(\d+))",
                channel_input
            )

            if not match:
                await interaction.response.send_message(
                    "Invalid channel. Enter a channel mention or channel ID.",
                    ephemeral=True
                )
                return

            channel_id = int(match.group(1) or match.group(2))
            channel = guild.get_channel(channel_id)

            if channel is None or not isinstance(
                channel,
                (discord.TextChannel, discord.Thread)
            ):
                await interaction.response.send_message(
                    "I couldn't find a valid text channel in this server.",
                    ephemeral=True
                )
                return

        # Safely retrieve Hannibal's member object.
        bot_member = guild.get_member(bot.user.id)

        if bot_member is None:
            try:
                bot_member = await guild.fetch_member(bot.user.id)
            except discord.HTTPException:
                bot_member = None

        if bot_member is None:
            await interaction.response.send_message(
                "Hannibal could not verify its server permissions.",
                ephemeral=True
            )
            return

        permissions = channel.permissions_for(bot_member)

        if not permissions.send_messages or not permissions.embed_links:
            await interaction.response.send_message(
                "Hannibal needs Send Messages and Embed Links permissions "
                f"in {channel.mention}.",
                ephemeral=True
            )
            return

        try:

            await channel.send(embed=embed)

            await interaction.response.send_message(
                f"✅ Your embed has been published in {channel.mention}.",
                ephemeral=True
            )

        except discord.Forbidden:

            await interaction.response.send_message(
                "Hannibal doesn't have permission to publish the embed there.",
                ephemeral=True
            )

        except discord.HTTPException as error:

            print(f"Embed publishing error: {error}")

            await interaction.response.send_message(
                "Discord couldn't publish the embed. Check your content and image URLs.",
                ephemeral=True
            )


class EmbedContinueView(discord.ui.View):

    def __init__(self, embed_data, owner_id):

        super().__init__(timeout=180)

        self.embed_data = embed_data
        self.owner_id = owner_id

    async def interaction_check(self, interaction):

        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This embed builder belongs to someone else.",
                ephemeral=True
            )
            return False

        return True

    @discord.ui.button(
        label="Continue to Appearance",
        emoji="➡️",
        style=discord.ButtonStyle.primary
    )
    async def continue_button(self, interaction, button):

        await interaction.response.send_modal(
            EmbedAppearanceForm(self.embed_data)
        )


class EmbedMainForm(discord.ui.Modal):

    def __init__(self):

        super().__init__(title="Hannibal | Embed Builder")

        self.embed_title = discord.ui.TextInput(
            label="Embed Title",
            placeholder="Enter your embed title...",
            max_length=256,
            required=True
        )

        self.description = discord.ui.TextInput(
            label="Description",
            placeholder="Write your embed content here...",
            style=discord.TextStyle.paragraph,
            max_length=4000,
            required=True
        )

        self.color = discord.ui.TextInput(
            label="Embed Colour (HEX)",
            placeholder="#5865F2",
            default="#5865F2",
            max_length=7,
            required=True
        )

        self.footer = discord.ui.TextInput(
            label="Footer",
            placeholder="Hannibal • Custom Bot",
            max_length=2048,
            required=False
        )

        self.author = discord.ui.TextInput(
            label="Author Name",
            placeholder="Optional author name",
            max_length=256,
            required=False
        )

        self.add_item(self.embed_title)
        self.add_item(self.description)
        self.add_item(self.color)
        self.add_item(self.footer)
        self.add_item(self.author)

    async def on_submit(self, interaction):

        embed_data = {
            "title": self.embed_title.value,
            "description": self.description.value,
            "color": self.color.value,
            "footer": self.footer.value,
            "author": self.author.value
        }

        await interaction.response.send_message(
            "### Embed Details Saved\n"
            "Your main embed details have been saved.\n\n"
            "Press the button below to configure images and the destination channel.",
            view=EmbedContinueView(
                embed_data,
                interaction.user.id
            ),
            ephemeral=True
        )


@bot.tree.command(
    name="embed",
    description="Create a professional custom embed"
)
@app_commands.checks.has_permissions(manage_messages=True)
async def create_embed(interaction: discord.Interaction):

    await interaction.response.send_modal(
        EmbedMainForm()
    )


@create_embed.error
async def create_embed_error(interaction, error):

    if isinstance(error, app_commands.MissingPermissions):
        message = "You need Manage Messages permission to create embeds."

    else:
        print(f"Embed command error: {error}")
        message = "Something went wrong opening the embed builder."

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
# MULTI-ROLE PICKER
# =========================

class StaffRoleSelect(discord.ui.RoleSelect):

    def __init__(self):
        super().__init__(
            placeholder="Select all staff roles...",
            min_values=1,
            max_values=25
        )

    async def callback(self, interaction):

        view = self.view

        view.selected_roles = [
            role for role in self.values
            if role != interaction.guild.default_role
            and not role.managed
        ]

        await interaction.response.edit_message(
            content=(
                f"Selected **{len(view.selected_roles)} staff roles**.\n"
                "Press Confirm to save them."
            ),
            view=view
        )


class StaffRoleSetupView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=180)
        self.selected_roles = []
        self.add_item(StaffRoleSelect())

    @discord.ui.button(
        label="Confirm",
        emoji="✅",
        style=discord.ButtonStyle.success
    )
    async def confirm(self, interaction, button):

        if not self.selected_roles:
            await interaction.response.send_message(
                "Select at least one valid staff role first.",
                ephemeral=True
            )
            return

        guild_id = interaction.guild.id

        with database.get_db() as db:

            db.execute(
                """
                DELETE FROM staff_roles
                WHERE guild_id = ?
                """,
                (guild_id,)
            )

            db.executemany(
                """
                INSERT INTO staff_roles (guild_id, role_id)
                VALUES (?, ?)
                """,
                [
                    (guild_id, role.id)
                    for role in self.selected_roles
                ]
            )

            db.execute(
                """
                UPDATE settings
                SET staff_role_id = ?
                WHERE guild_id = ?
                """,
                (self.selected_roles[0].id, guild_id)
            )

        mentions = "\n".join(
            role.mention for role in self.selected_roles
        )

        await interaction.response.edit_message(
            content=(
                "✅ **Staff roles saved successfully!**\n\n"
                f"{mentions}"
            ),
            view=None
        )

        self.stop()


# =========================
# TICKET SETUP
# =========================

@bot.tree.command(
    name="ticket-setup",
    description="Configure Hannibal's ticket system"
)
@app_commands.describe(
    log_channel="Channel where transcripts will be saved",
    panel_channel="Channel where the panel will appear"
)
@app_commands.checks.has_permissions(administrator=True)
async def ticket_setup(
    interaction: discord.Interaction,
    log_channel: discord.TextChannel,
    panel_channel: discord.TextChannel
):

    with database.get_db() as db:
        db.execute(
            """
            INSERT INTO settings
            (guild_id, staff_role_id, log_channel_id, panel_channel_id)
            VALUES (?, NULL, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                log_channel_id = excluded.log_channel_id,
                panel_channel_id = excluded.panel_channel_id
            """,
            (
                interaction.guild.id,
                log_channel.id,
                panel_channel.id
            )
        )

    await interaction.response.send_message(
        "Select your staff roles below. You can select multiple roles.",
        view=StaffRoleSetupView(),
        ephemeral=True
    )

    await interaction.followup.send(
        "After confirming your roles, run `/ticket-publish` to publish the panel.",
        ephemeral=True
    )


# =========================
# PUBLISH PANEL
# =========================

@bot.tree.command(
    name="ticket-publish",
    description="Publish Hannibal's ticket panel"
)
@app_commands.checks.has_permissions(administrator=True)
async def ticket_publish(interaction: discord.Interaction):

    settings = get_settings(interaction.guild.id)
    staff_roles = get_staff_roles(interaction.guild.id)

    if not settings or not settings[1] or not settings[2]:
        await interaction.response.send_message(
            "Run `/ticket-setup` first.",
            ephemeral=True
        )
        return

    if not staff_roles:
        await interaction.response.send_message(
            "Configure staff roles first using `/ticket-setup`.",
            ephemeral=True
        )
        return

    panel_channel = interaction.guild.get_channel(settings[2])

    if panel_channel is None:
        await interaction.response.send_message(
            "The configured panel channel no longer exists.",
            ephemeral=True
        )
        return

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
