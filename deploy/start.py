"""Read identity inside the container and preserve fail-closed stops across restarts."""
import asyncio
import fcntl
import os
from pathlib import Path
import signal
import sys

private = Path("/private")
state = Path("/state")
halted = state / "halted"


def healthy():
    # Local liveness only. The worker owns this lock while reconnecting too.
    if halted.exists() or not (state / "lock").is_file():
        return False
    with (state / "lock").open() as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


async def serve(worker):
    # Cancel through the existing stream, QUIC endpoint and journal cleanup paths.
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    await worker.main()


def main():
    os.umask(0o077)
    if sys.argv[1:] == ["health"]:
        sys.exit(0 if healthy() else 1)
    check = sys.argv[1:] == ["check"]
    if sys.argv[1:] and not check:
        sys.exit("Expected no arguments, check or health.")
    if check and halted.exists():
        sys.exit("Worker halted. Review the existing state before restart.")
    if not halted.exists():
        try:
            import worker

            node, bot = (private / "identity").read_text().splitlines()
            os.environ.update(
                CODENAME_NODE_ID=node, CODENAME_BOT_ID=bot,
                BRIDGE_URL=(private / "origin").read_text().strip(),
                CODENAME_BOT_TOKEN_FILE=str(private / "bot"),
                BRIDGE_SITE_TOKEN_FILE=str(private / "site"),
                BRIDGE_WORKER_TOKEN_FILE=str(private / "worker"),
                BRIDGE_STATE_DIR=str(state),
            )
            if check:
                info = state.stat()
                if (not state.is_dir() or state.is_symlink() or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or not os.access(state, os.W_OK | os.X_OK)):
                    sys.exit("Expected a private, writable state directory owned by the worker.")
                worker.configuration()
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
