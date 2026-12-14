
import os
import discord
from discord import app_commands

TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.default()

class CustomBot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await self.tree.sync()

bot = CustomBot()

@bot.event
async def on_ready():
    print(f"Hannibal online: {bot.user}")

@bot.tree.command(name="ping", description="Check bot status")
async def ping(interaction: discord.Interaction):
    embed = discord.Embed(
        title="Pong!",
        description="Hannibal is online and operational.",
        color=discord.Color.green()
    )
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="embed", description="Create a custom embed")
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

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing")

bot.run(TOKEN)
