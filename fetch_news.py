#!/usr/bin/env python3
"""
Macro Desk fetcher.

Pulls the RSS feeds in feeds.json, tags each story by topic, groups the same
story reported by different outlets, and writes data.js for index.html.

    python fetch_news.py          # live run
    python fetch_news.py --demo   # build data.js from demo_items.json (no internet)
"""
import argparse
import calendar
import concurrent.futures as cf
import gzip
import hashlib
import html
import json
import re
import sys
import time
import urllib.request
from html.parser import HTMLParser
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).parent
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
    "Accept-Language": "en-IN,en;q=0.9",
}
TIMEOUT = 15
MAX_ITEMS = 700
MIN_WORDS = 50          # target minimum summary length
MAX_WORDS = 85          # hard cap so rows stay readable
CACHE_FILE = HERE / "article_cache.json"
CACHE_DAYS = 7
RETRY_FAILED_HOURS = 24

# ---------------------------------------------------------------------------
# Topic rules. Edit freely: this is the whole "brain" of the tagging.
# A title hit is worth 2 points, a summary hit 1 (max 2). A topic needs >= 2.
# ---------------------------------------------------------------------------
CATEGORIES = {
    "markets": [
        "sensex", "nifty", "stock market", "stocks", "shares", "equity", "equities",
        "bond yield", "bond yields", "ipo", "fii", "fpi", "dii", "s&p 500", "nasdaq",
        "dow jones", "wall street", "rally", "sell-off", "selloff", "bse", "nse",
        "mutual fund", "rupee", "dollar index", "forex", "hang seng", "nikkei", "ftse",
        "gift nifty", "grey market",
    ],
    "india-economy": [
        "gdp", "inflation", "cpi", "wpi", "iip", "pmi", "gst", "fiscal deficit",
        "current account", "unemployment", "msme", "rural demand", "union budget",
        "economic survey", "niti aayog", "finance ministry", "sitharaman",
        "indian economy", "manufacturing output", "borrowing",
    ],
    "policy": [
        "rbi", "reserve bank", "repo rate", "rate cut", "rate cuts", "rate hike",
        "monetary policy", "fed", "federal reserve", "ecb", "bank of england",
        "bank of japan", "central bank", "sebi", "interest rate", "interest rates",
        "imf", "world bank", "powell", "liquidity", "regulator", "stimulus",
    ],
    "geopolitics": [
        "sanctions", "diplomatic", "diplomats", "summit", "nato", "brics", "g20", "g7",
        "united nations", "security council", "quad", "treaty", "foreign minister",
        "foreign policy", "bilateral", "embassy", "taiwan", "south china sea",
        "indo-pacific", "tension", "tensions", "alliance", "geopolitical",
    ],
    "war": [
        "war", "missile", "missiles", "airstrike", "airstrikes", "troops", "ceasefire",
        "invasion", "military", "drone attack", "drone strike", "hamas", "hezbollah",
        "gaza", "ukraine", "russia", "israel", "iran", "houthi", "houthis", "offensive",
        "casualties", "defence", "army", "navy", "naval", "war-risk",
    ],
    "trade": [
        "tariff", "tariffs", "export", "exports", "exporters", "import", "imports",
        "importers", "trade deal", "trade war", "trade talks", "free trade", "fta",
        "supply chain", "supply chains", "shipping", "freight", "container", "port",
        "ports", "customs", "wto", "trade deficit", "trade surplus", "red sea",
        "logistics", "anti-dumping", "duties", "trade partners",
    ],
    "energy": [
        "crude", "oil", "oil prices", "brent", "opec", "natural gas", "lng", "gold",
        "silver", "copper", "commodity", "commodities", "coal", "renewable", "solar",
        "petrol", "diesel", "wheat", "fertiliser", "fertilizer",
    ],
    "politics": [
        "election", "elections", "parliament", "lok sabha", "rajya sabha", "bjp",
        "congress party", "chief minister", "prime minister", "opposition", "poll",
        "polls", "vote", "voters", "senate", "white house", "trump", "modi", "cabinet",
        "campaign",
    ],
    "companies": [
        "earnings", "quarterly results", "q1", "q2", "q3", "q4", "profit", "revenue",
        "merger", "acquisition", "takeover", "ceo", "layoffs", "startup", "funding",
        "stake", "buyout", "dividend",
    ],
}


def _compile(words):
    alts = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.compile(r"(?<![\w])(?:" + alts + r")(?![\w])", re.I)


CATEGORY_RX = {cid: _compile(words) for cid, words in CATEGORIES.items()}
INDIA_RX = _compile([
    "india", "indian", "rbi", "sensex", "nifty", "rupee", "modi", "delhi", "mumbai",
    "sebi", "bse", "nse", "lok sabha", "adani", "ambani", "tata", "reliance",
    "infosys", "make in india", "new delhi", "bengaluru",
])

STOPWORDS = set(
    "the a an and or of to in on for at by with from as is are was were be been it its "
    "this that these those after before over amid into than has have had will would "
    "says said say new more most up down out us not no but can could may might".split()
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def clean(text):
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def truncate(text, n=240):
    if len(text) <= n:
        return text
    cut = text[:n].rsplit(" ", 1)[0].rstrip(",;:.-")
    return cut + "…"


def tag(title, summary, hint=None):
    scores = {}
    for cid, rx in CATEGORY_RX.items():
        score = 2 * len(rx.findall(title)) + min(len(rx.findall(summary)), 2)
        if score >= 2:
            scores[cid] = score
    tags = [c for c, _ in sorted(scores.items(), key=lambda kv: -kv[1])][:3]
    if not tags:
        tags = [hint] if hint else ["other"]
    return tags


def tokens(title):
    words = re.findall(r"[a-z0-9&]+", title.lower())
    return {w for w in words if len(w) > 2 and w not in STOPWORDS}


def norm_link(url):
    return re.sub(r"[?#].*$", "", url).rstrip("/").lower()


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
def fetch_feed(feed):
    import feedparser  # imported here so --demo works without it

    req = urllib.request.Request(feed["url"], headers=HEADERS)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        raw = resp.read()
    if raw.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")):
        raise ValueError("got a web page instead of a feed (site blocks scripts or URL moved)")
    parsed = feedparser.parse(raw)
    if not parsed.entries:
        raise ValueError("no entries (feed empty or URL moved)")

    now = datetime.now(timezone.utc)
    out = []
    for e in parsed.entries:
        title = clean(e.get("title", ""))
        link = (e.get("link") or "").strip()
        if not title or not link.startswith("http"):
            continue
        ts = e.get("published_parsed") or e.get("updated_parsed")
        when = datetime.fromtimestamp(calendar.timegm(ts), timezone.utc) if ts else now
        when = min(when, now)
        summary = clean(e.get("summary") or e.get("description") or "")
        for c in e.get("content") or []:
            body = clean(c.get("value", ""))
            if len(body) > len(summary):
                summary = body
        out.append({
            "title": title, "summary": truncate(summary, 3000), "link": link,
            "source": feed["source"], "region": feed["region"],
            "hint": feed.get("hint"), "published": when,
        })
    return out


def fetch_all(feeds):
    entries, ok, failed = [], [], []
    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(fetch_feed, f): f for f in feeds}
        for fut in cf.as_completed(futures):
            f = futures[fut]
            try:
                items = fut.result()
                entries.extend(items)
                ok.append({"name": f["name"], "count": len(items)})
                print(f"  ok    {f['name']:<28} {len(items):>3} items")
            except Exception as exc:  # one bad feed must never kill the run
                failed.append({"name": f["name"], "error": str(exc)[:120]})
                print(f"  FAIL  {f['name']:<28} {str(exc)[:70]}")
    return entries, ok, failed


def load_demo():
    now = datetime.now(timezone.utc)
    rows = json.loads((HERE / "demo_items.json").read_text(encoding="utf-8"))
    entries = []
    for i, r in enumerate(rows):
        entries.append({
            "title": r["title"], "summary": r.get("summary", ""),
            "link": f"https://example.com/demo/{i}", "source": r["source"],
            "region": r["region"], "hint": r.get("hint"),
            "published": now - timedelta(minutes=r["minutes_ago"]),
        })
    return entries


# ---------------------------------------------------------------------------
# Summaries: at least ~50 words per story
#   1. use the feed's own text if it is long enough
#   2. otherwise open the article page and take its opening sentences
# This is an extract of the article's lead, not an AI-written summary.
# ---------------------------------------------------------------------------
BOILERPLATE = re.compile(
    r"(subscribe|also read|read more|read also|follow us|click here|sign up|download the app|"
    r"copyright|all rights reserved|appeared first on|continue reading|advertisement|"
    r"updated\s*:|published\s*:|first published|newsletter|whatsapp|telegram channel)", re.I)


def word_count(text):
    return len(text.split())


def lead_summary(text, title="", lo=MIN_WORDS, hi=MAX_WORDS):
    """First clean sentences of `text`, stopping once we have `lo` words (cap `hi`)."""
    text = clean(text)
    sentences = re.split(r"(?<=[.!?])[\"”’']?\s+(?=[A-Z0-9\"“‘'(])", text)
    stem = title.lower()[:50]
    out, n = [], 0
    for sent in sentences:
        sent = sent.strip()
        if word_count(sent) < 5 or BOILERPLATE.search(sent) or (stem and sent.lower().startswith(stem)):
            continue
        out.append(sent)
        n += word_count(sent)
        if n >= lo:
            break
    result = " ".join(out)
    words = result.split()
    if len(words) > hi:
        result = " ".join(words[:hi]).rstrip(",;:-") + "…"
    return result


class _PageParser(HTMLParser):
    """Stdlib-only article text finder: JSON-LD body, <article> paragraphs, any paragraphs."""
    SKIP = {"nav", "footer", "aside", "form", "noscript", "svg", "iframe", "button"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = self.art = 0
        self.in_script = self.in_ld = self.in_p = False
        self.ld, self.buf, self.paras, self.art_paras, self.meta = [], [], [], [], ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key in ("og:description", "description", "twitter:description") and not self.meta:
                self.meta = a.get("content") or ""
        elif tag == "script":
            self.in_script = True
            self.in_ld = "ld+json" in (a.get("type") or "")
            if self.in_ld:
                self.ld.append("")
        elif tag in self.SKIP:
            self.skip += 1
        elif tag == "article":
            self.art += 1
        elif tag == "p" and not self.skip:
            self.in_p, self.buf = True, []

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = self.in_ld = False
        elif tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag == "article":
            self.art = max(0, self.art - 1)
        elif tag == "p" and self.in_p:
            self.in_p = False
            text = re.sub(r"\s+", " ", "".join(self.buf)).strip()
            if len(text) > 40:
                self.paras.append(text)
                if self.art:
                    self.art_paras.append(text)

    def handle_data(self, data):
        if self.in_script:
            if self.in_ld:
                self.ld[-1] += data
        elif self.in_p and not self.skip:
            self.buf.append(data)


def _ld_article_body(blocks):
    def walk(obj):
        if isinstance(obj, dict):
            body = obj.get("articleBody")
            if isinstance(body, str) and len(body) > 200:
                yield body
            for v in obj.values():
                yield from walk(v)
        elif isinstance(obj, list):
            for v in obj:
                yield from walk(v)
    for raw in blocks:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for body in walk(data):
            return body
    return ""


def extract_article_text(page_html):
    parser = _PageParser()
    try:
        parser.feed(page_html)
    except Exception:
        pass  # broken HTML: use whatever was collected so far
    body = clean(_ld_article_body(parser.ld)) or " ".join(parser.art_paras[:10]) or " ".join(parser.paras[:10])
    meta = clean(parser.meta)
    if word_count(body) < MIN_WORDS and meta:
        body = meta + " " + body
    return body


def fetch_html(url):
    req = urllib.request.Request(url, headers={**HEADERS, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read(2_000_000)
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        charset = resp.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def load_cache():
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cutoff = time.time() - CACHE_DAYS * 86400
    return {k: v for k, v in data.items() if v.get("t", 0) >= cutoff}


def page_summary(item, cache):
    """Try the story's own page, then up to 2 other outlets' pages for the same story."""
    best = ""
    links = [item["link"]] + [a["link"] for a in item["also"][:2]]
    for link in links:
        entry = cache.get(link)
        fresh_fail = entry and not entry["s"] and time.time() - entry["t"] < RETRY_FAILED_HOURS * 3600
        if entry and (entry["s"] or fresh_fail):
            text = entry["s"]
        else:
            try:
                text = lead_summary(extract_article_text(fetch_html(link)), item["title"])
            except Exception:
                text = ""
            cache[link] = {"s": text, "t": time.time()}
        if word_count(text) > word_count(best):
            best = text
        if word_count(best) >= MIN_WORDS:
            break
    return best


def add_summaries(items, fetch_pages=True):
    for it in items:
        original = clean(it["summary"])
        it["summary"] = lead_summary(original, it["title"]) or truncate(original, 300)
    short = [it for it in items if word_count(it["summary"]) < MIN_WORDS]
    if fetch_pages and short:
        cache = load_cache()
        print(f"Opening article pages for {len(short)} stories with short snippets (cached after this run)…")
        done = 0
        with cf.ThreadPoolExecutor(max_workers=10) as pool:
            futures = {pool.submit(page_summary, it, cache): it for it in short}
            for fut in cf.as_completed(futures):
                it = futures[fut]
                try:
                    text = fut.result()
                except Exception:
                    text = ""
                if word_count(text) > word_count(it["summary"]):
                    it["summary"] = text
                done += 1
                if done % 50 == 0 or done == len(short):
                    print(f"  {done}/{len(short)}")
        try:
            CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    full = sum(1 for it in items if word_count(it["summary"]) >= MIN_WORDS)
    print(f"Summaries: {full} of {len(items)} stories have {MIN_WORDS}+ words.")


# ---------------------------------------------------------------------------
# Grouping: same story from several outlets becomes one item
# ---------------------------------------------------------------------------
def group(entries):
    # exact duplicates (same link) first
    seen, uniq = set(), []
    for e in sorted(entries, key=lambda x: x["published"], reverse=True):
        key = norm_link(e["link"])
        if key in seen:
            continue
        seen.add(key)
        e["tok"] = tokens(e["title"])
        uniq.append(e)

    parent = list(range(len(uniq)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    window = timedelta(hours=36)
    for i in range(len(uniq)):
        a = uniq[i]
        for j in range(i + 1, len(uniq)):
            b = uniq[j]
            if a["published"] - b["published"] > window:
                break  # sorted newest first, so nothing further can match
            inter = len(a["tok"] & b["tok"])
            if inter < 3:
                continue
            union = len(a["tok"] | b["tok"])
            overlap = inter / min(len(a["tok"]), len(b["tok"]))
            if inter / union >= 0.4 or (overlap >= 0.7 and inter >= 4):
                parent[find(j)] = find(i)

    clusters = {}
    for i, e in enumerate(uniq):
        clusters.setdefault(find(i), []).append(e)

    items = []
    for members in clusters.values():
        rep = max(members, key=lambda m: (len(m["summary"]), m["published"]))
        tags = tag(rep["title"], rep["summary"], rep.get("hint"))
        sources = {}
        for m in sorted(members, key=lambda m: m["published"]):
            sources.setdefault(m["source"], m)
        also = [
            {"source": s, "link": m["link"], "title": m["title"]}
            for s, m in sources.items() if s != rep["source"]
        ]
        text = rep["title"] + " " + rep["summary"]
        items.append({
            "id": hashlib.md5(rep["link"].encode()).hexdigest()[:10],
            "title": rep["title"],
            "summary": rep["summary"],
            "link": rep["link"],
            "source": rep["source"],
            "published": max(m["published"] for m in members).isoformat(),
            "region": "india" if any(m["region"] == "india" for m in members) else "world",
            "india_link": bool(INDIA_RX.search(text)),
            "tags": tags,
            "primary": tags[0],
            "coverage": len(sources),
            "also": also,
        })
    items.sort(key=lambda x: x["published"], reverse=True)
    return items[:MAX_ITEMS]


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="use demo_items.json, no internet")
    ap.add_argument("--no-pages", action="store_true", help="skip opening article pages (faster, shorter summaries)")
    ap.add_argument("--hours", type=int, default=72, help="drop stories older than this")
    args = ap.parse_args()

    ok, failed = [], []
    if args.demo:
        entries = load_demo()
    else:
        feeds = json.loads((HERE / "feeds.json").read_text(encoding="utf-8"))
        print(f"Fetching {len(feeds)} feeds…")
        entries, ok, failed = fetch_all(feeds)
        if not entries:
            sys.exit("No stories fetched from any feed. Check your internet connection.")

    cutoff = datetime.now(timezone.utc) - timedelta(hours=args.hours)
    entries = [e for e in entries if e["published"] >= cutoff]
    items = group(entries)
    add_summaries(items, fetch_pages=not (args.demo or args.no_pages))

    data = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "demo": args.demo,
        "feeds_ok": ok,
        "feeds_failed": failed,
        "items": items,
    }
    out = HERE / "data.js"
    out.write_text("window.NEWS_DATA = " + json.dumps(data, ensure_ascii=False) + ";\n", encoding="utf-8")
    multi = sum(1 for i in items if i["coverage"] > 1)
    print(f"\nWrote {out.name}: {len(items)} stories, {multi} covered by 2+ outlets, "
          f"{len(failed)} feeds failed.")


if __name__ == "__main__":
    main()
