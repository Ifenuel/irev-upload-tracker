#!/usr/bin/env python3
"""IREV upload tracker.

Reads only the public INEC result viewing portal API
(inecelectionresults.ng). It records, with timestamps:

  * how many polling unit result sheets each election has on the portal,
    against the number of polling units in that election
  * every result sheet seen in the portal's latest-uploads feed, so a new
    sheet, or a sheet that is later replaced by another image, is logged

No login, no private data, no writes to the portal. Standard library only.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

API_BASES = [
    "https://dolphin-app-sleqh.ondigitalocean.app/api/v1",
    "https://lv001-r.inecelectionresults.ng/api/v1",
]
ROOT = Path(__file__).resolve().parent
DATA = ROOT / "docs" / "data"
STATE_FILE = DATA / "state.json"
STATUS_FILE = DATA / "status.json"
EVENTS_FILE = DATA / "events.json"
TIMELINE_FILE = DATA / "timeline.csv"
HEADERS = {"User-Agent": "irev-upload-tracker/1.0 (public data audit)", "Accept": "application/json"}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch(path: str, timeout: int = 45, tries: int = 3):
    last = None
    for base in API_BASES:
        for attempt in range(tries):
            url = f"{base}/{path}"
            try:
                req = urllib.request.Request(url, headers=HEADERS)
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    body = r.read()
                return json.loads(body)
            except urllib.error.HTTPError as e:
                last = e
                if 400 <= e.code < 500:
                    break
            except Exception as e:
                last = e
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"fetch failed: {path}: {last}")


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return default


def save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False))
    tmp.replace(path)


def is_target_election(e: dict, include_mock: bool) -> bool:
    name = (e.get("full_name") or "").upper()
    if name.startswith("MOCK") and not include_mock:
        return False
    date = (e.get("election_date") or "")[:10]
    if include_mock:
        return True
    return date in ("2027-01-16", "2027-02-06")


def discover_elections(include_mock: bool) -> list:
    d = fetch("elections?page=1", timeout=60)
    rows = d.get("data") or []
    out = []
    for e in rows:
        if not isinstance(e, dict) or not e.get("_id"):
            continue
        if not is_target_election(e, include_mock):
            continue
        state = e.get("state")
        state_name = state.get("name") if isinstance(state, dict) else (state or "")
        out.append(
            {
                "id": e["_id"],
                "election_id": e.get("election_id"),
                "name": e.get("full_name"),
                "type": e.get("election_type_id"),
                "state": state_name,
                "date": (e.get("election_date") or "")[:10],
            }
        )
    return out


def read_timeline() -> dict:
    last = {}
    if not TIMELINE_FILE.exists():
        return last
    with TIMELINE_FILE.open(newline="") as f:
        for row in csv.DictReader(f):
            last[row["election_id"]] = (row["pus"], row["documents"])
    return last


def append_timeline(rows: list) -> None:
    if not rows:
        return
    new_file = not TIMELINE_FILE.exists()
    TIMELINE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with TIMELINE_FILE.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["t", "election_id", "name", "pus", "documents"])
        if new_file:
            w.writeheader()
        for r in rows:
            w.writerow(r)


def fetch_stats(eid: str, timeout: int):
    try:
        d = fetch(f"elections/{eid}/result/stats", timeout=timeout, tries=1)
        data = d.get("data") or {}
        return {"pus": int(data.get("pus") or 0), "documents": int(data.get("documents") or 0)}
    except Exception:
        return None


def poll_stats(elections: list, state: dict, budget_s: int) -> dict:
    known = state.setdefault("stats", {})
    meta = state.setdefault("stats_meta", {"cursor": 0})
    order = sorted(elections, key=lambda e: (e["type"] != 1, e["name"] or ""))
    n = len(order)
    if n == 0:
        return known
    start = int(meta.get("cursor", 0)) % n
    rotated = order[start:] + order[:start]
    deadline = time.time() + budget_s
    tl_rows = []
    done_index = 0
    workers = 8

    with ThreadPoolExecutor(max_workers=workers) as ex:
        pending = {}
        queue = list(rotated)

        def fill():
            while queue and len(pending) < workers and time.time() < deadline:
                e = queue.pop(0)
                pending[ex.submit(fetch_stats, e["id"], 20)] = e

        fill()
        while pending:
            fut = next(as_completed(pending))
            e = pending.pop(fut)
            done_index += 1
            res = fut.result()
            if res is not None:
                eid = e["id"]
                prev = known.get(eid)
                known[eid] = {**res, "name": e["name"], "type": e["type"], "state": e["state"], "seen": now_iso()}
                if prev is None or (str(prev.get("pus")), str(prev.get("documents"))) != (str(res["pus"]), str(res["documents"])):
                    tl_rows.append(
                        {"t": now_iso(), "election_id": eid, "name": e["name"], "pus": res["pus"], "documents": res["documents"]}
                    )
            fill()
            if time.time() >= deadline and not pending:
                break
    meta["cursor"] = (start + max(1, done_index)) % n
    meta["last_run"] = now_iso()
    append_timeline(tl_rows)
    return known


def poll_events(state: dict) -> list:
    seen = state.setdefault("docs", {})
    events = load_json(EVENTS_FILE, [])
    d = fetch("elections/result/latest", timeout=45)
    docs = ((d.get("data") or {}).get("documents")) or []
    t = now_iso()
    added = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        el = doc.get("election")
        if isinstance(el, dict):
            el_id = el.get("_id") or doc.get("election_id")
            el_name = el.get("full_name") or ""
        else:
            el_id = doc.get("election_id")
            el_name = ""
        if not el_id:
            continue
        pu_code = doc.get("pu_code") or doc.get("name") or doc.get("_id")
        dcm = doc.get("document") or {}
        key = f"{el_id}:{pu_code}"
        prev = seen.get(key)
        cur = {
            "doc_id": dcm.get("_id"),
            "url": dcm.get("url"),
            "version": dcm.get("version"),
            "updated_at": dcm.get("updated_at"),
            "is_supplement": dcm.get("is_supplement"),
        }
        if prev is None:
            seen[key] = {**cur, "first_seen": t, "election": el_name, "pu_code": pu_code, "pu_name": doc.get("name")}
            added.append(
                {
                    "t": t,
                    "change": "new",
                    "election": el_name,
                    "election_id": el_id,
                    "pu_code": pu_code,
                    "pu_name": doc.get("name"),
                    "doc_id": cur["doc_id"],
                    "version": cur["version"],
                    "url": cur["url"],
                    "doc_updated_at": cur["updated_at"],
                }
            )
        elif (prev.get("doc_id") != cur["doc_id"]) or (prev.get("url") != cur["url"]) or (prev.get("version") != cur["version"]):
            added.append(
                {
                    "t": t,
                    "change": "changed",
                    "election": el_name,
                    "election_id": el_id,
                    "pu_code": pu_code,
                    "pu_name": doc.get("name"),
                    "doc_id": cur["doc_id"],
                    "version": cur["version"],
                    "url": cur["url"],
                    "doc_updated_at": cur["updated_at"],
                    "previous_doc_id": prev.get("doc_id"),
                    "previous_url": prev.get("url"),
                    "previous_version": prev.get("version"),
                    "previous_seen": prev.get("first_seen"),
                }
            )
            seen[key] = {**cur, "first_seen": t, "election": el_name, "pu_code": pu_code, "pu_name": doc.get("name")}
    if added:
        events.extend(added)
        events = events[-5000:]
        save_json(EVENTS_FILE, events)
    return added


def build_status(elections: list, state: dict) -> dict:
    known = state.get("stats", {})
    rows = []
    missing = 0
    for e in elections:
        st = known.get(e["id"]) or {}
        rows.append(
            {
                "id": e["id"],
                "name": e["name"],
                "type": e["type"],
                "state": e["state"],
                "date": e["date"],
                "pus": st.get("pus"),
                "documents": st.get("documents"),
                "seen": st.get("seen"),
            }
        )
    rows.sort(key=lambda r: ((r["type"] or 9), (r["state"] or ""), (r["name"] or "")))
    for r in rows:
        if r["pus"] is None:
            missing += 1
    return {
        "updated_at": now_iso(),
        "elections": rows,
        "events_logged": len(load_json(EVENTS_FILE, [])),
        "elections_awaiting_first_count": missing,
        "source": "inecelectionresults.ng public API",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--include-mock", action="store_true", help="include INEC mock exercises (for testing)")
    ap.add_argument("--stats-budget", type=int, default=150, help="seconds allowed for count refreshes per run")
    ap.add_argument("--no-stats", action="store_true")
    args = ap.parse_args()

    DATA.mkdir(parents=True, exist_ok=True)
    state = load_json(STATE_FILE, {})
    state.setdefault("docs", {})
    state.setdefault("stats", {})

    try:
        elections = discover_elections(args.include_mock)
    except Exception as e:
        print(f"discovery failed: {e}", file=sys.stderr)
        elections = []

    if elections and not args.no_stats:
        poll_stats(elections, state, args.stats_budget)

    new_events = []
    try:
        new_events = poll_events(state)
    except Exception as e:
        print(f"latest-uploads poll failed: {e}", file=sys.stderr)

    save_json(STATE_FILE, state)
    status = build_status(elections, state)
    status["last_new_or_changed"] = new_events[:20]
    save_json(STATUS_FILE, status)
    print(
        f"{status['updated_at']} elections={len(status['elections'])} "
        f"new_or_changed={len(new_events)} awaiting_count={status['elections_awaiting_first_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
