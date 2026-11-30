#!/usr/bin/env python3
"""
Lokaler RSS-Proxy für blockierte Feeds (Stand: AI Now Institute).

Hintergrund:
  ainowinstitute.org steht hinter Cloudflare. Der Block greift NICHT über URL,
  User-Agent oder HTTP-Version, sondern über den TLS-Fingerprint (JA3):
    - curl (alle UAs, HTTP/1.1 und HTTP/2)        -> 403
    - Go net/http (blogwatcher, alle UAs)          -> 403
    - Python requests (gleicher UA wie curl)       -> 200
  Python requests hat einen anderen TLS-Handshake und wird durchgelassen.

Deshalb holt dieser Proxy die Feed-XML mit Python requests und serviert sie
lokal als HTTP aus. blogwatcher (Go) spricht dann nur noch 127.0.0.1 an.

Endpunkte:
  GET /ainow-feed        -> rohes RSS-XML von https://ainowinstitute.org/feed
  GET /health            -> Status-JSON
  GET /<pfad>?url=<url>  -> beliebige URL, aber nur für erlaubte Hosts

Sicherheit:
  Bindet ausschlislich an 127.0.0.1 und lässt nur die unten erlaubten Hosts
  durch. Kein offener Proxy.

Aufruf:
  python3 ainow-feed-proxy.py --port 8787
"""

import argparse
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests

# Hosts, die durch den Proxy geholt werden dürfen.
ALLOWED_HOSTS = {
    "ainowinstitute.org",
    "www.ainowinstitute.org",
}

# UA, der bei ainowinstitute.org durchgelassen wird (identisch zum
# ResearchBot-UA, der auch in scan_rss.py verwendet wird).
UPSTREAM_UA = "Mozilla/5.0 (compatible; ResearchBot/1.0)"
ACCEPT = "application/rss+xml, application/xml, text/xml"

# Cache: verhindert, dass bei mehreren Feeds im selben Lauf mehrfach
# hintereinander derselbe Feed geholt wird (Cloudflare-Rate-Limit-Schonung).
_cache = {}
_cache_lock = threading.Lock()
CACHE_TTL_SECONDS = 300


def host_allowed(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in ALLOWED_HOSTS


def fetch_upstream(url):
    """Holt eine URL mit Python-requests. Gibt (status, bytes, content_type)."""
    now = time.time()
    with _cache_lock:
        hit = _cache.get(url)
        if hit and now - hit["ts"] < CACHE_TTL_SECONDS:
            return hit["status"], hit["body"], hit["ctype"]

    try:
        resp = requests.get(
            url,
            headers={"User-Agent": UPSTREAM_UA, "Accept": ACCEPT},
            timeout=30,
            allow_redirects=True,
        )
        body = resp.content
        ctype = resp.headers.get("Content-Type", "application/xml")
        status = resp.status_code
    except requests.RequestException as exc:
        status, body, ctype = 502, f"upstream error: {exc}".encode(), "text/plain"

    with _cache_lock:
        _cache[url] = {"ts": now, "status": status, "body": body, "ctype": ctype}
    return status, body, ctype


class FeedProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ainow-feed-proxy/1.0"

    def _respond(self, status, body, ctype):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/health":
            payload = json.dumps(
                {
                    "ok": True,
                    "allowed_hosts": sorted(ALLOWED_HOSTS),
                    "cached_urls": len(_cache),
                    "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            ).encode()
            return self._respond(200, payload, "application/json")

        # Standardpfad: AI Now Feed.
        url = "https://ainowinstitute.org/feed"
        if path not in ("/ainow-feed", "/feed", "/"):
            params = parse_qs(parsed.query)
            if "url" in params:
                url = params["url"][0]

        if not host_allowed(url):
            return self._respond(
                403, b"host not allowed by proxy policy", "text/plain"
            )

        status, body, ctype = fetch_upstream(url)
        # Upstream liefert application/rss+xml; wir erzwingen es, damit der
        # Go-Parser (gofeed) die Antwort nicht als HTML aussortiert.
        if status == 200:
            ctype = "application/rss+xml; charset=utf-8"
        self._respond(status, body, ctype)

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), FeedProxyHandler)
    server.daemon_threads = True
    sys.stderr.write(
        f"ainow-feed-proxy listening on http://{args.host}:{args.port}\n"
    )
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
