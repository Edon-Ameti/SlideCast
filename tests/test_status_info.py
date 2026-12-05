import json
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib import request as urlrequest

import kokoro_docker as kokoro
import serve


class FakePull:
    """Stands in for `docker pull`, printing what Docker prints outside a terminal."""

    def __init__(self, lines, returncode=0):
        self.stdout = iter(line + "\n" for line in lines)
        self.returncode = returncode

    def wait(self):
        return self.returncode

    def kill(self):
        pass


PULL_LINES = [
    "latest: Pulling from sensejworld/kokorotts",
    "aaa: Already exists",
    "bbb: Pulling fs layer",
    "ccc: Pulling fs layer",
    "bbb: Downloading",
    "bbb: Download complete",
    "bbb: Pull complete",
    "ccc: Pull complete",
    "ddd: Download complete",          # the image's config file, not a layer
    "Digest: sha256:123",
    "Status: Downloaded newer image for sensejworld/kokorotts:latest",
]


class VoiceEngineStatusTest(unittest.TestCase):
    """What the voice panel is told in each situation. Docker is faked, so
    these never touch the real one."""

    def setUp(self):
        self.addCleanup(setattr, kokoro, "starting", None)
        self.addCleanup(setattr, kokoro, "_found", None)
        for name, value in (("api_alive", False), ("discover", None)):
            patcher = mock.patch.object(kokoro, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def status(self, **fakes):
        with mock.patch.multiple(kokoro, **{name: mock.Mock(return_value=value)
                                            for name, value in fakes.items()}):
            return kokoro.status()

    def test_docker_not_installed(self):
        s = self.status(docker_alive=False, docker_installed=False, desktop_running=False)
        self.assertFalse(s["installed"])
        self.assertIn("docker.com", s["download"])
        self.assertFalse(s["desktop_starting"])

    def test_docker_closed(self):
        s = self.status(docker_alive=False, docker_installed=True, desktop_running=False)
        self.assertTrue(s["installed"])
        self.assertFalse(s["desktop_starting"])

    def test_docker_desktop_still_coming_up(self):
        s = self.status(docker_alive=False, docker_installed=True, desktop_running=True)
        self.assertTrue(s["desktop_starting"])

    def test_kokoro_not_downloaded(self):
        s = self.status(docker_alive=True, container_state="missing", image_present=False)
        self.assertEqual(s["container"], "missing")
        self.assertFalse(s["image"])

    def test_kokoro_downloaded_but_no_container(self):
        s = self.status(docker_alive=True, container_state="missing", image_present=True)
        self.assertTrue(s["image"])

    def test_a_start_under_way_is_shown_without_asking_docker(self):
        kokoro.starting = {"step": "download", "message": "Downloading Kokoro: 1 of 4 parts done",
                           "done": 1, "total": 4}
        with mock.patch.object(kokoro, "docker_alive") as docker_alive:
            s = kokoro.status()
        docker_alive.assert_not_called()
        self.assertEqual(s["starting"]["done"], 1)
        self.assertFalse(s["api"])

    def test_ready(self):
        with mock.patch.object(kokoro, "api_alive", return_value=True):
            s = kokoro.status()
        self.assertTrue(s["api"])
        self.assertNotIn("starting", s)


class DownloadProgressTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, kokoro, "starting", None)
        self.lines = []

    def pull(self, fake):
        with mock.patch.object(kokoro.subprocess, "Popen", return_value=fake):
            return kokoro.pull_image(self.lines.append)

    def test_counts_parts_as_they_finish(self):
        self.assertIsNone(self.pull(FakePull(PULL_LINES)))
        self.assertEqual(self.lines, [
            "Downloading Kokoro. This happens once and takes a while",
            "Downloading Kokoro: 1 of 1 parts done",
            "Downloading Kokoro: 2 of 3 parts done",
            "Downloading Kokoro: 3 of 3 parts done",
        ])
        self.assertEqual((kokoro.starting["done"], kokoro.starting["total"]), (3, 3))

    def test_a_download_that_takes_too_long_says_so(self):
        with mock.patch.object(kokoro.subprocess, "Popen", return_value=SlowPull()):
            error = kokoro.pull_image(self.lines.append, timeout=0.05)
        self.assertIn("took longer than", error)

    def test_a_failed_download_says_why(self):
        error = self.pull(FakePull(["Error response from daemon: no space left on device"], 1))
        self.assertIn("no space left on device", error)


class SlowPull(FakePull):
    """A pull that is still going when the time limit runs out."""

    def __init__(self):
        super().__init__([], returncode=-9)
        self.stdout = self.lines_after_a_while()

    def lines_after_a_while(self):
        time.sleep(0.3)
        yield from ()


class StartingKokoroTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, kokoro, "_found", None)
        self.lines = []

    def test_downloads_first_when_the_image_is_missing(self):
        calls = []
        with mock.patch.multiple(
                kokoro, api_alive=mock.Mock(side_effect=[False, True]),
                docker_alive=mock.Mock(return_value=True), discover=mock.Mock(return_value=None),
                container_state=mock.Mock(return_value="missing"),
                image_present=mock.Mock(return_value=False),
                pull_image=mock.Mock(side_effect=lambda log: calls.append("pull")),
                _docker=mock.Mock(side_effect=lambda *a, **k: calls.append(a[0])
                                  or mock.Mock(returncode=0))):
            result = kokoro.ensure(self.lines.append)
        self.assertTrue(result["ok"])
        self.assertEqual(calls, ["pull", "run"])
        self.assertIsNone(kokoro.starting)        # nothing left showing once it is up

    def test_skips_the_download_when_the_image_is_there(self):
        with mock.patch.multiple(
                kokoro, api_alive=mock.Mock(side_effect=[False, True]),
                docker_alive=mock.Mock(return_value=True), discover=mock.Mock(return_value=None),
                container_state=mock.Mock(return_value="missing"),
                image_present=mock.Mock(return_value=True), pull_image=mock.Mock(),
                _docker=mock.Mock(return_value=mock.Mock(returncode=0))):
            kokoro.ensure(self.lines.append)
            kokoro.pull_image.assert_not_called()

    def test_a_build_waits_for_a_start_already_under_way(self):
        # The first download holds the lock; a build that comes in meanwhile
        # should wait for it, not fail.
        kokoro._gate.acquire()
        answers = []
        with mock.patch.object(kokoro, "api_alive", side_effect=[False, True]):
            waiting = threading.Thread(target=lambda: answers.append(
                kokoro.ensure(self.lines.append, wait_for_other_start=True)))
            waiting.start()
            time.sleep(0.2)
            self.assertEqual(answers, [])             # still waiting
            kokoro._gate.release()
            waiting.join(5)
        self.assertTrue(answers[0]["ok"])
        self.assertTrue(kokoro._gate.acquire(blocking=False))   # and let go of the lock
        kokoro._gate.release()

    def test_without_waiting_a_second_start_is_refused(self):
        kokoro._gate.acquire()
        self.addCleanup(kokoro._gate.release)
        with mock.patch.object(kokoro, "api_alive", return_value=False):
            result = kokoro.ensure(self.lines.append)
        self.assertIn("already being started", result["error"])

    def test_docker_not_installed_points_to_the_download(self):
        with mock.patch.multiple(
                kokoro, api_alive=mock.Mock(return_value=False),
                docker_alive=mock.Mock(return_value=False),
                docker_installed=mock.Mock(return_value=False),
                DESKTOP=Path("Z:/no/such/Docker Desktop.exe")):
            result = kokoro.ensure(self.lines.append)
        self.assertFalse(result["ok"])
        self.assertIn("not installed", result["error"])
        self.assertIn(kokoro.DOCKER_DOWNLOAD, result["error"])


class BuildProgressTest(unittest.TestCase):
    """The step list over the build log."""

    def test_nothing_logged_yet_is_the_voice_engine(self):
        p = serve.build_progress([])
        self.assertEqual((p["step"], p["part"]), (0, None))
        self.assertEqual(p["names"][p["step"]], "Voice engine")

    def test_kokoro_download_is_counted(self):
        p = serve.build_progress(["Downloading Kokoro: 3 of 12 parts done"])
        self.assertEqual((p["step"], p["part"]), (0, [3, 12]))

    def test_voice_counts_slides(self):
        p = serve.build_progress(["Kokoro is ready", "generating speech",
                                  "  slide 2/6", "  slide 3/6, sentence 1/2"])
        self.assertEqual((p["step"], p["part"], p["detail"]), (1, [3, 6], "slide 3 of 6"))

    def test_slides_count_rendering_and_never_go_back(self):
        p = serve.build_progress(["generating speech", "  slide 6/6", "script: 6 slides",
                                  "rendering slides", "  rendering slide 2/6, step 1/3",
                                  "reusing the voice already generated"])
        self.assertEqual((p["step"], p["part"]), (2, [2, 6]))

    def test_a_reused_voice_moves_on(self):
        p = serve.build_progress(["using the voice already generated, no need to synthesize "
                                  "again"])
        self.assertEqual(p["step"], 1)

    def test_subtitles_video_and_done(self):
        lines = ["generating speech", "rendering slides", "audio: 30.0s",
                 "aligning words to the audio"]
        self.assertEqual(serve.build_progress(lines)["step"], 3)
        lines += ["subtitles: 12 lines", "  encoding"]
        self.assertEqual(serve.build_progress(lines)["step"], 4)
        lines += ["chapters and thumbnail written next to the video", "done: video.mp4"]
        self.assertEqual(serve.build_progress(lines)["step"], len(serve.BUILD_STEPS))

    def test_status_route_sends_the_progress(self):
        page = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=page.serve_forever, daemon=True).start()
        self.addCleanup(page.server_close)
        self.addCleanup(page.shutdown)
        with mock.patch.dict(serve.JOB, {"running": True, "log": ["rendering slides"],
                                         "started": 100.0}):
            with urlrequest.urlopen(f"http://127.0.0.1:{page.server_port}/status",
                                    timeout=10) as answer:
                body = json.loads(answer.read())
        self.assertEqual(body["progress"]["step"], 2)
        self.assertEqual(body["started"], 100.0)


if __name__ == "__main__":
    unittest.main()
