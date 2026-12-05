"""While a scrape runs, the service requests its own public /health so the host does not stop it as idle."""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core import keepalive


@pytest.fixture
def server(monkeypatch):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("PUBLIC_URL", f"http://127.0.0.1:{httpd.server_port}/")
    monkeypatch.setattr(keepalive, "PING_SECONDS", 0.05)
    yield hits
    httpd.shutdown()
    httpd.server_close()


def wait_for(hits, count):
    deadline = time.monotonic() + 15
    while len(hits) < count and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(hits) >= count, f"only {len(hits)} pings"


def test_pings_health_while_running_and_stops_afterwards(server):
    with keepalive.keep_alive():
        wait_for(server, 3)
    time.sleep(0.3)   # let a ping already in flight land
    after = len(server)
    time.sleep(0.3)
    assert len(server) == after and set(server) == {"/health"}


def test_stops_when_the_job_fails(server):
    with pytest.raises(RuntimeError):
        with keepalive.keep_alive():
            raise RuntimeError("scraper crashed")
    time.sleep(0.3)
    after = len(server)
    time.sleep(0.3)
    assert len(server) == after


def test_an_unreachable_address_does_not_disturb_the_job(monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(keepalive, "PING_SECONDS", 0.05)
    with keepalive.keep_alive():
        time.sleep(0.3)


def test_without_public_url_the_job_still_runs(monkeypatch, caplog):
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    ran = []
    with keepalive.keep_alive():
        ran.append(True)
    assert ran and "PUBLIC_URL is not set" in caplog.text


def test_a_scrape_job_is_kept_alive(server, monkeypatch):
    import app
    from core import expiry, script

    def slow_scrape(**kwargs):
        wait_for(server, 2)
        return {"saved": 0}

    monkeypatch.setattr(script, "main", slow_scrape)
    monkeypatch.setattr(expiry, "expire_internships", lambda: 0)
    monkeypatch.setitem(app._jobs, "job-1", {"status": "running"})
    app._run_job("job-1", ["github"], False, {})
    assert app._jobs["job-1"]["status"] == "done" and len(server) >= 2
