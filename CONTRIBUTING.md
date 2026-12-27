# Contributing to Dot ↔ Pepper

The [gateway](gateway/README.md) runs in a private ChatGPT Site; the [worker](worker/README.md) connects it to one Pepper bot. Read both guides before changing the event or media protocol. Keep the owner-only boundary, pinned identities, bounded queues and replay behavior explicit. Do not include real bot credentials, Site origins, message contents or journal files in a pull request.

Run the commands in [Build and test](README.md#build-and-test) for changes to this repository. Add a focused regression test for changes to authorization, event delivery, media limits or recovery. A live end-to-end test needs your own Pepper node and private Site; state in the PR whether you ran it and what you observed.

Open a pull request with the behavior change, relevant checks and any compatibility limit for older Pepper nodes. For a suspected vulnerability, use [SECURITY.md](SECURITY.md) before public discussion. Contributions are licensed under [Apache 2.0](LICENSE).
