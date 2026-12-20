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
TODAY = dt.date.today().isoformat()


# ---------- helpers ----------

def norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def clean(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def title_ok(title, cfg):
    t = (title or "").lower() + " "
    if not any(k in t for k in cfg["title_include"]):
        return False
    return not any(k in t for k in cfg["title_exclude"])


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

def collect_adzuna(cfg, errors):
    app_id = os.environ.get("ADZUNA_APP_ID")
    app_key = os.environ.get("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        errors.append("adzuna: ADZUNA_APP_ID / ADZUNA_APP_KEY not set")
        return []
    a = cfg["adzuna"]
    out = []
    for country in a["countries"]:
        queries = a["queries"].get(country, a["queries"]["default"])
        for q in queries:
            url = f"https://api.adzuna.com/v1/api/jobs/{country}/search/1"
            params = {
                "app_id": app_id,
                "app_key": app_key,
                "what": q,
                "max_days_old": a.get("max_days_old", 3),
                "results_per_page": a.get("results_per_page", 50),
                "sort_by": "date",
            }
            try:
                r = requests.get(url, params=params, headers=UA, timeout=30)
                r.raise_for_status()
                results = r.json().get("results", [])
            except Exception as e:  # noqa: BLE001
                errors.append(f"adzuna {country} '{q}': {e}")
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
                })
            time.sleep(a.get("pause_seconds", 1))
    return out


def collect_hh(cfg, errors):
    h = cfg.get("hh") or {}
    if not h.get("enabled"):
        return []
    out = []
    for q in h["queries"]:
        try:
            r = requests.get(
                "https://api.hh.ru/vacancies",
                params={"text": q, "area": h["area"], "period": h.get("period_days", 3),
                        "per_page": 50},
                headers={**UA, "HH-User-Agent": UA["User-Agent"]},
                timeout=30,
            )
            r.raise_for_status()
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
        for q in c["queries"]:
            offset = 0
            while offset < c.get("max_per_query", 60):
                body = {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": q}
                try:
                    r = requests.post(endpoint, json=body, headers=UA, timeout=30)
                    r.raise_for_status()
                    data = r.json()
                except Exception as e:  # noqa: BLE001
                    errors.append(f"workday {c['name']} '{q}': {e}")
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
                time.sleep(0.5)
    return out


def sitemap_urls(url, depth=2):
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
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
    new_items, stats = [], {}
    for it in raw:
        stats[it["source"]] = stats.get(it["source"], 0) + 1
        if not title_ok(it["title"], cfg):
            continue
        key = norm(it["company"]) + "|" + norm(it["title"])
        if it["id"] in seen["ids"] or key in seen["keys"]:
            continue
        if len(new_items) >= cap:
            break  # not marked as seen, so it is picked up on the next run
        it["first_seen"] = TODAY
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
        "attribution": "Includes listings from Adzuna (https://www.adzuna.com), company career sites and hh.kz.",
        "new_today": len(new_items),
        "raw_found_by_source": stats,
        "errors": errors,
        "items": items,
    }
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
    save_json(FEED_PATH, feed)
    save_json(SEEN_PATH, seen)
    print(f"new today: {feed['new_today']} | in feed: {len(feed['items'])} | errors: {len(feed['errors'])}")
    for e in feed["errors"]:
        print("  -", e)


if __name__ == "__main__":
    main()
