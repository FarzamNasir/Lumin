# Lumin rebuild plan

Status: approved 27 December 2026. **Steps 1 to 5 are built, and the first real issue arrived at exactly 8 am on 28 December.** Trends were added after step 4. Step 2 is finished once a week of real news has been checked, and step 5 once the website is online and someone new has used it without help. Step 6 is next.

## 1. What we are building

A free, ad-free AI news email. Each reader describes what they want and what they never want to see. Lumin sends a short issue at 8 am in their time zone, as often as they choose.

### Decisions already made

| Topic | Decision |
|---|---|
| Delivery time | 8 am in the reader's own time zone |
| Frequency | Reader chooses daily, weekdays or weekly |
| Big news | At most two short items per issue. Can be turned off. Never includes anything the reader blocked |
| Trends | At most three subjects per daily issue and five per weekly one, only if they fit the reader. Can be turned off. Never blocked ones, and never an email with trends alone |
| Personal news | Must pass a minimum score. No padding on quiet days |
| Business model | Non-commercial, no ads |
| Budget | About $5–10 a month |
| Hosting | Vercel (website), GitHub Actions (jobs), Neon (database), Resend (email), Groq (AI) |

## 2. The main idea: prepare once, deliver separately

Different schedules only get complicated if each reader's email triggers its own news gathering. So Lumin runs two independent jobs.

```mermaid
flowchart LR
    SRC["News sources"] --> C
    subgraph Job1["Job 1: Newsroom (every 3 hours)"]
        C["Collect new articles"] --> G["Group into stories"] --> S["Summarize and score"]
    end
    S --> DB[("Neon: ready-to-use stories")]
    subgraph Job2["Job 2: Delivery (every hour)"]
        DUE["Who is due in the next 3 hours?"] --> PICK["Pick stories for each reader"] --> CHECK["Check and render"]
    end
    DB --> PICK
    CHECK -->|"send at exactly 8:00 local"| R["Resend"]
    WEB["Website on Vercel"] <--> DB
    WEB -->|"confirmation emails"| R
    R -->|"bounces and complaints"| DUE
```

- **The newsroom does not know about readers.** It keeps one shared shelf of finished stories, so each article is summarized once however many people receive it.
- **Delivery does not know about news gathering.** It asks who is due and picks from the shelf.

A new frequency later (say, twice a week) would be a new scheduling rule, not a new pipeline.

## 3. How mixed schedules work

### One field drives everything

Every reader has a `next_send_at` time, stored in UTC. The delivery job never looks at frequencies or time zones. It only asks: whose `next_send_at` is within the next 3 hours?

After an issue is created, Lumin calculates the reader's next time from their frequency, weekly day and time zone:

| Reader | Next issue after Friday's |
|---|---|
| Daily, Karachi | Saturday 08:00 local (03:00 UTC) |
| Daily, Kolkata | Saturday 08:00 local (02:30 UTC) |
| Weekdays, New York | Monday 08:00 local |
| Weekly on Sunday, Tokyo | Sunday 08:00 local (Saturday 23:00 UTC) |

This calculation was tested across a US clock change and a half-hour time zone.

### Arriving at exactly 8:00

GitHub's hourly jobs can start hours late or be skipped. So a small timer on Cloudflare starts them, and GitHub's own schedule is only a backup. Lumin also prepares each issue up to 3 hours early and hands it to Resend with an exact delivery time. A late or skipped run is picked up by the next one, and the reader still gets the email at 8:00.

The trade-off is that news from the last 1–3 hours before 8 am waits for the next issue.

### What each frequency receives

| | Daily | Weekdays | Weekly |
|---|---|---|---|
| Arrives | Every day | Monday to Friday | One chosen day, Sunday by default |
| Covers | Since their last issue | Since their last issue, so Monday includes the weekend | Since their last issue, about 7 days |
| Big news | Up to 2 | Up to 2 | Up to 2, the biggest of the week |
| Personal stories | Up to 6 | Up to 6 (8 on Monday) | Up to 10 |
| Trends | Up to 3 | Up to 3 | Up to 5 |
| Favours | Newest and relevant | Newest and relevant | Most important of the week, less weight on newness |

Every issue covers the time **since that reader's last issue was prepared**, rather than a fixed 24 hours. That is what makes one method work for every schedule. Counting from preparation, not arrival, means stories found in the hours between are never lost.

**What building it changed (step 4).**

- **An issue waits for the AI while there is time.** If the AI is unavailable, the next run tries again. Only in the last 75 minutes does Lumin fall back to its own ranking. That ranking used to leave readers with broad wishes, such as "AI safety", with nothing at all. Now they get the important stories on their topics, unless they wrote something to avoid, which only the AI can check.
- **The block list is checked twice**, the second time just before sending, because a summary written at the last moment can mention something that the title didn't.
- **An issue that never went out gives its stories back**, so they can appear in the next one.
- **Resend counts its 100 emails per UTC day**, not per rolling 24 hours, and an issue can be handed over the evening before it arrives. So Lumin checks both days.
- **One key per issue prevents duplicates.** In a check against the real service, Resend answered a repeated request with the same email and didn't create a second one.

### Edge cases

| Situation | What happens |
|---|---|
| New reader | First issue the next morning, whatever their frequency, so weekly readers don't wait days. Then their normal schedule. A weekly reader's second issue comes at least three days later, so it is never nearly empty |
| Changes frequency, day or time zone | `next_send_at` is recalculated immediately, with at least 12 hours between issues |
| Unsubscribes while an issue is waiting | The waiting email is cancelled at Resend |
| Nothing passes the quality bar | No email that day. Good stories carry over. After three skipped issues in a row, a short note suggests widening their interests |
| A story develops over several days | A weekly reader gets one up-to-date entry. A daily reader sees it again only if there is a major new development |
| Same job runs twice | The database allows one issue per reader per slot, and Resend ignores repeated requests for the same issue, so there are no duplicates |
| One reader's issue fails | It is retried on the next run. Everyone else is unaffected |
| Long outage | Issues more than 6 hours late are skipped for daily and weekday readers and still sent for weekly readers |

## 4. How stories are prepared

1. **Collect** from every source, with retries. Record when Lumin first saw each article, because some feeds print wrong or date-only times.
2. **Group** reports of the same event. A small free model finds likely matches, and the AI confirms them.
3. **Summarize** each story once from the article's own text. If the text can't be read, show the original headline and link, with no AI summary.
4. **Score** each story for importance using impact, source quality, how many outlets covered it, and community votes. No single signal decides.
5. **Tag** topics, companies, type of news and technical level, which makes filtering per reader cheap.

**What testing changed (step 2).**

- **Grouping.** Asking the AI to group 191 headlines in one go missed Mistral 5 and Gemini Titanium, so a small similarity model finds likely matches first and the AI only confirms them. The AI also merged unrelated research papers, until it had to write down what happened in each article before comparing them. When unsure, it keeps stories apart, because a wrong merge hides a story.
- **Facts.** A summary is thrown away if it contains a number or name that its source doesn't. This can't catch every mistake, but it catches invented figures, products and people. It compares whole words, so "intelligence" in a source doesn't excuse "Intel" in a summary, but other endings are fine. Two papers had no summary because it said "LLMs" and the source "LLM".
- **Major stories.** An independent list had 19 major stories from 14 to 26 December. 17 were clearly present in Lumin's sources, one only as a video, and one was not found. This looked back at past pages, so the real test is the first week of live runs. It also showed that Anthropic publishes model launches outside its news section, which is now covered.
- **Importance.** On 18 unseen headlines, 13 of the AI's scores were in the range set beforehand, and all six major ones were at the top. One AI opinion isn't precise, so coverage, source quality and votes also count.

### Sources

| Group | Sources | Tested 27 December |
|---|---|---|
| Labs | OpenAI, Anthropic (own sitemap), Google DeepMind, Google AI, Google Gemini, Google Research, Mistral, Meta Newsroom, Microsoft Research, NVIDIA, Hugging Face, GitHub | Working |
| Journalism | TechCrunch, The Verge, Ars Technica, Wired, MIT Technology Review, The Decoder, Techmeme, IEEE Spectrum | Working |
| Experts | Simon Willison, Latent Space, Import AI, Interconnects | Working |
| Courses | Anthropic's course list, DeepLearning.AI's channel | Added and tested 28 December |
| Research | arXiv papers picked by Hugging Face's readers, BAIR, Alignment Forum | Working |
| Video | The four existing YouTube channels and AI Engineer, using descriptions only. Shorts are skipped | Working |
| Signal only | Hacker News votes | Working |
| Trends | Hacker News, GitHub, Hugging Face models and papers, TLDR AI, X and Reddit (through Latent Space's daily roundup), AI Engineer talks | Added and tested 28 December |
| Left out | VentureBeat, The Guardian, MarkTechPost, The Robot Report, the old Meta feed | Blocked or out of date |

The first run on GitHub's servers returned the same number of articles from 31 of the 32 sources. Only Import AI was refused there, so Lumin now uses the feed on its author's own site, which works. All eight places for trends answer there too, including GitHub's search without a key. Each run's page on GitHub lists any source that failed.

### Trends

News says what happened. A trend is a subject that keeps coming up, such as a technique, a tool, a way of working or a debate. Lumin looks for them once a day:

1. **Read** what people share this week in eight places, and what was normal in the two months before.
2. **Count** the words that rose in several places. News can support a trend but never start one, and company and model names don't count, because new models already arrive as news.
3. **Keep the posts that belong together**, using the small free model.
4. **Judge** with the AI which of these are real subjects. Single events, whole fields and accidental matches are dropped.
5. **Explain** the best ones from their own pages, in plain words: what it is and why now. The same check for invented names and numbers applies.
6. **Check every claim.** The AI looks at each text a second time and has to quote the proof for every claim. What isn't proven is cut, mixed subjects are dropped, and the site of an unrelated post is no longer named. Code checks the dates, because the AI missed a wrong one.

A subject needs at least three posts from two communities, not counting the news, and isn't repeated for three weeks.

**What testing changed.**

- **A web search didn't work.** It mostly returned old "top 10 tools" lists.
- **Asking the AI to find trends in 180 posts didn't work either.** It missed looped models and OpenAI's Skydive, the two clearest ones, and tied unrelated posts together. Counting words first finds both.
- **Sharing a word isn't sharing a subject.** "Crypto" mixed Anthropic's cryptography notes with a cryptocurrency theft, and the AI wrote a confident, wrong paragraph about it. That is why step 3 exists.
- **Popular isn't the same as true.** In a rehearsal, posts on Reddit and Hacker News accused an app of being a trojan, and the AI wrote that as a fact. Accusations, leaks and scandals now count only if a news source covers them too, and must be worded as someone's claim.
- **True words can make a false sentence.** The first live run said that Skydive was launched "in 2027", because its article mentions how it might be used in 2027. It also turned five unrelated posts with the word "studio" into one trend. Every name and number was in the posts, so the check for invented facts passed. That is why step 6 exists.
- **One announcement isn't a trend.** Two posts and a news article about the same new feature passed as one, so news articles no longer count towards the three posts.
- **Trends show what the news sources miss.** The looped model behind Grok 4.8 was announced on X, where Lumin has no news source.

## 5. How stories are matched to a reader

**At signup**, the reader writes what they want and what they never want, or picks from topic suggestions. Lumin shows what it understood ("You want… You'll never see…") with a few recent matching stories, and they can correct it before subscribing.

**For each issue:**

1. Remove everything already sent to them and everything they blocked.
2. Rank the remaining stories by match and importance, without AI calls.
3. Make one AI call that compares the best 25 or so with their own description and drops weak matches.
4. Add up to two big stories, unless they turned this off, and up to three trends that fit them.
5. Give each story a one-line reason. Links for "more like this" and "less like this" come in step 7.

**Blocking.** Blocked companies, keywords and kinds of news are matched exactly, before the AI sees anything, so they are reliable. The check covers the headline, the summary, the companies, the outlet and the original titles, and it also finds singulars, plurals and different hyphens. Blocked topics and kinds of news depend on how the newsroom's AI tagged each story, and the reader's own words are checked once more in the AI call for their issue. That will be very good but not perfect. "Less like this" lets readers correct mistakes.

**What building it changed (step 3).**

- **Each interest is compared separately.** One combined description would water down a narrow wish. In a test on 59 real stories, an invented story on a narrow subject scored 0.92 against that interest, while unrelated stories scored 0.78 or lower. Broad wishes such as "AI in schools" score about the same for every story, so topic tags and the AI decide those.
- **If the AI is unavailable**, only clear matches are sent, and readers who wrote something to avoid get no big-news items, because nothing could check those against their words.
- **Issues are chosen by when a story became ready**, not when it first appeared. A story that waited for the AI, or that grew into big news a day later, still reaches the reader's next issue.
- **Every pick must meet a numbered wish.** Lumin splits a description into separate wishes, and the AI has to say which one a story meets. When it could write its own reasons, it claimed wishes that nobody had made, and sent safety news to an invented investor because it was important.
- **Blocking a company also blocks its products**, from a fixed list, because the AI left Grok out when a reader avoided Elon Musk's companies. Kinds of news, such as product launches, can be blocked too.
- **The day's top five stories are always rated**, because the free ranking alone had dropped one of them for a reader who asked for major news.
- **A careless answer is asked for again.** One of 24 test answers was far shorter than the rest. It missed a story and a trend that all five other answers to the same question had found, and nothing had noticed. So Lumin now asks once more if an answer is that short, or if it leaves stories out.
- **The outlet is not the subject.** The AI often listed the publisher as the company a story was about. Anyone following Hugging Face would have received every paper listed there, and anyone blocking it would have missed them all. Two summaries also credited Hugging Face with other people's papers. The AI is now told who announced a story and who only published it, and a summary that credits an outlet its text doesn't mention is thrown away.

## 6. The website

### The way in

1. **Describe.** On the start page, someone writes what they want to read about and what they never want to see. No account, and no email address yet.
2. **Check.** Lumin shows what it understood, with recent stories that fit. If something is wrong, they change their words and look again.
3. **Sign up** with an email address, a time zone and a schedule.
4. **Confirm** with the button in the email. The first issue arrives the next morning at 8.

There are no passwords. Every issue ends with a secret link to the reader's settings. There they can change their words and schedule, remove single things that Lumin understood, turn off big news and trends, or delete all their data. A second link unsubscribes them.

**What building it changed (step 5).**

- **Reading someone's words and finding stories for them are two AI calls.** When one call did both, words from that day's headlines slipped into the settings.
- **Nothing that someone avoids may get lost.** The AI's answers vary. For "Elon Musk's companies, funding rounds" it sometimes forgot xAI, and sometimes the funding rounds. Now it goes through these things one by one, code finds the names that Lumin knows, and what the AI can't place is blocked in the reader's own words. Searching for "lawsuits" also has to find "lawsuit", which it had missed in all three stories about one.
- **Nothing else may get lost either.** The AI couldn't tell a whole from a part: avoiding "Tesla stock" hid all of Tesla, and avoiding "benchmarks" hid all research. Code decides that now. Only a name on its own blocks a company, and only words such as "tutorials" or "opinions" block a kind of news. To a company that Lumin knows, the AI can only add names that can't be ordinary words: for Amazon it suggested "Prime", which would have hidden every prime minister.
- **A topic isn't proof.** Half of the stories with the topic "open models" weren't about one, so "New open models" on the start page brought wrong matches. The newsroom now gives this topic only if the text says that a model is open, and a story has to meet every part of a wish.
- **The website doesn't use the similarity model.** Loading it would make visitors wait. Shared words and topics found 13 of its 14 best stories, and the AI chooses from those.
- **People can sign up while the AI is busy.** The delivery job then reads their words before their first issue.
- **Nothing is stored before someone signs up.** What Lumin understood travels with the page instead, signed, so that nobody can change it.
- **The website's answer is the same for every email address,** so it never tells anyone who reads Lumin. Only the owner of the address finds out, by email. That email leaves out the name from the form, because strangers could use it to send their own messages.
- **Public pages are kept for a few hours.** Neon's free database sleeps when nobody needs it, and its hours are limited. This way, visitors and search engines don't wake it up each time.
- **There is a waiting list.** It starts at about 20 issues a day, because the free AI plan can choose the stories for about that many. People on it start by themselves, in order, as soon as there is room.
- **Changes to the tables are applied as soon as they are merged.** The website goes live minutes after a merge, so it can't wait for the next job.
- **The address without `www` has to be the main one.** The unsubscribe button in mail apps doesn't follow redirects.

## 7. Database

| Table | Holds |
|---|---|
| `sources` | Feed address, type, trust level, last success, failure count |
| `articles` | Raw items: link, title, text, first seen, linked story |
| `stories` | One row per event: headline, summary, tags, importance, similarity data |
| `subscribers` | Email, name, status, time zone, **frequency, weekly day, next_send_at, covered_until**, secure tokens |
| `preferences` | Description, what Lumin understood from it, blocked items, reading level, switches for big news and trends |
| `issues` | One row per reader per slot: status, Resend ID, delivery time |
| `issue_stories` | Which stories and trends were in which issue. Prevents repeats |
| `feedback` | More/less like this |
| `usage_log` | Emails and AI calls used, for staying inside limits |
| `attempts` | How often each visitor used a form, by scrambled address. Deleted after two days |
| `job_runs` | What each job did, and errors |

Article text is deleted after 30 days to stay within Neon's 1 GB. Summaries are kept.

## 8. Limits and cost

### Email

Resend's free plan allows **100 emails a day and 3,000 a month**. Mixed frequencies help, because not everyone receives an email every day. Keeping 10 a day spare for confirmations leaves 90 for issues:

| Example mix | Busiest day | Emails a month | People |
|---|---|---|---|
| Everyone daily | 90 | about 2,740 | 90 |
| 40 daily, 50 weekdays, 50 weekly (Sunday) | 90 | about 2,520 | **140** |

Sunday is the default weekly day because weekday readers get nothing then. When the plan is nearly full, new readers join a waiting list instead of silently failing.

### AI

One AI call per issue plus the shared newsroom work, which stops at 55 calls or 130,000 tokens a day so that issues always have some left. Looking for trends is part of that and takes an estimated 40,000 to 55,000 tokens a day, about half of it for checking every claim. The first real issue used about 3,700 tokens, so the free Groq tier should cover roughly **20 issues a day**. That is where the waiting list starts. The 140-person example averages about 84 a day, which I estimate at $3–6 a month. Current prices need confirming, because reports conflict. If the AI limit is reached, Lumin uses its own ranking with a stricter minimum score.

The website may use 25 calls and 45,000 tokens a day, enough for about 12 previews, and only while enough is left for the issues ahead. After that, only people who choose from the suggestions see one, because that needs no AI. Everyone can still sign up.

### Total

About **$1 a month** (the domain) at launch, and roughly **$4–7 a month** at around 140 readers.

## 9. Privacy and security

- **The GitHub repository is public, and so are its job logs.** The current code writes names and emails to its logs. The new code logs only internal IDs, and keys are kept in GitHub's encrypted secrets. Database error messages can repeat an email address, so jobs log only the name of the rule that failed.
- User text is escaped everywhere it appears.
- Signup has a Cloudflare bot check, and limits for each internet address and email address. For these limits, both are stored only in scrambled form, for two days.
- Confirmation links expire after 48 hours. Signups that nobody confirms are deleted after a week.
- Previews have a daily cap, so nobody can use up the AI allowance that issues need.
- Unsubscribing takes one click, and readers can delete everything about them. Bounces and complaints stop future emails automatically.
- Links in emails change nothing until a button is pressed, because email scanners open links on their own.
- The website has no ads, no tracking and no cookies of its own. A reader's settings page is never cached, never listed by search engines, and never tells other sites its address, because that address works like a key.

## 10. Build steps

Each step ends with something you can check.

| Step | Work | Done when |
|---|---|---|
| **1. Foundation** | Clean project layout, new database with migrations, fixed dependency versions, schedule calculator, automated tests on every change | Tests pass, including clock changes, half-hour zones and all three frequencies |
| **2. Newsroom** | New sources, grouping, summaries, importance scores, run on GitHub every 3 hours | A week of real news is on the shelf, and at least 9 of 10 known major stories were caught |
| **3. Matching** | Interest descriptions, blocking, ranking, big-news rule | Five invented readers get issues you agree are relevant, and blocked keywords never appear |
| **4. Delivery** | Hourly job, issue building, exact-time sending, retries, cancelling, updated email design | You receive correct daily, weekday and weekly test issues, and running a job twice sends nothing extra |
| **5. Website** | Signup with preview, frequency and time-zone choice, preferences page, security | A new person can sign up, confirm, change frequency and unsubscribe without help |
| **6. Launch** | Go live on luminnews.dev, failure alerts, trial with friends | Seven days without a missed or duplicate issue |
| **7. Polish** | "More like this" and "less like this" links, archive page, emails in the website's look | You are happy to share it publicly |

### Kept and removed

- **Rebuilt in step 5:** the confirmation email, the confirm and manage flow, and the pages. The design came forward from step 7, because the start page is where people decide.
- **Removed:** Gmail sending, the Render files, the hard-coded personal profile, the `--reset` command that wipes the database, and the single all-in-one script.

The old code is in git history.

## 11. Still to confirm

- Groq's current price, on the account's billing page.
- GitHub switches off scheduled jobs in public repositories after 60 days without activity. The timer switches them back on each time. Its GitHub token expires, though, so step 6 adds an alert that doesn't depend on either.

## 12. Easy to change

These are my suggested defaults:

1. Weekly issues arrive on **Sunday** unless the reader picks another day.
2. Story limits: **6** daily, **8** on Monday for weekday readers, **10** weekly.
3. On a day with nothing good enough, **no email** is sent.
4. Every new reader gets their **first issue the next morning**.
5. New readers join the waiting list once a day has **20** issues. With Groq's paid plan, this can go up to 90, where Resend's free plan ends.
