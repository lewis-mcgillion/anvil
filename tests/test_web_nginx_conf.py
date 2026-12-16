"""The dashboard's nginx config hardens, caches and 404s as documented.

The structural checks always run. When an nginx binary is installed, the
config is also served for real and checked over HTTP.
"""

from __future__ import annotations

import http.client
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONF = ROOT / "deploy" / "containers" / "web.nginx.conf"
CSP = ("default-src 'self'; connect-src 'self'; script-src 'self'; style-src 'self'; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
HARDENING = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


def _locations(conf: str) -> dict[str, str]:
    blocks = {}
    for match in re.finditer(r"location\s+(\S+)\s*\{", conf):
        depth, start = 1, match.end()
        index = start
        while depth:
            depth += {"{": 1, "}": -1}.get(conf[index], 0)
            index += 1
        blocks[match.group(1)] = conf[start : index - 1]
    return blocks


def _headers(block: str) -> dict[str, str]:
    return {name: value for name, value in re.findall(r'add_header\s+(\S+)\s+"([^"]*)"\s+always;', block)}


def test_every_page_and_asset_carries_the_documented_hardening_headers():
    locations = _locations(CONF.read_text())
    for path in ("/", "/assets/"):
        headers = _headers(locations[path])
        assert {name: headers.get(name) for name in HARDENING} == HARDENING, path


def test_the_page_is_revalidated_and_hashed_assets_are_immutable():
    locations = _locations(CONF.read_text())
    assert _headers(locations["/"])["Cache-Control"] == "no-cache"
    assert _headers(locations["/assets/"])["Cache-Control"] == "public, max-age=31536000, immutable"


def test_a_missing_asset_is_a_404_not_the_page():
    locations = _locations(CONF.read_text())
    assert re.search(r"try_files \$uri =404;", locations["/assets/"])
    assert re.search(r"try_files \$uri \$uri/ /index.html;", locations["/"])


def test_the_api_proxy_keeps_the_api_headers_and_body_limit():
    conf = CONF.read_text()
    api = _locations(conf)["/v1/"]
    assert "add_header" not in api
    assert re.search(r"client_max_body_size 12m;", api)
    assert re.search(r"^\s*server_tokens off;", conf, re.MULTILINE)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _head(port: int, path: str):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("GET", path)
    response = connection.getresponse()
    response.read()
    return response.status, {name.lower(): value for name, value in response.getheaders()}


@pytest.mark.skipif(shutil.which("nginx") is None, reason="nginx is not installed")
def test_a_real_nginx_serves_the_config(tmp_path):
    html = tmp_path / "html"
    (html / "assets").mkdir(parents=True)
    (html / "index.html").write_text("<!doctype html><title>Anvil</title>")
    (html / "assets" / "index-abc123.js").write_text("console.log(1)")
    port = _free_port()
    site = CONF.read_text().replace("listen 8080;", f"listen 127.0.0.1:{port};").replace(
        "/usr/share/nginx/html", str(html)).replace("http://api:8080", "http://127.0.0.1:9")
    (tmp_path / "logs").mkdir()
    # As root, workers would drop to nobody, which cannot read pytest's 0700 tmp_path.
    preamble = "user root;\n" if os.geteuid() == 0 else ""
    (tmp_path / "nginx.conf").write_text(
        preamble
        + f"pid {tmp_path}/nginx.pid; error_log {tmp_path}/logs/error.log; daemon off;\n"
        "events {}\n"
        f"http {{ access_log off; client_body_temp_path {tmp_path}/body; proxy_temp_path {tmp_path}/proxy;\n"
        f"fastcgi_temp_path {tmp_path}/fcgi; uwsgi_temp_path {tmp_path}/uwsgi; scgi_temp_path {tmp_path}/scgi;\n"
        "include /etc/nginx/mime.types;\n" + site + "\n}\n")
    process = subprocess.Popen(["nginx", "-p", str(tmp_path), "-c", str(tmp_path / "nginx.conf")])
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                status, headers = _head(port, "/")
                break
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline, "nginx did not start"
                time.sleep(0.05)
        assert status == 200
        assert headers["content-security-policy"] == CSP
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["cache-control"] == "no-cache"
        assert "nginx/" not in headers.get("server", "")
        status, headers = _head(port, "/assets/index-abc123.js")
        assert (status, headers["cache-control"]) == (200, "public, max-age=31536000, immutable")
        assert headers["content-security-policy"] == CSP
        assert _head(port, "/assets/missing.js")[0] == 404
        assert _head(port, "/projects/anything")[0] == 200
    finally:
        process.terminate()
        process.wait(timeout=10)
