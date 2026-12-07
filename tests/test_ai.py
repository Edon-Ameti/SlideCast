import json
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ai
import deck_template
import slidecast as d


class FakeService(BaseHTTPRequestHandler):
    """Answers like each provider would, and remembers what it was sent."""
    seen = []
    replies = []          # texts to answer with, in order
    status = 200
    error = {"error": {"message": "invalid x-api-key"}}

    def log_message(self, *args):
        pass

    models = {
        "/v1/models?limit=1000": {"data": [{"id": "claude-opus-5-5"}, {"id": "claude-haiku-5-5"}],
                                  "has_more": False},
        "/v1beta/models?pageSize=1000": {"models": [
            {"name": "models/gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/text-embedding-9", "supportedGenerationMethods": ["embedContent"]}]},
        "/openai/v1/models": {"object": "list", "data": [{"id": "openai/gpt-oss-120b"},
                                                         {"id": "llama-3.3-70b-versatile"}]},
        "/page/models": "<html>a web page, not an API</html>",
    }

    def do_GET(self):
        FakeService.seen.append({"path": self.path, "body": None,
                                 "headers": {k.lower(): v for k, v in self.headers.items()}})
        if FakeService.status != 200:
            out, code = FakeService.error, FakeService.status
        else:
            out, code = FakeService.models.get(self.path, {"error": {"message": "no"}}), 200
        data = out.encode() if isinstance(out, str) else json.dumps(out).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        # Header names are case-insensitive, and urllib sends "X-api-key".
        FakeService.seen.append({"path": self.path, "body": body,
                                 "headers": {k.lower(): v for k, v in self.headers.items()}})
        if FakeService.status != 200:
            out = FakeService.error
            self.send_response(FakeService.status)
        else:
            text = FakeService.replies.pop(0) if FakeService.replies else "OK"
            if self.path.endswith("/v1/messages"):
                out = {"stop_reason": "end_turn",
                       "content": [{"type": "thinking", "thinking": ""},
                                   {"type": "text", "text": text}]}
            elif self.path.endswith("/responses"):
                out = {"status": "completed", "output": [
                    {"type": "reasoning", "summary": []},
                    {"type": "message", "content": [{"type": "output_text", "text": text}]}]}
            elif ":generateContent" in self.path:
                out = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
            else:
                out = {"choices": [{"message": {"content": text}}]}
            self.send_response(200)
        data = json.dumps(out).encode()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ProviderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeService)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeService.seen, FakeService.replies, FakeService.status = [], [], 200
        FakeService.error = {"error": {"message": "invalid x-api-key"}}

    def ask(self, provider, **extra):
        settings = {"provider": provider, "key": "sk-test", "base_url": self.base, **extra}
        return ai.complete(settings, "be brief", "hello")

    def test_claude(self):
        self.assertEqual(self.ask("anthropic"), "OK")
        sent = FakeService.seen[0]
        self.assertEqual(sent["path"], "/v1/messages")
        self.assertEqual(sent["headers"]["x-api-key"], "sk-test")
        self.assertEqual(sent["headers"]["anthropic-version"], "2026-10-21")
        self.assertEqual(sent["body"]["model"], "claude-opus-5-5")
        self.assertEqual(sent["body"]["system"], "be brief")
        self.assertEqual(sent["body"]["messages"], [{"role": "user", "content": "hello"}])
        self.assertEqual(sent["body"]["fallbacks"], "default")
        self.assertNotIn("temperature", sent["body"])

    def test_claude_fable_5_2_takes_the_fallback(self):
        self.ask("anthropic", model="claude-fable-5-2")
        self.assertEqual(FakeService.seen[0]["body"]["fallbacks"], "default")

    def test_default_models_are_current(self):
        # gpt-6-astra never existed and gemini-4-argon is retired on 2026-12-15.
        self.assertEqual(ai.PROVIDERS["openai"]["model"], "gpt-6.2-astra")
        self.assertEqual(ai.PROVIDERS["gemini"]["model"], "gemini-4-hydrogen")

    def test_claude_model_without_fallback(self):
        self.ask("anthropic", model="claude-haiku-5-5")
        sent = FakeService.seen[0]
        self.assertNotIn("fallbacks", sent["body"])
        self.assertNotIn("anthropic-beta", sent["headers"])

    def test_openai(self):
        self.assertEqual(self.ask("openai"), "OK")
        sent = FakeService.seen[0]
        self.assertEqual(sent["path"], "/responses")
        self.assertEqual(sent["headers"]["authorization"], "Bearer sk-test")
        self.assertEqual(sent["body"]["model"], "gpt-6.2-astra")
        self.assertEqual(sent["body"]["instructions"], "be brief")
        self.assertEqual(sent["body"]["input"], "hello")
        self.assertEqual(sent["body"]["max_output_tokens"], ai.MAX_OUTPUT_TOKENS)

    def test_compatible_keeps_the_chat_format(self):
        settings = {"provider": "compatible", "key": "gsk-test", "model": "openai/gpt-oss-120b",
                    "base_url": self.base + "/openai/v1"}
        self.assertEqual(ai.complete(settings, "be brief", "hello"), "OK")
        sent = FakeService.seen[0]
        self.assertEqual(sent["path"], "/openai/v1/chat/completions")
        self.assertEqual(sent["headers"]["authorization"], "Bearer gsk-test")
        self.assertEqual(sent["body"]["messages"][0], {"role": "system", "content": "be brief"})

    def test_gemini(self):
        self.assertEqual(self.ask("gemini", model="gemini-test"), "OK")
        sent = FakeService.seen[0]
        self.assertEqual(sent["path"], "/v1beta/models/gemini-test:generateContent")
        self.assertEqual(sent["headers"]["x-goog-api-key"], "sk-test")
        self.assertEqual(sent["body"]["systemInstruction"]["parts"][0]["text"], "be brief")
        self.assertEqual(sent["body"]["generationConfig"],
                         {"maxOutputTokens": ai.MAX_OUTPUT_TOKENS})

    def test_requests_name_slidecast(self):
        # Groq blocks Python's default "Python-urllib" User-Agent outright.
        self.ask("compatible", model="llama3")
        self.assertEqual(FakeService.seen[0]["headers"]["user-agent"], "SlideCast")

    def test_compatible_without_a_key(self):
        settings = {"provider": "compatible", "key": "", "model": "llama3",
                    "base_url": self.base + "/v1"}
        self.assertEqual(ai.complete(settings, "s", "p"), "OK")
        sent = FakeService.seen[0]
        self.assertEqual(sent["path"], "/v1/chat/completions")
        self.assertNotIn("authorization", sent["headers"])

    def test_missing_key_is_explained(self):
        with self.assertRaises(ai.AIError) as caught:
            ai.complete({"provider": "openai", "key": ""}, "s", "p")
        self.assertIn("API key", str(caught.exception))

    def test_service_error_is_shown_without_the_key(self):
        FakeService.status = 401
        with self.assertRaises(ai.AIError) as caught:
            self.ask("anthropic")
        self.assertIn("invalid x-api-key", str(caught.exception))
        self.assertNotIn("sk-test", str(caught.exception))

    def test_claude_model_list(self):
        models = ai.list_models({"provider": "anthropic", "key": "sk-test", "base_url": self.base})
        self.assertEqual(models, ["claude-haiku-5-5", "claude-opus-5-5"])
        self.assertEqual(FakeService.seen[0]["headers"]["x-api-key"], "sk-test")
        self.assertEqual(FakeService.seen[0]["headers"]["anthropic-version"], "2026-10-21")

    def test_gemini_model_list_keeps_only_text_models(self):
        models = ai.list_models({"provider": "gemini", "key": "g-test", "base_url": self.base})
        self.assertEqual(models, ["gemini-4-hydrogen"])
        self.assertEqual(FakeService.seen[0]["headers"]["x-goog-api-key"], "g-test")

    def test_groq_model_list(self):
        models = ai.list_models({"provider": "compatible", "key": "gsk-test",
                                 "base_url": self.base + "/openai/v1"})
        self.assertEqual(models, ["llama-3.3-70b-versatile", "openai/gpt-oss-120b"])
        self.assertEqual(FakeService.seen[0]["headers"]["authorization"], "Bearer gsk-test")
        self.assertEqual(FakeService.seen[0]["headers"]["user-agent"], "SlideCast")

    def test_model_list_with_a_wrong_key_is_explained(self):
        FakeService.status = 401
        with self.assertRaises(ai.AIError) as caught:
            ai.list_models({"provider": "anthropic", "key": "sk-test", "base_url": self.base})
        self.assertIn("did not accept the API key", str(caught.exception))

    def ask_page(self, settings):
        import serve
        from urllib import request as urlrequest
        page = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=page.serve_forever, daemon=True).start()
        self.addCleanup(page.server_close)
        self.addCleanup(page.shutdown)
        with urlrequest.urlopen(urlrequest.Request(
                f"http://127.0.0.1:{page.server_port}/ai/test",
                data=json.dumps({"ai": settings}).encode()), timeout=10) as answer:
            return json.loads(answer.read())

    def test_key_test_without_a_model_asks_to_pick_one(self):
        result = self.ask_page({"provider": "compatible", "key": "gsk-test", "model": "",
                                "base_url": self.base + "/openai/v1"})
        self.assertEqual(result, {"ok": True, "pick": True,
                                  "models": ["llama-3.3-70b-versatile", "openai/gpt-oss-120b"]})
        self.assertEqual([s["path"] for s in FakeService.seen], ["/openai/v1/models"])

    def test_key_test_still_lists_models_when_the_model_is_wrong(self):
        from unittest import mock
        settings = {"provider": "compatible", "key": "gsk-test", "model": "gone-model",
                    "base_url": self.base + "/openai/v1"}
        with mock.patch.object(ai, "complete",
                               side_effect=ai.AIError("does not know that model")):
            result = self.ask_page(settings)
        self.assertFalse(result["ok"])
        self.assertIn("does not know that model", result["error"])
        self.assertEqual(result["models"], ["llama-3.3-70b-versatile", "openai/gpt-oss-120b"])

    def error_for(self, status, error, provider="anthropic"):
        FakeService.status, FakeService.error = status, error
        with self.assertRaises(ai.AIError) as caught:
            self.ask(provider, model="some-model")
        return str(caught.exception)

    def test_wrong_key_is_explained(self):
        self.assertIn("did not accept the API key", self.error_for(
            401, {"type": "error", "error": {"type": "authentication_error",
                                             "message": "invalid x-api-key"}}))
        # Gemini answers a wrong key with a 400.
        self.assertIn("did not accept the API key", self.error_for(
            400, {"error": {"code": 400, "message": "API key not valid. Please pass a valid "
                            "API key.", "status": "INVALID_ARGUMENT"}}, "gemini"))

    def test_no_credit_is_explained(self):
        self.assertIn("no credit left", self.error_for(
            402, {"type": "error", "error": {"type": "billing_error",
                                             "message": "Payment required"}}))
        # OpenAI says it with a 429, and only the code tells it from a rate limit.
        self.assertIn("no credit left", self.error_for(
            429, {"error": {"message": "You exceeded your current quota.",
                            "code": "credit_balance_exhausted"}}, "openai"))

    def test_rate_limit_is_explained(self):
        message = self.error_for(429, {"error": {"message": "Rate limit reached for model "
                                                 "openai/gpt-oss-120b"}}, "compatible")
        self.assertIn("Wait a minute", message)
        self.assertIn("Rate limit reached", message)

    def test_rate_limit_that_links_to_billing_is_still_a_rate_limit(self):
        message = self.error_for(429, {"error": {"message": "Rate limit reached on tokens per "
                                 "minute. Upgrade at https://console.groq.com/settings/billing",
                                 "code": "rate_limit_exceeded"}}, "compatible")
        self.assertIn("Wait a minute", message)
        self.assertNotIn("no credit", message)

    def test_error_as_a_list_is_read(self):
        message = self.error_for(400, [{"error": {"code": 400, "message": "Bad thing"}}],
                                 "gemini")
        self.assertIn("Bad thing", message)

    def test_unknown_model_is_explained(self):
        self.assertIn("does not know that model", self.error_for(
            404, {"type": "error", "error": {"type": "not_found_error",
                                             "message": "model: some-model"}}))

    def test_too_much_text_is_explained(self):
        self.assertIn("more text than", self.error_for(
            413, {"error": {"message": "Request too large"}}, "compatible"))

    def test_an_address_that_is_not_an_api_is_explained(self):
        with self.assertRaises(ai.AIError) as caught:
            ai.list_models({"provider": "compatible", "key": "", "base_url": self.base + "/page"})
        self.assertIn("Check the address", str(caught.exception))

    def test_other_errors_keep_the_status(self):
        self.assertIn("HTTP 500", self.error_for(500, {"error": {"message": "boom"}}))

    def test_bad_answer_is_retried_once(self):
        FakeService.replies = ["not json at all", json.dumps({"ok": 1})]
        data = ai.ask_json({"provider": "openai", "key": "k", "base_url": self.base},
                           "s", "p", lambda x: None)
        self.assertEqual(data, {"ok": 1})
        self.assertEqual(len(FakeService.seen), 2)
        self.assertIn("could not be used", FakeService.seen[1]["body"]["input"])

    def test_two_bad_answers_give_up(self):
        FakeService.replies = ["nope", "still nope"]
        with self.assertRaises(ai.AIError):
            ai.ask_json({"provider": "openai", "key": "k", "base_url": self.base},
                        "s", "p", lambda x: None)


class CostEstimateTest(unittest.TestCase):
    """What Generate everything shows before it spends anything."""

    def estimate(self, provider="anthropic", model="", base="", slides=6, **extra):
        return ai.estimate_cost({"provider": provider, "model": model, "base_url": base},
                                "Why local-first apps are coming back", slides, **extra)

    def test_known_model_gets_a_dollar_range_that_matches_its_tokens(self):
        cost = self.estimate()
        self.assertEqual(cost["model"], "claude-opus-5-5")
        price_in, price_out = ai.PRICES["claude-opus-5-5"]
        for case in ("usual", "most"):
            tokens = cost["tokens"][case]
            self.assertAlmostEqual(cost["usd"][case], (tokens["in"] * price_in
                                                       + tokens["out"] * price_out) / 1e6)
        self.assertLess(cost["usd"]["usual"], cost["usd"]["most"])
        self.assertIn("pricing", cost["pricing_url"])

    def test_at_most_is_a_ceiling_only_where_answers_are_capped(self):
        self.assertTrue(self.estimate()["capped"])
        self.assertTrue(self.estimate("gemini")["capped"])
        self.assertFalse(self.estimate("compatible", "openai/gpt-oss-120b",
                                       "https://api.groq.com/openai/v1")["capped"])

    def test_unknown_model_gets_tokens_but_no_price(self):
        cost = self.estimate("compatible", "llama3.3", "http://localhost:11434/v1")
        self.assertIsNone(cost["usd"])
        self.assertGreater(cost["tokens"]["usual"]["out"], 0)

    def test_more_slides_cost_more(self):
        self.assertLess(self.estimate(slides=3)["usd"]["usual"],
                        self.estimate(slides=12)["usd"]["usual"])

    def test_translation_adds_its_calls(self):
        plain = self.estimate()
        voice = self.estimate(translate=True)
        both = self.estimate(translate=True, translate_slides=True)
        self.assertEqual([len(c["steps"]) for c in (plain, voice, both)], [1, 2, 3])
        self.assertLess(plain["usd"]["most"], voice["usd"]["most"])
        self.assertLess(voice["usd"]["most"], both["usd"]["most"])

    def test_groq_prices_apply_only_at_groq(self):
        groq = self.estimate("compatible", "openai/gpt-oss-120b",
                             "https://api.groq.com/openai/v1")
        self.assertIsNotNone(groq["usd"])
        elsewhere = self.estimate("compatible", "openai/gpt-oss-120b",
                                  "https://openrouter.ai/api/v1")
        self.assertIsNone(elsewhere["usd"])

    def test_every_default_model_has_a_price(self):
        for provider, info in ai.PROVIDERS.items():
            if info["model"]:
                self.assertIn(info["model"], ai.PRICES, provider)

    def test_the_page_gets_the_estimate_without_a_key_or_an_ai_call(self):
        import serve
        from urllib import request as urlrequest
        page = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=page.serve_forever, daemon=True).start()
        self.addCleanup(page.server_close)
        self.addCleanup(page.shutdown)
        # slides arrives as null when the box is empty: the usual 6 are counted.
        body = {"ai": {"provider": "openai", "model": "gpt-6.2-sol"},
                "topic": "local first", "slides": None, "translate": True}
        from unittest import mock
        with mock.patch.object(ai, "_request_json") as service:
            with urlrequest.urlopen(urlrequest.Request(
                    f"http://127.0.0.1:{page.server_port}/ai/estimate",
                    data=json.dumps(body).encode()), timeout=10) as answer:
                cost = json.loads(answer.read())
        self.assertEqual(cost["model"], "gpt-6.2-sol")
        self.assertEqual(len(cost["steps"]), 2)
        self.assertEqual(cost["prices_checked"], ai.PRICES_CHECKED)
        service.assert_not_called()


DECK = {"title": "Local first", "slides": [
    {"label": "Hook", "kind": "title", "heading": "Local-first is back",
     "subheading": "Three reasons", "narration": "Apps are moving home. Here is why."},
    {"label": "Why", "kind": "bullets", "heading": "Why it matters", "subheading": "",
     "bullets": ["Speed", "Privacy & control"],
     "narration": "Two things stand out. [show] First, speed. [show] Second, privacy."},
    {"label": "End", "kind": "statement", "heading": "Your data, your device",
     "subheading": "", "narration": "That is the case for local-first."}]}


class DeckTest(unittest.TestCase):
    def test_json_with_fences_and_chatter(self):
        self.assertEqual(ai.parse_json('Sure!\n```json\n{"a": [1]}\n```'), {"a": [1]})

    def test_good_deck_passes(self):
        self.assertIsNone(ai.deck_problem(DECK, 3))

    def test_problems_are_named(self):
        self.assertIn("2 were asked for", ai.deck_problem(DECK, 2))
        broken = json.loads(json.dumps(DECK))
        broken["slides"][1]["narration"] = "No markers here."
        self.assertIn("2 bullets but 0 [show]", ai.deck_problem(broken, 3))

    def test_rendered_deck_works_with_the_renderer(self):
        html = deck_template.render_deck(DECK)
        self.assertEqual(d.count_slides(html), 3)
        self.assertIn("let currentSlide = 0;", html)
        self.assertIn('data-step="2"', html)
        self.assertIn("Privacy &amp; control", html)

    def test_rendered_script_parses_with_its_steps(self):
        import tempfile
        from pathlib import Path
        path = Path(tempfile.mkdtemp()) / "s.txt"
        path.write_text(deck_template.render_script(DECK), encoding="utf-8")
        slides = d.parse_script(path)
        self.assertEqual([s["label"] for s in slides], ["Hook", "Why", "End"])
        self.assertEqual(slides[1]["steps"], [1, 2])
        self.assertNotIn("[show]", slides[1]["paragraph"])


if __name__ == "__main__":
    unittest.main()
