# Dot ↔ Pepper

Connect a Pepper bot to its hosting owner's Dot. Send a message or photo to the bot and receive a threaded reply. Dot can also send a separate alert when the owner grants permission.

```text
Owner DM ⇄ Pepper node ⇄ Iroh worker ⇄ Private Site ⇄ Dot
             pinned ID       journal       MCP Events
```

The public container runs the outbound-only worker on Linux AMD64 and ARM64. It opens no server ports. The [gateway](gateway/README.md) runs separately on a private ChatGPT Site. The Site sends an opaque event ID to wake Dot. Only the authorized subscriber can fetch that message before its deadline. Guest DMs stay outside the gateway.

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

## Moving a stopped bridge or changing subscription names

Keep the same owner, node ID, bot ID, private Site project, exact HTTPS origin and D1 binding. The owner principal, delivery history and deduplication records must travel together. A different Site or bot requires a fresh installation.

1. Pause new requests and proactive alerts. Keep the current worker, Site and subscriber connected until all pending messages, photo uploads and receipts finish. Check the node queue too. Stop the worker and disable any restart or update job for the old service.
2. If event names or encryption contexts change, stop monitoring both events through the current subscriber **before** replacing the gateway. Confirm the grants have been removed. Use this read-only query on the private Site database. Every count must be zero. Resume the original stack to reconcile outstanding work if needed. Never copy encrypted payloads or subscription callbacks to a different namespace.

   ```sql
   SELECT
     (SELECT count(*) FROM bridge_queue WHERE status='active'
       OR incoming IS NOT NULL OR outgoing IS NOT NULL) AS queued,
     (SELECT count(*) FROM bridge_inputs) AS inputs,
     (SELECT count(*) FROM bridge_photos) AS photos,
     (SELECT count(*) FROM dm_subscription) AS owner_grants,
     (SELECT count(*) FROM group_subscription) AS group_grants;
   ```

3. Preserve the entire stopped `state/` and `private/` directories with their original permissions. Run `docker compose run --rm --no-deps worker check-drained` against the existing mounts before starting the replacement. This offline check refuses a busy, missing, mismatched or undrained journal. It never creates a new journal. Keep the original available offline for recovery.
4. For a gateway change, rotate `BRIDGE_WORKER_TOKEN` and its matching `private/worker` file together. Keep the bot token and Site identity. Publish the matching gateway privately, refresh the Dot plugin tools and [authorize the new subscriptions](gateway/README.md#install). Confirm `pepper_status` shows an active owner subscription. Enable the separate group grant only if previously authorized.
5. Start a single worker. Check connectivity, owner photos, a threaded reply and, if enabled, one public group reply. Confirm the subscription refresh deadline advances on renewal. Reopen traffic only after the smoke test. If reverting before that point, stop the replacement, drain it and repeat this process for the previous matching pair. Never rewind an acknowledged journal or reissue a notification with a new ID.

## Optional Yeet rollback timer

Use `yeet docker update pepper-inbox` with the supplied Compose file for manual updates. Install the following timer only if you want it to manage the image instead.

The [Yeet timer](deploy/yeet-update) runs locally every five minutes. Its host user has Docker and Yeet administrator access. Install only reviewed code. The timer uses an isolated network namespace and local sockets. The worker has access to neither socket. Worker releases cannot replace the host script.

Use the single-worker Compose file on the default MiniLab service root. Bootstrap with a verified release digest from the publishing workflow, then install the timer. Replace `DIGEST` with the complete `sha256:…` manifest digest.

```sh
sed 's/bridge:latest$/bridge:latest@DIGEST/' compose.yaml > bootstrap.yaml
yeet run pepper-inbox bootstrap.yaml --net=svc --snapshots=off
yeet run pepper-inbox-update ./deploy/yeet-update --cron='*/5 * * * *' --run-as=yeet --sandbox=off --net=iso --snapshots=off
```

Each run pulls the public tag and compares immutable image IDs. Only a newer stable version can replace a healthy worker. The timer saves the previous image locally and submits the existing Compose file to Yeet with only the digest changed. A pinned `latest@sha256:…` in the live service prevents tag changes during deployment or an unrelated restart.

The worker gets up to 165 seconds to reconnect and stay healthy for 15 seconds. Failure restores the previous image and records the failed digest in the timer's `rollout.json`. An interrupted rollout is rolled back on the next run. Recovery never rewinds the message journal or clears an authorization halt. If recovery itself fails, inspect the service and its credentials before clearing any halt. Use `yeet logs pepper-inbox-update` for the rollout history and `yeet disable pepper-inbox-update` before manual maintenance. Resume with `yeet enable pepper-inbox-update`.

## Development and releases

Use Node.js 24+ with SQLite and Docker BuildKit.

```sh
node --test gateway/*.test.mjs
docker build -t bridge:check .
docker run --rm -i --network none --read-only --tmpfs /tmp:mode=1777,noexec,nosuid,nodev,size=16m --entrypoint python bridge:check -B - < deploy/test_entrypoint.py
```

The image build verifies wheel hashes and runs the worker tests offline. For a disposable Iroh session, run the [Pepper acceptance test](https://github.com/friendlyventures/pepper/tree/main/examples/dot-bridge) against this checkout.

Tag a release as `vX.Y.Z`. GitHub Actions tests the gateway and image, then publishes `X.Y.Z` and `latest` to GHCR for the newest stable tag. A worker release leaves the private Site unchanged.
