"""
Keep the instance up while a background job runs.

A scrape runs in a background thread after POST /scrape has already replied. Hosts that scale idle instances down
(Zoho Catalyst AppSail: after about five minutes without a request) see no traffic and stop the process mid-scrape.
While a job runs, this requests the service's own public /health so the host sees it is in use.
It has to be the public address (PUBLIC_URL): a request to localhost never passes through the host's front door.
"""

import logging
import threading
from contextlib import contextmanager

import requests

from core.services import public_url

log = logging.getLogger("keepalive")

PING_SECONDS = 60


@contextmanager
def keep_alive():
    """Ping PUBLIC_URL/health every PING_SECONDS until the block ends. Never raises on its own account."""
    base = public_url()
    if not base:
        log.warning("PUBLIC_URL is not set: a host that stops idle instances can kill this job before it finishes")
        yield
        return

    url, interval = f"{base}/health", PING_SECONDS
    done = threading.Event()

    def ping():
        while not done.wait(interval):
            try:
                response = requests.get(url, timeout=20)
                if not response.ok:
                    log.warning("Keep-alive %s answered %s", url, response.status_code)
            except Exception as exc:
                log.warning("Keep-alive %s failed: %s", url, exc)

    log.info("Keep-alive: requesting %s every %s s while the job runs", url, interval)
    threading.Thread(target=ping, name="keep-alive", daemon=True).start()
    try:
        yield
    finally:
        done.set()
