"""Cold reads, warm hits and refills with unmodified cache clients in the VM."""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

from common import stats

cli, mount = sys.argv[1:]
os.chdir(mount)
payload = b"1,hello\n" * 131072


def body(path, version=0):
    if version:
        return bytes([version]) * len(payload)
    if path.startswith("/roll/"):
        return bytes([int(path.split("/")[-1])]) * len(payload)
    return payload


class Origin(BaseHTTPRequestHandler):
    def do_HEAD(self):
        start, end = 0, len(payload) - 1
        requested = self.headers.get("Range")
        if requested:
            first, last = requested.removeprefix("bytes=").split("-")
            start, end = int(first), min(int(last or end), end)
        self.send_response(206 if requested else 200)
        self.send_header("Cache-Control", "max-age=3600")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("ETag", f'"fixture-v{self.server.version}"')
        if requested:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
        self.end_headers()
        return start, end

    def do_GET(self):
        start, end = self.do_HEAD()
        self.server.requests.append((start, end))
        self.wfile.write(body(self.path, self.server.version)[start:end + 1])

    def log_message(self, *args):
        pass


def query(server, settings):
    server.requests.clear()
    sql = f"""
        LOAD httpfs;
        LOAD cache_httpfs;
        SET cache_httpfs_cache_directory='{mount}';
        {settings}
        SELECT sum(i) FROM read_csv('http://127.0.0.1:{server.server_port}/fixture.csv',
            columns={{'i':'INT','j':'VARCHAR'}}, header=false);
        SELECT cache_httpfs_get_ondisk_data_cache_size();
    """
    output = subprocess.check_output(
        [cli, "-init", "/dev/null", "-csv", "-noheader", "-c", sql], text=True, timeout=45
    )
    assert output.splitlines() == ["131072", str(len(payload))], output
    assert sum(p.stat().st_size for p in Path(".").iterdir()) == len(payload)
    assert stats()["bytes"] == len(payload)
    return len(server.requests)


def evict():
    # The same directories must survive, even with no cached files left.
    dirs = {p: p.stat().st_ino for p in Path(".").rglob("*") if p.is_dir()}
    subprocess.run(["sudo", "sh", "-c", "echo 2 > /proc/sys/vm/drop_caches"], check=True)
    assert stats()["bytes"] == 0 and stats()["files"] == 0
    assert {p: p.stat().st_ino for p in Path(".").rglob("*")} == dirs


def duckdb(server):
    for mode, settings in [
        ("defaults", ""),
        ("validated, no memory cache", """
            SET cache_httpfs_disk_cache_reader_enable_memory_cache=false;
            SET cache_httpfs_enable_file_handle_cache=false;
            SET cache_httpfs_enable_cache_validation=true;
            SET enable_external_file_cache=false;
        """),
    ]:
        cold = query(server, settings)
        hits = stats()["hits"]
        warm = query(server, settings)
        assert cold > 0 and warm == 0 and stats()["hits"] > hits, (cold, warm)
        evict()
        refill = query(server, settings)
        assert refill == cold, (cold, refill)
        evict()
        print(f"PASS DuckDB cache_httpfs ({mode}) GETs cold={cold} warm={warm} refill={refill}")


def nginx(server, levels):
    server.requests.clear()
    previous_evictions = stats()["evictions"]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory() as root:
        Path(root, "nginx.conf").write_text(f"""
            daemon off;
            worker_processes 2;
            pid nginx.pid;
            error_log stderr warn;
            events {{}}
            http {{
                access_log off;
                client_body_temp_path body;
                proxy_temp_path temp;
                fastcgi_temp_path fastcgi;
                uwsgi_temp_path uwsgi;
                scgi_temp_path scgi;
                proxy_cache_path {mount} {levels} keys_zone=demo:1m use_temp_path=off;
                server {{
                    listen 127.0.0.1:{port};
                    location / {{
                        proxy_pass http://127.0.0.1:{server.server_port};
                        proxy_cache demo;
                        proxy_cache_bypass $http_x_refresh;
                        add_header X-Cache $upstream_cache_status;
                    }}
                }}
            }}
        """)
        proc = subprocess.Popen([cli, "-p", root + "/", "-c", "nginx.conf", "-e", "stderr"])
        try:
            for _ in range(100):
                assert proc.poll() is None, "NGINX exited during startup"
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except ConnectionRefusedError:
                    time.sleep(0.02)

            def fetch(path, expected):
                headers = {"X-Refresh": "1"} if expected == "BYPASS" else {}
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", path, headers=headers)
                response = conn.getresponse()
                assert response.status == 200
                assert response.read() == body(path, server.version)
                assert response.getheader("X-Cache") == expected, response.getheaders()
                conn.close()

            for i, expected in enumerate(("MISS", "HIT", "MISS", "HIT")):
                if i == 2:
                    evict()
                fetch("/item", expected)
                files = [p for p in Path(".").rglob("*") if p.is_file()]
                assert len(files) == 1, files
                cached = files[0]
                if levels:
                    key = cached.name
                    assert cached.parts == (key[-1], key[-3:-1], key), cached
                else:
                    assert len(cached.parts) == 1, cached
            assert len(server.requests) == 2, server.requests
            assert stats()["evictions"] == previous_evictions + 1
            print(f"PASS NGINX {levels or 'flat'} MISS, HIT, eviction, MISS, HIT with two origin GETs")

            # Refresh the same URL while a reader holds the original file.
            # The 4 MiB mount fits the pinned, current and incoming versions.
            before = stats()
            with cached.open("rb") as old:
                original = old.read()
                assert original.endswith(payload)
                for version in range(1, 9):
                    server.version = version
                    fetch("/item", "BYPASS")
                    fetch("/item", "HIT")
                old.seek(0)
                assert old.read() == original
            server.version = 0
            after = stats()
            assert len(server.requests) == 10
            assert after["replacements"] == before["replacements"] + 8, after
            assert after["evictions"] == before["evictions"], after
            assert after["files"] == 1, after
            print(f"PASS NGINX {levels or 'flat'} 8 same-key refreshes with a pinned reader")

            # Each response plus NGINX metadata uses just over 1 MiB. Drive
            # the 4 MiB mount through repeated turnovers without drop_caches.
            before = stats()
            for key in [*range(32), 0]:
                fetch(f"/roll/{key}", "MISS")
                fetch(f"/roll/{key}", "HIT")
            after = stats()
            assert len(server.requests) == 43
            assert after["quota_failures"] == before["quota_failures"]
            assert after["quota_evictions"] >= before["quota_evictions"] + 31
            assert after["files"] == 3, after
            print(f"PASS NGINX {levels or 'flat'} 33 cache fills and hits on a full mount")
        finally:
            proc.terminate()
            proc.wait(timeout=10)


with ThreadingHTTPServer(("127.0.0.1", 0), Origin) as server:
    server.requests = []
    server.version = 0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        if Path(cli).name == "duckdb":
            duckdb(server)
        else:
            nginx(server, "")
            evict()
            nginx(server, "levels=1:2")
    finally:
        server.shutdown()
        thread.join()
