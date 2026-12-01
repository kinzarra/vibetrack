"""Runs the dashboard with Uvicorn, alone or next to the scheduler.

With the scheduler, the web server is optional: if its port is taken or it
crashes, the daemon logs it and keeps running tasks without a dashboard.
"""

import logging
import os
import signal
import socket
import threading
import time

from vibetrack import paths

HOST = "127.0.0.1"  # never 0.0.0.0: the dashboard can start Claude in your repos


def bind(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))
        sock.listen(128)
    except OSError:
        sock.close()
        raise
    return sock


class RepeatedErrorFilter(logging.Filter):
    """A page that fails is polled every few seconds, and every failure would
    add a full traceback to `daemon.log`. The same error (message, exception
    type and text) is logged once per `window` seconds; the next one says how
    many were left out."""

    MAX_KEYS = 100

    def __init__(self, window: float = 60.0, clock=time.monotonic) -> None:
        super().__init__()
        self.window = window
        self.clock = clock
        self.seen: dict[tuple, list] = {}  # key -> [when last logged, how many left out since]

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.exc_info or record.exc_info[1] is None:
            return True
        exc = record.exc_info[1]
        key = (record.getMessage(), type(exc).__name__, str(exc)[:200])
        now = self.clock()
        entry = self.seen.get(key)
        if entry is not None and now - entry[0] < self.window:
            entry[1] += 1
            return False
        if entry is not None and entry[1]:
            record.msg = f"{record.getMessage()} ({entry[1]} identical errors left out)"
            record.args = None
        if len(self.seen) >= self.MAX_KEYS:
            self.seen.pop(next(iter(self.seen)))
        self.seen.pop(key, None)
        self.seen[key] = [now, 0]
        return True


def serve(sock: socket.socket, port: int, registry=None, stopping: threading.Event | None = None) -> None:
    """`stopping`: when it is set, Uvicorn shuts down too. A SIGTERM that
    arrives before Uvicorn has put in its own signal handlers (while the app
    is made) only reaches the daemon's handler, which sets `stopping`;
    without this Uvicorn would then serve forever and the process never end."""
    import uvicorn

    from vibetrack.web.app import create_app

    config = uvicorn.Config(
        create_app(port, registry), log_level="warning", access_log=False, lifespan="off",
    )
    logging.getLogger("uvicorn.error").addFilter(RepeatedErrorFilter())
    server = uvicorn.Server(config)
    if stopping is not None:
        def follow() -> None:
            stopping.wait()
            server.should_exit = True
        threading.Thread(target=follow, name="web-stop", daemon=True).start()
    server.run(sockets=[sock])


def url(port: int) -> str:
    return f"http://{HOST}:{port}"


def run_web_only() -> int:
    port = paths.web_port()
    try:
        sock = bind(port)
    except OSError as exc:
        print(f"cannot listen on {HOST}:{port}: {exc.strerror or exc}", flush=True)
        return 1
    print(f"dashboard (without the scheduler): {url(port)}", flush=True)
    serve(sock, port)
    return 0


def run_daemon_with_web(daemon) -> int:
    """Scheduler in a background thread, Uvicorn in the main thread.

    Signals: `daemon.start()` installs handlers that set `daemon.stopping`.
    Uvicorn swaps in its own while it serves, shuts down on SIGTERM/SIGINT,
    then restores ours and re-raises the signal, which stops the scheduler.
    """
    code = daemon.start()
    if code:
        return code
    port = paths.web_port()
    try:
        sock = bind(port)
    except OSError as exc:
        sock = None
        print(
            f"dashboard disabled: cannot listen on {HOST}:{port} ({exc.strerror or exc}); "
            "the scheduler keeps running",
            flush=True,
        )
    # A drained restart ends the process: Uvicorn only stops on a signal.
    daemon.stop_hook = lambda: os.kill(os.getpid(), signal.SIGTERM)
    thread = threading.Thread(target=daemon.loop, name="scheduler", daemon=True)
    thread.start()
    try:
        if sock is not None:
            print(f"dashboard: {url(port)}", flush=True)
            try:
                serve(sock, port, daemon.registry, daemon.stopping)
            except (Exception, SystemExit) as exc:
                print(f"dashboard crashed: {exc!r}; the scheduler keeps running", flush=True)
            if not daemon.stopping.is_set():
                print("dashboard stopped; the scheduler keeps running", flush=True)
        # Join in short steps so the main thread still handles signals.
        while thread.is_alive() and not daemon.stopping.is_set():
            thread.join(0.5)
    finally:
        daemon.stopping.set()
        thread.join(timeout=60)
        daemon.stop()
    return 0
