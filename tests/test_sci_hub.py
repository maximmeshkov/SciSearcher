"""Header behavior of the Sci-Hub session client."""

import unittest
from unittest.mock import Mock, patch

from sources import sci_hub


class SciHubSessionTest(unittest.TestCase):
    def request_headers(self, method="GET", path="/10.1000/example", body=None):
        reply = Mock(status=200)
        reply.__enter__ = Mock(return_value=reply)
        reply.__exit__ = Mock(return_value=False)
        reply.read.return_value = b"<html></html>"
        reply.getheaders.return_value = []
        with (patch("sources.sci_hub._open_public"), patch("sources.sci_hub._TLS"),
              patch("sources.sci_hub.http.client.HTTPConnection") as connection,
              patch("sources.sci_hub._client_profile", return_value=("browser-agent", 0.0))):
            connection.return_value.getresponse.return_value = reply
            status, payload = sci_hub._Session("sci-hub.ru").request(method, path, body)
        self.assertEqual(status, 200)
        self.assertEqual(payload, b"<html></html>")
        return connection.return_value.request.call_args

    def test_article_page_request_looks_like_a_browser_navigation(self):
        call = self.request_headers()
        headers = call.kwargs["headers"]
        self.assertIn("text/html", headers["Accept"])
        self.assertEqual(headers["Referer"], "https://sci-hub.ru/")
        self.assertEqual(headers["Upgrade-Insecure-Requests"], "1")
        self.assertEqual(headers["Sec-Fetch-Dest"], "document")
        self.assertEqual(headers["Sec-Fetch-Mode"], "navigate")
        self.assertEqual(headers["Sec-Fetch-Site"], "none")
        self.assertEqual(headers["Accept-Language"], "en-US,en;q=0.9")

    def test_captcha_solution_post_keeps_json_content_type(self):
        call = self.request_headers("POST", "/captcha/solution/7", {"captcha": "x"})
        headers = call.kwargs["headers"]
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Referer"], "https://sci-hub.ru/")
        self.assertIn("text/html", headers["Accept"])


    def test_answered_404_page_means_no_copy_without_retry(self):
        with patch("sources.sci_hub._Session") as session:
            session.return_value.request.return_value = (404, b"<html>not found</html>")
            self.assertEqual(list(sci_hub.resolve("10.1000/missing", "", lambda *a: b"")), [])
        self.assertEqual(session.return_value.request.call_count, 1)


if __name__ == "__main__":
    unittest.main()
