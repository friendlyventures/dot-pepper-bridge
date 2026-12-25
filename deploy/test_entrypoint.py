"""Run on stdin inside the finished worker image with networking disabled."""
import contextlib
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import start
import worker

with TemporaryDirectory() as home:
    start.private = Path(home) / "private"
    start.state = Path(home) / "state"
    start.halted = start.state / "halted"
    start.heartbeat = Path(home) / "heartbeat"
    start.private.mkdir(mode=0o700)
    start.state.mkdir(mode=0o700)
    origin = "https://example.invalid"
    node, bot = "a" * 64, "b" * 64
    for key, value in {"identity": node + "\n" + bot, "origin": origin, "site": "fake-site",
                       "bot": "fake-bot", "worker": "fake-worker"}.items():
        file = start.private / key
        file.write_text(value)
        file.chmod(0o600)
    sys.argv = ["start", "check"]
    start.main()
    token = start.private / "site"
    token.chmod(0o644)
    try:
        start.main()
    except SystemExit as err:
        assert err.code and "fake-site" not in str(err)
    else:
        raise AssertionError("accepted a world-readable credential")
    assert not list(start.state.iterdir())
    token.chmod(0o600)
    sys.argv = ["start", "check-drained"]

    def refused(reason):
        try:
            start.main()
        except SystemExit as err:
            assert reason in str(err)
        else:
            raise AssertionError("accepted an unsafe handoff")

    refused("Invalid worker configuration")
    assert not list(start.state.iterdir())
    binding = f"{node}/{bot}/{origin}"
    with contextlib.closing(worker.Journal(start.state, binding)) as journal:
        refused("busy")
        journal.bind({"kind":"notify", "id":"test", "text":"hello"})
    refused("unresolved work")
    with contextlib.closing(worker.Journal(start.state, binding)) as journal:
        journal.commit("notify", "test")
    refused("unresolved work")
    with contextlib.closing(worker.Journal(start.state, binding)) as journal:
        journal.delivered(journal.receipt())
    (start.private / "origin").write_text("https://other.invalid")
    refused("different node")
    (start.private / "origin").write_text(origin)
    original = (start.state / "journal.sqlite").read_bytes()
    start.main()
    assert original == (start.state / "journal.sqlite").read_bytes()
    sys.argv = ["start"]
    with contextlib.closing(worker.Journal(start.state, f"{node}/{bot}/{origin}")):
        assert not start.healthy()
        ready = start.Readiness()
        ready.synced()
        assert start.healthy()
        with patch("start.time.monotonic_ns", return_value=start.time.monotonic_ns() + 46_000_000_000):
            assert not start.healthy()
        start.halted.touch()
        assert not start.healthy()
        start.halted.unlink()
        try:
            start.main()
        except SystemExit as err:
            assert "busy" in str(err)
        else:
            raise AssertionError("second worker accepted")
        assert not start.halted.exists()
        assert start.healthy()
        ready.disconnect()
        assert not start.healthy()
        ready.synced()
        assert start.healthy()
        ready.disconnect()
    # A restart with the same journal cannot inherit the last fresh timestamp.
    with contextlib.closing(worker.Journal(start.state, f"{node}/{bot}/{origin}")):
        assert not start.healthy()
    assert not start.healthy()
