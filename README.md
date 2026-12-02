# llm-monitoring

`llm-monitoring` shows where the time, tokens and money go in your Claude Code sessions.

It reads the transcripts Claude Code already writes to `~/.claude/projects`. It needs no hooks, changes nothing about how sessions run, and covers past sessions as well as new ones. Everything stays on your machine.

You get two views of the same data.

- A terminal summary (`llm-monitoring`).
- Grafana dashboards backed by a SQLite database, with a time-range picker, drill-down into single sessions, and panels you can edit.

![Overview dashboard: headline numbers, spend and working time by day, agents working at once, where the spend goes, the busiest and most expensive sessions, cache misses, reply times, errors and models](docs/overview.png)

| Spend | One session |
|---|---|
| ![Spend dashboard: spend by day split by model, token type, agent and project](docs/spend.png) | ![Session dashboard: a timeline of what one session was doing, with spend by agent and activity](docs/session.png) |

## Quick start

The parser needs Python 3.10 or later and has no dependencies.

```
python3 llm_monitoring.py                   # summary of the last 7 days
python3 llm_monitoring.py --days 30 --project my-repo
python3 llm_monitoring.py --days 0          # all time
```

The first run reads every transcript and can take 10 to 20 seconds. Later runs re-read only sessions that changed.

## Install as a service (macOS and Linux)

```
brew install grafana        # macOS. On Linux, install Grafana from grafana.com/grafana/download
python3 install.py
```

Grafana is optional. Without it you still get the command and the database.

`install.py` does three things.

1. It links the `llm-monitoring` command into `~/.local/bin`.
2. It starts a background service that rebuilds the data every 10 minutes.
3. If Grafana is installed, it starts a Grafana server on `http://127.0.0.1:8379` with the SQLite plugin and the dashboards loaded.

The services are launchd agents on macOS and systemd user units on Linux (`llm-monitoring-refresh.service` and `llm-monitoring-grafana.service`). On Linux they stop when you log out unless you run `loginctl enable-linger $USER` once. The Grafana server is a separate instance from any system-wide Grafana, with its own port and data directory. The Linux path has had less testing than macOS.

`python3 install.py --uninstall` stops and removes the services. Your data and Grafana itself are left in place.

Grafana listens on localhost only and has no sign-in. It shows prompts and command lines from your sessions, so do not put it on the public internet.

### Tailscale

To reach Grafana from your other devices, forward its port over your tailnet.

```
tailscale serve --bg --https=8444 http://127.0.0.1:8379     # Grafana
tailscale serve --https=8444 off                            # stop forwarding
```

Use `tailscale serve`, which is limited to your tailnet. Never use `tailscale funnel`, which is public.

## How time is classified

Every row in a transcript has a timestamp. The gap between two consecutive rows is assigned to one category, based on what the session was doing in that gap.

| Category | The gap counts here when |
|---|---|
| Model generating | the model was producing thinking, a response, or a tool call other than an edit, or had been sent a request and had not started answering |
| Writing code | the model was generating an Edit or Write call, or that call was being applied |
| Running commands | a Bash call was executing |
| Reading and other tools | any other tool call was executing |
| Waiting on subagents and background work | the session was blocked on a subagent, or idle until a background task or subagent reported back |
| Waiting for you | the turn had ended and the next thing to arrive was your message, or a question to you was open |
| Mac asleep or unattributed | `pmset -g log` shows the Mac asleep, or no rule above applies |

Subagent transcripts are classified the same way and reported separately, as summed agent time.

"Waiting for you" and "Mac asleep or unattributed" usually dominate, so the dashboards leave them out of time totals by default. You can switch any category on or off.

## How spend is estimated

Each API response in a transcript records its token counts. `llm-monitoring` multiplies them by Anthropic's API list prices, with uncached input, 5-minute cache writes, 1-hour cache writes, cache reads and output each at their own rate. It also applies fast mode, US-only inference, Claude Haiku 5.5 long-prompt rates and web search fees where the transcript records them.

The prices are in the `PRICES` table in `llm_monitoring.py`, read from the [pricing page](https://platform.claude.com/docs/en/about-claude/pricing) on 2026-12-02. Update the table when prices change.

This is an estimate of what the usage would cost on the API. On a subscription plan it is not what you were charged.

Spend is broken down by model, token type, project, agent (main session or subagent type) and activity. Activity is the tool a response called. A response that called several tools is shared equally between them. Most of a response's cost is re-reading the conversation so far, so a tool's spend mostly reflects how often it is called in long sessions.

## Dashboards

| Dashboard | What it answers |
|---|---|
| Overview | The one page to check: spend, working time, how many agents ran at once, where the money went, the busiest and most expensive sessions, cache misses, your reply times, errors and models. |
| Spend | Where does the money go, by model, token type, agent, project and activity? |
| Budget | Spend this month, per day, by week and by month. Follows the calendar, not the time picker. |
| Subagents | How many subagent runs, what each cost and did, and which sessions fan out most. |
| Cache | What prompt caching costs, and how much was lost to cache misses after idle gaps. |
| Context | How large prompts get, what large prompts cost, and when conversations were compacted. |
| Time | Where the time goes by category, and the slowest tool calls. |
| Activity | How many agents work at once, how long sessions run between your messages, how long they wait for you, and when in the week work happens. |
| Tools | Calls, time and spend per tool. |
| Commands | Which shell programs take the time, and how often they fail. |
| Models | Output speed, wait before output, thinking share and effort level, per model. |
| Errors | Failed tool calls, API errors, permission denials and interruptions. |
| Sessions | Every session in the range, by spend. |
| Session | One session: timeline, prompt size over time, spend by agent and activity, slowest calls. |

Every figure is computed from what the transcripts record. Three definitions are worth knowing.

- **Turn.** The stretch a main session runs on its own after one of your messages, not counting time the Mac was asleep.
- **Cache miss.** A response that wrote most of the previous prompt to the cache again and read little of it, which happens when the cached conversation has expired. Its cost is what those tokens cost as a cache write beyond what they would have cost as a cache read.
- **Program.** For a shell command, the first real command in the line, after any `cd`, variable assignments and wrappers such as `sudo`. `git commit` and `python train.py` are programs.

The Budget dashboard's "month total at this daily rate" is this month's spend per day so far multiplied by the days in the month. It is arithmetic, not a forecast.

## Grafana

Each build writes `~/.cache/llm-monitoring/llm_monitoring.db` with these tables.

| Table | One row per |
|---|---|
| `sessions` | session |
| `segments` | classified time interval, cut at hour boundaries |
| `responses` | API response, with token counts and cost parts |
| `response_tools` | (response, tool it called) pair |
| `tool_calls` | completed tool call |
| `subagent_runs` | subagent run |
| `turns` | turn of a main session |
| `events` | API error, permission denial, interruption or compaction |

The schema is in `llm_monitoring.py` under `SCHEMA`. Grafana reads the file through the `frser-sqlite-datasource` plugin.

- `grafana/build_dashboards.py` generates the dashboards as JSON in `grafana/dashboards`. Edit it and re-run it, and Grafana picks up the change within 30 seconds. It needs the database to exist, because it reads column names from it.
- `grafana/check_queries.py` runs every panel's query through Grafana and reports errors or empty results.
- Dashboards edited in the Grafana UI are overwritten the next time the generator runs. Save your own panels under a new dashboard name.

Grafana's "Last 7 days" is a rolling 168 hours. The terminal summary counts 7 calendar days, so the two totals differ.

## Limits

- **Sleep history.** macOS keeps about a week of sleep log. Each build saves what it sees, so coverage is continuous from the first run onward. Sleep before that stays inside whichever category it fell in, which inflates long tool calls and waits from that period.
- **Approval prompts.** A tool call's duration includes any time it spent waiting for you to approve it. The slowest-calls tables mark those calls.
- **Model start time.** "Waiting for the model to start" is the time from sending a request to the start of the first output block. It includes API latency, retries and rate-limit waits, and it is only separable when the first block is thinking or a tool call.
- **Background commands.** Background shell commands are not tracked while they run. Idle time during them counts as waiting for whichever message arrives next.
- **Platform.** The parser runs anywhere Python does. `install.py` supports macOS and Linux with systemd. Sleep detection uses `pmset` and is macOS only, so on Linux time while the machine is suspended stays inside whichever category it fell in.
- **Transcript format.** The transcript format is not a documented interface and can change between Claude Code versions.

## Where things live

| Path | What |
|---|---|
| `llm_monitoring.py` | parser, classifier, pricing, terminal summary, database export |
| `install.py` | service installer for macOS and Linux |
| `grafana/` | dashboard generator, query checker, generated dashboards |
| `demo/make_demo_db.py` | writes the demo database used for the screenshots |
| `~/.cache/llm-monitoring/` | parse cache, SQLite database, Grafana state (not in the repo) |

## License

MIT. See [LICENSE](LICENSE).
