import json
import os
import re
import unittest

from _load import ROOT

SKILLS = ["india-scanner", "india-news", "india-entry", "india-exit", "india-timemachine",
          "india-risk", "india-budget", "india-broker", "india-alerts", "india-analyst",
          "india-insiders"]
ABOUT = ("11 Claude skills for day trading Indian stocks on NSE and BSE: scan thousands of charts, "
         "track corporate announcements, time every entry and exit, and replay every outcome before "
         "you risk a rupee.")
# skills on the way to an order carry the safety block
ORDER_PATH = ["india-scanner", "india-entry", "india-exit", "india-timemachine", "india-budget",
              "india-insiders", "india-risk", "india-broker", "india-alerts"]
US_ONLY = ["trader/plan.json", "trader/orders.json", "place_stock_order", "New York time"]


def frontmatter(path):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    return (m.group(1) if m else ""), text


def every_text_file():
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for f in files:
            if f.endswith((".md", ".py", ".json", ".csv", ".txt", ".xml")) or f == "LICENSE":
                yield os.path.join(base, f)


class Repo(unittest.TestCase):
    def test_eleven_skill_folders_at_the_root(self):
        found = sorted(d for d in os.listdir(ROOT)
                       if os.path.isfile(os.path.join(ROOT, d, "SKILL.md")))
        self.assertEqual(found, sorted(SKILLS))

    def test_frontmatter_name_and_description(self):
        for s in SKILLS:
            fm, text = frontmatter(os.path.join(ROOT, s, "SKILL.md"))
            self.assertIn("name: %s\n" % s, fm + "\n", s)
            self.assertRegex(fm, r"description: ", s)
            self.assertGreater(len(fm), 200, "%s description is too thin" % s)
            self.assertGreater(len(text.splitlines()), 60, s)

    def test_order_path_skills_carry_the_safety_rule(self):
        for s in ORDER_PATH:
            _, text = frontmatter(os.path.join(ROOT, s, "SKILL.md"))
            low = " ".join(text.lower().split())
            self.assertIn("not financial advice", low, s)
            self.assertIn("yes", low, s)

    def test_plugin_manifest_points_at_the_root_skills(self):
        with open(os.path.join(ROOT, ".claude-plugin", "plugin.json")) as fh:
            plugin = json.load(fh)
        self.assertEqual(plugin["name"], "india-day-trader-skill")
        self.assertEqual(plugin["skills"], "./")
        self.assertEqual(plugin["description"], ABOUT)
        with open(os.path.join(ROOT, ".claude-plugin", "marketplace.json")) as fh:
            market = json.load(fh)
        self.assertEqual(market["name"], "india-day-trader-skill")
        self.assertEqual(market["plugins"][0]["name"], "india-day-trader-skill")

    def test_readme_lists_every_skill(self):
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
            readme = " ".join(fh.read().split())
        for line in (ABOUT, "## Fine print", "not financial advice"):
            self.assertIn(line.lower(), readme.lower())
        for s in SKILLS:
            self.assertIn("/" + s, readme, s)

    def test_no_em_dashes(self):
        for path in every_text_file():
            rel = os.path.relpath(path, ROOT)
            if rel.startswith(os.path.join("tests", "fixtures")):  # fixtures are real data
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                self.assertNotIn("\u2014", fh.read(), rel)

    def test_no_us_pack_paths_left_in_the_skills(self):
        for s in SKILLS:
            folder = os.path.join(ROOT, s)
            for f in os.listdir(folder):
                with open(os.path.join(folder, f), encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                for old in US_ONLY:
                    self.assertNotIn(old, text, "%s/%s: %s" % (s, f, old))

    def test_every_tool_runs_on_python_3_8(self):
        for s in SKILLS:
            folder = os.path.join(ROOT, s)
            for f in os.listdir(folder):
                if not f.endswith(".py"):
                    continue
                with open(os.path.join(folder, f), encoding="utf-8") as fh:
                    src = fh.read()
                for bad in ("import zoneinfo", "from zoneinfo", ".removeprefix(", ".removesuffix(",
                            "list[", "dict[", "tuple["):
                    if bad.endswith("["):
                        self.assertNotRegex(src, r"(?<![\w.])%s" % re.escape(bad), "%s/%s" % (s, f))
                    else:
                        self.assertNotIn(bad, src, "%s/%s" % (s, f))
                self.assertNotRegex(src, r"(?m)^\s+match \w+.*:$", "%s/%s" % (s, f))

    def test_day_trading_limits_ship_in_the_example_config(self):
        with open(os.path.join(ROOT, "india-budget", "config.example.json")) as fh:
            cfg = json.load(fh)
        for k in ("max_loss_per_trade_inr", "max_daily_loss_inr", "max_trades_per_day",
                  "min_reward_risk", "require_stop", "no_entries_after", "flat_by"):
            self.assertIn(k, cfg, k)
        self.assertIs(cfg["require_stop"], True)
        self.assertIs(cfg.get("allow_short", False), False)
        self.assertIs(cfg.get("allow_margin", False), False)
        # "auto" = 15:00 for CAS (F&O) stocks, 15:10 for the rest; a fixed time must beat
        # Zerodha's earliest MIS auto square-off (15:12 for CAS stocks)
        self.assertTrue(cfg["flat_by"] == "auto" or cfg["flat_by"] < "15:12", cfg["flat_by"])

    def test_paper_trading_is_the_default(self):
        with open(os.path.join(ROOT, "india-budget", "config.example.json")) as fh:
            cfg = json.load(fh)
        self.assertIs(cfg["paper"], True)
        self.assertIs(cfg.get("allow_options", False), False)


if __name__ == "__main__":
    unittest.main()


class DriftGuard(unittest.TestCase):
    """Each skill installs on its own, so the calendar, the session rules, the tick table and the charges are
    copied into each script. These tests fail the moment one copy is edited and the others are not."""

    @classmethod
    def setUpClass(cls):
        from _load import load
        cls.mods = {name: load(folder, name) for folder, name in (
            ("india-alerts", "alerts"), ("india-broker", "ticket"), ("india-budget", "size"),
            ("india-entry", "entry"), ("india-exit", "exit"), ("india-risk", "check"),
            ("india-scanner", "scan"), ("india-timemachine", "timemachine"), ("india-insiders", "insiders"))}

    def test_the_2026_holiday_lists_agree(self):
        m = self.mods
        tables = {"alerts": m["alerts"].NSE_HOLIDAYS_2026, "entry": m["entry"].NSE_HOLIDAYS,
                  "exit": m["exit"].NSE_HOLIDAYS, "risk": m["risk" if "risk" in m else "check"].NSE_HOLIDAYS,
                  "scan": m["scan"].NSE_HOLIDAYS, "timemachine": m["timemachine"].NSE_HOLIDAYS_2026,
                  "insiders": m["insiders"].HOLIDAYS_2026}
        days = {k: sorted(d for d in v if str(d).startswith("2026")) for k, v in tables.items()}
        want = days["alerts"]
        self.assertGreaterEqual(len(want), 15)
        for k, v in days.items():
            self.assertEqual(v, want, "%s's 2026 NSE holiday list differs from india-alerts'" % k)

    def test_the_session_rules_agree(self):
        import datetime
        keys = ("close", "square_off", "flat_by_default")
        cases = [(c, datetime.date(*d)) for c in (True, False, None) for d in ((2026, 7, 31), (2026, 10, 19))]
        ref = self.mods["alerts"].session_rules
        for name in ("ticket", "size", "entry", "exit", "check", "scan", "timemachine"):
            fn = self.mods[name].session_rules
            for cas, day in cases:
                a, b = ref(cas, day), fn(cas, day)
                for k in keys:
                    if k in a and k in b:
                        self.assertEqual(str(a[k]), str(b[k]), "%s session_rules(%s, %s)[%s]" % (name, cas, day, k))

    def test_the_tick_tables_agree(self):
        prices = [0.5, 120, 249.99, 250, 999.95, 1000, 4999, 5000, 9999.5, 10000, 19999, 20000, 85000]
        ref = [float(self.mods["exit"].tick_size(p)) for p in prices]
        for name in ("alerts", "ticket", "size", "entry", "check", "scan", "timemachine"):
            got = [float(self.mods[name].tick_size(p)) for p in prices]
            self.assertEqual(got, ref, "%s's tick table differs from india-exit's" % name)

    def test_the_charges_agree(self):
        cases = [(36834.0, 36459.0, "MIS", "NSE"), (36834.0, 37209.0, "MIS", "BSE"), (500000.0, 510000.0, "CNC", "NSE"),
                 (1000.0, 990.0, "MIS", "NSE")]
        for case in cases:
            want = self.mods["size"].charges(*case)["total"]
            self.assertAlmostEqual(self.mods["check"].charges(*case)["total"], want, places=2, msg=str(case))
            self.assertAlmostEqual(self.mods["timemachine"].charges(*case)["total"], want, places=2, msg=str(case))
            self.assertAlmostEqual(self.mods["ticket"]._charges(*case), want, places=2, msg=str(case))


class DescriptionLimit(unittest.TestCase):
    def test_every_description_fits_the_1024_character_limit(self):
        for s in SKILLS:
            fm, _ = frontmatter(os.path.join(ROOT, s, "SKILL.md"))
            m = re.search(r"^description:\s*(?:>-?\s*\n)?(.*?)(?=^[A-Za-z][\w-]*:|\Z)", fm, re.S | re.M)
            desc = " ".join(m.group(1).split())
            self.assertLessEqual(len(desc), 1024, "%s description is %d characters" % (s, len(desc)))
