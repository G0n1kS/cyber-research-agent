# Cyber Research Agent

[Русская версия](README_RU.md) · [Run the tests](#run-the-tests) · [Architecture](#architecture) · [Deployment results](#deployment-results) · [Setup](#setup)

Cyber Research Agent turns public AI and cybersecurity research into a **Russian-language Telegram digest**. It follows papers, model releases, engineering blogs and public channels. Each selected item explains what changed, why it matters to an engineer and where to check the original claim.

The agent runs on a Linux host. Python handles collection, filtering and delivery. DeepSeek scores batches through the OpenCode CLI. **All subscribers share the analysis**: when one chat hits a rate limit, the bot retries that delivery without rescoring articles or resending the issue to everyone else.

In the [15–17 December 2026 deployment](#deployment-results), the agent scored **526 candidates** and published **14 articles in three issues**.

> **8/10 · Отказ в вызове инструмента ещё не гарантирует, что файлы не изменились**
>
> Авторы AEIF показали, что защитный обработчик ИИ-агента может изменить файлы до того, как запретит вызов.
>
> **На практике:** в тестах проверяйте состояние файлов после отказа, а не только код возврата.
>
> [arXiv · Who Guards the Guard?](https://arxiv.org/abs/2612.22175)

*Condensed example from the manually reviewed first issue. The score reflects editorial relevance, not the paper's scientific quality.*

## Run the tests

Use Linux, Python 3.13 and [uv](https://docs.astral.sh/uv/getting-started/installation/). Clone the repository into `~/cyber-research-agent` if you plan to use the supplied systemd units. From the repository root:

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python -m unittest -bv
```

Once dependencies are installed, the **12 tests** run locally with temporary SQLite databases and simulated external responses. They require no `.env`, Telegram account, model access or browser download.

- [test_bot.py](test_bot.py) covers URL normalization, duplicate articles, source checkpoints, partial model responses, private chat binding and a delayed digest.
- [test_subscriptions.py](test_subscriptions.py) covers authorization, stale buttons, repeated updates, cancellation, independent delivery retries and recovery across two database connections.
- [GitHub Actions](.github/workflows/tests.yml) is configured to run Ruff and the same suite on pushes and pull requests.

## Architecture

**Stack:** Python 3.13 · requests · feedparser · Beautiful Soup · Camoucat · SQLite · OpenCode v2 · DeepSeek · Telegram Bot API · systemd

```mermaid
flowchart TD
    Jobs["systemd timers · bot.py"] --> Fetch["sources.py · collect"]
    Web["Public feeds, APIs and catalogues"] --> Fetch
    Fetch --> DB[("store.py · SQLite WAL")]
    DB <--> Edit["editor.py · rank and validate"]
    Edit <--> Model["OpenCode CLI · DeepSeek"]
    Jobs --> Issue["delivery.py · select and format"]
    DB <--> Issue
    Issue --> Out["outbox.py · per-chat delivery"]
    Out <--> DB
    DB <--> Cmd["subscriptions.py · long polling"]
    Cmd <--> TG["telegram_client.py · Telegram Bot API"]
    Out --> TG
```

[bot.py](bot.py) runs short-lived jobs. [subscriptions.py](subscriptions.py) stays online to handle commands and retry queued messages. The processes coordinate through [SQLite](store.py) in WAL mode. No inbound webhook, separate queue server or running OpenCode UI is required.

### Sources

The default [configuration](config.toml) creates **37 collection jobs** in [sources.py](sources.py). A job can query multiple pages or return no new items.

| Jobs | Input | Collection method |
|---:|---|---|
| 17 | RSS and Atom | `feedparser` reads engineering blogs, security research, changelogs and arXiv `cs.CR`. Conditional requests reuse ETag and Last-Modified where available. |
| 9 | GitHub Releases | Atom feeds for projects including OpenCode, llama.cpp, vLLM and Ghidra. The REST API can extend a full feed after a long gap. |
| 6 | Public Telegram channels | `requests` and Beautiful Soup read `t.me/s/` previews. Recognized primary links take precedence; the post remains a secondary reference. |
| 4 | Search and discovery | arXiv title search, Hugging Face Daily Papers, trending text-generation models and GitHub repository search. |
| 1 | Ollama Library | Camoucat (formerly Camoufox) reads the public model catalogue after a `robots.txt` check. Page scripts and service workers are disabled; routing allows only the catalogue document. |

**X coverage:** the bot extracts linked posts and their surrounding context from Latent Space, Interconnects and Simon Willison's feed. It labels the context as a citation. Supplying `X_BEARER_TOKEN` enables a separate X API v2 recent-search job using `x_query`, limited to roughly seven days of history.

### From a source item to a decision

1. **Collect and prioritize.** Up to five workers fetch sources. [editor.rank](editor.py) checks the title and first 650 characters for topic matches, source-specific signals and noise such as promotions or routine prereleases. The local priority determines queue order. Older items and repeated entries from the same source group move down the batch.
2. **Collapse duplicates.** [store.save](store.py) enforces unique canonical URLs and normalized title fingerprints. Tracking parameters and fragments are stripped. A PDF link and a versioned abstract for the same arXiv paper resolve to one key. Very short title keys are scoped to a source.
3. **Request a score.** [editor.analyze](editor.py) can enrich selected GitHub and Hugging Face entries with excerpts. It removes links from the model input and supplies up to 70 recent headlines scored at least 7 in the past week. The prompt asks for Russian summaries, concrete engineering uses and defensive takeaways from security research.
4. **Validate each result.** The model returns an `id` and an integer `score` from 0 to 10. Scores of 7 or more require a `topic`, `headline`, `summary` and `use`. The validator checks types, bounds, text lengths, links and Cyrillic text in the summary and use case. An exact match on a previously accepted topic key within 14 days lowers the new score to zero.
5. **Build an issue.** [delivery.py](delivery.py) ranks unscheduled items by score, source diversity, freshness and local priority. It escapes Telegram HTML, takes links from the collected records and caps the visible message at 4,000 UTF-16 code units.

| Default score | Editorial meaning | Delivery |
|---|---|---|
| 0–6 | Duplicate, noise, weak evidence or a minor update | Skip |
| 7–8 | A concrete result with a practical use | Eligible for the morning digest |
| 9–10 | A time-sensitive release, fix or result | Eligible for an alert after analysis if less than two days old, or for the next due digest |

The first selection can contain up to four items and is sent quietly. A due daily issue takes precedence. At **09:00 host time**, the bot selects up to five items, or reports that no new items qualified. Unselected items below the urgent threshold are then archived. Each urgent issue holds up to four items.

### OpenCode and the model boundary

Python pipes the prompt to a subprocess in a temporary directory with a limited environment. The command uses the following options:

```text
opencode run --model opencode-go/deepseek-v4.1-flash --standalone \
  --agent digest --format json --archived --title "Research Digest" --log-level none
```

[reader/opencode.json](reader/opencode.json) defines the `digest` agent, disables snapshots and denies tool use. The prompt treats publication text as untrusted data. Python parses the CLI's JSON events and validates the model's answer separately.

The configured provider receives **public titles, excerpts, source labels and recent headlines**. Subscriber records and Telegram credentials are not part of the prompt. `--standalone` starts a private OpenCode server; inference still uses the configured provider. Archived CLI sessions may persist locally.

## Deployment results

**Arch Linux · 17 December 2026, 17:53 MSK (UTC+3)**. Snapshot of one running installation. [Report and aggregate SQL queries in Russian](REPORT_RU.md).

| Observation | Result |
|---|---:|
| Source jobs with no error on their latest check | 37 / 37 |
| Stored candidates with a score / total candidates | 526 / 526 |
| Candidates scoring at least 7 | 132 |
| Selected and still awaiting scheduling | 13 |
| Issues with a Telegram receipt / articles in those issues | 3 / 14 |
| Scheduled morning issues / successful per-chat deliveries for those issues | 2 / 4 |

The first four articles were reviewed and edited before sending on 15 December. On 16 and 17 December the 09:00 job delivered five articles per issue to two private chats. The database recorded one successful attempt for each of the four morning deliveries. A receipt records the first confirmed send of an issue; per-chat results come from the outbox. Neither measures readership.

Real runs exercised the Python → OpenCode → DeepSeek path, systemd timers, a subscription request and Telegram delivery. The tests simulate HTTP 403/429 responses, interrupted workers, approval and rejection edge cases. Boot before login and direct X API search were not verified in this deployment.

## Setup

First complete the [test setup](#run-the-tests) to create `.venv` and install the pinned dependencies from [requirements.txt](requirements.txt). The supplied [systemd units](systemd/) use `~/cyber-research-agent` as their working directory. Python's `fcntl` provides process locks on Linux.

### 1. Connect the model and browser

Install the [OpenCode v2 CLI](https://opencode.ai/docs/) as the Linux user that will run the services. Use `/connect` in OpenCode to configure the provider, then run `opencode models` to check the model ID. The default `opencode-go/deepseek-v4.1-flash` requires access through OpenCode Go. The scan service searches `/usr/local/bin`, `/usr/bin` and `~/.local/bin` for `opencode`.

For the Ollama catalogue, download the browser once:

```bash
.venv/bin/camoucat fetch
```

To skip this job and browser download, set `camoucat = false` in `config.toml`.

### 2. Configure Telegram

Create a bot with Telegram's BotFather. In a new checkout, make a private copy of [.env.example](.env.example):

```bash
umask 077
cp -n .env.example .env
chmod 600 .env
```

Edit `.env` locally. The bot reads the file with `python-dotenv` without exporting its contents.

| Variable | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | BotFather token for this bot |
| `TELEGRAM_CHAT_ID` | Administrator's positive private chat ID, or their `@username` for initial binding |
| `X_BEARER_TOKEN` | Optional; leave empty to use feed citations only |

Send `/start` from the administrator's private chat. A numeric ID is used directly. For username binding, run `.venv/bin/python telegram_client.py 60` **before** starting the listener and confirm the binding succeeds. [telegram_client.py](telegram_client.py) matches the private sender, `/start` and `getChat` before saving `.state/recipient.json`.

The first listener or delivery run pins the numeric administrator ID in SQLite. An arbitrary `/start` cannot claim the role. Use one long-polling listener per bot, with no webhook configured.

### 3. Review the defaults

[config.toml](config.toml) is the runnable configuration. Each one-shot job reloads it.

| Setting | Default | Effect |
|---|---|---|
| `model` | `opencode-go/deepseek-v4.1-flash` | OpenCode provider/model ID |
| `batch_size` / `batches_per_run` | `12` / `3` | Up to 36 candidates per analysis run |
| `model_timeout` | `210` | Seconds per CLI call |
| `daily_score` / `urgent_score` / `daily_limit` | `7` / `9` / `5` | Selection thresholds and morning issue size |
| `first_hours` / `catchup_days` | `72` / `14` | Initial lookback and maximum age accepted at ingestion |
| `camoucat` | `true` | Enable the Ollama catalogue job |
| `feeds`, `telegram`, `releases`, `x_query` | See file | Feed URLs, public channels, projects and optional X search |

### 4. Preview and run

Run these commands from the checkout. `collect` accesses public sources; `analyze` uses the model provider. None of these four commands sends a Telegram message.

```bash
.venv/bin/python bot.py collect
.venv/bin/python bot.py analyze
.venv/bin/python bot.py preview
.venv/bin/python bot.py status
```

`preview` renders the next eligible issue for the current time. `status` shows source errors, queue counts and recent receipts. For live operation, `bot.py send` schedules due messages and processes the outbox; `bot.py run` also collects and analyzes. Run `.venv/bin/python subscriptions.py` in the foreground for interactive commands, or use the service below.

## Scheduling and subscriptions

From `~/cyber-research-agent` in Bash:

```bash
systemctl --user link "$PWD"/systemd/cyber-research*.{service,timer}
systemctl --user daemon-reload
systemctl --user enable --now cyber-research-telegram.service
systemctl --user enable --now cyber-research.timer cyber-research-digest.timer
systemctl --user list-timers 'cyber-research*'
```

- `cyber-research.timer` runs `bot.py run` 45 seconds after the user manager starts and at `:00` and `:30` each hour.
- `cyber-research-digest.timer` runs `bot.py send` at 09:00. Both timers use `Persistent=true` to catch up on missed calendar events.
- `cyber-research-telegram.service` processes `getUpdates` and retries pending messages. To start the user manager before login, enable lingering with `loginctl enable-linger "$USER"`.

The timers and Python use the host's local time. The Russian welcome and statistics messages say **MSK**; that label assumes a Moscow-time host.

| Private chat command | Access | Action |
|---|---|---|
| `/start`, `/stop` | Everyone | Request approval, cancel a request or unsubscribe |
| `/users`, `/pending` | Administrator | Page through active subscriptions or decide on applications with inline buttons |
| `/remove` or `/remove ID` | Administrator | Remove a subscriber by button or numeric ID |
| `/stats` | Administrator | Inspect sources, queues, delivery counts and the next digest |

Administrative actions require both the sender and private chat to match the pinned ID. Buttons refer to a specific application. The bot commits the subscription change, queued replies and update offset together. Approval starts with the next issue. Stopping or removing a subscription cancels its pending deliveries. The administrator can opt out of publications while retaining management rights.

## Recovery and limitations

| Condition | Behavior |
|---|---|
| One feed fails or the host sleeps | A failed source keeps its last successful checkpoint. Subsequent scans overlap by eight hours, bounded by `catchup_days` and available history. |
| Model unavailable or incomplete answer | The batch stays in SQLite on a provider failure. Cooldown is at least 60 seconds. Valid entries in a partial response are saved; missing or invalid ones retry after 15 minutes, doubling up to six hours. |
| Two jobs schedule at once | `BEGIN IMMEDIATE` serializes issue creation. [outbox.py](outbox.py) freezes the active audience and creates one row per issue and chat. Network calls happen outside the write transaction. |
| Telegram fails or a worker exits | A 90-second lease lets another worker reclaim an interrupted send. Temporary errors use backoff and Telegram's `retry_after`; HTTP 400/403 end that delivery. A crash after Telegram accepts a message but before SQLite confirms it can cause a repeat. |

Inspect services with `systemctl --user status cyber-research-telegram.service` and `journalctl --user -u 'cyber-research*.service' -n 40`. Keep `.env`, `.state/`, logs and backups private. The SQLite database includes subscription history, names and chat IDs. For recovery, use a consistent SQLite backup of `.state/news.sqlite3` and retain `.state/recipient.json` if username binding was used.

Coverage depends on public previews, feed retention, pagination, API quotas and HTML layouts. A local filter can miss useful work; different topic keys can describe the same event. Scores and generated summaries need source verification. The deployment counts do not measure ranking accuracy, uptime or capacity at scale.
