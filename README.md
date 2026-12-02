[![Deploy to CMO Studio](https://studio.cmopartners.co/deploy-button.svg)](https://studio.cmopartners.co/deploy?repo=https://github.com/Nikitakomendant/telegram-channel-manager)

# Telegram channel manager

An AI content manager that runs your Telegram channel on autopilot. It reads RSS feeds, picks a fresh article, reads it, writes a short post with the article photo in your language and tone, and publishes it to your channel on your schedule. Webhook-based, no polling.

<!-- screenshot: add docs/screenshot.png of the channel and reference it here -->

## Set up in 5 minutes

1. Talk to [@BotFather](https://t.me/BotFather), send `/newbot`, copy the token.
2. Create your channel and add the bot as an **administrator** with permission to post.
3. Get a free AI key at [console.groq.com](https://console.groq.com) (any OpenAI-compatible provider works).
4. Click **Deploy to CMO Studio** and fill in the variables below.
5. Open `/setup` on your app URL. All checks should be green. Send `/post_now` to the bot to test.

## Environment variables

| Name | Needed | What it does |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | yes | Bot token from @BotFather. |
| `CHANNEL_ID` | yes | `@yourchannel` or a numeric id like `-1001234567890`. |
| `AI_API_KEY` | yes | Key for the AI provider. |
| `DATABASE_URL` | auto | Set when you link a database. Remembers posted articles so nothing repeats. |
| `TOPICS` | no | What the channel is about. Default: technology and AI. |
| `RSS_FEEDS` | no | Comma-separated feed URLs. Default: TechCrunch, Hacker News, The Verge. |
| `POST_TIMES` | no | e.g. `09:00,14:00,19:00` (default). |
| `TIMEZONE` | no | IANA name, e.g. `Europe/Kyiv`. Default `UTC`. |
| `LANGUAGE` | no | Language of posts. Default English. |
| `TONE` | no | Writing style. Default: clear, engaging, a bit witty. |
| `ADMIN_ID` | no | Your Telegram user id (the bot shows it on `/start`). Enables `/post_now` and `/status`. |
| `AI_BASE_URL` | no | Default `https://api.groq.com/openai/v1`. |
| `AI_MODEL` | no | One model or a comma-separated fallback chain. Default `openai/gpt-oss-120b,openai/gpt-oss-20b`. |
| `MAX_NEWS_AGE_HOURS` | no | Skip articles older than this. Default 24. |
| `CHANNEL_NAME` / `CHANNEL_LINK` | no | Link added at the end of each post. Default: your channel handle. |
| `EXTRA_RULES` | no | Extra instructions for the AI. |
| `WEBHOOK_SECRET` | no | Random string for the webhook path. Derived from the token if empty. |
| `PUBLIC_URL` | no | Defaults to `https://$WEBSITE_HOSTNAME`. |

## How it works

- Telegram calls `POST /telegram/<secret>`; wrong secret returns 404. The webhook is registered on startup and again on `/setup`.
- A background scheduler checks the clock every 30 seconds. Each slot in `POST_TIMES` is claimed once per day in Postgres, so a restart never double-posts.
- If a model is rate-limited, the next one in `AI_MODEL` is used. Refusals and unusable articles are skipped and never retried.
- Already published links are stored in the `posted` table. Without a database the bot still works but may repeat articles after a restart.
- `POST /post-now/<secret>` lets an external cron trigger a post.

## Run locally

```
pip install -r requirements.txt
TELEGRAM_BOT_TOKEN=123:abc CHANNEL_ID=@mychannel AI_API_KEY=... PUBLIC_URL=https://your-tunnel.example python app.py
```

## Change it with your AI agent

- "Add a daily digest post every evening with the top 3 stories of the day."
- "Add a button under each post that links to the source article."
- "Let me approve each post in a private chat before it is published."

## License

MIT
