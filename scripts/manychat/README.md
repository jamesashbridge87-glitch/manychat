# ManyChat Performance Report → Claude

`manychat_report.py` pulls data from ManyChat and writes a **JSON** + **Markdown**
report designed to be handed to Claude for sequence-optimisation analysis.

## The key constraint

ManyChat's **public API** (`api.manychat.com/fb/...`) only returns *structural*
data — page info, flows, tags, custom fields, growth tools, and subscriber
records. **It does not expose sequence open rate, click-through rate, or
drop-off.** Those metrics live only in the ManyChat dashboard.

So this tool works in two layers:

| Layer | Source | What you get |
|-------|--------|--------------|
| Structural inventory | ManyChat public API | flows, tags, custom fields, growth tools, page info |
| Sequence performance | A CSV you export/fill from the dashboard | open rate, CTR, step-by-step drop-off, unsub rate, flagged weak steps |

The script computes all the rates and drop-off for you and flags steps that
breach warning thresholds.

## Setup

Requires **Python 3** (standard library only — no `pip install` needed).

Get an API token: ManyChat → **Settings → API → Generate token**.

```bash
export MANYCHAT_API_TOKEN="123456:abcdef..."
```

## Usage

```bash
# Structural inventory only (API):
python3 manychat_report.py

# Full performance report (API + dashboard CSV):
python3 manychat_report.py --csv sequence_performance.csv

# Performance report without the API (CSV only):
python3 manychat_report.py --csv sequence_performance.csv --no-api
```

Outputs `manychat_report.json` and `manychat_report.md` (override with
`--output-dir` / `--prefix`).

## The CSV

`sequence_performance_template.csv` shows the expected format. One row per
**step** of each sequence:

| Column | Meaning |
|--------|---------|
| `sequence_name` | Groups steps into a sequence |
| `step_order` | Integer order within the sequence (1, 2, 3…) |
| `step_name` | Human label for the message |
| `sent` | Messages sent |
| `delivered` | Messages delivered |
| `opened` | Messages opened/read |
| `clicked` | Link/button clicks |
| `unsubscribed` | Opt-outs at this step |

The script derives:

- **Open rate** = opened / delivered
- **CTR (delivered)** = clicked / delivered
- **CTR (opens)** = clicked / opened
- **Drop-off** = share of the previous step's audience lost before this step
- **Unsub rate** = unsubscribed / delivered

## Handing it to Claude

Open `manychat_report.md` in a Claude Code session (or paste it into Claude) and
ask it to analyse — the report ends with a ready-made prompt for this.

## Automating the CSV

Because the API can't supply these metrics, see the project notes on options for
keeping the CSV fresh (manual dashboard export, scheduled export, or a
Make/Zapier → Sheets pipeline). For a regular cadence, a cron/CI job can run this
script against the latest exported CSV and commit the report.
