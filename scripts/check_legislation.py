#!/usr/bin/env python3
"""
Monthly legislation watch.

Searches LegiScan for state bills relevant to health-data privacy and pixel
tracking, compares them with the previous run, and writes:

  * scanner/data/legislation_watch.json  — machine-readable snapshot (shown in the app)
  * a Markdown report (path given by --report) — used as the PR body

Only bills that are on the floor or further are reported: passed at least one
chamber (LegiScan status 2-5), or reported favorably out of committee (LegiScan
progress event 10). Introduced bills sitting in committee are ignored, and so are
bills that had not passed both chambers when their session adjourned (sine die).
Bills already on the floor are re-checked every run, since a session can end
without the bill itself changing.

If no such bill is new or changed, nothing is written and the workflow opens no
pull request.

It never edits scanner/data/state_laws.json. A human reviews the PR, updates
state_laws.json where a bill has actually changed the law, and bumps
_meta.last_reviewed. See docs/LEGISLATION_UPDATES.md.

Usage:
    LEGISCAN_API_KEY=... python scripts/check_legislation.py --report report.md
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
WATCH_PATH = ROOT / "scanner" / "data" / "legislation_watch.json"
STATE_LAWS_PATH = ROOT / "scanner" / "data" / "state_laws.json"

API = "https://api.legiscan.com/"

# Searches run against all states, current session. Keep this list short:
# each query costs 1 API call per page of 50 results.
QUERIES = [
    '"consumer health data"',
    '"health data" AND privacy',
    '"health information" AND privacy',
    '"consumer data privacy"',
    '"personal data" AND controller AND processor',
    'geofence OR geofencing',
    '"tracking technology" OR pixel',
    '"reproductive health" AND data',
    '"sensitive data" AND sale',
    '"precise geolocation" AND sale',
]
MAX_PAGES_PER_QUERY = 3

# LegiScan full-text search matches loosely (a hotel-tax bill can mention "personal data").
# Keep a hit only if its TITLE names one of these topics, and skip federal bills and
# resolutions. Filtering on the search result saves a getBill call per dropped bill.
TITLE_TOPICS = re.compile(
    r"privacy|personal (data|information)|consumer (data|health)|health (data|information|record)"
    r"|medical (information|record)|sensitive (data|information)|geoloc|geofenc|location data"
    r"|tracking|pixel|data broker|biometric|genetic|reproductive health|data protection|surveillance|cookie",
    re.I,
)
# Illinois bills carry terse catch-line titles in LegiScan (e.g. "CIVIL LAW-TECH"), so the
# title test would drop real privacy bills there.
NO_TITLE_FILTER_STATES = {"IL"}
# Some legislatures' committee reports are not coded as LegiScan progress event 10;
# fall back to the action history text.
FLOOR_ACTION = re.compile(
    r"reported (favorabl|with (a )?(favorable|do pass)|out of committee|do pass)|committee of the whole"
    r"|third reading|placed on (the )?(order of )?(calendar|third)",
    re.I,
)
BACK_TO_COMMITTEE = re.compile(r"\b(re-?)?referr?ed to (the )?(com|cmte)|re-?committed|rule 19", re.I)
RESOLUTION_NUMBER = re.compile(r"^(?:[HSAL]|P)?[JC]?R\s*\d", re.I)   # HR, SR, HJR, SCR, PR, LR ...
MIN_RELEVANCE = 60          # LegiScan relevance score, 0-100
MAX_DETAIL_CALLS = 500      # cap getBill calls per run (free tier: 30,000/month)

STATUS = {0: "Pre-filed", 1: "Introduced", 2: "Passed one chamber", 3: "Enrolled",
          4: "Passed / Signed", 5: "Vetoed", 6: "Failed"}
HIGH_PRIORITY_STATUS = {3, 4, 5}
FLOOR_STATUS = {2, 3, 4, 5}      # passed a chamber, enrolled, signed, or vetoed
# LegiScan progress events: 9 Refer, 10 Report Pass, 11 Report DNP
COMMITTEE_REFER, COMMITTEE_REPORT_PASS, COMMITTEE_REPORT_DNP = 9, 10, 11


class LegiScanError(RuntimeError):
    pass


def call(op: str, key: str, **params) -> dict:
    params = {"key": key, "op": op, **params}
    for attempt in range(3):
        try:
            r = requests.get(API, params=params, timeout=30)
            r.raise_for_status()
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            if attempt == 2:
                raise LegiScanError(f"{op} failed: {e}") from e
            time.sleep(2 * (attempt + 1))
            continue
        if data.get("status") != "OK":
            msg = (data.get("alert") or {}).get("message", "unknown error")
            raise LegiScanError(f"{op} returned error: {msg}")
        time.sleep(0.7)   # stay well under the 100-calls/minute guidance
        return data
    raise LegiScanError(f"{op} failed")


def is_candidate(row: dict) -> bool:
    """State bill (not a resolution) whose title is about privacy or health data."""
    if row.get("state") == "US":
        return False
    if RESOLUTION_NUMBER.match(str(row.get("bill_number", "")).strip()):
        return False
    if row.get("state") in NO_TITLE_FILTER_STATES:
        return True
    return bool(TITLE_TOPICS.search(row.get("title", "") or ""))


def search_all(key: str) -> dict[int, dict]:
    """bill_id -> search hit (title, state, number, change_hash, last action...)."""
    hits: dict[int, dict] = {}
    for q in QUERIES:
        for page in range(1, MAX_PAGES_PER_QUERY + 1):
            res = call("getSearch", key, state="ALL", year=2, query=q, page=page)["searchresult"]
            summary = res.get("summary", {})
            rows = [v for k, v in res.items() if k != "summary"]
            for row in rows:
                if int(row.get("relevance", 0)) < MIN_RELEVANCE:
                    continue
                if not is_candidate(row):
                    continue
                bid = int(row["bill_id"])
                prev = hits.get(bid)
                if prev:
                    prev["queries"].append(q)
                    continue
                hits[bid] = {
                    "bill_id": bid,
                    "state": row.get("state"),
                    "number": row.get("bill_number"),
                    "title": row.get("title", "").strip(),
                    "change_hash": row.get("change_hash"),
                    "last_action": row.get("last_action", ""),
                    "last_action_date": row.get("last_action_date", ""),
                    "url": row.get("url", ""),
                    "relevance": int(row.get("relevance", 0)),
                    "queries": [q],
                }
            if page >= int(summary.get("page_total", 1) or 1):
                break
    return hits


def enrich(key: str, bill: dict) -> dict:
    b = call("getBill", key, id=bill["bill_id"])["bill"]
    status = int(b.get("status", 0) or 0)
    # Out of committee only if the latest committee event is a favorable report
    # (a later re-referral or do-not-pass sends it back).
    reported = False
    for e in sorted(b.get("progress") or [], key=lambda e: e.get("date") or ""):
        ev = int(e.get("event", 0) or 0)
        if ev == COMMITTEE_REPORT_PASS:
            reported = True
        elif ev in (COMMITTEE_REFER, COMMITTEE_REPORT_DNP):
            reported = False
    if status == 1 and not reported:
        # Fallback: the latest committee-related action in the history text.
        for h in sorted(b.get("history") or [], key=lambda h: h.get("date") or ""):
            action = h.get("action", "") or ""
            if FLOOR_ACTION.search(action):          # checked first: "referred to committee of the whole"
                reported = True
            elif BACK_TO_COMMITTEE.search(action):
                reported = False
    on_floor = status in FLOOR_STATUS or (status == 1 and reported)
    label = STATUS.get(status, str(status))
    if status == 1 and reported:
        label = "Reported out of committee (on the floor)"
    session = b.get("session") or {}
    if int(session.get("sine_die", 0) or 0) == 1 and status in (1, 2):
        on_floor = False                     # died when the session adjourned
        label += " — died at session end"
    bill.update({
        "status": status,
        "status_label": label,
        "on_floor": on_floor,
        "status_date": b.get("status_date", ""),
        "session": (b.get("session") or {}).get("session_name", ""),
        "url": b.get("state_link") or bill.get("url", ""),
        "legiscan_url": b.get("url", bill.get("url", "")),
    })
    return bill


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def priority(bill: dict, state_laws: dict) -> tuple:
    current = state_laws.get(bill["state"], {}).get("status", "none")
    new_law_signal = bill.get("status") in (3, 4) and current in ("none", "pending")
    return (
        0 if new_law_signal else 1,
        0 if bill.get("status") in HIGH_PRIORITY_STATUS else 1,
        -bill.get("relevance", 0),
    )


def render_report(changed: list[dict], removed: int, total: int, state_laws: dict,
                  last_reviewed: str, run_date: str) -> str:
    lines = [
        f"## Monthly legislation watch — {run_date}",
        "",
        f"Tracking **{total}** relevant bills that are on the floor or have passed. "
        f"**{len(changed)}** are new or changed since the last run"
        + (f"; {removed} dropped out of search results." if removed else "."),
        f"State law data was last reviewed **{last_reviewed}**.",
        "",
        "### Reviewer checklist",
        "- [ ] Read every bill marked **Action** below",
        "- [ ] Update `scanner/data/state_laws.json` for bills that changed the law "
        "(status, effective date, scores, penalty, summary, sources)",
        "- [ ] Bump `_meta.last_reviewed` in `scanner/data/state_laws.json` to today, even if nothing changed",
        "- [ ] `python scripts/validate_state_data.py` passes",
        "",
    ]
    if not changed:
        lines += ["_No tracked bill moved this month._", ""]
        return "\n".join(lines)

    lines += ["| | State | Bill | Status | Last action | Title |",
              "|---|---|---|---|---|---|"]
    for b in changed:
        current = state_laws.get(b["state"], {}).get("status", "none")
        flag = ""
        if b.get("status") in (3, 4) and current in ("none", "pending"):
            flag = "**Action: possible new law**"
        elif b.get("status") in HIGH_PRIORITY_STATUS:
            flag = "**Action**"
        title = b["title"].replace("|", "/")
        if len(title) > 90:
            title = title[:87] + "..."
        action = f"{b.get('last_action_date', '')}: {b.get('last_action', '')}".replace("|", "/")
        lines.append(
            f"| {flag} | {b['state']} | [{str(b['number']).replace('|', '/')}]({b.get('legiscan_url') or b.get('url')}) "
            f"| {b.get('status_label', '')} | {action} | {title} |"
        )
    lines.append("")
    return "\n".join(lines)


def _set_output(name: str, value: str) -> None:
    """Expose a value to later GitHub Actions steps (no-op locally)."""
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", default="legislation_report.md", help="Markdown report output path")
    args = ap.parse_args()

    key = os.environ.get("LEGISCAN_API_KEY", "").strip()
    if not key:
        print("LEGISCAN_API_KEY is not set. Add it as a repository secret.", file=sys.stderr)
        return 2

    state_file = load_json(STATE_LAWS_PATH)
    state_laws = state_file.get("states", {})
    last_reviewed = state_file.get("_meta", {}).get("last_reviewed", "unknown")
    previous = load_json(WATCH_PATH).get("bills", {})

    hits = search_all(key)
    changed: list[dict] = []
    known: dict[int, dict] = {}     # bills whose floor status we know
    detail_calls = 0
    # Re-check bills already on the floor first, so the call cap never starves them.
    order = sorted(hits.items(), key=lambda kv: not (previous.get(str(kv[0])) or {}).get("on_floor"))
    for bid, hit in order:
        prev = previous.get(str(bid))
        recheck = bool(prev and prev.get("on_floor") and prev.get("status") in (1, 2))
        if prev and prev.get("change_hash") == hit["change_hash"] and "on_floor" in prev and not recheck:
            # unchanged: carry forward the detail we already have
            hit.update({k: prev[k] for k in ("status", "status_label", "status_date", "session",
                                             "legiscan_url", "on_floor") if k in prev})
            known[bid] = hit
            continue
        if detail_calls >= MAX_DETAIL_CALLS:
            if prev and "on_floor" in prev:      # keep last known status; re-checked next run
                hit.update({k: prev[k] for k in ("status", "status_label", "status_date", "session",
                                                 "legiscan_url", "on_floor") if k in prev})
                hit["change_hash"] = prev.get("change_hash")
                known[bid] = hit
            continue                # never seen: fetched next run
        enrich(key, hit)
        detail_calls += 1
        known[bid] = hit
        if recheck and prev.get("change_hash") == hit["change_hash"] and hit["on_floor"]:
            continue                # re-checked, still alive, nothing new
        # report floor-level bills, and tracked bills that just dropped off the floor (failed, died)
        if hit["on_floor"] or (prev and prev.get("on_floor")):
            changed.append(hit)

    floor_bills = {k: v for k, v in known.items() if v.get("on_floor")}
    _set_output("changed", str(len(changed)))
    changed.sort(key=lambda b: priority(b, state_laws))
    prev_floor = {k for k, v in previous.items() if v.get("on_floor")}
    removed = len(prev_floor - {str(b) for b in floor_bills})
    now = datetime.now(timezone.utc)

    # The report is always written (the workflow's PR step reads it as the PR body);
    # the data file only when something moved, so a quiet month leaves no diff and no PR.
    report = render_report(changed, removed, len(floor_bills), state_laws, last_reviewed, now.strftime("%B %Y"))
    Path(args.report).write_text(report, encoding="utf-8")
    if not changed:
        print(f"No floor-level bill moved ({len(floor_bills)} tracked; {detail_calls} detail calls). "
              "Data file not written.")
        return 0

    snapshot = {
        "generated_at": now.isoformat(timespec="seconds"),
        "source": "LegiScan API (getSearch / getBill)",
        "queries": QUERIES,
        "filter": "on the floor or passed (LegiScan status 2-5 or reported out of committee)",
        "total_tracked": len(floor_bills),
        "changed": changed,
        # every bill whose status we know, so unchanged ones are not re-fetched next run
        "bills": {str(k): v for k, v in sorted(known.items())},
    }
    WATCH_PATH.write_text(json.dumps(snapshot, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Tracked {len(floor_bills)} floor-level bills; {len(changed)} new/changed; "
          f"{detail_calls} detail calls.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except LegiScanError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
