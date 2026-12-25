"""Read identity inside the container and preserve fail-closed stops across restarts."""
import asyncio
from contextlib import closing
import fcntl
import os
from pathlib import Path
import signal
import sqlite3
import sys
import time

private = Path("/private")
state = Path("/state")
halted = state / "halted"
heartbeat = Path("/tmp/bridge-sync")
MAX_AGE = 45


class Readiness:
    """Keep the marker locked only during a synced session, on container tmpfs."""
    def __init__(self):
        self.file = None

    def synced(self):
        if self.file is None:
            # Discard stale timestamps before acquiring the lock. Process exit
            # releases it even after SIGKILL. Never write to the durable journal.
            self.file = heartbeat.open("w")
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.file.seek(0)
        self.file.write(str(time.monotonic_ns()))
        self.file.truncate()
        self.file.flush()

    def disconnect(self):
        if self.file is not None:
            self.file.close()
            self.file = None


def healthy():
    if halted.exists():
        return False
    try:
        with heartbeat.open() as marker:
            try:
                fcntl.flock(marker, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                age = time.monotonic_ns() - int(marker.read(32))
                return 0 <= age < MAX_AGE * 1_000_000_000
    except (OSError, ValueError):
        pass
    return False


async def serve(worker):
    # Cancel through the existing stream, QUIC endpoint and journal cleanup paths.
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    await worker.main(Readiness())


def check_drained(binding):
    # Never initialize a missing journal or acknowledge work during inspection.
    with (state / "lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        uri = (state / "journal.sqlite").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if db.execute("SELECT binding FROM identity WHERE id=1").fetchone() != (binding,):
                sys.exit("Journal belongs to a different node, bot or Site.")
            if db.execute("""
                SELECT EXISTS (SELECT 1 FROM events WHERE finished IS NULL)
                    OR EXISTS (SELECT 1 FROM receipts)
                    OR EXISTS (SELECT 1 FROM commands c
                        LEFT JOIN photos p USING(kind,id)
                        LEFT JOIN events e ON c.kind='reply' AND c.id=e.id
                        WHERE c.committed=0 AND coalesce(p.failed,0)=0 AND e.finished IS NULL)
            """).fetchone()[0]:
                sys.exit("Journal has unresolved work. Reconcile with the active deployment before switching.")
    print("Journal matches and is drained. Check the gateway and node separately.")


def main():
    os.umask(0o077)
    if sys.argv[1:] == ["health"]:
        sys.exit(0 if healthy() else 1)
    drained = sys.argv[1:] == ["check-drained"]
    check = drained or sys.argv[1:] == ["check"]
    if sys.argv[1:] and not check:
        sys.exit("Expected no arguments, check, check-drained or health.")
    if check and halted.exists():
        sys.exit("Worker halted. Review the existing state before restart.")
    if not halted.exists():
        try:
            import worker

            node, bot = (private / "identity").read_text().splitlines()
            os.environ.update(
                PEPPER_NODE_ID=node, PEPPER_BOT_ID=bot,
                BRIDGE_URL=(private / "origin").read_text().strip(),
                PEPPER_BOT_TOKEN_FILE=str(private / "bot"),
                BRIDGE_SITE_TOKEN_FILE=str(private / "site"),
                BRIDGE_WORKER_TOKEN_FILE=str(private / "worker"),
                BRIDGE_STATE_DIR=str(state),
            )
            if check:
                info = state.stat()
                if (not state.is_dir() or state.is_symlink() or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or not os.access(state, os.W_OK | os.X_OK)):
                    sys.exit("Expected a private, writable state directory owned by the worker.")
                node, bot, url, *_ = worker.configuration()
                if drained:
                    return check_drained(f"{node}/{bot}/{url}")
                print("Worker configuration valid. Connectivity was not tested.")
                return
            asyncio.run(serve(worker))
        except asyncio.CancelledError:
            return
        except BlockingIOError:
            # A second container must never poison the running worker's journal.
            sys.exit("Worker resource busy. Check for a second instance.")
        except Exception:
            # Never log exception text, which could contain a credential or message.
            if check:
                sys.exit("Invalid worker configuration. Check mounts, file modes and settings.")
            halted.touch()
    print("Bridge halted. Check configuration and protocol before restarting.", file=sys.stderr)
    while True:
        signal.pause()


if __name__ == "__main__":
    main()
