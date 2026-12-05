import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import slidecast as d
from tests.helpers import FakeKokoro, options

WORDS = {"dbt": "/dˌibˌitˈi/", "AI": "/ˌAˈI/", "VS Code": "/vˌiˈɛs kˈOd/", "S3": "ˈɛsˌθri"}


class ApplyTest(unittest.TestCase):
    def test_whole_word_and_any_case(self):
        self.assertEqual(d.apply_pronunciations("Run DBT and dbt.", WORDS),
                         "Run [DBT](/dˌibˌitˈi/) and [dbt](/dˌibˌitˈi/).")

    def test_not_inside_another_word(self):
        self.assertEqual(d.apply_pronunciations("OpenAI said hi", WORDS), "OpenAI said hi")
        self.assertEqual(d.apply_pronunciations("dbtx", WORDS), "dbtx")

    def test_punctuation_next_to_the_word(self):
        self.assertEqual(d.apply_pronunciations("(AI), AI!", WORDS),
                         "([AI](/ˌAˈI/)), [AI](/ˌAˈI/)!")

    def test_existing_markup_is_left_alone(self):
        text = "[dbt](/other/) and dbt"
        self.assertEqual(d.apply_pronunciations(text, WORDS),
                         "[dbt](/other/) and [dbt](/dˌibˌitˈi/)")

    def test_longer_entry_wins(self):
        self.assertEqual(d.apply_pronunciations("Open VS Code", WORDS),
                         "Open [VS Code](/vˌiˈɛs kˈOd/)")

    def test_sound_without_slashes_gets_them(self):
        self.assertEqual(d.apply_pronunciations("S3", WORDS), "[S3](/ˈɛsˌθri/)")

    def test_subtitles_show_the_original_spelling(self):
        marked = d.apply_pronunciations("We use DBT here.", WORDS)
        self.assertEqual(d.strip_markup(marked), "We use DBT here.")

    def test_empty_dictionary_changes_nothing(self):
        self.assertEqual(d.apply_pronunciations("dbt", {}), "dbt")
        self.assertEqual(d.apply_pronunciations("dbt", {"": "", "x": " "}), "dbt")


class BuildAudioTest(unittest.TestCase):
    def setUp(self):
        self.kokoro = FakeKokoro()
        patcher = mock.patch.object(d, "synthesize", self.kokoro)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.file = Path(tempfile.mkdtemp()) / "p.json"
        self.file.write_text(json.dumps(WORDS), encoding="utf-8")

    def speak(self, voice):
        deck = [{"n": 1, "label": "", "paragraph": "We use dbt."}]
        return d.build_audio(deck, options(voice=voice, pronunciations=str(self.file)),
                             lambda m: None)

    def test_kokoro_gets_markup_subtitles_do_not(self):
        _, cues, _, _ = self.speak("af_sky")
        self.assertEqual(self.kokoro.calls, ["We use [dbt](/dˌibˌitˈi/)."])
        self.assertEqual(cues[0][2], "We use dbt.")

    def test_not_applied_to_other_languages(self):
        self.speak("ef_dora")
        self.assertEqual(self.kokoro.calls, ["We use dbt."])


class TwoListsTest(unittest.TestCase):
    """Built-in words apply without being shown; the page edits only the user's."""

    def setUp(self):
        folder = Path(tempfile.mkdtemp())
        self.built_in, self.mine = folder / "built-in.json", folder / "mine.json"
        self.built_in.write_text(json.dumps({"dbt": "/built-in/", "AI": "/ai/"}),
                                 encoding="utf-8")
        for name, path in (("PRONUNCIATIONS", self.built_in),
                           ("MY_PRONUNCIATIONS", self.mine)):
            patcher = mock.patch.object(d, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_built_in_words_apply_without_a_list_of_your_own(self):
        self.assertEqual(d.every_pronunciation(self.mine), {"dbt": "/built-in/", "AI": "/ai/"})

    def test_your_word_is_added_and_wins_on_the_same_word(self):
        self.mine.write_text(json.dumps({"dbt": "/mine/", "Kubernetes": "/k/"}),
                             encoding="utf-8")
        words = d.every_pronunciation(self.mine)
        self.assertEqual(words["dbt"], "/mine/")
        self.assertEqual(words["Kubernetes"], "/k/")
        self.assertEqual(words["AI"], "/ai/")

    def test_your_word_wins_whatever_its_case(self):
        self.mine.write_text(json.dumps({"ai": "/mine/"}), encoding="utf-8")
        self.assertEqual(d.apply_pronunciations("AI", d.every_pronunciation(self.mine)),
                         "[AI](/mine/)")

    def test_a_build_uses_both(self):
        self.mine.write_text(json.dumps({"Kubernetes": "/k/"}), encoding="utf-8")
        kokoro = FakeKokoro()
        with mock.patch.object(d, "synthesize", kokoro):
            d.build_audio([{"n": 1, "label": "", "paragraph": "dbt on Kubernetes."}],
                          options(pronunciations=str(self.mine)), lambda m: None)
        self.assertEqual(kokoro.calls, ["[dbt](/built-in/) on [Kubernetes](/k/)."])

    def test_the_page_sees_and_saves_only_your_words(self):
        import threading
        from http.server import ThreadingHTTPServer
        from urllib import request as urlrequest

        import serve
        page = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=page.serve_forever, daemon=True).start()
        self.addCleanup(page.server_close)
        self.addCleanup(page.shutdown)
        url = f"http://127.0.0.1:{page.server_port}/pronunciations"
        with urlrequest.urlopen(url, timeout=10) as answer:
            self.assertEqual(json.loads(answer.read()), {})       # built-ins not shown
        saving = urlrequest.Request(url, method="POST", data=json.dumps(
            {"entries": {"Kubernetes": "/k/"}}).encode("utf-8"))
        with urlrequest.urlopen(saving, timeout=10) as answer:
            answer.read()
        self.assertEqual(json.loads(self.mine.read_text(encoding="utf-8")), {"Kubernetes": "/k/"})
        self.assertEqual(json.loads(self.built_in.read_text(encoding="utf-8")),
                         {"dbt": "/built-in/", "AI": "/ai/"})     # untouched


if __name__ == "__main__":
    unittest.main()
