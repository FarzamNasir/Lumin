# Timer

GitHub's schedules can be hours late or never start, and an 8 am email can't wait. This small
Cloudflare Worker starts the jobs on time instead. It fits in Cloudflare's free plan. GitHub's
own schedules stay on as a backup, and a job that runs twice does no harm.

| Job | Starts (UTC) |
|---|---|
| Newsroom | Minute 13, every three hours |
| Delivery | Minute 43, every hour |

## Setup

**1. Create a GitHub token that can only start jobs**

1. Open [github.com/settings/personal-access-tokens/new](https://github.com/settings/personal-access-tokens/new).
2. Name it `lumin-timer` and choose an expiration date. Put a reminder in your calendar, because the timer stops working on that day.
3. Under **Repository access**, choose **Only select repositories**, then `Lumin`.
4. Under **Permissions**, add the repository permission **Actions** and set it to **Read and write**.
5. Generate the token and keep the page open. It is shown only once.

**2. Create the Worker**

1. In the Cloudflare dashboard, open **Workers & Pages** and create a Worker from the "Hello World" example. Name it `lumin-timer`.
2. Choose **Edit code**, replace everything with the contents of [worker.js](worker.js), and deploy.
3. In the Worker's **Settings**, under **Variables and Secrets**, add a **Secret** named `GITHUB_TOKEN` with the token as its value.
4. Also in **Settings**, under **Trigger Events**, add a **Cron Trigger** with this expression: `13,43 * * * *`

**3. Check it**

Within an hour, a Delivery run should appear on the repository's **Actions** page. If it doesn't, the Worker's log on Cloudflare shows what GitHub answered.
