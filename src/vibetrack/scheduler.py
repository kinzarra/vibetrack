"""The daemon: decides what is due, queues runs, hands them to workers.

Reliability rules:
  * the schedule lives in the DB as `next_run_at`, compared with wall-clock
    time on every tick, so runs missed while the Mac slept or was off are
    noticed on the first tick after wake;
  * any number of missed runs collapses into ONE catch-up run;
  * a task never has two active runs (unique index in the DB);
  * no two running runs change one folder in place: runs in git worktrees
    of one repository go side by side, a folder without isolation (no git,
    `--add-dir`) takes one run at a time; a run that would collide stays
    queued and is handed to a worker once its folders are free, in the
    order runs were queued (see repolock.py);
  * runs left `running` by a dead daemon are cleaned up on start and retried;
  * one-off tasks in To do are taken in order while a worker, their agent and
    the folders they work in directly are free (see taskqueue.py);
  * a task whose run stopped on the subscription's usage limit stays In
    progress and continues by itself after the reset, ahead of To do, a
    couple of tasks per tick (see taskqueue.py);
  * merges go through one queue with one worker (mergequeue.py): Accept, the
    CLI and auto-merge only write a row; one thread of the daemon merges one
    branch at a time. A merge cut off by a stop is taken back at the next
    start (`mergequeue.recover`). A merge is built in a worktree of its own and
    main only moves `--ff-only` to the finished commit; a merge that changed
    VibeTrack's own code asks for a restart (`--wait`);
  * in a project that delivers pull requests (delivery.py) a single worker
    of its own pushes finished work, opens the pull or merge request and
    looks at the open ones about once a minute; it never blocks runs;
  * a pending restart (`vibetrack restart --wait`, see restart.py) stops all
    taking of new work (the pull request worker still watches the host); the
    daemon exits once the runs that work have ended.
    A stop by a signal (launchd's SIGTERM) still interrupts the runs, which
    continue after the next start.
"""

import fcntl
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from vibetrack import (
    __version__, agents, claudecheck, db, delivery, housekeeping, mergequeue, paths, plans, repolock, restart, runner, schedule, settings,
    taskqueue,
    updates,
)

TICK_SEC = 20
BLOCKED_RETRY_SEC = 60  # how often a daemon stuck on a failing migration looks again
# The default number of workers; the `workers` setting (VIBETRACK_WORKERS) wins, see Daemon.
WORKERS = settings.SETTINGS["workers"].default
CATCHUP_AFTER_SEC = 300
SETTLE_RETRY_SEC = 60  # a finished epic that could not be settled is tried again after this


# Queued and running runs, in the one form the partial index answers (see `tick`).
ACTIVE_SQL = "SELECT id, status FROM runs WHERE status IN ('queued', 'running')"


# A task assigned to a person is never run by the scheduler (see actors.py);
# store.py refuses a person for a recurring task, this keeps the rule here too.
NOT_A_PERSON = ("AND NOT EXISTS (SELECT 1 FROM actors ac WHERE ac.id = tasks.assignee_id "
                "AND ac.kind = 'human')")


def claim_due(conn, now: int | None = None) -> list[int]:
    """Queue a run for every recurring task that is due. Returns run ids."""
    now = db.now() if now is None else now
    queued = []
    # Most ticks find nothing due: look first without the write lock (and
    # without a commit). A task that becomes due right after this check is
    # picked up on the next tick.
    if conn.execute(
        "SELECT 1 FROM tasks WHERE kind = 'recurring' AND enabled = 1 "
        "AND (next_run_at <= ? OR retry_at <= ?) " + NOT_A_PERSON + " LIMIT 1",
        (now, now),
    ).fetchone() is None:
        return queued
    with db.tx(conn):
        due = conn.execute(
            "SELECT * FROM tasks WHERE kind = 'recurring' AND enabled = 1 "
            "AND (next_run_at <= ? OR retry_at <= ?) " + NOT_A_PERSON,
            (now, now),
        ).fetchall()
        for task in due:
            agent = agents.for_task(conn, task)
            agent_id = agent["id"] if agent is not None else None
            if task["next_run_at"] is not None and task["next_run_at"] <= now:
                late = now - task["next_run_at"]
                trigger = "catchup" if late > CATCHUP_AFTER_SEC else "schedule"
                run_id = db.queue_run(conn, task["id"], trigger, 1, task["next_run_at"], agent_id)
                # Advance past `now` even if the task is still busy: a slot
                # that overlaps a running run is dropped, not piled up.
                try:
                    next_run_at = schedule.parse(task["schedule"]).next_after(now)
                except schedule.ScheduleError:
                    next_run_at = None
                conn.execute(
                    "UPDATE tasks SET next_run_at = ?, retry_at = NULL, retry_attempt = 0 "
                    "WHERE id = ?",
                    (next_run_at, task["id"]),
                )
            else:
                run_id = db.queue_run(
                    conn, task["id"], "retry", task["retry_attempt"], task["retry_at"], agent_id
                )
                conn.execute(
                    "UPDATE tasks SET retry_at = NULL WHERE id = ?", (task["id"],)
                )
            if run_id is not None:
                queued.append(run_id)
    return queued


def looks_like_claude(pid: int, session: str | None = None) -> bool:
    """Whether `pid` is a `claude`, and with `session` the one of the run with
    that session: a run's command line names it. After a reboot the pid can belong to any program,
    also to a Claude Code the person works in, which must not be killed."""
    command = restart.process_command(pid, limit=None)
    return "claude" in command and (session is None or session in command)


def recover(conn) -> int:
    """Close runs that a previous daemon left `running`. Queued runs, also
    those waiting for a repository, stay queued; a run that continues an
    interrupted one keeps its place in the line (`runner.continue_run`)."""
    stale = conn.execute("SELECT * FROM runs WHERE status = 'running'").fetchall()
    for run in stale:
        if run["pid"] and run["session_id"] and looks_like_claude(run["pid"], run["session_id"]):
            runner.kill_group(run["pid"])
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (run["task_id"],)).fetchone()
        runner.finish(conn, run, task, "interrupted", error="daemon restarted during the run")
    return len(stale)


class Daemon:
    def __init__(self, tick_sec: int = TICK_SEC, workers: int | None = None) -> None:
        self.tick_sec = tick_sec
        # The setting is read once, here: changing it takes a restart, since the
        # pool of worker threads is made for this number.
        workers = settings.workers() if workers is None else workers
        self.workers = workers
        self.stopping = threading.Event()
        self.registry = runner.Registry()
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="run")
        # The merge queue has its own single worker: strictly one merge at a time.
        self.merge_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="merge")
        self.merging = False
        # Pull requests (delivery.py) have a single worker of their own too: pushes and host calls
        # never wait behind a merge, and never block a run.
        self.delivery_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deliver")
        self.delivering = False
        # Epics that are finished (plans.settle_epics) ask the host of each repository, and one that
        # does not answer takes minutes: a worker of their own, so nothing else waits for it.
        self.epic_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="epics")
        self.settling = False
        self.settle_at = 0.0  # not before this moment (monotonic), after a pass that left an epic behind
        self.dispatched: set[int] = set()
        # Runs that ended while the database could not be written: run id -> the
        # error. Each tick tries to record them again (`record_crashed`).
        self.unrecorded: dict[int, BaseException] = {}
        self.lock = threading.Lock()
        self.stopped = False
        self.housekeeping_at = 0.0
        self.stop_signal: int | None = None
        # Why the daemon stops by itself (a finished `--wait` restart).
        self.stop_reason: str | None = None
        # What ends the process once a pending restart has drained; the
        # default ends `loop`. With the dashboard it is a SIGTERM to ourselves
        # (see web/server.py), the one thing that also stops Uvicorn.
        self.stop_hook = self.stopping.set
        self.waiting_logged: int | None = None
        # Set by `start` when the database cannot be upgraded: the scheduler
        # does not run, the dashboard (if any) is read-only.
        self.blocked: db.MigrationError | None = None

    def tick(self, conn) -> None:
        if self.newer_schema(conn) or self.orphaned():
            return
        self.record_crashed()
        pending = restart.pending(conn)
        if pending is None:
            claim_due(conn)
            # Tasks the usage limit stopped continue first, a couple per tick
            # (see taskqueue.py); tasks in To do wait their turn behind them.
            continued = taskqueue.continue_limited(conn, self.workers)
            waiting = bool(continued) or bool(taskqueue.due_to_continue(conn, db.now()))
            cap = max(0, settings.value("limit_batch") - len(continued)) if waiting else None
            # One-off tasks in To do, as far as free workers and repositories allow.
            taskqueue.claim(conn, self.workers, cap=cap)
            # Epics whose subtasks are all closed come back to the person.
            self.dispatch_epics(conn)
            # `status IN (...)` (without ORDER BY) is the one form SQLite answers
            # from the partial index `runs_one_active`; `status = 'queued'` or an
            # ORDER BY makes it read every run ever made on each tick.
            waiting = [row["id"] for row in conn.execute(ACTIVE_SQL) if row["status"] == "queued"]
            # Only runs whose repositories are free go to a worker, first come
            # first served; the others stay queued for a later tick (repolock.py).
            for run_id in repolock.ready(conn, waiting):
                self.dispatch(run_id)
        # Items whose agent run ended go back in line (or fail) even while a restart is pending.
        mergequeue.settle(conn)
        if pending is None:
            self.dispatch_merge(conn)
        # Pull requests are watched while a restart waits for long runs too: a merge on the host must close its
        # task, not wait hours for the restart. The worker starts no run (a fix it asks for waits in the queue).
        self.dispatch_delivery(conn)
        db.set_meta(conn, "daemon_heartbeat", str(db.now()))
        if pending is not None:
            self.drain(conn, pending)
        self.tidy(conn)
        # A new release on GitHub: checked in a thread, about every 6 hours.
        updates.maybe_check_async()

    def orphaned(self) -> bool:
        """A daemon started by a test (VIBETRACK_PARENT_PID set) ends when the
        process that started it is gone: a test run cut off half way must not
        leave daemons ticking in the background for days."""
        parent = os.environ.get("VIBETRACK_PARENT_PID", "")
        if not parent.isdigit() or os.getppid() == int(parent):
            return False
        if self.stop_reason is None:
            self.stop_reason = f"the process that started this daemon ({parent}) is gone"
            self.stop_hook()
        return True

    def newer_schema(self, conn) -> bool:
        """Newer code upgraded the database (any `vibetrack` command from an
        updated checkout does): this daemon may only read it now, so the
        dashboard cannot even log anyone in. It stops at once; launchd starts
        it again on the new code, and runs it cut off continue their sessions."""
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version <= len(db.MIGRATIONS):
            return False
        if self.stop_reason is None:
            self.stop_reason = (f"the database is at schema {version}, newer than this code "
                                f"({len(db.MIGRATIONS)}): restarting on the new code")
            self.stop_hook()
        return True

    def drain(self, conn, pending: dict) -> None:
        """A restart waits for the agents: nothing new starts (a run that is
        still queued stays queued for the next daemon); when no run is working
        the daemon ends itself and launchd starts it again."""
        with self.lock:
            in_flight = len(self.dispatched)
        working = (max(restart.running_count(conn), in_flight) + (1 if self.merging else 0)
                   + (1 if self.delivering else 0) + (1 if self.settling else 0))
        if working:
            if self.waiting_logged != working:
                self.waiting_logged = working
                print(f"restart pending ({restart.describe(pending)}): no new runs start; "
                      f"waiting for {restart.plural(working, 'run')} to finish", flush=True)
            return
        if self.stop_reason is None:
            self.stop_reason = f"restart pending, no runs left; requested by {restart.describe(pending)}"
            self.stop_hook()

    def stop_description(self) -> str:
        """Why the daemon is stopping, and who asked, for `daemon.log`."""
        if self.stop_reason:
            return self.stop_reason
        signame = signal.Signals(self.stop_signal).name if self.stop_signal else None
        try:
            conn = db.connect()
            try:
                request = restart.last_request(conn)
            finally:
                conn.close()
        except Exception:
            request = None
        if request:
            why = f"a restart was requested by {restart.describe(request)}"
        else:
            why = "no vibetrack command asked for it (launchd, kill, logout or Ctrl+C)"
        return f"{'signal ' + signame if signame else 'loop ended'}; {why}"

    def tidy(self, conn) -> None:
        """Old run logs and a long daemon.log go away; at start and then about hourly."""
        if time.monotonic() - self.housekeeping_at >= housekeeping.INTERVAL_SEC:
            self.housekeeping_at = time.monotonic()
            housekeeping.run(conn)

    def dispatch_merge(self, conn) -> None:
        """Hand the merge worker the queue, unless it is working already."""
        with self.lock:
            if self.merging or self.stopping.is_set():
                return
            if conn.execute("SELECT 1 FROM merge_queue WHERE status = 'queued' LIMIT 1").fetchone() is None:
                return
            self.merging = True
        try:
            self.merge_pool.submit(self.merge_pass)
        except RuntimeError:  # the pool is shut down: the daemon is stopping
            with self.lock:
                self.merging = False

    def dispatch_delivery(self, conn) -> None:
        """Hand the delivery worker what is due: pushes, new pull requests, and
        the looks at open ones (about once a minute each; nothing when there are none)."""
        with self.lock:
            if self.delivering or self.stopping.is_set():
                return
            if not delivery.has_work(conn):
                return
            self.delivering = True
        try:
            self.delivery_pool.submit(self.delivery_pass)
        except RuntimeError:  # the pool is shut down: the daemon is stopping
            with self.lock:
                self.delivering = False

    def delivery_pass(self) -> None:
        conn = db.connect()
        try:
            delivery.process(conn, self.stopping)
        except Exception as exc:  # noqa: BLE001 - a crash must not stop the daemon or leave the flag set
            print(f"pull request delivery crashed: {exc!r}", flush=True)
        finally:
            conn.close()
            with self.lock:
                self.delivering = False

    def dispatch_epics(self, conn) -> None:
        """Hand the epics worker the epics whose subtasks are all closed."""
        with self.lock:
            if self.settling or self.stopping.is_set() or time.monotonic() < self.settle_at:
                return
            if not plans.epics_to_settle(conn):
                return
            self.settling = True
        try:
            self.epic_pool.submit(self.epics_pass)
        except RuntimeError:  # the pool is shut down: the daemon is stopping
            with self.lock:
                self.settling = False

    def epics_pass(self) -> None:
        again = time.monotonic() + SETTLE_RETRY_SEC
        try:
            conn = db.connect()
            try:
                plans.settle_epics(conn, self.stopping)
                if not plans.epics_to_settle(conn):
                    again = 0.0
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - a crash must not stop the daemon or leave the flag set
            print(f"settling epics crashed: {exc!r}", flush=True)
        finally:
            with self.lock:
                self.settle_at, self.settling = again, False

    def merge_pass(self) -> None:
        """Merge waiting items, one after the other, until none is ready."""
        conn = db.connect()
        try:
            # a pending restart (one a merge of VibeTrack's own code asked
            # for, too) takes no further item: the next daemon does
            while not self.stopping.is_set() and restart.pending(conn) is None:
                if mergequeue.process_next(conn, self.stopping) is None:
                    break
        except Exception as exc:  # noqa: BLE001 - a crash must not stop the daemon or leave the flag set
            print(f"merge queue crashed: {exc!r}", flush=True)
        finally:
            conn.close()
            with self.lock:
                self.merging = False

    def dispatch(self, run_id: int) -> None:
        with self.lock:
            if run_id in self.dispatched:
                return
            self.dispatched.add(run_id)
        future = self.pool.submit(self.work, run_id)
        future.add_done_callback(lambda f, rid=run_id: self.done(rid, f))

    def work(self, run_id: int) -> str:
        """A worker takes a run. One that waited in the pool behind others
        while a restart was asked for stays queued for the next daemon."""
        conn = db.connect()
        try:
            if restart.pending(conn) is not None:
                return runner.DEFERRED
        finally:
            conn.close()
        return runner.execute(run_id, self.stopping, self.registry)

    def done(self, run_id: int, future) -> None:
        with self.lock:
            self.dispatched.discard(run_id)
        if future.cancelled():
            return  # the daemon stops: the run is still queued, the next one takes it
        error = future.exception()
        if error is not None:
            print(f"run {run_id} crashed: {error!r}", flush=True)
            try:
                self.fail_crashed(run_id, error)
            except Exception as exc:  # noqa: BLE001 - the database is locked or the disk full: `tick` tries again
                print(f"run {run_id}: could not record its end yet: {exc!r}", flush=True)
                with self.lock:
                    self.unrecorded[run_id] = error

    def record_crashed(self) -> None:
        """Runs whose end could not be written when it happened. Left
        `running` with no process they would hold a worker, their agent and
        their task, and a pending restart would wait for them for ever."""
        with self.lock:
            waiting = list(self.unrecorded.items())
        for run_id, error in waiting:
            try:
                self.fail_crashed(run_id, error)
            except Exception as exc:  # noqa: BLE001 - one run must not stop the tick
                print(f"run {run_id}: could not record its end yet: {exc!r}", flush=True)
                continue
            with self.lock:
                self.unrecorded.pop(run_id, None)

    def fail_crashed(self, run_id: int, error: BaseException) -> None:
        conn = db.connect()
        try:
            run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run and run["status"] in db.ACTIVE:
                task = conn.execute(
                    "SELECT * FROM tasks WHERE id = ?", (run["task_id"],)
                ).fetchone()
                runner.finish(conn, run, task, "failed", error=f"runner crashed: {error!r}")
        finally:
            conn.close()

    def start(self) -> int:
        """Take the lock, install signal handlers, clean up after a dead
        daemon. Returns 0 when the loop may start, 1 if another daemon runs.
        Must be called from the main thread (signal handlers)."""
        self.lock_file = open(paths.lock_path(), "w")
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another vibetrack daemon is already running", flush=True)
            self.lock_file.close()
            return 1
        self.lock_file.write(str(os.getpid()))
        self.lock_file.flush()

        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self.on_signal)

        conn = db.connect(adopt=True, tolerate=True)
        if conn.migration_error is not None:
            return self.start_blocked(conn)
        try:
            db.clear_schema_error(conn)
            recovered = recover(conn)
            taken_back = mergequeue.recover(conn)
            db.set_meta(conn, "daemon_pid", str(os.getpid()))
            db.set_meta(conn, "daemon_started_at", str(db.now()))
            db.set_meta(conn, taskqueue.WORKERS_KEY, str(self.workers))
            restart.record_code(conn)
            # Whatever restart was asked for is done: this is the new daemon.
            was_pending = restart.pending(conn)
            restart.clear_pending(conn)
            request = restart.last_request(conn)
            drift = db.schema_drift(conn)
        finally:
            conn.close()
        if drift:
            print(f"WARNING: {db.drift_text(drift)}", flush=True)
        if was_pending:
            why = f"after the pending restart requested by {restart.describe(was_pending)}"
        elif request:
            why = f"after the restart requested by {restart.describe(request)}"
        else:
            why = "no vibetrack restart was requested (login, launchd keep-alive or a manual start)"
        print(
            f"vibetrack daemon started (pid {os.getpid()}, parent pid {os.getppid()}, home {paths.home()}, "
            f"version {__version__}, recovered {recovered} stale runs, "
            f"took back {taken_back} unfinished merges): {why}",
            flush=True,
        )
        return 0

    def start_blocked(self, conn) -> int:
        """A migration fails on the live database. Exiting would only make
        launchd start the daemon again, every few seconds, forever; so the
        error goes to the meta table (`vibetrack status`, the Home banner) and
        to the log, and the process stays up without a scheduler: the dashboard
        reads the database, nothing writes to it, and `loop` waits."""
        error = conn.migration_error
        version = db.user_version(conn)
        try:
            db.record_schema_error(paths.db_path(), error, version)
        finally:
            conn.close()
        self.blocked = error
        print(f"ERROR: {error}. The database was left as it was (at migration {version}). "
              "The scheduler is not started and the dashboard is read-only until it is fixed: "
              "make the migration idempotent or repair the database, then `vibetrack restart`.", flush=True)
        return 0

    def on_signal(self, signum, _frame) -> None:
        if self.stop_signal is None:
            self.stop_signal = signum
        self.stopping.set()

    def loop(self) -> None:
        """Tick until `stopping` is set. Safe to run in a background thread:
        it opens its own connection."""
        if self.blocked is not None:
            self.wait_blocked()
            return
        conn = db.connect()
        try:
            while not self.stopping.is_set():
                try:
                    self.tick(conn)
                except Exception as exc:  # one bad tick must not kill the daemon
                    print(f"tick failed: {exc!r}", flush=True)
                claudecheck.maybe_check_async()  # is Claude Code installed and signed in: the dashboard says
                self.stopping.wait(self.tick_sec)
        finally:
            conn.close()

    def wait_blocked(self) -> None:
        """No scheduler (see `start_blocked`): wait for the stop signal. When the
        migration applies after all (someone repaired the database), end the
        process once, so launchd starts a daemon that runs normally."""
        while not self.stopping.wait(BLOCKED_RETRY_SEC):
            conn = db.connect(adopt=True, tolerate=True)
            try:
                fixed = conn.migration_error is None
            finally:
                conn.close()
            if fixed:
                self.stop_reason = "the migration applies now; restarting to run normally"
                print(f"{self.stop_reason}", flush=True)
                self.stop_hook()
                return

    def stop(self) -> None:
        """Interrupt running runs and wait for the workers to record it."""
        self.stopping.set()
        if self.stopped:
            return
        self.stopped = True
        print(f"vibetrack daemon stopping (pid {os.getpid()}, parent pid {os.getppid()}): "
              f"{self.stop_description()}", flush=True)
        self.registry.kill_all()
        self.pool.shutdown(wait=True, cancel_futures=True)
        # a merge in progress sees `stopping`, takes itself back and goes to the queue again
        self.merge_pool.shutdown(wait=True, cancel_futures=True)
        self.delivery_pool.shutdown(wait=True, cancel_futures=True)
        self.epic_pool.shutdown(wait=True, cancel_futures=True)

    def run_forever(self) -> int:
        code = self.start()
        if code:
            return code
        try:
            self.loop()
        finally:
            self.stop()
        return 0
