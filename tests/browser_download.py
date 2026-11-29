"""Exercise the Chromium binary in the built image against a loopback-only fixture."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from test_workflow import pdf_sample


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / "site"
        site.mkdir()
        download = root / "downloads"
        download.mkdir()
        profile = root / "profile"
        (profile / "Default").mkdir(parents=True)
        (profile / "Default" / "Preferences").write_text(json.dumps({
            "download": {"default_directory": str(download), "prompt_for_download": False},
        }), encoding="utf-8")
        pdf = pdf_sample()
        (site / "article.pdf").write_bytes(pdf)
        (site / "index.html").write_text(
            '<a href="article.pdf" download>PDF</a><script>document.querySelector("a").click()</script>',
            encoding="utf-8",
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=site)) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with (root / "chromium.log").open("wb") as log:
                    browser = subprocess.Popen([
                        "chromium", "--headless", "--no-first-run", "--disable-background-networking",
                        f"--user-data-dir={profile}", *sys.argv[1:], f"http://127.0.0.1:{server.server_port}/",
                    ], env={**os.environ, "HOME": directory}, stdout=log, stderr=log)
                    try:
                        target = download / "article.pdf"
                        deadline = time.monotonic() + 20
                        while not target.is_file() and browser.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.1)
                        if not target.is_file() or target.read_bytes() != pdf:
                            diagnostics = (root / "chromium.log").read_text(errors="replace")
                            raise RuntimeError(f"Chromium did not download the fixture PDF:\n{diagnostics[-4000:]}")
                        print(f"Chromium downloaded the matching fixture PDF ({len(pdf)} bytes)")
                    finally:
                        if browser.poll() is None:
                            browser.terminate()
                            try:
                                browser.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                browser.kill()
                                browser.wait()
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    main()
