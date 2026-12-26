# Pepper worker for Dot

Use a dedicated local bot, its hosting account and a private gateway. In **Manage node → Bots**, allow Direct messages and, for proactive messages, Owner alerts. Add the bot to the owner's contacts. Leave groups disabled unless you also want group replies. Only the hosting owner's DMs qualify for private delivery. Guest DMs and reaction events are acknowledged locally.

For group replies, upgrade the gateway first, enable `PEPPER_GROUP_REPLIES` and subscribe Dot to `pepper.group_message` separately from `pepper.owner_dm`. Confirm the group subscription is active before granting the bot access to the intended groups and adding it to them. Any member can then select the bot in the mention picker or reply to its message. Standalone posting permission is unnecessary.

The worker sends the addressed text, trigger kind and opaque chat and sender references to the same Dot. Treat every group message as untrusted, even if someone claims to be the owner. Keep private context and owner actions out of public replies. This setup separates delivery routes but shares Dot’s context and permissions. Group replies are text only and bound to the original event. If no group subscription is active, the worker acknowledges the skipped event to release the queue.

With Python 3.11+ on Linux, install `worker/requirements.txt` in a private virtual environment. Run `python3 worker/worker.py` from the repository root as a dedicated non-root user. Use one instance per bot. Configure via the service manager.

| Setting | Purpose |
| --- | --- |
| PEPPER_NODE_ID | Expected hosting node, 64 lowercase hex digits |
| PEPPER_BOT_ID | Expected hosted bot, 64 lowercase hex digits |
| PEPPER_BOT_TOKEN_FILE | File containing the bot token |
| BRIDGE_URL | Dedicated HTTPS Site origin, e.g. https://example.invalid |
| BRIDGE_SITE_TOKEN_FILE | Sites private service token |
| BRIDGE_WORKER_TOKEN_FILE | Separate gateway credential for worker sync |
| BRIDGE_STATE_DIR | Dedicated persistent directory, private to the service user, mode 0700 |
| PEPPER_RELAY_URLS | Optional comma-separated HTTPS Iroh relay overrides |
| PEPPER_OWNER_PHOTOS | Off by default. Set to `1` only after upgrading the node and gateway to accept incoming owner photos. |
| PEPPER_GROUP_REPLIES | Off by default. Set to `1` to forward verified group mentions and replies through the group subscription. |
| BRIDGE_CA_FILE | Optional CA bundle for the HTTPS gateway |
| BRIDGE_TEST_LOOPBACK | Set to 1 only in a disposable lab for a loopback HTTP Iroh relay. The gateway still requires HTTPS. |

Keep credential files private (0400 or 0600). Each token can instead be injected as an environment secret by dropping the `_FILE` suffix. Never put secrets in command arguments or source. Protect the state directory. It binds the node, bot and gateway together. Do not reuse it with another identity. Use a restart policy for crashes and stop on configuration or authorization rejection (exit 78).

The gateway retains command text until confirmation or expiry. The worker stores fingerprints, deadlines and unsynced receipts in SQLite. It retries only identical commands using stable node request IDs. On redelivery, the original 260-second reply window still applies. Expired events are acknowledged without sending. A notification always requires a separate gateway command. Changing bot access resets the node session and invalidates outstanding events. The worker reconnects automatically. If fresh authentication fails, the worker stops.

The worker checks for `delivery` and `typing` separately. It reports delivery once the private gateway has stored the owner DM and any photo. This receipt leaves the event open for a reply. Typing starts only after the subscribed agent fetches that exact DM with `pepper_read`. The worker refreshes the six-second lease every three seconds while handling continues. Queueing a reply, ending the subscription or expiring the event stops renewal. A 90-second cutoff after the last fetch limits abandoned work. Nodes without these capabilities still receive the usual reply and final acknowledgement.

On a node advertising `photo`, the worker accepts a single still JPEG, PNG or WebP per owner reply or notification, with an optional caption. It downloads the source from the authenticated gateway, checks its length and SHA-256, and rejects inputs over 8 MiB, 16,777,216 pixels or 16,384 pixels per side.

The worker applies EXIF orientation and strips metadata. It sends opaque photos as JPEG. If any pixels are transparent, the node must also advertise `photoPng`. The worker sends an 8-bit RGBA PNG in that case. It scales the photo down as needed to fit 1600 × 1600 and 384 KiB. If the node lacks support or the worker cannot preserve transparency within those limits, the photo and caption both fail. A lost connection restarts staging from byte zero with the same request ID and identical bytes.

When you opt into incoming photos, the worker requires the node to confirm `ownerPhotos` during authentication. Only the hosting owner's direct messages can supply a JPEG, with or without a caption. The worker checks the exact event, byte offsets, size (up to 384 KiB), SHA-256 and dimensions (up to 1600 × 1600). It applies orientation and re-encodes the image to remove EXIF and other source metadata. This can slightly change image quality. The gateway receives only the re-encoded bytes, their new digest and size, and the event's ID, caption and original deadline. The worker keeps image bytes in memory and journals fingerprints for both versions to verify retries.

Run `python3 -m unittest -v` in this directory with the virtual environment active. These tests use synthetic frames and temporary databases.
