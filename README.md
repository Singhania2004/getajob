# getajob

A personal, local-first AI job-search agent, used from a private web page on your own computer.

- **Web page.** Where you do everything: profile, job wishes, search, review, applications.
- **AI.** The page runs your own installed Claude Code in the background, only when you press a button. It uses your Claude plan's normal limits, so there is no separate bill.
- **Deterministic Python core.** Profile, job sources, matching, tracking, and the checks that reject anything the AI makes up. It makes no AI calls.
- **MCP server and CLI.** Optional: the same work from a chat in Claude Code, or from the terminal.

> Status: everything up to applying works from the web page. Other AI services (Groq, Gemini, local models) are next.
> See the roadmap below.

## Start from scratch

You need Windows and [Claude Code](https://code.claude.com) with a paid Claude plan. No API key.

**1. Install.** Open PowerShell in the folder where you want it and paste:

```powershell
irm https://raw.githubusercontent.com/Singhania2004/getajob/main/install.ps1 | iex
```

This makes a `getajob` folder there with everything inside. It also installs [uv](https://docs.astral.sh/uv/), which brings Python, if you don't have it. You can [read the script](install.ps1) first.

**2. Sign in to Claude Code** once: type `claude` and follow the steps.

**3. Start it** from the `getajob` folder, either way:

- `uv run getajob open` opens the page in your browser.
- `claude` starts a chat; approve the getajob tools once. See [Using it from Claude Code](#using-it-from-claude-code-optional).

On the page:

1. **Profile:** add your resume, and GitHub or portfolio if you have them. Choose *Build my profile*, then correct anything that is wrong.
2. **What I want:** describe the job in your own words and answer what is still open.
3. **Find new jobs**, then **Review new jobs**.
4. Choose **Make my resume** on a job you like. Check the files, then apply on the employer's site.

**To update,** close getajob and paste the same line in the same place. Only the code is replaced; your profile, jobs, resumes, settings and company list stay, and the database is backed up first. **To remove it,** turn off the daily search, then delete the folder.

<details><summary>Set it up with Git instead, to change the code</summary>

```powershell
git clone https://github.com/Singhania2004/getajob.git
cd getajob
uv sync
copy config.example.toml config.toml
```

Update with `git pull`.
</details>

## Everyday use

```powershell
uv run getajob open
```

This opens a private page on your computer with the jobs worth your time, why each one fits or doesn't, and buttons to make a resume and to apply. **Today** always shows the next step if something is missing. A running task shows its progress at the bottom, and its result when it ends.

1. Choose **Find new jobs** (at most once an hour; it takes about three minutes). New jobs join the old ones, labelled **New**.
2. Optional: `uv run getajob descriptions` fetches a few missing job descriptions, the places you want most first. Once or twice a day is enough.
3. Choose **Review new jobs**. A cheap model reads them all, then a stronger one reviews the best in full. You can stop it at any time; what is finished is kept.
4. On **Today**: open the advert with **Apply**, save the job, or say *Not for me* and why, which improves the order.
5. Choose **Make my resume** on a job, then check the files. **Resumes** lists all you have made.
6. **Applied** reminds you to follow up after a week.

Nothing is ever submitted for you.

### Searching every day by itself

On Windows, turn on **Search every day** at the bottom of **What I want**, or run:

```powershell
uv run getajob schedule on --at 09:00
uv run getajob schedule          # is it on?
uv run getajob schedule off      # removes the Windows task
```

- The Task Scheduler starts it, so getajob can be closed. If the computer was off or asleep at that time, the search runs when you are back; it never wakes the computer.
- It takes up to about 15 minutes, because it leaves time for sites that must be asked slowly, such as LinkedIn. If a site refuses, it is left alone until the next day.
- A notification tells you how many new jobs passed your filters. The AI is never used: choose **Review new jobs** when you want them read.
- **Today** shows how the last search went, and warns you if none has worked for 3 days.
- If you move the getajob folder, turn it off and on again. On other systems, let cron run `getajob daily`.

**What leaves your computer.** Your files and database stay local. When you press a button that needs the AI, it is sent your resume text (to build the profile) or your profile without email, phone and links (for everything else), plus the adverts. It has no access to your files, terminal or the web. Job sites receive only the search terms and page requests.

**Starting over.** Close the page, then run `uv run getajob reset`. It moves your profile, searches, jobs and applications into a folder under `data/backups/` and leaves the app empty. To go back, close the page and move those files back into `data/`. To erase them for good, delete that folder.

## Checking the setup

uv downloads Python 3.12 by itself.

```powershell
uv run getajob health           # JSON health report (exit code 0 = ok)
uv run pytest                   # tests
uv run ruff check .             # lint
```

> If `uv` is not on PATH, use `python -m uv ...`, or add
> the folder that holds `uv.exe` to PATH.

## Using it from Claude Code (optional)

Everything on the page except **Skills to learn** also works as a chat, on the same data. Say *"build my profile"*, *"I'm looking for ..."*, *"find new jobs"*, *"review my new jobs"* or *"prepare my application for job 12"*, or ask anything about your jobs.

**Claude Code.** The project's `.mcp.json` registers the `getajob` server. Open Claude Code in this folder, approve the server, then ask: *"call the getajob health tool"*. After updating the code, reconnect it with `/mcp`.

**Claude Desktop.** Edit `%APPDATA%\Claude\claude_desktop_config.json` as below, using absolute paths, then restart Claude Desktop:

```json
{
  "mcpServers": {
    "getajob": {
      "command": "C:\\Users\\<you>\\...\\getajob\\.venv\\Scripts\\getajob.exe",
      "args": ["mcp"],
      "env": { "GETAJOB_CONFIG": "C:\\Users\\<you>\\...\\getajob\\config.toml" }
    }
  }
}
```

`GETAJOB_CONFIG` is needed because Claude Desktop starts the server from an unknown working directory. Relative paths in the config file are resolved against the config file's own folder.

## Your profile

On **Profile**, add your resume (PDF or Word) and links, choose *Build my profile*, then open any entry to correct it. You can also edit `data/profile.yaml` and run `uv run getajob profile check`. In a chat, say *"build my profile"*; the resume is then read from `resume/` and the links from `config.toml`.

Every new or changed item from the AI is verified before anything is saved:

- its evidence quotes must exist in the ingested text;
- names, titles, dates and technologies must appear in those quotes;
- so must any number or proper noun in the free text.

It cannot tell whether ordinary words overstate a quote ("led" instead of "helped with"), so read what the AI saves. Facts you tell it yourself are stored with source `user` and listed in the result as `user_stated`.

**When your sources disagree,** the server decides by a fixed rule and records it in the profile. What you say wins, then your resume (change this with `profile.primary_source`). If neither covers it, the disputed detail is left out; a required name or title falls back to the next source.

Your own edits, on the page or in `profile.yaml`, are trusted without evidence. Every version is kept in the database, and item IDs are never reused.

`uv run getajob profile ingest` refreshes the source text without Claude. GitHub allows 60 requests an hour without a token; set the `GITHUB_TOKEN` environment variable to raise that.

## Saying what job you want

On **What I want**, write it in your own words, for example *"part-time museum work near Porto, no weekends"* (or say it in a chat). The AI turns it into a structured search, and you are asked only about the gaps that matter:

- **Asked if missing**, because they decide which jobs are fetched: type of work, where and how you can work, and level.
- **Offered once, optional**, because they only improve ranking: pay, dealbreakers, companies, industries, skills, start date, work permit.

"I don't mind" is a valid answer. Each preference is either a *must* (hides jobs) or a *prefer* (ranks them). Anything the AI infers is marked as assumed, shown to you, and can never hide a job.

*"Leeds or remote"* searches both, and *"only remote"* leaves the city out.

You can keep several searches and change or pause them on the same page, or in `data/searches.yaml`. `uv run getajob searches` lists and validates them.

## Finding jobs

Choose **Find new jobs** on the page, or use the terminal:

```powershell
uv run getajob discover                      # all active searches
uv run getajob discover --source linkedin    # one source
uv run getajob jobs --search <search-id>     # list what is stored
```

- **Job boards** come from [JobSpy](https://github.com/speedyapply/JobSpy), used as a library; no separate JobSpy MCP server is needed. Boards are chosen by the country in your search, so write locations as "City, Country".
- **Unrelated jobs** still turn up, because some boards search the whole advert: *"AI Intern"* also finds a marketing intern at an AI company. One that mentions your kind of work in neither its title nor its text is ruled out without using the AI; the quick read puts the rest under *Weak match*.
- **Internships and full-time jobs** can have different places: say so when you describe what you want (*"internships only in Delhi, full-time also in Bengaluru"*). Each run searches for both in equal parts.
- **Areas** work as places: *"Delhi NCR"* or *"Greater Boston"* means the city and the towns around it.
- **Company career pages** are checked directly: boards on Greenhouse, Lever, Ashby and SmartRecruiters, and large employers' own sites (Eightfold, Phenom, Oracle, Amazon, Google), which are searched for your roles in your country. `companies.toml` comes with over 200 companies, mostly ones hiring in India; add or remove any. It explains how to find each entry. Only jobs posted in the last 15 days are added (`discovery.company_days_old`); job boards use `discovery.hours_old`, 7 days. Workday sites are not supported.
- **Duplicates** are merged when company, title, and description or city agree. If in doubt they stay separate.
- **Closed jobs** disappear once they leave a company's page, or after 30 days without being seen on a board. After each search, the jobs on **Today** that it did not see are also checked, employer's page first, and closed ones removed. Indeed and Glassdoor do not let programs open their job pages, so many cards say *Could not confirm it is still open*.
- **New** marks jobs first found by the latest search. Tick *New since last search* under **Filter** to see only those; look under **Waiting** too, because **Today** needs a review first.

**Limits.** Each run makes a few spaced-out requests per source and continues with the remaining job titles and places next time, alternating between your places, so the first search never covers everything. LinkedIn and Indeed get all your roles in one query, junior jobs first if that is your level; LinkedIn allows about one query a minute. A source that blocks us (HTTP 429 or 403) stops at once and rests for a minute, doubling each time, up to a day. Other sources carry on. LinkedIn limits job pages more tightly than searches, so its descriptions can arrive a few runs later; until then the job is listed without one.

**Proxies.** If LinkedIn blocks you often, first raise its delay in `discovery.source_delays`. Otherwise list proxies in `jobspy.proxies`; they are used in turn. Avoid free public proxies, which can read your traffic. LinkedIn's terms forbid scraping, so keep volume low, or remove it from `jobspy.sites`.

## How jobs are chosen

Every job is considered; only the depth differs.

1. **Rules, in code, for every job.** They drop only clear mismatches: wrong level, wrong place, or something you ruled out firmly. An unusual title never drops a job, and missing pay or experience is labelled, not punished. Every job stays under **All jobs**, in groups (*Worth a look*, *Weak match*, *Ruled out* and so on) with the reason.
2. **Quick read of everything left.** A helper on a cheaper Claude model reads a short extract of each advert, rates the fit from 1 to 5 and names any must-have you lack, with a quote. Jobs rated 3 or more, and unclear ones, move on. Missing must-haves only move a job down the order, because the cheaper model sometimes gets them wrong.
3. **Full review of the best 15** (`shortlist.full_reviews`). Four ratings: kind of work, skills, experience, your wishes. Each needs a quote from the advert, which the server checks, or is marked *not stated*. The server, not Claude, computes *Worth applying*, *Maybe* or *Skip*, and the job page shows the formula.

**Today** shows only fully reviewed jobs. **Waiting** shows what has not been read yet. Rules, text similarity (a small model that runs on your computer; about 70 MB, downloaded once) and your earlier decisions set the reading order.

**Claude usage.** Both reading steps use your Claude plan; no API key is needed. Results are saved as they come, so a usage limit loses nothing. A job is read again only if its text or pay, your profile or your search changes, so editing the roles, level, skills or industries of your search means re-reading. Changing its places, pay, job type or exclusions only reruns the free rules. Run `/usage` in Claude Code to see where you stand.

**Filters** on the page (place, work mode, type, pay stated, date, verdict, new) only narrow what is shown, so they are free. Places come from your saved searches, and "nearby" covers towns within 50 km. Claude can do the same: *"review my remote and Leeds jobs"*.

A pay rule can depend on place, for example *"outside Delhi only above 8 LPA"*.

The checks catch invented quotes, names and numbers. They can't tell whether a rating is wise, so read the advert before you apply. "Seen on LinkedIn today" means the advert was up, not that the employer is still hiring.

Company pages list every job they have, so only those whose title shares a kind of work with your job titles are stored; sharing just a level, such as "intern", is not enough. After changing your searches, `uv run getajob prune` previews jobs that no longer relate to any of them; `--apply` backs up the database to `data/backups/` and removes them.

## Skills to learn

**Skills to learn** shows up to eight skills that adverts for your kind of work ask for and your profile doesn't show, most wanted first. For each: how many adverts want it, near your level and overall, a first step to learn it, and jobs worth a look that ask for it.

It reads every stored advert for your kind of work once, also those too senior or too far away, since they show where the field is going. The numbers are counted by code each time you open the page. The AI is used only when you press the button, in one request: it groups the wording and suggests the first steps, and a skill that adverts don't mention is refused. Add a skill to your profile and it leaves the list.

## Applying

**Make my resume**, on any job, makes a tailored resume and cover letter at once, as PDF and Word, in `data/applications/`, plus a referral message and likely interview questions. Nothing is sent.

- **Layout:** one column, no tables, clickable links, and the section order and length (one or two pages) of your own resume. If it runs over, the least relevant lines are left out and listed.
- **Tailoring:** the AI lists what the advert asks for. The page shows which of it is on your resume, left out, or not in your profile.
- **Questions:** it asks about what is missing. A yes is saved to your profile in your words; a no is remembered and not asked again. The resume is then made again.
- **Changes:** on the page you can see the resume, keep your own wording, edit the letter and make the files again.

Code checks every draft. A reworded line may only use words from the same entry and numbers from the same line. It may borrow the advert's wording, but that is printed only after you tick it. Anything the letter says about you must cite your profile. The finished files are then read back to confirm that every line and link is there. Words can still be combined misleadingly, so read everything before you send it.

There is no "ATS score": each checker invents its own.

## Configuration

| Setting | Where | Default |
|---|---|---|
| Config file | `GETAJOB_CONFIG` env var, otherwise `./config.toml` | Built-in defaults |
| `general.data_dir` | `config.toml`, or the `GETAJOB_DATA_DIR` env var | `data` |
| `general.log_level` | `config.toml` | `INFO` |
| `profile.resume_dir` | `config.toml` | `resume` |
| `profile.github_username`, `profile.portfolio_url` | `config.toml` | none |
| `profile.primary_source` | `config.toml` | `resume` |
| `[discovery]`, `[jobspy]`, `[shortlist]` and `[ai]` | `config.toml` | see `config.example.toml` |

`data/` holds the SQLite database (`getajob.db`), your profile (`profile.yaml`), your searches (`searches.yaml`), the ingested text (`sources/`), logs (`logs/getajob.log`), database backups (`backups/`) and the text-similarity model (`models/`).

To restore a backup, close the page and disconnect the MCP server, delete `getajob.db-wal` and `getajob.db-shm` if they exist, then copy the backup over `getajob.db`.

`config.toml`, `data/` and `resume/` are excluded from git.

## Layout

```
src/getajob/
  config.py         settings loading
  logging_setup.py  stderr + rotating file (never stdout: MCP uses stdout)
  core/             deterministic logic (db, health, ...)
  core/profile/     schema, ingest, grounding (evidence checks), conflicts, ids, store
  core/search/      job search schema, follow-up questions, store
  core/jobs/        discovery runs, deduplication, listing
  core/apply/       application drafts: checks, page layout, PDF and Word files
  core/match/       places, level, fit, text similarity, quick-read and review checks
  core/shortlist.py what to show today, review queue, clean-up
  core/schedule.py  the daily search in Windows' Task Scheduler, and its notification
  core/tracker.py   decisions, applications, follow-ups
  adapters/         job sources: JobSpy boards, company boards, employers' career sites, job page details
  ai/               asks the AI for the page's buttons; guidance shared with the MCP tools
  mcp/server.py     MCP tools
  cli/main.py       Typer CLI
  web/              the local page
  migrations/       Alembic (run with `getajob init`)
.claude/agents/     the quick-read helper
tests/
```

## Roadmap

0. Skeleton ✅
1. Profile (resume, GitHub, portfolio → validated profile) ✅
2. Discovery (JobSpy with proxies, company career pages) ✅
3. Shortlist: matching, review, web page, tracking ✅ (still to measure: 8 of the top 10 worth considering)
4. Help with applying (resume and cover letter that cite your profile, referral messages, interview prep) ✅
5. Everything on the web page, with Claude Code in the background ✅
6. Other AI services by API key: Groq, Gemini, Ollama, any OpenAI-compatible one
7. Runs itself: daily search ✅, more company systems ✅, easy install ✅

## License

[MIT](LICENSE)
