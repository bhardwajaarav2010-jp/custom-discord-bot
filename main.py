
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
    print(f"Bot online: {bot.user}")

@bot.tree.command(name="ping", description="Check bot status")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=discord.Embed(
            title="Pong!",
            description="The bot is online and working.",
            color=discord.Color.green()
        )
    )

@bot.tree.command(name="embed", description="Create a beautiful embed")
@app_commands.describe(
    title="Embed title",
    description="Embed description",
    color="Hex colour, e.g. #FF0000"
)
async def create_embed(
    interaction: discord.Interaction,
    title: str,
    description: str,
    color: str = "#5865F2"
):
    try:
        embed_color = discord.Color(
            int(color.replace("#", ""), 16)
        )
    except ValueError:
        await interaction.response.send_message(
            "Invalid hex colour!",
            ephemeral=True
        )
        return

    embed = discord.Embed(
        title=title,
        description=description,
        color=embed_color
    )

    embed.set_footer(text="Custom Bot")

    await interaction.response.send_message(embed=embed)

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN environment variable is missing")

bot.run(TOKEN)
