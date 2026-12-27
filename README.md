# Dot ↔ Pepper

Pepper is a self-hosted messenger. This repository connects a Pepper bot to its owner's Dot. By default, a worker receives the owner's direct message from a Pepper node, hands it to a private Dot gateway and returns Dot's reply to the same chat. The gateway and worker are both here; the [Pepper node and clients](https://github.com/friendlyventures/pepper-source) are separate. Dot can also send a separate alert when the owner grants permission.

You need a Pepper node with the [bot protocol](https://docs.peppermessenger.com/bots/v1/), a dedicated bot, a private ChatGPT Site for the gateway and Docker Compose for the worker. The worker image supports Linux AMD64 and ARM64. You can [build and test](#build-and-test) this checkout without connecting either service.

To receive transparent graphics from Dot, use a node advertising both `photo` and `photoPng`. The [worker](worker/README.md) sends transparent artwork as PNG and opaque photos as JPEG. Photos sent to Dot use JPEG.

```text
Owner DM ⇄ Pepper node ⇄ Iroh worker ⇄ Private Site ⇄ Dot
             pinned ID       journal       MCP Events
```

The container runs the outbound-only worker on Linux AMD64 and ARM64. It opens no server ports. The [gateway](gateway/README.md) runs separately on a private ChatGPT Site. The Site sends an opaque event ID to wake Dot. Only the authorized subscriber can fetch that message before its deadline. Guest DMs stay outside the gateway.

For [optional group conversations](gateway/README.md#group-conversations), set up the independent group subscription and set `PEPPER_GROUP_REPLIES` to `"1"` in Compose. Once the admin allows a group and adds the bot, any member can select it in the mention picker or reply to it. The same personal Dot answers publicly in that group.

## Install

1. Set up the [private gateway and subscription](gateway/README.md). Use a dedicated bot with direct messages enabled, groups disabled and owner alerts only if needed. Use one worker per bot.
2. Download [compose.yaml](compose.yaml). Use a Pepper node advertising `pepper/bot/1` and a matching gateway. Compose enables owner photos by default. Set `PEPPER_OWNER_PHOTOS` to `"0"` for text input only.
3. Provision the following paths on encrypted storage, relative to the Compose project directory. On Yeet these belong in the service's data directory. Use UID and GID 20001, mode 0700 for directories and 0600 for files. Keep all values out of Git, command arguments, logs and the image.

| Path | Contents |
| --- | --- |
| `private/identity` | Pinned node ID on line one and bot ID on line two, each 64 lowercase hex digits |
| `private/origin` | Private Site HTTPS origin, without a path |
| `private/bot` | Dedicated Pepper bot token |
| `private/site` | Private Site service credential |
| `private/worker` | Independent credential matching the Site's `BRIDGE_WORKER_TOKEN` |
| `state/` | Writable journal directory, empty on first install |

4. Start the service. With Docker Compose, validate the mounts and configuration first.

```sh
docker compose pull
docker compose run --rm --no-deps worker check
docker compose up -d
docker compose ps
```

On Yeet, use the same service name across upgrades. The example assumes the protected data directories above already exist.

```sh
yeet run pepper-inbox compose.yaml --net=svc --snapshots=off
yeet status pepper-inbox
```

## Operations

- Compose follows `ghcr.io/friendlyventures/dot-pepper-bridge:latest`. Keep `private/` and the entire `state/` directory on upgrades and rollbacks. Stop an old instance before moving hosts. A filesystem lock only protects one journal.
- Docker health requires a fresh authenticated gateway sync in the current node session. Verify the subscription and photo capabilities separately using `pepper_status`. Confirm delivery with one private owner DM. Subscription renewal runs through the subscriber and Site independently of the worker.
- A connection outage triggers backoff. A fatal protocol, identity or access error leaves `state/halted` to prevent endless retries. Stop the service, correct the cause, then remove only that marker and restart. Preserve the journal. For a different identity use a fresh installation.
- For rollback, restore the previous compatible image reference and redeploy the same Compose service. Never run two consumers against a bot. See [worker behavior](worker/README.md) for retry, privacy and media limits.

## Backup and restore

Keep the same owner, node ID, bot ID, private Site origin and D1 binding. A different Site or bot needs a fresh installation.

1. Pause new requests and proactive alerts. Leave the worker connected until the node queue, uploads and receipts have drained. Check for pending work in the private Site database. Keep existing subscriptions active.

   ```sql
   SELECT
     (SELECT count(*) FROM bridge_queue WHERE status='active'
       OR incoming IS NOT NULL OR outgoing IS NOT NULL) AS queued,
     (SELECT count(*) FROM bridge_inputs) AS inputs,
     (SELECT count(*) FROM bridge_photos) AS photos;
   ```

2. Once all three counts reach zero, stop the worker and disable any automatic restarts. Run `docker compose run --rm --no-deps worker check-drained` against the existing mounts. If this fails, resolve the journal issue before continuing.
3. Back up the complete `private/` and `state/` directories together on encrypted storage. Preserve ownership and permissions. Never rewind a journal after a delivery was acknowledged.
4. Restore the directories, repeat `check-drained` and start one worker. Check `pepper_status` for connectivity, photo support and the expected subscriptions. If a subscription has expired, [authorize it again](gateway/README.md#install). Verify one threaded owner reply.

## Optional Yeet rollback timer

Use `yeet docker update pepper-inbox` with the supplied Compose file for manual updates. Install the following timer only if you want it to manage the image instead.

The [Yeet timer](deploy/yeet-update) runs locally every five minutes. Its host user has Docker and Yeet administrator access. Install only reviewed code. The timer uses an isolated network namespace and local sockets. The worker has access to neither socket. Worker releases cannot replace the host script.

Use the single-worker Compose file in a service directory with persistent `private/` and `state/` mounts. Bootstrap with a verified release digest from the publishing workflow, then install the timer. Replace `DIGEST` with the complete `sha256:…` manifest digest.

```sh
sed 's/bridge:latest$/bridge:latest@DIGEST/' compose.yaml > bootstrap.yaml
yeet run pepper-inbox bootstrap.yaml --net=svc --snapshots=off
yeet run pepper-inbox-update ./deploy/yeet-update --cron='*/5 * * * *' --run-as=yeet --sandbox=off --net=iso --snapshots=off
```

Each run pulls the configured tag and compares immutable image IDs. Only a newer stable version can replace a healthy worker. The timer saves the previous image locally and submits the existing Compose file to Yeet with only the digest changed. A pinned `latest@sha256:…` in the live service prevents tag changes during deployment or an unrelated restart.

The worker gets up to 165 seconds to reconnect and stay healthy for 15 seconds. Failure restores the previous image and records the failed digest in the timer's `rollout.json`. An interrupted rollout is rolled back on the next run. Recovery never rewinds the message journal or clears an authorization halt. If recovery itself fails, inspect the service and its credentials before clearing any halt. Use `yeet logs pepper-inbox-update` for the rollout history and `yeet disable pepper-inbox-update` before manual maintenance. Resume with `yeet enable pepper-inbox-update`.

## Build and test

Use Node.js 24+ with SQLite and Docker BuildKit.

```sh
node --test gateway/*.test.mjs
python3 deploy/test_rollout.py
docker compose config --quiet
docker build -t bridge:check .
docker run --rm -i --network none --read-only --tmpfs /tmp:mode=1777,noexec,nosuid,nodev,size=16m --entrypoint python bridge:check -B - < deploy/test_entrypoint.py
```

The image build verifies wheel hashes and runs the worker tests offline. For a disposable Iroh session, run the [Pepper acceptance test](https://github.com/friendlyventures/pepper-source/tree/main/examples/dot-bridge) against this checkout.

## Contribute and release

See [CONTRIBUTING.md](CONTRIBUTING.md) for the relevant checks and review guidance. For protocol or privacy changes, describe what the Pepper node, worker, private Site and Dot can each see. Report vulnerabilities privately through [SECURITY.md](SECURITY.md). This repository is licensed under [Apache 2.0](LICENSE); third-party attribution is in [NOTICE](NOTICE).

Tag a release as `vX.Y.Z`. GitHub Actions tests the gateway and image, then publishes `X.Y.Z` and `latest` to GHCR for the newest stable tag. A worker release leaves the private Site unchanged.
