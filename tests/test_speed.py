import random
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import kokoro_docker as kokoro
import slidecast as d

DECK = """<html><head></head><body>
<section class="slide">one</section><section class="slide">two</section>
<section class="slide">three</section><script>let currentSlide = 0;</script></body></html>"""


class SlidesSideBySideTest(unittest.TestCase):
    """Slide pictures render a few at a time but come back in slide order."""

    def test_order_and_progress_stay_in_slide_order(self):
        folder = Path(tempfile.mkdtemp())
        deck = folder / "deck.html"
        deck.write_text(DECK, encoding="utf-8")
        running, most = [0], [0]
        lock = threading.Lock()

        def fake_render(html, index, state, steps, work, outdir, chrome, profile, *rest):
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            time.sleep(random.uniform(0.01, 0.08))      # finish out of order
            with lock:
                running[0] -= 1
            return Path(f"{index + 1}-{state}.png"), profile

        lines = []
        with mock.patch.object(d, "render_one", side_effect=fake_render):
            paths = d.render_slides(deck, {}, folder / "out", "chrome", lines.append,
                                    steps_per_slide=[0, 2, 0])
        self.assertEqual([[p[0].name for p in slide] for slide in paths],
                         [["1-0.png"], ["2-0.png", "2-1.png", "2-2.png"], ["3-0.png"]])
        self.assertEqual(lines, ["  rendering slide 1/3", "  rendering slide 2/3, step 0/2",
                                 "  rendering slide 2/3, step 1/2",
                                 "  rendering slide 2/3, step 2/2", "  rendering slide 3/3"])
        self.assertGreater(most[0], 1)                  # really side by side
        profiles = {p[1] for slide in paths for p in slide}
        self.assertEqual(len(profiles), 5)              # one Chrome profile each


class KokoroOnlyOnThisComputerTest(unittest.TestCase):
    def test_a_new_container_listens_on_this_computer_only(self):
        calls = []
        self.addCleanup(setattr, kokoro, "_found", None)
        with mock.patch.multiple(
                kokoro, api_alive=mock.Mock(side_effect=[False, True]),
                docker_alive=mock.Mock(return_value=True), discover=mock.Mock(return_value=None),
                container_state=mock.Mock(return_value="missing"),
                image_present=mock.Mock(return_value=True),
                _docker=mock.Mock(side_effect=lambda *a, **k: calls.append(a)
                                  or mock.Mock(returncode=0))):
            kokoro.ensure(lambda m: None)
        run = next(a for a in calls if a[0] == "run")
        self.assertIn("127.0.0.1:7860:7860", run)


if __name__ == "__main__":
    unittest.main()
