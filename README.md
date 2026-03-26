# Strahovach Telegram Bot

Telegram bot for an insurance agency with a single-message inline UI, local JSON/CSV persistence, policy management, FAQ content, user reviews, and an AI-assisted accident claim intake flow powered by OpenAI.

[![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![python-telegram-bot](https://img.shields.io/badge/python--telegram--bot-20.5-brightgreen)](https://python-telegram-bot.org/)
[![OpenAI](https://img.shields.io/badge/OpenAI-gpt--4o--mini-412991)](https://platform.openai.com/)

## Overview

This project is a Telegram bot for an insurance workflow called `Страховач`. It is built around a single editable bot message and inline keyboards instead of reply keyboards. The bot lets users:

- browse insurance FAQ sections;
- add, view, edit, and delete policies;
- receive policy expiry reminders;
- leave moderated reviews;
- submit accident claims through an AI-assisted intake flow;
- opt in or out of promo messaging.

The current implementation is a single-file bot application with local file-based persistence.

## Key Features

- Single-message inline interface.
  Most user navigation happens inside one editable message using `InlineKeyboardMarkup` and `edit_message_text`.
- Policy management.
  Users can add, view, edit, and delete policies stored in `policies.json`.
- Reminder scheduler.
  The bot checks policy expiration dates and sends reminder messages based on per-policy notification settings.
- AI accident claim intake.
  The `/dtp` flow uses `AsyncOpenAI` with `gpt-4o-mini` to convert a free-form incident description into structured JSON, then asks the user to confirm before forwarding it to the owner.
- FAQ and document delivery.
  FAQ sections are stored in `faq.json`, and KASKO-related PDF files can be sent from `PDFki/`.
- Reviews system.
  Users can submit reviews, which are stored in `feedback.json` and published manually by toggling `public=true`.
- CTA analytics and promo jobs.
  CTA impressions are logged to `cta_stats.csv`, and the bot includes weekly promo broadcasts plus a daily CTA report.

## Tech Stack

- Python
- `python-telegram-bot[job-queue]`
- `openai` with `AsyncOpenAI`
- `python-dotenv`
- Local JSON/CSV files for persistence

## Repository Layout

```text
.
├── strahovach_bot.py   # Main bot application
├── README.md           # English project documentation
├── README_RU.md        # Russian project documentation
├── REDESIGN_SPEC.md    # Local redesign/refactor specification
├── requirements.txt    # Python dependencies
├── .env.example        # Environment variable template
├── faq.json            # FAQ content
├── feedback.json       # User reviews storage
├── policies.json       # User policy data
├── name_history.json   # User name history
├── cta_stats.csv       # CTA analytics log
└── PDFki/              # Insurance-related PDF assets
```

## Requirements

- Python 3.11 or newer
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- An OpenAI API key for the AI claim flow
- A Telegram numeric user ID for the bot owner

## Setup

1. Clone or download the repository.
2. Open the project directory.
3. Create and activate a virtual environment.
4. Install dependencies.
5. Copy `.env.example` to `.env` and fill in the required values.
6. Run the bot.

```bash
python -m venv .venv

# Linux / macOS
source .venv/bin/activate

# Windows PowerShell
.venv\Scripts\Activate.ps1

pip install -r requirements.txt
python strahovach_bot.py
```

## Configuration

Copy `.env.example` to `.env` and set:

| Variable | Required | Description |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | Yes | Telegram bot token |
| `OWNER_ID` | Yes | Telegram numeric user ID that receives AI claims and reports |
| `OPENAI_API_KEY` | Yes for AI flow | OpenAI API key used by the accident claim assistant |

## User Commands

| Command | Description |
| --- | --- |
| `/start` | Start the bot and open the main inline UI |
| `/menu` | Return to the main inline menu |
| `/help` | Open the FAQ/help screen |
| `/addpolicy` | Start the policy creation flow |
| `/mypolicies` | Open the current user policy list |
| `/reviews` | Open published reviews |
| `/dtp` | Start the AI-assisted accident claim flow |
| `/setname <name>` | Save a display name |
| `/namehistory` | Show previous saved names |
| `/mute_promotions` | Disable promo broadcasts for the user |
| `/unmute_promotions` | Re-enable promo broadcasts |
| `/cancel` | Cancel the current multi-step flow |

## Owner-Only Command

| Command | Description |
| --- | --- |
| `/edit <faq_key> <text>` | Update one FAQ section in `faq.json` |

## Data Files

The bot uses local files instead of a database:

- `policies.json`
  Per-user policies, notification settings, and promo preferences.
- `faq.json`
  FAQ text blocks used by the inline help section.
- `feedback.json`
  User reviews with moderation via the `public` flag.
- `name_history.json`
  Current and previous saved display names.
- `cta_stats.csv`
  CTA impression log used for daily reporting.

If one of these files is missing, the bot recreates it with default content at startup.

## Background Jobs

The bot schedules background jobs through the PTB job queue:

- hourly policy reminder checks;
- weekly promo broadcasts;
- daily CTA summary report to `OWNER_ID`.

## AI Claim Flow

The accident claim flow uses `AsyncOpenAI` and `gpt-4o-mini` to extract structured fields from free-form user input:

```json
{
  "incident_type": "ДТП | Угон | Стихийное бедствие | Повреждение имущества | Другое",
  "incident_date": "DD.MM.YYYY | Не указана",
  "damage_details": "Short damage summary",
  "urgency_level": "Критический | Высокий | Средний | Низкий"
}
```

The bot shows the parsed result to the user first and only forwards it to the owner after explicit confirmation.

## Notes

- The current UI is centered around inline keyboards and one main editable message.
- The project currently stores data in local JSON/CSV files, which is simple to run but not ideal for larger multi-instance deployments.
- The bot code currently lives in a single main file: `strahovach_bot.py`.
- The repository does not currently include an automated test suite.

## License

The project is distributed under the **MIT** License. See the `LICENSE` file for details.
