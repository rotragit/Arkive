#!/usr/bin/env python3
"""Reproduce a successful restic restore with failed lock deletion.
Requires Python 3, restic and rclone on PATH; no Arkive imports.
Run in a disposable network-isolated container (loopback only).
All repositories, passwords, cache and restored files are temporary.
"""
import argparse
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit

LOCK = re.compile(r"/repo/locks/([0-9a-f]{64})$")
HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding",
       "te", "trailer", "upgrade", "proxy-authenticate", "proxy-authorization"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class Fault:
    def __init__(self):
        self.guard = threading.Lock()
        self.mode = "off"
        self.events = []

    def set(self, mode):
        with self.guard:
            self.mode = mode
            self.events = []

    def intercept(self, method, path):
        match = LOCK.fullmatch(urlsplit(path).path)
        if method != "DELETE" or not match:
            return None
        with self.guard:
            code = 403 if self.mode == "deny" else (
                500 if self.mode == "once" and not self.events else None)
            if code is not None:
                self.events.append((match[1], code))
                print(f"INJECT DELETE {path} -> HTTP {code} (not forwarded)", flush=True)
            return code


class Proxy(http.server.BaseHTTPRequestHandler):
    # One request per connection; upstream is a real REST server.
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        pass

    def handle_request(self):
        fault = self.server.fault.intercept(self.command, self.path)
        if fault is not None:
            self.send_response(fault)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        conn = http.client.HTTPConnection("127.0.0.1", self.server.upstream, timeout=30)
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n) if n else None
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in HOP | {"host", "expect"}}
            conn.request(self.command, self.path, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()
            self.send_response(response.status)
            for k, v in response.getheaders():
                if k.lower() not in HOP | {"content-length", "server", "date"}:
                    self.send_header(k, v)
            length = response.getheader("Content-Length") if self.command == "HEAD" else str(len(data))
            if length is not None:
                self.send_header("Content-Length", length)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        finally:
            conn.close()

    do_GET = do_HEAD = do_POST = do_DELETE = handle_request


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_server(process, port):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        require(process.poll() is None, "rclone server exited")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(.1)
    raise RuntimeError("rclone server did not start")


def run_lab(root, repetitions):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("RESTIC_", "RCLONE_", "XDG_"))
           and not k.lower().endswith("_proxy")}
    env.update(HOME=str(root), RESTIC_PASSWORD="reproducer-only-password", LC_ALL="C")
    cache = root / "cache"
    storage = root / "storage"
    storage.mkdir()
    port = free_port()
    fault = Fault()
    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    proxy.fault, proxy.upstream = fault, port
    thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    url = f"rest:http://127.0.0.1:{proxy.server_port}/repo/"
    repo = storage / "repo"
    with (root / "server.log").open("w+") as server_log:
        server = subprocess.Popen(["rclone", "serve", "restic", str(storage),
                                   "--addr", f"127.0.0.1:{port}",
                                   "--config", "/dev/null", "--cache-objects=false"],
                                  env=env, stdout=server_log, stderr=subprocess.STDOUT)
        started = False
        try:
            wait_server(server, port)
            thread.start()
            started = True
            print(f"REPOSITORY {url}", flush=True)

            def run(*args, expected=0):
                cmd = ["restic", "-r", url, "--cache-dir", str(cache),
                       "--retry-lock", "0s", *args]
                print("COMMAND:", " ".join(cmd), flush=True)
                res = subprocess.run(cmd, env=env, text=True, capture_output=True, timeout=180)
                print(f"EXIT CODE: {res.returncode}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}", flush=True)
                if expected is not None:
                    require(res.returncode == expected, f"Expected {expected}, got {res.returncode}")
                return res

            def locks():
                folder = repo / "locks"
                return sorted(p.name for p in folder.iterdir() if p.is_file()) if folder.exists() else []

            source = root / "source.txt"
            source.write_bytes(b"restic lock deletion fault injection\n" * 100)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            run("init")
            run("backup", str(source))
            snapshots = json.loads(run("snapshots", "--json").stdout)
            require(len(snapshots) == 1, "Expected one snapshot")
            snapshot = snapshots[0]["id"]
            print("SNAPSHOT:", snapshot, "SOURCE SHA256:", digest, flush=True)
            require(not locks(), "Unexpected locks after setup")

            def restore_case(label, mode, json_mode):
                print(f"\n=== {label} mode={mode} json={json_mode} ===", flush=True)
                require(not locks(), "Unexpected lock at start of case")
                target = root / label
                fault.set(mode)
                try:
                    args = ["restore", snapshot, "--target", str(target), "--verify"]
                    if json_mode:
                        args.append("--json")
                    result = run(*args, expected=None)
                    events = list(fault.events)
                    residual = locks()
                finally:
                    fault.set("off")
                restored = target / str(source).lstrip("/")
                matches = restored.is_file() and hashlib.sha256(restored.read_bytes()).hexdigest() == digest
                warning = "error while unlocking" in (result.stdout + result.stderr).lower()
                print(f"OBSERVED rc={result.returncode} sha256_match={matches} "
                      f"unlock_warning={warning} injected={events} residual={residual}", flush=True)
                require(matches, "Restore data did not match")
                if mode == "off":
                    require(not events and not residual and result.returncode == 0, "Healthy control failed")
                elif mode == "once":
                    require(len(events) == 1 and not residual and result.returncode == 0, "Transient HTTP 500 control failed")
                else:
                    require(events, "No lock DELETE fault injected")
                    if residual:
                        require(set(residual) == {event[0] for event in events}, "Unexpected residual lock ID")
                        run("check", expected=11)
                        run("unlock")
                        require(not locks(), "Normal unlock did not remove residual lock")
                    run("check", "--read-data")
                    if result.returncode == 0 and residual:
                        print("RESULT: REPRODUCED (restore succeeded, lock remained)", flush=True)
                        return True
                    print("RESULT: NOT REPRODUCED (different observed behavior)", flush=True)
                    return False
                run("check", "--read-data")
                print("RESULT: CONTROL PASSED", flush=True)
                return False

            restore_case("healthy", "off", False)
            restore_case("transient-500", "once", True)
            reproduced = sum(restore_case(f"deny-403-{i+1}", "deny", i % 2 == 0)
                             for i in range(repetitions))
            print(f"\nSUMMARY: reproduced={reproduced}/{repetitions}; controls passed", flush=True)
            print("NOTE: injected HTTP 403 is intentional; not evidence of the original pCloud cause.", flush=True)
            return 0 if reproduced == repetitions else 2
        finally:
            if started:
                proxy.shutdown()
                thread.join(timeout=5)
            proxy.server_close()
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
            server_log.seek(0)
            print("\nREST SERVER LOG:\n" + server_log.read(), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    parser.error("--repeat must be positive") if args.repeat < 1 else None
    for program in ("restic", "rclone"):
        require(shutil.which(program), f"Missing executable: {program}")
        subprocess.run([program, "version"], check=True, timeout=10)
    with tempfile.TemporaryDirectory(prefix="restic-unlock-repro-") as temp:
        return run_lab(Path(temp), args.repeat)


if __name__ == "__main__":
    raise SystemExit(main())
