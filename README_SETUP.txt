HANNIBAL DASHBOARD FILES

Files:
- dashboard.py: Flask dashboard, Discord OAuth2 login, ticket actions, settings, panel publishing, embed builder.
- database.py: safe SQLite connection and schema setup. Keeps the same hannibal.db file.
- requirements.txt: Python packages.
- MAIN_PY_INTEGRATION.txt: exact small additions/fix needed in your existing main.py.

HOST ENVIRONMENT VARIABLES
Keep your existing:
- DISCORD_TOKEN

Add:
- DISCORD_CLIENT_ID = your Discord application's Client ID
- DISCORD_CLIENT_SECRET = your Discord application's OAuth2 Client Secret
- DASHBOARD_SECRET_KEY = a long random secret (do not share it)
- DASHBOARD_REDIRECT_URI = https://YOUR-PUBLIC-DASHBOARD-DOMAIN/login/callback

Discord Developer Portal:
OAuth2 -> Redirects:
Add the exact same DASHBOARD_REDIRECT_URI.

Host:
- Expose the public web port configured by SERVER_PORT or PORT.
- The app uses SERVER_PORT first, then PORT, then 8080.
- HTTPS is required for the secure login cookie.
- Start the bot with your normal command: python main.py

IMPORTANT LIMITATIONS / SAFETY
- Do not publish DISCORD_TOKEN, CLIENT_SECRET, or DASHBOARD_SECRET_KEY.
- Never delete hannibal.db.
- Keep the bot's Manage Channels, View Channels, Send Messages, Embed Links, and Read Message History permissions.
- The dashboard checks Discord administrator permissions again when selecting a server.
- Dashboard OAuth access tokens are stored in process memory and are not placed in the browser cookie. A process restart will require logging in again.
- Ticket transcripts fetched by dashboard actions include up to the latest 1,000 messages.
- Dashboard ticket close/reopen/delete actions alter the real Discord channel.
