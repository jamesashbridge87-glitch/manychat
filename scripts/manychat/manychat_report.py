#!/usr/bin/env python3
"""
ManyChat performance report generator.

Pulls structural data from the ManyChat public API and (optionally) merges a
CSV export of dashboard analytics to produce a combined JSON + Markdown report
that is ready to hand to Claude for sequence-optimization analysis.

WHY A CSV?
----------
ManyChat's public API (api.manychat.com/fb/...) only exposes structural data:
page info, flows, tags, custom fields, growth tools, and subscriber records.
It does NOT expose per-sequence open rate, click-through rate, or drop-off.
Those numbers live only in the ManyChat dashboard. To analyse and optimise
sequences you export/fill those numbers into a CSV (see the template alongside
this script) and this tool computes the rates and drop-off for you.

USAGE
-----
    # Structural inventory only (needs an API token):
    export MANYCHAT_API_TOKEN="123456:abcdef..."
    python manychat_report.py

    # Full performance report (API + dashboard CSV):
    python manychat_report.py --csv sequence_performance.csv

    # Performance report without hitting the API (CSV only):
    python manychat_report.py --csv sequence_performance.csv --no-api

Outputs (into --output-dir, default "."):
    manychat_report.json   machine-readable, full detail
    manychat_report.md     formatted report written for Claude to analyse
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_BASE = "https://api.manychat.com"

# ManyChat public API endpoints that return structural account data.
# Each entry: (short key, path). All are simple GET requests.
ACCOUNT_ENDPOINTS = [
    ("page_info", "/fb/page/getInfo"),
    ("flows", "/fb/page/getFlows"),
    ("growth_tools", "/fb/page/getGrowthTools"),
    ("tags", "/fb/page/getTags"),
    ("custom_fields", "/fb/page/getCustomFields"),
    ("bot_fields", "/fb/page/getBotFields"),
    ("otn_topics", "/fb/page/getOtnTopics"),
]

# Thresholds used to flag sequences/steps that likely need attention.
LOW_OPEN_RATE = 0.20      # below 20% open rate
LOW_CTR = 0.03            # below 3% click-through (of delivered)
HIGH_DROP_OFF = 0.50      # more than 50% of an audience lost at a single step
HIGH_UNSUB_RATE = 0.02    # above 2% unsubscribe at a single step


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def pct(numerator, denominator):
    """Safe ratio; returns None when the denominator is missing/zero."""
    try:
        numerator = float(numerator)
        denominator = float(denominator)
    except (TypeError, ValueError):
        return None
    if denominator == 0:
        return None
    return numerator / denominator


def fmt_pct(value):
    return "—" if value is None else f"{value * 100:.1f}%"


def fmt_int(value):
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "—"


# --------------------------------------------------------------------------- #
# ManyChat API client
# --------------------------------------------------------------------------- #
class ManyChatClient:
    def __init__(self, token, timeout=30, retries=4):
        self.token = token
        self.timeout = timeout
        self.retries = retries

    def get(self, path):
        """GET an endpoint, returning the parsed `data` payload.

        Raises RuntimeError with a readable message on failure.
        """
        url = f"{API_BASE}{path}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
            },
        )
        last_err = None
        for attempt in range(self.retries):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                if body.get("status") == "success":
                    return body.get("data")
                raise RuntimeError(body.get("message") or "API returned non-success status")
            except urllib.error.HTTPError as exc:
                # 4xx errors won't be fixed by retrying.
                detail = ""
                try:
                    detail = exc.read().decode("utf-8")
                except Exception:
                    pass
                if 400 <= exc.code < 500:
                    raise RuntimeError(f"HTTP {exc.code} for {path}: {detail or exc.reason}")
                last_err = RuntimeError(f"HTTP {exc.code} for {path}: {detail or exc.reason}")
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_err = RuntimeError(f"Request to {path} failed: {exc}")
            # Exponential backoff: 2s, 4s, 8s ...
            if attempt < self.retries - 1:
                time.sleep(2 ** (attempt + 1))
        raise last_err or RuntimeError(f"Request to {path} failed")


def fetch_account_data(client):
    """Fetch all structural endpoints. Per-endpoint failures are captured
    rather than aborting the whole run (some require specific permissions)."""
    account = {}
    errors = {}
    for key, path in ACCOUNT_ENDPOINTS:
        try:
            account[key] = client.get(path)
            print(f"  ✓ {path}", file=sys.stderr)
        except RuntimeError as exc:
            errors[key] = str(exc)
            print(f"  ✗ {path} -> {exc}", file=sys.stderr)
    return account, errors


# --------------------------------------------------------------------------- #
# CSV performance ingestion
# --------------------------------------------------------------------------- #
CSV_REQUIRED = ["sequence_name", "step_order", "step_name"]
CSV_NUMERIC = ["sent", "delivered", "opened", "clicked", "unsubscribed"]


def load_csv_performance(path):
    """Read the dashboard-export CSV into a list of step rows.

    Expected columns:
        sequence_name, step_order, step_name,
        sent, delivered, opened, clicked, unsubscribed
    """
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in CSV_REQUIRED if c not in (reader.fieldnames or [])]
        if missing:
            raise SystemExit(
                f"CSV {path} is missing required column(s): {', '.join(missing)}\n"
                f"Found columns: {', '.join(reader.fieldnames or [])}"
            )
        for line_no, raw in enumerate(reader, start=2):
            if not (raw.get("sequence_name") or "").strip():
                continue  # skip blank/spacer lines
            row = {
                "sequence_name": raw["sequence_name"].strip(),
                "step_name": (raw.get("step_name") or "").strip(),
            }
            try:
                row["step_order"] = int(raw["step_order"])
            except (TypeError, ValueError):
                raise SystemExit(
                    f"CSV line {line_no}: step_order must be an integer, got "
                    f"{raw.get('step_order')!r}"
                )
            for col in CSV_NUMERIC:
                val = (raw.get(col) or "").strip().replace(",", "")
                row[col] = int(val) if val else 0
            rows.append(row)
    return rows


def compute_sequence_metrics(step_rows):
    """Group step rows by sequence and compute per-step + rollup metrics."""
    by_sequence = {}
    for row in step_rows:
        by_sequence.setdefault(row["sequence_name"], []).append(row)

    sequences = []
    for name, steps in by_sequence.items():
        steps = sorted(steps, key=lambda r: r["step_order"])
        computed_steps = []
        prev_delivered = None
        for step in steps:
            delivered = step["delivered"]
            open_rate = pct(step["opened"], delivered)
            ctr_of_delivered = pct(step["clicked"], delivered)
            ctr_of_opened = pct(step["clicked"], step["opened"])
            unsub_rate = pct(step["unsubscribed"], delivered)
            # Drop-off = share of the previous step's delivered audience that
            # did not receive this step (people who left the sequence between
            # steps). Undefined for the first step.
            drop_off = None
            if prev_delivered:
                drop_off = pct(prev_delivered - delivered, prev_delivered)
                if drop_off is not None:
                    drop_off = max(drop_off, 0.0)
            computed_steps.append({
                "step_order": step["step_order"],
                "step_name": step["step_name"],
                "sent": step["sent"],
                "delivered": delivered,
                "opened": step["opened"],
                "clicked": step["clicked"],
                "unsubscribed": step["unsubscribed"],
                "open_rate": open_rate,
                "ctr_of_delivered": ctr_of_delivered,
                "ctr_of_opened": ctr_of_opened,
                "unsub_rate": unsub_rate,
                "drop_off_from_prev": drop_off,
                "flags": _step_flags(open_rate, ctr_of_delivered, drop_off, unsub_rate),
            })
            prev_delivered = delivered

        first = computed_steps[0]
        last = computed_steps[-1]
        total_opened = sum(s["opened"] for s in computed_steps)
        total_delivered = sum(s["delivered"] for s in computed_steps)
        total_clicked = sum(s["clicked"] for s in computed_steps)
        sequences.append({
            "sequence_name": name,
            "num_steps": len(computed_steps),
            "entered": first["delivered"],
            "completed": last["delivered"],
            "overall_completion_rate": pct(last["delivered"], first["delivered"]),
            "overall_drop_off": (
                None if first["delivered"] == 0
                else 1 - (pct(last["delivered"], first["delivered"]) or 0)
            ),
            "avg_open_rate": pct(total_opened, total_delivered),
            "avg_ctr_of_delivered": pct(total_clicked, total_delivered),
            "total_unsubscribed": sum(s["unsubscribed"] for s in computed_steps),
            "steps": computed_steps,
        })
    sequences.sort(key=lambda s: s["sequence_name"].lower())
    return sequences


def _step_flags(open_rate, ctr, drop_off, unsub_rate):
    flags = []
    if open_rate is not None and open_rate < LOW_OPEN_RATE:
        flags.append("low_open_rate")
    if ctr is not None and ctr < LOW_CTR:
        flags.append("low_ctr")
    if drop_off is not None and drop_off > HIGH_DROP_OFF:
        flags.append("high_drop_off")
    if unsub_rate is not None and unsub_rate > HIGH_UNSUB_RATE:
        flags.append("high_unsub")
    return flags


# --------------------------------------------------------------------------- #
# Report assembly
# --------------------------------------------------------------------------- #
def build_report(account, account_errors, sequences, csv_path):
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "api_base": API_BASE,
            "csv_file": csv_path,
            "note": (
                "Sequence open rate / CTR / drop-off are not available from the "
                "ManyChat public API and come from the supplied dashboard CSV. "
                "Structural data (page, flows, tags, etc.) comes from the API."
            ),
        },
        "account": account,
        "account_errors": account_errors,
        "sequence_performance": sequences,
        "thresholds": {
            "low_open_rate": LOW_OPEN_RATE,
            "low_ctr": LOW_CTR,
            "high_drop_off": HIGH_DROP_OFF,
            "high_unsub_rate": HIGH_UNSUB_RATE,
        },
    }


def render_markdown(report):
    account = report.get("account") or {}
    page = (account.get("page_info") or {}) if isinstance(account.get("page_info"), dict) else {}
    sequences = report.get("sequence_performance") or []
    lines = []
    a = lines.append

    a("# ManyChat Performance Report")
    a("")
    a(f"_Generated: {report['generated_at']}_")
    if page:
        a("")
        a(f"**Page:** {page.get('name', 'Unknown')}  ")
        a(f"**Page ID:** {page.get('id', '—')}  ")
        a(f"**Timezone:** {page.get('timezone', '—')}")
    a("")
    a("> Sequence open rate, CTR and drop-off are sourced from a ManyChat "
      "dashboard CSV export (the public API does not expose them). Structural "
      "data below is pulled live from the ManyChat API.")
    a("")

    # ---- Account inventory -------------------------------------------------
    a("## Account inventory")
    a("")
    flows = account.get("flows") or {}
    flow_list = flows.get("flows") if isinstance(flows, dict) else flows
    a(f"- **Flows:** {len(flow_list) if isinstance(flow_list, list) else '—'}")
    a(f"- **Tags:** {_count(account.get('tags'), 'tags')}")
    a(f"- **Custom fields:** {_count(account.get('custom_fields'), 'fields')}")
    a(f"- **Growth tools:** {_count(account.get('growth_tools'), 'growth_tools')}")
    if report.get("account_errors"):
        a("")
        a("_Some API endpoints could not be read:_")
        for key, err in report["account_errors"].items():
            a(f"  - `{key}`: {err}")
    a("")

    # ---- Sequence summary --------------------------------------------------
    a("## Sequence performance summary")
    a("")
    if not sequences:
        a("_No sequence CSV supplied — run with `--csv` to populate this "
          "section. See `sequence_performance_template.csv`._")
        a("")
    else:
        a("| Sequence | Steps | Entered | Completed | Completion | Avg open | Avg CTR | Unsubs |")
        a("|---|--:|--:|--:|--:|--:|--:|--:|")
        for s in sequences:
            a(f"| {s['sequence_name']} | {s['num_steps']} | "
              f"{fmt_int(s['entered'])} | {fmt_int(s['completed'])} | "
              f"{fmt_pct(s['overall_completion_rate'])} | "
              f"{fmt_pct(s['avg_open_rate'])} | "
              f"{fmt_pct(s['avg_ctr_of_delivered'])} | "
              f"{fmt_int(s['total_unsubscribed'])} |")
        a("")

        # ---- Per-sequence step detail -------------------------------------
        a("## Step-by-step breakdown")
        a("")
        for s in sequences:
            a(f"### {s['sequence_name']}")
            a("")
            a(f"Entered **{fmt_int(s['entered'])}** → completed "
              f"**{fmt_int(s['completed'])}** "
              f"(overall drop-off **{fmt_pct(s['overall_drop_off'])}**)")
            a("")
            a("| # | Step | Delivered | Open rate | CTR (deliv.) | CTR (opens) | Drop-off | Unsub | Flags |")
            a("|--:|---|--:|--:|--:|--:|--:|--:|---|")
            for st in s["steps"]:
                flags = ", ".join(f"⚠️ {f}" for f in st["flags"]) or ""
                a(f"| {st['step_order']} | {st['step_name'] or '—'} | "
                  f"{fmt_int(st['delivered'])} | {fmt_pct(st['open_rate'])} | "
                  f"{fmt_pct(st['ctr_of_delivered'])} | {fmt_pct(st['ctr_of_opened'])} | "
                  f"{fmt_pct(st['drop_off_from_prev'])} | {fmt_pct(st['unsub_rate'])} | "
                  f"{flags} |")
            a("")

        # ---- Flagged issues -----------------------------------------------
        flagged = [
            (s["sequence_name"], st)
            for s in sequences for st in s["steps"] if st["flags"]
        ]
        a("## Flagged steps (need attention)")
        a("")
        if not flagged:
            a("_No steps breached the warning thresholds._")
        else:
            t = report["thresholds"]
            a(f"_Thresholds: open rate < {t['low_open_rate']:.0%}, "
              f"CTR < {t['low_ctr']:.0%}, drop-off > {t['high_drop_off']:.0%}, "
              f"unsub > {t['high_unsub_rate']:.0%}._")
            a("")
            for seq_name, st in flagged:
                issues = ", ".join(st["flags"])
                a(f"- **{seq_name}** → step {st['step_order']} "
                  f"({st['step_name'] or 'unnamed'}): {issues}")
        a("")

    # ---- Analysis prompt for Claude ---------------------------------------
    a("## Ask Claude to optimise these sequences")
    a("")
    a("Hand this file to Claude with a prompt like:")
    a("")
    a("> Using the ManyChat performance report above, identify the 3 weakest "
      "points across my sequences and explain the likely cause of each. For "
      "every flagged step, suggest a concrete rewrite or structural change "
      "(timing, copy, CTA, segmentation) to lift open rate / CTR or reduce "
      "drop-off. Prioritise the changes by expected impact.")
    a("")
    return "\n".join(lines)


def _count(obj, inner_key):
    """ManyChat list endpoints return either a list or {inner_key: [...]}."""
    if obj is None:
        return "—"
    if isinstance(obj, list):
        return len(obj)
    if isinstance(obj, dict) and isinstance(obj.get(inner_key), list):
        return len(obj[inner_key])
    return "—"


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Generate a ManyChat performance report (JSON + Markdown) for Claude.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--token", default=os.environ.get("MANYCHAT_API_TOKEN"),
                   help="ManyChat API token (or set MANYCHAT_API_TOKEN env var).")
    p.add_argument("--csv", help="Path to a dashboard analytics CSV export "
                                 "(see sequence_performance_template.csv).")
    p.add_argument("--no-api", action="store_true",
                   help="Skip the API calls and build the report from the CSV only.")
    p.add_argument("--output-dir", default=".", help="Where to write the report files.")
    p.add_argument("--prefix", default="manychat_report",
                   help="Output filename prefix (default: manychat_report).")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    if args.no_api and not args.csv:
        raise SystemExit("--no-api requires --csv (there would be nothing to report).")

    account, account_errors = {}, {}
    if not args.no_api:
        if not args.token:
            raise SystemExit(
                "No API token. Set MANYCHAT_API_TOKEN or pass --token, "
                "or use --no-api with --csv to build a CSV-only report."
            )
        print("Fetching account data from ManyChat API...", file=sys.stderr)
        client = ManyChatClient(args.token)
        account, account_errors = fetch_account_data(client)

    sequences = []
    if args.csv:
        print(f"Loading sequence performance from {args.csv}...", file=sys.stderr)
        sequences = compute_sequence_metrics(load_csv_performance(args.csv))

    report = build_report(account, account_errors, sequences, args.csv)

    os.makedirs(args.output_dir, exist_ok=True)
    json_path = os.path.join(args.output_dir, f"{args.prefix}.json")
    md_path = os.path.join(args.output_dir, f"{args.prefix}.md")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(render_markdown(report))

    print(f"\nWrote:\n  {json_path}\n  {md_path}", file=sys.stderr)
    if not sequences:
        print(
            "\nTip: supply --csv with your dashboard export to get open rate / "
            "CTR / drop-off analysis.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
