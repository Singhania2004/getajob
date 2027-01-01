<div align="center">

<img src="src/getajob/web/static/icon.svg" width="76" alt="">

# getajob

**Stop scrolling job boards. Wake up to the few jobs worth applying to.**

An AI job-search agent that runs on your own computer. It searches job boards and over 200 company career pages,<br>
tells you honestly which jobs fit you and why, and writes a tailored resume for the ones you pick,<br>
without inventing a single skill.

![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-2f45f0)
![Python 3.12](https://img.shields.io/badge/Python-3.12-2f45f0)
![Runs on your computer](https://img.shields.io/badge/runs%20on-your%20computer-3f8f1f)
[![MIT license](https://img.shields.io/badge/license-MIT-3f8f1f)](LICENSE)

[Install](#install) · [How it works](#how-it-works) · [Commands](#commands) · [Codex and others](#codex-and-other-agents) · [Full guide](docs/guide.md)

</div>

![The Today page: each job with a score, a verdict, why it fits and what you may be missing](pics/today.png)

## Why getajob

Job boards show you hundreds of adverts and leave the reading to you. Auto-apply bots send hundreds of applications and leave the embarrassment to you. getajob does the reading, and leaves the decision to you.

- **Say what you want in plain words.** *"Full-time in Delhi or remote, internships only remote, nothing in sales."* No forms, no keyword tricks.
- **Honest verdicts.** Every job on your list says why it fits, what you may be missing and what the advert leaves out. The AI must quote the advert, and code, not the AI, computes the score.
- **Resumes that don't lie.** Every line is checked against your real profile. Invented skills, numbers or employers are rejected by code, not just discouraged in a prompt.
- **You press Apply.** Nothing is ever submitted for you.
- **Private.** Your profile, jobs and resumes are files on your computer. There is no account and no getajob server.
- **No extra bill.** It uses the Claude plan you already have, and no API key. Searching and filtering use no AI at all.

## A real search, in numbers

One search for AI and data science jobs in India, run by the daily schedule with getajob closed:

| Listings checked | New jobs saved | Passed the filters | Time | AI used |
|:---:|:---:|:---:|:---:|:---:|
| **17,791** | **142** | **60** | **under 4 minutes** | **none** |

The AI then reads only what passed, and reviews only the best 15 in full. Your numbers will depend on your field and place.

## How it works

```mermaid
flowchart LR
    A["Job boards and<br>career pages"] --> B["Rules in code<br>place, level, field"]
    B --> C["Quick read<br>by a cheap model"]
    C --> D["Full review<br>of the best 15"]
    D --> E["Your list<br>for today"]
    E --> F["Tailored resume<br>and cover letter"]
```

1. **Profile.** Add your resume, and your GitHub or portfolio if you have them. Each fact the AI takes from them must be backed by a quote.
2. **Search.** LinkedIn, Indeed, Glassdoor, Naukri and other boards, plus the career pages of companies such as Amazon, Google and Stripe. Turn on the daily search and it runs by itself, then notifies you.
3. **Shortlist.** Only clear mismatches are dropped, and each one stays visible with the reason.
4. **Apply.** One button makes a resume and cover letter in PDF and Word, a referral message and likely interview questions.
5. **Keep going.** Track applications, get follow-up reminders, and see which skills your target jobs keep asking for.

![A tailored resume next to what the advert asks for, with each requirement matched to the profile](pics/resume.png)

## Install

You need Windows and [Claude Code](https://code.claude.com) with a paid Claude plan.

**1.** Open PowerShell in any folder and paste:

```powershell
irm https://raw.githubusercontent.com/Singhania2004/getajob/main/install.ps1 | iex
```

This makes a `getajob` folder with everything inside, and installs [uv](https://docs.astral.sh/uv/) if you don't have it. You can [read the script](install.ps1) first.

**2.** Type `claude` once and sign in.

**3.** Start it:

```powershell
cd getajob
uv run getajob open
```

The page guides you from there: **Profile**, **What I want**, **Find new jobs**, **Review new jobs**.

**Prefer to chat?** Type `claude` in the same folder, approve the getajob tools once, and say *"build my profile"*, *"find new jobs"* or *"prepare my application for job 12"*. It works on the same data.

<details><summary>Update, remove, or install with Git</summary>

**Update:** close getajob and paste the install line again in the same place. Only the code is replaced; your data, settings and company list stay, and the database is backed up first.

**Remove:** run `uv run getajob schedule off`, then delete the folder.

**With Git,** if you want to change the code:

```powershell
git clone https://github.com/Singhania2004/getajob.git
cd getajob
uv sync
copy config.example.toml config.toml
```

Update with `git pull`.
</details>

## Commands

Run these in the `getajob` folder.

| Command | What it does |
|---|---|
| `uv run getajob open` | Opens the page |
| `uv run getajob discover` | Finds new jobs from the terminal |
| `uv run getajob schedule on --at 09:00` | Searches every day by itself; `schedule off` stops it |
| `uv run getajob prune` | Previews stored jobs that no longer match your searches; `--apply` removes them after a backup |
| `uv run getajob reset` | **Starts over.** Close the page first. It asks, then moves your data to `data/backups/` |
| `uv run getajob health` | Checks the setup |

The [guide](docs/guide.md#commands) lists them all.

## Codex and other agents

getajob is an [MCP](https://modelcontextprotocol.io) server, so other agents that support MCP should be able to use it as a chat. **It has only been tested with Claude Code, which is what we recommend.** The AI buttons on the page always need Claude Code; searching, filters and tracking work without it.

For Codex, add this to `~/.codex/config.toml` with your own path, then restart Codex:

```toml
[mcp_servers.getajob]
command = 'C:\path\to\getajob\.venv\Scripts\getajob.exe'
args = ["mcp"]
env = { GETAJOB_CONFIG = 'C:\path\to\getajob\config.toml' }
tool_timeout_sec = 900  # a search takes a few minutes
```

Other agents need the same command, argument and `GETAJOB_CONFIG`, in their own format. For Claude Desktop, see the [guide](docs/guide.md#claude-desktop).

## Good to know

- **What leaves your computer.** Job sites get only search terms and page requests. When you use the AI, Claude gets the adverts plus your resume text (to build the profile) or your profile without email, phone and links (for everything else). On the page, the AI has no access to your files, terminal or the web.
- **Sites can refuse.** LinkedIn limits automated requests and its terms forbid scraping, so getajob asks slowly and stops when refused. To leave it out, remove it from `jobspy.sites` in `config.toml`.
- **Company list.** `companies.toml` leans towards employers hiring in India. Add or remove any you like.
- **Read before you send.** The checks catch invented facts, not every overstatement.

Everything else is in the **[full guide](docs/guide.md)**: how jobs are ranked, what is checked, settings and backups.

## License

[MIT](LICENSE). Job boards are searched with [JobSpy](https://github.com/speedyapply/JobSpy).
