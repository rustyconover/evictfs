"""Real client cache tests. Only run inside the disposable Debian guest."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import zipfile

from common import stats


def sudo(*args):
    subprocess.run(["sudo", *args], check=True, timeout=30)


@contextmanager
def cache(mode):
    with tempfile.TemporaryDirectory() as root:
        options = f"nodev,nosuid,noexec,size=8M,max_files=128,max_dirs=512,{mode}"
        sudo("mount", "-t", "evictfs", "-o", options, "none", root)
        try:
            sudo("chown", str(os.getuid()), root)
            with chdir(root):
                yield Path(root)
        finally:
            sudo("umount", root)


def reclaim(survivor=None):
    # Keep one file open to force the kernel to evict only its partner.
    before = stats()
    sudo("sh", "-c", "echo 2 > /proc/sys/vm/drop_caches")
    after = stats()
    assert after["files"] == int(survivor is not None), after
    assert after["evictions"] - before["evictions"] == before["files"] - after["files"]
    if survivor:
        assert survivor.exists()


@contextmanager
def full():
    # Reserve the entire page budget with a pinned, sparse builder.
    reclaim()
    fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600)
    try:
        fs = os.statvfs(".")
        os.ftruncate(fd, fs.f_bavail * fs.f_frsize)
        assert os.statvfs(".").f_bfree == 0
        before = stats()["quota_failures"]
        yield
        # A proxy can write its cache after sending the last response byte.
        deadline = time.monotonic() + 3
        while stats()["quota_failures"] == before:
            assert time.monotonic() < deadline, stats()
            time.sleep(0.01)
        assert stats()["files"] == 0, stats()
    finally:
        os.close(fd)


def wheel():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        info = "fixture-1.0.dist-info/"
        archive.writestr("fixture.py", "value = 42\n")
        archive.writestr(info + "METADATA", "Metadata-Version: 2.1\nName: fixture\nVersion: 1.0\n")
        archive.writestr(info + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(info + "RECORD", "")
    return out.getvalue()


class Origin(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.gets += 1
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "public, max-age=3600")
        self.send_header("Content-Length", str(len(self.server.data)))
        self.end_headers()
        self.wfile.write(self.server.data)

    def log_message(self, *args):
        pass


def check_pair(server, fetch, body_suffix):
    def wait_idle():
        # Apache can finish sending the response before closing the cache files.
        deadline = time.monotonic() + 3
        while stats()["idle_files"] != 2:
            assert time.monotonic() < deadline, stats()
            time.sleep(0.01)

    def cycle():
        before = stats()
        gets = server.gets
        fetch()
        assert server.gets == gets + 1, (server.gets, gets)
        wait_idle()
        hits = stats()["hits"]
        fetch()
        wait_idle()
        assert server.gets == gets + 1 and stats()["hits"] > hits, stats()
        assert stats()["quota_failures"] == before["quota_failures"]

    cycle()
    files = [p for p in Path(".").rglob("*") if p.is_file()]
    assert len(files) == 2, files
    assert sum(p.suffix == body_suffix for p in files) == 1, files
    for path in files:
        with path.open("rb"):
            reclaim(path)
        cycle()
        print("PASS refilled missing", "metadata" if path.suffix == body_suffix else "body")
    reclaim()
    cycle()
    assert server.gets == 4
    print("PASS 8 requests, 4 origin GETs, all bytes verified")
    with full():
        fetch()
    cycle()
    assert server.gets == 6
    print("PASS full cache bypass and recovery")


def pip(server, root):
    server.gets = 0
    server.data = wheel()
    name = "fixture-1.0-py3-none-any.whl"
    url = f"http://127.0.0.1:{server.server_port}/{name}"

    def fetch():
        # A fresh output directory prevents pip reusing an earlier download.
        with tempfile.TemporaryDirectory() as dest:
            subprocess.run(["python3", "-m", "pip", "--isolated", "--disable-pip-version-check",
                            "--cache-dir", root, "download", "-q", "--no-index", "--no-deps",
                            "--trusted-host", "127.0.0.1", "--dest", dest, url],
                           check=True, timeout=30)
            assert Path(dest, name).read_bytes() == server.data

    check_pair(server, fetch, ".body")


def apache(server, root):
    server.gets = 0
    server.data = bytes(range(256)) * 1024
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory() as work:
        config = Path(work, "httpd.conf")
        modules = ["mpm_event", "authz_core", "proxy", "proxy_http", "cache", "cache_disk"]
        config.write_text("".join(
            f"LoadModule {m}_module /usr/lib/apache2/modules/mod_{m}.so\n" for m in modules
        ) + f"""
            ServerRoot "{work}"
            DefaultRuntimeDir "{work}"
            PidFile httpd.pid
            ErrorLog /dev/stderr
            ServerName 127.0.0.1
            Listen 127.0.0.1:{port}
            CacheRoot "{root}"
            CacheEnable disk /
            CacheHeader On
            ProxyPass / http://127.0.0.1:{server.server_port}/
        """)
        proc = subprocess.Popen(["/usr/sbin/apache2", "-X", "-f", config], cwd=work)
        try:
            for _ in range(100):
                assert proc.poll() is None, "Apache failed to start"
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except ConnectionRefusedError:
                    time.sleep(0.02)

            def fetch():
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    conn.request("GET", "/item")
                    response = conn.getresponse()
                    assert response.status == 200, response.status
                    assert response.read() == server.data
                finally:
                    conn.close()

            check_pair(server, fetch, ".data")
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def ccache(root, local=False):
    with tempfile.TemporaryDirectory() as work:
        if local:
            # Compiler scratch files are mutable and never published.
            env = dict(os.environ, CCACHE_DIR=str(root), CCACHE_TEMPDIR=f"{work}/scratch")
        else:
            env = dict(os.environ, CCACHE_DIR=f"{work}/control", CCACHE_REMOTE_ONLY="1",
                       CCACHE_REMOTE_STORAGE=root.as_uri())

        def compile_unit(i, exercise_eviction=False):
            src, obj = f"u{i}.c", f"u{i}.o"
            log = Path(work, f"log{i}")
            output = Path(work, obj)
            Path(work, src).write_text(f"int value(void) {{ return {i}; }}\n")
            subprocess.run(["gcc", "-c", src, "-o", f"ref{i}.o"], cwd=work, check=True)
            expected = Path(work, f"ref{i}.o").read_bytes()

            def compile_once():
                log.write_text("")
                subprocess.run(["ccache", "gcc", "-c", src, "-o", obj], cwd=work,
                               env=dict(env, CCACHE_LOGFILE=str(log)), check=True, timeout=30)
                assert output.read_bytes() == expected
                output.unlink()

            def cycle():
                hits = stats()["hits"]
                for result in ("miss", "hit"):
                    compile_once()
                    report = log.read_text()
                    assert "Permission denied" not in report, report
                    assert "Operation not permitted" not in report, report
                    if local:
                        expected_result = "cache_miss" if result == "miss" else "direct_cache_hit"
                    else:
                        expected_result = f"remote_storage_{result}"
                    assert f"Result: {expected_result}" in report, report
                assert stats()["hits"] > hits, stats()

            cycle()
            if exercise_eviction:
                assert stats()["files"] >= 2, stats()
                reclaim()
                cycle()
                if not local:
                    with full():
                        compile_once()

        compile_unit(42, exercise_eviction=True)
        if local:
            print("PASS ccache local refill, identical objects and lock creation")
        else:
            print("PASS ccache file backend refill, identical objects and full cache bypass")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(compile_unit, range(16)))
        print("PASS ccache 16 distinct builds across 4 workers, all repeat builds hit")


def sccache(root):
    with tempfile.TemporaryDirectory() as work:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(os.environ, SCCACHE_DIR=str(root), SCCACHE_SERVER_PORT=str(port))

        def run(*args):
            return subprocess.check_output(["sccache", *args], cwd=work, env=env, timeout=30)

        Path(work, "unit.c").write_text("int value(void) { return 42; }\n")
        subprocess.run(["gcc", "-c", "unit.c", "-o", "ref.o"], cwd=work, check=True)
        expected = Path(work, "ref.o").read_bytes()
        output = Path(work, "unit.o")
        run("--start-server")
        try:
            for i in range(4):
                if i == 2:
                    reclaim()
                run("gcc", "-c", "unit.c", "-o", "unit.o")
                assert output.read_bytes() == expected
                output.unlink()
                # sccache can return before the asynchronous write completes.
                deadline = time.monotonic() + 5
                while True:
                    report = json.loads(run("--show-stats", "--stats-format", "json"))["stats"]
                    assert report["cache_write_errors"] == 0, report
                    if report["cache_writes"] == i // 2 + 1:
                        break
                    assert time.monotonic() < deadline, report
                    time.sleep(0.02)
                assert sum(report["cache_hits"]["counts"].values()) == (i + 1) // 2, report
        finally:
            run("--stop-server")
        print("PASS sccache miss, hit, eviction, miss, hit and identical objects")


if __name__ == "__main__":
    sudo("insmod", "./evictfs.ko")
    try:
        with ThreadingHTTPServer(("127.0.0.1", 0), Origin) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for client in (pip, apache):
                    print("Testing", client.__name__)
                    with cache("staging=rename") as root:
                        client(server, root)
            finally:
                server.shutdown()
                thread.join()
        with cache("staging=rename,lockfiles") as root:
            ccache(root)
        with cache("staging=rename,lockfiles") as root:
            ccache(root, local=True)
        with cache("staging=rename") as root:
            sccache(root)
    finally:
        sudo("rmmod", "evictfs")
