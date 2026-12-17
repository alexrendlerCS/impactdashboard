#!/usr/bin/env python3
"""Fetch Jira + Tempo data for the impact dashboard and write data.json.

Credentials come from environment variables only:
    JIRA_EMAIL, JIRA_API_TOKEN, TEMPO_API_TOKEN

Usage:
    python fetch_data.py            # refresh data.json
    python fetch_data.py --serve    # refresh, then serve http://localhost:8000

No teammate names are requested or stored. Only counts for me and for the whole
project are kept, so team baselines are anonymized averages.
"""
import base64
import collections
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

JIRA_SITE = "https://simsteam.atlassian.net"
PROJECT = "CDR"
TEMPO_BASE = "https://api.tempo.io/4"
HISTORY_START = "2025-10-01"   # my history starts Oct 2025
YEAR_START = "2026-01-01"
TEMPO_START = "2026-01-02"
# Equal-share group sizes. SQL scripts and developer estimates are split 3 ways, reports / web pages /
# custom APIs 2 ways, QA work 3 ways, reporting 2 ways. "total" is the whole team.
TEAM = {"script_dev": 3, "report_web": 2, "qa": 3, "reporter": 2, "total": 7}

DELIVERABLES = {
    "Custom SQL Script": "sql_scripts",
    "Custom Report": "reports",
    "Custom Web Page": "webpages",
    "Custom API": "custom_apis",
}
EST_TYPE = "Sub-Task Estimate"


def need_env(name):
    val = os.environ.get(name)
    if not val:
        sys.exit(f"Missing environment variable {name}. Set it and restart your terminal.")
    return val


def http(url, headers, body=None, retries=5):
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(2 ** attempt)
                continue
            detail = e.read()[:300].decode("utf-8", "replace")
            sys.exit(f"HTTP {e.code} from {url.split('?')[0]}: {detail}")
        except urllib.error.URLError as e:
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
                continue
            sys.exit(f"Network error contacting {url.split('?')[0]}: {e.reason}")


def jira_headers():
    tok = base64.b64encode(
        f"{need_env('JIRA_EMAIL')}:{need_env('JIRA_API_TOKEN')}".encode()
    ).decode()
    return {"Authorization": "Basic " + tok, "Accept": "application/json",
            "Content-Type": "application/json"}


def jira_search(jql, fields):
    """All issues for a JQL query (new cursor-paginated search endpoint)."""
    hdr, out, token = jira_headers(), [], None
    while True:
        body = {"jql": jql, "maxResults": 100, "fields": fields}
        if token:
            body["nextPageToken"] = token
        res = http(f"{JIRA_SITE}/rest/api/3/search/jql", hdr, body)
        out.extend(res.get("issues", []))
        token = res.get("nextPageToken")
        if not token:
            return out


def quarter_of(date_str):
    d = dt.date.fromisoformat(date_str[:10])
    return f"Q{(d.month - 1) // 3 + 1}'{str(d.year)[2:]}"


def quarter_sequence(start, end):
    seq, d = [], dt.date(start.year, ((start.month - 1) // 3) * 3 + 1, 1)
    while d <= end:
        seq.append(quarter_of(d.isoformat()))
        d = dt.date(d.year + (d.month + 2) // 12, (d.month + 2) % 12 + 1, 1)
    return seq


def classify(issue):
    """Return the work type of an issue: deliverable key, est_dev, est_qa or other."""
    f = issue["fields"]
    itype = f["issuetype"]["name"]
    if itype in DELIVERABLES:
        return DELIVERABLES[itype]
    if itype == EST_TYPE:
        s = (f.get("summary") or "").lower()
        if "qa estimate" in s:
            return "est_qa"
        if "developer estimation" in s:
            return "est_dev"
        return "est_other"
    return "other"


def fetch_jira(today):
    print("Jira: loading project issues since", HISTORY_START)
    issues = jira_search(
        f"project = {PROJECT} AND created >= {HISTORY_START}",
        ["issuetype", "summary", "created"],
    )
    print(f"  {len(issues)} issues")

    def key_set(jql):
        return {i["id"] for i in jira_search(jql, ["created"])}

    print("Jira: loading issues I was ever assigned / reported / currently hold")
    assigned_ever = key_set(f"project = {PROJECT} AND assignee WAS currentUser()")
    reported = key_set(f"project = {PROJECT} AND reporter = currentUser()")
    assigned_now = key_set(f"project = {PROJECT} AND assignee = currentUser()")
    print(f"  assigned ever {len(assigned_ever)}, reported {len(reported)}, assigned now {len(assigned_now)}")

    quarters = quarter_sequence(dt.date.fromisoformat(HISTORY_START), today)
    roles = ["all", "developer", "qa", "reporter"]
    by_quarter = {r: {q: 0 for q in quarters} for r in roles}

    # "All" = tickets I was assigned at any point or reported, across ALL Jira
    # projects (this is the basis of the verified 62/88/230/331/153 counts).
    for i in jira_search(
        f"(assignee WAS currentUser() OR reporter = currentUser()) AND created >= {HISTORY_START}",
        ["created"],
    ):
        by_quarter["all"][quarter_of(i["fields"]["created"])] += 1

    work_keys = list(DELIVERABLES.values()) + ["est_dev", "est_qa"]
    totals = {k: 0 for k in work_keys}
    mine = {k: 0 for k in work_keys}
    non_est_total = 0
    non_est_reported = 0
    est_total = 0
    est_reported = 0

    for i in issues:
        created = i["fields"]["created"][:10]
        q = quarter_of(created)
        kind = classify(i)
        is_assigned = i["id"] in assigned_ever
        is_reporter = i["id"] in reported

        if is_reporter:
            by_quarter["reporter"][q] += 1
        if is_assigned and kind in DELIVERABLES.values():
            by_quarter["developer"][q] += 1
        if is_assigned and kind == "est_dev":
            by_quarter["developer"][q] += 1
        if is_assigned and kind == "est_qa":
            by_quarter["qa"][q] += 1

        if created >= YEAR_START:
            if kind in totals:
                totals[kind] += 1
                if is_assigned:
                    mine[kind] += 1
            if kind.startswith("est_"):
                est_total += 1
                if is_reporter:
                    est_reported += 1
            else:
                non_est_total += 1
                if is_reporter:
                    non_est_reported += 1

    # est_other = cloned estimate tickets whose summary starts with "CLONE - ".
    # Their summary still contains the role text, so they are already classified.
    return {
        "assigned_ever_ids": assigned_ever,
        "quarters": quarters,
        "by_quarter": by_quarter,
        "totals": totals,
        "mine": mine,
        "non_est_total": non_est_total,
        "non_est_reported": non_est_reported,
        "est_total": est_total,
        "est_reported": est_reported,
        "assigned_now": len(assigned_now),
    }


COMPANY_FIELD = "customfield_10040"   # "Company Name" on CDR tickets


def clean_company(v):
    return " ".join(str(v).split()) if v else ""


def wrapped_tempo(company_hours, day_hours, ticket_hours, info):
    """Fun year-in-review numbers from Tempo. Company names only, never requester names."""
    busiest = max(day_hours.items(), key=lambda kv: kv[1]) if day_hours else None
    weekend = sum(h for d, h in day_hours.items() if dt.date.fromisoformat(d).weekday() >= 5)
    top_t = max(ticket_hours.items(), key=lambda kv: kv[1]) if ticket_hours else None
    return {
        "hours_total": round(sum(day_hours.values()), 1),
        "days_logged": len(day_hours),
        "busiest_day": {"date": busiest[0], "hours": round(busiest[1], 1)} if busiest else None,
        "weekend_hours": round(weekend, 1),
        "companies_with_hours": len(company_hours),
        "company_hours": [{"name": n, "hours": round(h, 1)} for n, h in
                          sorted(company_hours.items(), key=lambda kv: -kv[1])[:8]],
        "top_ticket": {"key": info[top_t[0]]["key"], "company": info[top_t[0]]["company"],
                       "hours": round(top_t[1], 1)} if top_t else None,
    }


def fetch_company_counts():
    """Deliverables assigned to me at any point in 2026, counted by customer company."""
    print("Jira: counting my deliverables by company")
    issues = jira_search(f'project = {PROJECT} AND issuetype in ({FLOW_TYPES}) AND assignee WAS currentUser() '
                         f'AND created >= {YEAR_START}', ["issuetype", COMPANY_FIELD])
    counts = collections.Counter(clean_company(i["fields"].get(COMPANY_FIELD)) for i in issues)
    counts.pop("", None)
    return {"companies": len(counts), "top": [{"name": n, "tickets": c} for n, c in counts.most_common(8)]}


def fetch_tempo(today, assigned_ever):
    print("Tempo: loading my worklogs since", TEMPO_START)
    me = http(f"{JIRA_SITE}/rest/api/3/myself", jira_headers())
    account_id = me["accountId"]
    display = me.get("displayName", "Me")
    hdr = {"Authorization": "Bearer " + need_env("TEMPO_API_TOKEN"), "Accept": "application/json"}
    qs = urllib.parse.urlencode({"from": TEMPO_START, "to": today.isoformat(), "limit": 1000})
    url = f"{TEMPO_BASE}/worklogs/user/{account_id}?{qs}"
    logs = []
    while url:
        res = http(url, hdr)
        logs.extend(res.get("results", []))
        url = res.get("metadata", {}).get("next")
    print(f"  {len(logs)} worklogs")

    # Resolve issue ids to project / type / key so each log can be categorised.
    ids = sorted({str(w["issue"]["id"]) for w in logs})
    info = {}
    for n in range(0, len(ids), 100):
        chunk = ids[n:n + 100]
        for i in jira_search(f"id in ({','.join(chunk)})", ["project", "issuetype", "summary", COMPANY_FIELD]):
            info[i["id"]] = {
                "key": i["key"],
                "project": i["fields"]["project"]["key"],
                "type": i["fields"]["issuetype"]["name"],
                "summary": i["fields"].get("summary") or "",
                "company": clean_company(i["fields"].get(COMPANY_FIELD)),
            }

    company_hours = collections.defaultdict(float)
    day_hours = collections.defaultdict(float)
    ticket_hours = collections.defaultdict(float)
    months = collections.defaultdict(lambda: {"assigned": 0.0, "troubleshooting": 0.0, "other": 0.0})
    quarters = collections.defaultdict(float)
    per_ticket = collections.defaultdict(float)
    for w in logs:
        hours = w["timeSpentSeconds"] / 3600
        iid = str(w["issue"]["id"])
        meta = info.get(iid)
        month = w["startDate"][:7]
        day_hours[w["startDate"]] += hours
        if meta and meta["project"] == PROJECT:
            ticket_hours[iid] += hours
            if meta["company"]:
                company_hours[meta["company"]] += hours
        if meta is None or meta["project"] != PROJECT:
            cat = "other"
        elif iid in assigned_ever:
            cat = "assigned"
        else:
            cat = "troubleshooting"
            per_ticket[iid] += hours
            quarters[quarter_of(w["startDate"])] += hours
        months[month][cat] += hours

    top = sorted(per_ticket.items(), key=lambda kv: -kv[1])[:10]
    top_tickets = [
        {"key": info[i]["key"], "type": info[i]["type"],
         "summary": info[i]["summary"][:90], "hours": round(h, 1)}
        for i, h in top
    ]
    month_rows = []
    d = dt.date.fromisoformat(TEMPO_START).replace(day=1)
    while d <= today:
        m = months[d.strftime("%Y-%m")]
        month_rows.append({
            "month": d.strftime("%Y-%m"),
            "assigned": round(m["assigned"], 1),
            "troubleshooting": round(m["troubleshooting"], 1),
            "other": round(m["other"], 1),
        })
        d = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return {
        "display_name": display,
        "months": month_rows,
        "troubleshooting_by_quarter": {k: round(v, 1) for k, v in quarters.items()},
        "troubleshooting_tickets": len(per_ticket),
        "top_troubleshooting": top_tickets,
        "worklog_count": len(logs),
        "wrapped": wrapped_tempo(company_hours, day_hours, ticket_hours, info),
    }


FETCH_FROM = "2023-07-01"   # read tickets created from here so early-2024 deliveries are not undercounted
FLOW_START = "2024-01-01"   # measurement window starts here
FLOW_TYPES = '"Custom SQL Script","Custom Report","Custom Web Page"'
MIN_CYCLE_DAYS = 1 / 24     # ignore Implement -> Test jumps under one hour (bulk status moves)
DELIVERED = ("Ready to Deliver", "Closed")


def norm_status(name):
    """The workflow was renamed mid-2026 ("[5A] Implement" -> "Implement"); strip the "[xx] " prefix."""
    return re.sub(r"^\[[^\]]*\]\s*", "", name or "").strip()


def parse_ts(text):
    return dt.datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")


def full_histories(issue):
    """Changelog for an issue, following pagination if the inline copy is truncated."""
    cl = issue.get("changelog", {})
    hist = cl.get("histories", [])
    if cl.get("total", len(hist)) > len(hist):
        hist, start = [], 0
        while True:
            res = http(f"{JIRA_SITE}/rest/api/3/issue/{issue['id']}/changelog?startAt={start}&maxResults=100",
                       jira_headers())
            vals = res.get("values", [])
            hist.extend(vals)
            start += len(vals)
            if res.get("isLast", True) or not vals:
                break
    return sorted(hist, key=lambda h: h["created"])


def analyze_issue(issue, me):
    """First Implement -> Test hand-off (who held it, how long, rework), first-use of Ready to Implement,
    and the date the ticket was first delivered."""
    hist = full_histories(issue)
    assign_items = [it for h in hist for it in h["items"] if it["field"] == "assignee"]
    cur = assign_items[0].get("from") if assign_items else (issue["fields"].get("assignee") or {}).get("accountId")
    impl_start, done, rework, short, first_rti, delivered = None, None, False, False, None, None
    reached_test = False
    for h in hist:
        t = parse_ts(h["created"])
        for it in h["items"]:   # status first: holder = assignee BEFORE any same-entry reassignment
            if it["field"] != "status":
                continue
            frm, to = norm_status(it.get("fromString")), norm_status(it.get("toString"))
            if to == "Ready to Implement" and first_rti is None:
                first_rti = t.date()
            if to == "Test":
                reached_test = True
            if to in DELIVERED and delivered is None and reached_test:   # skip cancellations closed before Test
                delivered = t.date()
            if to == "Implement" and frm != "Implement" and impl_start is None:
                impl_start = t
            elif frm == "Implement" and to == "Test" and impl_start and done is None:
                days = (t - impl_start).total_seconds() / 86400
                if days >= MIN_CYCLE_DAYS:
                    done = {"t": t.date(), "mine": cur == me, "known": cur is not None, "days": days}
                else:
                    short = True
            elif frm == "Test" and to == "Implement" and done:
                rework = True
        for it in h["items"]:
            if it["field"] == "assignee":
                cur = it.get("to")
    if done:
        done["rework"] = rework
        done["type"] = issue["fields"]["issuetype"]["name"]
    return done, short, first_rti, delivered


def median(xs):
    xs = sorted(xs)
    if not xs:
        return None
    mid = len(xs) // 2
    return xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2


def block(recs, dels, months):
    """Cycle-time stats for hand-offs plus delivery counts for a period."""
    days = [r["days"] for r in recs]
    return {
        "n": len(recs),
        "per_month": round(len(recs) / months, 1),
        "median_days": round(median(days), 2) if days else None,
        "mean_days": round(sum(days) / len(days), 2) if days else None,
        "rework_rate": round(sum(r["rework"] for r in recs) / len(recs), 3) if recs else None,
        "delivered": len(dels),
        "delivered_per_month": round(len(dels) / months, 1),
    }


def fetch_flow(today):
    print("Jira: reading status histories for deliverables since", FETCH_FROM)
    hdr = jira_headers()
    me = http(f"{JIRA_SITE}/rest/api/3/myself", hdr)["accountId"]
    token, issues = None, []
    while True:
        body = {"jql": f"project = {PROJECT} AND issuetype in ({FLOW_TYPES}) AND created >= {FETCH_FROM}",
                "maxResults": 100, "fields": ["issuetype", "assignee"], "expand": "changelog"}
        if token:
            body["nextPageToken"] = token
        res = http(f"{JIRA_SITE}/rest/api/3/search/jql", hdr, body)
        issues.extend(res.get("issues", []))
        token = res.get("nextPageToken")
        if not token:
            break
    print(f"  {len(issues)} deliverables")
    flow_start = dt.date.fromisoformat(FLOW_START)
    recs, dels, short_n, rti_dates = [], [], 0, []
    for i in issues:
        d, short, rti, dlv = analyze_issue(i, me)
        short_n += short
        if rti:
            rti_dates.append(rti)
        if dlv and dlv >= flow_start:
            dels.append({"t": dlv, "mine": bool(d and d["known"] and d["mine"])})   # mine = I implemented it
        if d and d["known"] and d["t"] >= flow_start:
            recs.append(d)
    # "Ready to Implement" (queue time split out of Implement) arrived with the new workflow.
    # Use the 10th earliest use so a one-off pilot ticket does not set the boundary.
    rti_dates.sort()
    boundary = rti_dates[9] if len(rti_dates) >= 10 else None

    mine_recs = [r for r in recs if r["mine"]]
    if not mine_recs:
        return {"available": False}
    start = min(r["t"] for r in mine_recs).replace(day=1)   # first month I finished an implementation
    months_before = max((start - flow_start).days / 30.44, 0.1)
    months_after = max((today - start).days / 30.44, 0.1)

    def sel(rs, a, b, who=None):
        out = [r for r in rs if a <= r["t"] < b and (who is None or r["mine"] == who)]
        return out

    far = today + dt.timedelta(days=1)
    periods = {
        "before_team": block(sel(recs, flow_start, start), sel(dels, flow_start, start), months_before),
        "after_team": block(sel(recs, start, far), sel(dels, start, far), months_after),
        "after_others": block(sel(recs, start, far, False), sel(dels, start, far, False), months_after),
        "me": block(sel(recs, start, far, True), sel(dels, start, far, True), months_after),
    }

    # Same-workflow comparison within each era, since I joined.
    eras, saved_total = {}, 0.0
    if boundary:
        for name, (a, b) in {"old": (start, boundary), "new": (boundary, far)}.items():
            m_w = max((b - a).days / 30.44, 0.1)
            e = {"from": a.isoformat(), "to": b.isoformat(),
                 "team": block(sel(recs, a, b), sel(dels, a, b), m_w),
                 "me": block(sel(recs, a, b, True), sel(dels, a, b, True), m_w),
                 "others": block(sel(recs, a, b, False), sel(dels, a, b, False), m_w)}
            mm, om = e["me"]["median_days"], e["others"]["median_days"]
            e["days_faster_total"] = round((om - mm) * e["me"]["n"], 1) if mm is not None and om is not None else None
            if e["days_faster_total"] is not None:
                saved_total += e["days_faster_total"]
            eras[name] = e
    saved = {"total_days_vs_others": round(saved_total, 1)} if eras else {}

    # Monthly series: deliveries, and median Implement -> Test days for the whole team / me / everyone else.
    months, d = [], flow_start
    while d <= today:
        months.append(d.strftime("%Y-%m"))
        d = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    by_m = {m: {"dm": 0, "do": 0, "all": [], "me": [], "ot": []} for m in months}
    for x in dels:
        by_m[x["t"].strftime("%Y-%m")]["dm" if x["mine"] else "do"] += 1
    for r in recs:
        row = by_m[r["t"].strftime("%Y-%m")]
        row["all"].append(r["days"])
        row["me" if r["mine"] else "ot"].append(r["days"])
    rnd = lambda xs: round(median(xs), 2) if xs else None
    monthly = [{"month": m, "delivered_mine": v["dm"], "delivered_others": v["do"],
                "n_all": len(v["all"]), "median_all": rnd(v["all"]),
                "n_mine": len(v["me"]), "median_mine": rnd(v["me"]),
                "n_others": len(v["ot"]), "median_others": rnd(v["ot"])} for m, v in by_m.items()]

    print(f"  start month {start}; hand-offs before {periods['before_team']['n']}, after {periods['after_team']['n']} "
          f"(mine {periods['me']['n']}); delivered before {periods['before_team']['delivered']}, "
          f"after {periods['after_team']['delivered']} (mine {periods['me']['delivered']}); "
          f"ignored {short_n} sub-hour hand-offs")
    return {
        "available": True,
        "start": start.isoformat(),
        "window_start": FLOW_START,
        "workflow_change": boundary.isoformat() if boundary else None,
        "periods": periods,
        "eras": eras,
        "monthly": monthly,
        "time_saved_days": saved,
        "ignored_under_1h": short_n,
    }


def build():
    today = dt.date.today()
    j = fetch_jira(today)
    t = fetch_tempo(today, j.pop("assigned_ever_ids"))
    flow = fetch_flow(today)
    t["wrapped"]["ticket_companies"] = fetch_company_counts()
    data = {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "as_of": today.isoformat(),
        "person": t.pop("display_name"),
        "jira_site": JIRA_SITE,
        "project": PROJECT,
        "team": TEAM,
        "jira": j,
        "tempo": t,
        "flow": flow,
    }
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json"), "w") as fh:
        json.dump(data, fh, indent=2)
    print("Wrote data.json")
    return data


def main():
    data = build()
    m = data["jira"]
    print("\nSanity check:")
    print("  quarters:", {q: v for q, v in m["by_quarter"]["all"].items()})
    print("  totals:", m["totals"])
    print("  mine:", m["mine"])
    print("  non-estimate CDRs 2026:", m["non_est_total"], "| reported:", m["non_est_reported"],
          "| estimate sub-tasks:", m["est_total"], "| reported:", m["est_reported"])
    fl = data["flow"]
    if fl.get("available"):
        print("  flow start:", fl["start"])
        for k, v in fl["periods"].items():
            print("   ", k, v)
        print("  workflow change:", fl["workflow_change"])
        for k, v in fl["eras"].items():
            print("   era", k, v)
        print("  time saved (days):", fl["time_saved_days"])
    if "--serve" in sys.argv:
        import http.server
        import socketserver
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
        with socketserver.TCPServer(("127.0.0.1", 8000), http.server.SimpleHTTPRequestHandler) as srv:
            print("Serving http://localhost:8000  (Ctrl+C to stop)")
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
