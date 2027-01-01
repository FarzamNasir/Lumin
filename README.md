# Lumin

A free, ad-free AI news email. You describe what you want to read about and what you never want to see, and Lumin sends you a short issue at 8 am in your time zone: daily, on weekdays or weekly.

> **Lumin is being rebuilt, step by step.** What is done and what comes next is in the [rebuild plan](docs/rebuild-plan.md).

## How it works

Two jobs and a website share one database:

1. **Newsroom** (every 3 hours) collects articles, groups reports of the same event, then summarizes and scores each story once. Once a day it also finds subjects that people in AI are talking about in several places, such as a new technique or tool.
2. **Delivery** (every hour) finds readers whose next issue is due, picks stories for each of them, and schedules the email for exactly 8 am their time.
3. **Website** shows people what Lumin understood from their words, with real stories, before they sign up. Readers also change their settings and unsubscribe there. It never sends issues, so a problem with it can't delay one.

Each reader has one `next_send_at` time, so all frequencies and time zones go through the same code.

## Project layout

| Path | Contents |
|---|---|
| `lumin/newsroom/` | Collects, groups, judges and summarizes the news, and finds trends |
| `lumin/matching/` | Reads what a reader wants, blocks what they don't, and picks their stories |
| `lumin/delivery/` | Prepares each reader's issue, writes the email and schedules it at Resend |
| `lumin/readers/` | Signs readers up, changes what they get, and checks that there is room for them |
| `lumin/website/` | The pages, their forms and their design |
| `lumin/schedule.py` | When each issue is due and what period it covers |
| `lumin/db/` | Database tables and connections |
| `lumin/llm.py` | The AI client, which keeps within Groq's free limits |
| `lumin/config.py`, `lumin/topics.py` | Settings, and the list of topics |
| `.github/workflows/` | Tests on every change, the newsroom every 3 hours, delivery every hour, and database changes when they are merged |
| `timer/` | Starts both jobs on time, because GitHub's own schedule can be hours late |
| `migrations/` | Database changes, in order |
| `tests/` | Automated tests |
| `vercel.json` | How Vercel runs the website |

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

### The website on your own computer

In `.env`, keep the two `TURNSTILE` test keys, which let everyone through, and turn on the `BASE_URL` line, so that links in emails lead to your computer. Then start it and open http://localhost:8000:

```sh
uv run uvicorn lumin.website.app:app --reload
```

It uses the database and keys in your `.env`. Without `RESEND_API_KEY`, the pages open but nobody can use the form. With it, signing up **sends a real email**.

### Readers

Readers sign up and change their settings on the website. You can also manage them from the command line. It prints personal details, so never use it in a GitHub job, whose logs are public:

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

### Database changes

After changing `lumin/db/models.py`, create a migration and read it before using it:

```sh
uv run alembic revision --autogenerate -m "what changed"
```

GitHub applies it as soon as it's merged into `main`. The website may go live a little earlier or later, so a change has to work with the previous version of the code too: add first, and remove only in a later change.

## Putting it online

Everything runs from `main`: the jobs on GitHub, the website on Vercel. All of it fits in free plans.

### Jobs

1. On GitHub, under **Settings > Secrets and variables > Actions**, add `DATABASE_URL`, `GROQ_API_KEY` and `RESEND_API_KEY`.
2. Set up the [timer](timer/README.md), which starts the jobs on time.

### Website

1. **Bot check.** In Cloudflare, open **Turnstile** and choose **Add widget**. Enter your domain as the hostname and choose the mode **Managed**. You get a site key and a secret key.
2. **Vercel.** Import this repository as a new project. Add `DATABASE_URL`, `GROQ_API_KEY`, `RESEND_API_KEY`, `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY` as environment variables, only for **Production**. For another domain than `luminnews.dev`, also set `BASE_URL` and `SENDER`, here and in the delivery workflow.
3. **Domain.** Add it in the project's **Settings > Domains**, and create the DNS record that Vercel shows.
   - The address without `www` has to be the main one, and `www` may only redirect to it. Vercel suggests the opposite, but the unsubscribe button in mail apps doesn't follow redirects.
   - In Cloudflare's DNS settings, set the record to **DNS only**. Behind Cloudflare's proxy, many visitors would share one internet address, and the limits on signing up would stop real people.

Vercel then updates the website after every merge into `main`. `vercel.json` keeps all other branches offline.
