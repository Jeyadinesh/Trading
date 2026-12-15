"""Swing (CNC, held for days) tests across the pack. Offline only.

tests/fixtures/shared/daily-2y-2026-12-15.json.gz holds real Yahoo daily charts (range=2y, interval=1d,
fetched 2026-12-15 after the close) for ten NIFTY stocks, the NIFTY 50 (^NSEI) and seven NSE sectoral
indices, as a bundle {yahoo_symbol: chart document}. The last bar is Tue 2026-12-15."""

import datetime
import gzip
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX

DAILY = os.path.join(FIX, "shared", "daily-2y-2026-12-15.json.gz")
NOW = "2026-12-15 16:00"

exitp = load("india-exit", "exit")
size = load("india-budget", "size")
check = load("india-risk", "check")


def run(mod, argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = mod.main(argv)
    return code, out.getvalue(), err.getvalue()


def daily_bars(sym):
    with gzip.open(DAILY, "rt", encoding="utf-8") as fh:
        doc = json.load(fh)
    return _bars(doc[sym if sym.startswith("^") else sym + ".NS"])


def _bars(chart):
    r = chart["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(r["timestamp"]):
        if q["close"][i] is None:
            continue
        d = exitp.to_ist(exitp.utc_of(t)).date()
        out.append({"d": d, "o": q["open"][i], "h": q["high"][i], "l": q["low"][i], "c": q["close"][i],
                    "v": q["volume"][i] or 0})
    return out


class Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ti = os.path.join(self.dir, "trader-in")
        os.makedirs(os.path.join(self.ti, "state"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def p(self, *parts):
        return os.path.join(self.ti, *parts)

    def write(self, name, doc):
        path = self.p(*name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        return path

    def read(self, name):
        with open(self.p(*name.split("/")), encoding="utf-8") as fh:
            return json.load(fh)


# ---------------------------------------------------------------- india-exit

class ExitSwing(Tmp):
    base = ["plan", "--horizon", "swing", "--symbol", "RELIANCE", "--entry", "1271", "--date", "2026-12-15",
            "--daily", DAILY, "--no-fetch", "--cas", "yes", "--now", NOW]

    def plan(self, *extra):
        args = self.base + ["--config", self.p("config.json"), "--events", self.p("events.json"),
                            "--write", self.p("plan.json"), "--json"] + list(extra)
        code, out, err = run(exitp, args)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_load_daily_drops_a_forming_bar_and_later_days(self):
        bars = exitp.load_daily("RELIANCE", "NSE", datetime.date(2026, 12, 15), DAILY,
                                exitp.parse_now("2026-12-15 11:00"))
        self.assertEqual(bars[-1]["d"], datetime.date(2026, 12, 14))
        bars = exitp.load_daily("RELIANCE", "NSE", datetime.date(2026, 12, 15), DAILY, exitp.parse_now(NOW))
        self.assertEqual(bars[-1]["d"], datetime.date(2026, 12, 15))
        self.assertGreater(len(bars), 480)

    def test_sessions_skip_weekends_and_holidays(self):
        # Fri 2026-12-18 + 1 session = Mon 2026-12-21; Christmas (Fri 2026-12-25) is an NSE holiday
        self.assertEqual(exitp.add_sessions(datetime.date(2026, 12, 18), 1), datetime.date(2026, 12, 21))
        self.assertEqual(exitp.add_sessions(datetime.date(2026, 12, 24), 1), datetime.date(2026, 12, 28))
        self.assertEqual(exitp.add_sessions(datetime.date(2026, 12, 19), 0), datetime.date(2026, 12, 21))

    def test_atr_d_stop_cnc_no_flat_by_and_the_hold(self):
        p = self.plan("--stop", "atr-d:2")
        self.assertEqual(p["horizon"], "swing")
        self.assertEqual(p["product"], "CNC")
        self.assertIsNone(p["flat_by"])
        self.assertEqual(p["max_hold_sessions"], 10)
        self.assertEqual(p["max_hold_until"], "2026-12-30")      # 10 sessions, Christmas skipped
        self.assertEqual(p["valid_until"], "2026-12-15")
        self.assertAlmostEqual(p["risk_per_share"], round(1271 - p["stop"], 2))
        self.assertAlmostEqual(p["stop_atr_multiple"], 2.0, places=1)
        self.assertEqual(p["target"], 1377.8)                     # 2R, rounded down to the 0.10 tick

    def test_gap_risk_is_in_r_and_at_least_one(self):
        p = self.plan("--stop", "atr-d:2")
        g = p["gap_risk"]
        self.assertEqual(g["sessions"], 250)
        self.assertGreaterEqual(g["gap_risk_r"], 1.0)
        self.assertGreaterEqual(g["worst_r"], g["gap_risk_r"])
        self.assertAlmostEqual(g["gap_risk_r"], round(1 + p["stop"] * g["p95_down_pct"] / 100 / p["risk_per_share"], 2),
                               places=1)

    def test_swing_low_and_ma_stops(self):
        p = self.plan("--stop", "swing-low:10")
        lows = [b["l"] for b in daily_bars("RELIANCE")[-10:]]
        self.assertLessEqual(p["stop"], min(lows))
        self.assertGreater(p["stop"], min(lows) - 0.1)            # rounded down to the 0.10 tick
        with self.assertRaises(exitp.PlanError):
            exitp.parse_stop("ma:2.5")
        code, out, err = run(exitp, self.base + ["--stop", "ma:20", "--config", self.p("c.json")])
        self.assertEqual(code, 1)                 # the 20-day average is above the entry: refused
        self.assertIn("at or above the entry", err)

    def test_structure_target_sits_a_tick_under_resistance(self):
        p = self.plan("--stop", "atr-d:2", "--target", "structure")
        r = p["resistance"]
        self.assertAlmostEqual(p["target"], round(r["price"] - 0.1, 2))
        self.assertIn("one tick under", p["target_label"])

    def test_events_inside_the_hold_are_listed_and_warned(self):
        self.write("events.json", {"events": [
            {"symbol": "RELIANCE", "date": "2026-12-22", "type": "results", "note": "Q3"},
            {"symbol": "*", "date": "2026-12-19", "type": "rbi_mpc", "note": ""},
            {"symbol": "TCS", "date": "2026-12-20", "type": "results"},
            {"symbol": "RELIANCE", "date": "2027-02-01", "type": "results"}]})
        p = self.plan("--stop", "atr-d:2")
        self.assertEqual([e["date"] for e in p["events_in_hold"]], ["2026-12-19", "2026-12-22"])
        self.assertTrue(any("inside the hold" in w and "results" in w for w in p["warnings"]))

    def test_swing_management_counts_sessions(self):
        p = self.plan("--stop", "atr-d:2", "--time-stop", "7s@1R", "--trail", "close-below:ma20",
                      "--breakeven-at", "1R")
        m = p["manage"]
        self.assertEqual(m["time_stop"]["sessions"], 7)
        self.assertEqual(m["time_stop"]["by"], "2026-12-24")
        self.assertEqual(m["trail"]["kind"], "close_below_ma")
        self.assertEqual(m["trail"]["n"], 20)
        self.assertIn("breakeven_price", m)
        code, _, err = run(exitp, self.base + ["--stop", "atr-d:2", "--time-stop", "13:30@0.5R",
                                               "--config", self.p("c.json")])
        self.assertEqual(code, 1)
        self.assertIn("counts sessions", err)

    def test_intraday_and_swing_rules_do_not_mix(self):
        code, _, err = run(exitp, self.base + ["--stop", "or-mid", "--config", self.p("c.json")])
        self.assertEqual(code, 1)
        self.assertIn("intraday stop", err)
        code, _, err = run(exitp, ["plan", "--symbol", "RELIANCE", "--entry", "1271", "--stop", "swing-low:5",
                                   "--no-fetch", "--cas", "yes", "--now", NOW, "--config", self.p("c.json")])
        self.assertEqual(code, 1)
        self.assertIn("--horizon swing", err)

    def test_config_horizon_and_swing_section(self):
        self.write("config.json", {"horizon": "swing", "swing": {"max_hold_sessions": 5, "stop_basis": "close",
                                                                 "trail": "chandelier:3"}})
        args = ["plan", "--symbol", "RELIANCE", "--entry", "1271", "--date", "2026-12-15", "--stop", "atr-d:2",
                "--daily", DAILY, "--no-fetch", "--cas", "yes", "--now", NOW, "--config", self.p("config.json"),
                "--events", self.p("none.json"), "--json"]
        code, out, err = run(exitp, args)
        self.assertEqual(code, 0, err)
        p = json.loads(out)
        self.assertEqual(p["max_hold_until"], "2026-12-22")
        self.assertEqual(p["stop_basis"], "close")
        self.assertEqual(p["manage"]["trail"]["kind"], "chandelier")

    def test_show_prints_a_swing_plan(self):
        self.plan("--stop", "atr-d:2")
        code, out, err = run(exitp, ["show", "--plan", self.p("plan.json"), "--now", NOW])
        self.assertEqual(code, 0, err)
        self.assertIn("SWING (CNC", out)
        self.assertIn("Gap risk", out)
        self.assertNotIn("Flat by", out)


# ---------------------------------------------------------------- india-budget

SWING_PLAN = {"symbol": "RELIANCE", "exchange": "NSE", "side": "buy", "date": "2026-12-15", "horizon": "swing",
              "setup": "breakout_52w", "entry": 1271.0, "stop": 1217.6, "target": 1377.8, "product": "CNC",
              "flat_by": None, "valid_until": "2026-12-16", "max_hold_until": "2026-12-30", "max_hold_sessions": 10,
              "gap_risk_r": 1.23, "events_in_hold": [], "cas": True}
CFG = {"budget": 200000, "cash_buffer_pct": 10, "max_loss_per_trade_inr": 2000, "max_position_pct": 75,
       "max_order_inr": 200000, "min_order_inr": 100, "min_reward_risk": 1.0,
       "max_daily_loss_inr": 6000}


class BudgetSwing(unittest.TestCase):
    def sz(self, plan=None, cfg=None, today="2026-12-15", book=None):
        return size.size_trade(dict(SWING_PLAN, **(plan or {})), dict(CFG, **(cfg or {})), today=today, book=book)

    def test_cnc_no_flat_by_and_the_swing_position_cap(self):
        s = self.sz()
        self.assertEqual(s["product"], "CNC")
        self.assertIsNone(s["flat_by"])
        cap = [l for l in s["limits"] if l["name"] == "position cap"][0]
        self.assertEqual(cap["inr"], 50000.0)                  # swing max_position_pct 25 overrides 75
        o = size.entry_order(s)
        self.assertEqual(o["exit_plan"]["kind"], "gtt-oco")
        self.assertEqual(o["plan"]["horizon"], "swing")
        self.assertEqual(o["plan"]["max_hold_until"], "2026-12-30")

    def test_a_plan_is_good_until_valid_until(self):
        self.assertEqual(self.sz(today="2026-12-16")["horizon"], "swing")
        with self.assertRaises(size.SizeError) as e:
            self.sz(today="2026-12-17")
        self.assertIn("expired", str(e.exception))
        self.assertEqual(self.sz(today="2026-12-14")["qty"] > 0, True)     # sized the evening before

    def test_delivery_charges_include_the_dp_charge(self):
        ch = size.charges(100000, 100000, "CNC")
        self.assertEqual(ch["dp"], 15.93)
        self.assertEqual(size.charges(100000, 0, "CNC")["dp"], 0.0)
        self.assertEqual(size.charges(100000, 100000, "MIS")["dp"], 0.0)

    def test_gap_limit_binds_when_the_stock_gaps(self):
        s = self.sz({"gap_risk_r": 4.0}, {"swing": {"gap_loss_x": 2.0}})
        gap = [l for l in s["limits"] if l["name"] == "gap"][0]
        self.assertEqual(s["bound_by"], "gap")
        self.assertLess(gap["shares"], [l for l in s["limits"] if l["name"] == "max loss"][0]["shares"])
        self.assertLessEqual(s["gap_loss"]["inr"], 4000.0)
        self.assertIn("Gap stress", size.plan_report(s, size.entry_order(s)))

    def test_event_in_hold_halves_or_refuses(self):
        ev = {"events_in_hold": [{"symbol": "RELIANCE", "date": "2026-12-22", "type": "results"}]}
        s = self.sz(ev)
        cut = [l for l in s["limits"] if l["name"] == "event in hold"][0]
        self.assertEqual(cut["inr"], 1000.0)
        s = self.sz(ev, {"swing": {"event_hold_risk_pct": 0}})
        self.assertIn("inside the hold", s["refusal"])
        self.assertIsNone(size.entry_order(s))

    def test_open_book_heat_sector_and_position_count(self):
        pf = {"positions": [
            {"ticker": "TCS", "shares": 10, "stop": 3000.0, "lots": [{"shares": 10, "cost": 32000.0}]},
            {"ticker": "INFY", "shares": 20, "stop": 1500.0, "lots": [{"shares": 20, "cost": 32000.0}]},
            {"ticker": "SBIN", "shares": 5, "lots": [{"shares": 5, "cost": 4500.0}]}]}
        book = size.open_book(pf, {"TCS": 3300.0}, {"TCS": "Information Technology", "INFY": "Information Technology",
                                                   "RELIANCE": "Oil Gas & Consumable Fuels"}, "RELIANCE")
        self.assertEqual(book["heat"], 3000.0 + 2000.0)        # 10 x (3300 - 3000) + 20 x (1600 - 1500)
        self.assertEqual(book["no_stop"], ["SBIN"])
        self.assertEqual(book["sector_risk"]["Information Technology"], 5000.0)
        s = self.sz(book=book, cfg={"swing": {"max_portfolio_heat_pct": 3.0}})
        left = [l for l in s["limits"] if l["name"] == "book left"][0]
        self.assertEqual(left["inr"], 1000.0)                  # 3 % of 2,00,000 minus 5,000
        self.assertEqual(s["bound_by"], "book left")
        s = self.sz(book=book, cfg={"swing": {"max_positions": 3}})
        self.assertIn("max_positions", s["refusal"])

    def test_intraday_plans_still_need_today(self):
        with self.assertRaises(size.SizeError):
            size.size_trade(dict(SWING_PLAN, horizon=None, product="MIS", flat_by="auto"), CFG, today="2026-12-16")


# ---------------------------------------------------------------- india-risk

class RiskSwing(unittest.TestCase):
    NOW = check.parse_now("2026-12-15 10:30")

    def order(self, plan=None, cfg=None):
        s = size.size_trade(dict(SWING_PLAN, **(plan or {})), dict(CFG, **(cfg or {})), today="2026-12-15")
        o = size.entry_order(s)
        self.assertIsNotNone(o, s["refusal"])
        return o

    def run_check(self, orders, cfg=None, portfolio=None, events=None, state=None, sectors=None, now=None):
        return check.check(orders, dict(CFG, **(cfg or {})), portfolio=portfolio, prices={"RELIANCE": 1271.0},
                           state=state, now=now or self.NOW, events=events, sectors=sectors)

    def test_a_sized_swing_order_passes_the_swing_limits(self):
        r = self.run_check([self.order()])
        self.assertEqual(r["results"][0]["verdict"], "PASS", r["results"][0]["reasons"])
        self.assertEqual(r["results"][0]["horizon"], "swing")

    def test_swing_entries_may_go_until_15_25_intraday_ones_stop_at_14_45(self):
        late = check.parse_now("2026-12-15 15:05")
        r = self.run_check([self.order()], now=late)
        self.assertEqual(r["results"][0]["verdict"], "PASS", r["results"][0]["reasons"])

    def test_heat_counts_positions_held_from_earlier_days(self):
        pf = {"cash": 150000, "positions": [
            {"ticker": "TCS", "shares": 10, "stop": 3000.0, "product": "CNC", "lots": [{"shares": 10, "cost": 34000.0}]},
            {"ticker": "INFY", "shares": 20, "stop": 1500.0, "product": "CNC", "lots": [{"shares": 20, "cost": 32000.0}]}]}
        r = self.run_check([self.order()], portfolio=pf, cfg={"swing": {"max_portfolio_heat_pct": 3.5}})
        self.assertEqual(r["book"]["heat"], 4000.0 + 2000.0)
        self.assertEqual(r["results"][0]["verdict"], "BLOCK")
        self.assertTrue(any(x.startswith("heat:") for x in r["results"][0]["reasons"]))

    def test_a_holding_without_a_stop_blocks_a_new_swing_entry(self):
        pf = {"cash": 150000, "positions": [{"ticker": "SBIN", "shares": 5, "lots": [{"shares": 5, "cost": 4500.0}]}]}
        r = self.run_check([self.order()], portfolio=pf)
        self.assertTrue(any(x.startswith("book:") and "SBIN" in x for x in r["results"][0]["reasons"]))

    def test_sector_limit(self):
        pf = {"cash": 150000, "positions": [
            {"ticker": "ONGC", "shares": 100, "stop": 200.0, "lots": [{"shares": 100, "cost": 24000.0}]}]}
        r = self.run_check([self.order()], portfolio=pf, cfg={"swing": {"max_sector_risk_pct": 1.5}},
                           sectors={"ONGC": "Oil Gas & Consumable Fuels", "RELIANCE": "Oil Gas & Consumable Fuels"})
        self.assertTrue(any(x.startswith("sector:") for x in r["results"][0]["reasons"]))

    def test_results_inside_the_hold_need_a_smaller_size(self):
        events = {"events": [{"symbol": "RELIANCE", "date": "2026-12-22", "type": "results"}]}
        r = self.run_check([self.order()], events=events)
        self.assertTrue(any(x.startswith("event:") and "max loss" in x for x in r["results"][0]["reasons"]))
        small = self.order({"events_in_hold": [{"symbol": "RELIANCE", "date": "2026-12-22", "type": "results"}]})
        r = self.run_check([small], events=events)
        self.assertEqual(r["results"][0]["verdict"], "PASS", r["results"][0]["reasons"])
        r = self.run_check([small], events=events, cfg={"swing": {"event_hold_risk_pct": 0}})
        self.assertEqual(r["results"][0]["verdict"], "BLOCK")

    def test_an_event_after_the_hold_is_ignored(self):
        events = {"events": [{"symbol": "RELIANCE", "date": "2027-01-20", "type": "results"}]}
        r = self.run_check([self.order()], events=events)
        self.assertEqual(r["results"][0]["verdict"], "PASS", r["results"][0]["reasons"])

    def test_gap_limit_in_rupees(self):
        o = self.order()
        o["plan"]["gap_risk_r"] = 5.0
        r = self.run_check([o])
        self.assertTrue(any(x.startswith("gap:") for x in r["results"][0]["reasons"]))

    def test_weekly_loss_counts_trades_closed_across_days(self):
        state = {"orders": [
            {"status": "placed", "side": "buy", "symbol": "TCS", "date": "2026-12-10", "product": "CNC"},
            {"status": "filled", "side": "buy", "symbol": "TCS", "qty": 10, "price": 3400, "date": "2026-12-10",
             "at": "2026-12-10T10:00:00+05:30"},
            {"status": "filled", "side": "sell", "symbol": "TCS", "qty": 10, "price": 3100, "date": "2026-12-14",
             "at": "2026-12-14T10:00:00+05:30"}]}
        trades = check.closed_trades(state)
        self.assertEqual((trades[0]["buy_day"], trades[0]["sell_day"]), ("2026-12-10", "2026-12-14"))
        r = self.run_check([self.order()], state=state, cfg={"max_weekly_loss_inr": 2500})
        self.assertTrue(any(x.startswith("week:") for x in r["results"][0]["reasons"]))
        r = self.run_check([self.order()], state=state, cfg={"max_drawdown_pct": 1.0})
        self.assertTrue(any(x.startswith("drawdown:") for x in r["results"][0]["reasons"]))

    def test_overdue_holdings_are_flagged(self):
        pf = {"cash": 150000, "positions": [{"ticker": "TCS", "shares": 1, "stop": 3000.0, "max_hold_until": "2026-12-11",
                                             "lots": [{"shares": 1, "cost": 3300.0}]}]}
        r = self.run_check([self.order()], portfolio=pf)
        self.assertTrue(any("max hold" in w for w in r["warnings"]))


if __name__ == "__main__":
    unittest.main()


ticket = load("india-broker", "ticket")


class BrokerSwing(Tmp):
    """A swing held across days: the fill keeps the plan, the journal scores it on the exit day, the GTT stop
    is checked at reconcile and only ever trails up."""

    def setUp(self):
        super().setUp()
        self.state = self.p("state", "broker.json")
        self.pf = self.write("portfolio.json", {"positions": [{
            "ticker": "RELIANCE", "exchange": "NSE", "product": "CNC", "shares": 20, "stop": 1217.6,
            "target": 1377.8, "horizon": "swing", "entry_date": "2026-12-01",
            "lots": [{"date": "2026-12-01", "shares": 20, "cost": 20 * 1250.0}]}]})
        self.cfg = self.write("config.json", {"paper": True})
        self.gtts = self.write("gtts.json", {"data": [{
            "id": 777, "status": "active", "type": "two-leg",
            "condition": {"exchange": "NSE", "tradingsymbol": "RELIANCE", "trigger_values": [1217.6, 1377.8],
                          "last_price": 1271.0},
            "orders": [{"quantity": 20, "transaction_type": "SELL", "product": "CNC"}]}]})

    def test_apply_fill_keeps_the_swing_plan(self):
        path = self.write("pf2.json", {"cash": 100000, "positions": []})
        plan = {"stop": 1217.6, "target": 1377.8, "horizon": "swing", "max_hold_until": "2026-12-30",
                "manage": {"trail": {"kind": "chandelier", "k": 3}}, "catalyst": "order win"}
        ticket.apply_fill(path, {}, "RELIANCE", "buy", 20, 1250.0, "2026-12-15", product="CNC", plan=plan)
        pos = self.read("pf2.json")["positions"][0]
        self.assertEqual((pos["horizon"], pos["max_hold_until"], pos["stop"], pos["catalyst"]),
                         ("swing", "2026-12-30", 1217.6, "order win"))
        self.assertEqual(pos["entry_date"], "2026-12-15")

    def test_journal_matches_a_buy_and_a_sell_days_apart(self):
        st = {"orders": [
            {"status": "placed", "kind": "entry", "side": "buy", "symbol": "RELIANCE", "date": "2026-12-01",
             "stop": 1217.6, "plan_entry": 1250.0, "setup": "pullback", "horizon": "swing", "product": "CNC",
             "catalyst": "order win"},
            {"status": "filled", "side": "buy", "symbol": "RELIANCE", "date": "2026-12-01", "qty": 20, "price": 1250.0},
            {"status": "filled", "side": "sell", "symbol": "RELIANCE", "date": "2026-12-08", "qty": 20,
             "price": 1300.0, "exit": "target"}]}
        daily = {"RELIANCE": [{"d": "2026-12-0%d" % i, "h": 1310.0, "l": 1230.0, "c": 1280.0} for i in range(1, 9)]}
        t = ticket.journal(st, days={"2026-12-08"}, daily=daily)
        self.assertEqual(len(t), 1)                       # the Monday buy is not dropped by the exit-day filter
        t = t[0]
        self.assertEqual((t["held_sessions"], t["horizon"], t["catalyst"], t["product"]), (5, "swing", "order win", "CNC"))
        self.assertAlmostEqual(t["mae_r"], round((1230 - 1250) / 32.4, 2))
        self.assertGreater(t["r"], 1.0)
        self.assertEqual(ticket.journal(st, days={"2026-12-01"}), [])   # bought that day, sold later: not that day's

    def test_trail_moves_the_stop_up_only(self):
        code, out, _ = run(ticket, ["trail", "--symbol", "RELIANCE", "--to", "breakeven", "--gtts", self.gtts,
                                    "--portfolio", self.pf, "--state", self.state, "--config", self.cfg, "--now", NOW])
        self.assertEqual(code, 0, out)
        self.assertIn("modify_gtt_order", out)
        call = json.loads(out[out.index("{"):out.index("}") + 1])
        self.assertEqual((call["trigger_id"], call["lower_trigger_value"], call["upper_trigger_value"]), (777, 1250.0, 1377.8))
        code, out, _ = run(ticket, ["trail", "--symbol", "RELIANCE", "--new-stop", "1200", "--portfolio", self.pf,
                                    "--state", self.state, "--config", self.cfg, "--now", NOW])
        self.assertEqual(code, 1)
        self.assertIn("only ever moves up", out)

    def test_trail_needs_a_yes_and_paper_updates_the_portfolio(self):
        base = ["trail", "--symbol", "RELIANCE", "--new-stop", "1250", "--price", "1271", "--portfolio", self.pf,
                "--state", self.state, "--config", self.cfg, "--now", NOW]
        self.assertEqual(run(ticket, base + ["--reply", "yes but wait"])[0], 1)
        self.assertEqual(self.read("portfolio.json")["positions"][0]["stop"], 1217.6)
        code, out, _ = run(ticket, base + ["--reply", "yes"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read("portfolio.json")["positions"][0]["stop"], 1250.0)

    def test_trail_refuses_a_stop_above_the_market(self):
        code, out, err = run(ticket, ["trail", "--symbol", "RELIANCE", "--new-stop", "1280", "--price", "1271",
                                      "--portfolio", self.pf, "--state", self.state, "--config", self.cfg, "--now", NOW])
        self.assertNotEqual(code, 0)
        self.assertIn("trigger at once", out + err)

    def test_trail_chandelier_from_daily_bars(self):
        code, out, _ = run(ticket, ["trail", "--symbol", "RELIANCE", "--to", "chandelier:3", "--daily", DAILY,
                                    "--portfolio", self.pf, "--state", self.state, "--config", self.cfg, "--now", NOW])
        self.assertIn(code, (0, 1), out)
        self.assertTrue("ATR" in out or "only ever moves up" in out, out)

    def test_trail_defaults_to_the_plans_rule(self):
        self.assertEqual(ticket.plan_trail_rule({"manage": {"trail": {"kind": "close_below_ma", "n": 20}}}), "ma20")
        self.assertEqual(ticket.plan_trail_rule({"manage": {"trail": {"kind": "chandelier", "k": 3.0}}}), "chandelier:3")
        self.assertEqual(ticket.plan_trail_rule({}), "breakeven")

    def test_gtt_checks(self):
        pf = self.read("portfolio.json")
        g = ticket.kite_gtts(self.read("gtts.json"))
        self.assertEqual(ticket.gtt_checks(g, pf, []), ([], []))
        self.assertTrue(any("no stop" in x for x in ticket.gtt_checks([], pf, [])[0]))
        low = [dict(g[0], triggers=[1200.0, 1377.8])]
        self.assertTrue(any("under the plan's stop" in x for x in ticket.gtt_checks(low, pf, [])[0]))
        trig = [dict(g[0], status="triggered")]
        sells = [{"transaction_type": "SELL", "product": "CNC", "tradingsymbol": "RELIANCE", "price": 1205.4,
                  "order_id": "9", "variety": "regular"}]
        probs, cancel = ticket.gtt_checks(trig, pf, sells, {"RELIANCE": 1150.0})
        self.assertTrue(any(x.startswith("GAP") for x in probs))
        self.assertEqual(cancel[0][0], "cancel_order")

    def test_reconcile_cli_takes_holdings_and_gtts(self):
        pos = self.write("pos.json", {"data": {"net": [], "day": []}})
        ords = self.write("ords.json", {"data": []})
        hold = self.write("hold.json", {"data": [{"tradingsymbol": "RELIANCE", "exchange": "NSE", "quantity": 20,
                                                  "t1_quantity": 0, "product": "CNC"}]})
        code, out, _ = run(ticket, ["reconcile", "--positions", pos, "--kite-orders", ords, "--holdings", hold,
                                    "--gtts", self.gtts, "--portfolio", self.pf, "--out", self.p("state", "rec.json"),
                                    "--now", NOW])
        self.assertEqual(code, 0, out)

    def test_swing_gtt_limit_covers_the_gap(self):
        s = {"horizon": "swing", "stop": 1217.6, "risk_per_share": 53.4, "gap_loss": {"gap_r": 1.5}}
        pct = size.gtt_limit_pct(s)
        self.assertAlmostEqual(pct, round(100 * 0.5 * 53.4 / 1217.6, 2))
        self.assertEqual(size.gtt_limit_pct({"horizon": "intraday", "stop": 100}), 1.0)
        self.assertEqual(size.gtt_limit_pct(dict(s, gtt_stop_limit_pct=3)), 3.0)
        leg = size.exit_plan("RELIANCE", "NSE", "CNC", 20, 1217.6, 1377.8, limit_pct=pct)
        self.assertLess(leg["gtt"]["lower_limit_price"], 1217.6 * 0.98)


alerts = load("india-alerts", "alerts")


class AlertsSwing(Tmp):
    """Swing alerts stay on to max_hold_until, have no flat-by, judge a close-basis stop after 15:30, check the
    open against the stop, and ring before events in the hold."""

    PLAN = {"symbol": "RELIANCE", "exchange": "NSE", "date": "2026-12-15", "horizon": "swing", "product": "CNC",
            "entry": 1271.0, "stop": 1217.6, "target": 1377.8, "stop_basis": "close", "max_hold_until": "2026-12-30",
            "manage": {"time_stop": {"sessions": 7, "by": "2026-12-24", "min_r": 1, "price": 1324.4},
                       "trail": {"kind": "close_below_ma", "n": 20, "level_now": 1240.0}},
            "events_in_hold": [{"symbol": "RELIANCE", "date": "2026-12-28", "type": "board_meeting"}]}

    def rules(self, **over):
        return alerts.rules_from_plan(dict(self.PLAN, **over))

    def ev(self, rules, now, quotes):
        utc = alerts.parse_now(now)
        return alerts.evaluate(rules, quotes, alerts.market_status(utc), {}, utc)[0]

    def test_rules_run_to_the_last_day_with_no_flat_by(self):
        rs = {r["id"]: r for r in self.rules()}
        self.assertFalse(any("flat" in i for i in rs))
        self.assertEqual(rs["reliance-swing-stop"]["type"], "close_below")
        self.assertEqual((rs["reliance-swing-stop"]["from"], rs["reliance-swing-stop"]["until"]),
                         ("2026-12-15", "2026-12-30"))
        self.assertEqual(rs["reliance-swing-time-stop"]["date"], "2026-12-24")
        self.assertEqual(rs["reliance-swing-max-hold"]["date"], "2026-12-30")
        self.assertEqual(rs["reliance-swing-trail"]["price"], 1240.0)
        ev = [r for r in rs.values() if "-event-" in r["id"]][0]
        self.assertEqual(ev["date"], "2026-12-24")          # one session before Mon 28th: Christmas skipped
        self.assertEqual(self.rules(stop_basis="intraday")[0]["type"], "stop")
        above = dict(self.PLAN["manage"], trail={"kind": "close_below_ma", "n": 20, "level_now": 1343.7})
        self.assertFalse(any(r["id"].endswith("-trail") for r in self.rules(manage=above)))   # not a stop yet

    def test_active_window(self):
        r = {"from": "2026-12-15", "until": "2026-12-30"}
        self.assertEqual([alerts.active(r, d) for d in ("2026-12-14", "2026-12-22", "2026-12-31")],
                         [False, True, False])

    def test_close_basis_stop_rings_only_after_the_close(self):
        rules = [r for r in self.rules() if r["id"] == "reliance-swing-stop"]
        q = {"RELIANCE": {"price": 1210.0, "source": "test"}}
        self.assertEqual(self.ev(rules, "2026-12-16 11:00", q), [])
        rings = self.ev(rules, "2026-12-16 15:35", q)
        self.assertEqual(len(rings), 1)
        self.assertIn("closed at", rings[0]["message"])

    def test_gap_open_check(self):
        rules = [r for r in self.rules() if r["type"] == "gap_open"]
        rings = self.ev(rules, "2026-12-16 09:16", {"RELIANCE": {"price": 1195.0, "open": 1190.0, "source": "t"}})
        self.assertTrue(rings and rings[0]["message"].startswith("GAP"))
        self.assertEqual(self.ev(rules, "2026-12-16 09:16", {"RELIANCE": {"price": 1270, "open": 1268, "source": "t"}}), [])
        self.assertEqual(self.ev(rules, "2026-12-16 11:00", {"RELIANCE": {"price": 1190, "open": 1190, "source": "t"}}), [])

    def test_add_from_plan_and_holdings_swing(self):
        plan = self.write("plan.json", self.PLAN)
        rules = self.p("alerts.json")
        code, out, _ = run(alerts, ["add", "--from-plan", "--plan", plan, "--rules", rules, "--state",
                                    self.p("state", "a.json"), "--cas", "yes", "--events", self.p("none.json"),
                                    "--config", self.p("none.json"), "--now", NOW, "--offline", self.dir])
        self.assertEqual(code, 0, out)
        self.assertIn("2026-12-30", out)
        pf = self.write("portfolio.json", {"positions": [
            {"ticker": "TCS", "product": "CNC", "shares": 5, "stop": 3100.0, "target": 3500.0,
             "max_hold_until": "2026-12-28", "lots": [{"shares": 5, "cost": 16000}]},
            {"ticker": "INFY", "product": "CNC", "shares": 5}]})
        evs = self.write("events.json", {"events": [{"symbol": "*", "date": "2026-12-22", "type": "rbi_mpc"}]})
        code, out, _ = run(alerts, ["add", "--holdings-swing", "--portfolio", pf, "--rules", rules, "--events", evs,
                                    "--now", NOW, "--offline", self.dir])
        self.assertEqual(code, 0, out)
        ids = [r["id"] for r in self.read("alerts.json")["rules"]]
        self.assertIn("tcs-swing-gap", ids)
        self.assertIn("tcs-event-rbi_mpc-2026-12-22", ids)
        self.assertIn("INFY is held with no stop", out)


entry = load("india-entry", "entry")


def synth_daily(n=80, start=datetime.date(2026, 8, 3), base=100.0, step=0.2, last=None):
    """n trading-day bars rising by step a day, then an optional last bar {"o", "h", "l", "c"}."""
    out, d, px = [], start, base
    while len(out) < n:
        if entry.trading_day(d)[0]:
            out.append({"d": d.isoformat(), "o": px, "h": px + 1, "l": px - 1, "c": px, "v": 1000, "t": 0})
            px += step
        d += datetime.timedelta(days=1)
    if last:
        while not entry.trading_day(d)[0]:
            d += datetime.timedelta(days=1)
        out.append(dict({"d": d.isoformat(), "v": 3000, "t": 0}, **last))
    return out


class EntrySwing(Tmp):
    def test_breakout_on_a_daily_close_then_buy_the_next_open(self):
        bars = synth_daily(80, last={"o": 116, "h": 118.5, "l": 115.5, "c": 118.4})
        d = bars[-1]["d"]
        res = entry.evaluate_daily(bars, entry.parse_now(d + " 16:00"), "breakout", 117.0, first_seen=d)
        self.assertEqual((res["status"], res["fill_at"], res["confirm_date"]), ("triggered", "next_open", d))
        res = entry.evaluate_daily(bars, entry.parse_now(d + " 12:00"), "breakout", 117.0, first_seen=d)
        self.assertEqual(res["status"], "waiting")                 # today's close is not final at noon

    def test_near_close_lets_the_day_confirm_from_1500(self):
        bars = synth_daily(80, last={"o": 116, "h": 118.5, "l": 115.5, "c": 118.4})
        d = bars[-1]["d"]
        res = entry.evaluate_daily(bars, entry.parse_now(d + " 15:05"), "breakout", 117.0, near_close=True)
        self.assertEqual((res["status"], res["fill_at"], res["quality"]), ("triggered", "close", "PROVISIONAL"))

    def test_gap_guard_skips_a_big_gap_over_the_level(self):
        bars = synth_daily(80, last={"o": 116, "h": 118.5, "l": 115.5, "c": 118.4})
        nxt = entry.add_trading_sessions(datetime.date.fromisoformat(bars[-1]["d"]), 1).isoformat()
        gap = bars + [{"d": nxt, "o": 125.0, "h": 126, "l": 124, "c": 125.5, "v": 2000, "t": 0}]
        res = entry.evaluate_daily(gap, entry.parse_now(nxt + " 09:20"), "breakout", 117.0, gap_guard=0.5,
                                   first_seen=bars[-1]["d"])
        self.assertEqual(res["status"], "gapped")
        small = bars + [{"d": nxt, "o": 118.6, "h": 119, "l": 118, "c": 118.8, "v": 2000, "t": 0}]
        res = entry.evaluate_daily(small, entry.parse_now(nxt + " 09:20"), "breakout", 117.0, gap_guard=0.5,
                                   first_seen=bars[-1]["d"])
        self.assertEqual(res["status"], "triggered")

    def test_valid_for_expires_and_is_remembered(self):
        bars = synth_daily(80)
        st = self.p("state", "entry-swing.json")
        argv = ["daily", "TEST", "--level", "200", "--daily", self.p("d.json"), "--state", st, "--offline",
                "--valid-for", "2"]
        chart = {"chart": {"result": [{"meta": {"symbol": "TEST.NS", "dataGranularity": "1d"},
                                       "timestamp": [], "indicators": {"quote": [{}]}}]}}
        q = chart["chart"]["result"][0]
        for b in bars:
            dt = datetime.datetime.fromisoformat(b["d"] + "T03:45:00")
            q["timestamp"].append(int((dt - datetime.datetime(1970, 1, 1)).total_seconds()))
        for k, f in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"), ("volume", "v")):
            q["indicators"]["quote"][0][k] = [b[f] for b in bars]
        self.write("d.json", chart)
        last = bars[-1]["d"]
        self.assertEqual(run(entry, argv + ["--now", last + " 16:00"])[0], 1)
        self.assertEqual(self.read("state/entry-swing.json")["setups"]["TEST|breakout|200.0"]["first_seen"], last)
        later = entry.add_trading_sessions(datetime.date.fromisoformat(last), 2).isoformat()
        code, out, _ = run(entry, argv + ["--now", later + " 16:00", "--write", self.p("entry.json")])
        self.assertIn("EXPIRED", out)
        self.assertEqual(self.read("entry.json")["status"], "expired")

    def test_pullback_to_a_rising_ma20(self):
        bars = synth_daily(80)
        ma20 = sum(b["c"] for b in bars[-20:]) / 20
        nxt = entry.add_trading_sessions(datetime.date.fromisoformat(bars[-1]["d"]), 1).isoformat()
        dip = bars + [{"d": nxt, "o": bars[-1]["c"], "h": bars[-1]["c"], "l": ma20 - 0.5, "c": ma20 + 0.5, "v": 900, "t": 0}]
        res = entry.evaluate_daily(dip, entry.parse_now(nxt + " 11:00"), "pullback", to="ma20")
        self.assertEqual((res["status"], res["fill_at"]), ("triggered", "limit"))
        self.assertAlmostEqual(res["price"], entry.floor_tick(ma20), places=2)
        self.assertLess(res["stop_level"], res["price"])
        falling = synth_daily(80, step=-0.2, base=150)
        self.assertEqual(entry.evaluate_daily(falling, entry.parse_now(falling[-1]["d"] + " 16:00"), "pullback",
                                              to="ma20")["status"], "no-trend")

    def test_real_fixture_and_entry_json_for_exit(self):
        code, out, _ = run(entry, ["daily", "RELIANCE", "--level", "1260", "--daily", DAILY, "--offline",
                                   "--state", self.p("state", "e.json"), "--now", NOW, "--write", self.p("entry.json")])
        self.assertIn("STALE", out)
        doc = self.read("entry.json")
        self.assertEqual((doc["horizon"], doc["interval"]), ("swing", "1d"))
        self.assertIn("valid_until", doc)


tm = load("india-timemachine", "timemachine")


class TimeMachineSwing(Tmp):
    def test_walk_rules(self):
        up, down = (1.0, 1.06, 0.99, 1.05), (1.0, 1.0, 0.9, 0.95)
        self.assertEqual(tm.walk(100, 95, 110, [up, up], 10)[:3], (110, "target", 2))
        self.assertEqual(tm.walk(100, 95, 110, [down], 10)[:2], (95, "stop"))
        gap = (0.92, 0.95, 0.91, 0.94)
        px, how, k, g = tm.walk(100, 95, 110, [gap], 10)
        self.assertEqual((round(px, 2), how, g), (92.0, "stop", True))          # filled at the open, past the stop
        self.assertEqual(tm.walk(100, 95, 110, [(1.0, 1.0, 0.94, 0.97)], 10, "close")[1], "time")   # close held
        self.assertEqual(tm.walk(100, 95, 110, [(1.0, 1.01, 0.99, 1.0)] * 3, 3)[1:3], ("time", 3))

    def test_swing_run_writes_evidence_budget_can_read(self):
        out = self.p("timemachine.json")
        code, text, _ = run(tm, ["swing", "--symbol", "RELIANCE", "--entry", "1271", "--stop", "1217.6", "--target",
                                 "1377.8", "--daily", DAILY, "--now", NOW, "--boots", "10", "--replays", "2000",
                                 "--peers", "TCS,INFY", "--write", out])
        self.assertEqual(code, 0, text)
        self.assertIn("NIFTY over its 200-day", text)
        doc = self.read("timemachine.json")
        mc = doc["mc"]
        self.assertAlmostEqual(mc["p_target"] + mc["p_stop"] + mc["p_neither"], 1.0, places=6)
        self.assertGreater(mc["p_gap_through_stop"], 0)
        self.assertLess(mc["avg_R_net"], mc["avg_R"])                # CNC charges and DP cost something
        self.assertEqual(set(doc["peers"]), {"TCS", "INFY"})
        r, why = size.evidence_r(doc, {"symbol": "RELIANCE", "entry": 1271, "stop": 1217.6, "target": 1377.8})
        self.assertEqual(r, mc["ci"]["avg_R_net"][0])

    def test_event_study_vs_nifty_and_sector(self):
        data = tm.load_daily_bundle(DAILY)
        res = tm.event_study(data["INFY.NS"], ["2026-01-15", "2026-10-15"], data["^NSEI"], data["^CNXIT"])
        self.assertEqual([r["day"] for r in res["events"]], ["2026-01-16", "2026-10-15"])   # 15 Jan: no session
        r = res["events"][1]
        days = [b["d"] for b in data["INFY.NS"]]
        i = days.index("2026-10-15")
        nc = {b["d"]: b["c"] for b in data["^NSEI"]}
        nifty5 = 100 * (nc[days[i + 4]] / nc[days[i - 1]] - 1)
        self.assertAlmostEqual(r["abn_nifty_5"], r["ret_5"] - nifty5, delta=0.02)
        self.assertIn("abn_sector_20", res["summary"])
        self.assertEqual(res["summary"]["ret_1"]["n"], 2)


scan = load("india-scanner", "scan")
NSE_DIR = os.path.join(FIX, "india-scanner", "nse")


def scan_series(closes, highs=None, lows=None, vols=None, start=datetime.date(2025, 9, 1)):
    t, d = [], start
    while len(t) < len(closes):
        if d.weekday() < 5:
            t.append(int((datetime.datetime.combine(d, datetime.time(3, 45)) - datetime.datetime(1970, 1, 1)).total_seconds()))
        d += datetime.timedelta(days=1)
    return {"t": t, "c": list(closes), "o": list(closes), "h": highs or [c * 1.01 for c in closes],
            "l": lows or [c * 0.99 for c in closes], "v": vols or [100000] * len(closes), "meta": {}}


class ScannerSwing(Tmp):
    def test_universe_writes_sectors_json(self):
        out = self.p("universe.txt")
        code, text, _ = run(scan, ["universe", "--offline", NSE_DIR, "--index", "nifty500", "--out", out,
                                   "--sectors", self.p("sectors.json")])
        self.assertEqual(code, 0, text)
        doc = self.read("sectors.json")["symbols"]
        self.assertEqual(doc["BAJAJ-AUTO"], {"industry": "Automobile and Auto Components", "index": "^CNXAUTO"})
        self.assertEqual(len(doc), 12)                        # the fixture is a 12-row extract

    def test_52_week_breakout_needs_volume(self):
        closes = [100 + 0.05 * i for i in range(259)] + [100 + 0.05 * 259 + 3]
        vols = [100000] * 259 + [300000]
        tags, nums = scan.find_swing_setups(scan.daily_bars_full(scan_series(closes, vols=vols), scan.parse_now("2026-12-15 16:00")))
        self.assertIn("breakout_52w", tags)
        self.assertAlmostEqual(nums["vol_x"], 3.0)
        tags, _ = scan.find_swing_setups(scan.daily_bars_full(scan_series(closes), scan.parse_now("2026-12-15 16:00")))
        self.assertNotIn("breakout_52w", tags)                 # same price, ordinary volume

    def test_oversold_bounce_only_above_the_200_day(self):
        down = [200 - 0.4 * i for i in range(240)] + [103.0, 101.0, 99.0, 97.0, 95.0, 93.0, 91.0, 89.0, 92.0]
        tags, _ = scan.find_swing_setups(scan.daily_bars_full(scan_series(down), scan.parse_now("2026-12-15 16:00")))
        self.assertNotIn("oversold_bounce_trend", tags)

    def test_scan_on_real_daily_bars(self):
        data, _ = scan.load_offline(DAILY)
        syms = sorted(k for k in data if not k.startswith("^"))
        sectors = {"ICICIBANK": {"industry": "Financial Services", "index": "^NSEBANK"}}
        events = self.write("events.json", {"events": [{"symbol": "ICICIBANK", "date": "2027-01-20", "type": "results"},
                                                       {"symbol": "SBIN", "date": "2026-12-10", "type": "asm"}]})
        overlay = scan.read_overlay({"events": events}, datetime.date(2026, 12, 15))
        self.assertEqual(overlay["SBIN"], ["RED FLAG ASM"])
        hits, counts, header = scan.scan_swing(data, syms, scan.parse_now("2026-12-15 16:00"), 50, 0, {},
                                               sectors=sectors, overlay=overlay, rank="rs")
        self.assertEqual(counts["scanned"], 10)
        self.assertEqual(header["nifty"]["regime"], "uptrend")
        self.assertEqual([x["sector"] for x in header["sectors"]][:2], ["Pharma", "IT"])
        icici = next(h for h in hits if h["symbol"] == "ICICIBANK")
        self.assertEqual(icici["sector_rank"], [x["index"] for x in header["sectors"]].index("^NSEBANK") + 1)
        self.assertIn("results 2027-01-20", icici["catalysts"])
        self.assertLess(icici["stop_level"], icici["level"] - icici["atr"] * 0.5)
        self.assertTrue(all(0 <= h["rs_pct"] <= 100 for h in hits))


news = load("india-news", "news")


class NewsSwing(Tmp):
    def setUp(self):
        super().setUp()
        self.metrics = self.write("metrics.json", {"companies": [{"ticker": "LT", "revenue_ttm_cr": 250000},
                                                                 {"ticker": "KEC", "revenue_ttm_cr": 21000}]})
        self.sectors = self.write("sectors.json", {"symbols": {
            "SUNPHARMA": {"industry": "Healthcare"}, "CIPLA": {"industry": "Healthcare"},
            "LUPIN": {"industry": "Healthcare"}, "INFY": {"industry": "Information Technology"}}})
        self.hol = self.write("holidays.json", {"CM": [{"tradingDate": "26-Jan-2027"}, {"tradingDate": "25-Dec-2026"}]})
        news.load_context(self.metrics, self.sectors, self.hol)

    def tearDown(self):
        news.load_context()
        super().tearDown()

    def item(self, ticker, subject, text=""):
        it = {"kind": "filing", "ticker": ticker, "subject": subject, "summary": text,
              "ann_tags": news.ann_tags(subject, text)}
        it["tags"] = it["ann_tags"]
        return it

    def test_order_win_graded_against_trailing_revenue(self):
        big = self.item("KEC", "Receipt of order", "KEC bags orders worth Rs 1,450 crore in T&D")
        self.assertIn("order win", big["tags"])
        g, why = news.grade(big)
        self.assertEqual(g, "HIGH")                                  # 1,450 / 21,000 = 6.9 %
        self.assertIn("6.9 %", why)
        g, _ = news.grade(self.item("LT", "Letter of Award", "L&T secures order of Rs 1,450 crore"))
        self.assertEqual(g, "LOW")                                   # the same order is 0.6 % of L&T
        g2, why2 = news.grade(self.item("XYZ", "Receipt of order", "order worth Rs 300 crore"))
        self.assertEqual(g2, "MEDIUM")
        self.assertIn("no trailing revenue", why2)

    def test_usfda_by_direction(self):
        bad = self.item("SUNPHARMA", "USFDA", "USFDA issued a warning letter for the Halol facility")
        good = self.item("SUNPHARMA", "USFDA", "Halol facility received an EIR with VAI status")
        self.assertEqual(news.grade(bad)[0], "HIGH")
        self.assertIn("NEGATIVE", news.grade(bad)[1])
        self.assertIn("POSITIVE", news.grade(good)[1])

    def test_read_across_peers_and_macro(self):
        bad = self.item("SUNPHARMA", "USFDA", "warning letter")
        bad["grade"] = "HIGH"
        ra = news.read_across(bad)
        self.assertTrue(ra and "CIPLA" in ra[0] and "LUPIN" in ra[0] and "SUNPHARMA" not in ra[0])
        head = {"kind": "headline", "ticker": "MARKET", "title": "Rupee falls to a record low against the dollar",
                "tags": ["macro"]}
        self.assertTrue(any("IT and pharma" in x for x in news.read_across(head)))

    def test_market_calendar_and_events_merge(self):
        rows = news.market_calendar(datetime.date(2026, 12, 15), 50, [{"date": "2027-01-28", "type": "fomc"}])
        got = {(r["date"], r["type"]) for r in rows}
        self.assertIn(("2026-12-29", "fo_expiry"), got)               # last Tuesday of December
        self.assertIn(("2027-01-25", "fo_expiry"), got)               # 26 Jan is Republic Day: a day earlier
        self.assertIn(("2027-01-12", "cpi"), got)
        self.assertIn(("2027-01-28", "fomc"), got)
        ev = self.write("events.json", {"events": [{"symbol": "INFY", "date": "2027-01-15", "type": "results"}]})
        self.assertEqual(news.merge_market_events(ev, rows), len(rows))
        self.assertEqual(news.merge_market_events(ev, rows), 0)
        doc = self.read("events.json")["events"]
        self.assertEqual(doc[0]["symbol"], "INFY")
        self.assertEqual(news.sessions_until(datetime.date(2026, 12, 24), datetime.date(2026, 12, 28)), 1)

    def test_catalysts_remembered_with_price_and_followed_up(self):
        it = self.item("KEC", "Receipt of order", "KEC bags orders worth Rs 1,450 crore")
        it.update({"id": "nse:1", "title": "KEC: order", "time": datetime.datetime(2026, 12, 10, 5, 0,
                                                                                 tzinfo=datetime.timezone.utc)})
        it["grade"], it["why"] = news.grade(it)
        st = {}
        now = datetime.datetime(2026, 12, 15, 10, 0, tzinfo=datetime.timezone.utc)
        news.remember_catalysts([it], [{"ticker": "KEC", "price": 800.0}], st, now)
        self.assertEqual(st["catalysts"][0]["tag"], "order win")
        lines = news.followup_lines(st, [{"ticker": "KEC", "price": 880.0}], datetime.date(2026, 12, 15))
        self.assertIn("+10.0 %", lines[0])
        self.assertIn("3 sessions ago", lines[0])


analyst = load("india-analyst", "results")
AN_DIR = os.path.join(FIX, "india-analyst")


class AnalystSwing(Tmp):
    def report(self, sym):
        return analyst.report(analyst.Fetcher(offline=AN_DIR), sym, 6, "consolidated", None, False, False,
                              datetime.date(2026, 12, 15))["result"]

    def test_trajectory_in_metrics(self):
        res = self.report("RELIANCE")
        t = analyst.trajectory(res)
        self.assertEqual(t["revenue_yoy_4q"], [9.9, 10.5, 12.9, 25.4])        # oldest first
        self.assertEqual(t["revenue_trend"], "accelerating")
        self.assertEqual(analyst.metrics_row("RELIANCE", "NSE", res)["trajectory"]["revenue_trend"], "accelerating")
        self.assertIn("accelerating", analyst.trajectory_line(t))

    def test_reaction_profile_from_daily_bars(self):
        res = self.report("RELIANCE")
        bars = analyst.load_daily(None, "RELIANCE", DAILY)
        prof = analyst.reaction_profile(res, bars, analyst.load_daily(None, "^NSEI", DAILY))
        q = prof[0]
        self.assertEqual((q["quarter"], q["timing"], q["reaction_day"]), ("Q1 FY27", "after the close", "2026-07-20"))
        b = {x["d"]: x for x in bars}
        pre = bars[[x["d"] for x in bars].index("2026-07-20") - 1]
        self.assertAlmostEqual(q["gap_pct"], round(100 * (b["2026-07-20"]["o"] / pre["c"] - 1), 2))
        self.assertIn("drift_5_vs_nifty", q)

    def test_season_groups_by_industry(self):
        rs = [{"symbol": s, "result": self.report(s)} for s in ("RELIANCE", "HDFCBANK")]
        lines = analyst.season_table(rs, {"RELIANCE": {"industry": "Oil Gas & Consumable Fuels"},
                                          "HDFCBANK": {"industry": "Financial Services"}})
        self.assertTrue(lines[1].startswith("Oil Gas"))                    # +25.4 % before +9.1 %
        self.assertTrue(lines[3].startswith("Financial Services"))


insiders = load("india-insiders", "insiders")
INS_DIR = os.path.join(FIX, "india-insiders")


class InsidersSwing(Tmp):
    def test_sweep_writes_signals_with_context(self):
        out = self.p("insider-signals.json")
        code, text, _ = run(insiders, ["sweep", "--symbols", "RELIANCE", "--offline", INS_DIR, "--today", "2025-09-20",
                                       "--cluster", "1", "--daily", DAILY, "--out", out,
                                       "--events", self.p("events.json")])
        self.assertEqual(code, 0, text)
        sig = self.read("insider-signals.json")["signals"][0]
        self.assertEqual((sig["symbol"], sig["kind"], sig["avg_price"]), ("RELIANCE", "cluster_sell", 1385.0))
        c = sig["context"]
        self.assertLessEqual(c["last_date"], "2025-09-20")
        self.assertGreater(c["adv20_inr"], 1e9)
        self.assertAlmostEqual(c["days_of_adv"], round(abs(sig["value_inr"]) / c["adv20_inr"], 2))

    def test_deal_price_against_the_day(self):
        bars = insiders.daily_bars(json.load(gzip.open(DAILY, "rt"))["RELIANCE.NS"])
        b = next(x for x in bars if x["d"] == "2026-10-15")
        c = insiders.price_context(bars, 5e8, b["c"] * 1.01, on="2026-10-15")
        self.assertAlmostEqual(c["deal_vs_close_pct"], 1.0, places=1)
        self.assertIn("deal_vs_typical_pct", c)

    def test_overhang_events(self):
        sigs = [{"symbol": "XYZ", "kind": "pledge_invoked", "date": "2026-12-10", "who": "Lender"}]
        rows = insiders.overhang_events(sigs, {"NEWIPO": "2026-11-20"}, "2026-12-15")
        kinds = [(r["symbol"], r["type"], r["date"]) for r in rows]
        self.assertIn(("XYZ", "pledge_invoked", "2026-12-10"), kinds)
        self.assertIn(("NEWIPO", "lockin_expiry", "2026-12-20"), kinds)        # anchor, 30 days
        self.assertIn(("NEWIPO", "lockin_expiry", "2027-02-18"), kinds)        # anchor, 90 days
        ev = self.p("events.json")
        self.assertEqual(insiders.merge_events(ev, rows), len(rows))
        self.assertEqual(insiders.merge_events(ev, rows), 0)
