"""Exercise the real /metrics -> Prometheus -> Alertmanager -> loopback webhook.

Run with the backend Python environment. Put PostgreSQL client tools, Prometheus
and Alertmanager on PATH. PGHOST must point to a local socket or loopback.
The PostgreSQL role must be able to create and remove a disposable database.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sqlalchemy.engine import URL

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "deploy" / "monitoring"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main() -> None:
    host = os.getenv("PGHOST", "/var/run/postgresql")
    if not (host.startswith("/") or host in {"127.0.0.1", "localhost", "::1"}):
        raise SystemExit("Select a local PostgreSQL instance with PGHOST.")
    db = "aion_monitor_drill_" + secrets.token_hex(6)
    events: queue.Queue[str] = queue.Queue()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            for alert in payload["alerts"]:
                if alert["labels"]["alertname"] == "AionBusinessMetricsUnavailable":
                    events.put(alert["status"])
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as cleanup:
        folder = Path(tmp)
        pg_env = {**os.environ, "PGHOST": host}
        subprocess.run(["createdb", db], env=pg_env, check=True)
        cleanup.callback(subprocess.run, ["dropdb", db], env=pg_env, check=True)
        url = URL.create(
            "postgresql+asyncpg",
            username=os.getenv("PGUSER"),
            password=os.getenv("PGPASSWORD"),
            database=db,
            query={"host": host, "port": os.getenv("PGPORT", "5432")},
        )
        token = secrets.token_urlsafe(32)
        env = {
            **pg_env,
            "AION_DATABASE_URL": url.render_as_string(hide_password=False),
            "AION_SECRET_KEY": secrets.token_urlsafe(32),
            "AION_METRICS_TOKEN": token,
            "AION_ENVIRONMENT": "dev",
            "AION_TRADING_MODE": "PAPER",
            "AION_MAINNET_ENABLED": "false",
            "AION_TRUSTED_HOSTS": '["127.0.0.1"]',
        }
        receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        cleanup.callback(receiver.server_close)
        cleanup.callback(receiver.shutdown)
        api, prom, am = free_port(), free_port(), free_port()
        (folder / "token").write_text(token)
        (folder / "webhook").write_text(f"http://127.0.0.1:{receiver.server_port}/")
        conf = (
            (CONFIG / "prometheus.yml")
            .read_text()
            .replace("backend:8000", f"127.0.0.1:{api}")
        )
        conf = conf.replace("alertmanager:9093", f"127.0.0.1:{am}").replace(
            "/run/secrets/aion_metrics_token", str(folder / "token")
        )
        (folder / "prometheus.yml").write_text(conf)
        (folder / "alerts.yml").write_bytes((CONFIG / "alerts.yml").read_bytes())
        (folder / "alertmanager.yml").write_text(
            (CONFIG / "alertmanager.example.yml")
            .read_text()
            .replace("/run/secrets/aion_alert_webhook_url", str(folder / "webhook"))
        )
        for cmd in (
            ["promtool", "check", "config", str(folder / "prometheus.yml")],
            ["amtool", "check-config", str(folder / "alertmanager.yml")],
        ):
            subprocess.run(cmd, check=True)

        def start(name: str, cmd: list[str]) -> None:
            log = cleanup.enter_context((folder / f"{name}.log").open("w"))
            process = subprocess.Popen(
                cmd, cwd=ROOT / "backend", env=env, stdout=log, stderr=log
            )

            def stop() -> None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

            cleanup.callback(stop)

        # The empty database makes business queries fail. Omit background workers
        # during the drill so only the real authenticated HTTP route reads the DB.
        start(
            "backend",
            [
                sys.executable,
                "-m",
                "uvicorn",
                "aion.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(api),
                "--lifespan",
                "off",
            ],
        )
        start(
            "am",
            [
                "alertmanager",
                "--config.file=" + str(folder / "alertmanager.yml"),
                f"--web.listen-address=127.0.0.1:{am}",
                "--cluster.listen-address=",
                "--storage.path=" + str(folder / "am"),
            ],
        )
        start(
            "prom",
            [
                "prometheus",
                "--config.file=" + str(folder / "prometheus.yml"),
                f"--web.listen-address=127.0.0.1:{prom}",
                "--storage.tsdb.path=" + str(folder / "tsdb"),
            ],
        )

        for expected in ("firing", "resolved"):
            deadline = time.monotonic() + 240
            try:
                while (
                    events.get(timeout=max(0.01, deadline - time.monotonic()))
                    != expected
                ):
                    pass
            except queue.Empty:
                raise RuntimeError(
                    f"Timed out waiting for {expected} webhook"
                ) from None
            print(f"AionBusinessMetricsUnavailable {expected}", flush=True)
            if expected == "firing":
                subprocess.run(
                    [sys.executable, "-m", "alembic", "upgrade", "head"],
                    cwd=ROOT / "backend",
                    env=env,
                    check=True,
                )

        evidence = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "check_monitoring_window.py"),
                "--prometheus",
                f"http://127.0.0.1:{prom}",
                "--instance",
                f"127.0.0.1:{api}",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if evidence.returncode != 1:
            raise RuntimeError(
                "A short drill must leave the seven-day window incomplete"
            )
        report = json.loads(evidence.stdout)
        if (
            report["status"] != "INCOMPLETE_HISTORY"
            or report["metrics"]["aion_business_metrics_up"]["unsuccessful_samples"] < 1
        ):
            raise RuntimeError("The raw monitoring history did not capture the outage")
        print(evidence.stdout.strip())


if __name__ == "__main__":
    main()
