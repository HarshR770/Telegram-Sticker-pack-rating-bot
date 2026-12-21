# Telegram Sticker Pack Rating Bot

A Python Telegram bot that lets you rate any sticker pack out of **10** by picking one sticker for each of three tiers:
- **Best**
- **Mid**
- **Underrated**

Plus an optional comment! When submitted, the bot displays the summary card (pack link, score bar, optional comment) followed by all three chosen stickers labeled with their tiers, and saves everything to a local SQLite database.

## Setup

### 1. Create your bot with @BotFather on Telegram
1. Open Telegram and search for **`@BotFather`** (verified blue checkmark).
2. Send `/newbot`.
3. Choose a display name (e.g., `Sticker Pack Rater`).
4. Choose a username ending in `bot` (e.g., `my_sticker_rater_bot`).
5. Copy the **HTTP API token** it gives you (keep it secret!).

### 2. Configure the project
1. Copy `.env.example` to `.env`:
   ```powershell
   Copy-Item .env.example .env
   ```
2. Open `.env` and paste your token:
   ```env
   BOT_TOKEN=123456789:ABCdef...
   ```

### 3. Install dependencies & run
```powershell
python -m pip install -r requirements.txt
python bot.py
```

## Bot Commands
- `/start` — Open the welcome menu
- `/rate` — Start rating a sticker pack
- `/myratings` — View your past ratings (click any to re-display the 3 stickers)
- `/packstats <link_or_name>` — Check average score and recent comments for a pack
- `/cancel` — Cancel an in-progress rating
"# Telegram-Sticker-pack-rating-bot" 
