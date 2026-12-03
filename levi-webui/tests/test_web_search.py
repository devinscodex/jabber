import base64, os, re as _re, subprocess, sys, unittest, urllib.parse
from pathlib import Path

HERE = Path(__file__).parent
FX = HERE / "fixtures_web_search"
G = {"base64": base64, "_re": _re, "subprocess": subprocess, "urllib": urllib,
     "OBSCURA_BIN": Path(sys.executable), "Path": Path, "__file__": str(HERE.parent / "tools.py"), "_log_read": lambda *a, **k: None}
_src = (HERE.parent / "tools.py").read_text(encoding="utf-8")
_a = _src.index("# ---- web_search v2")
_b = _src.index("# MEG/Leviathan instance")
exec(compile(_src[_a:_b], "tools.py:web_search_v2", "exec"), G)


def fx(name):
    return (FX / name).read_text(encoding="utf-8")


class Parse(unittest.TestCase):
    def test_ddg_ok(self):
        r = G["_parse_ddg_html"](fx("ddg_ok.html"))
        self.assertGreaterEqual(len(r), 8)
        for x in r:
            self.assertTrue(x["url"].startswith("http"))
            self.assertNotIn("duckduckgo.com", x["url"])
            self.assertTrue(x["title"])
        self.assertIn("london-electronics.com", r[0]["url"])
        self.assertNotIn("<b>", r[0]["snippet"])

    def test_ddg_challenge_has_no_results_and_is_detected(self):
        raw = fx("ddg_challenge.html")
        self.assertEqual(G["_parse_ddg_html"](raw), [])
        self.assertTrue(G["_CHALLENGE_RE"].search(raw))

    def test_ddg_genuine_no_results_is_not_a_challenge(self):
        raw = fx("ddg_noresults.html")
        self.assertEqual(G["_parse_ddg_html"](raw), [])
        self.assertIsNone(G["_CHALLENGE_RE"].search(raw))

    def test_ddg_ok_is_not_flagged_as_challenge(self):
        self.assertIsNone(G["_CHALLENGE_RE"].search(fx("ddg_ok.html")))

    def test_bing(self):
        for f in ("bing_ok.html", "bing_sage.html"):
            r = G["_parse_bing_html"](fx(f))
            self.assertGreaterEqual(len(r), 2, f)
            for x in r:
                self.assertTrue(x["url"].startswith("http"), x)
                self.assertNotIn("bing.com/ck", x["url"])
                self.assertTrue(x["title"])

    def test_relevance_flags_unrelated_results(self):
        q = "London Electronics Fusion modbus large digit display"
        self.assertLess(G["_relevance"](q, G["_parse_bing_html"](fx("bing_ok.html"))), 0.4)
        self.assertGreaterEqual(G["_relevance"](q, G["_parse_ddg_html"](fx("ddg_ok.html"))), 0.4)
        self.assertEqual(G["_relevance"]("the and", [{"title": "x", "snippet": "", "url": "u"}]), 1.0)

    def test_low_relevance_surfaces_in_result(self):
        self.stub = None
        G["_search_cache"].clear()
        G["_search_fetch"] = lambda url: (fx("bing_ok.html"), "")
        G["_SEARCH_MIN_GAP_S"] = 0
        r = G["web_search"]("m", "London Electronics Fusion modbus large digit display", 5)
        self.assertTrue(r.get("low_relevance"))
        self.assertIn("WARNING", r["note"])

    def test_bad_schemes_rejected(self):
        c = G["_clean_result_url"]
        for bad in ("javascript:alert(1)", "data:text/html,x", "//evil.com", "ftp://x.com/a", "", "http://"):
            self.assertEqual(c(bad), "", bad)
        self.assertEqual(c("https://a.com/x?y=1"), "https://a.com/x?y=1")

    def test_bing_redirect_garbage(self):
        f = G["_bing_real_url"]
        self.assertEqual(f("https://www.bing.com/ck/a?u=a1!!!notbase64"), "")
        self.assertEqual(f("https://www.bing.com/ck/a?u=zzzz"), "")
        js = base64.urlsafe_b64encode(b"javascript:alert(1)").decode().rstrip("=")
        self.assertEqual(f("https://www.bing.com/ck/a?u=a1" + js), "")

    def test_simplify(self):
        s = G["_simplify_query"]
        self.assertEqual(s('"Sage 100" "Validation Utility" menu OR path site:sage.com'), "Sage 100 Validation Utility menu path site:sage.com")
        self.assertEqual(s("site:sage.com validation"), "site:sage.com validation")
        self.assertEqual(s("plain words"), "plain words")


class Chain(unittest.TestCase):
    def setUp(self):
        G["_search_cache"].clear()
        self.calls = []

    def stub(self, mapping):
        def fetch(url):
            self.calls.append(url)
            for k, v in mapping.items():
                if k in url:
                    return (v, "") if not v.startswith("ERR:") else ("", v[4:])
            return "", "no stub"
        G["_search_fetch"] = fetch
        G["_SEARCH_MIN_GAP_S"] = 0

    Q = '"Sage 100" "Validation Utility" menu path'

    def test_fallback_to_bing_marks_degraded(self):
        self.stub({"duckduckgo.com": fx("ddg_challenge.html"), "bing.com": fx("bing_sage.html")})
        r = G["web_search"]("m", self.Q, 5)
        self.assertEqual(r["engine"], "bing")
        self.assertTrue(r["degraded"])
        self.assertGreaterEqual(len(r["results"]), 2)
        self.assertEqual([x["n"] for x in r["results"]], list(range(1, len(r["results"]) + 1)))
        self.assertEqual(len(self.calls), 3)
        self.assertIn("Bing", r["note"])

    def test_noresults_page_also_falls_through_to_bing(self):
        self.stub({"duckduckgo.com": fx("ddg_noresults.html"), "bing.com": fx("bing_sage.html")})
        r = G["web_search"]("m", self.Q, 5)
        self.assertEqual(r["engine"], "bing")

    def test_engine_status_labels(self):
        self.stub({"duckduckgo.com": fx("ddg_challenge.html")})
        self.assertEqual(G["_search_engine_run"]("ddg", "x")[1], "blocked")
        self.stub({"duckduckgo.com": fx("ddg_noresults.html")})
        self.assertEqual(G["_search_engine_run"]("ddg", "x")[1], "empty")
        self.stub({"duckduckgo.com": "ERR:timed out"})
        self.assertEqual(G["_search_engine_run"]("ddg", "x")[1], "error:timed out")

    def test_simplified_ddg_note_names_query(self):
        def fetch(url):
            self.calls.append(url)
            if "duckduckgo" in url and "%22" in url:
                return fx("ddg_challenge.html"), ""
            return fx("ddg_ok.html"), ""
        G["_search_fetch"] = fetch
        G["_SEARCH_MIN_GAP_S"] = 0
        r = G["web_search"]("m", self.Q, 3)
        self.assertEqual(r["engine"], "duckduckgo")
        self.assertTrue(r["degraded"])
        self.assertEqual(r["query_used"], 'Sage 100 Validation Utility menu path')
        self.assertIn("simplified", r["note"])
        self.assertEqual(len(r["results"]), 3)

    def test_all_blocked_is_error_not_empty(self):
        self.stub({"duckduckgo.com": fx("ddg_challenge.html"), "bing.com": "<html>blocked bots use DuckDuckGo too</html>"})
        r = G["web_search"]("m", self.Q, 5)
        self.assertTrue(r.get("blocked"))
        self.assertIn("error", r)
        self.assertNotIn("results", r)
        self.assertIn("do NOT present", r["error"])

    def test_all_fetch_errors_is_error(self):
        self.stub({"duckduckgo.com": "ERR:timed out", "bing.com": "ERR:timed out"})
        r = G["web_search"]("m", "plain query", 5)
        self.assertTrue(r.get("blocked"))
        self.assertEqual(len(self.calls), 2)  # plain query: no simplified retry

    def test_genuine_empty(self):
        self.stub({"duckduckgo.com": "<html>No results.</html>", "bing.com": "<html>No results.</html>"})
        r = G["web_search"]("m", "zzqxv unlikelyterm", 5)
        self.assertEqual(r["results"], [])
        self.assertNotIn("blocked", r)

    def test_cache_hit_skips_fetch(self):
        self.stub({"duckduckgo.com": fx("ddg_ok.html")})
        a = G["web_search"]("m", "plain query", 5)
        n = len(self.calls)
        b = G["web_search"]("m", "Plain Query", 5)
        self.assertEqual(len(self.calls), n)
        self.assertEqual(a["results"], b["results"])
        b["results"].clear()
        self.assertTrue(G["web_search"]("m", "plain query", 5)["results"])

    def test_blocklist_refuses_without_fetching(self):
        import tempfile
        d = tempfile.mkdtemp()
        bl = Path(d) / "bl.txt"
        bl.write_text("# internal\nAcmeCorp\n\nproject falcon\n")
        G["_SEARCH_BLOCKLIST_PATH"] = bl
        G["_blocklist_cache"][:] = [None, ()]
        self.stub({"duckduckgo.com": fx("ddg_ok.html")})
        r = G["web_search"]("m", "AcmeCORP invoice problem", 5)
        self.assertTrue(r.get("restricted"))
        self.assertEqual(self.calls, [])
        self.assertTrue(G["web_search"]("m", "the Project Falcon status", 5).get("restricted"))
        self.assertNotIn("restricted", G["web_search"]("m", "plain public query", 5))
        G["_SEARCH_BLOCKLIST_PATH"] = Path(d) / "missing.txt"
        G["_blocklist_cache"][:] = [None, ()]
        self.assertNotIn("restricted", G["web_search"]("m", "AcmeCorp", 5))

    def test_clamps_and_empty_query(self):
        self.stub({"duckduckgo.com": fx("ddg_ok.html")})
        self.assertLessEqual(len(G["web_search"]("m", "q1", 99)["results"]), 10)
        self.assertEqual(len(G["web_search"]("m", "q2", 0)["results"]), 5)
        self.assertIn("error", G["web_search"]("m", "   ", 5))


if __name__ == "__main__":
    unittest.main(verbosity=2)
