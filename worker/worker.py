"""Pepper/Dot bridge for owner DMs and optional addressed group messages."""
import asyncio
import base64
import contextlib
import fcntl
import hashlib
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import ssl
import stat
import sys
import time
from urllib.parse import urlsplit
from uuid import UUID
import warnings

import iroh
from PIL import Image, ImageOps

ALPN = b"pepper/bot/1"
RELAYS = "https://use1-1.relay.n0.iroh.link./,https://usw1-1.relay.n0.iroh.link./"
LIMIT = 65536
WINDOW_MS = 260_000
HEARTBEAT = 15
MAX_SOURCE = 8 * 1024 * 1024
MAX_PIXELS = 16_777_216
MAX_PHOTO = 393216
CHUNK = 32768
# Pillow raises before WebP canvas allocation at twice this threshold.
Image.MAX_IMAGE_PIXELS = MAX_PIXELS // 2


class Stop(Exception):
    """Only pass fixed diagnostic text, never remote errors or data."""


class Rejected(Stop):
    """Explicit node rejection. The stream is closed."""


class Unauthorized(Stop):
    """Bad credentials at sign-in or an invalidated session after sign-in."""


class Reauthenticate(Exception):
    """An established session was invalidated. Retry with fresh authentication."""


class InvalidPhoto(Exception):
    """Fail one queue item without stopping the bridge."""


class RetryGateway(Exception):
    """Transient gateway failure. Preserve the outstanding command."""


def require(ok, reason="Protocol violation"):
    if not ok:
        raise Stop(reason)


def now():
    return time.time_ns() // 1_000_000


def encode(data):
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    require(len(raw) <= LIMIT)
    return raw


def decode(raw):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs))
        return obj

    require(len(raw) <= LIMIT)
    obj = json.loads(raw.decode(), object_pairs_hook=unique)
    require(isinstance(obj, dict))
    return obj


def secret(name):
    path = os.getenv(name + "_FILE")
    require(not (path and name in os.environ), "Ambiguous credentials")
    if path:
        with Path(path).open() as f:
            info = os.fstat(f.fileno())
            require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077,
                    "Credential file must be private")
            raw = f.read(8195)
            require(len(raw) <= 8194, "Credential file too large")
            token = raw.rstrip("\r\n")
    else:
        token = os.environ[name]
    require(re.fullmatch(r"[!-~]{1,8192}", token), "Invalid credential")
    return token


def origin(url, loopback=False):
    require(not re.search(r"[\s\\?#@\x00-\x1f\x7f]", url), "Invalid endpoint")
    u = urlsplit(url)
    require(u.hostname and u.port != 0 and u.path in ("", "/") and (
        u.scheme == "https" or loopback and u.scheme == "http" and u.hostname in ("127.0.0.1", "::1")
    ), "Expected HTTPS origin")
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    require("%" not in host and u.netloc.lower() == host + (f":{u.port}" if u.port else ""),
            "Invalid endpoint authority")
    return u


class Gateway:
    def __init__(self, url, site, worker):
        self.url = origin(url)
        self.context = ssl.create_default_context(cafile=os.getenv("BRIDGE_CA_FILE"))
        self.headers = {
            "Content-Type": "application/json",
            "OAI-Sites-Authorization": "Bearer " + site,
            "Authorization": "Bearer " + worker,
        }

    @contextlib.contextmanager
    def post(self, path, body, headers=None):
        # No ambient HTTP proxy, redirects or cookies. Never forward credentials.
        with contextlib.closing(http.client.HTTPSConnection(
                self.url.hostname, self.url.port, context=self.context, timeout=6)) as conn:
            payload = body if isinstance(body, bytes) else encode(body)
            conn.request("POST", path, payload, self.headers | (headers or {}))
            response = conn.getresponse()
            if response.status in (408, 429) or response.status >= 500:
                raise ConnectionError
            yield response

    def input_photo(self, event, jpeg):
        headers = {
            "Content-Type": "image/jpeg",
            "X-Pepper-Event": event["id"],
            "X-Pepper-Expires": str(event["expiresAt"]),
        }
        with self.post("/bridge/input-photo", jpeg, headers) as response:
            require(response.status not in (401, 403), "Gateway rejected credentials")
            if response.status != 204:
                # Do not publish the event if the gateway hasn't stored its photo.
                raise RetryGateway

    def sync(self, body):
        with self.post("/bridge/sync", body, {"X-Pepper-Activity": "1"}) as response:
            require(response.status == 200 and response.headers.get_content_type() == "application/json",
                    "Gateway rejected sync")
            data = decode(response.read(LIMIT + 1))
            require(set(data) in ({"command"}, {"command", "activity"}))
            return data

    def photo(self, cmd, photo_png):
        meta = cmd["photo"]
        with self.post("/bridge/photo", {"kind": cmd["kind"], "id": cmd["id"],
                                         "sha256": meta["sha256"]}) as response:
            if response.status != 200 or response.headers.get_content_type() != "application/octet-stream":
                raise InvalidPhoto
            raw = response.read(meta["size"] + 1)
        if len(raw) != meta["size"] or hashlib.sha256(raw).hexdigest() != meta["sha256"]:
            raise InvalidPhoto
        return normalize(raw, photo_png=photo_png)


def transparent_png(rgba):
    ImageOps.exif_transpose(rgba, in_place=True)
    rgba.info.clear()
    # A 300px RGBA square fits the limit even for incompressible pixels.
    for side in (1600, 1280, 1024, 800, 640, 480, 384, 300):
        rgba.thumbnail((side, side), Image.Resampling.LANCZOS)
        if rgba.getchannel("A").getextrema()[0] == 255:
            # Resizing lost all transparency. Never substitute an opaque photo.
            raise InvalidPhoto
        out = BytesIO()
        rgba.save(out, "PNG")
        if out.tell() <= MAX_PHOTO:
            return out.getvalue()
    raise InvalidPhoto


def normalize(raw, *, jpeg_size=None, photo_png=False):
    # Never inherit source metadata. Restrict plugins before parsing, bound
    # dimensions before loading, and handle pathological inputs as one bad job.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            formats = ("JPEG",) if jpeg_size is not None else ("JPEG", "PNG", "WEBP")
            with Image.open(BytesIO(raw), formats=formats) as src:
                if ((jpeg_size is not None and (src.format != "JPEG" or src.size != jpeg_size))
                        or src.width * src.height > MAX_PIXELS or max(src.size) > 16384
                        or getattr(src, "n_frames", 1) != 1):
                    raise InvalidPhoto
                # Expand palette and color-key transparency before resizing.
                # An alpha channel alone does not mean any pixels use it.
                if src.has_transparency_data:
                    rgba = src.convert("RGBA")
                    if rgba.getchannel("A").getextrema()[0] < 255:
                        if not photo_png:
                            raise InvalidPhoto
                        return transparent_png(rgba)
                src.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                ImageOps.exif_transpose(src, in_place=True)
                rgb = src.convert("RGB")
                rgb.info.clear()
        for side in (1600, 1280, 1024, 800, 640):
            rgb.thumbnail((side, side), Image.Resampling.LANCZOS)
            for quality in (88, 78, 68):
                out = BytesIO()
                rgb.save(out, "JPEG", quality=quality, subsampling=2)
                if out.tell() <= MAX_PHOTO:
                    return out.getvalue()
    except Exception:
        # Decoder exceptions and warnings can contain untrusted metadata.
        raise InvalidPhoto from None
    raise InvalidPhoto


def photo_deadline(cmd, event, supported):
    meta = cmd["photo"]
    if not (supported and isinstance(meta, dict) and set(meta) == {"sha256", "size", "expiresAt"}
            and isinstance(meta["sha256"], str) and re.fullmatch("[0-9a-f]{64}", meta["sha256"])
            and type(meta["size"]) is int and 0 < meta["size"] <= MAX_SOURCE
            and type(meta["expiresAt"]) is int and isinstance(cmd["text"], str)
            and len(cmd["text"].encode(errors="surrogatepass")) <= 4000
            and not re.search(r"[\ud800-\udfff]", cmd["text"])):
        raise InvalidPhoto
    return min(meta["expiresAt"], event["expiresAt"]) if cmd["kind"] == "reply" else meta["expiresAt"]


def validate(command, event):
    require(isinstance(command, dict))
    if event and "group" in event and command.get("kind") != "notify":
        require(command.get("group") is True and command.get("id") == event["id"], "Unmatched group event")
        if command.get("kind") == "skip":
            require(set(command) == {"group", "kind", "id"})
            return
        require(command.get("kind") == "reply" and set(command) == {"group", "kind", "id", "text"})
    else:
        require(set(command) - {"photo"} == {"kind", "id", "text"})
    kind, key, text = command["kind"], command["id"], command["text"]
    if "photo" not in command:
        require(isinstance(text, str) and text.strip() and len(text.encode()) <= 4000)
    if kind == "reply":
        require(event and key == event["id"], "Unmatched reply")
    else:
        require(kind == "notify" and isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,100}", key))


class Journal:
    """Persist identity, immutable bindings and pending receipts, never plaintext."""
    def __init__(self, directory, identity):
        root = Path(directory)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = root.stat()
        require(not root.is_symlink() and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                "State directory must be private")
        self.lock = (root / "lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.db = sqlite3.connect(root / "journal.sqlite")
            self._init(identity)
        except BaseException:
            self.close()
            raise

    def _init(self, identity):
        self.db.executescript("""
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS identity(id INTEGER PRIMARY KEY, binding TEXT);
            CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, digest BLOB, expires INTEGER, finished TEXT);
            CREATE INDEX IF NOT EXISTS active_events ON events(expires) WHERE finished IS NULL;
            CREATE TABLE IF NOT EXISTS commands(kind TEXT, id TEXT, digest BLOB, committed INTEGER DEFAULT 0,
                                                PRIMARY KEY(kind,id));
            CREATE TABLE IF NOT EXISTS receipts(kind TEXT, id TEXT, PRIMARY KEY(kind,id));
            CREATE TABLE IF NOT EXISTS photos(kind TEXT, id TEXT, jpeg_sha TEXT, failed INTEGER DEFAULT 0,
                                              PRIMARY KEY(kind,id));
        """)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO identity VALUES(1,?)", (identity,))
            require(self.db.execute("SELECT binding FROM identity WHERE id=1").fetchone()[0] == identity,
                    "State belongs to another bridge")

    def close(self):
        if hasattr(self, "db"):
            self.db.close()
        self.lock.close()

    def event(self, frame):
        key = frame["eventId"]
        photo = frame.get("photo")
        fields = [frame[k] for k in ("chatId", "senderId", "messageId", "text")]
        if frame["kind"] != "dm":
            fields.append(frame["kind"])
        if photo is not None:
            fields.extend((photo["sha256"], photo["size"], photo["width"], photo["height"]))
        digest = hashlib.sha256(encode(fields)).digest()
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,NULL)", (key, digest, now() + WINDOW_MS))
            prior, expires, finished = self.db.execute(
                "SELECT digest,expires,finished FROM events WHERE id=?", (key,)).fetchone()
            require(prior == digest, "Changed event under same identity")
            # The node allows only one pending event, across all audiences.
            for (other,) in self.db.execute(
                    "SELECT id FROM events WHERE finished IS NULL AND id<>?", (key,)).fetchall():
                self._finish("expire", other)
        if finished:
            return None
        event = {"id": key, "text": frame["text"], "expiresAt": expires}
        if frame["kind"] != "dm":
            event["group"] = {k: frame[k] for k in ("kind", "chatId", "senderId")}
        return event

    def expire(self, *, revoked=False):
        with self.db:
            for (key,) in self.db.execute(
                    "SELECT id FROM events WHERE finished IS NULL AND (? OR expires<=?)",
                    (revoked, now())).fetchall():
                self._finish("expire", key)

    def withdraw(self, key):
        with self.db:
            self._finish("expire", key)

    def bind(self, cmd):
        kind, key = cmd["kind"], cmd["id"]
        # Preserve existing text digests. FE and FF cannot appear in UTF-8.
        payload = cmd["text"].encode()
        if "group" in cmd:
            payload += b"\xfe"
        if "photo" in cmd:
            meta = cmd["photo"]
            payload += b"\xff" + encode([meta["sha256"], meta["size"], meta["expiresAt"]])
        digest = hashlib.sha256(payload).digest()
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO commands(kind,id,digest) VALUES(?,?,?)", (kind, key, digest))
            prior, committed = self.db.execute(
                "SELECT digest,committed FROM commands WHERE kind=? AND id=?", (kind, key)).fetchone()
            if prior != digest and "photo" in cmd:
                raise InvalidPhoto
            require(prior == digest, "Changed command under same identity")
            return bool(committed)

    def stage(self, kind, key, sha):
        # The existing jpeg_sha column binds either encoded format across restarts.
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO photos(kind,id,jpeg_sha) VALUES(?,?,?)", (kind, key, sha))
            if self.db.execute("SELECT jpeg_sha,failed FROM photos WHERE kind=? AND id=?",
                               (kind, key)).fetchone() != (sha, 0):
                raise InvalidPhoto

    def failed(self, kind, key):
        return bool(self.db.execute("SELECT 1 FROM photos WHERE kind=? AND id=? AND failed=1",
                                    (kind, key)).fetchone())

    def fail(self, kind, key):
        with self.db:
            if not self.db.execute("SELECT 1 FROM commands WHERE kind=? AND id=? AND committed=1",
                                   (kind, key)).fetchone():
                self.db.execute("INSERT OR REPLACE INTO photos(kind,id,failed) VALUES(?,?,1)", (kind, key))
            self._finish(kind, key)

    def _finish(self, kind, key):
        if kind != "notify":
            self.db.execute("UPDATE events SET finished=? WHERE id=?", (kind, key))
        self.db.execute("INSERT OR IGNORE INTO receipts VALUES(?,?)", (kind, key))

    def commit(self, kind, key):
        with self.db:
            self.db.execute("UPDATE commands SET committed=1 WHERE kind=? AND id=?", (kind, key))
            self._finish(kind, key)

    def receipt(self):
        row = self.db.execute("""SELECT kind,id,failed FROM receipts LEFT JOIN photos USING(kind,id)
                                 ORDER BY receipts.rowid LIMIT 1""").fetchone()
        if row:
            return dict(kind=row[0], id=row[1], **({"failed": True} if row[2] else {}))

    def delivered(self, receipt):
        with self.db:
            self.db.execute("DELETE FROM receipts WHERE kind=? AND id=?", (receipt["kind"], receipt["id"]))


async def frames(recv):
    buf = bytearray()
    while chunk := await recv.read(8192):
        buf.extend(chunk)
        while (end := buf.find(b"\n")) >= 0:
            frame = decode(buf[:end])
            del buf[:end + 1]
            if frame.get("type") == "error":
                if frame.get("code") == "unauthorized":
                    raise Unauthorized("Node rejected authorization")
                if frame.get("code") in ("busy", "unavailable"):
                    raise ConnectionError
                if frame.get("code") in ("invalid_frame", "forbidden"):
                    raise Rejected("Node rejected operation")
                raise Stop("Node rejected credential or operation")
            yield frame
        require(len(buf) <= LIMIT)
    raise ConnectionError


class Stream:
    """One outstanding node command. An event can race ping or notify."""
    def __init__(self, stream):
        self.send = stream.send()
        self.frames = frames(stream.recv())
        self.read = None
        self.incoming = None
        self.ping = asyncio.get_running_loop().time() + HEARTBEAT

    async def receive(self, timeout=None):
        if self.read is None:
            self.read = asyncio.create_task(anext(self.frames))
        done, _ = await asyncio.wait([self.read], timeout=timeout)
        if not done:
            return None
        task, self.read = self.read, None
        return task.result()

    async def call(self, data, expected, **ids):
        async with asyncio.timeout(10):
            await self.send.write_all(encode({**data, **ids}) + b"\n")
            frame = await self.receive()
            may_race = expected in ("notified", "pong") or (
                expected == "photo" and ids["requestId"].startswith("notify."))
            if may_race and frame.get("type") == "event":
                require(self.incoming is None)
                self.incoming = frame
                frame = await self.receive()
            if frame.get("type") != expected or any(frame.get(k) != v for k, v in ids.items()):
                if expected == "photo":
                    raise InvalidPhoto
                raise Stop("Mismatched node receipt")
            return frame

    async def heartbeat(self):
        await self.call({"type": "ping"}, "pong")
        self.ping = asyncio.get_running_loop().time() + HEARTBEAT

    async def ack(self, key):
        try:
            await self.call({"type": "ack"}, "acked", eventId=key)
        except Rejected:
            # Membership or the source message may disappear before ACK.
            # Reconnect and let the node select the next authorized event.
            raise ConnectionError from None

    async def gateway_call(self, fn, *args):
        # Keep pings running during DNS, slow downloads or image decoding.
        job = asyncio.create_task(asyncio.to_thread(fn, *args))
        try:
            while not job.done():
                done, _ = await asyncio.wait([job], timeout=max(0, self.ping - asyncio.get_running_loop().time()))
                if not done:
                    await self.heartbeat()
            try:
                return job.result()
            except (OSError, http.client.HTTPException):
                raise RetryGateway from None
        finally:
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    async def upload(self, request_id, photo, deadline):
        for offset in range(0, len(photo), CHUNK):
            if now() >= deadline:
                raise InvalidPhoto
            chunk = photo[offset:offset + CHUNK]
            receipt = await self.call({"type": "photo", "offset": offset,
                                       "data": base64.b64encode(chunk).decode("ascii")},
                                      "photo", requestId=request_id)
            if type(receipt.get("offset")) is not int or receipt["offset"] != offset + len(chunk):
                raise InvalidPhoto

    async def read_photo(self, event, meta):
        raw = bytearray()
        while len(raw) < meta["size"]:
            if now() >= event["expiresAt"]:
                raise InvalidPhoto
            offset = len(raw)
            try:
                part = await self.call({"type": "readPhoto"}, "readPhoto",
                                       eventId=event["id"], offset=offset)
            except Rejected:
                # The event may have been withdrawn. Only a fresh delivery
                # on a new authenticated session can authorize another read.
                raise ConnectionError from None
            expected = min(CHUNK, meta["size"] - offset)
            data = part.get("data")
            if (type(part.get("offset")) is not int or not isinstance(data, str)
                    or len(data) != 4 * ((expected + 2) // 3)):
                raise InvalidPhoto
            try:
                chunk = base64.b64decode(data, validate=True)
            except ValueError:
                raise InvalidPhoto from None
            if len(chunk) != expected or base64.b64encode(chunk).decode("ascii") != data:
                raise InvalidPhoto
            raw.extend(chunk)
        if (hashlib.sha256(raw).hexdigest() != meta["sha256"]
                or not raw.startswith(b"\xff\xd8") or not raw.endswith(b"\xff\xd9")):
            raise InvalidPhoto
        return normalize(raw, jpeg_size=(meta["width"], meta["height"]))

    async def close(self):
        if self.read is not None:
            self.read.cancel()
            await asyncio.gather(self.read, return_exceptions=True)
        await self.frames.aclose()


def is_owner(frame, owner_photos=False):
    require(frame.get("type") == "event")
    key = frame.get("eventId")
    require(isinstance(key, str) and str(UUID(key)) == key)
    if not (frame.get("kind") == "dm" and frame.get("owner") is True
            and "destinationId" not in frame and isinstance(frame.get("text"), str)
            and all(isinstance(frame.get(k), str) and frame[k].strip()
                    for k in ("chatId", "senderId", "messageId"))):
        return False
    if "photo" not in frame:
        return bool(frame["text"].strip())
    meta = frame["photo"]
    return (owner_photos and isinstance(meta, dict) and set(meta) == {"sha256", "size", "width", "height"}
            and isinstance(meta["sha256"], str) and re.fullmatch("[0-9a-f]{64}", meta["sha256"])
            and type(meta["size"]) is int and 0 < meta["size"] <= MAX_PHOTO
            and all(type(meta[side]) is int and 0 < meta[side] <= 1600 for side in ("width", "height")))


def is_group(frame):
    # is_owner already verified the frame type and event UUID. Never use
    # optional standalone posting rights to determine where to send a reply.
    return (frame.get("kind") in ("mention", "reply")
            and not frame.keys() - {"type", "kind", "eventId", "chatId", "senderId",
                                    "messageId", "text", "destinationId"}
            and all(isinstance(frame.get(k), str) and frame[k].strip() and len(frame[k]) <= 256
                    for k in ("chatId", "senderId", "messageId"))
            # JavaScript trim also treats BOM as whitespace. Reject blank
            # messages locally so untrusted input cannot halt gateway sync.
            and isinstance(frame.get("text"), str) and frame["text"].replace("\ufeff", "").strip()
            and len(frame["text"].encode()) <= 4000)


async def execute(wire, gateway, journal, command, event, caps):
    kind, key = command["kind"], command["id"]
    # Never let a previously failed photo become a caption-only retry.
    if journal.failed(kind, key):
        journal.fail(kind, key)
        return
    ids = {"requestId": kind + "." + key}
    if kind == "reply":
        ids["eventId"] = key
    data = {"type": kind, "text": command["text"]}
    staged = False
    deadline = None
    try:
        if "photo" in command:
            deadline = photo_deadline(command, event, "photo" in caps)
        if not journal.bind(command):
            if deadline is not None:
                if now() >= deadline:
                    raise InvalidPhoto
                photo = await wire.gateway_call(gateway.photo, command, "photoPng" in caps)
                if now() >= deadline:
                    raise InvalidPhoto
                sha = hashlib.sha256(photo).hexdigest()
                journal.stage(kind, key, sha)
                staged = True
                await wire.upload(ids["requestId"], photo, deadline)
                data["photoSha256"] = sha
                if now() >= deadline:
                    raise InvalidPhoto
            await wire.call(data, "replied" if kind == "reply" else "notified", **ids)
    except (InvalidPhoto, Rejected) as error:
        if "group" in command:
            # The bot or sender can lose access while Dot is responding.
            journal.withdraw(key)
            raise ConnectionError from None
        if isinstance(error, Rejected) and not staged:
            raise
        journal.fail(kind, key)
        if staged:
            # Discard partial staging before any subsequent command. The node
            # will redeliver an unacked event and the journal will skip it.
            raise ConnectionError from None
        return
    journal.commit(kind, key)


async def pump(wire, gateway, journal, owner_photos, caps, readiness):
    loop = asyncio.get_running_loop()
    groups = os.getenv("PEPPER_GROUP_REPLIES") == "1"
    poll = 0
    event = None
    input_jpeg = None
    while True:
        if wire.incoming is not None:
            frame, wire.incoming = wire.incoming, None
            require(event is None)
            eligible = is_owner(frame, owner_photos) or (groups and is_group(frame))
            event = journal.event(frame) if eligible else None
            delivered = typing = False
            if event and "photo" in frame:
                try:
                    # Bind the original JPEG to the node event, and the
                    # metadata-free JPEG to the gateway delivery separately.
                    input_jpeg = await wire.read_photo(event, frame["photo"])
                    sha = hashlib.sha256(input_jpeg).hexdigest()
                    journal.stage("input", event["id"], sha)
                    event["photo"] = {"sha256": sha, "size": len(input_jpeg)}
                except InvalidPhoto:
                    # Never send just the caption of an invalid photo.
                    journal.withdraw(event["id"])
                    input_jpeg = event = None
            if event is None:
                await wire.ack(frame["eventId"])
            poll = 0
        if event and now() >= event["expiresAt"]:
            journal.expire()
            await wire.ack(event["id"])
            event, input_jpeg, poll = None, None, 0
        if loop.time() >= wire.ping:
            await wire.heartbeat()
            continue
        if loop.time() >= poll:
            started = loop.time()
            if event is None:
                journal.expire()
            receipt = journal.receipt()
            body = {"photo": True} if "photo" in caps else {}
            if owner_photos:
                body["ownerPhotos"] = True
            if groups:
                body["groupReplies"] = True
            if event:
                body["event"] = event
            if receipt:
                body["done"] = receipt
            try:
                if input_jpeg is not None:
                    await wire.gateway_call(gateway.input_photo, event, input_jpeg)
                    input_jpeg = None
                    if now() >= event["expiresAt"]:
                        continue
                result = await wire.gateway_call(gateway.sync, body)
            except RetryGateway:
                poll = loop.time() + 2
                continue
            if receipt:
                journal.delivered(receipt)
            command = result["command"]
            if command is not None:
                validate(command, event)
            activity = result.get("activity")
            if activity is not None:
                require(event and "group" not in event
                        and isinstance(activity, dict) and set(activity) == {"id", "typing"}
                        and activity["id"] == event["id"] and type(activity["typing"]) is bool)
            if readiness is not None:
                readiness.synced()
            if event:
                if now() >= event["expiresAt"]:
                    continue
                # The gateway confirms the durable record (and any photo).
                # This is independent of consumption and safe on redelivery.
                if activity and "delivery" in caps and not delivered:
                    await wire.call({"type": "delivered"}, "delivered", eventId=event["id"])
                    delivered = True
                active = bool(activity and activity["typing"] and
                              not (command and command["kind"] == "reply"))
                if "typing" in caps and (typing or active) and now() < event["expiresAt"]:
                    echo = await wire.call({"type": "typing"}, "typing", eventId=event["id"], active=active)
                    require(echo["active"] is active)
                    typing = active
            # Refresh the six-second lease from fresh agent state. Never
            # keep the indicator alive on a timer during a gateway outage.
            poll = started + 3 if event and typing else loop.time() + (2 if event else 10)
            if command is None:
                if journal.receipt():
                    poll = 0
                continue
            kind, key = command["kind"], command["id"]
            if kind == "skip":
                # No active group subscription. Release the queue immediately.
                journal.withdraw(key)
                await wire.ack(key)
                event, poll = None, 0
                continue
            if kind == "reply" and "photo" not in command and now() >= event["expiresAt"]:
                continue
            try:
                await execute(wire, gateway, journal, command, event, caps)
            except RetryGateway:
                poll = loop.time() + 2
                continue
            if kind == "reply":
                await wire.ack(key)
                event = None
            poll = 0
            continue
        wait = min(poll, wire.ping) - loop.time()
        if event:
            wait = min(wait, (event["expiresAt"] - now()) / 1000)
        wire.incoming = await wire.receive(max(wait, 0))


async def session(conn, peer, bot, token, gateway, journal, readiness=None):
    require(conn.remote_id().to_bytes() == peer.to_bytes() and conn.alpn() == ALPN,
            "Unexpected node or protocol")
    async with asyncio.timeout(10):
        wire = Stream(await conn.open_bi())
    try:
        owner_photos = os.getenv("PEPPER_OWNER_PHOTOS") == "1"
        auth = {"type": "auth", "token": token}
        if owner_photos:
            auth["ownerPhotos"] = True
        ready = await wire.call(auth, "ready")
        require(ready.get("botId") == bot, "Unexpected bot identity")
        caps = ready.get("capabilities")
        require(isinstance(caps, list) and {"reply", "ack", "notify"}.issubset(caps),
                "Required bot capabilities unavailable")
        require(not owner_photos or "ownerPhotos" in caps, "Incoming photos unavailable")
        try:
            await pump(wire, gateway, journal, owner_photos, caps, readiness)
        except Unauthorized:
            # Editing access invalidates the session and old events without
            # rotating the token. Reconnect. A fresh auth rejection still stops.
            journal.expire(revoked=True)
            raise Reauthenticate from None
    finally:
        if readiness is not None:
            readiness.disconnect()
        await wire.close()


async def connect(endpoint, peer, relays):
    for url in relays:
        try:
            async with asyncio.timeout(15):
                return await endpoint.connect(iroh.EndpointAddr(peer, url, []), ALPN)
        except (iroh.IrohError, TimeoutError):
            continue
    raise ConnectionError


def configuration():
    node, bot = os.environ["PEPPER_NODE_ID"], os.environ["PEPPER_BOT_ID"]
    require(all(re.fullmatch("[a-f0-9]{64}", v) for v in (node, bot)), "Invalid node or bot ID")
    url = os.environ["BRIDGE_URL"].rstrip("/")
    token, site, worker = map(secret, ("PEPPER_BOT_TOKEN", "BRIDGE_SITE_TOKEN", "BRIDGE_WORKER_TOKEN"))
    require(len({token, site, worker}) == 3, "Use separate credentials")
    gateway = Gateway(url, site, worker)
    relays = [u.strip() for u in os.getenv("PEPPER_RELAY_URLS", RELAYS).split(",")]
    for relay in relays:
        origin(relay, os.getenv("BRIDGE_TEST_LOOPBACK") == "1")
    return node, bot, url, token, gateway, relays


async def main(readiness=None):
    os.umask(0o077)
    node, bot, url, token, gateway, relays = configuration()
    journal = Journal(os.environ["BRIDGE_STATE_DIR"], f"{node}/{bot}/{url}")
    iroh.iroh_ffi.uniffi_set_default_event_loop(asyncio.get_running_loop())
    peer = iroh.EndpointId.from_string(node)
    endpoint = await iroh.Endpoint.bind(iroh.EndpointOptions(
        preset=iroh.preset_minimal(), relay_mode=iroh.RelayMode.custom_from_urls(relays)))
    delay = 1
    try:
        while True:
            try:
                conn = await connect(endpoint, peer, relays)
                start = time.monotonic()
                try:
                    await session(conn, peer, bot, token, gateway, journal, readiness)
                finally:
                    conn.close(0, b"")
                    if time.monotonic() - start > 60:
                        delay = 1
            except Reauthenticate:
                # A policy edit after a successful sign-in must not inherit
                # an earlier busy lease's potentially minute-long backoff.
                delay = 1
                await asyncio.sleep(random.uniform(0.25, 0.75))
            except (iroh.IrohError, ConnectionError, TimeoutError):
                await asyncio.sleep(random.uniform(delay / 2, delay))
                delay = min(60, delay * 2)
    finally:
        await endpoint.close()
        journal.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        # Transport exceptions can contain request bodies, tokens or URLs.
        print("Bridge stopped. Check configuration, permissions and protocol.", file=sys.stderr)
        sys.exit(78)
