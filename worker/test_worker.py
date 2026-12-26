"""Protocol failure cases. All traffic stays in memory."""
import asyncio
import base64
import hashlib
from io import BytesIO
import os
import random
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import worker
from PIL import Image

EVENT = dict(type="event", kind="dm", eventId=str(uuid4()), owner=True,
             chatId="chat", senderId="sender", messageId="message", text="Hello 🌈")
REPLY = dict(kind="reply", id=EVENT["eventId"], text="Hi!")
GROUP = dict(type="event", kind="mention", eventId=str(uuid4()), destinationId="ignored",
             chatId="group", senderId="member", messageId="question", text="Hello")
READY = dict(type="ready", botId="bot", capabilities=["reply", "ack", "notify"])
PHOTOS = dict(READY, capabilities=READY["capabilities"] + ["photo"])
PNG_PHOTOS = dict(READY, capabilities=PHOTOS["capabilities"] + ["photoPng"])
OWNER_PHOTOS = dict(READY, capabilities=PHOTOS["capabilities"] + ["ownerPhotos"])


def picture(fmt="PNG", size=(20, 10), color="white", **params):
    out = BytesIO()
    Image.new("RGBA", size, color).save(out, fmt, **params)
    return out.getvalue()


def with_photo(raw, **fields):
    return {**REPLY, "text": "", **fields, "photo": {
        "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw), "expiresAt": 5000,
    }}


def photo_download(raw):
    gateway = MagicMock()
    response = gateway.post.return_value.__enter__.return_value
    response.status = 200
    response.headers.get_content_type.return_value = "application/octet-stream"
    response.read.return_value = raw
    return lambda cmd, enabled: worker.Gateway.photo(gateway, cmd, enabled)


def incoming(caption=""):
    out = BytesIO()
    size = (320, 220)
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "private description"
    pixels = random.Random(1).randbytes(size[0] * size[1] * 3)
    Image.frombytes("RGB", size, pixels).save(out, "JPEG", exif=exif, quality=90)
    raw = out.getvalue()
    meta = dict(width=size[0], height=size[1], size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    frame = dict(EVENT, text=caption, photo=meta)
    chunks = [dict(type="readPhoto", eventId=frame["eventId"], offset=i,
                   data=base64.b64encode(raw[i:i+32768]).decode()) for i in range(0, len(raw), 32768)]
    return frame, chunks


class Connection:
    """Feed frames through the real parser and exercise node stream ordering."""
    def __init__(self, *frames):
        self.frames = iter(frames)
        self.sent = []
        self.peer = Mock()

    def remote_id(self):
        return self.peer

    def alpn(self):
        return worker.ALPN

    async def open_bi(self):
        return self

    def send(self):
        return self

    def recv(self):
        return self

    async def read(self, _):
        frame = next(self.frames, None)
        return worker.encode(frame) + b"\n" if frame else b""

    async def write_all(self, raw):
        self.sent.append(worker.decode(raw))


class Worker(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock = patch("worker.now", return_value=1000).start()
        patch.dict(os.environ, PEPPER_OWNER_PHOTOS="0", PEPPER_GROUP_REPLIES="0").start()
        self.addCleanup(patch.stopall)

    async def run_session(self, conn, sync, error=ConnectionError, peer=None, photo=None, upload=None, progress=False):
        journal = worker.Journal(self.temp.name, "bridge")
        try:
            async with asyncio.timeout(2):
                with self.assertRaises(error):
                    await worker.session(conn, peer or conn.peer, "bot", "synthetic",
                                         Mock(sync=sync if progress else lambda b: {"command": sync(b)},
                                              photo=photo, input_photo=upload), journal)
        finally:
            journal.close()

    async def test_auth_gate(self):
        sync = Mock()
        conn = Connection()
        await self.run_session(conn, sync, worker.Stop, Mock())
        self.assertEqual(conn.sent, [])
        for f in (dict(READY, botId="wrong"), dict(type="error", code="unauthorized")):
            await self.run_session(Connection(f), sync, worker.Stop)
        sync.assert_not_called()

    async def test_readiness_is_scoped_to_an_authenticated_synced_session(self):
        ready = Mock()
        gateway = Mock()
        journal = worker.Journal(self.temp.name, "bridge")
        self.addCleanup(journal.close)
        for frame, response, expected in (
            (dict(READY, botId="other"), None, worker.Stop),
            (READY, worker.RetryGateway(), ConnectionError),
            (READY, {"command": REPLY}, worker.Stop),
            (READY, {"command": None}, ConnectionError),
        ):
            conn = Connection(frame)
            gateway.sync.side_effect = [response]
            with self.assertRaises(expected):
                await worker.session(conn, conn.peer, "bot", "synthetic", gateway, journal, ready)
            if response == {"command": None}:
                ready.synced.assert_called_once()
            else:
                ready.synced.assert_not_called()
            ready.disconnect.assert_called_once()
            ready.reset_mock()

    def test_exclusive_directory_and_pinned_identity(self):
        journal = worker.Journal(self.temp.name, "one")
        try:
            with self.assertRaises(BlockingIOError):
                worker.Journal(self.temp.name, "one")
        finally:
            journal.close()
        with self.assertRaises(worker.Stop):
            worker.Journal(self.temp.name, "two")

    def test_reject_cleartext_even_in_lab(self):
        with self.assertRaises(worker.Stop):
            worker.Gateway("http://127.0.0.1", "test", "test")
        with self.assertRaises((worker.Stop, ValueError)):
            worker.origin("http://[::1]example.invalid", loopback=True)

    async def test_slow_gateway_does_not_starve_ping_or_lose_racing_dm(self):
        sent = threading.Event()

        class SlowConnection(Connection):
            async def write_all(self, raw):
                await super().write_all(raw)
                if self.sent[-1]["type"] == "ping":
                    sent.set()

        bodies = []

        def sync(body):
            bodies.append(body)
            self.assertTrue(sent.wait(1))

        conn = SlowConnection(READY, EVENT, dict(type="pong"))
        gateway_call = worker.Stream.gateway_call

        async def due_during_sync(wire, *args):
            # Force one ping during the first call. A short global interval
            # can race auth or send a second ping on slow emulated builds.
            if not sent.is_set():
                wire.ping = 0
            return await gateway_call(wire, *args)

        with patch.object(worker.Stream, "gateway_call", due_during_sync):
            await self.run_session(conn, sync)
        self.assertEqual(bodies[1]["event"]["id"], EVENT["eventId"])

    async def test_only_owner_dm_can_leave_worker_by_default(self):
        frames = [dict(READY, capabilities=READY["capabilities"] + ["delivery", "typing"])]
        frames.extend([GROUP, dict(type="acked", eventId=GROUP["eventId"])])
        for update in (dict(owner=False), dict(owner=1), dict(kind="mention"), dict(kind="reaction"), dict(destinationId="other")):
            key = str(uuid4())
            frames.extend([dict(EVENT, eventId=key, **update), dict(type="acked", eventId=key)])
        conn = Connection(*frames)
        seen = []
        await self.run_session(conn, seen.append)
        self.assertEqual([f["type"] for f in conn.sent], ["auth"] + ["ack"] * 6)
        self.assertTrue(all(not b for b in seen))

    async def test_group_reply_and_redelivery_are_bound_to_one_event(self):
        os.environ["PEPPER_GROUP_REPLIES"] = "1"
        ready = dict(READY, capabilities=READY["capabilities"] + ["delivery", "typing"])
        seen = []
        key = GROUP["eventId"]
        def sync(body):
            self.assertIs(body["groupReplies"], True)
            if "event" in body:
                seen.append(body["event"])
                return dict(kind="reply", id=key, text="Welcome", group=True)

        first = Connection(ready, GROUP)
        await self.run_session(first, sync)
        self.assertEqual(seen[0], dict(id=key, text="Hello", expiresAt=1000 + worker.WINDOW_MS,
                                       group=dict(kind="mention", chatId="group", senderId="member")))
        self.assertEqual(first.sent[1:], [dict(type="reply", requestId="reply." + key,
                                                eventId=key, text="Welcome")])
        for change in (dict(senderId="other"), dict(chatId="elsewhere"), dict(kind="reply")):
            await self.run_session(Connection(ready, dict(GROUP, **change)), sync, worker.Stop)
        self.clock.return_value += 1000
        again = Connection(ready, GROUP, dict(type="replied", eventId=key, requestId="reply." + key))
        await self.run_session(again, sync)
        self.assertEqual(seen, [seen[0]] * 2)
        self.assertEqual(again.sent, first.sent + [dict(type="ack", eventId=key)])
        seen = []
        final = Connection(ready, GROUP, dict(type="acked", eventId=key))
        await self.run_session(final, seen.append)
        self.assertEqual(seen[0]["done"], dict(kind="reply", id=key))
        self.assertEqual([f["type"] for f in final.sent], ["auth", "ack"])

    async def test_group_rejects_mixed_audiences_and_media(self):
        os.environ["PEPPER_GROUP_REPLIES"] = "1"
        for frame in (dict(EVENT, owner=False), dict(GROUP, kind="reaction"), dict(GROUP, owner=True),
                      dict(GROUP, photo={}), dict(GROUP, senderId=""), dict(GROUP, text=" \ufeff ")):
            seen = []
            await self.run_session(Connection(READY, frame), seen.append)
            self.assertFalse(any("event" in b for b in seen))
        key = GROUP["eventId"]
        for cmd in (dict(REPLY, id=key), dict(REPLY, group=True), dict(REPLY, id=key, group=1),
                    dict(REPLY, id=key, group=True, photo={}), dict(kind="skip", id=key),
                    dict(kind="notify", id="bad", group=True, text="private")):
            conn = Connection(READY, GROUP)
            await self.run_session(conn, lambda b: cmd if "event" in b else None, worker.Stop)
            self.assertEqual([f["type"] for f in conn.sent], ["auth"])
        conn = Connection(READY, EVENT)
        await self.run_session(conn, lambda b: dict(REPLY, group=True) if "event" in b else None, worker.Stop)
        self.assertEqual([f["type"] for f in conn.sent], ["auth"])

    async def test_group_skip_releases_queue_without_exposing_owner_dm(self):
        os.environ["PEPPER_GROUP_REPLIES"] = "1"
        key = GROUP["eventId"]
        seen = []
        def sync(body):
            seen.append(body)
            if body.get("event", {}).get("id") == key:
                return dict(kind="skip", group=True, id=key)
        frame = dict(GROUP, kind="reply")
        del frame["destinationId"]
        conn = Connection(READY, frame, dict(type="acked", eventId=key), EVENT)
        await self.run_session(conn, sync)
        self.assertEqual(seen[1]["event"]["group"]["kind"], "reply")
        self.assertEqual(seen[2]["done"], dict(kind="expire", id=key))
        self.assertEqual(seen[-1]["event"]["id"], EVENT["eventId"])
        self.assertNotIn("group", seen[-1]["event"])
        self.assertEqual(conn.sent[1:], [dict(type="ack", eventId=key)])

    async def test_access_change_invalidates_pending_event_and_reconnects(self):
        os.environ["PEPPER_GROUP_REPLIES"] = "1"
        for code in ("unauthorized", "forbidden"):
            key = str(uuid4())
            def sync(body):
                if code == "forbidden" and "event" in body:
                    return dict(REPLY, id=key, group=True)
            conn = Connection(READY, dict(GROUP, eventId=key), dict(type="error", code=code))
            await self.run_session(conn, sync, worker.Reauthenticate if code == "unauthorized" else ConnectionError)
            seen = []
            await self.run_session(Connection(READY), seen.append)
            self.assertEqual(seen[0]["done"], dict(kind="expire", id=key))

    async def test_only_confirmed_active_event_reports_progress(self):
        key = EVENT["eventId"]
        ready = dict(READY, capabilities=READY["capabilities"] + ["delivery", "typing"])
        delivered = dict(type="delivered", eventId=key)
        typing = dict(type="typing", eventId=key, active=True)
        def sync(body):
            return (dict(command=None, activity=dict(id=key, typing=True))
                    if "event" in body else dict(command=None))

        for cap, receipts in [(READY, []), (ready, [delivered, typing]), (ready, [delivered, typing])]:
            conn = Connection(cap, EVENT, *receipts)
            await self.run_session(conn, sync, progress=True)
            self.assertEqual(conn.sent[1:], receipts)
        conn = Connection(ready, EVENT)
        await self.run_session(conn, lambda _: None)
        self.assertEqual(conn.sent[1:], [])
        for bad in (dict(id=str(uuid4()), typing=True), dict(id=key, typing=1)):
            conn = Connection(ready, EVENT)
            await self.run_session(conn, lambda b: dict(command=None, activity=bad) if "event" in b
                                   else dict(command=None), worker.Stop, progress=True)
            self.assertEqual(conn.sent[1:], [])

    async def test_opt_in_and_owner_gate_precede_any_photo_read(self):
        frame, _ = incoming("private")
        upload, seen = Mock(), []
        ack = dict(type="acked", eventId=frame["eventId"])
        conn = Connection(OWNER_PHOTOS, frame, ack)
        await self.run_session(conn, seen.append, upload=upload)
        self.assertNotIn("ownerPhotos", conn.sent[0])
        self.assertEqual([m["type"] for m in conn.sent], ["auth", "ack"])
        self.assertTrue(all("ownerPhotos" not in b for b in seen))
        os.environ["PEPPER_OWNER_PHOTOS"] = "1"
        await self.run_session(Connection(PHOTOS), seen.append, worker.Stop, upload=upload)
        for update in (dict(kind="mention"), dict(owner=False), dict(owner=1), dict(destinationId="group"),
                       dict(photo=dict(frame["photo"], size=393217)), dict(photo=dict(frame["photo"], width=1601))):
            conn = Connection(OWNER_PHOTOS, {**frame, **update}, ack)
            await self.run_session(conn, seen.append, upload=upload)
            self.assertEqual([m["type"] for m in conn.sent], ["auth", "ack"])
        self.assertTrue(all("event" not in b for b in seen))
        upload.assert_not_called()

    async def test_owner_jpeg_retries_exact_bytes_then_syncs_empty_caption(self):
        os.environ["PEPPER_OWNER_PHOTOS"] = "1"
        frame, chunks = incoming()
        gateway = worker.Gateway("https://example.invalid", "testsite", "testworker")
        seen = []
        key = frame["eventId"]
        with patch("worker.http.client.HTTPSConnection") as factory:
            conn = factory.return_value
            conn.getresponse.return_value.status = 503
            first = Connection(OWNER_PHOTOS, frame, *chunks)
            await self.run_session(first, seen.append, upload=gateway.input_photo)
            self.assertFalse(any("event" in b for b in seen))
            self.assertIs(first.sent[0]["ownerPhotos"], True)
            self.assertGreater(len(chunks), 1)
            self.assertEqual(first.sent[1:], [dict(type="readPhoto", offset=c["offset"], eventId=key)
                                             for c in chunks])
            self.clock.return_value += 5000
            conn.getresponse.return_value.status = 204
            second = Connection(OWNER_PHOTOS, frame, *chunks)
            await self.run_session(second, seen.append, upload=gateway.input_photo)
            self.assertEqual(second.sent, first.sent)
            self.assertEqual(conn.request.call_count, 2)
            self.assertEqual(*conn.request.call_args_list)
            method, path, raw, headers = conn.request.call_args.args
            self.assertEqual((method, path), ("POST", "/bridge/input-photo"))
            self.assertEqual(headers, {**gateway.headers, "Content-Type": "image/jpeg", "X-Pepper-Event": key,
                                       "X-Pepper-Expires": "261000"})
            self.assertNotIn(b"private description", raw)
            with Image.open(BytesIO(raw)) as clean:
                self.assertEqual(clean.size, (220, 320))
                self.assertFalse(clean.getexif())
            meta = dict(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
            self.assertEqual(seen[-1], dict(photo=True, ownerPhotos=True,
                                             event=dict(id=key, text="", expiresAt=261000, photo=meta)))

    async def test_corrupt_photo_never_forwards_caption_or_bytes(self):
        os.environ["PEPPER_OWNER_PHOTOS"] = "1"
        frame, chunks = incoming("secret")
        seen, upload = [], Mock()
        frame["photo"]["sha256"] = "0" * 64
        conn = Connection(OWNER_PHOTOS, frame, *chunks, dict(type="acked", eventId=frame["eventId"]))
        await self.run_session(conn, seen.append, upload=upload)
        self.assertEqual(seen[-1]["done"], dict(kind="expire", id=frame["eventId"]))
        self.assertFalse(any("event" in b for b in seen))
        upload.assert_not_called()

    async def test_read_bound_to_exact_event_offset_and_original_deadline(self):
        os.environ["PEPPER_OWNER_PHOTOS"] = "1"
        frame, chunks = incoming()
        seen, upload = [], Mock()
        for update in (dict(eventId=str(uuid4())), dict(offset=1)):
            conn = Connection(OWNER_PHOTOS, frame, {**chunks[0], **update})
            await self.run_session(conn, seen.append, worker.Stop, upload=upload)
            self.assertEqual([m["type"] for m in conn.sent], ["auth", "readPhoto"])
        self.clock.return_value += worker.WINDOW_MS
        conn = Connection(OWNER_PHOTOS, frame, dict(type="acked", eventId=frame["eventId"]))
        await self.run_session(conn, seen.append, upload=upload)
        self.assertEqual([m["type"] for m in conn.sent], ["auth", "ack"])
        self.assertFalse(any("event" in b for b in seen))
        upload.assert_not_called()

    async def test_caption_and_photo_are_one_event_and_cannot_change_on_retry(self):
        os.environ["PEPPER_OWNER_PHOTOS"] = "1"
        frame, chunks = incoming("a caption")
        seen, upload = [], Mock()
        conn = Connection(OWNER_PHOTOS, frame, *chunks)
        await self.run_session(conn, seen.append, upload=upload)
        self.assertEqual(seen[-1]["event"]["text"], "a caption")
        self.assertIn("photo", seen[-1]["event"])
        frame["photo"]["sha256"] = "1" * 64
        await self.run_session(Connection(OWNER_PHOTOS, frame), seen.append, worker.Stop, upload=upload)
        upload.assert_called_once()

    async def test_unmatched_command_or_receipt_never_acknowledged(self):
        for command in (dict(REPLY, id=str(uuid4())), dict(REPLY, destinationId="other"),
                        dict(REPLY, text="🌈" * 1001)):
            conn = Connection(READY, EVENT)
            await self.run_session(conn, lambda b: command if b else None, worker.Stop)
            self.assertEqual([f["type"] for f in conn.sent], ["auth"])
        conn = Connection(READY, EVENT, dict(type="replied", eventId=REPLY["id"], requestId="wrong"))
        await self.run_session(conn, lambda b: REPLY if b else None, worker.Stop)
        self.assertEqual([f["type"] for f in conn.sent], ["auth", "reply"])

    async def test_lost_reply_then_lost_ack(self):
        seen = []

        def sync(body):
            if "event" in body:
                seen.append(body["event"])
                return REPLY

        first = Connection(READY, EVENT)
        await self.run_session(first, sync)
        self.clock.return_value += 3000
        changed = Connection(READY, EVENT)
        await self.run_session(changed, lambda b: dict(REPLY, text="changed") if b else None, worker.Stop)
        self.assertEqual(len(changed.sent), 1)
        key = EVENT["eventId"]
        second = Connection(READY, EVENT, dict(type="replied", eventId=key, requestId="reply." + key))
        await self.run_session(second, sync)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(second.sent[1], first.sent[1])
        self.assertEqual(second.sent[-1], dict(type="ack", eventId=key))
        third = Connection(READY, EVENT, dict(type="acked", eventId=key))
        bodies = []
        await self.run_session(third, bodies.append)
        self.assertEqual(bodies[0], {"done": dict(kind="reply", id=key)})
        self.assertEqual([f["type"] for f in third.sent], ["auth", "ack"])

    async def test_late_reply_expires_without_send(self):
        seen = []

        def sync(body):
            seen.append(body)
            if "event" in body:
                self.clock.return_value = body["event"]["expiresAt"]
                return REPLY

        key = EVENT["eventId"]
        conn = Connection(READY, EVENT, dict(type="acked", eventId=key))
        await self.run_session(conn, sync)
        self.assertEqual(seen[-1], {"done": dict(kind="expire", id=key)})
        self.assertEqual([f["type"] for f in conn.sent], ["auth", "ack"])

    async def test_event_racing_notification_and_duplicate_notification(self):
        seen = []

        def sync(body):
            seen.append(body)
            if len(seen) <= 2:
                return dict(kind="notify", id="alert", text="Alert")

        conn = Connection(READY, EVENT, dict(type="notified", requestId="notify.alert"))
        await self.run_session(conn, sync)
        self.assertEqual([f["type"] for f in conn.sent], ["auth", "notify"])
        self.assertEqual(seen[1]["event"]["id"], EVENT["eventId"])
        self.assertEqual(seen[1]["done"], dict(kind="notify", id="alert"))
        self.assertEqual(seen[1], seen[2])

    def test_normalize_still_only_rotate_strip_and_bound(self):
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = "private metadata"
        jpeg = worker.normalize(picture(exif=exif))
        with Image.open(BytesIO(jpeg)) as im:
            self.assertEqual(im.size, (10, 20))
            self.assertEqual(im.format, "JPEG")
            self.assertFalse(im.getexif())
            self.assertEqual(im.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(worker.normalize(picture(exif=exif)), jpeg)
        self.assertEqual(worker.normalize(picture(exif=exif), photo_png=True), jpeg)
        self.assertTrue(worker.normalize(picture("WEBP")))
        self.assertTrue(worker.normalize(jpeg))
        animated = picture(save_all=True, append_images=[Image.new("RGBA", (20, 10), "red")])
        for raw in (animated, picture("GIF"), b"not a photo"):
            with self.assertRaises(worker.InvalidPhoto):
                worker.normalize(raw)
        with patch("worker.MAX_PIXELS", 100), patch.object(Image.Image, "thumbnail") as resize:
            with self.assertRaises(worker.InvalidPhoto):
                worker.normalize(picture())
            resize.assert_not_called()
        out = BytesIO()
        noise = random.Random(3).randbytes(1750 * 1200 * 3)
        Image.frombytes("RGB", (1750, 1200), noise).save(out, "PNG")
        jpeg = worker.normalize(out.getvalue())
        self.assertLessEqual(len(jpeg), 393216)
        with Image.open(BytesIO(jpeg)) as im:
            self.assertLessEqual(max(im.size), 1600)

    def test_transparent_pixels_rotate_and_metadata_is_stripped(self):
        pixels = [(0, 0, 0, 0), (0, 0, 0, 128), (255, 255, 255, 255)]
        src = Image.new("RGBA", (3, 1))
        src.putdata(pixels)
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = "private metadata"
        raw = BytesIO()
        src.save(raw, "PNG", exif=exif, icc_profile=b"private profile")
        encoded = worker.normalize(raw.getvalue(), photo_png=True)
        with Image.open(BytesIO(encoded)) as im:
            self.assertEqual((im.format, im.mode, im.size), ("PNG", "RGBA", (1, 3)))
            self.assertEqual(list(im.get_flattened_data()), pixels)
            self.assertFalse(im.info)
        with self.assertRaises(worker.InvalidPhoto):
            worker.normalize(encoded, jpeg_size=(1, 3))

        palette = BytesIO()
        Image.new("P", (4, 4)).save(palette, "PNG", transparency=0)
        with Image.open(BytesIO(worker.normalize(palette.getvalue(), photo_png=True))) as im:
            self.assertEqual(im.getpixel((0, 0))[3], 0)

    def test_noisy_rgba_is_resized_without_losing_alpha(self):
        size = (1700, 350)
        raw = BytesIO()
        noise = random.Random(2).randbytes(size[0] * size[1] * 4)
        Image.frombytes("RGBA", size, noise).save(raw, "PNG")
        encoded = worker.normalize(raw.getvalue(), photo_png=True)
        self.assertLessEqual(len(encoded), 393216)
        with Image.open(BytesIO(encoded)) as im:
            self.assertLess(max(im.size), 1600)
            self.assertLess(im.getchannel("A").getextrema()[0], 255)

    def test_exact_authenticated_download(self):
        raw = picture()
        cmd = with_photo(raw)
        gateway = worker.Gateway("https://example.invalid", "synthetic1", "synthetic2")
        with patch("worker.http.client.HTTPSConnection") as factory:
            conn = factory.return_value
            res = conn.getresponse.return_value
            res.status = 200
            res.headers.get_content_type.return_value = "application/octet-stream"
            res.read.return_value = raw
            self.assertEqual(gateway.photo(cmd, False), worker.normalize(raw))
            body = dict(kind="reply", id=cmd["id"], sha256=cmd["photo"]["sha256"])
            conn.request.assert_called_once_with("POST", "/bridge/photo", worker.encode(body), gateway.headers)
            for bad in (raw + b"x", raw[:-1] + b"x"):
                res.read.return_value = bad
                with self.assertRaises(worker.InvalidPhoto):
                    gateway.photo(cmd, False)

    async def test_photo_notify_chunk_race(self):
        cmd = with_photo(picture(), kind="notify", id="alert")
        jpeg = b"a" * 32768 + b"b"
        seen = []

        def sync(body):
            seen.append(body)
            return cmd if len(seen) == 1 else None

        conn = Connection(PHOTOS, EVENT, dict(type="photo", requestId="notify.alert", offset=32768),
                          dict(type="photo", requestId="notify.alert", offset=len(jpeg)),
                          dict(type="notified", requestId="notify.alert"))
        await self.run_session(conn, sync, photo=lambda *_: jpeg)
        self.assertEqual(seen[0], {"photo": True})
        self.assertEqual(seen[1]["event"]["id"], EVENT["eventId"])
        self.assertEqual(seen[1]["done"], dict(kind="notify", id="alert"))
        self.assertEqual([f["offset"] for f in conn.sent[1:3]], [0, 32768])
        self.assertEqual(b"".join(base64.b64decode(f["data"], validate=True) for f in conn.sent[1:3]), jpeg)
        self.assertEqual(conn.sent[-1], dict(type="notify", text="", requestId="notify.alert",
                                            photoSha256=hashlib.sha256(jpeg).hexdigest()))

    async def test_lost_photo_commit_receipt_restages_with_exact_binding(self):
        raw = picture()
        cmd = with_photo(raw, text="caption")
        jpeg = worker.normalize(raw)
        request = "reply." + cmd["id"]
        frames = [PHOTOS, EVENT, dict(type="photo", requestId=request, offset=len(jpeg))]
        first = Connection(*frames)
        second = Connection(*frames, dict(type="replied", requestId=request, eventId=cmd["id"]),
                            dict(type="acked", eventId=cmd["id"]))
        for conn in (first, second):
            await self.run_session(conn, lambda b: cmd if "event" in b else None, photo=lambda *_: jpeg)
        self.assertEqual(first.sent, second.sent[:-1])
        self.assertEqual(second.sent[1]["offset"], 0)
        self.assertEqual(second.sent[2], dict(type="reply", text="caption", eventId=cmd["id"],
                                              requestId=request, photoSha256=hashlib.sha256(jpeg).hexdigest()))

    async def test_transparent_reply_and_notify_bind_exact_png_across_reconnects(self):
        raw = picture(color=(0, 0, 0, 128))
        png = worker.normalize(raw, photo_png=True)
        for cmd in (with_photo(raw), with_photo(raw, kind="notify", id="alert")):
            request = cmd["kind"] + "." + cmd["id"]
            reply = cmd["kind"] == "reply"
            frames = [PNG_PHOTOS] + ([EVENT] if reply else [])
            frames.append(dict(type="photo", requestId=request, offset=len(png)))
            receipts = ([dict(type="replied", requestId=request, eventId=cmd["id"]),
                         dict(type="acked", eventId=cmd["id"])] if reply
                        else [dict(type="notified", requestId=request)])

            def sync(body):
                if "done" not in body and ("event" in body or not reply):
                    return cmd

            for conn in (Connection(*frames), Connection(*frames, *receipts)):
                await self.run_session(conn, sync, photo=photo_download(raw))
                self.assertEqual(conn.sent[1]["offset"], 0)
                self.assertEqual(base64.b64decode(conn.sent[1]["data"]), png)
                self.assertEqual(conn.sent[2]["photoSha256"], hashlib.sha256(png).hexdigest())

    async def test_no_png_capability_fails_whole_command_without_sending(self):
        raw = picture(color=(0, 0, 0, 0))
        cmd = with_photo(raw, text="caption", kind="notify", id="transparent")
        seen = []

        def sync(body):
            seen.append(body)
            return cmd if len(seen) == 1 else None

        conn = Connection(PHOTOS)
        await self.run_session(conn, sync, photo=photo_download(raw))
        self.assertEqual(seen[1]["done"], dict(kind="notify", id="transparent", failed=True))
        self.assertEqual([f["type"] for f in conn.sent], ["auth"])

    async def test_invalid_photo_does_not_send_caption_or_block_next_command(self):
        cmd = with_photo(picture(), kind="notify", id="bad", text="do not send")
        seen = []

        def sync(body):
            seen.append(body)
            if len(seen) == 1:
                return cmd
            if len(seen) == 2:
                return dict(kind="notify", id="next", text="valid")

        conn = Connection(PHOTOS, dict(type="notified", requestId="notify.next"))
        await self.run_session(conn, sync, photo=Mock(side_effect=worker.InvalidPhoto))
        self.assertEqual(seen[1]["done"], dict(kind="notify", id="bad", failed=True))
        self.assertEqual(seen[2]["done"], dict(kind="notify", id="next"))
        self.assertEqual([f["type"] for f in conn.sent], ["auth", "notify"])

    async def test_oversize_rejected_before_download_and_failure_survives_restart(self):
        cmd = with_photo(picture(), kind="notify", id="size", text="caption")
        cmd["photo"]["size"] = 8 * 1024 * 1024 + 1
        fetch = Mock()
        first = Connection(PHOTOS)
        seen = []

        def sync(body):
            seen.append(body)
            return cmd if len(seen) == 1 else None

        await self.run_session(first, sync, photo=fetch)
        fetch.assert_not_called()
        self.assertEqual(seen[-1]["done"], dict(kind="notify", id="size", failed=True))
        del cmd["photo"]
        seen.clear()
        second = Connection(PHOTOS)
        await self.run_session(second, sync)
        self.assertEqual([f["type"] for f in second.sent], ["auth"])
        self.assertTrue(seen[-1]["done"]["failed"])

    async def test_expiry_after_staging_or_rejection_reconnects_cleanly(self):
        for key, receipt in (("late", dict(type="photo", requestId="notify.late", offset=1)),
                             ("rejected", dict(type="error", code="invalid_frame")),
                             ("wrong", dict(type="photo", requestId="notify.wrong", offset=2))):
            self.clock.return_value = 1000
            cmd = with_photo(picture(), kind="notify", id=key)

            class ConnectionWithDelay(Connection):
                async def read(inner, n):
                    if key == "late" and len(inner.sent) == 2:
                        self.clock.return_value = cmd["photo"]["expiresAt"]
                    return await super().read(n)

            conn = ConnectionWithDelay(PHOTOS, receipt)
            await self.run_session(conn, lambda b: cmd, photo=lambda *_: b"x")
            self.assertEqual([f["type"] for f in conn.sent], ["auth", "photo"])
            seen = []
            await self.run_session(Connection(PHOTOS), seen.append)
            self.assertEqual(seen[0]["done"], dict(kind="notify", id=key, failed=True))
