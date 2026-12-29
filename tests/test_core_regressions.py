import datetime
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

import ctgov_watcher
import desk_bridge
import desk_state_agent
import gemini_client
import import_worker
import intraday_sentinel
import macro_sentinel
import monitor
import stockanalysis_transcripts
import trade_advisor
import webcast_pipeline


class _FakeHTTPResp:
    def __init__(self, payload, status=200):
        self._data = json.dumps(payload).encode("utf-8") if isinstance(payload, (dict, list)) else str(payload).encode("utf-8")
        self.status = status

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestGeminiClient(unittest.TestCase):
    def setUp(self):
        gemini_client.reset_pool_state()

    def test_404_permanent_blacklist_not_revived_by_429_reset(self):
        calls = []

        def fake_urlopen(req, timeout=30):
            url = req.full_url
            model = url.split("/models/")[1].split(":")[0]
            calls.append(model)
            if model == "dead-model":
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"not found"))
            if model == "busy-model":
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
            return _FakeHTTPResp({"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep"):
            # 1st call: dead-model -> 404, busy-model -> 429 on both keys (cooled), good-model -> ok
            txt, lbl = gemini_client.call_gemini("k1,k2", "hi", models=["dead-model", "busy-model", "good-model"])
            self.assertEqual(txt, "ok")
            self.assertEqual(lbl, "good-model")

            # Force busy-model into cooldown as well, then reset cooldowns via all-cooled fallback
            gemini_client.mark_model_cooldown("good-model", 180)
            calls.clear()
            txt2, _ = gemini_client.call_gemini("k1,k2", "hi", models=["dead-model", "busy-model", "good-model"])
            self.assertEqual(txt2, "ok")
            # dead-model MUST NOT be called again after cooldown reset!
            self.assertNotIn("dead-model", calls)

    def test_400_switches_model_immediately_and_lite_skips_thinking(self):
        seen_payloads = []

        def fake_urlopen(req, timeout=30):
            url = req.full_url
            model = url.split("/models/")[1].split(":")[0]
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append((model, body))
            if model == "gemini-3.5-flash-lite":
                raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b"invalid arg"))
            return _FakeHTTPResp({"candidates": [{"content": {"parts": [{"text": "done"}]}, "finishReason": "STOP"}]})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            txt, lbl = gemini_client.call_gemini(
                "k1,k2,k3",
                "hi",
                deep_thinking=True,
                models=["gemini-3.5-flash-lite", "gemini-3-flash-preview"],
            )
            self.assertEqual(txt, "done")
            self.assertEqual(lbl, "gemini-3-flash-preview")
            # 400 should only hit k1 once, not burn k2 and k3; lite should NOT carry thinkingConfig
            lite_calls = [b for m, b in seen_payloads if m == "gemini-3.5-flash-lite"]
            self.assertEqual(len(lite_calls), 1)
            self.assertNotIn("thinkingConfig", lite_calls[0]["generationConfig"])
            flash_calls = [b for m, b in seen_payloads if m == "gemini-3-flash-preview"]
            self.assertEqual(len(flash_calls), 1)
            self.assertIn("thinkingConfig", flash_calls[0]["generationConfig"])

    def test_eastern_now_dst_boundaries_aware_tz(self):
        # Just before spring-forward (2026-03-08 06:59 UTC = 01:59 EST, -05:00)
        pre_dst = datetime.datetime(2026, 3, 8, 6, 59, tzinfo=datetime.timezone.utc)
        et_pre = gemini_client.eastern_now(pre_dst)
        self.assertEqual(et_pre.utcoffset(), datetime.timedelta(hours=-5))
        self.assertEqual(et_pre.hour, 1)

        # Just after spring-forward (2026-03-08 07:01 UTC = 03:01 EDT, -04:00)
        post_dst = datetime.datetime(2026, 3, 8, 7, 1, tzinfo=datetime.timezone.utc)
        et_post = gemini_client.eastern_now(post_dst)
        self.assertEqual(et_post.utcoffset(), datetime.timedelta(hours=-4))
        self.assertEqual(et_post.hour, 3)

        # Fallback path without ZoneInfo must still produce correct tzinfo (not UTC)
        with patch.object(gemini_client, "ZoneInfo", None):
            fb_pre = gemini_client.eastern_now(pre_dst)
            fb_post = gemini_client.eastern_now(post_dst)
            self.assertEqual(fb_pre.utcoffset(), datetime.timedelta(hours=-5))
            self.assertEqual(fb_post.utcoffset(), datetime.timedelta(hours=-4))

    def test_concurrent_thread_safety(self):
        errors = []

        def fake_urlopen(req, timeout=30):
            return _FakeHTTPResp({"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]})

        def worker():
            try:
                for _ in range(10):
                    t, _ = gemini_client.call_gemini("k1,k2,k3", "ping", models=["gemini-3-flash-preview"])
                    assert t == "ok"
            except Exception as e:
                errors.append(e)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            threads = [threading.Thread(target=worker) for _ in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        self.assertEqual(errors, [])


class TestIntradayAndMonitorFixes(unittest.TestCase):
    def test_intraday_sentinel_zero_atr_no_crash(self):
        pushed = []
        logged = []
        mock_quote = {"price": 12.0, "prevClose": 10.0, "atr14": 0.0, "vol": 500000, "avgVol": 100000.0}
        with patch.object(intraday_sentinel, "is_regular_market_hours", return_value=(True, "2026-12-11")), \
             patch.object(intraday_sentinel, "fetch_intraday_quote_and_atr14", return_value=mock_quote):
            res = intraday_sentinel.run_intraday_sentinel(
                portfolio=[{"ticker": "TEST"}],
                config={"PUSHPLUS_TOKEN": "tok"},
                access_token="gtok",
                processed_ids=set(),
                send_pushplus_fn=lambda tok, t, h: pushed.append((t, h)),
                append_log_fn=lambda tok, row: logged.append(row),
                recent_official_syms=set(),
                opt_interval_sec=999999,
            )
        self.assertEqual(len(res["triggered"]), 1)
        self.assertIn("N/A", pushed[0][1])

    def test_chinese_title_normalization_and_official_sym_extraction(self):
        self.assertEqual(
            monitor._us_eastern_now(datetime.datetime(2026, 7, 1, 12, 0, tzinfo=datetime.timezone.utc))[0].hour,
            8,
        )
        # Verify Chinese characters are preserved in title normalization inside load_sheet_state
        fake_sheet = {
            "valueRanges": [
                {"values": [["ABSI", "Absci Corp", "NASDAQ", "ABSI, Absci", "", "", "YES", ""]]},
                {"values": [["PUSHPLUS_TOKEN", "tok"]]},
                {"values": [["2026-12-11 09:00:00", "ABSI", "SEC 8-K", "公告", "8", "正文", "", "纯中文测试标题 (https://sec.gov/1)", "ID_1"]]},
            ]
        }
        with patch.object(monitor, "http_json", return_value=fake_sheet):
            cfg, port, pids, ptitles = monitor.load_sheet_state("tok")
        self.assertIn("ID_1", pids)
        self.assertIn("纯中文测试标题", ptitles)
        self.assertEqual(len(port), 1)
        # Verify official ticker extraction matches ev["stock"]["ticker"]
        ev = {"stock": {"ticker": "ABSI"}, "is_official": True}
        tk = str((ev.get("stock") or {}).get("ticker") or ev.get("ticker") or "").upper()
        self.assertEqual(tk, "ABSI")

    def test_relay_handled_not_written_when_dispatch_fails(self):
        with tempfile.TemporaryDirectory() as tmpd:
            marker = os.path.join(tmpd, "relay_handled")
            with patch.object(monitor, "_mark_relay_handled") as mock_mark, \
                 patch.object(monitor, "http_json", side_effect=RuntimeError("network down")):
                monitor.trigger_next_github_relay({"GITHUB_PAT": "ghp_test"})
                mock_mark.assert_not_called()
            self.assertFalse(os.path.exists(marker))


class TestDeskBridgeAndImportWorker(unittest.TestCase):
    def test_patch_doc_update_mask_and_optimistic_lock(self):
        captured = {}

        def fake_fs_request(url, method="GET", body=None, timeout=8):
            captured["url"] = url
            captured["method"] = method
            captured["body"] = json.loads(body.decode("utf-8"))
            return 200, "{}"

        with patch.object(desk_bridge, "_fs_request", side_effect=fake_fs_request):
            status = desk_bridge.patch_doc(
                "tickers",
                "ABSI",
                {"alerts": [{"title": "A"}], "thesis": "should_not_send"},
                update_mask=["alerts"],
                expected_update_time="2026-12-11T00:00:00Z",
            )
        self.assertEqual(status, 200)
        self.assertIn("updateMask.fieldPaths=alerts", captured["url"])
        self.assertIn("currentDocument.updateTime=2026-12-11T00%3A00%3A00Z", captured["url"])
        self.assertEqual(list(captured["body"]["fields"].keys()), ["alerts"])

    def test_import_worker_optimistic_lock_skips_409_and_parses_loose_json(self):
        parsed = import_worker._parse_json_loose("```JSON\n{\"summary\":\"ok\",\"proposals\":[]}\n```")
        self.assertEqual(parsed["summary"], "ok")

        queued = {"imp_1": {"status": "queued_import", "prompt": "extract", "createdAt": "2026-12-11T00:00:00Z"}}
        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "query_proposals_by_status", return_value=queued), \
             patch.object(desk_bridge, "get_doc_with_meta", return_value=(queued["imp_1"], "2026-12-11T00:00:01Z")), \
             patch.object(desk_bridge, "patch_doc", side_effect=urllib.error.HTTPError("u", 409, "Conflict", {}, None)):
            done = import_worker.process_queued_imports({"GEMINI_API_KEY": "k1"})
        self.assertEqual(done, 0)


class TestWebcastSecurityAndFilters(unittest.TestCase):
    def test_validate_external_http_url_blocks_ssrf_and_flags(self):
        self.assertEqual(
            webcast_pipeline._validate_external_http_url("https://wsw.com/webcast/test"),
            "https://wsw.com/webcast/test",
        )
        for bad in (
            "file:///etc/passwd",
            "concat:a|b",
            "-i",
            "http://127.0.0.1:8080/a",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal",
            "http://localhost/admin",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                webcast_pipeline._validate_external_http_url(bad)

    def test_generic_ir_listing_url_detection(self):
        self.assertTrue(webcast_pipeline._is_generic_ir_listing_url("https://ir.example.com/events/upcoming"))
        self.assertTrue(webcast_pipeline._is_generic_ir_listing_url("https://example.q4inc.com/events/default.aspx"))
        self.assertTrue(webcast_pipeline._is_generic_ir_listing_url("https://ir.example.com/investor-relations"))
        self.assertFalse(webcast_pipeline._is_generic_ir_listing_url("https://wsw.com/webcast/jeff256/absi/123456"))
        self.assertFalse(webcast_pipeline._is_generic_ir_listing_url("https://cdn.example.com/stream.m3u8"))

    def test_drive_dedup_and_60d_window_and_stockanalysis_priority_with_wurl(self):
        # 1. Drive coverage check: skips matching transcript/conference note, never blocks on ordinary Deck/10-Q
        drive_files = {
            "2026-12-01-ARWR_Investor_Deck.pdf",
            "2026-12-01-ARWR_Citi_Healthcare_Transcript[译].pdf",
            "ARWR_Q3_2026_Earnings_Call_Transcript.pdf",
        }
        self.assertTrue(
            stockanalysis_transcripts.is_transcript_covered_by_drive(
                "2026-12-01", "Citi Annual Global Healthcare Conference", "citi-annual-global-healthcare-conference", drive_files, ticker="ARWR"
            )
        )
        self.assertTrue(
            stockanalysis_transcripts.is_transcript_covered_by_drive(
                "2026-11-24", "Q3 2026 Earnings Call", "q3-2026-earnings-call", drive_files, ticker="ARWR"
            )
        )
        self.assertFalse(
            stockanalysis_transcripts.is_transcript_covered_by_drive(
                "2026-12-01", "Jefferies London Healthcare Conference", "jefferies-london", {"2026-12-01-ARWR_Investor_Deck.pdf"}, ticker="ARWR"
            )
        )

        # 2. 60-day window filters out transcripts older than 60 days
        old_date = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=75)).strftime("%Y-%m-%d")
        recent_date = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=10)).strftime("%Y-%m-%d")
        listing = [
            {"eventDate": old_date, "eventTitle": "Old Citi Conference", "detailSlug": "old-citi"},
            {"eventDate": recent_date, "eventTitle": "Recent Citi Conference", "detailSlug": "recent-citi"},
        ]
        with patch.object(stockanalysis_transcripts, "fetch_transcript_list", return_value=listing):
            self.assertIsNone(stockanalysis_transcripts.find_matching_transcript("ARWR", old_date, "Old Citi Conference"))
            hit = stockanalysis_transcripts.find_matching_transcript("ARWR", recent_date, "Recent Citi Conference")
            self.assertIsNotNone(hit)
            self.assertEqual(hit["detailSlug"], "recent-citi")

        # 3. Even when scheduled_webcast already has a webcastUrl (wurl), StockAnalysis is checked first
        past_utc = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        props = {
            "wc_1": {
                "sym": "ARWR",
                "status": "scheduled_webcast",
                "scheduledAfterUtc": past_utc,
                "eventDate": recent_date,
                "confTitle": "Recent Citi Conference",
                "webcastUrl": "https://wsw.com/webcast/citi/arwr/999",
            }
        }
        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc", return_value={"updatedAt": datetime.datetime.now(datetime.timezone.utc).isoformat()}), \
             patch.object(stockanalysis_transcripts, "collect_drive_filenames_by_ticker", return_value={"ARWR": set()}), \
             patch.object(stockanalysis_transcripts, "find_matching_transcript", return_value=listing[1]) as mock_find, \
             patch.object(stockanalysis_transcripts, "process_single_transcript", return_value={"ok": True}) as mock_proc:
            promoted = webcast_pipeline.promote_and_sweep_ir_webcasts(
                [{"ticker": "ARWR", "company": "Arrowhead"}],
                props,
                access_token="tok",
                config={"GEMINI_API_KEY": "k1"},
            )
        self.assertEqual(promoted, 1)
        mock_find.assert_called_once()
        mock_proc.assert_called_once()


class TestMacroAndCtgovPhase3(unittest.TestCase):
    def test_macro_calendar_preview_and_pulse_line(self):
        snap = {
            "XBI": {"symbol": "XBI", "price": 156.48, "prevClose": 164.62, "chgPct": -4.94},
            "^TNX": {"symbol": "^TNX", "price": 4.929, "prevClose": 5.022, "chgPct": -1.85, "chgBps": -9.3},
            "^VIX": {"symbol": "^VIX", "price": 26.23, "prevClose": 23.26, "chgPct": 12.77},
            "SPY": {"symbol": "SPY", "price": 703.5, "prevClose": 739.18, "chgPct": -4.83},
        }
        pulse = macro_sentinel.format_market_pulse_line(snap)
        self.assertIn("XBI $156.48 (-4.9%)", pulse)
        self.assertIn("10Y 4.93% (-9.3bp)", pulse)

        now_utc = datetime.datetime(2026, 12, 11, 12, 0, tzinfo=datetime.timezone.utc)
        cal = [
            {
                "title": "FOMC Statement",
                "dt_utc": now_utc + datetime.timedelta(hours=10),
                "et_date": "2026-12-11",
                "bj_str": "12-12 03:00",
                "forecast": "4.25%",
                "previous": "4.00%",
            },
            {
                "title": "Core CPI m/m",
                "dt_utc": now_utc + datetime.timedelta(hours=10),
                "et_date": "2026-12-11",
                "bj_str": "12-12 03:00",
                "forecast": "0.2%",
                "previous": "0.3%",
            },
        ]
        pushed = []
        pids = set()
        sent = macro_sentinel.check_macro_calendar_preview(
            cal, snap, "gtok", "ptok", pids,
            send_pushplus_fn=lambda tok, t, h: pushed.append((t, h)),
            now_utc=now_utc,
        )
        self.assertEqual(sent, 1)
        self.assertIn("MACRO_PREV_2026-12-11", pids)
        self.assertIn("FOMC Statement", pushed[0][1])

        bea_xml = b"""<rss><channel>
            <item><title>GDP Third Estimate</title><link>https://apps.bea.gov/1</link></item>
            <item><title>Personal Income and Outlays (PCE)</title><link>https://apps.bea.gov/2</link></item>
            <item><title>U.S. International Trade in Goods</title><link>https://apps.bea.gov/3</link></item>
        </channel></rss>"""
        bea_items = macro_sentinel._parse_rss_or_atom_items(bea_xml, "BEA")
        self.assertEqual([x["title"] for x in bea_items], ["GDP Third Estimate", "Personal Income and Outlays (PCE)"])

    def test_intraday_sentinel_beta_suppression_vs_alpha(self):
        # XBI down -4.5%, stock down -8.2% (alpha -3.7% -> suppressed beta noise)
        # while stock2 down -11.0% (alpha -6.5% -> triggers with XBI/10Y attribution)
        snap = {
            "XBI": {"symbol": "XBI", "price": 95.5, "prevClose": 100.0, "chgPct": -4.5},
            "^TNX": {"symbol": "^TNX", "price": 4.50, "prevClose": 4.40, "chgPct": 2.27, "chgBps": 10.0},
        }
        q_beta = {"price": 9.18, "prevClose": 10.0, "atr14": 0.4, "vol": 300000, "avgVol": 100000.0}
        q_alpha = {"price": 8.90, "prevClose": 10.0, "atr14": 0.4, "vol": 400000, "avgVol": 100000.0}

        def fake_quote(sym):
            return q_beta if sym == "BETA" else q_alpha

        pushed = []
        with patch.object(intraday_sentinel, "is_regular_market_hours", return_value=(True, "2026-12-11")), \
             patch.object(intraday_sentinel, "fetch_intraday_quote_and_atr14", side_effect=fake_quote), \
             patch.object(macro_sentinel, "fetch_macro_market_snapshot", return_value=snap):
            res = intraday_sentinel.run_intraday_sentinel(
                portfolio=[{"ticker": "BETA"}, {"ticker": "ALPH"}],
                config={"PUSHPLUS_TOKEN": "tok"},
                access_token="",
                processed_ids=set(),
                send_pushplus_fn=lambda tok, t, h: pushed.append((t, h)),
                opt_interval_sec=999999,
            )
        self.assertEqual(len(res["triggered"]), 1)
        self.assertIn("ALPH", res["triggered"][0]["title"])
        self.assertIn("相对 XBI 超额", pushed[0][1])

    def test_ctgov_diff_engine_precision_and_noise_filter(self):
        base = {
            "nctId": "NCT01234567",
            "status": "RECRUITING",
            "pcd": "2026-06-15",
            "cd": "2026-12-15",
            "enrollment": 100,
            "primaryOutcomes": [{"measure": "Change in Hair Count at Week 13", "timeFrame": "Week 13"}],
            "arms": ["Cohort 1: 100mg", "Placebo"],
        }
        # Minor <30d shift and whitespace variation should NOT trigger
        minor = dict(base, pcd="2026-06-25", primaryOutcomes=[{"measure": "Change in  Hair Count at Week 13 ", "timeFrame": "Week 13"}])
        self.assertEqual(ctgov_watcher.diff_trial_snapshots(base, minor), [])

        # Enrollment completion + >=30d delay + >=15% enrollment change + new arm MUST trigger
        major = dict(
            base,
            status="ACTIVE_NOT_RECRUITING",
            pcd="2026-08-20",
            enrollment=125,
            arms=["Cohort 1: 100mg", "Cohort 2: 300mg", "Placebo"],
        )
        chgs = ctgov_watcher.diff_trial_snapshots(base, major)
        fields = [c[0] for c in chgs]
        self.assertEqual(fields, ["status", "pcd", "enrollment", "arms"])


class TestTradeAdvisorRules(unittest.TestCase):
    def test_parse_ibkr_position_and_filter_watchlist(self):
        arwr = trade_advisor.parse_ibkr_position({
            "ticker": "arwr",
            "company_clean": "Arrowhead",
            "avg_cost": "70.52",
            "pos_note": "IBKR实盘 80股 (8.4%)",
        })
        self.assertTrue(arwr["is_holding"])
        self.assertEqual(arwr["ticker"], "ARWR")
        self.assertAlmostEqual(arwr["avg_cost"], 70.52)
        self.assertAlmostEqual(arwr["shares"], 80.0)
        self.assertAlmostEqual(arwr["weight_pct"], 8.4)

        absi = trade_advisor.parse_ibkr_position({
            "ticker": "ABSI",
            "avg_cost": "$9.4",
            "pos_note": "IBKR实盘 1,200股 (27.1%)",
        })
        self.assertTrue(absi["is_holding"])
        self.assertAlmostEqual(absi["shares"], 1200.0)
        self.assertAlmostEqual(absi["weight_pct"], 27.1)

        mane = trade_advisor.parse_ibkr_position({
            "ticker": "MANE",
            "avg_cost": "未设置",
            "pos_note": "核心关注",
        })
        self.assertFalse(mane["is_holding"])

        pbls = trade_advisor.parse_ibkr_position({
            "ticker": "PBLS",
            "avg_cost": "未设置",
            "pos_note": "核心跟踪 (云盘自动同步)",
        })
        self.assertFalse(pbls["is_holding"])

    def test_downtrend_blocks_averaging_down_and_never_triggers_buy(self):
        pos = trade_advisor.parse_ibkr_position({
            "ticker": "ARWR",
            "company_clean": "Arrowhead",
            "avg_cost": "70.52",
            "pos_note": "IBKR实盘 80股 (8.4%)",
        })
        # Deep downtrend: price below MA20 & MA50, 60d drawdown -48%, breaking below low20
        tech_closed = {
            "price": 46.50,
            "prev_close": 48.60,
            "premarket_price": None,
            "premarket_chg_pct": None,
            "sma20": 54.00,
            "sma50": 62.00,
            "ma20_slope_5d_pct": -3.2,
            "atr14": 2.40,
            "atr14_pct": 5.16,
            "high20": 58.00,
            "low20": 47.00,
            "high60": 90.00,
            "low60": 41.20,
            "drawdown_60d_pct": -48.3,
            "rsi14": 31.0,
        }
        plan = trade_advisor.evaluate_holding_rules(pos, tech_closed, max_single_weight_pct=25.0)
        self.assertEqual(plan["regime"], "DEEP_DOWNTREND")
        self.assertFalse(plan["add_allowed"])
        self.assertIsNone(plan["buy_zone"])
        self.assertEqual(plan["mode"], "REVERSE_T_OR_TRIM")

        # Even on a -4.3% crash below low20, must trigger BREAK_20D_LOW and NEVER T_BUY_ZONE
        hits = trade_advisor.evaluate_intraday_triggers(plan, tech_closed, macro_snap={})
        kinds = [h["kind"] for h in hits]
        self.assertIn("BREAK_20D_LOW", kinds)
        self.assertNotIn("T_BUY_ZONE", kinds)

    def test_overweight_position_forces_trim_and_blocks_buy(self):
        pos = trade_advisor.parse_ibkr_position({
            "ticker": "KRYS",
            "company_clean": "Krystal Biotech",
            "avg_cost": "294.99",
            "pos_note": "IBKR实盘 40股 (30.6%)",
        })
        tech = {
            "price": 318.00,
            "prev_close": 305.00,
            "premarket_price": None,
            "premarket_chg_pct": None,
            "sma20": 295.00,
            "sma50": 280.00,
            "ma20_slope_5d_pct": 1.8,
            "atr14": 10.00,
            "atr14_pct": 3.14,
            "high20": 320.00,
            "low20": 285.00,
            "high60": 325.00,
            "low60": 260.00,
            "drawdown_60d_pct": -2.2,
            "rsi14": 64.0,
        }
        plan = trade_advisor.evaluate_holding_rules(pos, tech, max_single_weight_pct=25.0)
        self.assertEqual(plan["regime"], "UPTREND")
        self.assertTrue(plan["overweight"])
        self.assertGreater(plan["trim_shares"], 0)
        self.assertFalse(plan["add_allowed"])
        self.assertIsNone(plan["buy_zone"])

        hits = trade_advisor.evaluate_intraday_triggers(plan, tech)
        kinds = [h["kind"] for h in hits]
        self.assertIn("T_SELL_ZONE", kinds)
        self.assertNotIn("T_BUY_ZONE", kinds)

    def test_uptrend_light_position_bidirectional_t_and_official_news_guard(self):
        pos = trade_advisor.parse_ibkr_position({
            "ticker": "ABCL",
            "company_clean": "AbCellera",
            "avg_cost": "10.00",
            "pos_note": "IBKR实盘 350股 (10.0%)",
        })
        tech_pullback = {
            "price": 11.40,
            "prev_close": 11.90,  # -4.2% pullback, still well above low20=10.60
            "premarket_price": None,
            "premarket_chg_pct": None,
            "sma20": 11.20,
            "sma50": 10.50,
            "ma20_slope_5d_pct": 2.0,
            "atr14": 0.50,
            "atr14_pct": 4.39,
            "high20": 12.60,
            "low20": 10.60,
            "high60": 13.00,
            "low60": 9.80,
            "drawdown_60d_pct": -12.3,
            "rsi14": 52.0,
        }
        plan = trade_advisor.evaluate_holding_rules(pos, tech_pullback, max_single_weight_pct=25.0)
        self.assertEqual(plan["regime"], "UPTREND")
        self.assertTrue(plan["add_allowed"])
        self.assertIsNotNone(plan["buy_zone"])
        self.assertIsNotNone(plan["sell_zone"])

        # Without official announcement today -> triggers T_BUY_ZONE
        hits_clean = trade_advisor.evaluate_intraday_triggers(plan, tech_pullback, recent_official_syms=set())
        self.assertIn("T_BUY_ZONE", [h["kind"] for h in hits_clean])

        # With official announcement today -> MUST block T_BUY_ZONE to avoid catching falling knife
        hits_official = trade_advisor.evaluate_intraday_triggers(plan, tech_pullback, recent_official_syms={"ABCL"})
        self.assertNotIn("T_BUY_ZONE", [h["kind"] for h in hits_official])

    def test_premarket_window_nyse_holiday_and_dedup(self):
        # 2026-12-11 is Friday (EST = UTC-5): 08:45 EST = 13:45 UTC -> True
        fri_pre = datetime.datetime(2026, 12, 11, 13, 45, tzinfo=datetime.timezone.utc)
        in_win, et_d = trade_advisor.is_premarket_card_window(fri_pre)
        self.assertTrue(in_win)
        self.assertEqual(et_d, "2026-12-11")

        # Weekend -> False
        sat_pre = datetime.datetime(2026, 12, 12, 13, 45, tzinfo=datetime.timezone.utc)
        self.assertFalse(trade_advisor.is_premarket_card_window(sat_pre)[0])

        # NYSE Holidays: Thanksgiving 2026-11-26, Good Friday 2026-04-03, Christmas 2026-12-25 -> False
        thanksgiving = datetime.datetime(2026, 11, 26, 13, 45, tzinfo=datetime.timezone.utc)
        good_friday = datetime.datetime(2026, 4, 3, 12, 45, tzinfo=datetime.timezone.utc)  # EDT UTC-4 -> 08:45 ET
        christmas = datetime.datetime(2026, 12, 25, 13, 45, tzinfo=datetime.timezone.utc)
        self.assertFalse(trade_advisor.is_premarket_card_window(thanksgiving)[0])
        self.assertFalse(trade_advisor.is_premarket_card_window(good_friday)[0])
        self.assertFalse(trade_advisor.is_premarket_card_window(christmas)[0])

        # Dedup check on maybe_send_premarket_action_card
        pos = trade_advisor.parse_ibkr_position({
            "ticker": "MSLE",
            "avg_cost": "6.64",
            "pos_note": "IBKR实盘 800股 (11.5%)",
        })
        tech = {
            "price": 6.80, "prev_close": 6.75, "premarket_price": None, "premarket_chg_pct": None,
            "sma20": 6.60, "sma50": 6.40, "ma20_slope_5d_pct": 1.0, "atr14": 0.30, "atr14_pct": 4.4,
            "high20": 7.10, "low20": 6.20, "high60": 7.50, "low60": 5.80, "drawdown_60d_pct": -9.3, "rsi14": 54.0,
        }
        plan = trade_advisor.evaluate_holding_rules(pos, tech)
        pushed = []
        pids = set()
        s1 = trade_advisor.maybe_send_premarket_action_card(
            [plan], "2026-12-11", {}, "", "ptok", pids,
            send_pushplus_fn=lambda tok, t, b: pushed.append(t),
        )
        s2 = trade_advisor.maybe_send_premarket_action_card(
            [plan], "2026-12-11", {}, "", "ptok", pids,
            send_pushplus_fn=lambda tok, t, b: pushed.append(t),
        )
        self.assertEqual(s1, 1)
        self.assertEqual(s2, 0)
        self.assertEqual(len(pushed), 1)
        self.assertIn("TRADE_PREMARKET_2026-12-11", pids)

    def test_intraday_reclaim_and_beta_suppression_on_break_low(self):
        pos = trade_advisor.parse_ibkr_position({
            "ticker": "ARWR",
            "avg_cost": "70.52",
            "pos_note": "IBKR实盘 80股 (8.4%)",
        })
        tech_reclaim = {
            "price": 51.00,
            "prev_close": 48.00,  # prev < sma20=50.0, now >= sma20 * 1.015 = 50.75, +6.25%
            "premarket_price": None,
            "premarket_chg_pct": None,
            "sma20": 50.00,
            "sma50": 58.00,
            "ma20_slope_5d_pct": -1.5,
            "atr14": 2.20,
            "atr14_pct": 4.3,
            "high20": 55.00,
            "low20": 45.00,
            "high60": 80.00,
            "low60": 42.00,
            "drawdown_60d_pct": -36.2,
            "rsi14": 48.0,
        }
        plan_rec = trade_advisor.evaluate_holding_rules(pos, tech_reclaim)
        hits_rec = trade_advisor.evaluate_intraday_triggers(plan_rec, tech_reclaim)
        self.assertIn("TREND_RECLAIM", [h["kind"] for h in hits_rec])

        # XBI plunges -3.8%, stock drops -3.5% just below low20 (alpha +0.3%, milder than -5%) -> beta noise suppressed
        tech_beta_drop = dict(tech_reclaim, price=44.60, prev_close=46.22, low20=45.00)
        plan_drop = trade_advisor.evaluate_holding_rules(pos, tech_beta_drop)
        hits_suppressed = trade_advisor.evaluate_intraday_triggers(
            plan_drop, tech_beta_drop, macro_snap={"XBI": {"chgPct": -3.8}}
        )
        self.assertNotIn("BREAK_20D_LOW", [h["kind"] for h in hits_suppressed])


class TestCloudAuditFixes(unittest.TestCase):
    def test_stockanalysis_compact_turns_and_speakers_parsing(self):
        tq = {
            "eventTitle": "PEAK Topline Results",
            "eventDate": "2026-12-15",
            "summaryShort": "Short summary only.",
            "speakers": [
                ["Operator", None, None],
                ["Victor Perlroth", "CEO", "Kodiak Sciences"],
            ],
            "compactTurns": [
                [0, [["Good day, and thank you for standing by.", "Welcome to the PEAK Topline Results webcast."]]],
                [1, [
                    ["Thank you, operator.", "We are here to discuss the phase III PEAK study of KSI-101 in MESI."],
                    ["Patients demonstrated clinically meaningful visual acuity gains at week 24 and durable control through week 52 with favorable safety profile across both dose cohorts."],
                    ["We plan to engage FDA on the BLA submission pathway in the first half of next year and expand commercial manufacturing readiness accordingly."],
                ]],
            ],
        }
        txt = stockanalysis_transcripts.build_verbatim_transcript_text(tq)
        self.assertIn("[Operator]", txt)
        self.assertIn("[Victor Perlroth | CEO | Kodiak Sciences]", txt)
        self.assertIn("phase III PEAK study of KSI-101", txt)
        self.assertGreater(len(txt), 400)

    def test_gmail_imap_prefilters_old_large_and_caches_skipped_without_body_fetch(self):
        from email.utils import format_datetime
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        old_dt = format_datetime(now_utc - datetime.timedelta(hours=40))
        fresh_dt = format_datetime(now_utc - datetime.timedelta(hours=2))

        msgs = {
            b"1": (
                b"1 (X-GM-MSGID 101 RFC822.SIZE 1200 BODY[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)] {120}",
                f"Message-ID: <old@example.com>\r\nFrom: foo@bar.com\r\nSubject: Old Email\r\nDate: {old_dt}\r\n\r\n".encode("utf-8"),
                b"From: foo@bar.com\r\nSubject: Old Email\r\n\r\nOld body text should never be fetched.",
            ),
            b"2": (
                b"2 (X-GM-MSGID 102 RFC822.SIZE 6291456 BODY[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)] {120}",
                f"Message-ID: <big@example.com>\r\nFrom: newsletter@unrelated.com\r\nSubject: Huge Attachment\r\nDate: {fresh_dt}\r\n\r\n".encode("utf-8"),
                b"Huge unrelated body should never be fetched.",
            ),
            b"3": (
                b"3 (X-GM-MSGID 103 RFC822.SIZE 2500 BODY[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)] {120}",
                f"Message-ID: <irrel@example.com>\r\nFrom: random@shop.com\r\nSubject: Weekly Coupon\r\nDate: {fresh_dt}\r\n\r\n".encode("utf-8"),
                f"Message-ID: <irrel@example.com>\r\nFrom: random@shop.com\r\nSubject: Weekly Coupon\r\nDate: {fresh_dt}\r\n\r\nJust a random coupon unrelated to biotech.".encode("utf-8"),
            ),
        }
        fetch_calls = []

        class _FakeIMAP:
            def __init__(self, *a, **kw):
                pass
            def login(self, u, p):
                return "OK", [b""]
            def select(self, m):
                return "OK", [b"3"]
            def search(self, ch, q):
                return "OK", [b"1 2 3"]
            def fetch(self, num, spec):
                fetch_calls.append((num, spec))
                meta, hdr, full = msgs[num]
                if "BODY.PEEK[HEADER.FIELDS" in spec:
                    return "OK", [(meta, hdr)]
                return "OK", [(b"FULL", full)]
            def logout(self):
                return "BYE", [b""]

        saved_skips = set(monitor._GMAIL_SESSION_SKIPPED_IDS)
        monitor._GMAIL_SESSION_SKIPPED_IDS.clear()
        try:
            with patch("imaplib.IMAP4_SSL", _FakeIMAP):
                cfg = {"GMAIL_APP_PASSWORD": "dummy-app-password", "GMAIL_ADDRESS": "test@gmail.com"}
                pf = [{"ticker": "ARWR", "company_clean": "Arrowhead", "keywords": ["ARWR", "Arrowhead"]}]
                evs1 = monitor.fetch_gmail_imap_events(cfg, pf, set(), max_age_hours=24, max_seconds=15)
                self.assertEqual(evs1, [])
                body_fetches_1 = [c for c in fetch_calls if c[1] == "(BODY.PEEK[])"]
                # Only msg 3 (fresh, small) should have BODY.PEEK[] fetched on pass 1
                self.assertEqual([c[0] for c in body_fetches_1], [b"3"])

                # Pass 2: msg 3 must now be served from _GMAIL_SESSION_SKIPPED_IDS with zero BODY.PEEK[] calls
                fetch_calls.clear()
                evs2 = monitor.fetch_gmail_imap_events(cfg, pf, set(), max_age_hours=24, max_seconds=15)
                self.assertEqual(evs2, [])
                self.assertEqual([c for c in fetch_calls if c[1] == "(BODY.PEEK[])"], [])
        finally:
            monitor._GMAIL_SESSION_SKIPPED_IDS.clear()
            monitor._GMAIL_SESSION_SKIPPED_IDS.update(saved_skips)

    def test_macro_holiday_quote_and_nextweek_404_silent(self):
        # Holiday: et_today = 2026-12-25, last closed bars are 2026-12-23 (155.0) and 2026-12-24 (157.14)
        ts_23 = int(datetime.datetime(2026, 12, 23, 21, 0, tzinfo=datetime.timezone.utc).timestamp())
        ts_24 = int(datetime.datetime(2026, 12, 24, 18, 0, tzinfo=datetime.timezone.utc).timestamp())
        holiday_res = {
            "meta": {"regularMarketPrice": 157.14, "regularMarketTime": ts_24},
            "timestamp": [ts_23, ts_24],
            "indicators": {"quote": [{"close": [155.0, 157.14]}]},
        }
        q_hol = macro_sentinel._compute_quote_from_chart_data("XBI", holiday_res, et_today="2026-12-25")
        self.assertAlmostEqual(q_hol["prevClose"], 155.0)
        self.assertGreater(q_hol["chgPct"], 1.0)

        # Normal trading day: et_today = 2026-12-28, live quote on 12-28 compares against 12-24 close
        ts_28 = int(datetime.datetime(2026, 12, 28, 16, 0, tzinfo=datetime.timezone.utc).timestamp())
        open_res = {
            "meta": {"regularMarketPrice": 160.0, "regularMarketTime": ts_28},
            "timestamp": [ts_23, ts_24, ts_28],
            "indicators": {"quote": [{"close": [155.0, 157.14, 160.0]}]},
        }
        q_open = macro_sentinel._compute_quote_from_chart_data("XBI", open_res, et_today="2026-12-28")
        self.assertAlmostEqual(q_open["prevClose"], 157.14)
        self.assertGreater(q_open["chgPct"], 1.5)

        # nextweek.json 404 must be silently ignored without crashing or spamming warnings
        def fake_urlopen(req, timeout=10):
            if "nextweek" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))
            return _FakeHTTPResp([
                {
                    "country": "USD",
                    "impact": "High",
                    "title": "FOMC Statement",
                    "date": "2026-12-30T19:00:00Z",
                    "forecast": "",
                    "previous": "4.50%",
                }
            ])

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = macro_sentinel.fetch_us_macro_calendar(force=True)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["title"], "FOMC Statement")

    def test_competitor_stopwords_block_kod_sciences_false_match_to_arwr(self):
        fake_docs = {
            "ARWR": {
                "name": "Arrowhead Pharmaceuticals",
                "competitors": [{"company": "Wave Life Sciences", "asset": "WVE-007"}],
                "alerts": [],
            }
        }
        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "list_collection", return_value=fake_docs), \
             patch.object(desk_bridge, "get_doc", side_effect=lambda c, k, timeout=8: dict(fake_docs.get(k, {}))), \
             patch.object(desk_bridge, "patch_doc") as mock_patch:
            desk_bridge._TICKER_CACHE["ts"] = 0.0
            sent_kod = desk_bridge.notify_competitor_webcast(
                "KOD", "Kodiak Sciences Inc.", "Study result", "KSI-101 data", "https://drive.google.com/kod"
            )
            self.assertEqual(sent_kod, 0)
            mock_patch.assert_not_called()

            sent_wve = desk_bridge.notify_competitor_webcast(
                "WVE", "Wave Life Sciences", "Jefferies Conference", "WVE-007 update", "https://drive.google.com/wve"
            )
            self.assertEqual(sent_wve, 1)
            mock_patch.assert_called_once()

    def test_find_matching_transcript_matches_summary_short_halite_within_7d(self):
        fake_items = [
            {
                "detailSlug": "838932-study-result",
                "eventDate": "2026-12-16",
                "eventTitle": "Study result",
                "summaryShort": "In HALITE-1, KB111 achieved strong lesion improvement across target lesions.",
            }
        ]
        fake_now = datetime.datetime(2026, 12, 28, 5, 0, tzinfo=datetime.timezone.utc)
        with patch.object(stockanalysis_transcripts, "fetch_transcript_list", return_value=fake_items):
            hit = stockanalysis_transcripts.find_matching_transcript(
                "KRYS",
                event_date="2026-12-11",
                conf_title="Krystal Biotech to Announce Clinical Results from HALITE-1 Study Evaluating KB111",
                max_age_days=60,
            )
            self.assertIsNotNone(hit)
            self.assertEqual(hit["detailSlug"], "838932-study-result")

    def test_queued_webcast_checks_stockanalysis_before_playwright(self):
        fake_props = {
            "wc_krys_halite": {
                "sym": "KRYS",
                "status": "queued_webcast",
                "webcastUrl": "https://example.com/krys-halite",
                "confTitle": "HALITE-1 Clinical Results",
                "eventDate": "2026-12-16",
                "createdAt": "2026-12-16T10:00:00Z",
            }
        }
        fake_sa_hit = {
            "detailSlug": "838932-study-result",
            "eventDate": "2026-12-16",
            "eventTitle": "Study result",
            "summaryShort": "HALITE-1 KB111 results",
        }
        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "query_proposals_by_status", return_value=fake_props), \
             patch.object(desk_bridge, "get_doc", return_value={}), \
             patch.object(webcast_pipeline, "promote_and_sweep_ir_webcasts", return_value=0), \
             patch.object(stockanalysis_transcripts, "collect_drive_filenames_by_ticker", return_value={}), \
             patch.object(stockanalysis_transcripts, "find_matching_transcript", return_value=fake_sa_hit), \
             patch.object(stockanalysis_transcripts, "process_single_transcript", return_value={"ok": True, "chars": 55000}) as mock_sa_proc, \
             patch.object(webcast_pipeline, "download_and_slice_webcast") as mock_pw:
            cnt = webcast_pipeline.process_queued_desk_webcasts(
                "gtok", {"GEMINI_API_KEY": "k1"}, [{"ticker": "KRYS", "company": "Krystal Biotech"}]
            )
            self.assertEqual(cnt, 1)
            mock_sa_proc.assert_called_once()
            mock_pw.assert_not_called()


class TestTierAAutoApply(unittest.TestCase):
    def test_tier_a_auto_applies_official_catalyst_update_appends_timenote_and_keeps_subjective_pending(self):
        fake_doc = {
            "catalysts": [
                {
                    "title": "ABS-201 完整 PoC（26周，脱发）",
                    "short": "ABS-201 26周",
                    "date": "2027-01-31",
                    "label": "2027 年初",
                    "status": "待发生",
                    "confirmed": "no",
                    "timeNote": "公司 9/16 MS 大会：early '27",
                }
            ],
            "sources": [],
            "expect": {"views": []},
            "finance": {"quarters": []},
            "alerts": [],
        }
        items = [
            {
                "action": "update",
                "target": "catalysts",
                "index": 0,
                "reason": "12/15 电话会管理层更新",
                "fields": {"date": "2027 Q2", "timeNote": "12/15 电话会：更新为 Q2 2027"},
            },
            {
                "action": "add",
                "target": "sources",
                "fields": {"title": "2026-12-15 ABSI Study Result", "url": "https://drive.google.com/absi1"},
            },
            {
                "action": "add",
                "target": "expect.views",
                "fields": {
                    "cat": "ABS-201 完整 PoC（26周，脱发）",
                    "side": "公司",
                    "src": "12/15 电话会",
                    "date": "2026-12-15",
                    "eff": "预计 2027 Q2 公布 26 周完整 PoC 照片与指标",
                },
            },
            {
                "action": "add",
                "target": "banks",
                "fields": {"firm": "TD Cowen", "rating": "Buy", "ptNew": 20},
            },
            {
                "action": "add",
                "target": "expect.insights",
                "fields": {"topic": "疗效门槛", "claim": "增长未见平台期"},
            },
        ]
        captured_patches = []

        def fake_patch(col, doc_id, data, timeout=8, update_mask=None, expected_update_time=None):
            captured_patches.append((col, doc_id, data, update_mask, expected_update_time))
            fake_doc.update(data)
            return 200

        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc_with_meta", side_effect=lambda c, k, timeout=8: (json.loads(json.dumps(fake_doc)), "2026-12-28T00:00:00Z")), \
             patch.object(desk_bridge, "patch_doc", side_effect=fake_patch):
            applied, remaining, notes = desk_bridge.apply_tier_a_objective_items(
                "ABSI", items, is_official_source=True, source_label="Webcast", doc_url="https://drive.google.com/absi1"
            )
            self.assertEqual(len(applied), 3)
            self.assertEqual([x["target"] for x in remaining], ["banks", "expect.insights"])
            self.assertEqual(len(captured_patches), 1)
            _, doc_id, pdata, umask, exp_ut = captured_patches[0]
            self.assertEqual(doc_id, "ABSI")
            self.assertEqual(exp_ut, "2026-12-28T00:00:00Z")
            self.assertIn("catalysts", umask)
            self.assertIn("sources", umask)
            self.assertIn("expect", umask)
            self.assertIn("alerts", umask)
            self.assertEqual(pdata["catalysts"][0]["date"], "2027-06-30")
            self.assertEqual(pdata["catalysts"][0]["label"], "2027 Q2")
            self.assertIn("9/16 MS 大会", pdata["catalysts"][0]["timeNote"])
            self.assertIn("12/15 电话会", pdata["catalysts"][0]["timeNote"])

            # Second run must be fully idempotent (no duplicate patch)
            captured_patches.clear()
            applied2, remaining2, notes2 = desk_bridge.apply_tier_a_objective_items(
                "ABSI", items, is_official_source=True, source_label="Webcast", doc_url="https://drive.google.com/absi1"
            )
            self.assertEqual(len(applied2), 3)
            self.assertEqual(len(remaining2), 2)
            self.assertEqual(len(captured_patches), 0)

    def test_tier_a_protects_user_locked_catalyst_and_blocks_sellside_catalyst_overwrite(self):
        fake_doc = {
            "catalysts": [
                {"title": "★ 核心催化剂", "date": "2027-01-31", "label": "2027 年初", "status": "待发生"},
                {"title": "普通催化剂", "date": "2027-01-31", "label": "2027 年初", "status": "待发生", "by": "本人"},
                {"title": "可更新催化剂", "date": "2027-01-31", "label": "2027 年初", "status": "待发生"},
            ],
            "sources": [], "expect": {"views": []}, "finance": {"quarters": []}, "alerts": [],
        }
        upd_locked = [
            {"action": "update", "target": "catalysts", "index": 0, "fields": {"date": "2027-06-30", "label": "2027 Q2"}},
            {"action": "update", "target": "catalysts", "index": 1, "fields": {"date": "2027-06-30", "label": "2027 Q2"}},
        ]
        upd_open = [
            {"action": "update", "target": "catalysts", "index": 2, "fields": {"date": "2027-06-30", "label": "2027 Q2"}},
        ]
        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc_with_meta", return_value=(fake_doc, "t1")), \
             patch.object(desk_bridge, "patch_doc") as mock_patch:
            # Official cannot touch ★ or by='本人'
            applied, remaining, _ = desk_bridge.apply_tier_a_objective_items("ABSI", upd_locked, is_official_source=True)
            self.assertEqual(applied, [])
            self.assertEqual(len(remaining), 2)
            mock_patch.assert_not_called()

            # Sell-side (non-official) cannot auto-update even unlocked catalyst
            applied2, remaining2, _ = desk_bridge.apply_tier_a_objective_items("ABSI", upd_open, is_official_source=False)
            self.assertEqual(applied2, [])
            self.assertEqual(len(remaining2), 1)
            mock_patch.assert_not_called()

    def test_tier_a_sec_quarter_auto_apply_only_for_sec_sources(self):
        fake_doc = {
            "catalysts": [], "sources": [], "expect": {"views": []},
            "finance": {"quarters": [{"period": "2026Q2", "cash": 100}]},
            "alerts": [],
        }
        q_item = {
            "action": "add",
            "target": "finance.quarters",
            "fields": {"period": "2026Q3", "end": "2026-09-30", "cash": 120, "rd": 15, "src": "10-Q"},
        }
        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc_with_meta", side_effect=lambda c, k, timeout=8: (json.loads(json.dumps(fake_doc)), "t1")), \
             patch.object(desk_bridge, "patch_doc") as mock_patch:
            # Sell-side must NOT auto-apply finance.quarters
            ap_ss, rem_ss, _ = desk_bridge.apply_tier_a_objective_items(
                "ABSI", [q_item], is_official_source=False, source_label="TD Cowen 研报"
            )
            self.assertEqual(ap_ss, [])
            self.assertEqual(len(rem_ss), 1)
            mock_patch.assert_not_called()

            # SEC official source MUST auto-apply new quarter
            ap_sec, rem_sec, _ = desk_bridge.apply_tier_a_objective_items(
                "ABSI", [q_item], is_official_source=True, source_label="SEC EDGAR 10-Q"
            )
            self.assertEqual(len(ap_sec), 1)
            self.assertEqual(rem_sec, [])
            mock_patch.assert_called_once()

    def test_sync_official_catalyst_timelines_from_text_updates_absi_to_q2_2027(self):
        fake_doc = {
            "catalysts": [
                {
                    "title": "ABS-201 完整 PoC（26周，脱发）",
                    "short": "ABS-201 26周",
                    "date": "2027-01-31",
                    "label": "2027 年初",
                    "status": "待发生",
                    "confirmed": "no",
                    "timeNote": "公司 9/16 MS 大会：early '27",
                }
            ],
            "sources": [], "expect": {"views": []}, "finance": {"quarters": []}, "alerts": [],
        }
        llm_resp = json.dumps({
            "updates": [
                {
                    "index": 0,
                    "confidence": "high",
                    "date": "2027-06-30",
                    "label": "2027 Q2",
                    "confirmed": "no",
                    "timeNote": "[2026-12-15 Study result] 管理层明确更新为 Q2 2027",
                    "quote": "In the second quarter of 2027, we expect to release the full 26-week proof of concept data.",
                }
            ]
        })
        saved = {}

        def fake_patch(col, doc_id, data, timeout=8, update_mask=None, expected_update_time=None):
            saved.update(data)
            return 200

        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc", return_value=fake_doc), \
             patch.object(desk_bridge, "get_doc_with_meta", return_value=(json.loads(json.dumps(fake_doc)), "t1")), \
             patch.object(desk_bridge, "patch_doc", side_effect=fake_patch), \
             patch.object(desk_bridge, "_call_analyst_gemini", return_value=(llm_resp, "mock")):
            notes = desk_bridge.sync_official_catalyst_timelines_from_text(
                "ABSI",
                "Study result",
                "2026-12-15",
                "In the second quarter of 2027, we expect to release the full 26-week proof of concept data from the HEADLINE trial.",
                "https://stockanalysis.com/stocks/absi/transcripts/837382-study-result/",
                ["k1"],
                lambda *a, **kw: (llm_resp, "mock"),
            )
            self.assertEqual(len(notes), 1)
            self.assertEqual(saved["catalysts"][0]["date"], "2027-06-30")
            self.assertEqual(saved["catalysts"][0]["label"], "2027 Q2")
            self.assertIn("9/16 MS 大会", saved["catalysts"][0]["timeNote"])
            self.assertIn("2026-12-15 Study result", saved["catalysts"][0]["timeNote"])
            self.assertTrue(any("[已自动同步研究台]" in a["title"] for a in saved["alerts"]))


class TestDeskStateAgent(unittest.TestCase):
    def test_diagnose_prioritizes_missing_next_catalyst_and_overdue(self):
        today = "2026-12-29"
        now_utc = datetime.datetime(2026, 12, 29, 4, 0, tzinfo=datetime.timezone.utc)
        fresh_ok = {"lastSuccessAt": "2026-12-29T02:00:00Z", "lastStatus": "ok", "lastEvidenceHash": "h1", "agentVersion": "v3"}

        d_missing = desk_state_agent.diagnose_ticker_state(
            "AAA", {"catalysts": [{"title": "Old", "date": "2026-10-01", "status": "已发生"}]}, {}, today, fresh_ok, now_utc=now_utc
        )
        d_overdue = desk_state_agent.diagnose_ticker_state(
            "BBB", {"catalysts": [{"title": "Past Pending", "date": "2026-12-10", "status": "待发生"}, {"title": "Future", "date": "2027-06-30", "status": "待发生"}]}, {}, today, fresh_ok, now_utc=now_utc
        )
        d_retry = desk_state_agent.diagnose_ticker_state(
            "CCC", {"catalysts": [{"title": "Future", "date": "2027-06-30", "status": "待发生"}]}, {}, today, {"lastStatus": "retry_needed"}, now_utc=now_utc
        )
        d_healthy = desk_state_agent.diagnose_ticker_state(
            "DDD", {"catalysts": [{"title": "Future", "date": "2027-06-30", "status": "待发生"}]}, {}, today, fresh_ok, now_utc=now_utc
        )

        self.assertTrue(d_missing["missing_next_catalyst"])
        self.assertEqual(d_missing["priority"], 0)
        self.assertEqual(d_overdue["priority"], 1)
        self.assertEqual(d_retry["priority"], 2)
        self.assertFalse(d_healthy["needs_reconcile"])

    def test_reconcile_fills_blank_next_catalyst_updates_absi_and_closes_overdue(self):
        fake_blank = {"name": "BlankCo", "catalysts": [], "sources": [], "expect": {"views": []}, "alerts": []}
        fake_absi = {
            "name": "Absci",
            "catalysts": [
                {"title": "★ 锁定节点", "date": "2027-01-31", "label": "2027 年初", "status": "待发生"},
                {"title": "ABS-201 13周中期读出", "date": "2026-12-15", "label": "2026年12月", "status": "待发生"},
                {"title": "ABS-201 完整 PoC（26周，脱发）", "short": "ABS-201 26周", "date": "2027-01-31", "label": "2027 年初", "status": "待发生", "timeNote": "9/16 MS大会: early '27"},
            ],
            "sources": [], "expect": {"views": []}, "alerts": [],
        }

        def make_patch(store):
            def _p(col, doc_id, data, timeout=8, update_mask=None, expected_update_time=None):
                store[doc_id].update(data)
                return 200
            return _p

        store = {"BLANK": fake_blank, "ABSI": fake_absi}
        bundle = {"evidence_text": "Official transcript mentions Q2 2027 and Phase 2 readout", "primary_url": "https://stockanalysis.com/x", "evidence_hash": "abc123", "source_count": 1}

        def fake_llm(keys, prompt, **kw):
            if "BLANK" in prompt:
                return json.dumps({
                    "close_catalysts": [], "update_catalysts": [], "add_views": [],
                    "add_catalysts": [{"confidence": "high", "title": "BLANK-101 Phase 2 Topline", "short": "BLANK-101 Ph2", "type": "临床数据", "tier": "关键", "date": "2027-06-30", "label": "2027 Q2", "confirmed": "no", "timeNote": "[2026-12-20 官方实录] Q2 2027"}],
                }), "gemini-3-flash-preview"
            return json.dumps({
                "close_catalysts": [{"index": 1, "confidence": "high", "grade": "好", "outcome": "300mg 非毳毛 +29.1"}],
                "update_catalysts": [
                    {"index": 0, "confidence": "high", "date": "2027-12-31", "label": "2027 Q4", "confirmed": "no", "timeNote": "should NOT apply"},
                    {"index": 2, "confidence": "high", "date": "2027-06-30", "label": "2027 Q2", "confirmed": "no", "timeNote": "[2026-12-15 Study result] Q2 2027"},
                ],
                "add_catalysts": [], "add_views": [],
            }), "gemini-3-flash-preview"

        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc_with_meta", side_effect=lambda c, k, timeout=8: (json.loads(json.dumps(store[k])), "t1")), \
             patch.object(desk_bridge, "patch_doc", side_effect=make_patch(store)), \
             patch.object(desk_state_agent, "gather_official_evidence_bundle", return_value=bundle):
            r_blank = desk_state_agent.reconcile_single_ticker(
                "BLANK", store["BLANK"], "t1", {"ticker": "BLANK"}, {}, {}, ["k1"], fake_llm, today_str="2026-12-29"
            )
            r_absi = desk_state_agent.reconcile_single_ticker(
                "ABSI", store["ABSI"], "t1", {"ticker": "ABSI"}, {}, {}, ["k1"], fake_llm, today_str="2026-12-29"
            )
            self.assertEqual(r_blank["status"], "ok")
            self.assertEqual(len(store["BLANK"]["catalysts"]), 1)
            self.assertEqual(store["BLANK"]["catalysts"][0]["date"], "2027-06-30")
            self.assertEqual(r_absi["status"], "ok")
            # ★ locked catalyst untouched!
            self.assertEqual(store["ABSI"]["catalysts"][0]["date"], "2027-01-31")
            # overdue closed
            self.assertEqual(store["ABSI"]["catalysts"][1]["status"], "已发生")
            # lagged updated with preserved timeNote
            self.assertEqual(store["ABSI"]["catalysts"][2]["date"], "2027-06-30")
            self.assertEqual(store["ABSI"]["catalysts"][2]["label"], "2027 Q2")
            self.assertIn("9/16 MS大会", store["ABSI"]["catalysts"][2]["timeNote"])
            self.assertIn("2026-12-15 Study result", store["ABSI"]["catalysts"][2]["timeNote"])

    def test_reconcile_does_not_mark_success_on_llm_503_failure(self):
        fake_tickers = {"ABSI": {"name": "Absci", "catalysts": [], "sources": [], "expect": {"views": []}, "alerts": []}}
        saved_state = {}

        def fake_patch(col, doc_id, data, timeout=8, update_mask=None, expected_update_time=None):
            if col == "macro" and doc_id == "desk_state_agent":
                saved_state.update(data)
            return 200

        bundle = {"evidence_text": "Official 13w transcript", "primary_url": "https://stockanalysis.com/x", "evidence_hash": "h999", "source_count": 1}
        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "list_collection", return_value=fake_tickers), \
             patch.object(desk_bridge, "query_proposals_by_status", return_value={}), \
             patch.object(desk_bridge, "get_doc", return_value={}), \
             patch.object(desk_bridge, "get_doc_with_meta", return_value=(fake_tickers["ABSI"], "t1")), \
             patch.object(desk_bridge, "patch_doc", side_effect=fake_patch), \
             patch.object(desk_state_agent, "gather_official_evidence_bundle", return_value=bundle), \
             patch.object(gemini_client, "call_gemini", return_value=(None, None)):
            res = desk_state_agent.run_desk_state_reconciliation("gtok", {"GEMINI_API_KEY": "k1"}, [{"ticker": "ABSI"}])
            self.assertEqual(res["retry"], 1)
            self.assertEqual(res["ok"], 0)
            rec = saved_state["tickers"]["ABSI"]
            self.assertEqual(rec["lastStatus"], "retry_needed")
            self.assertNotIn("lastSuccessAt", rec)
            d_next = desk_state_agent.diagnose_ticker_state("ABSI", fake_tickers["ABSI"], {}, "2026-12-29", state_rec=rec)
            self.assertTrue(d_next["needs_reconcile"])

    def test_reconcile_skips_llm_when_healthy_and_evidence_hash_unchanged(self):
        fake_doc = {"catalysts": [{"title": "Future Cat", "date": "2027-06-30", "status": "待发生"}], "sources": [], "expect": {"views": []}, "alerts": []}
        state_rec = {"lastSuccessAt": "2026-12-28T00:00:00Z", "lastStatus": "ok", "lastEvidenceHash": "samehash", "agentVersion": "v3"}
        bundle = {"evidence_text": "Official", "primary_url": "https://x", "evidence_hash": "samehash", "source_count": 1}
        llm_mock = MagicMock()
        with patch.object(desk_state_agent, "gather_official_evidence_bundle", return_value=bundle):
            res = desk_state_agent.reconcile_single_ticker(
                "KRYS", fake_doc, "t1", {"ticker": "KRYS"}, {}, state_rec, ["k1"], llm_mock, today_str="2026-12-29"
            )
            self.assertEqual(res["status"], "unchanged")
            llm_mock.assert_not_called()

    def test_analyst_models_order_puts_fast_healthy_models_first(self):
        self.assertEqual(gemini_client.ANALYST_MODELS[0], "gemini-3-flash-preview")
        self.assertEqual(gemini_client.ANALYST_MODELS[-2:], ["gemini-3.5-flash", "gemini-4-hydrogen"])

    def test_v2_cooldown_prevents_krys_infinite_reconcile_loop(self):
        today = "2026-12-29"
        now_utc = datetime.datetime(2026, 12, 29, 5, 0, tzinfo=datetime.timezone.utc)
        t_doc = {
            "catalysts": [
                {"title": "Past Pending", "date": "2026-12-20", "status": "待发生"},
                {"title": "Future Core", "date": "2027-06-30", "status": "待发生"},
            ]
        }
        pending_props = {"p1": {"sym": "KRYS", "status": "pending", "items": [{"target": "banks"}]}}
        rec_v2_fresh = {"lastSuccessAt": "2026-12-29T04:50:00Z", "lastStatus": "ok", "agentVersion": "v3"}
        d_cool = desk_state_agent.diagnose_ticker_state("KRYS", t_doc, pending_props, today, rec_v2_fresh, now_utc=now_utc)
        self.assertFalse(d_cool["needs_reconcile"])

        # Version upgrade v2 -> v3 must trigger one clean refresh
        rec_v2 = {"lastSuccessAt": "2026-12-29T04:50:00Z", "lastStatus": "ok", "agentVersion": "v2"}
        d_upg = desk_state_agent.diagnose_ticker_state("KRYS", t_doc, pending_props, today, rec_v2, now_utc=now_utc)
        self.assertTrue(d_upg["needs_reconcile"])

    def test_already_closed_catalyst_never_overwritten_by_tier_a(self):
        fake_doc = {
            "catalysts": [
                {"title": "KB111 读出", "date": "2026-12-16", "status": "已发生", "outcome": "9/10 met 2-pt threshold"}
            ],
            "sources": [], "expect": {"views": []}, "finance": {"quarters": []}, "alerts": [],
        }
        dup_close = [{
            "action": "update", "target": "catalysts", "index": 0,
            "fields": {"status": "已发生", "outcome": "different text"},
        }]
        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc_with_meta", return_value=(fake_doc, "t1")), \
             patch.object(desk_bridge, "patch_doc") as mock_patch:
            applied, rem, notes = desk_bridge.apply_tier_a_objective_items("KRYS", dup_close, is_official_source=True)
            self.assertEqual(len(applied), 1)
            self.assertEqual(rem, [])
            self.assertEqual(notes, [])
            mock_patch.assert_not_called()

    def test_demote_jpm_conference_from_key_to_watch_and_block_backward_date_regression(self):
        store = {
            "ABSI": {
                "catalysts": [
                    {"title": "J.P. Morgan Healthcare Conference", "short": "JPM 大会", "tier": "关键", "date": "2027-01-13", "status": "待发生"},
                    {"title": "★ JPM Fireside Chat", "short": "JPM 锁定", "tier": "关键", "date": "2027-01-14", "status": "待发生"},
                    {"title": "JPM Conference Phase 2 Readout", "short": "JPM 读出", "tier": "关键", "date": "2027-01-15", "status": "待发生"},
                    {"title": "西班牙医保", "short": "西班牙医保", "tier": "观察", "date": "2027-03-31", "label": "2027 年初", "status": "待发生"},
                ],
                "sources": [], "expect": {"views": []}, "alerts": [],
            }
        }

        def fake_patch(col, doc_id, data, timeout=8, update_mask=None, expected_update_time=None):
            store[doc_id].update(data)
            return 200

        bundle = {"evidence_text": "Official", "primary_url": "https://x", "evidence_hash": "h2", "source_count": 1}

        def fake_llm_backward(keys, prompt, **kw):
            return json.dumps({
                "close_catalysts": [],
                "update_catalysts": [
                    {"index": 3, "confidence": "high", "date": "2026-12-20", "label": "2026 年底", "confirmed": "no", "timeNote": "old q3"},
                ],
                "add_catalysts": [], "add_views": [],
            }), "gemini-3-flash-preview"

        with patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc_with_meta", side_effect=lambda c, k, timeout=8: (json.loads(json.dumps(store[k])), "t1")), \
             patch.object(desk_bridge, "patch_doc", side_effect=fake_patch), \
             patch.object(desk_state_agent, "gather_official_evidence_bundle", return_value=bundle):
            desk_state_agent.reconcile_single_ticker(
                "ABSI", store["ABSI"], "t1", {"ticker": "ABSI"}, {}, {}, ["k1"], fake_llm_backward, today_str="2026-12-29"
            )
        # Routine JPM conference demoted; locked ★ JPM and substantive JPM readout remain 关键
        self.assertEqual(store["ABSI"]["catalysts"][0]["tier"], "观察")
        self.assertEqual(store["ABSI"]["catalysts"][1]["tier"], "关键")
        self.assertEqual(store["ABSI"]["catalysts"][2]["tier"], "关键")
        # Backward date regression (2027-03-31 -> 2026-12-20) BLOCKED
        self.assertEqual(store["ABSI"]["catalysts"][3]["date"], "2027-03-31")

    def test_evidence_bundle_sorts_stockanalysis_strictly_newest_first(self):
        fake_list = [
            {"detailSlug": "722708-q3-2026", "eventDate": "2026-11-02", "eventTitle": "Q3 2026"},
            {"detailSlug": "801122-citi-2026", "eventDate": "2026-12-02", "eventTitle": "Citi 2026"},
            {"detailSlug": "838932-study-result", "eventDate": "2026-12-16", "eventTitle": "Study result"},
        ]
        fetched_slugs = []

        def fake_detail(tk, slug, timeout=12):
            fetched_slugs.append(slug)
            return {"eventTitle": slug, "eventDate": "2026-12-16", "summaryShort": "x" * 400}

        with patch.object(stockanalysis_transcripts, "fetch_transcript_list", return_value=fake_list), \
             patch.object(stockanalysis_transcripts, "fetch_transcript_detail", side_effect=fake_detail), \
             patch.object(stockanalysis_transcripts, "build_verbatim_transcript_text", return_value="Long transcript content " * 40), \
             patch.object(ctgov_watcher, "fetch_studies_for_sponsor", return_value=[]):
            desk_state_agent.gather_official_evidence_bundle("KRYS", {}, {"ticker": "KRYS", "company": "Krystal"}, today_str="2026-12-29")
        self.assertEqual(fetched_slugs, ["838932-study-result", "801122-citi-2026"])

    def test_v3_diagnose_flags_missing_next_catalyst_when_only_watch_tier_remains(self):
        today = "2026-12-29"
        now_utc = datetime.datetime(2026, 12, 29, 5, 0, tzinfo=datetime.timezone.utc)
        rec_fresh = {"lastSuccessAt": "2026-12-29T04:50:00Z", "lastStatus": "ok", "agentVersion": "v3"}
        t_doc = {
            "catalysts": [
                {"title": "J.P. Morgan Healthcare Conference", "tier": "观察", "owner": "self", "date": "2027-01-13", "status": "待发生"},
                {"title": "ABS-201 子宫内膜异位症 II 期启动", "tier": "观察", "owner": "self", "date": "2027-06-30", "status": "待发生"},
                {"title": "ABS-201 完整 PoC（26 周，脱发）", "tier": "关键", "owner": "self", "date": "2026-12-15", "status": "已发生"},
            ]
        }
        d = desk_state_agent.diagnose_ticker_state("ABSI", t_doc, {}, today, rec_fresh, now_utc=now_utc)
        self.assertEqual(d["future_key_count"], 0)
        self.assertTrue(d["missing_next_catalyst"])
        self.assertTrue(d["needs_reconcile"])
        self.assertEqual(d["priority"], 0)

    def test_v3_blocks_premature_future_close_and_auto_heals_misclosed_future_catalyst(self):
        today = "2026-12-29"
        fake_doc = {
            "catalysts": [
                {"title": "ABS-201 完整 PoC（26 周，脱发）", "date": "2027-03-31", "status": "待发生", "confirmed": "no"},
                {"title": "ABS-201 13 周中期", "date": "2026-12-31", "status": "待发生", "confirmed": "no"},
                {"title": "无实证年底节点", "date": "2026-12-31", "status": "待发生", "confirmed": "no"},
            ],
            "sources": [], "expect": {"views": []}, "finance": {"quarters": []}, "alerts": [],
        }
        items = [
            {"action": "update", "target": "catalysts", "index": 0, "fields": {"status": "已发生", "outcome": "误把远期 26 周当已发生关闭"}},
            {"action": "update", "target": "catalysts", "index": 1, "fields": {"status": "已发生", "outcome": "300mg 非毳毛 +29.1 hairs/cm2"}},
            {"action": "update", "target": "catalysts", "index": 2, "fields": {"status": "已发生", "outcome": ""}},
        ]
        with patch.object(desk_bridge, "_today_bj", return_value=today), \
             patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc_with_meta", side_effect=lambda c, k, timeout=8: (json.loads(json.dumps(fake_doc)), "t1")), \
             patch.object(desk_bridge, "patch_doc") as mock_patch:
            applied, rem, notes = desk_bridge.apply_tier_a_objective_items("ABSI", items, is_official_source=True)
            self.assertEqual(len(applied), 1)
            self.assertEqual([x["index"] for x in rem], [0, 2])
            saved = mock_patch.call_args[0][2]
            self.assertEqual(saved["catalysts"][0]["status"], "待发生")
            self.assertEqual(saved["catalysts"][1]["status"], "已发生")
            self.assertEqual(saved["catalysts"][2]["status"], "待发生")

        # Test 0-Token self-heal of misclosed future catalysts (protect locked ★ / by='本人')
        heal_store = {
            "ABSI": {
                "catalysts": [
                    {"title": "远期误关节点", "short": "远期误关", "owner": "self", "date": "2027-03-31", "status": "已发生", "outcome": "误关", "grade": "好"},
                    {"title": "★ 本人锁定节点", "owner": "self", "date": "2027-06-30", "status": "已发生", "outcome": "保留"},
                    {"title": "本人标记节点", "owner": "self", "by": "本人", "date": "2027-06-30", "status": "已发生", "outcome": "保留"},
                ],
                "alerts": [],
            }
        }
        with patch.object(desk_bridge, "get_doc_with_meta", side_effect=lambda c, k, timeout=8: (json.loads(json.dumps(heal_store[k])), "t1")), \
             patch.object(desk_bridge, "patch_doc", side_effect=lambda c, k, d, **kw: heal_store[k].update(d) or 200):
            healed = desk_state_agent._heal_misclosed_future_catalysts("ABSI", today)
        self.assertEqual(len(healed), 1)
        self.assertEqual(heal_store["ABSI"]["catalysts"][0]["status"], "待发生")
        self.assertNotIn("outcome", heal_store["ABSI"]["catalysts"][0])
        self.assertNotIn("grade", heal_store["ABSI"]["catalysts"][0])
        self.assertEqual(heal_store["ABSI"]["catalysts"][1]["status"], "已发生")
        self.assertEqual(heal_store["ABSI"]["catalysts"][2]["status"], "已发生")
        self.assertIn("已自动修复", heal_store["ABSI"]["alerts"][0]["title"])

    def test_v3_reopen_misclosed_catalyst_restores_title_and_reconnects_expect_reads(self):
        today = "2026-12-29"
        store = {
            "ABSI": {
                "name": "Absci",
                "catalysts": [
                    {"title": "ABS-201 HEADLINE 13 周中期数据（脱发）", "short": "13 周中期", "tier": "关键", "owner": "self", "date": "2026-12-15", "status": "已发生", "outcome": "Day 176 +29.1"},
                    {"title": "ABS-201 完整 PoC（26 周，脱发）", "short": "26 周完整 PoC", "tier": "观察", "owner": "self", "date": "2026-12-15", "label": "2026-12-15", "status": "已发生", "outcome": "误把13周当26周关掉", "grade": "好", "timeNote": "9/16 MS大会"},
                ],
                "sources": [],
                "expect": {
                    "views": [],
                    "reads": [{"cat": "ABS-201 完整 PoC（26 周，脱发）", "short": "26 周完整 PoC"}],
                },
                "alerts": [],
            }
        }
        bundle = {"evidence_text": "Official 12/15 call: full 26-week results are expected in Q2 2027.", "primary_url": "https://stockanalysis.com/absi", "evidence_hash": "reopen1", "source_count": 1}

        def fake_llm(keys, prompt, **kw):
            self.assertIn("reopen_catalysts", prompt)
            self.assertIn("ABS-201 完整 PoC（26 周，脱发）", prompt)
            return json.dumps({
                "reopen_catalysts": [
                    {
                        "index": 1,
                        "confidence": "high",
                        "date": "2027-06-30",
                        "label": "2027 Q2",
                        "confirmed": "no",
                        "tier": "关键",
                        "timeNote": "[2026-12-15 Study result] full 26-week results are expected in Q2 2027",
                    }
                ],
                "close_catalysts": [],
                "update_catalysts": [],
                "add_catalysts": [],
                "add_views": [],
            }), "gemini-3-flash-preview"

        with patch.object(desk_bridge, "_today_bj", return_value=today), \
             patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc_with_meta", side_effect=lambda c, k, timeout=8: (json.loads(json.dumps(store[k])), "t1")), \
             patch.object(desk_bridge, "patch_doc", side_effect=lambda c, k, d, **kw: store[k].update(d) or 200), \
             patch.object(desk_state_agent, "gather_official_evidence_bundle", return_value=bundle):
            res = desk_state_agent.reconcile_single_ticker(
                "ABSI", store["ABSI"], "t1", {"ticker": "ABSI"}, {}, {}, ["k1"], fake_llm, today_str=today
            )
        self.assertEqual(res["status"], "ok")
        cat = store["ABSI"]["catalysts"][1]
        self.assertEqual(cat["title"], "ABS-201 完整 PoC（26 周，脱发）")
        self.assertEqual(cat["status"], "待发生")
        self.assertEqual(cat["tier"], "关键")
        self.assertEqual(cat["date"], "2027-06-30")
        self.assertEqual(cat["label"], "2027 Q2")
        self.assertNotIn("outcome", cat)
        self.assertNotIn("grade", cat)
        self.assertIn("9/16 MS大会", cat["timeNote"])
        self.assertIn("2026-12-15 Study result", cat["timeNote"])

    def test_v3_blocks_short_outcome_close_and_routine_conf_tier_promotion(self):
        today = "2026-12-29"
        store = {
            "ABSI": {
                "catalysts": [
                    {"title": "西班牙医保", "owner": "self", "date": "2026-12-31", "status": "待发生", "tier": "观察"},
                    {"title": "J.P. Morgan Healthcare Conference", "owner": "self", "date": "2027-01-13", "status": "待发生", "tier": "观察"},
                ],
                "sources": [], "expect": {"views": []}, "alerts": [],
            }
        }
        bundle = {"evidence_text": "Official", "primary_url": "https://x", "evidence_hash": "g1", "source_count": 1}

        def fake_llm(keys, prompt, **kw):
            return json.dumps({
                "reopen_catalysts": [],
                "close_catalysts": [{"index": 0, "confidence": "high", "grade": "好", "outcome": "已落地"}],
                "update_catalysts": [{"index": 1, "confidence": "high", "date": "2027-01-13", "label": "2027-01-13", "tier": "关键", "timeNote": "JPM"}],
                "add_catalysts": [],
                "add_views": [],
            }), "gemini-3-flash-preview"

        with patch.object(desk_bridge, "_today_bj", return_value=today), \
             patch.object(desk_bridge, "is_enabled", return_value=True), \
             patch.object(desk_bridge, "get_doc_with_meta", side_effect=lambda c, k, timeout=8: (json.loads(json.dumps(store[k])), "t1")), \
             patch.object(desk_bridge, "patch_doc", side_effect=lambda c, k, d, **kw: store[k].update(d) or 200), \
             patch.object(desk_state_agent, "gather_official_evidence_bundle", return_value=bundle):
            desk_state_agent.reconcile_single_ticker(
                "ABSI", store["ABSI"], "t1", {"ticker": "ABSI"}, {}, {}, ["k1"], fake_llm, today_str=today
            )
        self.assertEqual(store["ABSI"]["catalysts"][0]["status"], "待发生")
        self.assertEqual(store["ABSI"]["catalysts"][1]["tier"], "观察")

    def test_gemini_3_flash_preview_timeout_and_fast_503_cooldown_and_retry_keeps_a0_changes(self):
        self.assertEqual(gemini_client._default_timeout("gemini-3-flash-preview", False), 20)
        self.assertEqual(gemini_client._default_timeout("gemini-3-flash-preview", True), 45)

        gemini_client.reset_pool_state()
        called_models = []

        def fake_urlopen(req, timeout=20):
            url = req.full_url
            if "gemini-3-flash-preview" in url:
                called_models.append("gemini-3-flash-preview")
                raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, io.BytesIO(b"busy"))
            called_models.append("gemini-3.5-flash-lite")
            body = json.dumps({"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}).encode("utf-8")
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        try:
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                txt, used = gemini_client.call_gemini(
                    ["k1", "k2"],
                    "ping",
                    expect_json=True,
                    deep_thinking=False,
                    models=["gemini-3-flash-preview", "gemini-3.5-flash-lite"],
                )
            self.assertEqual(txt, "{}")
            self.assertEqual(used, "gemini-3.5-flash-lite")
            # Must fail fast on the FIRST 503 without retrying k2 on gemini-3-flash-preview
            self.assertEqual(called_models, ["gemini-3-flash-preview", "gemini-3.5-flash-lite"])
            self.assertFalse(gemini_client.is_model_available("gemini-3-flash-preview"))
        finally:
            gemini_client.reset_pool_state()

        # Verify retry_needed preserves Step A0 healed changes
        heal_store = {
            "ABSI": {
                "catalysts": [
                    {"title": "ABS-201 完整 PoC（26 周，脱发）", "short": "26 周完整 PoC", "owner": "self", "date": "2027-03-31", "status": "已发生", "outcome": "误关"}
                ],
                "sources": [], "expect": {"views": []}, "alerts": [],
            }
        }
        bundle = {"evidence_text": "Official", "primary_url": "https://x", "evidence_hash": "h_a0", "source_count": 1}
        with patch.object(desk_bridge, "get_doc_with_meta", side_effect=lambda c, k, timeout=8: (json.loads(json.dumps(heal_store[k])), "t1")), \
             patch.object(desk_bridge, "patch_doc", side_effect=lambda c, k, d, **kw: heal_store[k].update(d) or 200), \
             patch.object(desk_state_agent, "gather_official_evidence_bundle", return_value=bundle):
            res = desk_state_agent.reconcile_single_ticker(
                "ABSI", heal_store["ABSI"], "t1", {"ticker": "ABSI"}, {}, {}, ["k1"], lambda *a, **kw: (None, None), today_str="2026-12-29"
            )
        self.assertEqual(res["status"], "retry_needed")
        self.assertTrue(any("恢复误收口远期节点" in c for c in res.get("changes", [])))


if __name__ == "__main__":
    unittest.main()
