"""SENT confirms Open Line processing without a second send to the recipient."""
import os
import unittest

if os.environ.get("CODEX_CRM_ISOLATED_TESTS") != "1":
    raise unittest.SkipTest("Use tests/run_isolated.py")

from unittest.mock import AsyncMock, patch

import httpx

from app.models import Channel, Message, MessageDeliveryTask
from app.routers import status
from app.services import bitrix, delivery_worker as worker
from test_telegram_stage1 import TelegramFixture


class MaxSentCase(TelegramFixture):
    def setUp(self):
        super().setUp()
        with self.Session() as db:
            db.get(Channel, self.channel_id).channel_type = "MAX"
            db.add(Message(channel_id=self.channel_id, direction="outgoing", text="Synthetic reply",
                           edna_request_id="test-request", subscriber_identifier="123",
                           bitrix_chat_id="41", im_message_id="501", line_id="7"))
            db.commit()

    async def callback(self, state="SENT", request_id="test-request"):
        return await self.client.post("/status/tg-token", json={"requestId": request_id, "status": state})

    async def test_max_bot_and_legacy_sent_confirm_correct_dialog_without_read(self):
        for kind, external_chat in (("MAX", "test-sender:123"), ("MAX_BOT", "123"), (None, "123")):
            with self.subTest(kind=kind):
                with self.Session() as db:
                    db.get(Channel, self.channel_id).channel_type = kind
                    db.commit()
                with patch.object(bitrix, "call_bitrix", AsyncMock(return_value={"result": {"SUCCESS": True}})) as remote:
                    # Repeated positive receipts are safe acknowledgements, never sends.
                    for state in ("SENT", "SENT", "DELIVERED", "READ"):
                        self.assertEqual((await self.callback(state)).status_code, 200)
                        method, params = remote.call_args.args[2:]
                        self.assertEqual(method, "imconnector.send.status.delivery")
                        self.assertEqual(params["CONNECTOR"], "max_bot")
                        self.assertEqual(params["LINE"], 7)
                        self.assertEqual(params["MESSAGES"][0]["im"], {"chat_id": 41, "message_id": 501})
                        self.assertEqual(params["MESSAGES"][0]["chat"]["id"], external_chat)
                with self.Session() as db:
                    self.assertEqual(db.query(MessageDeliveryTask).count(), 0)
                    self.assertEqual(db.query(Message).count(), 1)

    async def test_failed_or_unconfirmed_bitrix_ack_requests_callback_retry_only(self):
        for outcome in (httpx.ReadTimeout("synthetic"), {"error": "denied"}, {"result": {"SUCCESS": False}}):
            with self.subTest(outcome=type(outcome).__name__):
                remote = AsyncMock(side_effect=outcome) if isinstance(outcome, Exception) else AsyncMock(return_value=outcome)
                with patch.object(bitrix, "call_bitrix", remote), \
                     patch.object(worker, "send_message_max", AsyncMock()) as send:
                    self.assertEqual((await self.callback()).status_code, 503)
                    remote.side_effect, remote.return_value = None, {"result": {"SUCCESS": True}}
                    self.assertEqual((await self.callback()).status_code, 200)
                    self.assertEqual(remote.await_count, 2)
                    send.assert_not_awaited()
                with self.Session() as db:
                    self.assertEqual(db.query(MessageDeliveryTask).count(), 0)

    async def test_early_sent_is_retried_after_message_is_saved(self):
        with patch.object(bitrix, "call_bitrix", AsyncMock(return_value={"result": {"SUCCESS": True}})) as remote:
            self.assertEqual((await self.callback(request_id="early")).status_code, 503)
            remote.assert_not_awaited()
            with self.Session() as db:
                db.query(Message).one().edna_request_id = "early"
                db.commit()
            self.assertEqual((await self.callback(request_id="early")).status_code, 200)
            remote.assert_awaited_once()

    async def test_real_failures_remain_visible_and_unknown_states_are_not_acknowledged(self):
        with patch.object(status, "notify_outgoing_undelivered", AsyncMock()) as notice, \
             patch.object(bitrix, "call_bitrix", AsyncMock(return_value={"result": {"SUCCESS": True}})) as remote:
            self.assertEqual((await self.callback()).status_code, 200)
            remote.reset_mock()
            for state in ("UNDELIVERED", "FAILED", "CANCELLED", "EXPIRED"):
                self.assertEqual((await self.callback(state)).status_code, 200)
            self.assertEqual(notice.await_count, 4)
            self.assertEqual((await self.callback("QUEUED")).status_code, 200)
            remote.assert_not_awaited()
