#!/usr/bin/env python3
"""Order tickets and the decision log for india-broker. Standard library only. Python 3.9+.

This tool never talks to a broker and never places anything. It does its
work around the one moment that matters, your yes:

  show      renders each proposed order as a plain-English ticket plus the
            exact Kite MCP calls Claude would make: place_order for the entry,
            then the exit legs (MIS: place_order SL-M + place_order LIMIT;
            CNC: place_gtt_order two-leg). An order is READY only if
            india-risk passed THIS exact order today (matched by fingerprint)
            and nobody has decided on it yet.
  approve   records your explicit yes for ONE order, with your reply word for
            word. It refuses "yes to all", "sure", "ok", a yes that names a
            different stock or amount, and any order that is not READY.
            PAPER ("paper": true, the default): Zerodha has no paper account,
            so approve records a SIMULATED fill here and nothing goes to Kite.
  decline   records a no.
  result    LIVE only: records what happened after Claude's Allow once / Deny
            card: placed (with Kite's order_id), denied, or failed.
  exits     prints the exit-leg calls for a filled entry (with the fill price
            as the GTT last_price for CNC).
  fill      records a fill in trader-in/portfolio.json (cash and shares).
  flatten   builds a SELL ticket that closes a symbol's position by flat_by.
            It still goes through india-risk and your yes.
  log       prints today's decisions.
  reconcile compares a saved Kite get_positions (and get_orders) answer with what the pack
            recorded. It finds exit legs left open on a position that is already flat (an
            SL-M that would SELL shares you no longer hold and open a short) and positions
            the pack does not know about, prints the cancel_order calls that fix them, and
            writes trader-in/state/reconcile.json, which india-risk needs before a LIVE entry.
  panic     the kill switch: from saved get_positions / get_orders answers, the cancel_order
            calls for every open pack exit leg and one MARKET SELL ticket per open MIS position,
            written to trader-in/orders.json for india-risk (exits always pass) and your yes,
            one order at a time.
  journal   your trades from the fills in the log: each round trip with its R multiple, the
            slippage from the plan's entry, charges, and the totals: win rate (with a 90 %
            interval), average R, expectancy, worst drawdown, by setup and by stock.
  paper-run PAPER: walks saved 5- or 1-minute bars (Yahoo chart or Kite candles) from the
            fill onwards and fills the stop, the target or the flat-by exit itself, stop first
            when one bar touches both, so paper results do not depend on someone watching.

Exit legs. "exit_mode": "both" places the SL-M stop and the LIMIT target after the fill;
they do not cancel each other. "stop-only" (config.example.json) places only the
protective SL-M: the target is an alert (india-alerts), and when it rings you cancel the
SL-M first and then sell. No leg can be left behind to open a short.

    python3 ticket.py show
    python3 ticket.py approve --index 1 --reply "yes"
    python3 ticket.py result --index 1 --status placed --broker-id 2610190001 --filled-qty 30 --filled-price 1228.10
    python3 ticket.py fill --symbol RELIANCE --side sell --qty 30 --price 1240.30
    python3 ticket.py flatten --symbol RELIANCE --qty 30
    python3 ticket.py log

Everything is written to trader-in/state/broker.json (append only). Dates are
IST dates; --now "2026-10-19 09:50" pins the clock.
"""

import argparse
import datetime
import gzip
import hashlib
import json
import math
import os
import re
import sys

# Kite MCP (github.com/zerodha/kite-mcp-server, mcp/post_tools.go; hosted https://mcp.kite.trade/mcp v0.3.2,
# tools/list read 2026-10-23). Same tuples as india-risk/check.py.
KITE_FIELDS = ("variety", "exchange", "tradingsymbol", "transaction_type", "quantity", "product",
               "order_type", "price", "validity", "validity_ttl", "disclosed_quantity", "trigger_price",
               "iceberg_legs", "iceberg_quantity", "tag")
GTT_FIELDS = ("exchange", "tradingsymbol", "transaction_type", "product", "trigger_type",
              "trigger_value", "quantity", "limit_price", "upper_trigger_value", "upper_quantity",
              "upper_limit_price", "lower_trigger_value", "lower_quantity", "lower_limit_price")
GTT_CALL_FIELDS = ("exchange", "tradingsymbol", "last_price", "transaction_type", "product", "trigger_type",
                   "trigger_value", "quantity", "limit_price", "upper_trigger_value", "upper_quantity",
                   "upper_limit_price", "lower_trigger_value", "lower_quantity", "lower_limit_price")
INT_FIELDS = ("quantity", "validity_ttl", "disclosed_quantity", "iceberg_legs", "iceberg_quantity",
              "upper_quantity", "lower_quantity")
VALIDITY_WORDS = {"DAY": "good for today", "IOC": "immediate or cancel", "TTL": "for a few minutes"}
DP_CHARGE = 15.93          # CDSL DP charge per scrip per delivery-sell day (Zerodha Rs 13.50 + 18 % GST)
YES_WORDS = ("yes", "y")
BATCH_WORDS = {"all", "every", "everything", "rest", "remaining", "them", "both", "batch", "each"}
DOUBT_WORDS = {"no", "not", "dont", "don't", "wait", "cancel", "stop", "but", "maybe", "later",
               "hold", "unless", "if"}


class TicketError(Exception):
    pass


# ---------------------------------------------------------------- time (IST is UTC+05:30, no DST)

def to_ist(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=5, minutes=30)


def ist_to_utc(local):
    return local.replace(tzinfo=None) - datetime.timedelta(hours=5, minutes=30)


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is taken as IST."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise TicketError("--now wants a time like \"2026-10-19 09:50\" (IST) or ...Z (UTC)")
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def ist_iso(now_utc):
    """naive UTC -> "2026-10-19T09:50:00+05:30"."""
    return to_ist(now_utc).replace(microsecond=0).isoformat() + "+05:30"


# ---------------------------------------------------------------- session rules (CAS) and Kite files (shared block)
# Since 2026-08-03 NSE runs a closing auction (CAS, 15:15-15:35) for stocks with F&O contracts: their continuous
# trading ends at 15:15 and Zerodha squares off MIS at 15:12 (non-CAS: 15:30 and 15:25; ₹50 + GST an order).
# Unknown CAS status uses the stricter CAS rules. Same block in india-budget, india-risk and india-broker.

CAS_START = datetime.date(2026, 8, 3)
SOURCE_WORDS = {"kite": "Kite, live", "kite-candles": "Kite candles", "yahoo": "Yahoo, free, can lag",
                "plan": "the plan", "manual": "typed in", "limit": "the limit price"}


def session_rules(cas, day):
    """Session times for one symbol on one day. cas: True / False / None (unknown -> strict)."""
    if isinstance(day, str):
        day = datetime.date.fromisoformat(day[:10])
    strict = cas is not False and day >= CAS_START
    return {
        "open": "09:15",
        "close": "15:15" if strict else "15:30",        # end of continuous trading
        "square_off": "15:12" if strict else "15:25",   # Zerodha MIS auto square-off
        "flat_by_default": "15:00" if strict else "15:10",
        "no_entries_after_default": "14:45",
        "bars_5m": 72 if strict else 75,
        "cas": cas, "label": "CAS stock (F&O): continuous trading ends 15:15, Zerodha squares off MIS at 15:12"
                             if strict else "non-CAS stock: trades to 15:30, Zerodha squares off MIS at 15:25",
    }


def load_fo_list(path):
    """trader-in/fo_list.txt (one symbol a line, first line '# fetched YYYY-MM-DD') or NSE's fo_mktlots.csv
    -> (set of CAS symbols, fetched date or None). Index rows (UNDERLYING starting with NIFTY) are skipped."""
    if not path or not os.path.exists(path):
        return None, None
    syms, fetched = set(), None
    with open(path, encoding="utf-8", errors="replace") as fh:
        lines = fh.read().splitlines()
    if path.lower().endswith(".csv") or (lines and "," in lines[0]):
        for line in lines:
            cells = [c.strip() for c in line.split(",")]
            if len(cells) < 2 or not cells[1] or cells[1].upper() == "SYMBOL":
                continue
            if cells[0].upper().startswith("NIFTY") or cells[0].upper() == "UNDERLYING":
                continue
            syms.add(cells[1].upper())
        m = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(path))
        fetched = m.group(1) if m else None
    else:
        for line in lines:
            line = line.strip()
            if line.startswith("#"):
                m = re.search(r"(\d{4}-\d{2}-\d{2})", line)
                if m and not fetched:
                    fetched = m.group(1)
            elif line:
                syms.add(line.upper())
    return syms, fetched


def cas_status(sym, plan=None, cfg=None, fo=None, flag=None):
    """(True / False / None, where it came from) for a symbol. Order: --cas, the plan, the config lists,
    the F&O list; else None (unknown -> the strict rules)."""
    sym = str(sym or "").upper()
    if flag in ("yes", "no"):
        return flag == "yes", "--cas %s" % flag
    if isinstance(plan, dict) and isinstance(plan.get("cas"), bool):
        return plan["cas"], "the plan"
    cfg = cfg or {}
    if sym in {str(s).upper() for s in cfg.get("non_cas_symbols") or []}:
        return False, "non_cas_symbols in the config"
    if sym in {str(s).upper() for s in cfg.get("cas_symbols_extra") or []}:
        return True, "cas_symbols_extra in the config"
    if fo is not None:
        return sym in fo, "the NSE F&O list"
    return None, "unknown (no F&O list): the stricter CAS rules apply"


def resolve_flat_by(value, rules):
    """(HH:MM, warning or None). "auto" or empty -> the symbol's flat_by_default; a time at or after the
    square-off is clamped to the default."""
    v = str(value or "auto").strip()
    if v.lower() == "auto":
        return rules["flat_by_default"], None
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", v):
        return rules["flat_by_default"], "flat_by %r is not HH:MM: using %s" % (value, rules["flat_by_default"])
    if v >= rules["square_off"]:
        return rules["flat_by_default"], ("flat_by %s is at or after Zerodha's %s MIS square-off for this stock: "
                                          "using %s" % (v, rules["square_off"], rules["flat_by_default"]))
    return v, None


def _kite_key(key):
    k = str(key).upper()
    exch, sym = (k.split(":", 1) if ":" in k else ("NSE", k))
    return exch, sym


def load_kite_ltp(doc):
    """A Kite get_ltp / get_quotes answer ({"NSE:RELIANCE": {"last_price": 1190, "ohlc": {"close": ...}}},
    maybe wrapped in "data") -> {"NSE:RELIANCE": {"price", "prev_close", "time"}}."""
    if isinstance(doc, dict) and isinstance(doc.get("data"), dict):
        doc = doc["data"]
    out = {}
    for key, v in (doc or {}).items() if isinstance(doc, dict) else []:
        if not isinstance(v, dict) or _f(v.get("last_price")) is None:
            continue
        exch, sym = _kite_key(key)
        out["%s:%s" % (exch, sym)] = {"price": float(v["last_price"]),
                                      "prev_close": _f((v.get("ohlc") or {}).get("close")),
                                      "time": v.get("last_trade_time") or v.get("timestamp")}
    return out


def kite_lookup(table, sym, exch="NSE"):
    """The Kite row for a symbol: its own exchange first, then NSE (BSE follows NSE)."""
    if not table:
        return None
    sym = str(sym).upper()
    return table.get("%s:%s" % (str(exch or "NSE").upper(), sym)) or table.get("NSE:" + sym)


def parse_price_args(values):
    """['RELIANCE=1227.8', 'BSE:RELIANCE=1228'] -> {"NSE:RELIANCE": {"price": 1227.8, ...}} (typed in by Claude
    from a Kite get_ltp it just made)."""
    out = {}
    for v in values or []:
        if "=" not in str(v):
            raise ValueError("--price wants SYMBOL=PRICE, like RELIANCE=1227.8")
        k, p = str(v).rsplit("=", 1)
        exch, sym = _kite_key(k)
        price = _f(p.replace(",", "").replace("₹", ""))
        if price is None or price <= 0:
            raise ValueError("--price %s: %r is not a price" % (k, p))
        out["%s:%s" % (exch, sym)] = {"price": price, "prev_close": None, "time": None}
    return out


def load_kite_instrument(path):
    """A Kite search_instruments answer ({"data": [{tradingsymbol, exchange, tick_size, lower_circuit_limit,
    upper_circuit_limit, series}]}) -> ({"NSE:RELIANCE": {...}}, date YYYY-MM-DD). The circuit limits are for
    ONE day: the file's "fetched" date, else a date in its name, else its modified date (IST)."""
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    rows = doc.get("data") if isinstance(doc, dict) else doc
    if isinstance(rows, dict):
        rows = [rows]
    out = {}
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("tradingsymbol"):
            continue
        out["%s:%s" % (str(r.get("exchange") or "NSE").upper(), str(r["tradingsymbol"]).upper())] = {
            "tick": _f(r.get("tick_size")), "lower": _f(r.get("lower_circuit_limit")) or None,
            "upper": _f(r.get("upper_circuit_limit")) or None, "series": str(r.get("series") or "").upper(),
            "token": r.get("instrument_token")}
    day = str(doc.get("fetched"))[:10] if isinstance(doc, dict) and doc.get("fetched") else None
    if not day:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(path))
        day = m.group(1) if m else None
    if not day:
        mt = datetime.datetime.utcfromtimestamp(os.path.getmtime(path)) + datetime.timedelta(hours=5, minutes=30)
        day = mt.date().isoformat()
    return out, day


# ---------------------------------------------------------------- ticks and money

def tick_size(price):
    """NSE tick size by price band (from Apr 15 2025; NSE reviews it monthly)."""
    if price < 250:
        return 0.01
    if price < 1000:
        return 0.05
    if price < 5000:
        return 0.10
    if price < 10000:
        return 0.50
    if price < 20000:
        return 1.00
    return 5.00


def round_to_tick(price, mode="nearest"):
    """Round to the stock's tick: 'down', 'up' or 'nearest'. Works in paise so 1215.35 stays exact."""
    t = int(round(tick_size(price) * 100))
    p = round(price * 100, 4)
    n = p / t
    k = math.floor(n + 1e-9) if mode == "down" else math.ceil(n - 1e-9) if mode == "up" else math.floor(n + 0.5)
    return round(k * t / 100.0, 2)


def inr(x):
    """Rupees with Indian digit grouping: 123456.78 -> '₹1,23,456.78'."""
    x = float(x)
    neg = x < 0
    whole, frac = ("%.2f" % abs(x)).split(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    s = ",".join(groups + [tail]) if groups else tail
    return ("-" if neg else "") + "₹" + s + "." + frac


def _money(x):
    s = inr(x)
    return s[:-3] if s.endswith(".00") else s


def _p(v):
    return "%.2f" % float(v)


def _f(x):
    if isinstance(x, bool):
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _n(v):
    """A number for display: 30.0 -> "30", 1227.8 -> "1227.8"."""
    f = float(v)
    return str(int(f)) if f == int(f) else repr(f)


# ---------------------------------------------------------------- files

def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise TicketError("no %s at %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise TicketError("%s is not valid JSON: %s" % (path, e))


def write_json(path, data):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def rec_day(rec):
    return str(rec.get("date") or str(rec.get("at", ""))[:10])


# ---------------------------------------------------------------- the order

def exit_core(order):
    """The parts of the exit plan that reach Kite (last_price is filled in at placement, so it is left out)."""
    ep = order.get("exit_plan") if isinstance(order.get("exit_plan"), dict) else None
    if not ep:
        return None
    core = {}
    for leg in ("stop_leg", "target_leg"):
        if isinstance(ep.get(leg), dict):
            core[leg] = {k: ep[leg][k] for k in KITE_FIELDS if ep[leg].get(k) is not None}
    if isinstance(ep.get("gtt"), dict):
        core["gtt"] = {k: ep["gtt"][k] for k in GTT_FIELDS if ep["gtt"].get(k) is not None}
    return core or None


def fingerprint(order):
    """Same function as india-risk/check.py: identifies the exact order (entry + exit legs)."""
    core = {k: order[k] for k in KITE_FIELDS if k in order and order[k] is not None}
    ex = exit_core(order)
    if ex:
        core["exit_plan"] = ex
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _typed(k, v):
    if k in INT_FIELDS:
        return int(float(v))
    if isinstance(v, str) and k not in ("variety", "exchange", "tradingsymbol", "transaction_type", "product",
                                        "order_type", "validity", "tag", "trigger_type"):
        f = _f(v)
        return f if f is not None else v
    return v


def tool_input(order):
    """The exact arguments for Kite MCP place_order: Kite's parameter names, quantity as a whole number,
    prices as numbers. "exit_plan", "why" and "plan" are ours and are never sent."""
    return {k: _typed(k, order[k]) for k in KITE_FIELDS if k in order and order[k] is not None}


def exit_calls(order, last_price=None, mode="both"):
    """[(tool, arguments)] for the exit legs, placed after the entry fills. mode "stop-only": the MIS stop leg
    alone (the target is watched by india-alerts), so no leg can outlive the position."""
    ep = order.get("exit_plan") if isinstance(order.get("exit_plan"), dict) else None
    if not ep:
        return []
    out = []
    if isinstance(ep.get("gtt"), dict):
        g = dict(ep["gtt"])
        lp = last_price if last_price is not None else g.get("last_price")
        if lp is None:
            lp = _f((order.get("plan") or {}).get("entry"))
        g["last_price"] = lp
        out.append(("place_gtt_order", {k: _typed(k, g[k]) for k in GTT_CALL_FIELDS if g.get(k) is not None}))
    for leg in ("stop_leg", "target_leg"):
        if leg == "target_leg" and str(mode).lower() == "stop-only":
            continue
        if isinstance(ep.get(leg), dict):
            out.append(("place_order", tool_input(ep[leg])))
    return out


def exit_mode(cfg):
    m = str((cfg or {}).get("exit_mode") or "both").lower()
    return "stop-only" if m == "stop-only" else "both"


STOP_ONLY_NOTE = ("exit_mode stop-only: only the protective SL-M goes to Kite. The target %s is an alert "
                  "(india-alerts add --from-plan): when it rings, cancel the SL-M first (cancel_order), then "
                  "sell (ticket.py flatten). No leg is left to sell shares you no longer hold.")


def legs(order):
    """(stop, stop_limit, target) from the exit plan, else the plan."""
    ep = order.get("exit_plan") if isinstance(order.get("exit_plan"), dict) else {}
    plan = order.get("plan") or {}
    if isinstance(ep.get("gtt"), dict):
        g = ep["gtt"]
        return _f(g.get("lower_trigger_value")), _f(g.get("lower_limit_price")), _f(g.get("upper_trigger_value"))
    stop = _f((ep.get("stop_leg") or {}).get("trigger_price")) or _f(plan.get("stop"))
    target = _f((ep.get("target_leg") or {}).get("price")) or _f(plan.get("target"))
    return stop, None, target


def max_loss(order):
    """(rupees lost at the stop incl. charges, stop) from the plan india-budget wrote, or (None, stop)."""
    stop, _, _ = legs(order)
    plan = order.get("plan") or {}
    if str(order.get("order_type", "")).upper() == "LIMIT" and _f(order.get("price")) and stop and \
            _f(plan.get("entry")) and abs(_f(order["price"]) - _f(plan["entry"])) > 0.001:
        q = _f(order.get("quantity")) or 0
        extra = _f(plan.get("charges")) or 0.0
        return round(q * int(round((_f(order["price"]) - stop) * 100)) / 100.0 + extra, 2), stop
    if _f(plan.get("max_loss")) is not None:
        return round(_f(plan["max_loss"]), 2), stop
    return None, stop


def is_entry_with_exits(order):
    return isinstance(order.get("exit_plan"), dict)


def plain_parts(order):
    """The ticket in plain words, one part per line."""
    side = str(order.get("transaction_type", "")).upper()
    sym = order.get("tradingsymbol", "?")
    ex = order.get("exchange", "NSE")
    typ = str(order.get("order_type", "MARKET")).upper()
    product = str(order.get("product", "")).upper()
    val = VALIDITY_WORDS.get(str(order.get("validity", "DAY")).upper(), order.get("validity"))
    q = _n(order.get("quantity", 0))
    if typ == "LIMIT":
        how = "limit %s" % _p(order.get("price"))
    elif typ == "SL":
        how = "stop %s, limit %s" % (_p(order.get("trigger_price")), _p(order.get("price")))
    elif typ == "SL-M":
        how = "stop-market %s" % _p(order.get("trigger_price"))
    else:
        how = "market"
    kind = {"MIS": "intraday (MIS)", "CNC": "delivery (CNC)"}.get(product, product)
    if is_entry_with_exits(order):
        parts = ["%s %s %s:%s, %s, %s, %s" % (side, q, ex, sym, how, kind, val)]
        stop, stop_limit, target = legs(order)
        ep = order["exit_plan"]
        if stop:
            parts.append("stop-loss %s%s" % (_p(stop), (" (GTT, limit %s)" % _p(stop_limit)) if stop_limit else
                                                 " (SL-M, placed after the fill)"))
        if target:
            parts.append("target %s%s" % (_p(target), " (GTT)" if ep.get("gtt") else " (LIMIT, placed after the fill)"))
        loss, st = max_loss(order)
        if loss is not None:
            parts.append("max loss about %s incl. charges if the stop fills at %s (it can fill worse in a fast "
                         "market)" % (_money(loss), _p(st)))
        return parts
    share = "share" if q == "1" else "shares"
    return ["%s %s %s of %s:%s, %s, %s, %s" % (side, q, share, ex, sym, how, kind, val)]


def plain(order):
    return " / ".join(plain_parts(order))


def amount_numbers(order):
    nums = []
    for k in ("quantity", "price", "trigger_price"):
        v = _f(order.get(k))
        if v is not None:
            nums.append(v)
    stop, stop_limit, target = legs(order)
    nums.extend(x for x in (stop, stop_limit, target) if x)
    loss, _ = max_loss(order)
    if loss is not None:
        nums.append(loss)
    return nums


def parse_yes(reply, order, batch_symbols=()):
    """Is this reply an explicit yes for THIS one order? Returns (ok, why)."""
    raw = (reply or "").strip()
    if not raw:
        return False, "the reply is empty"
    if "?" in raw:
        return False, "the reply is a question, not a yes"
    words = re.findall(r"[a-z']+", raw.lower())
    if not words or words[0] not in YES_WORDS:
        return False, "only a reply that starts with \"yes\" counts (not ok, sure, haan, go, do it)"
    if BATCH_WORDS & set(words):
        return False, "a yes covers one order at a time, not a batch"
    if DOUBT_WORDS & set(words[1:]):
        return False, "the reply has a condition or a doubt in it; ask again"
    sym = str(order.get("tradingsymbol", "")).upper()
    tokens = set(re.findall(r"[A-Z][A-Z0-9&\-]{1,19}", raw.upper()))
    others = {str(s).upper() for s in batch_symbols} - {sym}
    named = tokens & others
    if named:
        return False, "the reply names %s, but this order is for %s" % (", ".join(sorted(named)), sym)
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", raw)]
    if nums:
        want = amount_numbers(order)
        if not any(abs(n - w) < 0.005 for n in nums for w in want):
            return False, "the reply says %s, but this order is %s" % (", ".join(_n(n) for n in nums), plain(order))
    return True, "explicit yes for %s" % plain(order)


# ---------------------------------------------------------------- state

def load_state(path):
    return read_json(path, "broker state", required=False) or {"orders": []}


def latest(state, fp, today):
    found = None
    for rec in state.get("orders", []):
        if rec.get("fingerprint") == fp and rec_day(rec) == today:
            found = rec
    return found


def risk_verdict(risk, fp, today):
    if not risk:
        return None, "india-risk has not checked these orders (run check.py)"
    if risk.get("date") != today:
        return None, "the risk check is from %s, not today; run check.py again" % risk.get("date")
    for r in risk.get("results", []):
        if r.get("fingerprint") == fp:
            return r, None
    return None, "this exact order was not in the last risk check (it changed or is new); run check.py again"


def status_of(order, risk, state, today):
    """(ready, label, risk_result)"""
    fp = fingerprint(order)
    rv, why = risk_verdict(risk, fp, today)
    if rv is None:
        return False, "NOT READY: " + why, None
    if rv.get("verdict") != "PASS":
        return False, "BLOCKED by india-risk: " + "; ".join(rv.get("reasons", [])), rv
    rec = latest(state, fp, today)
    if rec:
        st = rec.get("status")
        if st == "approved":
            return False, "APPROVED by you at %s, waiting for the place_order call" % rec.get("at"), rv
        return False, "DONE: %s%s at %s" % (st, " (paper)" if rec.get("paper_fill") else "", rec.get("at")), rv
    return True, "READY: india-risk PASS, waiting for your yes", rv


def kind_of(order, rv):
    if rv and rv.get("kind"):
        return rv["kind"]
    return "entry" if str(order.get("transaction_type", "")).upper() == "BUY" else "exit"


# ---------------------------------------------------------------- rendering

def _call_lines(tool, args, indent="    "):
    lines = [indent + tool + " with exactly:"]
    for l in json.dumps(args, indent=2, ensure_ascii=False).splitlines():
        lines.append(indent + "  " + l)
    return lines


def ltp_line(order, kite, paper):
    """The last price for the ticket, with its source. Before a live order Claude fetches Kite get_ltp."""
    row = kite_lookup(kite, order.get("tradingsymbol", ""), order.get("exchange", "NSE"))
    if row:
        return "last price %s (Kite, live, get_ltp)" % _p(row["price"]), row["price"]
    if paper:
        return "last price: none given (paper; a Kite get_ltp or india-alerts quote can be passed with --kite-ltp)", None
    return ("last price: NOT FETCHED. Before this live order, call get_ltp (read only) with [\"%s:%s\"], save it "
            "and show the ticket again with --kite-ltp" % (order.get("exchange", "NSE"), order.get("tradingsymbol"))), None


def _kite(a):
    out = {}
    try:
        if getattr(a, "kite_ltp", None):
            out.update(load_kite_ltp(read_json(a.kite_ltp, "Kite get_ltp file")))
        out.update(parse_price_args(getattr(a, "price", None)))
    except ValueError as e:
        raise TicketError(str(e))
    return out


def render(order, idx, total, cfg, risk, state, today, kite=None):
    ready, label, rv = status_of(order, risk, state, today)
    paper = cfg.get("paper", True)
    acct = "PAPER (simulated here, nothing goes to Zerodha)" if paper else "LIVE ACCOUNT, REAL MONEY"
    lines = ["ORDER %d of %d, %s, Zerodha Kite" % (idx, total, acct)]
    for part in plain_parts(order):
        lines.append("  " + part)
    if order.get("why"):
        lines.append("  why: " + order["why"])
    lines.append("  " + ltp_line(order, kite, paper)[0])
    lines.append("  " + label)
    for w in (rv or {}).get("warnings", []):
        lines.append("  note: " + w)
    if paper:
        lines.append("  Paper: after your yes, ticket.py records a simulated fill. No Kite call is made.")
        lines.append("  These are the calls a live account would make:")
    else:
        lines.append("  Step 1, Claude calls Kite MCP:")
    lines.extend(_call_lines("place_order", tool_input(order)))
    mode = exit_mode(cfg)
    calls = exit_calls(order, mode=mode)
    if calls:
        lines.append("  Step 2, after the entry fills, the exit legs (same yes, each its own Allow once card):")
        for tool, args in calls:
            lines.extend(_call_lines(tool, args))
        if order["exit_plan"].get("gtt"):
            lines.append("  The GTT's last_price is the fill price. One leg triggering cancels the other.")
        elif mode == "stop-only":
            lines.append("  " + STOP_ONLY_NOTE % _p(legs(order)[2]))
        else:
            lines.append("  Zerodha has no bracket orders: when the stop or the target fills, cancel the other "
                         "one at once (cancel_order).")
    if ready:
        lines.append("  Reply \"yes\" to place this one order, or \"no\" to skip it.")
        if not paper:
            lines.append("  Claude's own card then asks again: Allow once places it, Deny stops it.")
    return "\n".join(lines), ready


def ticket_json(order, idx, cfg, risk, state, today, kite=None):
    ready, label, rv = status_of(order, risk, state, today)
    loss, stop = max_loss(order)
    lt, lp = ltp_line(order, kite, cfg.get("paper", True))
    return {"index": idx, "ready": ready, "status": label, "plain": plain(order),
            "fingerprint": fingerprint(order), "paper": bool(cfg.get("paper", True)),
            "broker": cfg.get("broker", "zerodha"), "tool": "place_order", "tool_input": tool_input(order),
            "exit_calls": [{"tool": t, "tool_input": a} for t, a in exit_calls(order)],
            "why": order.get("why", ""), "max_loss": loss, "stop": stop,
            "last_price": lp, "last_price_source": "Kite, live (get_ltp)" if lp is not None else None}


# ---------------------------------------------------------------- fills -> portfolio

POSITION_PLAN_KEYS = ("stop", "target", "horizon", "max_hold_until", "valid_until", "setup", "catalyst", "manage",
                      "stop_basis", "gap_loss_inr")


def apply_fill(portfolio_path, cfg, symbol, side, qty, price, date, exchange="NSE", product=None, plan=None):
    """Record a filled order in trader-in/portfolio.json: cash and shares, with a cost-basis lot per buy
    (oldest lots are relieved first on a sell). Whole shares only. plan: the order's plan (india-budget):
    its stop, target, horizon and hold limit are kept on the position, so india-risk and india-budget can
    measure the risk still open at the stops of positions held for days."""
    pf = read_json(portfolio_path, "portfolio", required=False)
    if pf is None:
        budget = cfg.get("budget")
        if not budget:
            raise TicketError("no %s yet and no budget in the config to start it from" % portfolio_path)
        pf = {"currency": "INR", "cash": float(budget), "positions": []}
    symbol = symbol.upper()
    qty, price = float(qty), float(price)
    if qty <= 0 or price <= 0 or qty != int(qty):
        raise TicketError("a fill needs a positive whole-share qty and a positive price")
    qty = int(qty)
    cost = round(qty * price, 2)
    pos = None
    for p in pf.setdefault("positions", []):
        if str(p.get("ticker", "")).upper() == symbol:
            pos = p
    if side == "buy":
        if pos is None:
            pos = {"ticker": symbol, "exchange": exchange, "product": product or cfg.get("product", "MIS"),
                   "shares": 0, "lots": []}
            pf["positions"].append(pos)
        lots = pos.setdefault("lots", [])
        lots.append({"id": "%s-%d" % (symbol, len(lots) + 1), "date": date, "shares": qty, "cost": cost})
        if isinstance(plan, dict):
            for k in POSITION_PLAN_KEYS:
                if plan.get(k) is not None:
                    pos[k] = plan[k]
            pos.setdefault("entry_date", date)
        pos["shares"] = int(pos.get("shares", 0)) + qty
        pf["cash"] = round(float(pf.get("cash", 0)) - cost, 2)
    else:
        if pos is None or float(pos.get("shares", 0)) < qty:
            raise TicketError("cannot record selling %d %s: the portfolio holds %s"
                              % (qty, symbol, pos.get("shares", 0) if pos else 0))
        left = qty
        for lot in sorted(pos.get("lots", []), key=lambda l: l.get("date", "")):
            if left <= 0:
                break
            take = min(left, int(lot["shares"]))
            per = float(lot["cost"]) / float(lot["shares"]) if float(lot["shares"]) else 0
            lot["cost"] = round(float(lot["cost"]) - per * take, 2)
            lot["shares"] = int(lot["shares"]) - take
            left -= take
        pos["lots"] = [l for l in pos.get("lots", []) if int(l["shares"]) > 0]
        pos["shares"] = int(pos["shares"]) - qty
        if pos["shares"] <= 0:
            pf["positions"].remove(pos)
        pf["cash"] = round(float(pf.get("cash", 0)) + cost, 2)
    write_json(portfolio_path, pf)
    return pf


def log_fill(state_path, now, today, symbol, side, qty, price, paper=False, note=None, at=None):
    state = load_state(state_path)
    rec = {"at": at or ist_iso(now), "date": today, "status": "filled", "symbol": symbol.upper(), "side": side,
           "qty": int(float(qty)), "price": float(price),
           "plain": "%s %s %s at %s" % (side.upper(), _n(qty), symbol.upper(), _p(price))}
    if paper:
        rec["paper_fill"] = True
    if note:
        rec["exit"] = note
    state.setdefault("orders", []).append(rec)
    write_json(state_path, state)


# ---------------------------------------------------------------- commands

def _clock(a):
    now = parse_now(getattr(a, "now", None))
    today = getattr(a, "today", None) or to_ist(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", today):
        raise TicketError("--today wants a date like 2026-10-19")
    return now, today


def _load(a):
    doc = read_json(a.orders, "orders file (run india-budget, or ticket.py flatten, first)")
    orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
    if not isinstance(orders, list) or not orders:
        raise TicketError("no orders in %s" % a.orders)
    cfg = read_json(a.config, "config", required=False) or {}
    risk = read_json(a.risk, "risk check", required=False)
    state = load_state(a.state)
    now, today = _clock(a)
    return orders, cfg, risk, state, today, now


def _pick(orders, index):
    if index is None:
        raise TicketError("say which order: --index N")
    if not 1 <= index <= len(orders):
        raise TicketError("there is no order %d (there are %d)" % (index, len(orders)))
    return orders[index - 1]


def cmd_show(a):
    orders, cfg, risk, state, today, now = _load(a)
    picks = [(a.index, _pick(orders, a.index))] if a.index else list(enumerate(orders, 1))
    kite = _kite(a)
    if a.json:
        out = [ticket_json(o, i, cfg, risk, state, today, kite) for i, o in picks]
        print(json.dumps(out[0] if a.index else out, indent=2, ensure_ascii=False))
        return 0 if any(t["ready"] for t in out) else 1
    blocks, any_ready = [], False
    for i, o in picks:
        text, ready = render(o, i, len(orders), cfg, risk, state, today, kite)
        blocks.append(text)
        any_ready = any_ready or ready
    print("\n\n".join(blocks))
    print("\nOne order at a time: a yes covers one ticket, never the batch. Education and tooling, "
          "not financial advice.")
    return 0 if any_ready else 1


def _record(order, a, now, today, rv, cfg, status, extra=None):
    loss, stop = max_loss(order)
    rec = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
           "symbol": str(order.get("tradingsymbol", "")).upper(), "exchange": order.get("exchange", "NSE"),
           "side": str(order.get("transaction_type", "")).lower(), "qty": order.get("quantity"),
           "product": order.get("product"), "kind": kind_of(order, rv), "max_loss": loss, "stop": stop,
           "plain": plain(order), "status": status, "paper": bool(cfg.get("paper", True)),
           "broker": cfg.get("broker", "zerodha")}
    pl = order.get("plan") if isinstance(order.get("plan"), dict) else {}
    for k, v in (("plan_entry", _f(pl.get("entry"))), ("target", legs(order)[2]), ("setup", pl.get("setup")),
                 ("horizon", pl.get("horizon")), ("catalyst", pl.get("catalyst"))):
        if v is not None:
            rec[k] = v
    rec.update(extra or {})
    return rec


def cmd_approve(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    ready, label, rv = status_of(order, risk, state, today)
    if not ready:
        raise TicketError("order %d is not ready: %s" % (a.index, label))
    ok, why = parse_yes(a.reply, order, [o.get("tradingsymbol", "") for o in orders])
    if not ok:
        print("Not recorded: %s. Ask the user again with the ticket for order %d." % (why, a.index))
        return 1
    state.setdefault("orders", []).append(_record(order, a, now, today, rv, cfg, "approved", {"reply": a.reply}))
    kite = _kite(a)
    if cfg.get("paper", True):
        price, src = _f(a.fill_price), "typed in"
        if price is None and str(order.get("order_type")).upper() == "LIMIT":
            price, src = _f(order.get("price")), "the limit price"
        if price is None:
            row = kite_lookup(kite, order.get("tradingsymbol", ""), order.get("exchange", "NSE"))
            if row:
                price, src = row["price"], "Kite, live"
        if price is None:
            price, src = _f((order.get("plan") or {}).get("entry")) or (rv or {}).get("entry_ref"), "the plan's entry"
        if not price:
            raise TicketError("paper fill needs a price: pass --fill-price (Kite get_ltp, or india-alerts quote)")
        slip = float(cfg.get("slippage_bps") or 0)
        if slip and str(order.get("order_type")).upper() == "MARKET":
            side0 = str(order.get("transaction_type", "")).lower()
            price = price * (1 + slip / 10000.0) if side0 == "buy" else price * (1 - slip / 10000.0)
            src += ", plus %s bps slippage" % _n(slip)
        price = round_to_tick(price)
        state["orders"].append(_record(order, a, now, today, rv, cfg, "placed",
                                       {"paper_fill": True, "broker_order_id": "PAPER-%s-%d" % (today, a.index)}))
        write_json(a.state, state)
        side = str(order.get("transaction_type", "")).lower()
        apply_fill(a.portfolio, cfg, order["tradingsymbol"], side, order["quantity"], price, today,
                   order.get("exchange", "NSE"), order.get("product"),
                   order.get("plan") if side == "buy" else None)
        log_fill(a.state, now, today, order["tradingsymbol"], side, order["quantity"], price, paper=True)
        print("Recorded your yes for order %d: %s." % (a.index, plain(order)))
        print("PAPER: simulated fill, %s %s %s at %s (%s), recorded in %s. Nothing was sent to Zerodha."
              % (side.upper(), _n(order["quantity"]), order["tradingsymbol"], _p(price), src, a.portfolio))
        if is_entry_with_exits(order):
            stop, _, target = legs(order)
            print("The paper stop %s and target %s are watched by india-alerts (alerts.py add --from-plan). "
                  "When one rings, record it: ticket.py fill --symbol %s --side sell --qty %s --price P"
                  % (_p(stop), _p(target), order["tradingsymbol"], _n(order["quantity"])))
        return 0
    write_json(a.state, state)
    print("Recorded your yes for order %d: %s." % (a.index, plain(order)))
    lt = ltp_line(order, kite, False)[0]
    print(lt[0].upper() + lt[1:] + ".")
    print("Now call Kite MCP place_order with exactly:")
    print(json.dumps(tool_input(order), indent=2, ensure_ascii=False))
    print("Claude's card shows Allow once / Deny. Then: ticket.py result --index %d --status "
          "placed|denied|failed --broker-id ORDER_ID --filled-qty Q --filled-price P" % a.index)
    return 0


def cmd_decline(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    state.setdefault("orders", []).append({
        "at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
        "symbol": str(order.get("tradingsymbol", "")).upper(),
        "side": str(order.get("transaction_type", "")).lower(), "plain": plain(order),
        "status": "declined", "reply": a.reply or "no"})
    write_json(a.state, state)
    print("Recorded: you said no to order %d (%s). Nothing was sent." % (a.index, plain(order)))
    return 0


def print_exits(order, last_price, mode="both"):
    calls = exit_calls(order, last_price, mode)
    if not calls:
        return
    print("Now the exit legs. Each is its own Kite call with its own Allow once card:")
    for tool, args in calls:
        print("  %s with exactly:" % tool)
        for l in json.dumps(args, indent=2, ensure_ascii=False).splitlines():
            print("    " + l)
    if not order["exit_plan"].get("gtt") and mode == "stop-only":
        print(STOP_ONLY_NOTE % _p(legs(order)[2]))
    elif not order["exit_plan"].get("gtt"):
        print("When one of them fills, cancel the other at once: get_orders, then cancel_order "
              "(variety regular, its order_id).")


def cmd_result(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    if cfg.get("paper", True):
        raise TicketError("paper account: approve already recorded the simulated fill; there is no Kite result")
    fp = fingerprint(order)
    rec = latest(state, fp, today)
    if not rec or rec.get("status") != "approved":
        raise TicketError("order %d has no yes recorded today; a result can only follow an approval" % a.index)
    new = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fp, "symbol": rec["symbol"],
           "side": rec["side"], "plain": rec["plain"], "status": a.status}
    for k in ("exchange", "qty", "product", "kind", "max_loss", "stop", "paper", "broker", "plan_entry", "target",
              "setup", "horizon", "catalyst"):
        if rec.get(k) is not None:
            new[k] = rec[k]
    if a.broker_id:
        new["broker_order_id"] = a.broker_id
    if a.note:
        new["note"] = a.note
    state["orders"].append(new)
    write_json(a.state, state)
    print("Recorded order %d as %s." % (a.index, a.status))
    if a.status == "placed" and a.filled_qty and a.filled_price:
        apply_fill(a.portfolio, cfg, rec["symbol"], rec["side"], a.filled_qty, a.filled_price, today,
                   rec.get("exchange", "NSE"), rec.get("product"),
                   order.get("plan") if rec["side"] == "buy" else None)
        log_fill(a.state, now, today, rec["symbol"], rec["side"], a.filled_qty, a.filled_price)
        print("Added the fill to %s." % a.portfolio)
        if rec.get("kind") == "entry":
            print_exits(order, _f(a.filled_price), exit_mode(cfg))
    elif a.status == "placed":
        print("When it fills (get_order_history %s), record it: ticket.py result again with --filled-qty and "
              "--filled-price, or ticket.py fill" % (a.broker_id or "ORDER_ID"))
    return 0


def cmd_exits(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    if not is_entry_with_exits(order):
        raise TicketError("order %d has no exit plan" % a.index)
    if cfg.get("paper", True):
        stop, _, target = legs(order)
        print("PAPER: no Kite calls. The stop %s and target %s are simulated: india-alerts watches them; "
              "record the one that hits with ticket.py fill." % (_p(stop), _p(target)))
        return 0
    print_exits(order, _f(a.last_price), exit_mode(cfg))
    return 0


def cmd_fill(a):
    cfg = read_json(a.config, "config", required=False) or {}
    now = parse_now(a.now)
    date = a.date or to_ist(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise TicketError("--date wants a date like 2026-10-19")
    pf = apply_fill(a.portfolio, cfg, a.symbol, a.side, a.qty, a.price, date, a.exchange)
    log_fill(a.state, now, date, a.symbol, a.side, a.qty, a.price, paper=bool(cfg.get("paper", True)))
    print("Recorded %s %s %s at %s on %s in %s. Cash now %s." % (a.side, a.qty, a.symbol.upper(), _p(a.price),
                                                                date, a.portfolio, _money(pf["cash"])))
    return 0


def cmd_flatten(a):
    cfg = read_json(a.config, "config", required=False) or {}
    sym = a.symbol.strip().upper()
    now, today = _clock(a)
    source = "the broker, get_positions"
    pf = read_json(a.portfolio, "portfolio", required=False) or {}
    held = [p for p in pf.get("positions", [])
            if str(p.get("ticker") or p.get("symbol") or "").upper() == sym]
    if a.qty is not None:
        qty = _f(a.qty)
        if qty is None or qty <= 0 or qty != int(qty):
            raise TicketError("--qty wants the whole number of shares you hold, like --qty 30")
    else:
        qty = sum(_f(p.get("shares", p.get("qty"))) or 0 for p in held)
        source = a.portfolio
        if qty <= 0:
            raise TicketError("nothing to flatten: no %s shares in %s. Check the broker (get_positions) and "
                              "pass --qty if you do hold some" % (sym, a.portfolio))
    product = (a.product or (held[0].get("product") if held else None) or cfg.get("product") or "MIS").upper()
    exchange = (a.exchange or (held[0].get("exchange") if held else None) or "NSE").upper()
    plan = read_json(a.plan, "plan", required=False) or {}
    plan = plan if str(plan.get("symbol", "")).upper() == sym else {}
    cas, cas_from = cas_status(sym, plan, cfg, load_fo_list(a.fo_list)[0], a.cas)
    rules = session_rules(cas, today)
    flat_by, fw = resolve_flat_by(plan.get("flat_by") or cfg.get("flat_by"), rules)
    order = {"variety": "regular", "exchange": exchange, "tradingsymbol": sym, "transaction_type": "SELL",
             "quantity": int(qty), "product": product, "order_type": "MARKET", "validity": "DAY",
             "tag": "indiaflatten",
             "why": "flat by %s IST: closes the %s day trade before Zerodha's %s MIS square-off (qty from %s)"
                    % (flat_by, sym, rules["square_off"], source),
             "plan": {"symbol": sym, "exchange": exchange, "cas": cas, "square_off": rules["square_off"],
                      "session_close": rules["close"], "flat_by": flat_by}}
    old = read_json(a.orders, "orders", required=False)
    replaced = len(old.get("orders", [])) if isinstance(old, dict) else 0
    doc = {"created_by": "india-broker", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "proposed",
           "paper": bool(cfg.get("paper", True)), "broker": "zerodha", "currency": "INR",
           "note": "Flatten ticket. Nothing is placed until india-risk passes it and you say yes in the chat.",
           "source": "ticket.py flatten %s on %s" % (sym, today), "orders": [order]}
    write_json(a.orders, doc)
    print("Flatten %s: %s (flat by %s IST)." % (sym, plain(order), flat_by))
    print("Session: %s (CAS status from %s)." % (rules["label"], cas_from))
    if fw:
        print("Note: " + fw)
    print("Wrote it to %s%s." % (a.orders, (" (it replaced %d earlier proposal%s)"
                                             % (replaced, "" if replaced == 1 else "s")) if replaced else ""))
    if a.qty is None:
        print("The qty comes from %s. Check it against get_positions before you say yes." % source)
    print("Next:")
    print("  1. india-risk: check.py. A sell that only closes what you hold is never blocked by the daily")
    print("     limits or the entry window (only by Zerodha's %s MIS square-off for %s, which closes it anyway)."
          % (rules["square_off"], sym))
    print("  2. ticket.py show, then the user's yes for this one order.")
    if product == "CNC":
        print("  3. Delete the open GTT first (get_gtts, then delete_gtt_order, Needs approval), so it cannot")
        print("     sell the same shares again. Then place_order with the ticket.")
    else:
        print("  3. Cancel the open stop and target legs first (get_orders, then cancel_order for each,")
        print("     Needs approval), so they cannot sell the same shares again. Then place_order with the ticket.")
    return 0


def cmd_log(a):
    state = load_state(a.state)
    now, today = _clock(a)
    rows = [r for r in state.get("orders", []) if a.all or rec_day(r) == today]
    if not rows:
        print("No decisions recorded%s." % ("" if a.all else " today"))
        return 1
    for r in rows:
        extra = (" id " + str(r["broker_order_id"])) if r.get("broker_order_id") else ""
        reply = (' reply "%s"' % r["reply"]) if r.get("reply") and r["status"] in ("approved", "declined") else ""
        loss = (" max loss %s" % _money(r["max_loss"])) if r.get("max_loss") is not None and r["status"] == "placed" \
            else ""
        idx = ("#%s" % r["index"]) if r.get("index") is not None else "  "
        paper = " (paper)" if r.get("paper_fill") else ""
        print("%s  %s %-9s %s%s%s%s%s" % (r.get("at"), idx, r.get("status"), r.get("plain"), paper, reply, loss,
                                         extra))
    placed = sum(1 for r in rows if r.get("status") == "placed")
    print("%d placed%s." % (placed, "" if a.all else " today"))
    return 0


# ---------------------------------------------------------------- reconcile, panic: what Kite holds vs the log

OPEN_STATUSES_DONE = {"COMPLETE", "CANCELLED", "REJECTED"}


def _unwrap(doc, key=None):
    """A saved Kite MCP answer: the bare value, or {"data": ...}; get_positions is {"net": [...], "day": [...]}."""
    if isinstance(doc, dict) and "data" in doc and not (key and key in doc):
        doc = doc["data"]
    if key and isinstance(doc, dict):
        doc = doc.get(key, [])
    return doc if isinstance(doc, list) else []


def kite_positions(doc):
    """{(SYMBOL, PRODUCT): net quantity} from get_positions (the "net" list), zero rows left out."""
    out = {}
    for r in _unwrap(doc, "net"):
        if not isinstance(r, dict):
            continue
        sym = str(r.get("tradingsymbol", "")).upper()
        q = _f(r.get("quantity")) or 0.0
        if sym and abs(q) > 1e-9:
            key = (sym, str(r.get("product", "MIS")).upper())
            out[key] = out.get(key, 0.0) + q
    return out


def kite_open_orders(doc):
    """The orders still working at Kite (not COMPLETE / CANCELLED / REJECTED) from get_orders."""
    out = []
    for r in _unwrap(doc):
        if isinstance(r, dict) and str(r.get("status", "")).upper() not in OPEN_STATUSES_DONE:
            out.append(r)
    return out


def pack_holdings(portfolio):
    out = {}
    for p in (portfolio or {}).get("positions", []):
        sym = str(p.get("ticker") or p.get("symbol") or "").upper()
        q = _f(p.get("shares", p.get("qty"))) or 0.0
        if sym and q:
            key = (sym, str(p.get("product") or "MIS").upper())
            out[key] = out.get(key, 0.0) + q
    return out


def kite_holdings(doc):
    """{(SYMBOL, "CNC"): quantity} from get_holdings: delivery shares bought on earlier days (settled quantity
    plus t1_quantity, bought yesterday and not yet settled)."""
    out = {}
    for r in _unwrap(doc):
        if not isinstance(r, dict):
            continue
        sym = str(r.get("tradingsymbol", "")).upper()
        q = (_f(r.get("quantity")) or 0.0) + (_f(r.get("t1_quantity")) or 0.0)
        if sym and q > 1e-9:
            out[(sym, "CNC")] = out.get((sym, "CNC"), 0.0) + q
    return out


def kite_gtts(doc):
    """get_gtts -> [{"id", "status", "symbol", "triggers" (sorted), "qty", "last_price", "orders"}]."""
    out = []
    for r in _unwrap(doc):
        if not isinstance(r, dict):
            continue
        cond = r.get("condition") or {}
        ords = r.get("orders") or []
        trig = sorted(_f(x) for x in (cond.get("trigger_values") or []) if _f(x) is not None)
        out.append({"id": r.get("id"), "status": str(r.get("status", "")).lower(),
                    "symbol": str(cond.get("tradingsymbol") or "").upper(), "exchange": cond.get("exchange") or "NSE",
                    "triggers": trig, "last_price": _f(cond.get("last_price")),
                    "qty": _f((ords[0] if ords else {}).get("quantity")) or 0.0, "orders": ords,
                    "type": r.get("type")})
    return out


def gtt_checks(gtts, portfolio, open_orders, ltp=None):
    """Swing (CNC) protection: every CNC holding the pack keeps needs an ACTIVE GTT whose quantity covers it and
    whose stop is not under the plan's stop. A GTT that has TRIGGERED but whose LIMIT sell is still open above
    the market price did not fill (a gap through the stop and the 1 % limit): the shares are unprotected.
    -> (problems, cancel calls)."""
    ltp = ltp or {}
    problems, cancel = [], []
    by_sym = {}
    for g in gtts:
        by_sym.setdefault(g["symbol"], []).append(g)
    open_sells = {}
    for o in open_orders:
        if str(o.get("transaction_type", "")).upper() == "SELL" and str(o.get("product", "")).upper() == "CNC":
            open_sells.setdefault(str(o.get("tradingsymbol", "")).upper(), []).append(o)
    for p in (portfolio or {}).get("positions", []):
        sym = str(p.get("ticker") or p.get("symbol") or "").upper()
        sh = _f(p.get("shares")) or 0.0
        if str(p.get("product") or "").upper() != "CNC" or sh <= 0:
            continue
        mine = by_sym.get(sym, [])
        active = [g for g in mine if g["status"] == "active"]
        trig = [g for g in mine if g["status"] == "triggered"]
        for g in trig:
            for o in open_sells.get(sym, []):
                px, lp = _f(o.get("price")), ltp.get(sym) or g.get("last_price")
                if px and lp and px > lp + 0.005:
                    why = ("GAP: the GTT stop on %s triggered, but its LIMIT sell at %s is above the market %s, so it "
                           "has not filled: the %s shares are unprotected. Cancel the stale order, then sell: "
                           "ticket.py flatten --symbol %s --qty %s --product CNC (india-risk, then your yes)"
                           % (sym, _p(px), _p(lp), _n(sh), sym, _n(sh)))
                    problems.append(why)
                    cancel.append(("cancel_order", {"variety": o.get("variety") or "regular",
                                                    "order_id": str(o.get("order_id", ""))}, why))
                elif px and not lp:
                    problems.append("%s: the GTT stop triggered and a LIMIT sell at %s is still open; check get_ltp: "
                                    "if the price is under it, it will not fill" % (sym, _p(px)))
        if not active and not trig:
            problems.append("no stop: %s %s CNC shares have no active GTT at Kite. Place the two-leg GTT (ticket.py "
                            "exits) or sell" % (_n(sh), sym))
            continue
        for g in active:
            if g["qty"] + 1e-9 < sh:
                problems.append("%s: the GTT (id %s) covers %s of the %s shares held" % (sym, g["id"], _n(g["qty"]),
                                                                                      _n(sh)))
            stop = _f(p.get("stop"))
            if stop and g["triggers"] and g["triggers"][0] < stop - 0.005:
                problems.append("%s: the GTT stop %s is under the plan's stop %s; move it up (ticket.py trail)"
                                % (sym, _p(g["triggers"][0]), _p(stop)))
    return problems, cancel


def reconcile(positions, orders, portfolio=None, holdings=None, gtts=None, ltp=None):
    """-> {"problems": [...], "cancel": [(tool, args, why)], "positions": {...}}. A working SELL order bigger
    than what is held in that stock and product is an orphan: when it triggers it sells shares you do not have
    and opens a short (MIS allows it). A position the pack's portfolio does not match is a problem too.
    holdings: get_holdings (CNC shares from earlier days); gtts: get_gtts (swing stops, see gtt_checks)."""
    held = kite_positions(positions)
    if holdings is not None:
        for k, v in kite_holdings(holdings).items():
            held[k] = held.get(k, 0.0) + v
    problems, cancel = [], []
    for o in kite_open_orders(orders):
        if str(o.get("transaction_type", "")).upper() != "SELL":
            continue
        sym, prod = str(o.get("tradingsymbol", "")).upper(), str(o.get("product", "MIS")).upper()
        q = _f(o.get("pending_quantity")) or _f(o.get("quantity")) or 0.0
        have = held.get((sym, prod), 0.0)
        if q > have + 1e-9:
            why = ("orphan: %s %s SELL %s %s (%s, order %s, %s) is still working but you hold %s: if it triggers it "
                   "sells shares you do not have and opens a short. Cancel it"
                   % (o.get("order_type", "?"), prod, _n(q), sym, "trigger %s" % _p(_f(o["trigger_price"]))
                      if _f(o.get("trigger_price")) else "price %s" % _p(_f(o.get("price")) or 0),
                      o.get("order_id", "?"), str(o.get("status", "")).lower(), _n(have)))
            problems.append(why)
            cancel.append(("cancel_order", {"variety": o.get("variety") or "regular",
                                            "order_id": str(o.get("order_id", ""))}, why))
    if portfolio is not None:
        mine = pack_holdings(portfolio)
        for key in sorted(set(held) | set(mine)):
            k, m = held.get(key, 0.0), mine.get(key, 0.0)
            if abs(k - m) > 1e-9:
                if key[1] == "CNC" and holdings is None and m > k:
                    problems.append("position: the pack holds %s %s CNC; Kite's positions show %s. Shares bought on "
                                    "earlier days are in get_holdings: pass --holdings" % (_n(m), key[0], _n(k)))
                    continue
                problems.append("position: Kite holds %s %s %s, the pack's portfolio says %s. Record the fill "
                                "(ticket.py fill) or check get_trades" % (_n(k), key[0], key[1], _n(m)))
    if gtts is not None:
        gp, gc = gtt_checks(kite_gtts(gtts), portfolio, kite_open_orders(orders), ltp)
        problems.extend(gp)
        cancel.extend(gc)
    return {"problems": problems, "cancel": cancel,
            "positions": {"%s:%s" % k: v for k, v in sorted(held.items())}}


def cmd_reconcile(a):
    now, today = _clock(a)
    pos = read_json(a.positions, "get_positions answer (save Kite's get_positions verbatim)")
    ords = read_json(a.kite_orders, "get_orders answer", required=False) if a.kite_orders else None
    pf = read_json(a.portfolio, "portfolio", required=False)
    hold = read_json(a.holdings, "get_holdings answer", required=False) if getattr(a, "holdings", None) else None
    gtts = read_json(a.gtts, "get_gtts answer", required=False) if getattr(a, "gtts", None) else None
    ltp = {}
    if getattr(a, "kite_ltp", None):
        ltp = {k.split(":", 1)[-1]: v["price"] for k, v in load_kite_ltp(read_json(a.kite_ltp, "get_ltp answer")).items()}
    res = reconcile(pos, ords or [], pf, hold, gtts, ltp)
    swing_held = any(str(p.get("product") or "").upper() == "CNC" for p in (pf or {}).get("positions", []))
    doc = {"date": today, "at": ist_iso(now), "problems": res["problems"], "positions": res["positions"],
           "cancel": [args for _, args, _ in res["cancel"]], "orders_checked": ords is not None}
    if ords is None:
        doc["problems"] = res["problems"] + ["orders: no get_orders answer given, so open exit legs were not "
                                             "checked (pass --kite-orders)"]
    if swing_held and gtts is None:
        doc["problems"] = doc["problems"] + ["gtt: CNC shares are held but no get_gtts answer was given, so their "
                                             "stops were not checked (pass --gtts)"]
    write_json(a.out, doc)
    if not doc["problems"]:
        print("Reconciled at %s IST: Kite's positions match the pack, no exit leg is left on a flat position." %
              ist_iso(now)[11:16])
    for x in doc["problems"]:
        print("PROBLEM: " + x)
    for tool, args, _ in res["cancel"]:
        print("  %s with exactly: %s   (Needs approval: Allow once)" % (tool, json.dumps(args)))
    print("Wrote %s. india-risk reads it: a LIVE entry needs a clean one from the last 30 minutes." % a.out)
    return 0 if not doc["problems"] else 1


def trail_level(rule, pos, daily_rows, tick=None):
    """The new stop for a trail rule: breakeven (the entry), maN (the N-day average of closes) or
    chandelier:K (K x daily ATR(14) under the highest high since the entry)."""
    entry_px = None
    lots = pos.get("lots") or []
    if lots and pos.get("shares"):
        entry_px = sum(_f(l.get("cost")) or 0 for l in lots) / float(pos["shares"])
    r = str(rule).strip().lower()
    if r == "breakeven":
        if entry_px is None:
            raise TicketError("no cost basis for %s to move the stop to" % pos.get("ticker"))
        return round_to_tick(entry_px, "down"), "breakeven (the average cost %s)" % _p(entry_px)
    m = re.match(r"^ma(\d+)$", r)
    if m:
        n = int(m.group(1))
        closes = [b["c"] for b in daily_rows][-n:]
        if len(closes) < n:
            raise TicketError("the %d-day average needs %d daily closes (pass --daily); found %d" % (n, n, len(closes)))
        v = sum(closes) / n
        return round_to_tick(v, "down"), "the %d-day average %s" % (n, _p(v))
    m = re.match(r"^chandelier:([\d.]+)$", r)
    if m:
        k = float(m.group(1))
        since = str(pos.get("entry_date") or (lots[0].get("date") if lots else ""))
        rows = [b for b in daily_rows if str(b["d"]) >= since] or daily_rows
        if len(daily_rows) < 15:
            raise TicketError("a chandelier trail needs 15 daily bars (pass --daily)")
        trs = [max(b["h"] - b["l"], abs(b["h"] - p_["c"]), abs(b["l"] - p_["c"])) for p_, b in zip(daily_rows, daily_rows[1:])]
        atr = sum(trs[-14:]) / 14.0
        hh = max(b["h"] for b in rows)
        return round_to_tick(hh - k * atr, "down"), "%s x ATR %s under the high %s since the entry" % (_n(k), _p(atr), _p(hh))
    raise TicketError("--to is breakeven, ma10 / ma20 / ma50, or chandelier:3 (or give --new-stop)")


def plan_trail_rule(pos):
    """The position's own trail from its plan (india-exit manage.trail): maN or chandelier:K; else breakeven."""
    tr = (pos.get("manage") or {}).get("trail") if isinstance(pos.get("manage"), dict) else None
    if isinstance(tr, dict):
        if tr.get("kind") == "close_below_ma" and tr.get("n"):
            return "ma%d" % int(tr["n"])
        if tr.get("kind") == "chandelier" and tr.get("k"):
            return "chandelier:%s" % _n(tr["k"])
    return "breakeven"


def cmd_trail(a):
    """Move a CNC position's GTT stop UP (breakeven, a moving average, a chandelier, or a price). Never down.
    Prints the exact modify_gtt_order call; nothing moves without the user's yes and Claude's Allow once card."""
    cfg = read_json(a.config, "config", required=False) or {}
    now, today = _clock(a)
    sym = str(a.symbol).upper()
    pf = read_json(a.portfolio, "portfolio")
    pos = next((p for p in pf.get("positions", []) if str(p.get("ticker", "")).upper() == sym), None)
    if not pos:
        raise TicketError("%s is not in %s" % (sym, a.portfolio))
    old = _f(pos.get("stop"))
    if a.applied:
        new = _f(a.new_stop)
        if new is None:
            raise TicketError("--applied needs --new-stop P: the stop Kite accepted")
        pos["stop"] = new
        write_json(a.portfolio, pf)
        st = load_state(a.state)
        st.setdefault("orders", []).append({"at": ist_iso(now), "date": today, "symbol": sym, "status": "trailed",
                                            "from": old, "to": new, "plain": "stop %s -> %s" % (_p(old or 0), _p(new))})
        write_json(a.state, st)
        print("Recorded: the %s stop is now %s (was %s) in %s." % (sym, _p(new), _p(old or 0), a.portfolio))
        return 0
    if a.new_stop is not None:
        new, how = round_to_tick(float(a.new_stop), "down"), "your price"
    else:
        rows = load_daily_bundle(a.daily).get(sym, []) if a.daily else []
        new, how = trail_level(a.to or plan_trail_rule(pos), pos, rows)
    if old is not None and new <= old + 0.005:
        print("No move: the new level %s (%s) is not above the current stop %s. A stop only ever moves up."
              % (_p(new), how, _p(old)))
        return 1
    g = None
    if a.gtts:
        act = [x for x in kite_gtts(read_json(a.gtts, "get_gtts answer")) if x["symbol"] == sym and x["status"] == "active"]
        g = act[0] if act else None
        if not act and not cfg.get("paper", True):
            raise TicketError("no ACTIVE GTT for %s in %s: there is no stop at Kite to move. Run reconcile" % (sym, a.gtts))
    lp = _f(a.price) or (g or {}).get("last_price")
    if lp is not None and new >= lp - 0.005:
        raise TicketError("the new stop %s is at or above the last price %s: it would trigger at once. Sell instead "
                          "(ticket.py flatten)" % (_p(new), _p(lp)))
    target = (g["triggers"][-1] if g and len(g["triggers"]) > 1 else None) or _f(pos.get("target"))
    qty = int(_f(pos.get("shares")) or 0)
    lower_limit = round_to_tick(new * 0.99, "down")
    call = {"trigger_id": (g or {}).get("id"), "exchange": pos.get("exchange") or "NSE", "tradingsymbol": sym,
            "last_price": lp, "transaction_type": "SELL", "product": "CNC", "trigger_type": "two-leg",
            "upper_trigger_value": target, "upper_quantity": qty, "upper_limit_price": target,
            "lower_trigger_value": new, "lower_quantity": qty, "lower_limit_price": lower_limit}
    plain_t = "move the %s stop from %s to %s (%s), %d shares" % (sym, _p(old or 0), _p(new), how, qty)
    if not a.reply:
        print("TRAIL ticket (%s): %s." % ("PAPER" if cfg.get("paper", True) else "LIVE, real money", plain_t))
        print("Kite MCP modify_gtt_order with exactly:")
        print(json.dumps({k: v for k, v in call.items() if v is not None}, indent=2))
        print('Ask: "Move the %s stop to %s? Reply yes or no." Then: ticket.py trail --symbol %s --new-stop %s '
              '--reply "<their words>"' % (sym, _p(new), sym, _p(new)))
        return 0
    words = re.findall(r"[a-z']+", a.reply.lower())
    if not words or words[0] not in YES_WORDS or (DOUBT_WORDS - {"stop"}) & set(words[1:]) or BATCH_WORDS & set(words):
        print("Not recorded: only an explicit yes for this one move counts. Ask again.")
        return 1
    if cfg.get("paper", True):
        pos["stop"] = new
        write_json(a.portfolio, pf)
        st = load_state(a.state)
        st.setdefault("orders", []).append({"at": ist_iso(now), "date": today, "symbol": sym, "status": "trailed",
                                            "from": old, "to": new, "reply": a.reply, "paper_fill": True,
                                            "plain": plain_t})
        write_json(a.state, st)
        print("PAPER: %s. Recorded in %s; nothing was sent to Zerodha." % (plain_t[0].upper() + plain_t[1:], a.portfolio))
        return 0
    print("Recorded your yes: %s. Now call Kite MCP modify_gtt_order with exactly:" % plain_t)
    print(json.dumps({k: v for k, v in call.items() if v is not None}, indent=2))
    print("After Allow once and Kite's OK: ticket.py trail --symbol %s --applied --new-stop %s" % (sym, _p(new)))
    return 0


def cmd_panic(a):
    """Every pack exit leg cancelled and every MIS position closed: the calls and the tickets, nothing placed."""
    cfg = read_json(a.config, "config", required=False) or {}
    now, today = _clock(a)
    held = kite_positions(read_json(a.positions, "get_positions answer (save Kite's get_positions verbatim)"))
    ords = kite_open_orders(read_json(a.kite_orders, "get_orders answer", required=False) or [])
    cancels = [o for o in ords if str(o.get("transaction_type", "")).upper() == "SELL"
               and (not a.pack_only or str(o.get("tag", "")).lower().startswith("india"))]
    tickets = []
    for (sym, prod), q in sorted(held.items()):
        if prod != "MIS" or q <= 0:
            continue
        tickets.append({"variety": "regular", "exchange": "NSE", "tradingsymbol": sym, "transaction_type": "SELL",
                        "quantity": int(q), "product": "MIS", "order_type": "MARKET", "validity": "DAY",
                        "tag": "indiapanic", "why": "kill switch: close the whole %s MIS position" % sym,
                        "plan": {"symbol": sym, "exchange": "NSE"}})
    print("KILL SWITCH at %s IST. Nothing is placed by this tool." % ist_iso(now)[11:16])
    print("1. Cancel these working SELL orders first, so they cannot sell the same shares again "
          "(each its own Allow once card):")
    for o in cancels:
        print("   cancel_order with exactly: %s   (%s %s %s)" % (
            json.dumps({"variety": o.get("variety") or "regular", "order_id": str(o.get("order_id", ""))}),
            o.get("order_type"), o.get("tradingsymbol"), _n(_f(o.get("quantity")) or 0)))
    if not cancels:
        print("   none")
    if not tickets:
        print("2. No open MIS position to close.")
        return 0
    doc = {"created_by": "india-broker", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "proposed",
           "paper": bool(cfg.get("paper", True)), "broker": "zerodha", "currency": "INR",
           "note": "Kill switch. Exits only: india-risk never blocks them by a day limit. Still one yes per order.",
           "source": "ticket.py panic on %s" % today, "orders": tickets}
    write_json(a.orders, doc)
    print("2. Wrote %d MARKET SELL ticket%s to %s: %s." % (len(tickets), "" if len(tickets) == 1 else "s", a.orders,
                                                         ", ".join("%s %s" % (t["tradingsymbol"], t["quantity"])
                                                                   for t in tickets)))
    print("3. india-risk check.py (exits pass), then ticket.py show and a yes for each.")
    return 0


# ---------------------------------------------------------------- the journal

def wilson(k, n, z=1.645):
    """90 % Wilson interval for k wins in n trades, as fractions."""
    if not n:
        return None
    p = float(k) / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return max(0.0, mid - half), min(1.0, mid + half)


def _charges(buy_value, sell_value, product="MIS", exchange="NSE"):
    """Zerodha's equity charges, as in india-budget and india-risk (list as of 2026-10)."""
    intraday = str(product).upper() == "MIS"
    turnover = buy_value + sell_value
    brok = (min(20.0, 0.0003 * buy_value) + min(20.0, 0.0003 * sell_value)) if intraday else 0.0
    stt = 0.00025 * sell_value if intraday else 0.001 * turnover
    exch = (0.0000375 if str(exchange).upper() == "BSE" else 0.0000297) * turnover
    sebi = turnover * 10.0 / 1e7
    stamp = (0.00003 if intraday else 0.00015) * buy_value
    gst = 0.18 * (brok + exch + sebi)
    dp = DP_CHARGE if (not intraday and sell_value > 0) else 0.0      # CDSL DP charge on a delivery sell
    return round(brok + stt + exch + sebi + stamp + gst + dp, 2)


def sessions_between(d0, d1):
    """Trading sessions held, entry day to exit day (0 = same day), counting weekdays."""
    try:
        a, b = datetime.date.fromisoformat(d0), datetime.date.fromisoformat(d1)
    except (TypeError, ValueError):
        return None
    n, cur = 0, a
    while cur < b:
        cur += datetime.timedelta(days=1)
        if cur.weekday() < 5:
            n += 1
    return n


def journal(state, days=None, daily=None):
    """Round trips from the fills (oldest lot first, across days: a swing bought Monday and sold Thursday is
    one trade), each tied to the entry record india-risk passed (stop, plan entry, setup, horizon, catalyst)
    for its R multiple and slippage. days: keep trades whose EXIT falls on one of these days. daily: {SYMBOL:
    [{"d", "h", "l"}]} daily bars, for the worst (MAE) and best (MFE) excursion in R while it was held."""
    recs = (state or {}).get("orders", [])
    entries = {}
    for r in recs:
        if r.get("status") == "placed" and r.get("kind", "entry") == "entry" and str(r.get("side")) == "buy":
            entries.setdefault((r.get("symbol"), rec_day(r)), r)
    lots, trades = {}, []
    for r in recs:
        if r.get("status") != "filled":
            continue
        day = rec_day(r)
        sym, side = str(r.get("symbol", "")).upper(), str(r.get("side", "")).lower()
        q, px = _f(r.get("qty")) or 0.0, _f(r.get("price"))
        if px is None or q <= 0:
            continue
        book = lots.setdefault(sym, [])
        if side == "buy":
            book.append({"qty": q, "px": px, "day": day, "at": r.get("at"), "entry": entries.get((sym, day)) or {}})
            continue
        left = q
        while left > 1e-9 and book:
            lot = book[0]
            take = min(left, lot["qty"])
            e = lot["entry"]
            gross = take * (px - lot["px"])
            prod = e.get("product") or ("CNC" if lot["day"] != day else "MIS")
            ch = _charges(take * lot["px"], take * px, prod, e.get("exchange") or "NSE")
            if days and day not in days:
                lot["qty"] -= take
                left -= take
                if lot["qty"] <= 1e-9:
                    book.pop(0)
                continue
            stop = _f(e.get("stop"))
            risk = (lot["px"] - stop) if stop and lot["px"] > stop else None
            pe = _f(e.get("plan_entry"))
            trades.append({"day": lot["day"], "symbol": sym, "qty": take, "buy": lot["px"], "sell": px,
                           "exit": r.get("exit"), "setup": e.get("setup") or "?", "gross": round(gross, 2),
                           "charges": ch, "net": round(gross - ch, 2),
                           "r": round((gross - ch) / (risk * take), 2) if risk else None,
                           "entry_slip_r": round((lot["px"] - pe) / risk, 3) if risk and pe else None,
                           "paper": bool(r.get("paper_fill")), "exit_day": day,
                           "held_sessions": sessions_between(lot["day"], day),
                           "horizon": e.get("horizon") or ("swing" if lot["day"] != day else "intraday"),
                           "catalyst": e.get("catalyst") or "chart only", "product": prod})
            t = trades[-1]
            bars = [b for b in (daily or {}).get(sym, []) if lot["day"] <= str(b["d"]) <= day]
            if bars and risk:
                t["mae_r"] = round((min(b["l"] for b in bars) - lot["px"]) / risk, 2)
                t["mfe_r"] = round((max(b["h"] for b in bars) - lot["px"]) / risk, 2)
            lot["qty"] -= take
            left -= take
            if lot["qty"] <= 1e-9:
                book.pop(0)
    return trades


def summarize(trades):
    n = len(trades)
    if not n:
        return None
    wins = sum(1 for t in trades if t["net"] > 0)
    rs = [t["r"] for t in trades if t["r"] is not None]
    eq, peak, dd = 0.0, 0.0, 0.0
    for t in trades:
        eq += t["net"]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    slips = [t["entry_slip_r"] for t in trades if t["entry_slip_r"] is not None]
    return {"trades": n, "wins": wins, "win_rate": round(wins / float(n), 3), "win_rate_90": wilson(wins, n),
            "net": round(sum(t["net"] for t in trades), 2), "charges": round(sum(t["charges"] for t in trades), 2),
            "avg_r": round(sum(rs) / len(rs), 3) if rs else None, "expectancy_inr": round(eq / n, 2),
            "max_drawdown": round(dd, 2), "avg_entry_slip_r": round(sum(slips) / len(slips), 3) if slips else None}


def cmd_journal(a):
    state = load_state(a.state)
    now, today = _clock(a)
    days = None if a.all else {today}
    if a.days:
        start = to_ist(now).date() - datetime.timedelta(days=a.days - 1)
        days = {(start + datetime.timedelta(days=i)).isoformat() for i in range(a.days)}
    daily = load_daily_bundle(a.daily) if getattr(a, "daily", None) else None
    trades = journal(state, days, daily)
    if getattr(a, "horizon", None):
        trades = [t for t in trades if t["horizon"] == a.horizon]
    groups = {}
    for t in trades:
        groups.setdefault("setup:" + t["setup"], []).append(t)
        groups.setdefault("symbol:" + t["symbol"], []).append(t)
        groups.setdefault("horizon:" + t["horizon"], []).append(t)
        groups.setdefault("catalyst:" + t["catalyst"], []).append(t)
    if a.json:
        print(json.dumps({"trades": trades, "total": summarize(trades),
                          "groups": {k: summarize(v) for k, v in sorted(groups.items())}}, indent=2))
        return 0 if trades else 1
    if not trades:
        print("No closed trades%s. A trade appears here once its sell is recorded (paper-run, fill or result)."
              % ("" if a.all or a.days else " today"))
        return 1
    for t in trades:
        print("%s  %-10s %4s  buy %s  sell %s  net %s  %s%s%s%s%s" % (
            t["day"], t["symbol"], _n(t["qty"]), _p(t["buy"]), _p(t["sell"]), _money(t["net"]),
            ("%+.2fR" % t["r"]) if t["r"] is not None else "R n/a",
            ("  held %d session%s to %s" % (t["held_sessions"], "" if t["held_sessions"] == 1 else "s", t["exit_day"]))
            if t.get("held_sessions") else "",
            ("  MAE %+.2fR MFE %+.2fR" % (t["mae_r"], t["mfe_r"])) if t.get("mae_r") is not None else "",
            ("  (%s)" % t["exit"]) if t.get("exit") else "", "  paper" if t["paper"] else ""))
    s_ = summarize(trades)
    lo, hi = s_["win_rate_90"]
    print("%d trade%s: %d won (%.0f %%; 90 %% interval %.0f-%.0f %%), net %s after %s charges, average %s, "
          "expectancy %s a trade, worst drawdown %s." % (
              s_["trades"], "" if s_["trades"] == 1 else "s", s_["wins"], 100 * s_["win_rate"], 100 * lo, 100 * hi,
              _money(s_["net"]), _money(s_["charges"]),
              ("%+.2fR" % s_["avg_r"]) if s_["avg_r"] is not None else "R n/a", _money(s_["expectancy_inr"]),
              _money(s_["max_drawdown"])))
    if s_["avg_entry_slip_r"] is not None:
        print("Entry slippage against the plan: %+.3fR on average." % s_["avg_entry_slip_r"])
    for prefix, title in (("horizon:", "By horizon"), ("catalyst:", "By catalyst"), ("setup:", "By setup")):
        keys = [k for k in sorted(groups) if k.startswith(prefix)]
        if len(keys) < 2:
            continue
        print("%s:" % title)
        for k in keys:
            g = summarize(groups[k])
            lo, hi = g["win_rate_90"]
            print("  %-22s %3d trade%s, won %.0f %% (90 %%: %.0f-%.0f %%), %s, expectancy %s" % (
                k[len(prefix):], g["trades"], " " if g["trades"] == 1 else "s", 100 * g["win_rate"], 100 * lo,
                100 * hi, ("avg %+.2fR" % g["avg_r"]) if g["avg_r"] is not None else "R n/a",
                _money(g["expectancy_inr"])))
    if s_["trades"] < 30:
        print("Under 30 trades: the interval is wide, so this says little yet about whether the setup works.")
    return 0


def load_daily_bundle(path):
    """A Yahoo daily chart JSON, or a bundle {yahoo_symbol: chart} -> {SYMBOL: [{"d", "h", "l", "c"}]}."""
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            doc = json.load(fh)
    else:
        doc = read_json(path, "daily bars")
    charts = {doc["chart"]["result"][0]["meta"]["symbol"]: doc} if isinstance(doc, dict) and "chart" in doc else doc
    out = {}
    for ysym, ch in (charts or {}).items():
        try:
            r = ch["chart"]["result"][0]
        except (KeyError, TypeError, IndexError):
            continue
        q = (r.get("indicators") or {}).get("quote", [{}])[0]
        rows = []
        for i, t in enumerate(r.get("timestamp") or []):
            c, h, lo = (q.get(k, [None])[i] if i < len(q.get(k) or []) else None for k in ("close", "high", "low"))
            if c is None:
                continue
            d = to_ist(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=t)).date().isoformat()
            rows.append({"d": d, "h": h if h is not None else c, "l": lo if lo is not None else c, "c": c})
        out[str(ysym).upper().replace(".NS", "").replace(".BO", "")] = rows
    return out


# ---------------------------------------------------------------- paper-run: fills from real bars

def _bar_ts(text):
    s_ = str(text).strip().replace("Z", "+00:00")
    m = re.match(r"^(.*[T ]\d{2}:\d{2}(?::\d{2})?)([+-]\d{2})(\d{2})$", s_)
    if m:
        s_ = "%s%s:%s" % m.groups()
    dt = datetime.datetime.fromisoformat(s_)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
    return int(dt.timestamp())


def parse_bars(doc):
    """A saved Yahoo chart JSON or a broker candle file (Kite get_historical_data) -> [{"t","o","h","l","c"}]."""
    out = []
    if isinstance(doc, dict) and isinstance(doc.get("chart"), dict):
        res = (doc["chart"].get("result") or [None])[0] or {}
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
        for i, t in enumerate(res.get("timestamp") or []):
            row = [(q.get(k) or [None] * (i + 1))[i] if i < len(q.get(k) or []) else None
                   for k in ("open", "high", "low", "close")]
            if t is None or row[3] is None:
                continue
            o, h, l, c = [float(row[3] if x is None else x) for x in row]
            out.append({"t": int(t), "o": o, "h": h, "l": l, "c": c})
        return sorted(out, key=lambda b: b["t"])
    if isinstance(doc, dict):
        doc = doc.get("data")
        if isinstance(doc, dict):
            doc = doc.get("candles")
    if not isinstance(doc, list):
        return None
    for c in doc:
        if isinstance(c, list) and len(c) >= 5:
            c = {"date": c[0], "open": c[1], "high": c[2], "low": c[3], "close": c[4]}
        if not isinstance(c, dict) or "date" not in c or c.get("close") is None:
            return None
        cl = float(c["close"])
        out.append({"t": _bar_ts(c["date"]), "o": float(c.get("open") or cl), "h": float(c.get("high") or cl),
                    "l": float(c.get("low") or cl), "c": cl})
    return sorted(out, key=lambda b: b["t"])


def simulate_exit(bars, start_ts, stop, target, flat_ts, slip_bps=0.0):
    """Walk the bars that start at or after start_ts. Stop first when one bar touches both (the conservative
    call); a bar that opens through the stop fills at its open; the flat-by exit sells at the open of the first
    bar at or after flat_ts. -> (outcome, price, bar start) or (None, None, last bar start) if still open."""
    slip = float(slip_bps or 0) / 10000.0
    last = None
    for b in bars:
        if b["t"] < start_ts:
            continue
        last = b["t"]
        if flat_ts is not None and b["t"] >= flat_ts:
            return "flat-by", b["o"] * (1 - slip), b["t"]
        if stop is not None and b["l"] <= stop:
            return "stop", min(b["o"], stop) * (1 - slip), b["t"]
        if target is not None and b["h"] >= target:
            return "target", max(b["o"], target), b["t"]
    return None, None, last


def cmd_paper_run(a):
    orders, cfg, risk, state, today, now = _load(a)
    if not cfg.get("paper", True):
        raise TicketError("paper-run is for paper accounts only; a live account's exits are real Kite orders")
    order = _pick(orders, a.index)
    if not is_entry_with_exits(order):
        raise TicketError("order %d has no exit plan" % a.index)
    fp = fingerprint(order)
    placed = [r for r in state.get("orders", []) if r.get("fingerprint") == fp and r.get("status") == "placed"
              and rec_day(r) == today]
    if not placed:
        raise TicketError("order %d has no paper fill today: approve it first" % a.index)
    sym = str(order.get("tradingsymbol", "")).upper()
    pf = read_json(a.portfolio, "portfolio", required=False) or {}
    qty = sum(_f(p.get("shares")) or 0 for p in pf.get("positions", []) if str(p.get("ticker", "")).upper() == sym)
    if qty <= 0:
        print("Nothing open in %s: its exit is already recorded." % sym)
        return 1
    bars = parse_bars(read_json(a.bars, "bars file (a saved Kite get_historical_data or Yahoo chart answer)"))
    if not bars:
        raise TicketError("%s is not a Kite candle or Yahoo chart file" % a.bars)
    start = _bar_ts(placed[-1]["at"])
    stop, _, target = legs(order)
    plan = order.get("plan") or {}
    cas, _ = cas_status(sym, plan, cfg, load_fo_list(a.fo_list)[0], None)
    rules = session_rules(cas, today)
    flat_by, _ = resolve_flat_by(plan.get("flat_by") or cfg.get("flat_by"), rules)
    flat_ts = _bar_ts("%sT%s:00+05:30" % (today, flat_by))
    outcome, px, t = simulate_exit(bars, start, stop, target, flat_ts, cfg.get("slippage_bps") or 0)
    if outcome is None:
        when = to_ist(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=t)).strftime("%H:%M") if t else "?"
        print("Still open after the last bar (%s IST): neither the stop %s nor the target %s, and flat-by %s not "
              "reached. Run again with newer bars." % (when, _p(stop), _p(target), flat_by))
        return 1
    px = round_to_tick(px)
    at = ist_iso(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=t))
    apply_fill(a.portfolio, cfg, sym, "sell", qty, px, today, order.get("exchange", "NSE"), order.get("product"))
    log_fill(a.state, now, today, sym, "sell", qty, px, paper=True, note=outcome, at=at)
    print("PAPER %s: SELL %s %s at %s, bar of %s IST (%s). Recorded; nothing went to Zerodha."
          % (outcome.upper(), _n(qty), sym, _p(px), at[11:16], os.path.basename(a.bars)))
    print("See it in the journal: ticket.py journal.")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Order tickets and your yes (india-broker). Never places orders.")
    sub = ap.add_subparsers(dest="cmd")

    def clock(p):
        p.add_argument("--now", help="pretend it is this IST time, e.g. \"2026-10-19 09:50\"")
        p.add_argument("--today", help="YYYY-MM-DD (default: today in IST)")

    def common(p):
        p.add_argument("--orders", default="trader-in/orders.json")
        p.add_argument("--config", default="trader-in/config.json")
        p.add_argument("--risk", default="trader-in/state/risk.json")
        p.add_argument("--state", default="trader-in/state/broker.json")
        clock(p)

    def kite_args(p):
        p.add_argument("--kite-ltp", metavar="FILE", help="a saved Kite get_ltp answer: the ticket's last price")
        p.add_argument("--price", action="append", metavar="SYM=PRICE", help="a price Claude just got from get_ltp")

    p = sub.add_parser("show", help="render the tickets")
    common(p)
    kite_args(p)
    p.add_argument("--index", type=int)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("approve", help="record the user's explicit yes for one order")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply", required=True, help="the user's reply, word for word")
    kite_args(p)
    p.add_argument("--fill-price", help="paper only: the simulated fill price (default: limit or plan entry)")
    p.add_argument("--portfolio", default="trader-in/portfolio.json")
    p = sub.add_parser("decline", help="record a no")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply")
    p = sub.add_parser("result", help="live: record what happened after the Allow once / Deny card")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--status", required=True, choices=["placed", "denied", "failed"])
    p.add_argument("--broker-id")
    p.add_argument("--note")
    p.add_argument("--filled-qty")
    p.add_argument("--filled-price")
    p.add_argument("--portfolio", default="trader-in/portfolio.json")
    p = sub.add_parser("exits", help="the exit-leg Kite calls for a filled entry")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--last-price", help="the fill price or get_ltp, for a CNC GTT's last_price")
    p = sub.add_parser("fill", help="record a fill in trader-in/portfolio.json")
    p.add_argument("--symbol", required=True)
    p.add_argument("--exchange", default="NSE", choices=["NSE", "BSE"])
    p.add_argument("--side", required=True, choices=["buy", "sell"])
    p.add_argument("--qty", required=True)
    p.add_argument("--price", required=True)
    p.add_argument("--date", help="YYYY-MM-DD (default: today in IST)")
    p.add_argument("--now")
    p.add_argument("--portfolio", default="trader-in/portfolio.json")
    p.add_argument("--config", default="trader-in/config.json")
    p.add_argument("--state", default="trader-in/state/broker.json")
    p = sub.add_parser("reconcile", help="compare Kite's positions and orders with the pack: orphan exit legs")
    clock(p)
    p.add_argument("--positions", required=True, metavar="FILE", help="a saved Kite get_positions answer")
    p.add_argument("--kite-orders", metavar="FILE", help="a saved Kite get_orders answer")
    p.add_argument("--holdings", metavar="FILE", help="a saved Kite get_holdings answer (CNC shares from earlier days)")
    p.add_argument("--gtts", metavar="FILE", help="a saved Kite get_gtts answer: every CNC holding needs an active GTT stop")
    p.add_argument("--kite-ltp", metavar="FILE", help="a saved get_ltp answer: spots a triggered GTT whose LIMIT sell sits above the market")
    p.add_argument("--portfolio", default="trader-in/portfolio.json")
    p.add_argument("--out", default="trader-in/state/reconcile.json")
    p = sub.add_parser("trail", help="swing: move a CNC position's GTT stop up (breakeven, maN, chandelier:K, a price)")
    clock(p)
    p.add_argument("--symbol", required=True)
    p.add_argument("--to", help="breakeven, ma10, ma20, ma50 or chandelier:3 (needs --daily); default the plan's trail")
    p.add_argument("--new-stop", help="the new stop price")
    p.add_argument("--daily", metavar="FILE", help="a saved Yahoo daily chart (or a bundle) for maN / chandelier")
    p.add_argument("--gtts", metavar="FILE", help="a saved Kite get_gtts answer: the GTT to modify")
    p.add_argument("--price", help="the last price (else the GTT's last_price)")
    p.add_argument("--reply", help="the user's reply, word for word")
    p.add_argument("--applied", action="store_true", help="live: Kite accepted the modify; record the new stop")
    p.add_argument("--portfolio", default="trader-in/portfolio.json")
    p.add_argument("--state", default="trader-in/state/broker.json")
    p.add_argument("--config", default="trader-in/config.json")
    p = sub.add_parser("panic", help="kill switch: cancel every working SELL leg and close every MIS position")
    clock(p)
    p.add_argument("--positions", required=True, metavar="FILE", help="a saved Kite get_positions answer")
    p.add_argument("--kite-orders", metavar="FILE", help="a saved Kite get_orders answer")
    p.add_argument("--orders", default="trader-in/orders.json", help="where the SELL tickets are written")
    p.add_argument("--config", default="trader-in/config.json")
    p.add_argument("--pack-only", action="store_true", help="cancel only orders tagged by this pack (india...)")
    p = sub.add_parser("journal", help="your closed trades: R multiples, win rate, expectancy, drawdown")
    clock(p)
    p.add_argument("--state", default="trader-in/state/broker.json")
    p.add_argument("--all", action="store_true", help="every day in the log, not just today")
    p.add_argument("--days", type=int, help="the last N calendar days (by the exit day)")
    p.add_argument("--horizon", choices=["intraday", "swing"], help="only intraday or only swing trades")
    p.add_argument("--daily", metavar="FILE", help="saved Yahoo daily bars (or a bundle): MAE / MFE while held")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("paper-run", help="paper: fill the stop, target or flat-by exit from saved bars")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--bars", required=True, metavar="FILE", help="saved Kite candles or Yahoo chart for the day")
    p.add_argument("--portfolio", default="trader-in/portfolio.json")
    p.add_argument("--fo-list", default="trader-in/fo_list.txt")
    p = sub.add_parser("flatten", help="a SELL ticket that closes a symbol's position by flat_by")
    p.add_argument("--symbol", required=True)
    p.add_argument("--qty", help="shares you hold, from get_positions (default: trader-in/portfolio.json)")
    p.add_argument("--product", choices=["MIS", "CNC"])
    p.add_argument("--exchange", choices=["NSE", "BSE"])
    p.add_argument("--orders", default="trader-in/orders.json", help="where the ticket is written")
    p.add_argument("--portfolio", default="trader-in/portfolio.json")
    p.add_argument("--plan", default="trader-in/plan.json")
    p.add_argument("--config", default="trader-in/config.json")
    p.add_argument("--fo-list", default="trader-in/fo_list.txt",
                   help="NSE F&O symbols (CAS stocks): trader-in/fo_list.txt or fo_mktlots.csv")
    p.add_argument("--cas", choices=["yes", "no"], help="override: is this a closing-auction (F&O) stock?")
    clock(p)
    p = sub.add_parser("log", help="today's decisions")
    p.add_argument("--state", default="trader-in/state/broker.json")
    clock(p)
    p.add_argument("--all", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"show": cmd_show, "approve": cmd_approve, "decline": cmd_decline, "result": cmd_result,
                "exits": cmd_exits, "fill": cmd_fill, "flatten": cmd_flatten, "log": cmd_log,
                "reconcile": cmd_reconcile, "panic": cmd_panic, "journal": cmd_journal, "trail": cmd_trail,
                "paper-run": cmd_paper_run}[a.cmd](a)
    except TicketError as e:
        print("ticket.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
