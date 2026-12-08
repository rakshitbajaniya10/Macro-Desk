# Macro Desk (first draft)

Headline aggregator for India + world economics, markets, geopolitics, trade and war.

## Run it

```bash
pip install -r requirements.txt
python fetch_news.py          # pulls live feeds, writes data.js
```

Then double-click `index.html`. Run the fetcher again whenever you want fresh news, and press **Reload data** on the page.

No internet or want to preview the layout? `python fetch_news.py --demo` builds the page from fake demo stories (the page shows a warning banner when it's demo data).

## Watchlist

Type keywords (RBI, tariff, crude, Red Sea…) in the sidebar. Matching stories are highlighted everywhere and pinned in a "Watchlist hits" section at the top. Keywords also match plurals (tariff finds tariffs). The list is saved in your browser, so it stays after you close the page.

## Summaries

Each story shows a 50 to 85 word summary. The fetcher uses the feed's own text when it's long enough, and otherwise opens the article page and takes its opening sentences. Results are saved in `article_cache.json`, so the first run is slow (a couple of minutes) and later runs only fetch new stories. `python fetch_news.py --no-pages` skips the page fetching for a quick run.

This is the article's lead text, not an AI-written summary. Paywalled or blocking sites may stay short. Use "Headlines only" on the page for a compact view.

## Publishing (GitHub Pages)

The `.github/workflows/update.yml` file makes GitHub run the fetcher every 30 minutes and publish the page. Setup: create a repository, upload these files, then Settings > Pages > Source: GitHub Actions, then Actions tab > "Update and deploy" > Run workflow. The site is at `https://YOUR-USERNAME.github.io/REPO-NAME/`.

Notes: the page asks search engines not to index it (`robots.txt` and a noindex tag). GitHub pauses scheduled runs after 60 days with no repository activity; re-enable them from the Actions tab. Your watchlist is saved per browser, so the hosted site and each device keep their own.

## Files

| File | What it does |
|---|---|
| `feeds.json` | The RSS feed list. Add, remove or fix feeds here. |
| `fetch_news.py` | Fetches feeds, tags topics, merges the same story across outlets, writes `data.js`. |
| `index.html` | The page. Reads `data.js`. |
| `demo_items.json` | Fake stories for `--demo`. |

## Tuning

- **Topics** are keyword rules at the top of `fetch_news.py` (`CATEGORIES`). Add words there to fix bad tagging.
- **Duplicate grouping** thresholds are in `group()`. Lower `0.4` to merge more aggressively.
- The fetch prints `ok` / `FAIL` per feed. Dead feeds are skipped, never fatal.

## Known limits

- Feed URLs are from memory and were **not tested live**. Expect a few to fail on first run; fix or delete them in `feeds.json`.
- Reuters and most Bloomberg/FT feeds no longer offer public RSS, so they are not included.
- Headlines and short snippets only, with a link to the original. No full articles.
- Tagging is keyword-based, so it will sometimes be wrong.
