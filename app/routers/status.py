"""Вебхук edna о смене статуса сообщения (`statusCallbackUrl`).

Что приходит (проверено на живых каналах 2026-08-12):

| | MAX Bot | MAX |
|---|---|---|
| сразу после отправки | `SENT` | `SENT` |
| после реального прочтения | — | `READ`, секунд через 15 |

`DELIVERED` не приходит ни в одном из каналов, хотя в документации значится.

Согласовано 10.12.2026: SENT подтверждается в Bitrix сразу, без ожидания READ.
Иначе Bitrix показывает ложное «Не доставлено» у непрочитанного сообщения.
Ограничение API принято: подтверждение доставки также включает «Просмотрено».
READ остаётся реальным фактом прочтения в логах, SENT его не доказывает.

Сбой подтверждения возвращает 503 для повтора callback edna, а не отправки
сообщения клиенту. CRM и WhatsApp обрабатываются своими отдельными путями.
"""

import json
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app.database import get_db
from app.models import Channel, Message, Portal, bitrix_chat_id_for
from app.services.bitrix import send_delivery_status
from app.services.delivery_worker import notify_outgoing_undelivered
from app.services.rate_limiter import rate_limiter
from app.services.crm_outreach import CrmRequestError, record_edna_status
from app.services import telegram
from app.services import whatsapp
from app.services.whatsapp_delivery import accept_status as accept_whatsapp_status
from app.services.telegram_delivery import accept_status as accept_telegram_status

logger = logging.getLogger(__name__)
router = APIRouter()

# Финальные статусы «клиент этого не получит». UNDELIVERED и FAILED видели живьём
# у MAX Bot; CANCELLED и EXPIRED описаны в документации edna.
FAILED_STATUSES = {"UNDELIVERED", "FAILED", "CANCELLED", "EXPIRED"}


def _ok() -> JSONResponse:
    """Новый ответ на каждый вызов: общий объект копил бы заголовки middleware."""
    return JSONResponse({"status": "ok"})


@router.api_route("/status", methods=["GET", "HEAD"])
@router.api_route("/status/{webhook_token}", methods=["GET", "HEAD"])
async def status_verify(webhook_token: str = ""):
    """edna проверяет доступность URL перед тем, как его сохранить."""
    return JSONResponse({"status": "ok"})


@router.post("/status/{webhook_token}")
async def status_callback(webhook_token: str, request: Request, db: Session = Depends(get_db)):
    if not rate_limiter.is_allowed(f"st:{webhook_token}"):
        return JSONResponse({"error": "too_many_requests"}, status_code=429)

    # SEC-1: тот же токен, что и у входящих сообщений — чужой адрес сюда не достучится.
    channel = db.query(Channel).filter_by(webhook_token=webhook_token).first()
    if not channel:
        logger.warning("Status: invalid webhook token %s", webhook_token[:8] + "...")
        return JSONResponse({"error": "forbidden"}, status_code=403)

    body = await request.body()
    try:
        data = json.loads(body)
    except Exception:
        # Повтор такого же тела ничего не изменит — отвечаем 200, чтобы edna не
        # тратила свои три попытки впустую.
        logger.error("Status: не удалось разобрать JSON")
        if not channel.is_active:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        return _ok()
    if not isinstance(data, dict):
        logger.error("Status: тело не является JSON-объектом")
        if not channel.is_active:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        return _ok()

    if whatsapp.is_whatsapp(channel):
        whatsapp.log_payload("status", data, channel.id)
        try:
            # CRM messages share the callback but keep their own receipt,
            # bindings and messageservice statuses, never an Open Line ACK.
            whatsapp.check_subject(channel, data)
            if record_edna_status(db, channel, data):
                db.commit()
                return _ok()
            accept_whatsapp_status(db, channel, data)
        except CrmRequestError as exc:
            db.rollback()
            return JSONResponse({"error": exc.code}, status_code=exc.status_code)
        except whatsapp.WhatsAppError as exc:
            db.rollback()
            return JSONResponse({"error": exc.code}, status_code=503 if exc.retryable else 422)
        except Exception:
            db.rollback()
            whatsapp.log_exception("WhatsApp status could not be persisted: channel=%s", channel.id)
            return JSONResponse({"error": "service_unavailable"}, status_code=503)
        return _ok()

    if telegram.is_telegram(channel):
        telegram.log_payload("status", data, channel.id)
        try:
            # CRM sends use the same channel callback, but have their own
            # correlation/state. Do not turn their READ into an Open Line READ.
            telegram.check_subject(channel, data)
            if record_edna_status(db, channel, data):
                db.commit()
                return _ok()
            accept_telegram_status(db, channel, data)
        except CrmRequestError as exc:
            db.rollback()
            return JSONResponse({"error": exc.code}, status_code=exc.status_code)
        except telegram.TelegramError as exc:
            db.rollback()
            return JSONResponse({"error": str(exc)}, status_code=503 if exc.retryable else 422)
        except Exception:
            db.rollback()
            telegram.log_exception("Telegram status could not be persisted: channel=%s", channel.id)
            return JSONResponse({"error": "service_unavailable"}, status_code=503)
        return _ok()

    try:
        if record_edna_status(db, channel, data):
            db.commit()
            return _ok()
    except CrmRequestError as exc:
        db.rollback()
        return JSONResponse({"error": exc.code}, status_code=exc.status_code)
    except SQLAlchemyError:
        db.rollback()
        logger.error("CRM delivery fact could not be saved; webhook must be retried")
        return JSONResponse({"error": "service_unavailable"}, status_code=503)

    # Known CRM receipts still accept late delivery facts after disconnection.
    # Legacy messages keep their previous active-channel restriction.
    if not channel.is_active:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    logger.info("Status webhook (channel %s, type %s): %s", channel.id, channel.channel_type or "unknown", body[:500])

    # requestId вебхука = outMessageId из ответа на отправку. Собственный messageId
    # edna к нашим данным не привязан и для сопоставления бесполезен.
    request_id = str(data.get("requestId") or "")
    status_value = str(data.get("status") or "").upper()
    if not request_id:
        logger.warning("Status %s: вебхук без requestId — сопоставить не с чем", status_value or "?")
        return _ok()

    message = (
        db.query(Message)
        .filter_by(channel_id=channel.id, direction="outgoing", edna_request_id=request_id)
        .first()
    )
    if not message:
        # Обычное дело для сообщений, отправленных до появления этой связки.
        logger.info("Status %s: сообщение requestId=%s не найдено", status_value, request_id)
        if status_value in {"SENT", "DELIVERED", "READ"}:
            # A fast callback can arrive before the send worker commits Message.
            return JSONResponse({"error": "message_not_ready"}, status_code=503)
        return _ok()

    if status_value in FAILED_STATUSES:
        await _notify_undelivered(channel, message, status_value)
        return _ok()

    if status_value not in {"SENT", "DELIVERED", "READ"}:
        logger.info("Status %s для сообщения %s — метка не ставится", status_value, message.id)
        return _ok()

    try:
        await _confirm_delivery(db, channel, message)
    except Exception:
        logger.exception("Bitrix delivery confirmation failed: channel=%s message_id=%s status=%s",
                         channel.id, message.id, status_value)
        return JSONResponse({"error": "bitrix_confirmation_failed"}, status_code=503)
    logger.info("Bitrix delivery confirmed: channel=%s message_id=%s edna_status=%s",
                channel.id, message.id, status_value)
    return _ok()


async def _confirm_delivery(db: Session, channel: Channel, message: Message) -> None:
    """Снять ожидание отправки Bitrix по подтверждённому статусу edna."""
    portal: Portal = channel.portal
    # bitrix_chat_id хранит im_chat_id — название историческое, см. models.Message.
    if not (portal and message.line_id and message.bitrix_chat_id and message.im_message_id):
        raise RuntimeError("missing_openline_message_identifiers")
    await send_delivery_status(
        portal=portal,
        db=db,
        line_id=int(message.line_id),
        bitrix_chat_id=int(message.bitrix_chat_id),
        bitrix_message_id=int(message.im_message_id),
        # Битрикс знает этот диалог по «помеченному» id, а не по голому.
        chat_id=bitrix_chat_id_for(channel, message.subscriber_identifier or ""),
    )


async def _notify_undelivered(channel: Channel, message: Message, status_value: str) -> None:
    """Сказать оператору, что сообщение до клиента не дошло.

    Переиспользуем уведомление из задачи #2. Раньше оно срабатывало только когда
    падал НАШ запрос к edna; теперь ловим и случай, когда запрос прошёл, а клиенту
    сообщение так и не доставили — раньше об этом никто не узнавал."""
    payload = {
        "max_id": message.subscriber_identifier,
        "bitrix_chat_id": bitrix_chat_id_for(channel, message.subscriber_identifier or ""),
        "line_id": message.line_id,
        "msg_type": "media" if (message.content_type or "TEXT").upper() != "TEXT" else "text",
    }
    try:
        await notify_outgoing_undelivered(channel.id, payload, f"edna status {status_value}")
    except Exception as e:
        logger.warning("Status %s: уведомление о недоставке не ушло: %s", status_value, e)
