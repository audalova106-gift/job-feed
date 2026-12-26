#!/usr/bin/env python3
"""Collect vacancies and write a small public feed.

Sources (each one is optional and fails safely):
  - Adzuna API (needs free ADZUNA_APP_ID / ADZUNA_APP_KEY)
  - Workday career sites (public JSON endpoint, e.g. Novartis)
  - SuccessFactors-style career sites via /sitemap.xml (Chiesi, Recordati, ...)
  - hh.kz via the HeadHunter API (experimental)

Outputs:
  data/vacancies.json  - the feed that the Claude scheduled task reads
  data/seen.json       - state, so only NEW vacancies are published each day

The feed contains only: title, company, location, link, source, dates.
No job descriptions and no personal data.
"""
import datetime as dt
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urlparse

import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.json")
SEEN_PATH = os.path.join(ROOT, "data", "seen.json")
FEED_PATH = os.path.join(ROOT, "data", "vacancies.json")
UA = {"User-Agent": "job-feed/1.0 (personal job search)"}
BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}
TODAY = dt.date.today().isoformat()
RETRY_WAITS = (4, 10, 20)  # seconds between attempts on 429/5xx


def request_with_retry(method, url, **kw):
    """requests.get/post with a few polite retries on rate limits / temporary errors."""
    last = None
    for attempt in range(len(RETRY_WAITS) + 1):
        r = requests.request(method, url, **kw)
        if r.status_code not in (429, 500, 502, 503, 504):
            r.raise_for_status()
            return r
        last = r
        if attempt < len(RETRY_WAITS):
            wait = RETRY_WAITS[attempt]
            ra = r.headers.get("Retry-After", "") if hasattr(r, "headers") else ""
            if str(ra).isdigit():
                wait = min(int(ra), 60)
            time.sleep(wait)
    last.raise_for_status()
    return last


# ---------- helpers ----------

def norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def clean(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def senior_exempt(title, cfg, country=""):
    """True when a title is a 'Medical Manager'-type post in a country where we let it through."""
    ex = cfg.get("manager_exempt") or {}
    t = (title or "").lower()
    return bool(country) and country.upper() in [c.upper() for c in ex.get("countries", [])] \
        and any(p in t for p in ex.get("phrases", []))


def title_ok(title, cfg, country=""):
    t = (title or "").lower() + " "
    if not any(k in t for k in cfg["title_include"]):
        return False
    excl = cfg["title_exclude"]
    if senior_exempt(title, cfg, country):
        excl = [k for k in excl if k != "manager"]   # still excludes senior, head of, lead, director
    return not any(k in t for k in excl)


def location_ok(text, cfg):
    t = (text or "").lower()
    return any(k in t for k in cfg["location_allow"])


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")


# ---------- sources ----------

def adzuna_params(search):
    """Map one search definition to Adzuna's keyword parameters."""
    p = {}
    for src, dst in (("phrase", "what_phrase"), ("or", "what_or"),
                     ("and", "what_and"), ("what", "what")):
        if search.get(src):
            p[dst] = search[src]
    return p


def tier_due(tier):
    n = max(1, int(tier.get("every_days", 1)))
    return dt.date.today().toordinal() % n == int(tier.get("offset", 0))


def collect_adzuna(cfg, errors):
    app_id = os.environ.get("ADZUNA_APP_ID")
    app_key = os.environ.get("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        errors.append("adzuna: ADZUNA_APP_ID / ADZUNA_APP_KEY not set")
        return []
    a = cfg["adzuna"]
    force = os.environ.get("FORCE_ALL_TIERS") == "1"
    out = []
    counts = collect_adzuna.counts = []
    failures = 0
    for tier in a["tiers"]:
        if not (force or tier_due(tier)):
            continue
        days_old = tier.get("max_days_old", int(tier.get("every_days", 1)) + 2)
        override = os.environ.get("ADZUNA_DAYS", "").strip()
        if override.isdigit() and int(override) > 0:
            days_old = int(override)
        for country in tier["countries"]:
            for s in tier["searches"]:
                if failures >= 5:
                    errors.append("adzuna: stopped early after 5 failures in a row (rate limit or "
                                  "outage); remaining searches skipped until the next run")
                    return out
                url = f"https://api.adzuna.com/v1/api/jobs/{country}/search/1"
                params = {
                    "app_id": app_id,
                    "app_key": app_key,
                    "max_days_old": days_old,
                    "results_per_page": a.get("results_per_page", 50),
                    "sort_by": "date",
                    **adzuna_params(s),
                }
                label = s.get("label") or s.get("phrase") or s.get("what") or "?"
                try:
                    r = request_with_retry("GET", url, params=params, headers=UA, timeout=30)
                    results = r.json().get("results", [])
                    failures = 0
                    counts.append((country, label, len(results)))
                except Exception as e:  # noqa: BLE001
                    failures += 1
                    counts.append((country, label, "ERR"))
                    errors.append(f"adzuna {country} '{label}': {str(e)[:120]}")
                    time.sleep(a.get("pause_seconds", 3))
                    continue
                for j in results:
                    out.append({
                        "id": f"adzuna:{j.get('id')}",
                        "title": clean(j.get("title")),
                        "company": clean((j.get("company") or {}).get("display_name")),
                        "location": clean((j.get("location") or {}).get("display_name")),
                        "country": country.upper(),
                        "url": j.get("redirect_url", ""),
                        "posted": (j.get("created") or "")[:10],
                        "source": "Adzuna",
                        "snippet": clean(j.get("description"))[:300],
                        "matched": [label],
                    })
                time.sleep(a.get("pause_seconds", 3))
    return out


def collect_hh(cfg, errors):
    h = cfg.get("hh") or {}
    if not h.get("enabled"):
        return []
    out = []
    for q in h["queries"]:
        try:
            r = request_with_retry(
                "GET", "https://api.hh.ru/vacancies",
                params={"text": q, "area": h["area"], "period": h.get("period_days", 3),
                        "per_page": 50},
                headers={**UA, "HH-User-Agent": UA["User-Agent"]},
                timeout=30,
            )
            items = r.json().get("items", [])
        except Exception as e:  # noqa: BLE001
            errors.append(f"hh.kz '{q}': {e}")
            continue
        for j in items:
            out.append({
                "id": f"hh:{j.get('id')}",
                "title": clean(j.get("name")),
                "company": clean((j.get("employer") or {}).get("name")),
                "location": clean((j.get("area") or {}).get("name")),
                "country": "KZ",
                "url": j.get("alternate_url", ""),
                "posted": (j.get("published_at") or "")[:10],
                "source": "hh.kz",
            })
        time.sleep(1)
    return out


def collect_workday(cfg, errors):
    out = []
    for c in cfg.get("workday", []):
        if not c.get("enabled", True):
            continue
        endpoint = f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}/jobs"
        headers = {**BROWSER_HEADERS, "Content-Type": "application/json",
                   "Origin": f"https://{c['host']}",
                   "Referer": f"https://{c['host']}/en-US/{c['site']}"}
        failed = False
        for q in c["queries"]:
            if failed:
                break
            offset = 0
            while offset < c.get("max_per_query", 60):
                body = {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": q}
                try:
                    r = request_with_retry("POST", endpoint, json=body, headers=headers, timeout=30)
                    data = r.json()
                except Exception as e:  # noqa: BLE001
                    errors.append(f"workday {c['name']} '{q}': {str(e)[:120]} "
                                  f"(skipping the rest of {c['name']} for this run)")
                    failed = True
                    break
                postings = data.get("jobPostings", [])
                if not postings:
                    break
                for p in postings:
                    path = p.get("externalPath", "")
                    loc = p.get("locationsText", "")
                    if not location_ok(f"{loc} {path}", cfg):
                        continue
                    out.append({
                        "id": f"{c['name'].lower()}:{path}",
                        "title": clean(p.get("title")),
                        "company": c["name"],
                        "location": clean(loc),
                        "country": "",
                        "url": f"https://{c['host']}/en-US/{c['site']}{path}",
                        "posted": clean(p.get("postedOn")),
                        "source": f"{c['name']} careers",
                    })
                offset += 20
                if offset >= data.get("total", 0):
                    break
                time.sleep(2)
    return out


def sitemap_urls(url, depth=2):
    r = request_with_retry("GET", url, headers=UA, timeout=30)
    root = ET.fromstring(r.content)
    locs = [e.text.strip() for e in root.iter() if e.tag.split("}")[-1] == "loc" and e.text]
    if root.tag.split("}")[-1] == "sitemapindex" and depth > 0:
        out = []
        for loc in locs:
            try:
                out += sitemap_urls(loc, depth - 1)
            except Exception:  # noqa: BLE001
                pass
        return out
    return locs


def collect_sitemap(cfg, errors):
    out = []
    for c in cfg.get("sitemap", []):
        if not c.get("enabled", True):
            continue
        try:
            urls = sitemap_urls(c["base"].rstrip("/") + "/sitemap.xml")
        except Exception as e:  # noqa: BLE001
            errors.append(f"sitemap {c['name']}: {e}")
            continue
        found = 0
        for u in urls:
            m = re.search(r"/job/([^/]+)/(\d+)/?$", urlparse(u).path)
            if not m:
                continue
            title = clean(re.sub(r"[-_]+", " ", unquote(m.group(1))))
            if not location_ok(title, cfg):
                continue
            found += 1
            out.append({
                "id": f"{c['name'].lower()}:{m.group(2)}",
                "title": title,  # slug usually looks like "<City> <Job title> ..."
                "company": c["name"],
                "location": "",
                "country": "",
                "url": u,
                "posted": "",
                "source": f"{c['name']} careers",
            })
        if found == 0:
            errors.append(f"sitemap {c['name']}: no job URLs found (site may not expose /sitemap.xml)")
    return out


# ---------- main ----------

def run(cfg, seen, previous_feed):
    errors, raw = [], []
    for fn in (collect_workday, collect_sitemap, collect_adzuna, collect_hh):
        try:
            raw += fn(cfg, errors)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{fn.__name__}: {e}")

    cap = cfg.get("max_new_per_run", 150)
    stats, rejected, relevant, label_keys = {}, {}, [], {}
    for it in raw:
        stats[it["source"]] = stats.get(it["source"], 0) + 1
        if not title_ok(it["title"], cfg, it.get("country", "")):
            rejected.setdefault(it["source"], []).append(it["title"])
            continue
        if senior_exempt(it["title"], cfg, it.get("country", "")):
            it["senior_title"] = True
        key = norm(it["company"]) + "|" + norm(it["title"])
        relevant.append((it, key))
        for lab in it.get("matched", []):
            label_keys.setdefault(lab, set()).add(key)

    # which searches found which vacancy (same company + same title = same vacancy)
    matched_by_key = {}
    for lab, keys in label_keys.items():
        for k in keys:
            matched_by_key.setdefault(k, set()).add(lab)
    overlap = {"searches": {}, "unique_vacancies": len(matched_by_key),
               "found_by_one_search": sum(1 for v in matched_by_key.values() if len(v) == 1),
               "found_by_2plus_searches": sum(1 for v in matched_by_key.values() if len(v) > 1)}
    for lab, keys in label_keys.items():
        only = sum(1 for k in keys if len(matched_by_key[k]) == 1)
        overlap["searches"][lab] = {"total": len(keys), "only_this_search": only,
                                    "shared_with_others": len(keys) - only}
    run.last_overlap = overlap

    new_items = []
    for it, key in relevant:
        if it["id"] in seen["ids"] or key in seen["keys"]:
            continue
        if len(new_items) >= cap:
            break  # not marked as seen, so it is picked up on the next run
        it["first_seen"] = TODAY
        if key in matched_by_key:
            it["matched"] = sorted(matched_by_key[key])
        else:
            it.pop("matched", None)
        seen["ids"][it["id"]] = TODAY
        seen["keys"][key] = TODAY
        new_items.append(it)

    cutoff = (dt.date.today() - dt.timedelta(days=cfg.get("keep_days", 7))).isoformat()
    merged = {i["id"]: i for i in previous_feed.get("items", []) if i.get("first_seen", "") >= cutoff}
    for i in new_items:
        merged[i["id"]] = i
    items = sorted(merged.values(), key=lambda i: i["first_seen"], reverse=True)

    feed = {
        "generated": TODAY,
        "attribution": "Jobs by Adzuna (https://www.adzuna.com). Also includes listings from company career sites.",
        "new_today": len(new_items),
        "raw_found_by_source": stats,
        "errors": errors,
        "items": items,
    }
    feed["_rejected_by_title"] = {k: len(v) for k, v in rejected.items()}
    run.last_rejected = rejected  # printed in the log, not published
    return feed, seen


def main():
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        sys.exit("config.json missing or invalid")
    seen = load_json(SEEN_PATH, {"ids": {}, "keys": {}})
    seen.setdefault("ids", {})
    seen.setdefault("keys", {})
    previous_feed = load_json(FEED_PATH, {"items": []})
    feed, seen = run(cfg, seen, previous_feed)
    rejected = getattr(run, "last_rejected", {})
    feed.pop("_rejected_by_title", None)
    dry = os.environ.get("DRY_RUN") == "1"
    if dry:
        print("DRY RUN: nothing is saved, the feed is not changed")
    else:
        save_json(FEED_PATH, feed)
        save_json(SEEN_PATH, seen)
    print(f"new today: {feed['new_today']} | in feed: {len(feed['items'])} | errors: {len(feed['errors'])}")
    print("found by source:", feed["raw_found_by_source"])
    counts = getattr(collect_adzuna, "counts", [])
    if counts:
        print("adzuna results per search (country | search | n):")
        for c in counts:
            print(f"     {c[0]} | {c[1]} | {c[2]}")
    ov = getattr(run, "last_overlap", None)
    if ov and ov["searches"]:
        print(f"OVERLAP between searches (after title filter): {ov['unique_vacancies']} distinct vacancies; "
              f"{ov['found_by_one_search']} found by one search only, "
              f"{ov['found_by_2plus_searches']} found by 2 or more")
        print("     search | total | only this search | also found by others")
        for lab, v in sorted(ov["searches"].items(), key=lambda x: -x[1]["total"]):
            print(f"     {lab} | {v['total']} | {v['only_this_search']} | {v['shared_with_others']}")
    for src, titles in rejected.items():
        print(f"rejected by title filter - {src}: {len(titles)}; examples:")
        for t in titles[:8]:
            print("     *", t[:90])
    for e in feed["errors"]:
        print("  -", e)


if __name__ == "__main__":
    main()
