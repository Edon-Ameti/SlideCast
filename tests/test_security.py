import base64
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib import error as urlerror
from urllib import request as urlrequest

import serve
import slidecast as d
import watch


class OnlyOurOwnPageTest(unittest.TestCase):
    """Other web pages, decks being rendered and rebinding tricks are refused."""

    def setUp(self):
        work = Path(tempfile.mkdtemp())
        patcher = mock.patch.multiple(serve, WORK=work, SESSION=work / "session.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.page = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=self.page.serve_forever, daemon=True).start()
        self.addCleanup(self.page.server_close)
        self.addCleanup(self.page.shutdown)
        self.port = self.page.server_port

    def ask(self, method="POST", **headers):
        req = urlrequest.Request(f"http://127.0.0.1:{self.port}/session", method=method,
                                 data=b'{"a": 1}' if method == "POST" else None,
                                 headers=headers)
        try:
            with urlrequest.urlopen(req, timeout=10) as answer:
                return answer.status
        except urlerror.HTTPError as exc:
            exc.close()
            return exc.code

    def test_another_website_is_refused(self):
        self.assertEqual(self.ask(Origin="https://evil.example"), 403)
        self.assertFalse(serve.SESSION.exists())

    def test_a_deck_being_rendered_is_refused(self):
        self.assertEqual(self.ask(Origin="null"), 403)

    def test_a_foreign_host_name_is_refused(self):
        self.assertEqual(self.ask("GET", Host="evil.example:8770"), 403)

    def test_our_own_page_works(self):
        self.assertEqual(self.ask(Origin=f"http://localhost:{self.port}",
                                  Host=f"localhost:{self.port}"), 200)
        self.assertEqual(self.ask(Origin=f"http://127.0.0.1:{self.port}"), 200)

    def test_a_program_on_this_computer_works(self):
        self.assertEqual(self.ask(), 200)          # no Origin at all


class PlainFileNameTest(unittest.TestCase):
    def test_nothing_can_leave_the_folder(self):
        cases = {"D:probe.txt": "D_probe.txt", "C:serve.py": "C_serve.py",
                 "..": "fallback", "a/b\\c.mp3": "c.mp3", "C:\\x\\..\\evil.bat": "evil.bat",
                 "song.mp3:hidden": "song.mp3_hidden", "NUL.mp3": "_NUL.mp3", "": "fallback",
                 "My Song.mp3": "My Song.mp3"}
        for given, expected in cases.items():
            self.assertEqual(serve.plain_file_name(given, "fallback"), expected, given)

    def test_a_music_upload_stays_in_the_music_folder(self):
        work = Path(tempfile.mkdtemp())
        with mock.patch.multiple(serve, WORK=work, MUSIC=work / "music"):
            page = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
            threading.Thread(target=page.serve_forever, daemon=True).start()
            try:
                body = {"name": "D:slidecast-test.txt",
                        "data": base64.b64encode(b"x").decode()}
                urlrequest.urlopen(urlrequest.Request(
                    f"http://127.0.0.1:{page.server_port}/music",
                    data=json.dumps(body).encode(), method="POST"), timeout=10).read()
            finally:
                page.shutdown()
                page.server_close()
            self.assertEqual([f.name for f in (work / "music").iterdir()],
                             ["D_slidecast-test.txt"])
        self.assertFalse(Path("D:/slidecast-test.txt").exists())


class NoProgramsFromOutsideTest(unittest.TestCase):
    def test_a_build_ignores_an_ffmpeg_named_in_the_request(self):
        work = Path(tempfile.mkdtemp())
        seen = {}
        audio = (b"\0\0" * 2400, [(0.0, 0.1, "Hi.")], [0.1], 0.1)
        with mock.patch.multiple(serve, WORK=work, RESULT=work / "result.json"), \
                mock.patch.object(serve.kokoro, "ensure", return_value={"ok": True}), \
                mock.patch.object(serve, "cached_voice", return_value=audio), \
                mock.patch.object(d, "run", side_effect=lambda opts, log, audio:
                                  seen.setdefault("ffmpeg", opts.ffmpeg) and {}):
            serve.reset_job()
            serve.job({"deck": "<section class='slide'></section>", "script": "Slide 1\nHi.\n",
                       "options": {"ffmpeg": "C:/evil.bat"}})
        self.assertEqual(seen["ffmpeg"], "ffmpeg")

    def test_a_drop_folder_cannot_pick_programs(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "deck.html").write_text("x")
        (folder / "voiceover.txt").write_text("Slide 1\nHi.")
        for setting in ("ffmpeg", "chrome"):
            (folder / "settings.json").write_text(json.dumps({setting: "C:/evil.exe"}))
            with self.assertRaises(ValueError):
                watch.options_for(folder, folder / "deck.html", folder / "voiceover.txt")


if __name__ == "__main__":
    unittest.main()
