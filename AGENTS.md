# AGENTS.md

Instructions for AI coding agents working on this template.

## What this app is
A Flask app that manages a Telegram channel. A background thread (`scheduler_loop`) publishes one post per slot in `POST_TIMES`: it takes an unseen article from `RSS_FEEDS`, asks an OpenAI-compatible model to write the post, and sends it to `CHANNEL_ID`. The bot chat (`/start`, `/post_now`, `/status`) works through a webhook at `POST /telegram/<secret>`. Never switch to long polling.

## Run locally
```
pip install -r requirements.txt
TELEGRAM_BOT_TOKEN=<token> CHANNEL_ID=@channel AI_API_KEY=<key> PUBLIC_URL=https://<tunnel> python app.py
```
Production: `gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 app:app`. Keep one worker: the scheduler thread runs in every worker.

## Rules
- No keys in code. Every setting is an environment variable and is listed in `cmo-studio.json`. Keep both in sync.
- Keep the badge script in `templates/base.html`.
- Tables (`posted`, `slots`) are created on startup in `SCHEMA`.

## Files
- `app.py`: config, DB, Telegram, RSS + AI, scheduler, routes.
- `templates/`, `static/`: status page.
- `cmo-studio.json`: runtime, startup command, env list read by CMO Studio.
