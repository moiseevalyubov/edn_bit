"""WA CRM PHONE/TEXT, receipt isolation and unchanged Open Line identities."""
import os
import unittest

if os.environ.get("CODEX_CRM_ISOLATED_TESTS") != "1":
    raise unittest.SkipTest("Use tests/run_isolated.py")

from datetime import datetime, timedelta
import json
from unittest.mock import ANY, AsyncMock, patch

from fastapi import FastAPI
import httpx
from sqlalchemy.exc import SQLAlchemyError

from test_crm_outreach import OutreachCase
from app.config import settings
from app.database import get_db
from app.models import Channel, CrmMessageProvider, CrmOutgoingMessage, MessageDeliveryTask
from app.routers import crm_messages, handler, incoming, status
from app.services import crm_worker, delivery_worker as worker, telegram, whatsapp as wa
from app.services.crm_outreach import CrmRequestError
from app.services.task_types import SEND_CRM_TO_EDNA, UPDATE_CRM_STATUS


class WhatsAppCrmTests(OutreachCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        with self.Session() as db:
            channel = db.get(Channel, self.channel_id)
            channel.channel_type, channel.subject_id = wa.CHANNEL_TYPE, 78
            channel.portal.open_line_id = "7"
            channel.portal.token_expires_at = datetime.utcnow() + timedelta(hours=1)
            db.query(CrmMessageProvider).one().provider_code = "edna_whatsapp_messenger_test"
            db.commit()
        worker_db = patch.object(worker, "SessionLocal", self.Session)
        worker_db.start()
        self.addCleanup(worker_db.stop)
        self.bitrix = AsyncMock(return_value={"SUCCESS": True})
        bitrix_patch = patch.object(wa, "bitrix_call", self.bitrix)
        bitrix_patch.start()
        self.addCleanup(bitrix_patch.stop)
        self.app = FastAPI()
        for router in (crm_messages.router, status.router, incoming.router, handler.router):
            self.app.include_router(router)
        def database():
            with self.Session() as db:
                yield db
        self.app.dependency_overrides[get_db] = database
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="https://app.invalid")

    async def asyncTearDown(self):
        await self.client.aclose()

    def data(self, message_id="external-id"):
        data = super().data(message_id)
        data["code"] = "edna_whatsapp_messenger_test"
        return data

    async def process(self):
        return await worker._process_one_task()

    async def send_crm(self, message_id):
        saved = self.snapshot(message_id)
        with patch.object(wa, "send_text_to_phone", AsyncMock(return_value={"outMessageId": saved["edna_out_message_id"]})) as send, \
             patch.object(crm_worker, "send_message_max", AsyncMock()) as maximum, \
             patch.object(telegram, "send_text_to_phone", AsyncMock()) as tg:
            self.assertTrue(await self.process())
            maximum.assert_not_awaited()
            tg.assert_not_awaited()
        return send

    async def callback(self, message_id, value="READ", **extra):
        return await self.client.post("/status/synthetic-webhook", json={
            "requestId": self.snapshot(message_id)["edna_out_message_id"], "status": value,
            "subject": "test-sender", "subjectId": 78, **extra})

    async def test_receipt_dispatch_phone_bindings_and_dedup(self):
        for _ in range(2):
            response = await self.client.post("/crm/messages/send", json=self.data())
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self.tasks(SEND_CRM_TO_EDNA)), 1)
        with self.Session() as db:
            saved = db.query(CrmOutgoingMessage).one()
            message_id, request_id = saved.id, saved.edna_out_message_id
            self.assertEqual(json.loads(saved.bindings), [{"OWNER_TYPE_ID": "2", "OWNER_ID": "48"}])
        send = await self.send_crm(message_id)
        send.assert_awaited_once_with("synthetic-key", "test-sender", "+79990000001", "Test CRM text", request_id)
        self.assertEqual(self.snapshot(message_id)["send_state"], "accepted")
        self.assertEqual(self.snapshot(message_id)["desired_bitrix_status"], "queued")
        self.assertEqual(self.tasks(wa.SEND), [])
        self.bitrix.assert_not_awaited()

    async def test_only_text_and_phone_are_allowed(self):
        data = self.data("limit")
        data["message_body"] = "x" * 4096
        self.assertEqual(self.snapshot(self.receive(data))["send_state"], "queued")
        for message_id, field, value in (("long", "message_body", "x" * 4097),
                                         ("id", "message_to", "wa:123"),
                                         ("file", "files", [{"url": "https://private.invalid/image.jpg"}])):
            data = self.data(message_id)
            data[field] = value
            self.assertEqual(self.snapshot(self.receive(data))["send_state"], "failed")
        self.assertEqual(len(self.tasks(SEND_CRM_TO_EDNA)), 1)

    async def test_two_deals_keep_selected_recipients_bindings_and_separate_statuses(self):
        first = self.receive(self.data("first"))
        other = self.data("second")
        other["message_to"] = "+79990000002"
        other["bindings"] = [{"OWNER_TYPE_ID": "2", "OWNER_ID": "49"}]
        second = self.receive(other)
        sent_first = await self.send_crm(first)
        sent_second = await self.send_crm(second)
        self.assertEqual(sent_first.call_args.args[2], "+79990000001")
        self.assertEqual(sent_second.call_args.args[2], "+79990000002")
        self.assertNotEqual(sent_first.call_args.args[-1], sent_second.call_args.args[-1])
        self.assertEqual((await self.callback(first)).status_code, 200)
        self.assertEqual(self.snapshot(first)["send_state"], "read")
        self.assertEqual(self.snapshot(second)["send_state"], "accepted")
        self.assertEqual(json.loads(self.snapshot(second)["bindings"]), other["bindings"])

    async def test_pre_http_commit_failure_cannot_send(self):
        self.receive()
        with self.Session() as db:
            task = db.query(MessageDeliveryTask).filter_by(task_type=SEND_CRM_TO_EDNA).one()
            task.status = "processing"
            db.commit()
            task_id = task.id
        with patch.object(self.Session.class_, "commit", side_effect=SQLAlchemyError("private")), \
             patch.object(wa, "send_text_to_phone", AsyncMock()) as send:
            with self.assertRaises(RuntimeError):
                await crm_worker.execute_crm_task(task_id, SEND_CRM_TO_EDNA, self.Session)
            send.assert_not_awaited()

    async def test_existing_crm_stop_blocks_new_send_but_accepts_late_status(self):
        message_id = self.receive()
        with patch.object(settings, "crm_outreach_enabled", False), \
             patch.object(wa, "send_text_to_phone", AsyncMock()) as send:
            self.assertEqual(self.receive(), message_id)
            with self.assertRaises(CrmRequestError):
                self.receive(self.data("new"))
            await self.process()
            send.assert_not_awaited()
            self.assertEqual((await self.callback(message_id)).status_code, 200)
        self.assertEqual(self.snapshot(message_id)["send_state"], "read")

    async def test_crm_status_chain_does_not_confirm_open_line(self):
        message_id = self.receive()
        await self.send_crm(message_id)
        for event, expected, state in (("SENT", "sent", "sent"), ("DELIVERED", "delivered", "delivered"),
                                       ("READ", "delivered", "read")):
            for _ in range(2):
                response = await self.callback(message_id, event)
                self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(self.snapshot(message_id)["send_state"], state)
            self.assertEqual(self.snapshot(message_id)["desired_bitrix_status"], expected)
            self.due(UPDATE_CRM_STATUS)
            with patch.object(crm_worker, "update_message_status", AsyncMock()) as update:
                while await self.process():
                    pass
                if event != "READ":
                    self.assertEqual(update.call_args.args[2:], ("edna_whatsapp_messenger_test", "external-id", expected))
        self.assertEqual(self.tasks(wa.STATUS), [])
        self.assertEqual(self.tasks(wa.NOTICE), [])
        self.bitrix.assert_not_awaited()

    async def test_wrong_subject_and_other_channel_cannot_mutate_receipt(self):
        message_id = self.receive()
        for extra in ({"subject": "other"}, {"subjectId": 999}):
            self.assertEqual((await self.callback(message_id, **extra)).status_code, 422)
        with self.Session() as db:
            db.add(Channel(portal_id=self.portal_id, name="Other WA", sender="other", api_key="synthetic",
                           channel_type=wa.CHANNEL_TYPE, subject_id=79, webhook_token="other-wa"))
            db.commit()
        response = await self.client.post("/status/other-wa", json={
            "requestId": self.snapshot(message_id)["edna_out_message_id"], "subjectId": 79, "status": "READ"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.snapshot(message_id)["send_state"], "queued")

    async def test_failure_and_late_status_after_disconnect_stay_in_crm(self):
        message_id = self.receive()
        with self.Session() as db:
            db.get(Channel, self.channel_id).is_active = False
            db.commit()
        response = await self.callback(message_id, "UNDELIVERED")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.snapshot(message_id)["desired_bitrix_status"], "undelivered")
        self.assertEqual(self.tasks(wa.NOTICE), [])

    async def test_status_commit_failure_is_retried_without_open_line(self):
        message_id = self.receive()
        with patch.object(self.Session.class_, "commit", side_effect=SQLAlchemyError("private")):
            response = await self.callback(message_id)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)
        self.assertEqual(self.snapshot(message_id)["send_state"], "queued")
        self.assertEqual(self.tasks(wa.STATUS), [])

    async def test_unknown_send_is_not_repeated_and_late_read_resolves_it(self):
        message_id = self.receive()
        with patch.object(wa, "send_text_to_phone", AsyncMock(side_effect=wa.WhatsAppError("unknown", uncertain=True))) as send:
            await self.process()
            await worker._reset_stale_tasks()
            self.due(SEND_CRM_TO_EDNA)
            self.assertFalse(await self.process())
            send.assert_awaited_once()
        self.assertEqual(self.snapshot(message_id)["send_state"], "uncertain")
        self.assertEqual((await self.callback(message_id)).status_code, 200)
        self.assertEqual(self.snapshot(message_id)["send_state"], "read")

    async def test_connection_retry_uses_same_outgoing_id(self):
        message_id = self.receive()
        request_id = self.snapshot(message_id)["edna_out_message_id"]
        with patch.object(wa, "send_text_to_phone", AsyncMock(side_effect=wa.WhatsAppError("connect", retryable=True))):
            await self.process()
        self.assertEqual(self.snapshot(message_id)["send_state"], "queued")
        self.due(SEND_CRM_TO_EDNA)
        send = await self.send_crm(message_id)
        self.assertEqual(send.call_args.args[-1], request_id)

    async def test_early_delivered_cannot_be_overwritten_by_post_response(self):
        message_id = self.receive()
        async def send(*args):
            self.assertEqual((await self.callback(message_id, "DELIVERED")).status_code, 200)
            return {"outMessageId": args[-1]}
        with patch.object(wa, "send_text_to_phone", AsyncMock(side_effect=send)):
            await self.process()
        self.assertEqual(self.snapshot(message_id)["send_state"], "delivered")

    async def test_incoming_phone_keeps_original_wa_identity_and_crm_bindings(self):
        data = {"id": "in-1", "subject": "test-sender", "subjectId": 78,
                "subscriber": {"id": 999, "identifier": "wa-client-1", "identifiers": []},
                "userInfo": {"displayName": "Test User"}, "messageContent": {"type": "TEXT", "text": "Hello"}}
        self.assertEqual((await self.client.post("/incoming/synthetic-webhook", json=data)).status_code, 200)
        await self.process()
        original = self.bitrix.call_args.args[3]["MESSAGES"][0]
        message_id = self.receive()
        await self.send_crm(message_id)
        data["id"] = "in-2"
        data["subscriber"]["identifiers"] = [{"type": "PHONE", "value": "79990000001"}]
        self.assertEqual((await self.client.post("/incoming/synthetic-webhook", json=data)).status_code, 200)
        await self.process()
        forwarded = self.bitrix.call_args.args[3]["MESSAGES"][0]
        self.assertEqual(forwarded["user"]["id"], original["user"]["id"])
        self.assertEqual(forwarded["chat"]["id"], original["chat"]["id"])
        self.assertEqual(forwarded["user"]["phone"], "+79990000001")
        self.assertEqual(json.loads(self.snapshot(message_id)["bindings"]), [{"OWNER_TYPE_ID": "2", "OWNER_ID": "48"}])


class WhatsAppPhoneTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_phone_dispatch_is_always_text_and_validates_recipient(self):
        client_factory = httpx.AsyncClient
        calls = []
        def respond(request):
            body = json.loads(request.content)
            calls.append(body)
            return httpx.Response(200, json={"outMessageId": body["outMessageId"], "phone": body["to"]["value"]})
        with patch.object(wa.httpx, "AsyncClient", side_effect=lambda: client_factory(transport=httpx.MockTransport(respond))):
            await wa.send_text_to_phone("synthetic", "sender", "+79990000001", "Hello", "request-1")
        self.assertEqual(calls[0]["to"], {"type": "PHONE", "value": "+79990000001"})
        self.assertEqual(calls[0]["content"], {"type": "TEXT", "text": "Hello"})
        with patch.object(wa, "send_content", AsyncMock()) as send:
            for text in ("", " ", "x" * 4097):
                with self.assertRaises(wa.WhatsAppError):
                    await wa.send_text_to_phone("synthetic", "sender", "+79990000001", text, "request-1")
            send.assert_not_awaited()
