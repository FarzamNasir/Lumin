# Lumin

A free, ad-free AI news email. You describe what you want to read about and what you never want to see, and Lumin sends you a short issue at 8 am in your time zone: daily, on weekdays or weekly.

> **Lumin is being rebuilt.** The first version is offline. Progress and design are in the [rebuild plan](docs/rebuild-plan.md).

## How it works

Two jobs share one database:

1. **Newsroom** (every 3 hours) collects articles, groups reports of the same event, then summarizes and scores each story once. Once a day it also finds subjects that people in AI are talking about in several places, such as a new technique or tool.
2. **Delivery** (every hour) finds readers whose next issue is due, picks stories for each of them, and schedules the email for exactly 8 am their time.

Each reader has one `next_send_at` time, so all frequencies and time zones go through the same code.

## Project layout

| Path | Contents |
|---|---|
| `lumin/newsroom/` | Collects, groups, judges and summarizes the news, and finds trends |
| `lumin/matching/` | Reads what a reader wants, blocks what they don't, and picks their stories |
| `lumin/delivery/` | Prepares each reader's issue, writes the email and schedules it at Resend |
| `lumin/readers/` | Adds readers and changes what they get |
| `lumin/schedule.py` | When each issue is due and what period it covers |
| `lumin/db/` | Database tables and connections |
| `lumin/llm.py` | The AI client, which keeps within Groq's free limits |
| `lumin/config.py`, `lumin/topics.py` | Settings, and the list of topics |
| `.github/workflows/` | Tests on every change, the newsroom every 3 hours and delivery every hour |
| `timer/` | Starts both jobs on time, because GitHub's own schedule can be hours late |
| `migrations/` | Database changes, in order |
| `tests/` | Automated tests |
| `legacy/` | Parts of the first version waiting to be reused |

## Development

You need [uv](https://docs.astral.sh/uv/). It installs the right Python version and everything else.

```sh
uv sync                        # install
uv run pytest                  # run the tests, no database setup needed
uv run ruff check .            # check the code
```

The tests start their own temporary Postgres and never touch your real database.

To use a real database, copy `.env.example` to `.env`, fill in `DATABASE_URL` and `GROQ_API_KEY`, then run:

```sh
uv run python -m lumin.db               # create or update the tables
uv run python -m lumin.newsroom         # collect and prepare the news once
uv run python -m lumin.newsroom report  # only show the best recent stories
```

Once there are stories, you can preview an issue for any description. It sends nothing:

```sh
uv run python -m lumin.matching "new models and AI research" --avoid "crypto"
uv run python -m lumin.matching "AI in schools, nothing technical" --weekly
```

Every scheduled run also shows this report on its page, under **Actions > Newsroom** on GitHub.

Until the website is ready, readers are managed from the command line. It prints personal details, so never use it in a GitHub job, whose logs are public:

```sh
uv run python -m lumin.readers add you@example.com --name You --timezone Asia/Karachi --wants "new models and AI research"
uv run python -m lumin.readers change you@example.com --frequency weekly --day friday
uv run python -m lumin.readers now you@example.com   # make their next issue due now
uv run python -m lumin.readers stop you@example.com
```

Issues are sent by **Actions > Delivery** on GitHub, or by this command, which **sends real emails** and also needs `RESEND_API_KEY`:

```sh
uv run python -m lumin.delivery
```

After changing `lumin/db/models.py`, create a migration and read it before using it:

```sh
uv run alembic revision --autogenerate -m "what changed"
```
