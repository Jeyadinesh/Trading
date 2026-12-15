---
name: india-news
description: >-
  News Monitor for NSE / BSE stocks you watch: NSE corporate announcements
  graded HIGH/MEDIUM/LOW (results, ratings, deals, management, SEBI orders),
  India headlines, the move against each stock's usual day, upcoming results and
  ex-dates against your plan, F&O ban, ASM/GSM and block deals, and a pre-market
  briefing. Only what is new, in IST. Swing: catalyst tags (order wins, USFDA) graded by size, peer read-across, the market calendar. Use when the user says "any news on
  RELIANCE", "why is HDFC Bank falling", "news on my watchlist", "morning
  briefing", "pre-market news", "did anything break", "any board meeting", "when
  are the results", "is it in the F&O ban", "any block deal", or after
  /india-scanner finds setups.
argument-hint: "[NSE symbols]"
---

# india-news

A chart can look perfect and still be about to gap on a results day, a SEBI
order or a credit downgrade. Before a setup becomes a trade, this skill reads
the two feeds that carry those first, for every stock on the watchlist, and
tells you only what is new. It also prints how far each stock has moved
today, so a headline and a move sit side by side.

In India the company's own word comes through the exchange: every listed
company must tell NSE and BSE about anything price-sensitive (SEBI LODR
Regulation 30), usually within 30 minutes of a board meeting ending. These
corporate announcements are the Indian version of a US 8-K, and this skill
reads them first.

Tool in this folder (standard library Python, no keys, no login):

```bash
python3 "${CLAUDE_SKILL_DIR}/news.py"                               # watchlist + plan + portfolio
python3 "${CLAUDE_SKILL_DIR}/news.py" --symbols RELIANCE HDFCBANK --hours 12
python3 "${CLAUDE_SKILL_DIR}/news.py" --no-headlines --json          # announcements only
python3 "${CLAUDE_SKILL_DIR}/news.py" --rss                          # no NSE cookie: today's public RSS
python3 "${CLAUDE_SKILL_DIR}/news.py" --briefing                     # market first, then the watchlist
python3 "${CLAUDE_SKILL_DIR}/news.py" --briefing --symbols           # the market alone
```

What one run prints, top to bottom:

1. **MARKET** (with `--briefing`): NIFTY 50, BANK NIFTY, INDIA VIX, S&P 500,
   NASDAQ, Brent, USD/INR; NSE's FII/DII net cash flows (provisional); up to
   8 macro headlines of the last 24 hours, one line per story.
2. **Price lines**: the move against yesterday's close, how many times the
   stock's usual daily move that is (20 sessions), volume so far against an
   average day, and the move against NIFTY 50. Before the open the line says
   "last session" and is never MOVING. Under it, `!` lines for an F&O ban or
   ASM / GSM surveillance.
3. **UPCOMING**: board meetings (with purpose) and ex-dates in the next 30
   days, `!` on the ones that gap a stock (results, dividend, bonus, split,
   buyback, fund raising, merger), in sessions from today. A `PLAN` line when
   the trade in `plan.json` would be held across one (CNC), or meets one
   today (MIS).
4. **READ FIRST**: every HIGH item with its reason.
5. **Items**, newest first: filings, deals and headlines, each with its
   grade, tags and link. `~` marks a headline whose title does not name the
   stock (the search matched the body). `also:` lists the other publishers of
   the same story.
6. **MOVING, NO NEWS FOUND** for a stock that moved with nothing in 24 hours.

## What it reads and writes

| file / feed | what |
| --- | --- |
| `--symbols`, else `trader-in/watchlist.json` | the scanner's hits (india-scanner); `name` helps the search |
| `trader-in/plan.json` | the trade you are planning (india-exit) |
| `trader-in/portfolio.json` | what you hold (india-broker records fills there) |
| NSE corporate announcements | `https://www.nseindia.com/api/corporate-announcements?index=equities&symbol=RELIANCE&from_date=..&to_date=..` (JSON, needs NSE's cookies: the tool visits the home page first, like a browser) |
| NSE announcements RSS | `https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml`: public, no cookie, today only, matched on the company name. Used when NSE blocks the API, or with `--rss` |
| Google News RSS (India) | `https://news.google.com/rss/search?q="Reliance Industries" when:2d&hl=en-IN&gl=IN&ceid=IN:en` |
| Yahoo Finance chart endpoint | the last price against yesterday's close for `RELIANCE.NS` (or `.BO`); unofficial, can lag |
| NSE event calendar | `https://www.nseindia.com/api/event-calendar?index=equities&symbol=RELIANCE`: board meetings ahead, with purpose (also used by india-analyst) |
| NSE corporate actions | `https://www.nseindia.com/api/corporates-corporateActions?index=equities&symbol=RELIANCE`: ex-date, record date, dividend per share |
| NSE bulk / block deals | `https://nsearchives.nseindia.com/content/equities/bulk.csv` and `block.csv`: the last trading day (also used by india-insiders) |
| NSE F&O ban | `https://nsearchives.nseindia.com/content/fo/fo_secban.csv`: stocks in the ban period for the trade date |
| NSE ASM / GSM | `https://www.nseindia.com/api/reportASM`, `.../reportGSM`: surveillance stage |
| filing PDFs | the `nsearchives.nseindia.com/corporate/...pdf` of each important filing (at most `--read-max` 8 a run) |
| Yahoo daily chart | 3 months of daily bars for the usual move and volume; `^NSEI` for the move against NIFTY 50 |
| NSE FII/DII | `https://www.nseindia.com/api/fiidiiTradeReact` (with `--briefing`) |
| Google News (market) | `(Sensex OR Nifty OR RBI OR FII OR FPI OR rupee OR "repo rate") when:1d` (with `--briefing`) |
| `trader-in/state/news.json` | what has been shown (kept 30 days), each symbol's company name, and the upcoming events (for /india-exit and /india-risk) |

Symbols are NSE symbols as you type them (`RELIANCE`, `M&M`, `BAJAJ-AUTO`).
`RELIANCE.BO` or `BSE:RELIANCE` takes the price from BSE; announcements come
from NSE either way (a company listed on both files the same text on both).
BSE's own API refuses scripts, so the tool does not use it. A bare BSE code
(`500325`) has no NSE symbol: the tool says so.

If the Zerodha Kite MCP server is connected in Claude, you may use its
`get_ltp` / `get_quotes` for a live price instead of the delayed Yahoo line.
The script itself never calls Kite.

## The rules

- **Headlines are leads, not facts.** Before telling the user something
  happened, open the filing PDF or the story and read it. Quote the source
  and link it. Never summarise a paywalled story you could not read: say so.
- **Filings beat headlines.** If an NSE announcement and a headline disagree,
  the announcement is what the company told the exchange. When NSE asks a
  company to clarify a news item ("News Verification"), the reply is in the
  announcements: read it.
- **Say what it touches.** Every item lists the symbols it touches and its
  tags: results, board meeting, dividend/bonus/split, buyback, deal, rating,
  management, regulatory, capital, insider/SAST, clarification, meeting/call,
  risk for filings; results, analyst, deal, dividend/bonus/split, rating,
  management, regulatory, block/bulk deal, capital, risk, circuit and macro
  (RBI, repo, FII flows, rupee, crude) for headlines. Filings marked `!` are
  the kind that gap a stock: results, dividend/bonus/split, buyback, a deal,
  a credit rating, a regulatory order, or a default/insolvency/fraud item.
- **Routine filings stay out.** Lost share certificates, newspaper copies,
  trading-window closures and NAV declarations are skipped unless you pass
  `--routine`.
- **Grades.** Every filing and deal gets HIGH / MEDIUM / LOW and a reason,
  from NSE's text and, for important filings and management changes, the
  PDF. Direction counts: a downgrade or negative outlook is HIGH, a
  reaffirmed rating LOW; a CEO, MD, CFO or auditor leaving is HIGH, an
  independent director LOW; results are HIGH and point to /india-analyst;
  dividends show the amount per share and record date; regulatory orders
  show the penalty. "PDF not readable" means a scan or embedded fonts: open
  it yourself before describing it. A grade is a reading order, not advice.
- **What is coming beats what happened.** Read UPCOMING before a swing
  entry. A results board meeting or an ex-date inside the holding period is
  the single biggest gap risk; say it before /india-entry and /india-exit.
  The calendar counts weekdays, not exchange holidays.
- **Tradability.** A stock in the F&O ban takes no new F&O positions; ASM /
  GSM means higher margins and possibly trade-for-trade settlement. Say so
  first. A bulk or block deal on your stock is a HIGH item: name the client
  and the side.
- **Attribution.** A headline about another listed company of the same
  group (Reliance Power for RELIANCE, Tata Steel for TATAMOTORS) is hidden
  (`--loose` shows it). Never attribute a `~` headline to the stock without
  reading it.
- **MOVING** marks a move of 2x the stock's usual daily move (`--move-x`,
  never under 1 %), so 3 % in a volatile small cap is quiet and 1.5 % in
  HDFC Bank is not. Without price history it falls back to 3 %
  (`--move-pct`). **MOVING, NO NEWS FOUND** is a lead: check the sector, a
  deal after the close, or a filing not yet out. A stock near its price band
  (circuit) cannot be exited easily: see /india-risk.
- **No predictions.** Report what was published and how far the price is from
  yesterday's close. Never say what the stock will do next.

## Steps

1. Run the check: `python3 "${CLAUDE_SKILL_DIR}/news.py"`, with `--briefing`
   for a morning or pre-market request. Exit code 1 means nothing new.
   `--all` shows items already seen, `--json` gives everything machine
   readable (moves, tradability, upcoming, plan_warnings, items with grade,
   moving_no_news), `--dry-run` leaves the state alone.
2. Read in this order: tradability `!` lines, PLAN warnings, READ FIRST,
   then UPCOMING, then MOVING symbols, then the rest. Quote a filing's
   `excerpt` or open its PDF before describing it.
3. Write a short brief: the market in two lines when briefing, then per
   symbol what happened, the source and link, the move, and one line on why
   it matters to the setup (for example "the board meets on Tuesday to
   approve results, 2 sessions away: an overnight hold carries the gap").
4. If a story changes the picture, say so before `/india-entry` and
   `/india-exit`: results or a board meeting inside the trade, a SEBI order, a
   rating change, a block deal. Never act on a headline alone.

If the tool notes that NSE refused the request, NSE is blocking scripts for a
while (it does that). The public RSS still covers today's announcements; say
that older announcements were not checked, and try again in a few minutes.

During the session: `/loop 15m /india-news`, or a scheduled task each morning
before the 09:15 open (results usually come out after 15:30 or on weekends,
so the morning check catches them).

## Options

`--ahead N` days of events (30), `--hold-days N` for the CNC plan warning
(10), `--move-x` / `--move-pct`, `--no-history` (no daily bars),
`--no-events`, `--no-exchange` (no ban, ASM / GSM, deals), `--no-read` and
`--read-max N` (filing PDFs), `--loose` (other group companies' headlines),
`--routine`, `--hours`, `--no-headlines`, `--no-nse`, `--rss`.

## Example: Friday 2026-10-23

`news.py --symbols RELIANCE HDFCBANK` at 11:30 IST: the price lines read
`RELIANCE ₹1,169.90 -1.23% vs yesterday's close ₹1,184.50` and `HDFCBANK
₹690.05 -0.58% vs yesterday's close ₹694.05`. NSE announcements: `!
2026-10-21 20:43 IST RELIANCE NSE Reliance Industries: Credit Rating`
(tag: rating) and HDFC Bank's allotment of 91,38,522 ESOP shares on 22 Oct
(capital). Headlines: "Jio Platforms IPO: Here's how to apply under Reliance
Industries shareholders' quota" (Upstox, capital) and "HDFC Bank Shares Fall
2.3% After Q2 Results; Jefferies, PL, JM, Emkay See Up To 44% Upside"
(Goodreturns, results, analyst), plus reports of an internal probe into leaks
at HDFC Bank (regulatory, risk). The brief: "HDFC Bank reported Q2 on 17 Oct
and is under a news-driven cloud (internal probe reports); Reliance is moving
with the Jio IPO." With the upcoming block, add what UPCOMING shows (for
example a results board meeting 2 sessions away) or, when it is empty, "no
board meeting or ex-date on NSE's calendar in the next 30 days".

## Swing: catalysts, read-across and the calendar

- **Catalyst tags.** Filings that start a multi-day move are tagged and graded: `order win` (a LoA,
  an order or a contract), `business update`, `usfda`, `capex` (commissioning, new capacity),
  `price hike` and `approval`.
  - An order win is graded against the company's trailing revenue in india-analyst's
    `trader-in/metrics.json`: HIGH at 5 % or more, MEDIUM at 1 to 5 %, LOW under 1 %.
  - A USFDA item is graded by its direction. A warning letter, an import alert, OAI or observations
    is HIGH (NEGATIVE). A clean EIR, NAI / VAI or an approval is MEDIUM (POSITIVE).
- **Also touches.** A HIGH or MEDIUM company item lists its same-industry peers from
  `trader-in/sectors.json`. A macro headline names the sectors it moves: crude, rates, the rupee,
  tariffs, the monsoon, USFDA.
- **Sectors.** The `--briefing` adds the NSE sectoral indices, best to worst.
- **`--market-calendar`** lists the market-wide dates ahead and adds them to `trader-in/events.json`
  as `symbol "*"` rows, which india-exit, india-risk and india-alerts read:
  - the NSE monthly F&O expiry: the last Tuesday, a day earlier on a holiday;
  - the India CPI print: the 12th;
  - the Union Budget: 1 February;
  - your file of RBI MPC and FOMC dates (`--calendar FILE`). Those schedules are not built in, so
    keep the published dates in that file.
- **Session counts** skip the NSE holidays in `trader-in/holidays.json`.
- **`--followup`** remembers every HIGH and MEDIUM item with the price when it came out, and shows
  how each has moved since (30 days). india-scanner's overlay reads the same list.

```
python3 news.py --market-calendar --calendar trader-in/macro-dates.json
python3 news.py --symbols KEC SUNPHARMA --followup
```

## What it never does

- Never invents or embellishes a story, a quote or a number.
- Never trades on news, and never tells the user to buy or sell because of a
  headline.
- Never hammers a server: at most one request a second, one request per feed
  per symbol, a single retry, and it backs off when NSE refuses. A full run
  is about 6 requests per symbol plus 5 shared ones (ban, ASM, GSM, two deal
  files) and up to 8 PDFs; use `--no-history`, `--no-events`,
  `--no-exchange` or `--no-read` on a long watchlist in a tight loop.

## Safety

Education and tooling, not financial advice. This skill only reads and
reports. Nothing places an order except `/india-broker`, after `/india-risk`
passes and the user types an explicit yes for that order.
