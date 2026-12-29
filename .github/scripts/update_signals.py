"""Daily job for the Silver Thesis Tracker.

Collects the thesis signals, appends them to data/signals.json (which the site reads),
and opens a GitHub issue when a signal crosses its trigger level, so GitHub emails you.

Sources (all free, no keys):
  - Hyperliquid public API: silver and gold perps on the "xyz" dex
  - Frankfurter API (ECB reference rates): dollar index computed with the ICE DXY formula
  - FRED CSV download: DFII10 (10-year inflation-adjusted Treasury yield), with the
    US Treasury's daily real yield curve CSV as a fallback
  - iShares SLV fund page: "Ounces in Trust"
"""
import csv
import io
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data", "signals.json")
CONFIG = os.path.join(ROOT, "data", "config.json")
UA = {"User-Agent": "Mozilla/5.0 (compatible; perp-simulator-tracker/1.0)"}


def http(url, body=None, headers=None, timeout=30):
    h = dict(UA)
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def hyperliquid_prices():
    meta, ctxs = json.loads(http("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs", "dex": "xyz"}))
    out = {}
    wanted = {"silver": ["SILVER"], "gold": ["GOLD"]}
    names = [str(u["name"]).split(":")[-1].upper() for u in meta["universe"]]
    for key, options in wanted.items():
        for opt in options:
            if opt in names:
                px = float(ctxs[names.index(opt)]["markPx"])
                out[key] = px
                out[key + "_ticker"] = meta["universe"][names.index(opt)]["name"]
                break
    return out


def hyperliquid_change30(coin):
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    rows = json.loads(http("https://api.hyperliquid.xyz/info", {"type": "candleSnapshot", "req": {
        "coin": coin, "interval": "1d", "startTime": now - 40 * 86400000, "endTime": now}}))
    closes = [(c["t"], float(c["c"])) for c in rows]
    if not closes:
        raise ValueError("no daily candles yet")
    base = [c for t, c in closes if t <= now - 30 * 86400000] or [closes[0][1]]
    return round((closes[-1][1] / base[-1] - 1) * 100, 2)


def fx_dollar_index():
    """ICE dollar index formula on ECB reference rates (Frankfurter API, no key). Returns (date, level, change30)."""
    end = datetime.now(timezone.utc).date()
    start = end.fromordinal(end.toordinal() - 45)
    q = f"{start.isoformat()}..{end.isoformat()}?from=USD&to=EUR,JPY,GBP,CAD,SEK,CHF"
    last_err = None
    for base in ("https://api.frankfurter.dev/v1/", "https://api.frankfurter.app/"):
        try:
            rates = json.loads(http(base + q, timeout=30))["rates"]
            break
        except Exception as e:
            last_err = e
    else:
        raise last_err

    def dxy(r):
        return (50.14348112 * (1 / r["EUR"]) ** -0.576 * r["JPY"] ** 0.136 * (1 / r["GBP"]) ** -0.119
                * r["CAD"] ** 0.091 * r["SEK"] ** 0.042 * r["CHF"] ** 0.036)

    days = sorted(rates)
    latest = days[-1]
    cutoff = end.fromordinal(datetime.fromisoformat(latest).date().toordinal() - 30).isoformat()
    base_day = [d for d in days if d <= cutoff][-1] if any(d <= cutoff for d in days) else days[0]
    lvl, old = dxy(rates[latest]), dxy(rates[base_day])
    return latest, round(lvl, 2), round((lvl / old - 1) * 100, 2)


MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july",
                                       "august", "september", "october", "november", "december"], 1)}


def fed_policy():
    """Current target range and last change (New York Fed EFFR API), next FOMC meeting (Fed calendar page)."""
    out = {}
    start = (datetime.now(timezone.utc).replace(year=datetime.now(timezone.utc).year - 3)).strftime("%Y-%m-%d")
    data = json.loads(http(f"https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json?startDate={start}", timeout=60))
    rates = sorted(data.get("refRates", []), key=lambda r: r["effectiveDate"])
    rates = [r for r in rates if r.get("targetRateTo") is not None]
    if rates:
        cur = rates[-1]
        out.update(lower=cur["targetRateFrom"], upper=cur["targetRateTo"], effr=cur.get("percentRate"), as_of=cur["effectiveDate"])
        for prev, nxt in zip(reversed(rates[:-1]), reversed(rates[1:])):
            if (prev["targetRateFrom"], prev["targetRateTo"]) != (nxt["targetRateFrom"], nxt["targetRateTo"]):
                out["last_change"] = {
                    "date": nxt["effectiveDate"],
                    "from": [prev["targetRateFrom"], prev["targetRateTo"]],
                    "to": [nxt["targetRateFrom"], nxt["targetRateTo"]],
                    "bps": round((nxt["targetRateTo"] - prev["targetRateTo"]) * 100),
                }
                break
    try:
        out["next_meeting"] = next_fomc()
    except Exception as e:
        out["next_meeting_error"] = str(e)[:200]
    return out


def next_fomc():
    html = http("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm", timeout=60)
    today = datetime.now(timezone.utc).date()
    for year in (today.year, today.year + 1):
        i = html.find(f"{year} FOMC Meetings")
        if i < 0:
            continue
        j = html.find("FOMC Meetings", i + 20)
        sec = html[i:j if j > 0 else i + 40000]
        months = re.findall(r"fomc-meeting__month[^>]*>\s*<strong>([^<]+)</strong>", sec)
        days = re.findall(r"fomc-meeting__date[^>]*>([^<]+)<", sec)
        for mo, dy in zip(months, days):
            mo_end = mo.strip().split("/")[-1].strip().lower()
            dy_clean = re.sub(r"[^0-9-]", "", dy)
            if mo_end not in MONTHS or not dy_clean:
                continue
            end_day = int(dy_clean.split("-")[-1])
            end = datetime(year, MONTHS[mo_end], end_day).date()
            if end >= today:
                return {"label": f"{mo.strip()} {dy.strip().rstrip('*').strip()}, {year}", "date": end.isoformat()}
    raise ValueError("no upcoming meeting found on the Fed calendar page")


def fred_real_yield():
    text = http("https://fred.stlouisfed.org/graph/fredgraph.csv?id=DFII10", timeout=20)
    rows = [r for r in csv.reader(io.StringIO(text))][1:]
    vals = [(d, float(v)) for d, v in rows if v not in ("", ".")]
    return vals[-1] if vals else (None, None)


def treasury_real_yield():
    """Fallback: US Treasury daily par real yield curve, 10-year column (no key)."""
    month = datetime.now(timezone.utc).strftime("%Y%m")
    url = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/"
           f"all/{month}?type=daily_treasury_real_yield_curve&field_tdr_date_value_month={month}")
    rows = list(csv.DictReader(io.StringIO(http(url))))
    for r in rows:  # newest first
        v = r.get("10 YR")
        if v not in (None, "", "N/A"):
            d = datetime.strptime(r["Date"], "%m/%d/%Y").strftime("%Y-%m-%d")
            return d, float(v)
    return None, None


def slv_ounces():
    """SLV 'Ounces in Trust' from the iShares fund page. Raises with a reason if it can't be read."""
    html = http("https://www.ishares.com/us/products/239855/ishares-silver-trust-fund", timeout=60)
    num = re.compile(r"(\d{1,3}(?:,\d{3}){2,}(?:\.\d+)?)")
    snippets = []
    for m in re.finditer(r"Ounces in Trust", html, re.I):
        window = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html[m.end():m.end() + 800]))
        n = num.search(window[:200])
        if n:
            v = float(n.group(1).replace(",", ""))
            if 1e8 < v < 5e9:  # SLV holds hundreds of millions of ounces
                return v
        snippets.append(window[:120])
    raise ValueError(f"no ounces figure found; nearby text: {snippets[:6]!r}")


SLV_XLS = ("https://www.ishares.com/us/products/239855/ishares-silver-trust-fund/1467271812596.ajax"
           "?fileType=xls&fileName=iShares-Silver-Trust_fund&dataType=fund")


def slv_probe():
    """Temporary: look for daily flows data embedded in the iShares page."""
    out = []
    page = http("https://www.ishares.com/us/products/239855/ishares-silver-trust-fund", timeout=60)
    keys = sorted(set(k for k in re.findall(r"&quot;([A-Za-z]*[Ff]low[A-Za-z]*)&quot;", page)))[:40]
    out.append("flow keys=" + ",".join(keys))
    for key in ("fundFlows", "dailyFlows", "netFlows", "flowsChart", "chartData", "performanceChart", ".ajax"):
        idxs = [m.start() for m in re.finditer(re.escape(key), page)][:2]
        out.append(f"{key}: " + " || ".join(repr(re.sub(r"\s+", " ", page[max(0, i - 60):i + 200])) for i in idxs))
    return " ## ".join(out)


def side(cfg, value):
    if value is None:
        return None
    good = value < cfg["trigger"] if cfg["good"] == "below" else value > cfg["trigger"]
    return "good" if good else "bad"


def gh_issue(title, body):
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("No GitHub token; would open issue:", title)
        return
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/issues",
        data=json.dumps({"title": title, "body": body, "labels": ["signal-alert"]}).encode(),
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", **UA},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        print("Opened issue", json.loads(r.read())["html_url"])


def main():
    config = json.load(open(CONFIG))["signals"]
    store = json.load(open(DATA)) if os.path.exists(DATA) else {"history": [], "states": {}}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    row = {"date": today}
    errors = []

    try:
        row.update(hyperliquid_prices())
    except Exception as e:  # keep going with the other sources
        errors.append(f"hyperliquid: {e}")
    try:
        d, lvl, ch = fx_dollar_index()
        row["dxy_index"], row["dxy_index_date"], row["dxy_index_change30"] = lvl, d, ch
    except Exception as e:
        errors.append(f"dxy from fx: {e}")
    try:
        store["fed"] = fed_policy()
    except Exception as e:
        errors.append(f"fed: {e}")
    for name, fn in (("fred", fred_real_yield), ("treasury", treasury_real_yield)):
        try:
            d, v = fn()
            if v is not None:
                row["real_yield"], row["real_yield_date"], row["real_yield_source"] = v, d, name
                break
        except Exception as e:
            errors.append(f"{name}: {e}")
    try:
        row["slv_ounces"] = slv_ounces()
    except Exception as e:
        errors.append(f"slv: {e}")

    try:
        errors.append("slv probe: " + slv_probe())
    except Exception as e:
        errors.append(f"slv probe failed: {e}")
    hist = [h for h in store.get("history", []) if h.get("date") != today]
    # 30-day change in SLV ounces, from our own history
    past = [h for h in hist if h.get("slv_ounces") and (datetime.fromisoformat(today) - datetime.fromisoformat(h["date"])).days >= 28]
    if row.get("slv_ounces") and past:
        base = past[-1]["slv_ounces"]
        row["slv_flow"] = round((row["slv_ounces"] / base - 1) * 100, 2)
    hist.append(row)
    store["history"] = hist[-400:]
    store["updated"] = datetime.now(timezone.utc).isoformat(timespec="minutes")
    store["errors"] = errors

    # Alerts: open an issue when a signal moves to the other side of its trigger
    states = store.get("states", {})
    crossed = []
    for key, cfg in config.items():
        s = side(cfg, row.get(key))
        if s is None:
            continue
        if key in states and states[key] != s:
            crossed.append((key, cfg, s))
        states[key] = s
    store["states"] = states
    json.dump(store, open(DATA, "w"), indent=1)

    for key, cfg, s in crossed:
        v = row[key]
        verdict = "now SUPPORTS your silver thesis" if s == "good" else "has turned AGAINST your silver thesis"
        gh_issue(
            f"{cfg['label']} {verdict} ({v:g}{cfg['unit']} vs trigger {cfg['trigger']:g}{cfg['unit']})",
            f"{cfg['label']} is {v:g}{cfg['unit']} on {today}. Your trigger is {cfg['good']} "
            f"{cfg['trigger']:g}{cfg['unit']}.\n\nOpen the tracker: https://juangilnaranjo.github.io/perp-simulator/\n\n"
            "This is an automatic alert from the daily tracker job. Close this issue once you've read it. Not financial advice.",
        )

    print(json.dumps(row, indent=1))
    if errors:
        print("Errors:", errors, file=sys.stderr)


if __name__ == "__main__":
    main()
