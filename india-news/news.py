#!/usr/bin/env python3
"""News monitor for india-news. Standard library only, Python 3.9+.

Watches NSE corporate announcements and news headlines for the stocks you
watch or hold and prints only what is new since the last check, newest first,
in India time (IST), with how far each stock is from yesterday's close and a
flag on anything that touches your symbols.

    python3 news.py                                  # watchlist + plan + portfolio symbols
    python3 news.py --symbols RELIANCE HDFCBANK TATAMOTORS
    python3 news.py --symbols RELIANCE --all --hours 72   # everything in 3 days, seen or not
    python3 news.py --no-headlines                   # NSE announcements only
    python3 news.py --no-moves                       # skip the price line per symbol

Your symbols, when --symbols is not given: every hit in trader-in/watchlist.json
(india-scanner), the symbol in trader-in/plan.json (india-exit) and the
positions in trader-in/portfolio.json. Symbols are NSE symbols (RELIANCE,
M&M, BAJAJ-AUTO); RELIANCE.BO or BSE:RELIANCE means the BSE listing (the price
line then comes from BSE; announcements are read from NSE either way).

Sources, one request each per symbol, at most one request a second:
  - NSE corporate announcements (India's version of 8-Ks: board meetings,
    financial results, dividends, acquisitions, credit ratings, resignations,
    SEBI orders...), from NSE's JSON API with a cookie session:
    https://www.nseindia.com/api/corporate-announcements?index=equities&symbol=<SYM>&from_date=..&to_date=..
    If NSE blocks the API, the tool falls back to the public RSS of today's
    announcements (no cookie, matched on the company name):
    https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml
  - Google News RSS, India edition:
    https://news.google.com/rss/search?q="<company>"+when:<n>d&hl=en-IN&gl=IN&ceid=IN:en
  - The move: Yahoo Finance's chart endpoint (unofficial, can lag), the last
    price against yesterday's close: query1.finance.yahoo.com/v8/finance/chart/<SYM>.NS

Also, per run:
  - What is coming: NSE's event calendar (board meetings and their purpose) and corporate
    actions (ex-dates, record dates) for the next --ahead days, checked against the trade in
    plan.json (a CNC hold across results or an ex-date carries the gap).
  - Exchange facts: the F&O ban list, ASM / GSM surveillance and the last day's bulk and block
    deals (nsearchives bulk.csv / block.csv) on your symbols.
  - The filing itself: the PDF of each important filing is opened (best effort, text PDFs) and
    every filing is graded HIGH / MEDIUM / LOW by direction and size (downgrade vs reaffirmed,
    CFO leaving vs independent director, dividend per share, penalty amount).
  - Moves against each stock's usual daily move (20 sessions), volume against an average day,
    the move against NIFTY 50, and MOVING, NO NEWS FOUND when nothing explains it.
  - --briefing: NIFTY 50, BANK NIFTY, INDIA VIX, S&P 500, NASDAQ, Brent, USD/INR, NSE's FII/DII
    cash flows and the day's macro headlines, before the symbols.
Headlines are tagged without regard to case, one story from many publishers is one line, and
a headline about another company of the same group (Reliance Power for RELIANCE) is hidden.

Times print in India time (IST, UTC+05:30, no daylight saving). State:
trader-in/state/news.json remembers what you have seen (30 days), so an item
shows once. Offline: --offline DIR reads nse-ann-<SYM>.json, nse-rss.xml,
gnews-<SYM>.xml and chart-<SYM>.json from DIR. The tests use it.

Headlines are leads, not facts: open the filing or the story before acting,
and treat nothing here as advice.
"""

import argparse
import datetime as _dt
import email.utils
import gzip
import hashlib
import http.cookiejar
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib

IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
NSE_HOME = "https://www.nseindia.com/"
# The home page answers 403 to scripts at times; this page hands out the same cookies.
NSE_WARM = ["https://www.nseindia.com/companies-listing/corporate-filings-insider-trading", NSE_HOME]
NSE_ANN = ("https://www.nseindia.com/api/corporate-announcements?index=equities&symbol=%s"
           "&from_date=%s&to_date=%s")
NSE_RSS = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
NSE_ANN_PAGE = "https://www.nseindia.com/companies-listing/corporate-filings-announcements"
GNEWS = "https://news.google.com/rss/search?q=%s&hl=en-IN&gl=IN&ceid=IN:en"
CHART = "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=1d&interval=5m"
DAILY = "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=3mo&interval=1d"
# What is coming: board meetings (results, dividends, fund raising) and corporate actions (ex-dates).
EVENTS = "https://www.nseindia.com/api/event-calendar?index=equities&symbol=%s"
CORP_ACTIONS = "https://www.nseindia.com/api/corporates-corporateActions?index=equities&symbol=%s"
# Exchange facts that decide whether a stock can be traded: deals, F&O ban, surveillance.
DEALS_CSV = "https://nsearchives.nseindia.com/content/equities/%s.csv"  # bulk / block, last day
FO_BAN = "https://nsearchives.nseindia.com/content/fo/fo_secban.csv"
SURVEILLANCE = {"ASM": "https://www.nseindia.com/api/reportASM",
                "GSM": "https://www.nseindia.com/api/reportGSM"}
FIIDII = "https://www.nseindia.com/api/fiidiiTradeReact"
# The market block of --briefing: (label, Yahoo symbol, offline file)
MARKET = [("NIFTY 50", "^NSEI", "mkt-NIFTY.json"), ("BANK NIFTY", "^NSEBANK", "mkt-BANKNIFTY.json"),
          ("INDIA VIX", "^INDIAVIX", "mkt-VIX.json"), ("S&P 500", "^GSPC", "mkt-SPX.json"),
          ("NASDAQ", "^IXIC", "mkt-NASDAQ.json"), ("BRENT", "BZ=F", "mkt-BRENT.json"),
          ("USD/INR", "INR=X", "mkt-USDINR.json")]
MACRO_QUERY = '(Sensex OR Nifty OR RBI OR FII OR FPI OR rupee OR "repo rate") when:1d'
# NSE wants a browser; Yahoo answers 429 to a fake browser, so it gets the tool's own name.
NSE_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/130 Safari/537.36")
TOOL_UA = "Mozilla/5.0 (compatible; india-day-trader-skill/1.0; +https://github.com/)"
KEEP_DAYS = 30
MOVE_PCT = 3.0  # without price history: a stock this far from yesterday's close is moving
MOVE_X = 2.0     # with history: a move this many times the stock's usual daily move is moving
MIN_MOVE = 1.0   # ... and never under 1 %
AHEAD_DAYS = 30  # how far ahead the event calendar looks
HOLD_DAYS = 10   # a CNC plan is assumed held this many calendar days
READ_MAX = 8     # filing PDFs read per run
BLOCKED_HELP = ("NSE refused the request (it blocks scripts at times). Wait a few minutes and "
                "run again; the public announcements RSS is used meanwhile.")

# NSE announcement subjects (the "desc" field) -> tags. Checked against subject + text.
ANN_TAGS = [
    ("results", r"financial result|integrated filing.{0,3}financ|results? update|limited review"),
    ("board meeting", r"board meeting|outcome of (?:the )?board"),
    ("dividend/bonus/split", r"\bdividend\b|\bbonus\b|sub-?division|stock split|split of|record date|book closure"),
    ("buyback", r"\bbuy-?back\b"),
    ("deal", r"acquisition|amalgamation|merger|demerger|scheme of arrangement|sale or disposal|"
             r"divest|disinvest|joint venture|restructuring|\bstake\b|binding agreement"),
    ("rating", r"credit rating|\bCRISIL\b|\bICRA\b|\bCARE Ratings\b|India Ratings"),
    ("management", r"change in director|appointment|resignation|cessation|\bKMP\b|key managerial|"
                   r"change in management|managing director|\bCEO\b|\bCFO\b|company secretary|auditor"),
    ("regulatory", r"action\(s\) taken or orders passed|\bSEBI\b.{0,40}(?:order|notice|penalt)|"
                   r"show cause|penalt|\border(?:s)? passed\b|\bNCLT\b|\bCCI\b|regulator|GST demand|tax demand"),
    ("capital", r"allotment|preferential|\bQIP\b|rights issue|debenture|\bNCD\b|fund rais|"
                r"initial public offer|\bIPO\b|\bESOP|\bESOS|warrants"),
    ("insider/SAST", r"insider trading|takeover|\bSAST\b|regulation 31|\bpledge|encumbrance"),
    ("clarification", r"news verification|clarification"),
    ("meeting/call", r"analysts?/institutional|con\.? call|earnings call|investor meet|investor presentation"),
    ("risk", r"\bdefault\b|insolvency|\bIBC\b|\bfraud\b|forensic|\braid\b|search and seizure|"
             r"winding up|delay in (?:payment|servicing)|suspension"),
    # swing catalysts: the filings that start a multi-day move
    ("order win", r"order (?:win|inflow|received|bagged|worth)|letter of (?:award|intent)|\bLoA\b|"
                  r"award(?:ed)? (?:of )?(?:a |the )?(?:contract|order)|bags? (?:an? )?(?:order|contract)|"
                  r"receipt of (?:an? )?order|secures? (?:an? )?(?:order|contract)"),
    ("business update", r"business update|operational update|quarterly update|provisional (?:figures|numbers|update)|"
                        r"monthly sales|sales (?:volume|numbers|update)|production (?:and|&) sales"),
    ("usfda", r"\bUS ?FDA\b|\bEIR\b|establishment inspection|form 483|warning letter|import alert|\bANDA\b"),
    ("capex", r"commissioning|commercial production|commenced (?:commercial )?operations|capacity expansion|"
              r"\bcapex\b|greenfield|brownfield|new (?:plant|facility|unit)"),
    ("price hike", r"price (?:hike|increase|revision)|increas(?:e|es|ed|ing) (?:its |the )?(?:product )?prices"),
    ("approval", r"(?:regulatory|drug|product|marketing) approval|approval (?:from|of|by) (?:the )?(?:US ?FDA|DCGI|"
                 r"CDSCO|EMA|MHRA|regulator)|licen[cs]e (?:granted|received)|\bDCGI\b|\bCDSCO\b|"
                 r"environmental clearance"),
]
# A filing with one of these tags is marked "!": it is the kind that gaps a stock.
IMPORTANT_TAGS = {"results", "dividend/bonus/split", "buyback", "deal", "rating", "regulatory", "risk",
                  "order win", "usfda"}
ROUTINE = re.compile(r"loss of share certificate|duplicate share|copy of newspaper|newspaper publication|"
                     r"trading window|certificate under sebi|declaration of nav|"
                     r"compliance certificate|reg\.? ?74", re.I)

KEYWORDS = [
    ("results", r"\bQ[1-4]\b|\bresults?\b|\bearnings\b|\bnet profit\b|\bprofit (?:rises|falls|jumps|drops|up|down)|"
                r"\brevenue\b|(?-i:\bPAT\b)|\bEBITDA\b|\bguidance\b"),
    ("analyst", r"\bupgrade[sd]?\b|\bdowngrade[sd]?\b|target price|price target|\bbuy rating\b|\bsell rating\b|"
                r"\boverweight\b|\bunderweight\b|\boutperform\b|\bbrokerage[s]?\b|\bJefferies\b|\bCLSA\b|"
                r"\bMorgan Stanley\b|\bGoldman\b|\bBernstein\b|\bMacquarie\b|\bNomura\b"),
    ("deal", r"\bacqui(?:re|res|red|sition)\b|\bmerger\b|\bdemerger\b|\btakeover\b|\bdeal\b|\bstake\b|\bbuyout\b"),
    ("dividend/bonus/split", r"\bdividend\b|\bbonus\b|\bstock split\b|\bsplit\b|\brecord date\b|\bbuy-?back\b"),
    ("rating", r"\bcredit rating\b|\bCRISIL\b|\bICRA\b|\bMoody['’]?s\b|\bFitch\b|\bS&P\b"),
    ("management", r"\bCEO\b|\bCFO\b|(?-i:\bMD\b)|\bchairman\b|\bresign|\bsteps down\b|\bappoint|\bsuccession\b"),
    ("regulatory", r"\bSEBI\b|\bNCLT\b|\bCCI\b|\bpenalty\b|\bshow[- ]cause\b|\bprobe\b|\binvestigation\b|"
                   r"\bcourt\b|\btribunal\b|(?-i:\bED\b)|\bincome tax\b|\bGST\b|\bban\b"),
    ("block/bulk deal", r"\bblock deal\b|\bbulk deal\b|\bOFS\b|\boffer for sale\b|\bstake sale\b|\bpromoters? (?:sell|buy)"),
    ("capital", r"\bIPO\b|\bQIP\b|\brights issue\b|\bfund ?rais|\bNCD\b|\bpreferential\b"),
    ("risk", r"\bdefault\b|\binsolvency\b|\bfraud\b|\braid\b|\bpledge\b|\bleak(?:ed|s)?\b|\bdowngrade\b"),
    ("order win", r"\bbags?\b.{0,40}\border\b|\border (?:win|worth|inflow)\b|\bwins?\b.{0,40}\b(?:order|contract)\b"),
    ("usfda", r"\bUS ?FDA\b|\bwarning letter\b|\bimport alert\b|\bobservations\b"),
    ("price hike", r"\bprice hike\b|\braises? prices\b|\bhikes? prices\b"),
    ("circuit", r"\bupper circuit\b|\blower circuit\b|\bcircuit\b|\btrading halt\b|\bsuspen"),
    ("macro", r"\bRBI\b|\brepo rate\b|\bMPC\b|\binflation\b|\bCPI\b|\bGDP\b|\bFIIs?\b|\bFPIs?\b|\bDIIs?\b|"
              r"\brupee\b|\bcrude\b|\bSensex\b|\bNifty\b|\btariffs?\b|\bbudget\b"),
]
# Headlines are mostly Title Case ("Net Profit Rises, Declares Dividend"): match without case,
# except the acronyms marked (?-i:...) above, which would otherwise hit ordinary words.
KEYWORDS = [(label, re.compile(rx, re.I)) for label, rx in KEYWORDS]

# Listed companies that share a first word with another listed company. A headline about
# "Reliance Power" is not about Reliance Industries, even though both start with "Reliance".
GROUP_SIBLINGS = {
    "reliance": "industries|power|infra|infrastructure|capital|communications|home finance|nippon",
    "adani": "enterprises|ports|power|green|energy|total|wilmar|transmission",
    "tata": "motors|steel|power|consumer|chemicals|elxsi|communications|technologies|"
            "investment|teleservices|coffee",
    "bajaj": "finance|finserv|auto|holdings|electricals|consumer|hindusthan|healthcare",
    "mahindra": "& mahindra|finance|lifespace|holidays|logistics",
    "godrej": "consumer|properties|industries|agrovet",
    "hindustan": "unilever|zinc|aeronautics|copper|petroleum|construction",
    "jindal": "steel|stainless|saw|poly",
    "bharat": "electronics|forge|petroleum|heavy|dynamics",
    "aditya": "birla capital|birla fashion|birla sun",
    "jsw": "steel|energy|infrastructure|infra",
    "hdfc": "bank|life|amc|asset",
    "icici": "bank|prudential|lombard|securities",
    "indian": "oil|bank|hotels|energy exchange|railway",
    "state": "bank",
}
# Who published a headline: tier 1 first when one story comes from many publishers.
TIER1 = re.compile(r"reuters|bloomberg|economic times|business standard|mint\b|livemint|"
                   r"moneycontrol|cnbc|businessline|financial express|ndtv profit|\bpti\b|"
                   r"the hindu|business today", re.I)


class NewsError(Exception):
    pass


# ---------------------------------------------------------------- time

def to_ist(utc):
    """Aware (or naive UTC) datetime -> naive India wall-clock time (UTC+05:30, no DST)."""
    if utc.tzinfo is None:
        utc = utc.replace(tzinfo=_dt.timezone.utc)
    return utc.astimezone(IST).replace(tzinfo=None)


def parse_time(value):
    """RFC 822 (RSS), ISO 8601 or NSE's "21-Oct-2026 22:44:39" (IST) -> aware UTC datetime, or None."""
    value = (value or "").strip()
    if not value:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            d = _dt.datetime.strptime(value, fmt).replace(tzinfo=IST)
            return d.astimezone(_dt.timezone.utc)
        except ValueError:
            pass
    d = None
    if re.match(r"^[A-Z][a-z]{2}, ", value) or re.search(r"\b(GMT|UT|[+-]\d{4})$", value):
        try:
            d = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            d = None
    if d is None:
        try:
            d = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.timezone.utc)
    return d.astimezone(_dt.timezone.utc)


# ---------------------------------------------------------------- symbols and inputs

def parse_symbol(text):
    """'RELIANCE' / 'RELIANCE.NS' / 'NSE:RELIANCE' -> ('RELIANCE', 'NSE');
    'RELIANCE.BO' / 'BSE:RELIANCE' / '500325' -> (.., 'BSE')."""
    s = (text or "").strip().upper()
    exch = "NSE"
    if ":" in s:
        pre, s = s.split(":", 1)
        exch = "BSE" if pre == "BSE" else "NSE"
    elif s.endswith(".NS"):
        s = s[:-3]
    elif s.endswith(".BO"):
        s, exch = s[:-3], "BSE"
    if re.match(r"^\d{6}$", s):
        exch = "BSE"
    return s, exch


def yahoo_symbol(symbol, exchange="NSE"):
    return urllib.parse.quote(symbol.upper(), safe="-") + (".BO" if exchange == "BSE" else ".NS")


def load_json(path):
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return None


def watch_from_files(portfolio="trader-in/portfolio.json", watchlist="trader-in/watchlist.json",
                     plan="trader-in/plan.json"):
    """{symbol: {"name", "exchange"}}: the scanner's hits, the planned trade and your holdings."""
    out = {}

    def add(rec, keep_name=None):
        raw = rec.get("symbol") or rec.get("ticker") or rec.get("tradingsymbol")
        if not raw:
            return
        sym, exch = parse_symbol(raw)
        exch = (rec.get("exchange") or exch).upper()
        prev = out.get(sym, {})
        out[sym] = {"name": rec.get("name") or prev.get("name") or keep_name, "exchange": exch}

    wl = load_json(watchlist) or {}
    for h in wl.get("hits", []):
        add(h)
    pl = load_json(plan) or {}
    if pl.get("symbol"):
        add(pl)
    pf = load_json(portfolio) or {}
    for p in pf.get("positions", []):
        add(p)
    return out


# ---------------------------------------------------------------- fetching

class Fetcher(object):
    """Polite HTTP: one request a second, NSE through a cookie session, retry once."""

    def __init__(self, offline=None, pause=1.0):
        self.offline = offline
        self.pause = pause
        self._last = 0.0
        self._warm = False
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def _wait(self):
        gap = time.time() - self._last
        if gap < self.pause:
            time.sleep(self.pause - gap)
        self._last = time.time()

    def _open(self, url, headers):
        self._wait()
        req = urllib.request.Request(url, headers=headers)
        with self.opener.open(req, timeout=30) as resp:
            data = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            return data

    def warm_nse(self):
        """Visit the home page once for NSE's cookies. A refusal here is not fatal:
        the API sometimes answers without them."""
        if self._warm:
            return
        self._warm = True
        for page in NSE_WARM:
            try:
                self._open(page, {"User-Agent": NSE_UA, "Accept": "text/html,*/*",
                                  "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "gzip"})
                return
            except (urllib.error.URLError, OSError):
                continue

    def get(self, url, name, kind="plain"):
        """kind: 'nse' (JSON API, cookie session), 'archive' (nsearchives), 'plain' (Yahoo, Google)."""
        if self.offline:
            path = os.path.join(self.offline, name)
            if not os.path.isfile(path):
                raise NewsError("offline: no file %s" % path)
            with open(path, "rb") as fh:
                return fh.read()
        if kind == "nse":
            self.warm_nse()
            headers = {"User-Agent": NSE_UA, "Accept": "application/json, text/plain, */*",
                       "Referer": NSE_HOME, "Accept-Language": "en-US,en;q=0.9",
                       "Accept-Encoding": "gzip"}
        elif kind == "archive":
            headers = {"User-Agent": NSE_UA, "Accept": "*/*", "Accept-Encoding": "gzip"}
        else:
            headers = {"User-Agent": TOOL_UA, "Accept-Encoding": "gzip"}
        last = None
        for attempt in (1, 2):
            try:
                data = self._open(url, headers)
                if kind == "nse" and data[:1] not in (b"[", b"{"):
                    raise NewsError("NSE sent a web page, not data. " + BLOCKED_HELP)
                return data
            except urllib.error.HTTPError as exc:
                last = exc
                if kind == "archive" and attempt == 1:  # browser UA first, then the tool's own
                    headers = dict(headers, **{"User-Agent": TOOL_UA})
                    continue
                if exc.code in (401, 403) and kind == "nse":
                    self._warm = False
                    time.sleep(2)
                    self.warm_nse()
                    continue
                if exc.code == 429 or exc.code >= 500:
                    time.sleep(2)
                    continue
                break
            except (urllib.error.URLError, OSError) as exc:
                last = exc
                time.sleep(1)
        if isinstance(last, urllib.error.HTTPError):
            if kind == "nse" and last.code in (401, 403):
                raise NewsError("HTTP %s from NSE. %s" % (last.code, BLOCKED_HELP))
            raise NewsError("HTTP %s for %s" % (last.code, url))
        raise NewsError("could not reach %s: %s" % (url, getattr(last, "reason", last)))


# ---------------------------------------------------------------- parsing

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _text(el, name):
    for c in el.iter():
        if _local(c.tag) == name:
            return (c.text or "").strip()
    return ""


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", text.replace("''", "'")).strip()


def short_name(name):
    """'Reliance Industries Limited' -> 'Reliance Industries' (for searches and mentions)."""
    n = re.sub(r"\s+", " ", (name or "")).strip()
    n = re.sub(r"(?i)[\s,.]+(?:limited|ltd\.?)$", "", n)
    return n.strip()


def norm_name(name):
    n = re.sub(r"(?i)\b(?:limited|ltd)\b\.?", "", name or "")
    return re.sub(r"[^a-z0-9]+", " ", n.lower()).strip()


def ann_tags(subject, text):
    hay = "%s %s" % (subject, text)
    return [label for label, rx in ANN_TAGS if re.search(rx, hay, re.I)]


def _ann_item(symbol, seq, subject, text, link, when, company, source):
    tags = ann_tags(subject, text)
    title = "%s: %s" % (company or symbol, subject or "announcement")
    if text and text.lower() not in subject.lower():
        snippet = text if len(text) <= 160 else text[:157].rstrip() + "..."
        title += " - " + snippet
    routine = bool(ROUTINE.search(subject + " " + text))
    return {"id": "nse:%s" % seq, "source": source, "kind": "filing", "ticker": symbol,
            "subject": subject, "title": title, "summary": text, "link": link or NSE_ANN_PAGE,
            "time": when, "company": company, "ann_tags": tags, "routine": routine,
            "important": bool(set(tags) & IMPORTANT_TAGS) and not routine}


def parse_nse_announcements(data, symbol):
    """NSE corporate-announcements JSON -> items (newest first, as NSE sends them)."""
    try:
        rows = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
    except ValueError:
        raise NewsError("NSE announcements for %s are not JSON. %s" % (symbol, BLOCKED_HELP))
    if isinstance(rows, dict):
        rows = rows.get("data") or []
    out = []
    for r in rows:
        subject = clean(r.get("desc"))
        text = clean(r.get("attchmntText"))
        link = (r.get("attchmntFile") or "").strip()
        if link in ("-", "null"):
            link = ""
        seq = r.get("seq_id") or hashlib.sha1(("%s|%s|%s" % (symbol, r.get("an_dt"), subject))
                                              .encode("utf-8")).hexdigest()[:12]
        out.append(_ann_item((r.get("symbol") or symbol).upper(), seq, subject, text, link,
                             parse_time(r.get("an_dt") or r.get("sort_date")),
                             short_name(r.get("sm_name")) or None, "NSE"))
    return out


def parse_nse_rss(data, names):
    """Public RSS of today's NSE announcements -> items for the companies in names
    ({symbol: company name}); matched on the exact company name, since the feed has no symbol."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise NewsError("NSE announcements RSS is not valid XML: %s" % exc)
    by_name = {norm_name(n): s for s, n in names.items() if n}
    out = []
    for it in root.iter("item"):
        company = clean(_text(it, "title"))
        sym = by_name.get(norm_name(company))
        if not sym:
            continue
        desc = clean(_text(it, "description"))
        subject = ""
        m = re.search(r"\|\s*SUBJECT:\s*(.*)$", desc)
        if m:
            subject = m.group(1).strip()
            desc = desc[:m.start()].strip()
        link = _text(it, "link")
        when = parse_time(_text(it, "pubDate"))
        seq = "rss-" + hashlib.sha1(("%s|%s|%s" % (sym, link, when)).encode("utf-8")).hexdigest()[:12]
        out.append(_ann_item(sym, seq, subject, desc, link, when, short_name(company), "NSE RSS"))
    return out


def parse_gnews(data, symbol):
    """Google News RSS -> items. Titles end in " - Publisher"; that goes to "publisher"."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise NewsError("news RSS for %s is not valid XML: %s" % (symbol, exc))
    out = []
    for it in root.iter("item"):
        title = clean(_text(it, "title"))
        publisher = _text(it, "source")
        if publisher and title.endswith(" - " + publisher):
            title = title[:-(len(publisher) + 3)].rstrip()
        link = _text(it, "link")
        guid = _text(it, "guid") or link
        out.append({"id": "gn:" + guid, "source": "Google News", "kind": "headline",
                    "ticker": symbol, "title": title, "summary": "", "publisher": publisher,
                    "link": link, "time": parse_time(_text(it, "pubDate"))})
    return out


def parse_chart(data, symbol):
    """Yahoo chart JSON -> {"ticker", "price", "prev_close", "pct", "time", "name"} or raise."""
    try:
        doc = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
        meta = doc["chart"]["result"][0]["meta"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise NewsError("chart for %s is not usable" % symbol)
    price = meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    if not price or not prev:
        raise NewsError("chart for %s has no price" % symbol)
    when = meta.get("regularMarketTime")
    try:
        vols = doc["chart"]["result"][0]["indicators"]["quote"][0].get("volume") or []
        volume = sum(v for v in vols if v) or None
    except (KeyError, IndexError, TypeError):
        volume = None
    return {"volume": volume,"ticker": symbol, "price": round(float(price), 2), "prev_close": round(float(prev), 2),
            "pct": round((float(price) / float(prev) - 1) * 100, 2),
            "exchange": "BSE" if str(meta.get("symbol", "")).endswith(".BO") else "NSE",
            "name": meta.get("longName") or None,
            "time": _dt.datetime.fromtimestamp(when, _dt.timezone.utc) if when else None}


# ---------------------------------------------------------------- what is coming (calendar)

def _day(value):
    """'17-Oct-2026', '17-OCT-2026', '2026-10-17' or '17-10-2026' -> date, or None."""
    value = (value or "").strip()
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y", "%d %b %Y"):
        try:
            return _dt.datetime.strptime(value.title() if "b" in fmt else value, fmt).date()
        except ValueError:
            pass
    return None


def _rows(doc):
    if isinstance(doc, (bytes, str)):
        try:
            doc = json.loads(doc.decode("utf-8") if isinstance(doc, bytes) else doc)
        except ValueError:
            raise NewsError("NSE did not send JSON. " + BLOCKED_HELP)
    if isinstance(doc, dict):
        doc = doc.get("data") or []
    return doc if isinstance(doc, list) else []


def parse_events(data, symbol):
    """NSE event calendar -> [{"symbol", "date", "kind", "what", "detail"}]: board meetings,
    with their purpose (Financial Results, Dividend, Fund Raising...)."""
    out = []
    for r in _rows(data):
        d = _day(r.get("date"))
        if not d:
            continue
        out.append({"symbol": (r.get("symbol") or symbol).upper(), "date": d, "kind": "board meeting",
                    "what": clean(r.get("purpose")) or "board meeting",
                    "detail": clean(r.get("bm_desc"))})
    return out


def parse_corp_actions(data, symbol):
    """NSE corporate actions -> the same shape: the ex-date of each dividend, bonus, split,
    rights issue or buyback, with the record date in detail."""
    out = []
    for r in _rows(data):
        d = _day(r.get("exDate") or r.get("ex_date"))
        if not d:
            continue
        rec = _day(r.get("recDate") or r.get("rec_date"))
        out.append({"symbol": (r.get("symbol") or symbol).upper(), "date": d, "kind": "ex-date",
                    "what": clean(r.get("subject")) or "corporate action",
                    "detail": ("record date %s" % rec.isoformat()) if rec else ""})
    return out


def sessions_until(today, day):
    """Trading sessions after today up to and including day (0 = today): weekdays, less the NSE holidays in
    trader-in/holidays.json when it is there."""
    n, d = 0, today
    while d < day:
        d += _dt.timedelta(days=1)
        if d.weekday() < 5 and d not in HOLIDAYS:
            n += 1
    return n


def upcoming(events, today, ahead=AHEAD_DAYS):
    """Events from today to today + ahead, soonest first, one per symbol/date/purpose."""
    seen, out = set(), []
    for e in sorted(events, key=lambda e: (e["date"], e["symbol"])):
        key = (e["symbol"], e["date"], e["what"].lower())
        if key in seen or not today <= e["date"] <= today + _dt.timedelta(days=ahead):
            continue
        seen.add(key)
        e = dict(e, sessions=sessions_until(today, e["date"]),
                 gaps=bool(re.search(r"result|dividend|bonus|split|buy ?back|fund rais|rights|merger|"
                                     r"amalgamation|demerger|scheme", e["what"] + " " + e["detail"], re.I)))
        out.append(e)
    return out


def plan_warnings(events, plan, today, hold_days=HOLD_DAYS):
    """The planned trade against the calendar: a CNC trade held across a results meeting or an
    ex-date carries the gap; an MIS trade only cares about an event today."""
    if not plan or not plan.get("symbol"):
        return []
    sym = parse_symbol(plan["symbol"])[0]
    product = (plan.get("product") or "").upper()
    out = []
    for e in events:
        if e["symbol"] != sym or not e["gaps"]:
            continue
        if product == "MIS" and e["date"] == today:
            out.append("PLAN %s (MIS): %s today (%s). Intraday, but expect a fast tape around it."
                       % (sym, e["kind"], e["what"]))
        elif product != "MIS" and e["date"] <= today + _dt.timedelta(days=hold_days):
            out.append("PLAN %s (%s): %s on %s (%s), %d session(s) away: a hold across it "
                       "carries the gap." % (sym, product or "CNC", e["kind"], e["date"].isoformat(),
                                             e["what"], e["sessions"]))
    return out


def collect_events(fetcher, watch, errors):
    events = []
    for t in sorted(watch):
        if re.match(r"^\d{6}$", t):
            continue
        q = urllib.parse.quote(t, safe="-")
        for url, name, parse, what in ((EVENTS, "events-%s.json", parse_events, "event calendar"),
                                       (CORP_ACTIONS, "actions-%s.json", parse_corp_actions,
                                        "corporate actions")):
            try:
                events += parse(fetcher.get(url % q, name % t, "nse"), t)
            except NewsError as exc:
                if not (fetcher.offline and "no file" in str(exc)):
                    errors.append("%s for %s: %s" % (what, t, exc))
    return events


# ---------------------------------------------------------------- exchange facts

def parse_deals_csv(data, kind):
    """NSE bulk.csv / block.csv (the last trading day) -> rows."""
    import csv
    import io
    text = data.decode("utf-8-sig", "replace") if isinstance(data, bytes) else data
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
        sym = r.get("symbol", "").upper()
        if not sym:
            continue
        try:
            qty = float(r.get("quantity traded", "0").replace(",", ""))
            price = float(re.sub(r"[^\d.]", "", next((v for k, v in r.items() if k.startswith("trade price")), "0")) or 0)
        except ValueError:
            qty, price = 0.0, 0.0
        out.append({"kind": kind, "date": _day(r.get("date")), "symbol": sym,
                    "client": r.get("client name", ""), "side": r.get("buy/sell", "").upper(),
                    "qty": qty, "price": price, "value_cr": qty * price / 1e7})
    return out


def deal_items(rows, watch):
    """Bulk/block deals on your stocks -> items (shown once, marked !, at 17:00 IST that day)."""
    out = []
    for r in rows:
        if r["symbol"] not in watch or not r["date"]:
            continue
        when = _dt.datetime.combine(r["date"], _dt.time(17, 0), IST).astimezone(_dt.timezone.utc)
        title = "%s %s deal: %s %s %s shares at Rs %s (Rs %.1f cr)" % (
            r["symbol"], r["kind"], r["client"].title(), r["side"], inr(r["qty"])[:-3], inr(r["price"]),
            r["value_cr"])
        key = "%s|%s|%s|%s|%s|%s" % (r["kind"], r["date"], r["symbol"], r["client"], r["side"], r["qty"])
        out.append({"id": "deal:" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12],
                    "source": "NSE %s deal" % r["kind"], "kind": "deal", "ticker": r["symbol"],
                    "subject": "%s deal" % r["kind"], "title": title, "summary": "",
                    "link": DEALS_CSV % r["kind"], "time": when, "ann_tags": ["block/bulk deal"],
                    "important": True, "routine": False})
    return out


def parse_fo_ban(data):
    """fo_secban.csv -> set of symbols in the F&O ban period for the trade date in its header."""
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    out = set()
    for line in text.splitlines()[1:]:
        parts = [p.strip() for p in line.split(",") if p.strip()]
        for p in parts:
            if re.match(r"^[A-Z][A-Z0-9&-]{1,19}$", p):
                out.add(p)
    return out


def parse_surveillance(data, label):
    """NSE ASM / GSM report JSON -> {symbol: "ASM long-term stage II"}. The report nests lists by
    framework (long-term, short-term...); any record with a symbol and a stage is read."""
    try:
        doc = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
    except ValueError:
        raise NewsError("%s report is not JSON. %s" % (label, BLOCKED_HELP))
    out = {}

    def walk(node, path):
        if isinstance(node, dict):
            sym = node.get("symbol") or node.get("SYMBOL")
            if sym and isinstance(sym, str):
                stage = next((str(v) for k, v in node.items()
                              if re.search(r"stage|survdesc|indicator", k, re.I) and v), "")
                where = " ".join(p for p in path if p and not p.isdigit() and p != "data")
                out[sym.strip().upper()] = " ".join(x for x in (label, where, stage) if x).strip()
                return
            for k, v in node.items():
                walk(v, path + [str(k)])
        elif isinstance(node, list):
            for v in node:
                walk(v, path)

    walk(doc, [])
    return out


def collect_tradability(fetcher, watch, errors, deals=True):
    """F&O ban, ASM/GSM stage and the last day's bulk/block deals for the watched symbols."""
    status, items = {}, []
    try:
        ban = parse_fo_ban(fetcher.get(FO_BAN, "fo_secban.csv", "archive"))
        for t in watch:
            if t in ban:
                status.setdefault(t, []).append("in the F&O ban period: no new F&O positions, "
                                                "only reducing ones")
    except NewsError as exc:
        if not (fetcher.offline and "no file" in str(exc)):
            errors.append("F&O ban list: %s" % exc)
    for label, url in sorted(SURVEILLANCE.items()):
        try:
            surv = parse_surveillance(fetcher.get(url, "%s.json" % label.lower(), "nse"), label)
            for t in watch:
                if t in surv:
                    status.setdefault(t, []).append("under %s surveillance (%s): higher margins, "
                                                    "possible trade-for-trade" % (label, surv[t]))
        except NewsError as exc:
            if not (fetcher.offline and "no file" in str(exc)):
                errors.append("%s list: %s" % (label, exc))
    if deals:
        for kind in ("bulk", "block"):
            try:
                rows = parse_deals_csv(fetcher.get(DEALS_CSV % kind, "%s.csv" % kind, "archive"), kind)
                items += deal_items(rows, watch)
            except NewsError as exc:
                if not (fetcher.offline and "no file" in str(exc)):
                    errors.append("%s deals: %s" % (kind, exc))
    return status, items


# ---------------------------------------------------------------- reading a filing

def _pdf_strings(content):
    out = []
    for m in re.finditer(rb"\[(.*?)\]\s*TJ|\((.*?)(?<!\\)\)\s*Tj|(T\*|Td|TD|ET)", content, re.S):
        if m.group(3):
            out.append(b" ")
            continue
        chunk = m.group(1) if m.group(1) is not None else b"(" + m.group(2) + b")"
        for s in re.findall(rb"\(((?:\\.|[^\\)])*)\)", chunk, re.S):
            s = re.sub(rb"\\([nrtbf()\\])", lambda x: {b"n": b" ", b"r": b" ", b"t": b" ", b"b": b"",
                                                      b"f": b""}.get(x.group(1), x.group(1)), s)
            s = re.sub(rb"\\(\d{1,3})", lambda x: bytes([int(x.group(1), 8) & 255]), s)
            out.append(s)
    return b"".join(out).decode("latin-1")


def pdf_text(data, limit=6000):
    """Best-effort text of a simple PDF (the letters companies file are mostly text PDFs):
    inflate each stream and read the strings drawn with Tj / TJ. Scans and PDFs with
    embedded custom fonts give little or nothing: then None."""
    if not data or not data.startswith(b"%PDF"):
        return None
    parts = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
        raw = m.group(1)
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
        if b"Tj" in raw or b"TJ" in raw:
            parts.append(_pdf_strings(raw))
        if sum(len(p) for p in parts) > limit:
            break
    text = re.sub(r"\s+", " ", " ".join(parts)).strip()
    return text[:limit] if len(re.findall(r"[A-Za-z]{3,}", text)) >= 15 else None


MONEY = r"(?:Rs\.?|INR|\u20b9)\s*([\d,]+(?:\.\d+)?)\s*(crores?|cr\.?|lakhs?|lacs?|million|billion|/-)?"


def _money(text, near=""):
    rx = (r"(?:%s).{0,80}?%s" % (near, MONEY)) if near else MONEY
    m = re.search(rx, text, re.I | re.S)
    if not m:
        return None
    unit = (m.group(2) or "").lower().rstrip(".")
    unit = {"crores": "cr", "crore": "cr", "lakhs": "lakh", "lacs": "lakh", "lac": "lakh", "/-": ""}.get(unit, unit)
    return ("Rs " + m.group(1) + ((" " + unit) if unit else "")).strip()


TOP_PEOPLE = (r"(?:chief executive|\bCEO\b|managing director|\bMD\b|whole[- ]time director|chief financial|"
              r"\bCFO\b|statutory auditor|\bauditors?\b|chairman|chairperson)")


def grade(it, text=None):
    """HIGH / MEDIUM / LOW for a filing or deal, with a one-line reason, from NSE's subject and
    summary and, when read, the attached PDF. Direction matters: a downgrade is HIGH, a
    reaffirmed rating LOW; a CEO, CFO or auditor leaving is HIGH, an independent director LOW."""
    tags = set(it.get("tags") or it.get("ann_tags") or [])
    body = " ".join(x for x in (it.get("subject"), it.get("summary"), text) if x)
    low = body.lower()
    sym = it.get("ticker")
    if it["kind"] == "deal":
        return "HIGH", "a %s on the exchange: see who and which side" % it.get("subject", "deal")
    if "risk" in tags:
        return "HIGH", "default, insolvency, fraud or a raid: read it now"
    if "rating" in tags:
        if re.search(r"downgrad|revised (?:down|from \w+ to \w+ ?-)|lowered|negative outlook|"
                     r"watch with negative|rating watch negative|outlook.{0,20}negative", low):
            return "HIGH", "credit rating DOWNGRADE or negative outlook"
        if re.search(r"upgrad|revised upward|positive outlook|outlook.{0,20}positive", low):
            return "MEDIUM", "credit rating upgrade or positive outlook"
        if re.search(r"reaffirm|re-affirm|retain|assigned|stable", low):
            return "LOW", "credit rating reaffirmed or assigned, no change"
        return "MEDIUM", "credit rating action: direction not in the text, open the PDF"
    if "results" in tags:
        return "HIGH", "results are out: read the numbers (/india-analyst %s)" % sym
    cg = catalyst_grade(tags, body, sym) if tags & CATALYST_TAGS else None
    if cg:
        return cg
    if "buyback" in tags:
        price = _money(body, r"(?:price|at)")
        return "HIGH", "buyback" + (" at %s" % price if price else "")
    if "regulatory" in tags:
        amt = _money(body, r"penalt|demand|fine")
        if re.search(r"debar|prohibit|restrain|impound|attach|suspend|cancel", low):
            return "HIGH", "regulator's order restricting the company or its people"
        return ("HIGH" if amt else "MEDIUM"), "regulatory order" + (", %s" % amt if amt else "")
    if "management" in tags:
        if re.search(r"resign|cessation|step(?:s|ped)? down|vacat", low) and re.search(TOP_PEOPLE, body, re.I):
            return "HIGH", "a top manager or the auditor is leaving"
        if re.search(TOP_PEOPLE, body, re.I) and re.search(r"appoint", low):
            return "MEDIUM", "a new CEO, MD, CFO or auditor"
        return "LOW", "director or officer change below the top team"
    if "deal" in tags:
        amt = _money(body, r"consideration|value|amount|for|aggregat")
        return "MEDIUM", "deal or restructuring" + (", %s" % amt if amt else "")
    if "dividend/bonus/split" in tags:
        bits = []
        dps = re.search(r"%s\s*(?:per|/)\s*(?:equity\s+)?share" % MONEY, body, re.I)
        if dps:
            bits.append("Rs %s/share" % dps.group(1))
        ratio = re.search(r"(\d+)\s*:\s*(\d+)", body)
        if ratio and re.search(r"bonus|split|sub-?division", low):
            bits.append("ratio %s:%s" % ratio.groups())
        rec = re.search(r"record date.{0,40}?(\d{1,2}[-/ ]\w{3,9}[-/ ,]+\d{4})", body, re.I)
        if rec:
            bits.append("record date %s" % rec.group(1))
        return "MEDIUM", "dividend, bonus or split" + (": " + ", ".join(bits) if bits else "")
    if "board meeting" in tags:
        when = re.search(r"(?:on|dated?)\s+(\w+,?\s*)?(\d{1,2}(?:st|nd|rd|th)?[-/ ]\w{3,9}[-/ ,]+\d{4})", body, re.I)
        what = "to approve results" if re.search(r"result", low) else ""
        return "MEDIUM", " ".join(x for x in ("board meeting", what, "on %s" % when.group(2) if when else "") if x)
    if "capital" in tags and re.search(r"\bqip\b|preferential|rights issue|warrant", low):
        return "MEDIUM", "fresh shares (QIP, preferential, rights or warrants): dilution"
    return "LOW", "no price-sensitive detail found"


def read_filings(fetcher, items, errors, limit=READ_MAX):
    """Open the PDF of the important filings (and management changes), newest first, and grade
    every filing and deal. The grade says when the PDF could not be read."""
    budget = limit
    for it in sorted(items, key=lambda i: i["time"] or _dt.datetime.min.replace(tzinfo=_dt.timezone.utc),
                     reverse=True):
        if it["kind"] not in ("filing", "deal"):
            continue
        text = None
        want = it.get("important") or "management" in (it.get("tags") or [])
        link = it.get("link") or ""
        if want and budget > 0 and link.lower().endswith(".pdf"):
            budget -= 1
            try:
                text = pdf_text(fetcher.get(link, "pdf-" + link.rsplit("/", 1)[-1], "archive"))
                it["read"] = "read" if text else "not readable (scan or embedded fonts)"
            except NewsError as exc:
                if not (fetcher.offline and "no file" in str(exc)):
                    errors.append("filing PDF for %s: %s" % (it["ticker"], exc))
                it["read"] = "not fetched"
        elif it["kind"] == "filing":
            it["read"] = "not opened"
        it["grade"], it["why"] = grade(it, text)
        if text:
            it["excerpt"] = text[:400]
    return items


# ---------------------------------------------------------------- moves: volatility, volume, market

def parse_daily(data, symbol, today=None):
    """Yahoo daily chart -> {"avg_move": mean |%| change of the last 20 finished sessions,
    "avg_volume": their mean volume}. Today's bar is left out."""
    try:
        doc = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
        res = doc["chart"]["result"][0]
        ts, q = res["timestamp"], res["indicators"]["quote"][0]
    except (ValueError, KeyError, IndexError, TypeError):
        raise NewsError("daily chart for %s is not usable" % symbol)
    rows = [(to_ist(_dt.datetime.fromtimestamp(t, _dt.timezone.utc)).date(), c, v)
            for t, c, v in zip(ts, q.get("close") or [], q.get("volume") or []) if c]
    if today is not None:
        rows = [r for r in rows if r[0] < today]
    rows = rows[-21:]
    if len(rows) < 6:
        raise NewsError("daily chart for %s is too short" % symbol)
    moves = [abs(b[1] / a[1] - 1) * 100 for a, b in zip(rows, rows[1:])]
    vols = [r[2] for r in rows[1:] if r[2]]
    return {"avg_move": round(sum(moves) / len(moves), 2),
            "avg_volume": (sum(vols) / len(vols)) if vols else None}


def is_moving(m, move_pct=MOVE_PCT, move_x=MOVE_X):
    """Today's move against the stock's own usual daily move when known (move_x times it, at
    least 1 %), else the fixed move_pct. A price from an earlier session is never moving."""
    if m.get("stale"):
        return False
    if m.get("avg_move"):
        return abs(m["pct"]) >= max(MIN_MOVE, move_x * m["avg_move"])
    return abs(m["pct"]) >= move_pct


def parse_fiidii(data):
    """NSE FII/DII cash market activity -> [(category, date, net Rs cr)]."""
    out = []
    for r in _rows(data):
        try:
            net = float(str(r.get("netValue")).replace(",", ""))
        except ValueError:
            continue
        out.append((clean(r.get("category")).replace("*", "").strip(), clean(r.get("date")), net))
    return out


def collect_market(fetcher, now, errors):
    """The --briefing block: indices, VIX, US, crude, the rupee, FII/DII flows, macro headlines."""
    mkt = {"quotes": [], "flows": [], "headlines": []}
    for label, ysym, name in MARKET:
        try:
            data = fetcher.get(CHART % ("query1", urllib.parse.quote(ysym)), name)
            q = parse_chart(data, label)
            q["label"] = label
            q["stale"] = bool(q.get("time") and to_ist(q["time"]).date() < to_ist(now).date())
            mkt["quotes"].append(q)
        except NewsError as exc:
            if not (fetcher.offline and "no file" in str(exc)):
                errors.append("market %s: %s" % (label, exc))
    for label, ysym, name in SECTOR_MARKET:
        try:
            q = parse_chart(fetcher.get(CHART % ("query1", urllib.parse.quote(ysym)), name), label)
            q["label"], q["sector"] = label, True
            q["stale"] = bool(q.get("time") and to_ist(q["time"]).date() < to_ist(now).date())
            mkt.setdefault("sectors", []).append(q)
        except NewsError:
            pass                              # the sector line is a bonus: a missing index is not an error
    mkt.setdefault("sectors", []).sort(key=lambda q: -q["pct"])
    try:
        mkt["flows"] = parse_fiidii(fetcher.get(FIIDII, "fiidii.json", "nse"))
    except NewsError as exc:
        if not (fetcher.offline and "no file" in str(exc)):
            errors.append("FII/DII flows: %s" % exc)
    try:
        heads = parse_gnews(fetcher.get(GNEWS % urllib.parse.quote_plus(MACRO_QUERY), "gnews-MARKET.xml"),
                            "MARKET")
        heads = tag(heads, {})
        cutoff = now - _dt.timedelta(hours=24)
        heads = [h for h in heads if "macro" in h["tags"] and (h["time"] is None or h["time"] >= cutoff)]
        heads.sort(key=lambda h: h["time"] or now, reverse=True)
        mkt["headlines"] = cluster(heads)[:8]
    except NewsError as exc:
        if not (fetcher.offline and "no file" in str(exc)):
            errors.append("market headlines: %s" % exc)
    return mkt


# ---------------------------------------------------------------- swing: catalysts, read-across, calendar

CATALYST_TAGS = {"order win", "business update", "usfda", "capex", "price hike", "approval"}
SECTOR_MARKET = [("NIFTY IT", "^CNXIT", "mkt-CNXIT.json"), ("NIFTY PHARMA", "^CNXPHARMA", "mkt-CNXPHARMA.json"),
                 ("NIFTY AUTO", "^CNXAUTO", "mkt-CNXAUTO.json"), ("NIFTY METAL", "^CNXMETAL", "mkt-CNXMETAL.json"),
                 ("NIFTY FMCG", "^CNXFMCG", "mkt-CNXFMCG.json"), ("NIFTY ENERGY", "^CNXENERGY", "mkt-CNXENERGY.json"),
                 ("NIFTY REALTY", "^CNXREALTY", "mkt-CNXREALTY.json"), ("NIFTY PSU BANK", "^CNXPSUBANK", "mkt-CNXPSUBANK.json")]
# a macro headline -> the NSE industries (sectors.json) it moves
MACRO_SECTORS = [
    (r"\bcrude\b|\bbrent\b|\boil price", ["Oil Gas & Consumable Fuels", "Chemicals"], "crude: OMCs, paints, chemicals, airlines"),
    (r"\brepo\b|\bRBI\b|\brate cut\b|\brate hike\b|\bMPC\b", ["Financial Services", "Realty", "Automobile and Auto Components"],
     "rates: banks, NBFCs, realty, autos"),
    (r"\brupee\b|\bUSD/INR\b|\bdollar\b", ["Information Technology", "Healthcare"], "the rupee: IT and pharma exporters"),
    (r"\btariff|\bduty\b|\banti-dumping", ["Metals & Mining", "Automobile and Auto Components", "Textiles"],
     "tariffs and duties: metals, autos, textiles"),
    (r"\bmonsoon\b|\brainfall\b|\bkharif\b|\brabi\b", ["Fast Moving Consumer Goods", "Automobile and Auto Components", "Chemicals"],
     "monsoon: FMCG, tractors and two-wheelers, agrochemicals"),
    (r"\bUSFDA\b|\bFDA\b", ["Healthcare"], "USFDA: pharma peers"),
]
METRICS = {}           # ticker -> metrics.json row (india-analyst): trailing revenue for an order's materiality
SECTORS = {}           # symbol -> {"industry", "index"} (india-scanner universe --index nifty500)
HOLIDAYS = set()       # NSE trading holidays (trader-in/holidays.json) for session counts


def load_context(metrics_path=None, sectors_path=None, holidays_path=None):
    """The other skills' files this one reads: metrics.json, sectors.json, holidays.json."""
    METRICS.clear()
    SECTORS.clear()
    HOLIDAYS.clear()
    doc = load_json(metrics_path) if metrics_path else None
    for r in (doc or {}).get("companies", []) if isinstance(doc, dict) else []:
        if r.get("ticker"):
            METRICS[str(r["ticker"]).upper()] = r
    doc = load_json(sectors_path) if sectors_path else None
    if isinstance(doc, dict):
        SECTORS.update({str(k).upper(): v for k, v in (doc.get("symbols") or {}).items() if isinstance(v, dict)})
    doc = load_json(holidays_path) if holidays_path else None
    for row in ((doc or {}).get("CM") or []) if isinstance(doc, dict) else []:
        d = _day(row.get("tradingDate"))
        if d:
            HOLIDAYS.add(d)


def crore_of(text):
    """'Rs 1,250 crore' / 'Rs 45 lakh' / 'INR 2.3 billion' -> rupees crore, or None."""
    m = re.search(MONEY, text or "", re.I)
    if not m:
        return None
    v = float(m.group(1).replace(",", ""))
    unit = (m.group(2) or "").lower()
    if unit.startswith("cr"):
        return v
    if unit.startswith("la"):
        return v / 100.0
    if unit.startswith("million"):
        return v / 10.0
    if unit.startswith("billion"):
        return v * 100.0
    return v / 1e7


def catalyst_grade(tags, body, sym):
    """The swing catalysts: an order's size against the company's trailing revenue (india-analyst metrics.json),
    a USFDA outcome by its direction, a business update, capex, a price hike, an approval. -> (grade, why) or None."""
    low = body.lower()
    if "usfda" in tags:
        if re.search(r"warning letter|import alert|\bOAI\b|official action indicated|form 483 with \d+ observ|"
                     r"\d+ observations|complete response letter|\bCRL\b", body, re.I) and \
                not re.search(r"zero observations|\bnil observations|no observations|\bNAI\b|\bVAI\b", body, re.I):
            return "HIGH", "USFDA: NEGATIVE (warning letter, import alert, OAI or observations)"
        if re.search(r"zero observations|nil observations|no observations|\bNAI\b|\bVAI\b|\bEIR\b|"
                     r"establishment inspection report|final approval|tentative approval", body, re.I):
            return "MEDIUM", "USFDA: POSITIVE (clean inspection, EIR or approval)"
        return "MEDIUM", "USFDA update: direction not in the text, open the PDF"
    if "order win" in tags:
        cr = crore_of(body)
        rev = (METRICS.get(sym) or {}).get("revenue_ttm_cr")
        if cr and rev:
            pct = 100.0 * cr / rev
            g = "HIGH" if pct >= 5 else ("MEDIUM" if pct >= 1 else "LOW")
            return g, "order win Rs %s cr = %.1f %% of trailing revenue (Rs %s cr)" % (_fmt_cr(cr), pct, _fmt_cr(rev))
        if cr:
            return "MEDIUM", ("order win Rs %s cr: no trailing revenue to size it (/india-analyst %s --metrics "
                              "trader-in/metrics.json)" % (_fmt_cr(cr), sym))
        return "MEDIUM", "order win: value not in the text"
    if "price hike" in tags:
        pct = re.search(r"(\d+(?:\.\d+)?)\s*%", body)
        return "MEDIUM", "price hike" + (" of %s %%" % pct.group(1) if pct else "")
    if "business update" in tags:
        g = re.search(r"(?:grew|growth|up|increase[d]?)\s+(?:of\s+)?(\d+(?:\.\d+)?)\s*%", low)
        return "MEDIUM", "business update" + (": growth %s %%" % g.group(1) if g else ": read the numbers")
    if "capex" in tags:
        return "MEDIUM", "capacity / commissioning: " + (_money(body) or "value not in the text")
    if "approval" in tags:
        return "MEDIUM", "a regulatory approval or licence"
    return None


def _fmt_cr(x):
    return ("%.0f" % x) if x >= 100 else ("%.1f" % x)


def read_across(it):
    """'Also touches': same-industry peers (sectors.json) for a company item, the sectors a macro headline moves."""
    out = []
    sym = it.get("ticker")
    tags = set(it.get("tags") or [])
    ind = (SECTORS.get(sym) or {}).get("industry")
    if ind and tags & (CATALYST_TAGS | {"results", "regulatory", "rating", "risk"}) and it.get("grade") in ("HIGH", "MEDIUM"):
        peers = sorted(s for s, v in SECTORS.items() if v.get("industry") == ind and s != sym)
        if peers:
            out.append("%s peers: %s%s" % (ind, ", ".join(peers[:6]), " +%d" % (len(peers) - 6) if len(peers) > 6 else ""))
    if "macro" in tags or it.get("ticker") == "MARKET":
        hay = "%s %s" % (it.get("title", ""), it.get("summary") or "")
        for rx, inds, words in MACRO_SECTORS:
            if re.search(rx, hay, re.I):
                n = sum(1 for v in SECTORS.values() if v.get("industry") in inds)
                out.append(words + ((" (%d names in sectors.json)" % n) if n else ""))
    return out


def last_weekday(year, month, weekday):
    d = _dt.date(year + (month == 12), month % 12 + 1, 1) - _dt.timedelta(days=1)
    while d.weekday() != weekday:
        d -= _dt.timedelta(days=1)
    return d


def market_calendar(today, ahead=AHEAD_DAYS, extra=None):
    """Market-wide dates (symbol "*") for a swing held over them: the NSE monthly F&O expiry (the last Tuesday,
    a day earlier when it is a holiday), the India CPI print (the 12th, 16:00 IST), the Union Budget (1 Feb),
    plus any rows from a calendar file (RBI MPC, US FOMC: their published schedules, kept by you)."""
    rows = []
    end = today + _dt.timedelta(days=ahead)
    y, m = today.year, today.month
    while _dt.date(y, m, 1) <= end:
        exp = last_weekday(y, m, 1)
        while exp.weekday() >= 5 or exp in HOLIDAYS:
            exp -= _dt.timedelta(days=1)
        rows.append({"symbol": "*", "date": exp.isoformat(), "type": "fo_expiry",
                     "note": "NSE monthly F&O expiry (last Tuesday)", "source": "rule"})
        rows.append({"symbol": "*", "date": _dt.date(y, m, 12).isoformat(), "type": "cpi",
                     "note": "India CPI inflation, 16:00 IST (MoSPI, the 12th)", "source": "rule"})
        if m == 2:
            rows.append({"symbol": "*", "date": _dt.date(y, 2, 1).isoformat(), "type": "budget",
                         "note": "Union Budget (1 February)", "source": "rule"})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    for e in extra or []:
        if isinstance(e, dict) and e.get("date") and e.get("type"):
            rows.append({"symbol": "*", "date": str(e["date"]), "type": str(e["type"]),
                         "note": e.get("note") or "", "source": e.get("source") or "your calendar file"})
    return sorted([r for r in rows if today.isoformat() <= r["date"] <= end.isoformat()],
                  key=lambda r: (r["date"], r["type"]))


def merge_market_events(path, rows):
    """Add the market-wide rows to trader-in/events.json (other skills' rows kept, one row per date + type)."""
    doc = load_json(path) or {}
    evs = doc.get("events", []) if isinstance(doc, dict) else (doc or [])
    have = {(str(e.get("symbol")), str(e.get("date")), str(e.get("type"))) for e in evs if isinstance(e, dict)}
    n = 0
    for r in rows:
        k = (r["symbol"], r["date"], r["type"])
        if k not in have:
            evs.append(r)
            have.add(k)
            n += 1
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(dict(doc if isinstance(doc, dict) else {}, events=evs), fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return n


def remember_catalysts(shown, moves, state, now):
    """HIGH / MEDIUM company items with the price at the time: india-scanner's catalyst overlay reads
    state["catalysts"], --followup shows how each has moved since."""
    px = {m["ticker"]: m.get("price") for m in moves or []}
    cat = state.setdefault("catalysts", [])
    have = {(c.get("symbol"), c.get("id")) for c in cat}
    for it in shown:
        if it.get("kind") == "headline" or it.get("grade") not in ("HIGH", "MEDIUM"):
            continue
        sym = it.get("ticker")
        if (sym, it.get("id")) in have:
            continue
        tags = [t for t in it.get("tags") or [] if t in CATALYST_TAGS | IMPORTANT_TAGS]
        cat.append({"symbol": sym, "id": it.get("id"), "date": to_ist(it["time"] or now).date().isoformat(),
                    "tag": (tags or ["filing"])[0], "grade": it["grade"], "why": it.get("why"),
                    "title": it["title"][:140], "price": px.get(sym)})
    cutoff = (to_ist(now).date() - _dt.timedelta(days=KEEP_DAYS)).isoformat()
    state["catalysts"] = [c for c in cat if c.get("date", "") >= cutoff]


def followup_lines(state, moves, today):
    """How each remembered HIGH / MEDIUM item has moved since it came out."""
    px = {m["ticker"]: m for m in moves or []}
    out = []
    for c in sorted(state.get("catalysts", []), key=lambda c: c.get("date", ""), reverse=True):
        m = px.get(c.get("symbol"))
        then, now_px = c.get("price"), (m or {}).get("price")
        try:
            d = _dt.date.fromisoformat(c["date"])
        except (KeyError, ValueError):
            continue
        move = ("%+.1f %% since (%s -> %s)" % (100 * (now_px / then - 1), inr(then), inr(now_px))
                if then and now_px else "price then not recorded" if not then else "no price now")
        out.append("  %s %-10s %-6s %-14s %d session%s ago, %s: %s" % (
            c["date"], c["symbol"], c["grade"], c.get("tag", ""), sessions_until(d, today),
            "" if sessions_until(d, today) == 1 else "s", move, c.get("title", "")[:70]))
    return out


# ---------------------------------------------------------------- the check

def collect_moves(fetcher, watch, errors=None, now=None, history=True):
    """Price against yesterday's close per symbol; with history, also the stock's usual daily
    move and volume (20 sessions) and the move against NIFTY 50."""
    errors = [] if errors is None else errors
    now = now or _dt.datetime.now(_dt.timezone.utc)
    today = to_ist(now).date()
    out = []
    for t in sorted(watch):
        exch = watch[t].get("exchange", "NSE")
        if re.match(r"^\d{6}$", t):
            errors.append("price for %s: a BSE code has no Yahoo symbol; use the trading symbol "
                          "(RELIANCE.BO)" % t)
            continue
        name = "chart-%s.json" % t
        sym = yahoo_symbol(t, exch)
        try:
            try:
                data = fetcher.get(CHART % ("query1", sym), name)
            except NewsError as exc:
                if fetcher.offline or not re.search(r"HTTP (429|5\d\d)|could not reach", str(exc)):
                    raise
                data = fetcher.get(CHART % ("query2", sym), name)
            m = parse_chart(data, t)
            m["stale"] = bool(m.get("time") and to_ist(m["time"]).date() < today)
            out.append(m)
        except NewsError as exc:
            if not (fetcher.offline and "no file" in str(exc)):
                errors.append("price for %s: %s" % (t, exc))
            continue
        if not history:
            continue
        try:
            d = parse_daily(fetcher.get(DAILY % ("query1", sym), "daily-%s.json" % t), t, today)
            m.update(d)
            if d.get("avg_volume") and m.get("volume") and not m["stale"]:
                m["vol_x"] = round(m["volume"] / d["avg_volume"], 2)
        except NewsError as exc:
            if not (fetcher.offline and "no file" in str(exc)):
                errors.append("price history for %s: %s (MOVING uses the fixed %%)" % (t, exc))
    if history and out:
        try:
            nifty = parse_chart(fetcher.get(CHART % ("query1", "%5ENSEI"), "mkt-NIFTY.json"), "NIFTY")
            if not (nifty.get("time") and to_ist(nifty["time"]).date() < today):
                for m in out:
                    if not m["stale"]:
                        m["vs_nifty"] = round(m["pct"] - nifty["pct"], 2)
        except NewsError as exc:
            if not (fetcher.offline and "no file" in str(exc)):
                errors.append("NIFTY 50: %s" % exc)
    return out


def collect(fetcher, watch, state, now, hours=48, nse=True, headlines=True, rss=False,
            errors=None):
    """Every item from every source for the watched symbols (window filtering is later)."""
    errors = [] if errors is None else errors
    names = state.setdefault("names", {})
    for t, w in watch.items():
        if w.get("name"):
            names[t] = w["name"]
    items = []
    start = to_ist(now - _dt.timedelta(hours=max(hours, 24))).strftime("%d-%m-%Y")
    end = to_ist(now).strftime("%d-%m-%Y")
    failed = []
    if nse and not rss:
        for t in sorted(watch):
            if re.match(r"^\d{6}$", t):
                errors.append("NSE announcements for %s: a BSE code; use the NSE symbol" % t)
                continue
            url = NSE_ANN % (urllib.parse.quote(t, safe="-"), start, end)
            try:
                got = parse_nse_announcements(fetcher.get(url, "nse-ann-%s.json" % t, "nse"), t)
                for it in got:
                    if it.get("company"):
                        names.setdefault(t, it["company"])
                items += got
            except NewsError as exc:
                failed.append(t)
                if not (fetcher.offline and "no file" in str(exc)):
                    errors.append("NSE announcements for %s: %s" % (t, exc))
    if nse and (rss or failed):
        wanted = {t: names.get(t) for t in (sorted(watch) if rss else failed)}
        missing = sorted(t for t, n in wanted.items() if not n)
        if missing:
            errors.append("no company name known for %s, so the RSS cannot be matched: add "
                          "\"name\" in the watchlist" % ", ".join(missing))
        try:
            got = parse_nse_rss(fetcher.get(NSE_RSS, "nse-rss.xml", "archive"), wanted)
            items += got
            errors.append("NSE announcements for %s read from the public RSS (it carries today's "
                          "announcements only)" % ", ".join(sorted(wanted)))
        except NewsError as exc:
            errors.append("NSE announcements RSS: %s" % exc)
    if headlines:
        days = max(1, min(30, int(math.ceil(hours / 24.0))))
        for t in sorted(watch):
            company = short_name(names.get(t)) if names.get(t) else None
            query = '"%s"' % company if company else '"%s" NSE share' % t
            url = GNEWS % urllib.parse.quote_plus("%s when:%dd" % (query, days))
            try:
                items += parse_gnews(fetcher.get(url, "gnews-%s.xml" % t), t)
            except NewsError as exc:
                if not (fetcher.offline and "no file" in str(exc)):
                    errors.append("headlines for %s: %s" % (t, exc))
    return items


def mention_patterns(watch, names):
    pats = {}
    for t in watch:
        alts = [r"\b%s\b" % re.escape(t), r"\b(?:NSE|BSE)\s*:\s*%s\b" % re.escape(t)]
        n = short_name(names.get(t) or watch[t].get("name") or "")
        if n and len(n) >= 4:
            alts.append(r"\b%s\b" % re.escape(n).replace(r"\ ", r"[\s-]"))
            first = n.split()[0]
            if (len(first) >= 5 and first.lower() not in GROUP_SIBLINGS
                    and first.lower() not in ("india", "bank")):
                alts.append(r"\b%s\b" % re.escape(first))
        pats[t] = re.compile("|".join(alts), re.I if not t.isalpha() or len(t) > 4 else 0)
    return pats


def other_company(title, name):
    """'Reliance Power shares hit upper circuit' with name 'Reliance Industries' -> 'Reliance Power':
    the headline names a different listed company of the same group. None otherwise."""
    n = short_name(name or "")
    if not n:
        return None
    first = n.split()[0].lower()
    siblings = GROUP_SIBLINGS.get(first)
    if not siblings or re.search(r"\b%s\b" % re.escape(n).replace(r"\ ", r"[\s-]"), title, re.I):
        return None
    for m in re.finditer(r"\b%s\s+(%s)\b" % (re.escape(first), siblings), title, re.I):
        found = "%s %s" % (first, m.group(1).lower())
        if not n.lower().startswith(found):
            return title[m.start():m.end()]
    return None


def tag(items, watch, names=None):
    """Which of your symbols each item touches, and why it matters.

    Headlines also get a relevance: "direct" when the title names the stock, "mention" when
    only the search matched (the story is about something else and mentions the company),
    "other" when the title names another company of the same group (Reliance Power for
    RELIANCE): those are not attributed to the stock."""
    names = names or {}
    pats = mention_patterns(watch, names)
    for it in items:
        hay = "%s %s" % (it["title"], it.get("summary") or "")
        touches = {it["ticker"]} if it["ticker"] in watch else set()
        if it["kind"] == "headline":
            for t, rx in pats.items():
                if rx.search(hay):
                    touches.add(t)
            own = pats.get(it["ticker"])
            other = other_company(it["title"], names.get(it["ticker"])
                                  or (watch.get(it["ticker"]) or {}).get("name"))
            if own is not None and own.search(it["title"]) and not other:
                it["relevance"] = "direct"
            elif other:
                it["relevance"] = "other"
                it["about"] = other
                touches.discard(it["ticker"])
            else:
                it["relevance"] = "mention"
        it["touches"] = sorted(touches)
        if it["kind"] == "headline":
            it["tags"] = [label for label, rx in KEYWORDS if rx.search(hay)]
        else:
            it["tags"] = list(it.get("ann_tags") or [])
    return items


def _tokens(title):
    stop = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "after", "as", "at", "with",
            "its", "is", "are", "by", "from", "share", "shares", "stock", "stocks", "price", "today"}
    return {w for w in re.findall(r"[a-z0-9%]+", title.lower()) if w not in stop and len(w) > 1}


def cluster(items, hours=12, overlap=0.5):
    """One line per story: headlines on the same symbols within `hours` whose words overlap
    by `overlap` (Jaccard) are grouped. The line kept is from a tier-1 publisher when there
    is one, else the earliest; the others are listed in "also" and stay in "members"."""
    out = []
    for it in items:
        if it["kind"] != "headline":
            out.append(it)
            continue
        toks = _tokens(it["title"])
        home = None
        for c in out:
            if c["kind"] != "headline" or set(c["touches"]) != set(it["touches"]):
                continue
            if c["time"] and it["time"] and abs((c["time"] - it["time"]).total_seconds()) > hours * 3600:
                continue
            ct = c.setdefault("_toks", _tokens(c["title"]))
            if toks and ct and len(toks & ct) / float(len(toks | ct)) >= overlap:
                home = c
                break
        if home is None:
            it["_toks"] = toks
            it.setdefault("also", [])
            it.setdefault("members", [])
            out.append(it)
            continue
        lead = home
        if TIER1.search(it.get("publisher") or "") and not TIER1.search(home.get("publisher") or ""):
            idx = out.index(home)
            it["_toks"], it["also"] = home["_toks"], home["also"] + [home.get("publisher") or "?"]
            it["members"] = home["members"] + [home]
            out[idx] = it
            lead = it
        else:
            lead["also"].append(it.get("publisher") or "?")
            lead["members"].append(it)
    for c in out:
        c.pop("_toks", None)
    return out


def dedupe(items):
    """One item per story: same id, or same link, or same title the same day."""
    seen, out = {}, []
    for it in items:
        keys = [it["id"], it["link"] if it["link"] != NSE_ANN_PAGE else "",
                "%s|%s|%s" % (it["kind"], re.sub(r"\W+", " ", it["title"].lower()).strip(),
                              it["time"].date() if it["time"] else "")]
        if it["kind"] == "filing" and it["time"] and it.get("subject"):
            # the same announcement read from the API one run and the RSS the next
            keys.append("filing|%s|%s|%s" % (it["ticker"], it["subject"].lower(),
                                             it["time"].strftime("%Y%m%d%H%M")))
        hit = next((seen[k] for k in keys if k and k in seen), None)
        if hit is not None:
            for t in it.get("touches", []):
                if t not in hit["touches"]:
                    hit["touches"].append(t)
            hit["touches"].sort()
            continue
        for k in keys:
            if k:
                seen[k] = it
        out.append(it)
    return out


def fingerprint(it):
    return hashlib.sha1(it["id"].encode("utf-8")).hexdigest()[:16]


def select(items, state, now, hours=48, show_all=False, routine=False, loose=False):
    """Items within the window; only unseen ones unless show_all; routine filings
    (lost share certificates, newspaper copies, trading window) only with routine=True;
    headlines about another company of the same group only with loose=True.
    Every item that could be shown is marked "eligible": only those are remembered."""
    seen = state.setdefault("seen", {})
    cutoff = now - _dt.timedelta(hours=hours)
    ahead = now + _dt.timedelta(minutes=10)  # a pinned --now: nothing from after it
    out = []
    for it in items:
        it["eligible"] = False
        if it["time"] is not None and (it["time"] < cutoff or it["time"] > ahead):
            continue
        if it.get("routine") and not routine:
            continue
        if it.get("relevance") == "other" and not loose:
            continue
        it["eligible"] = True
        fp = fingerprint(it)
        it["new"] = fp not in seen
        if it["new"] or show_all:
            out.append(it)
    out.sort(key=lambda i: (i["time"] or now), reverse=True)
    return out


def remember(items, state, now):
    """Mark as seen what could have been shown. Items outside the window, routine filings and
    other companies' headlines were not shown, so they stay unseen for a wider check later."""
    seen = state.setdefault("seen", {})
    stamp = now.isoformat()
    for it in items:
        if it.get("eligible", True):
            seen.setdefault(fingerprint(it), stamp)
    cutoff = (now - _dt.timedelta(days=KEEP_DAYS)).isoformat()
    state["seen"] = {k: v for k, v in seen.items() if v >= cutoff}
    state["last_check"] = stamp


def inr(v):
    """1234567.5 -> '12,34,567.50' (Indian digit grouping)."""
    neg = v < 0
    whole, frac = ("%.2f" % abs(v)).split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = ",".join(re.findall(r"\d{1,2}(?=(?:\d{2})*$)", head))
        whole = head + "," + tail
    return ("-" if neg else "") + whole + "." + frac


def render_moves(moves, move_pct=MOVE_PCT, move_x=MOVE_X, status=None):
    status = status or {}
    out = []
    for m in moves:
        flag = "MOVING" if is_moving(m, move_pct, move_x) else ""
        when = (" at %s IST" % to_ist(m["time"]).strftime("%H:%M")) if m.get("time") else ""
        if m.get("stale"):
            when = (" (last session, %s IST: the market has not opened since)"
                    % to_ist(m["time"]).strftime("%d %b %H:%M"))
        extra = []
        if m.get("avg_move") and not m.get("stale"):
            extra.append("%.1fx its usual %.1f%% day" % (abs(m["pct"]) / m["avg_move"], m["avg_move"]))
        if m.get("vol_x"):
            extra.append("volume so far %.1fx an average day" % m["vol_x"])
        if m.get("vs_nifty") is not None:
            extra.append("%+.2f%% vs NIFTY 50" % m["vs_nifty"])
        line = "%-10s Rs %s %+.2f%% vs yesterday's close Rs %s%s" % (
            m["ticker"] + (" (BSE)" if m.get("exchange") == "BSE" else ""), inr(m["price"]),
            m["pct"], inr(m["prev_close"]), when)
        line = line.replace("Rs ", "₹", 2)
        if extra:
            line += " | " + ", ".join(extra)
        out.append(line + ("  " + flag if flag else "  "))
        for s in status.get(m["ticker"], []):
            out.append("           ! %s" % s)
    for t in sorted(set(status) - {m["ticker"] for m in moves}):
        for s in status[t]:
            out.append("%-10s ! %s" % (t, s))
    return out


def render_market(mkt):
    out = ["MARKET"]
    for q in mkt.get("quotes", []):
        lvl = ("%.2f" % q["price"]) if q["label"] in ("USD/INR", "INDIA VIX") else inr(q["price"])
        out.append("  %-11s %s %+.2f%%%s" % (q["label"], lvl, q["pct"],
                                             "  (last session)" if q.get("stale") else ""))
    if mkt.get("sectors"):
        out.append("  Sectors:    " + ", ".join("%s %+.2f%%" % (q["label"].replace("NIFTY ", ""), q["pct"])
                                                for q in mkt["sectors"]))
    for cat, day, net in mkt.get("flows", []):
        out.append("  %-11s net %s Rs %s cr (%s, cash market, provisional)"
                   % (cat[:11], "bought" if net >= 0 else "sold", inr(abs(net)), day))
    if mkt.get("headlines"):
        out.append("  Macro headlines (24h):")
        for h in mkt["headlines"]:
            when = to_ist(h["time"]).strftime("%d %b %H:%M") if h["time"] else "?"
            more = (" (+%d more)" % len(h["also"])) if h.get("also") else ""
            out.append("    %s  %s - %s%s" % (when, h["title"], h.get("publisher") or "", more))
            for x in read_across(h):
                out.append("      also touches: %s" % x)
            out.append("      %s" % h["link"])
    return out


def render_upcoming(events, warnings):
    if not events and not warnings:
        return []
    out = ["UPCOMING (NSE event calendar and corporate actions)"]
    for e in events:
        away = "today" if e["sessions"] == 0 else "in %d session%s" % (e["sessions"], "" if e["sessions"] == 1 else "s")
        out.append("  %s %s  %-10s %-13s %s%s, %s" % (
            "!" if e["gaps"] else " ", e["date"].strftime("%a %d %b"), e["symbol"], e["kind"], e["what"],
            (" (%s)" % e["detail"]) if e["detail"] and e["kind"] == "ex-date" else "", away))
    for w in warnings:
        out.append("  %s" % w)
    return out


def render(items, errors, now, moves=None, move_pct=MOVE_PCT, move_x=MOVE_X, status=None,
           events=None, warnings=None, market=None, quiet=None, hidden=0):
    out = []
    if market:
        out += render_market(market) + [""]
    lines = render_moves(moves or [], move_pct, move_x, status)
    if lines:
        out += lines + [""]
    up = render_upcoming(events or [], warnings or [])
    if up:
        out += up + [""]
    first = [i for i in items if i.get("grade") == "HIGH"]
    if first:
        out.append("READ FIRST")
        for it in first:
            out.append("  %s %s: %s" % (",".join(it["touches"]) or it["ticker"], it["why"], it["title"][:110]))
        out.append("")
    if not items:
        out.append("Nothing new.")
    for it in items:
        when = to_ist(it["time"]).strftime("%Y-%m-%d %H:%M IST") if it["time"] else "time unknown"
        mark = "!" if it.get("important") else ("~" if it.get("relevance") == "mention" else " ")
        who = ",".join(it["touches"]) or it["ticker"]
        src = it["source"] if it["kind"] != "headline" else (it.get("publisher") or it["source"])
        out.append("%s %s  %-10s %-14s %s" % (mark, when, who, src[:14], it["title"]))
        extra = []
        if it.get("grade"):
            extra.append("grade: %s (%s)" % (it["grade"], it["why"]))
        if it.get("read") and it["read"] != "not opened":
            extra.append("PDF %s" % it["read"])
        if it["tags"]:
            extra.append("tags: " + ", ".join(it["tags"]))
        if it.get("also"):
            extra.append("also: " + ", ".join(sorted(set(it["also"]))[:6])
                         + (" +%d" % (len(set(it["also"])) - 6) if len(set(it["also"])) > 6 else ""))
        extra.append(it["link"])
        out.append("      " + "  ".join(extra))
        for x in it.get("read_across") or []:
            out.append("      also touches: " + x)
    for t in quiet or []:
        out.append("MOVING, NO NEWS FOUND: %s moved with no filing, deal or headline in the last 24 hours "
                   "here. Check the sector, a block deal after the close, or a filing not yet out." % t)
    if hidden:
        out.append("note: %d headline(s) about other companies of the same group hidden (--loose shows "
                   "them)" % hidden)
    for e in errors:
        out.append("note: %s" % e)
    out.append("Checked %s. Headlines are leads, not facts; open the filing or the story before "
               "acting. Not financial advice." % to_ist(now).strftime("%Y-%m-%d %H:%M IST"))
    text = "\n".join(out) + "\n"
    return text.replace("₹", "₹")


def _json_ready(items):
    out = []
    for it in items:
        d = {k: v for k, v in it.items() if k not in ("ann_tags", "members", "eligible")}
        d["time"] = it["time"].isoformat() if it["time"] else None
        d["time_ist"] = to_ist(it["time"]).strftime("%Y-%m-%d %H:%M") if it["time"] else None
        if it.get("also"):
            d["also"] = sorted(set(it["also"]))
        out.append(d)
    return out


def _event_json(e):
    return dict(e, date=e["date"].isoformat())


def no_news(moves, items, now, move_pct, move_x):
    """MOVING symbols with nothing (seen or not) touching them in the last 24 hours."""
    since = now - _dt.timedelta(hours=24)
    covered = set()
    for it in items:
        if it.get("relevance") == "other":
            continue
        if it["time"] is None or it["time"] >= since:
            covered.update(it.get("touches") or [it["ticker"]])
    return [m["ticker"] for m in moves if is_moving(m, move_pct, move_x) and m["ticker"] not in covered]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--symbols", "--tickers", nargs="*", dest="symbols",
                    help="NSE symbols; default: watchlist + plan + portfolio")
    ap.add_argument("--portfolio", default="trader-in/portfolio.json")
    ap.add_argument("--watchlist", default="trader-in/watchlist.json")
    ap.add_argument("--plan", default="trader-in/plan.json")
    ap.add_argument("--state", default="trader-in/state/news.json")
    ap.add_argument("--hours", type=float, default=48, help="ignore items older than this")
    ap.add_argument("--all", action="store_true", help="show seen items too")
    ap.add_argument("--routine", action="store_true",
                    help="also show routine filings (lost share certificates, newspaper copies)")
    ap.add_argument("--loose", action="store_true",
                    help="also show headlines about other companies of the same group")
    ap.add_argument("--no-nse", action="store_true", help="headlines only")
    ap.add_argument("--rss", action="store_true",
                    help="read NSE announcements from the public RSS only (no cookie, today only)")
    ap.add_argument("--no-headlines", action="store_true", help="NSE announcements only")
    ap.add_argument("--no-moves", action="store_true", help="skip the price line per symbol")
    ap.add_argument("--no-history", action="store_true",
                    help="skip price history (usual move, volume, vs NIFTY): MOVING uses --move-pct")
    ap.add_argument("--move-pct", type=float, default=MOVE_PCT,
                    help="flag a move this big (percent) when there is no price history")
    ap.add_argument("--move-x", type=float, default=MOVE_X,
                    help="flag a move this many times the stock's usual daily move")
    ap.add_argument("--no-events", action="store_true", help="skip the event calendar")
    ap.add_argument("--ahead", type=int, default=AHEAD_DAYS, help="days of upcoming events")
    ap.add_argument("--hold-days", type=int, default=HOLD_DAYS,
                    help="days a CNC plan is assumed held, for the event warning")
    ap.add_argument("--no-exchange", action="store_true",
                    help="skip F&O ban, ASM/GSM and bulk/block deals")
    ap.add_argument("--no-read", action="store_true", help="do not open filing PDFs")
    ap.add_argument("--read-max", type=int, default=READ_MAX, help="filing PDFs opened per run")
    ap.add_argument("--briefing", action="store_true",
                    help="start with the market: indices, VIX, US, crude, rupee, FII/DII, macro news")
    ap.add_argument("--offline", metavar="DIR")
    ap.add_argument("--now", help="ISO time, for reproducible runs")
    ap.add_argument("--dry-run", action="store_true", help="do not update the state file")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--metrics", default="trader-in/metrics.json",
                    help="india-analyst's metrics.json: an order win against trailing revenue")
    ap.add_argument("--sectors", default="trader-in/sectors.json",
                    help="india-scanner's sectors.json: the peers an item also touches")
    ap.add_argument("--holidays", default="trader-in/holidays.json", help="NSE holidays, for session counts")
    ap.add_argument("--market-calendar", action="store_true",
                    help="swing: list the market-wide dates ahead (F&O expiry, CPI, Budget, your RBI / FOMC file) "
                         "and add them to --events-out as symbol \"*\" rows")
    ap.add_argument("--calendar", metavar="FILE", help="your RBI MPC / FOMC dates: {\"events\": [{date, type, note}]}")
    ap.add_argument("--events-out", default="trader-in/events.json")
    ap.add_argument("--followup", action="store_true",
                    help="how each HIGH / MEDIUM catalyst of the last 30 days has moved since it came out")
    args = ap.parse_args(argv)

    known = watch_from_files(args.portfolio, args.watchlist, args.plan)
    if args.symbols:
        watch = {}
        for raw in args.symbols:
            sym, exch = parse_symbol(raw)
            watch[sym] = {"name": (known.get(sym) or {}).get("name"), "exchange": exch}
    elif args.symbols is not None and args.briefing:
        watch = {}  # --briefing --symbols: the market alone
    else:
        watch = known
    if not watch and not args.briefing:
        print("news: no symbols. Pass --symbols, or run /india-scanner first (it writes "
              "trader-in/watchlist.json), or use --briefing for the market alone.", file=sys.stderr)
        return 2
    now = parse_time(args.now) if args.now else _dt.datetime.now(_dt.timezone.utc)
    today = to_ist(now).date()
    state = load_json(args.state) or {}
    load_context(args.metrics, args.sectors, args.holidays)
    if args.market_calendar:
        extra = load_json(args.calendar) if args.calendar else None
        extra = (extra.get("events", []) if isinstance(extra, dict) else extra) or []
        rows = market_calendar(today, args.ahead, extra)
        n = merge_market_events(args.events_out, rows) if not args.dry_run else 0
        if args.json:
            print(json.dumps({"market_calendar": rows, "added": n, "events": args.events_out}, indent=2))
            return 0
        print("MARKET CALENDAR (next %d days; symbol \"*\" rows for every swing held over them)" % args.ahead)
        for r in rows:
            k = sessions_until(today, _dt.date.fromisoformat(r["date"]))
            print("  %s  %-10s %s (%d session%s away)%s" % (r["date"], r["type"], r["note"], k, "" if k == 1 else "s",
                                                           "" if r["source"] == "rule" else "  [%s]" % r["source"]))
        if not args.calendar:
            print("  RBI MPC and US FOMC dates are not built in: put their published schedules in a file "
                  "({\"events\": [{\"date\", \"type\": \"rbi_mpc\" or \"fomc\", \"note\"}]}) and pass --calendar FILE.")
        if not args.dry_run:
            print("Added %d new row%s to %s (india-risk, india-exit and india-alerts read them)."
                  % (n, "" if n == 1 else "s", args.events_out))
        return 0
    errors = []
    fetcher = Fetcher(offline=args.offline)
    market = collect_market(fetcher, now, errors) if args.briefing else None
    moves = [] if args.no_moves or not watch else collect_moves(fetcher, watch, errors, now,
                                                                 history=not args.no_history)
    for m in moves:  # Yahoo knows the company name: it helps the RSS match and the news search
        if m.get("name") and not watch[m["ticker"]].get("name"):
            state.setdefault("names", {}).setdefault(m["ticker"], m["name"])
    events, warnings = [], []
    if watch and not args.no_events and not args.no_nse:
        events = upcoming(collect_events(fetcher, watch, errors), today, args.ahead)
        warnings = plan_warnings(events, load_json(args.plan), today, args.hold_days)
    status, deals = ({}, []) if (args.no_exchange or not watch) else collect_tradability(fetcher, watch, errors)
    items = collect(fetcher, watch, state, now, hours=args.hours, nse=not args.no_nse,
                    headlines=not args.no_headlines, rss=args.rss, errors=errors) if watch else []
    items = dedupe(tag(items + deals, watch, state.get("names")))
    shown = select(items, state, now, hours=args.hours, show_all=args.all, routine=args.routine,
                   loose=args.loose)
    read_filings(fetcher, [] if args.no_read else shown, errors, args.read_max)
    for it in shown:
        if it["kind"] != "headline" and not it.get("grade"):
            it["grade"], it["why"] = grade(it)
        ra = read_across(it)
        if ra:
            it["read_across"] = ra
    shown = cluster(shown)
    shown.sort(key=lambda i: (i["time"] or now), reverse=True)
    hidden = sum(1 for i in items if i.get("relevance") == "other" and not args.loose
                 and i["time"] is not None and i["time"] >= now - _dt.timedelta(hours=args.hours))
    # with a feed switched off, "no news" would only mean "not looked"
    quiet = [] if (args.no_headlines or args.no_nse) else no_news(moves, items, now, args.move_pct,
                                                                  args.move_x)
    state["upcoming"] = [_event_json(e) for e in events]
    if args.json:
        mv = [dict(m, time=m["time"].isoformat() if m.get("time") else None,
                   moving=is_moving(m, args.move_pct, args.move_x), status=status.get(m["ticker"], []))
              for m in moves]
        mk = None
        if market:
            mk = {"quotes": [dict(q, time=q["time"].isoformat() if q.get("time") else None)
                             for q in market["quotes"]],
                  "flows": [{"category": c, "date": d, "net_cr": n} for c, d, n in market["flows"]],
                  "headlines": _json_ready(market["headlines"])}
        print(json.dumps({"checked": now.isoformat(), "timezone": "IST (UTC+05:30)", "market": mk,
                          "moves": mv, "tradability": status,
                          "upcoming": [_event_json(e) for e in events], "plan_warnings": warnings,
                          "items": _json_ready(shown), "moving_no_news": quiet,
                          "hidden_other_company": hidden, "notes": errors}, indent=2,
                         ensure_ascii=False))
    else:
        sys.stdout.write(render(shown, errors, now, moves, args.move_pct, args.move_x, status,
                                events, warnings, market, quiet, hidden))
    remember_catalysts(shown, moves, state, now)
    if args.followup and not args.json:
        fl = followup_lines(state, moves, today)
        sys.stdout.write(("FOLLOW-UP: the catalysts of the last %d days, and the move since\n" % KEEP_DAYS
                          + "\n".join(fl) + "\n") if fl else "FOLLOW-UP: no HIGH / MEDIUM catalysts remembered yet.\n")
    if not args.dry_run:
        remember(items, state, now)
        folder = os.path.dirname(args.state)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(args.state, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
    if market:
        return 0
    return 0 if any(i["new"] for i in shown) else 1


if __name__ == "__main__":
    sys.exit(main())
