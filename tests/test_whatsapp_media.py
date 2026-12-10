"""Outgoing WA media, durable storage, privacy, retries and signed serving."""
import os
import unittest

if os.environ.get("CODEX_CRM_ISOLATED_TESTS") != "1":
    raise unittest.SkipTest("Use tests/run_isolated.py")

from datetime import datetime, timedelta
import json
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from app.models import Message, MessageDeliveryTask, TelegramFile
from app.routers import files
from app.services import whatsapp as wa, whatsapp_files as media, whatsapp_delivery as delivery, delivery_worker as worker, telegram_files
from test_whatsapp_messenger import WhatsAppFixture

JPEG = b"\xff\xd8\xff\xd9"
PDF = b"%PDF-1.4\nSynthetic test document\n%%EOF"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42\x00\x00\x00\x08mdat"


class WhatsAppMediaCase(WhatsAppFixture):
    def setUp(self):
        super().setUp()
        self.app.include_router(files.router)

    def media_event(self, *, message_id="501", text="Caption", name="test.pdf"):
        event = self.event(message_id=message_id, text=text)
        event["data"]["MESSAGES"][0]["message"]["files"] = [{
            "name": name, "downloadLink": "https://portal.invalid/pub/im.file.php?FILE_ID=31&SIGN=private-sign",
        }]
        return event

    async def ready(self):
        await self.receive()
        await worker._process_one_task()

    async def enqueue_file(self, *, content=PDF, mime="application/pdf", **kwargs):
        with patch.object(media, "download", AsyncMock(return_value=(content, mime))) as download:
            response = await self.client.post("/handler", json=self.media_event(**kwargs))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(download.call_args.args[1], {"portal.invalid"})

    async def test_image_video_document_with_and_without_caption_and_delivery(self):
        await self.ready()
        for index, (kind, content, mime, name, caption) in enumerate(
            (kind, content, mime, name, caption)
            for kind, content, mime, name in (("IMAGE", JPEG, "image/jpeg", "photo.jpg"),
                                             ("VIDEO", MP4, "video/mp4", "video.mp4"),
                                             ("DOCUMENT", PDF, "application/pdf", "Документ.pdf"))
            for caption in ("", "Подпись")
        ):
            with self.subTest(kind=kind, caption=caption):
                await self.enqueue_file(message_id=str(501 + index), text=caption, name=name, content=content, mime=mime)
                self.assertNotIn("private-sign", str(self.rows(wa.SEND)))
                with patch.object(wa, "send_content", AsyncMock()) as send:
                    await worker._process_one_task()
                self.assertEqual(send.await_count, 1)
                self.assertEqual(send.call_args.args[1:3], ("test-sender", "12345678901234567"))
                body = send.call_args.args[3]
                self.assertEqual(body["type"], kind)
                self.assertEqual(body.get("text", ""), caption)
                self.assertEqual(body.get("name"), name if kind == "DOCUMENT" else None)
                location = urlsplit(body["url"])
                self.assertTrue(location.path.startswith("/file/wa-"))
                self.assertEqual((await self.client.get(location.path)).status_code, 403)
                response = await self.client.get(location.path + "?" + location.query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, content)
                self.assertEqual(response.headers["cache-control"], "private, no-store")
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                status = {"requestId": send.call_args.args[4], "status": "DELIVERED"}
                self.assertEqual((await self.client.post("/status/wa-token", json=status)).status_code, 200)
                self.bitrix.reset_mock()
                await worker._process_one_task()
                self.assertEqual(self.bitrix.call_args.args[2], "imconnector.send.status.delivery")
        with self.Session() as db:
            self.assertEqual(db.query(TelegramFile).count(), 6)

    async def test_duplicate_event_does_not_download_or_send_twice(self):
        await self.ready()
        event = self.media_event()
        with patch.object(media, "download", AsyncMock(return_value=(PDF, "application/pdf"))) as download:
            for _ in range(2):
                self.assertEqual((await self.client.post("/handler", json=event)).status_code, 200)
            self.assertEqual(download.await_count, 1)
        with patch.object(wa, "send_content", AsyncMock()) as send:
            await worker._process_one_task()
            self.assertFalse(await worker._process_one_task())
        self.assertEqual(send.await_count, 1)
        event["data"]["MESSAGES"][0]["message"]["files"][0]["name"] = "changed.pdf"
        self.assertEqual((await self.client.post("/handler", json=event)).status_code, 422)
        with self.Session() as db:
            self.assertEqual(db.query(TelegramFile).count(), 1)

    async def test_retryable_download_rolls_back_whole_batch(self):
        await self.ready()
        event = self.media_event()
        second = self.media_event(message_id="502")["data"]["MESSAGES"][0]
        event["data"]["MESSAGES"].append(second)
        with patch.object(media, "download", AsyncMock(side_effect=[
            (PDF, "application/pdf"), wa.WhatsAppError("media_download_error", retryable=True),
        ])):
            self.assertEqual((await self.client.post("/handler", json=event)).status_code, 503)
        self.assertEqual(self.rows(wa.SEND), [])
        with self.Session() as db:
            self.assertEqual(db.query(TelegramFile).count(), 0)
            self.assertEqual(db.query(Message).filter_by(direction="outgoing").count(), 0)
        with patch.object(media, "download", AsyncMock(return_value=(PDF, "application/pdf"))):
            self.assertEqual((await self.client.post("/handler", json=event)).status_code, 200)
        self.assertEqual(len(self.rows(wa.SEND)), 2)

    async def test_invalid_media_not_sent_and_operator_notified(self):
        await self.ready()
        await self.enqueue_file(content=b"<html>Not a PDF</html>")
        self.assertEqual(self.rows(wa.SEND)[0][1], "failed")
        with patch.object(wa, "send_content", AsyncMock()) as send:
            await worker._process_one_task()
            send.assert_not_awaited()
        notice = self.bitrix.call_args.args[3]["MESSAGES"][0]["message"]
        self.assertIn("Файл не отправлен", notice["text"])
        with self.Session() as db:
            self.assertEqual(db.query(TelegramFile).count(), 0)

    async def test_database_failure_does_not_acknowledge_or_leave_orphan_file(self):
        from sqlalchemy.exc import OperationalError
        await self.ready()
        event = self.media_event()
        with patch.object(media, "download", AsyncMock(return_value=(PDF, "application/pdf"))), \
             patch.object(delivery, "_commit", side_effect=OperationalError("synthetic", {}, Exception("synthetic"))):
            response = await self.client.post("/handler", json=event)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.rows(wa.SEND), [])
        with self.Session() as db:
            self.assertEqual(db.query(TelegramFile).count(), 0)
            self.assertEqual(db.query(Message).filter_by(direction="outgoing").count(), 0)
        with patch.object(media, "download", AsyncMock(return_value=(PDF, "application/pdf"))):
            self.assertEqual((await self.client.post("/handler", json=event)).status_code, 200)
        self.assertEqual(len(self.rows(wa.SEND)), 1)

    async def test_untrusted_download_host_is_rejected_without_network(self):
        await self.ready()
        event = self.media_event()
        event["data"]["MESSAGES"][0]["message"]["files"][0]["downloadLink"] = "https://attacker.invalid/secret"
        response = await self.client.post("/handler", json=event)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.rows(wa.SEND)[0][1], "failed")
        self.assertEqual(self.rows(wa.SEND)[0][3], "media_source_not_allowed")

    async def test_download_size_limit_is_shared_and_enforced(self):
        with self.assertRaises(wa.WhatsAppError) as caught:
            await media.download("https://portal.invalid/test", {"other.invalid"})
        self.assertEqual(caught.exception.code, "media_source_not_allowed")
        with patch.object(telegram_files, "MAX_BYTES", 3):
            with self.assertRaises(wa.WhatsAppError):
                media.inspect_file(PDF, "application/pdf", "test.pdf")

    async def test_expired_or_missing_file_never_falls_back_to_caption_send(self):
        await self.ready()
        await self.enqueue_file()
        with self.Session() as db:
            entry = db.query(TelegramFile).one()
            key = entry.key
            entry.expires_at = datetime.utcnow() - timedelta(seconds=1)
            db.commit()
        with patch.object(wa, "send_content", AsyncMock()) as media_send, patch.object(wa, "send_text", AsyncMock()) as text_send:
            await worker._process_one_task()
        media_send.assert_not_awaited()
        text_send.assert_not_awaited()
        self.assertEqual(self.rows(wa.SEND)[0][1], "failed")
        self.assertEqual(self.rows(wa.SEND)[0][3], "media_file_unavailable")
        telegram_files.cleanup(self.Session)
        with self.Session() as db:
            self.assertIsNone(db.get(TelegramFile, key))

    async def test_uncertain_media_send_is_not_repeated(self):
        await self.ready()
        await self.enqueue_file()
        with patch.object(wa, "send_content", AsyncMock(side_effect=wa.WhatsAppError("unknown", uncertain=True))) as send:
            await worker._process_one_task()
            await worker._process_one_task()
        self.assertEqual(send.await_count, 1)
        self.assertEqual(self.rows(wa.SEND)[0][1], "uncertain")

    async def test_connect_retry_reuses_id_and_regenerates_signed_url(self):
        await self.ready()
        await self.enqueue_file()
        with patch.object(media, "make_signed_url", side_effect=["https://app.invalid/file/first", "https://app.invalid/file/second"]), \
             patch.object(wa, "send_content", AsyncMock(side_effect=[wa.WhatsAppError("connect", retryable=True), {}])) as send:
            await worker._process_one_task()
            with self.Session() as db:
                task = db.query(MessageDeliveryTask).filter_by(task_type=wa.SEND).one()
                task.next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
                db.commit()
            await worker._process_one_task()
        self.assertEqual(send.await_count, 2)
        first, second = [call.args for call in send.call_args_list]
        self.assertEqual(first[4], second[4])
        self.assertNotEqual(first[3]["url"], second[3]["url"])
        self.assertEqual(self.rows(wa.SEND)[0][1], "sent")


class WhatsAppMediaFormatCase(unittest.TestCase):
    def test_mp4_signature_mime_and_name_must_agree(self):
        self.assertEqual(media.inspect_file(MP4, "video/mp4", "test.mp4"), ("VIDEO", "video/mp4", "mp4"))
        for content, mime, name in ((PDF, "video/mp4", "test.mp4"), (MP4, "image/jpeg", "test.mp4"),
                                    (MP4, "video/mp4", "test.pdf"), (JPEG, "image/jpeg", "../test.jpg"),
                                    (b"", "video/mp4", "test.mp4")):
            with self.subTest(name=name, mime=mime), self.assertRaises(wa.WhatsAppError):
                media.inspect_file(content, mime, name)
