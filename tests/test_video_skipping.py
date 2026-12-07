import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib import error as urlerror
from urllib import request as urlrequest

import serve

DATA = bytes(range(256)) * 4      # 1024 bytes, each position easy to check


class SkippingTest(unittest.TestCase):
    """A browser jumps to 2:00 in a video by asking for only part of the file.
    The server has to answer with just that part, or the player cannot skip."""

    def setUp(self):
        work = Path(tempfile.mkdtemp())
        (work / "preview.mp3").write_bytes(DATA)
        patcher = mock.patch.object(serve, "WORK", work)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.page = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=self.page.serve_forever, daemon=True).start()
        self.addCleanup(self.page.server_close)
        self.addCleanup(self.page.shutdown)

    def get(self, wanted=None):
        headers = {"Range": wanted} if wanted else {}
        req = urlrequest.Request(f"http://127.0.0.1:{self.page.server_port}/preview.mp3",
                                 headers=headers)
        with urlrequest.urlopen(req, timeout=10) as answer:
            return answer.status, dict(answer.headers), answer.read()

    def test_whole_file_without_a_range(self):
        status, headers, body = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(body, DATA)
        self.assertEqual(headers["Accept-Ranges"], "bytes")

    def test_a_part_of_the_file(self):
        status, headers, body = self.get("bytes=100-199")
        self.assertEqual(status, 206)
        self.assertEqual(body, DATA[100:200])
        self.assertEqual(headers["Content-Range"], "bytes 100-199/1024")
        self.assertEqual(headers["Content-Length"], "100")

    def test_from_a_point_to_the_end(self):
        # What a browser sends when the user clicks in the middle of the bar.
        status, headers, body = self.get("bytes=1000-")
        self.assertEqual(status, 206)
        self.assertEqual(body, DATA[1000:])
        self.assertEqual(headers["Content-Range"], "bytes 1000-1023/1024")

    def test_the_last_bytes(self):
        status, _, body = self.get("bytes=-24")
        self.assertEqual(status, 206)
        self.assertEqual(body, DATA[-24:])

    def test_an_end_past_the_file_is_cut_to_the_file(self):
        status, headers, body = self.get("bytes=1000-5000")
        self.assertEqual(status, 206)
        self.assertEqual(body, DATA[1000:])
        self.assertEqual(headers["Content-Range"], "bytes 1000-1023/1024")

    def test_a_missing_file_is_not_found(self):
        (serve.WORK / "preview.mp3").unlink()
        with self.assertRaises(urlerror.HTTPError) as caught:
            self.get("bytes=0-")
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()

    def test_a_start_past_the_file_is_refused(self):
        with self.assertRaises(urlerror.HTTPError) as caught:
            self.get("bytes=2000-")
        self.assertEqual(caught.exception.code, 416)
        self.assertEqual(caught.exception.headers["Content-Range"], "bytes */1024")
        caught.exception.close()


if __name__ == "__main__":
    unittest.main()
