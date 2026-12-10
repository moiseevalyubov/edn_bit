import logging
import time

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Portal
from app.services.token import get_valid_token

logger = logging.getLogger(__name__)
CONNECTOR_ID = "max_bot"


async def call_bitrix(portal: Portal, db: Session, method: str, params: dict) -> dict:
    if not portal.client_endpoint:
        raise ValueError(f"Portal {portal.domain!r} has no client_endpoint set")
    token = await get_valid_token(portal, db)
    url = f"{portal.client_endpoint}{method}"
    async with httpx.AsyncClient() as client:
        response = await client.post(url, json={**params, "auth": token}, timeout=10)
    if not response.is_success:
        logger.error("Bitrix24 API error [%s %s]: %s", response.status_code, method, response.text[:500])
    response.raise_for_status()
    return response.json()


async def register_connector(portal: Portal, db: Session) -> None:
    await call_bitrix(
        portal,
        db,
        "imconnector.register",
        {
            "ID": CONNECTOR_ID,
            "NAME": "edna MAX",
            "ICON": {
                "DATA_IMAGE": (
                    "data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22"
                    "%20viewBox%3D%220%200%2048%2048%22%3E%3Ccircle%20cx%3D%2224%22%20cy%3D%2224%22"
                    "%20r%3D%2224%22%20fill%3D%22%23005FF9%22%2F%3E%3Ctext%20x%3D%2212%22%20y%3D%2232%22"
                    "%20font-size%3D%2224%22%20fill%3D%22white%22%3EM%3C%2Ftext%3E%3C%2Fsvg%3E"
                ),
                "COLOR": "#005FF9",
            },
            "PLACEMENT_HANDLER": f"{settings.app_base_url}/settings",
            "COMMENT": "Подключение каналов edna MAX к Открытым линиям",
        },
    )


BOUND_EVENTS = [
    "OnImConnectorMessageAdd",
    "OnImConnectorDialogStart",
    "OnImConnectorDialogFinish",
    "OnAppUninstall",
]


async def _unbind_stale_handlers(portal: Portal, db: Session, handler_url: str) -> None:
    """Снять привязки наших событий, ведущие на посторонний адрес.

    `event.bind` только добавляет обработчик — старый остаётся. Поэтому при смене
    адреса приложения (переезд на другой хостинг, смена домена) в Битриксе копятся
    привязки, и одно событие уходит на все адреса сразу. Каждый получатель
    добросовестно отправляет сообщение клиенту — клиент получает несколько копий.

    Так и случилось 2026-08-12: после переезда с Render на Amvera остались обе
    привязки, ответ оператора приходил в оба приложения, и клиент видел дубль.
    Диагностика заняла полдня, потому что в логах нового стенда всё было чисто:
    второе сообщение отправлял другой сервер, со своей базой.

    Делается после привязки нового адреса — чтобы портал ни на миг не остался
    вовсе без обработчика."""
    try:
        result = await call_bitrix(portal, db, "event.get", {})
    except Exception as e:
        logger.warning("Не удалось получить список привязок событий: %s", e)
        return
    bindings = result.get("result") or []
    ours = {e.upper() for e in BOUND_EVENTS}
    for binding in bindings:
        if not isinstance(binding, dict):
            continue
        event = str(binding.get("event") or "")
        handler = str(binding.get("handler") or "")
        if event.upper() not in ours or not handler or handler == handler_url:
            continue
        try:
            await call_bitrix(portal, db, "event.unbind", {"event": event, "handler": handler})
            logger.warning("Снята устаревшая привязка события %s → %s", event, handler)
        except Exception as e:
            logger.warning("Не удалось снять привязку %s → %s: %s", event, handler, e)


async def bind_events(portal: Portal, db: Session) -> None:
    if not settings.app_base_url:
        logger.error("APP_BASE_URL is not set — cannot bind events")
        return
    handler_url = f"{settings.app_base_url}/handler"
    logger.info("Binding events with handler_url=%s", handler_url)
    for event in BOUND_EVENTS:
        try:
            await call_bitrix(portal, db, "event.bind", {"event": event, "handler": handler_url})
            logger.info("Bound event %s → %s", event, handler_url)
        except httpx.HTTPStatusError as e:
            # «Handler already binded» — не ошибка, а уже достигнутая цель. Раньше мы
            # на этом падали и обрывали цикл на ПЕРВОМ же событии: остальные три не
            # привязывались, а заодно не выполнялась чистка устаревших адресов ниже.
            # Обработчик привязывается один раз при установке, поэтому при каждом
            # открытии настроек мы неизбежно получаем этот ответ.
            if "already binded" in (e.response.text or "").lower():
                logger.info("Event %s already bound → %s", event, handler_url)
                continue
            logger.exception("Failed to bind event %s — portal may be in partial state", event)
            raise
        except Exception:
            logger.exception("Failed to bind event %s — portal may be in partial state", event)
            raise
    await _unbind_stale_handlers(portal, db, handler_url)


async def get_open_lines(portal: Portal, db: Session) -> list:
    result = await call_bitrix(portal, db, "imopenlines.config.list.get", {})
    return result.get("result", [])


async def create_open_line(portal: Portal, db: Session, name: str) -> str:
    result = await call_bitrix(
        portal,
        db,
        "imopenlines.config.add",
        {"fields": {"LINE_NAME": name, "QUEUE_TYPE": 0}},
    )
    line_id = str(result.get("result", ""))
    if not line_id:
        raise ValueError("Битрикс24 не вернул ID созданной линии")
    return line_id


async def activate_connector(portal: Portal, db: Session, line_id: str) -> None:
    await call_bitrix(
        portal,
        db,
        "imconnector.activate",
        {"CONNECTOR": CONNECTOR_ID, "LINE": int(line_id), "ACTIVE": "1"},
    )


def _user_block(user_id: str, user_name: str, user_last_name: str | None, user_phone: str | None = None) -> dict:
    """Client identity for Bitrix. Фамилия идёт отдельным полем `last_name`, чтобы
    контакт в CRM создавался с именем и фамилией, а не одной строкой."""
    block = {"id": user_id, "name": user_name, "skip_phone_validate": "Y"}
    if user_last_name:
        block["last_name"] = user_last_name
    # Телефон edna присылает не всегда. Проверяем, подхватит ли Битрикс существующий
    # контакт по номеру (задача #12) или заведёт нового «Гостя».
    if user_phone:
        block["phone"] = user_phone
    return block


def _chat_block(chat_id: str, user_name: str, user_last_name: str | None) -> dict:
    """Название диалога. Без него Битрикс подставляет идентификатор клиента, и в
    списке чатов оператор видит цифры вместо имени."""
    name = f"{user_name} {user_last_name}".strip() if user_last_name else user_name
    return {"id": chat_id, "name": name} if name else {"id": chat_id}


async def send_message_to_bitrix(
    portal: Portal,
    db: Session,
    chat_id: str,
    user_id: str,
    user_name: str,
    text: str,
    msg_id: str,
    user_last_name: str | None = None,
    user_phone: str | None = None,
) -> dict:
    line_id = portal.open_line_id or "0"
    result = await call_bitrix(
        portal,
        db,
        "imconnector.send.messages",
        {
            "CONNECTOR": CONNECTOR_ID,
            "LINE": int(line_id),
            "MESSAGES": [
                {
                    "user": _user_block(user_id, user_name, user_last_name, user_phone),
                    "message": {
                        "id": msg_id,
                        "date": int(time.time()),
                        "text": text,
                    },
                    "chat": _chat_block(chat_id, user_name, user_last_name),
                }
            ],
        },
    )
    return result


async def send_file_to_bitrix(
    portal: Portal,
    db: Session,
    chat_id: str,
    user_id: str,
    user_name: str,
    msg_id: str,
    file_url: str,
    file_name: str,
    caption: str | None = None,
    user_last_name: str | None = None,
    user_phone: str | None = None,
) -> dict:
    line_id = portal.open_line_id or "0"
    message: dict = {
        "id": msg_id,
        "date": int(time.time()),
        "files": [{"url": file_url, "name": file_name}],
    }
    if caption:
        message["text"] = caption
    result = await call_bitrix(
        portal,
        db,
        "imconnector.send.messages",
        {
            "CONNECTOR": CONNECTOR_ID,
            "LINE": int(line_id),
            "MESSAGES": [
                {
                    "user": _user_block(user_id, user_name, user_last_name, user_phone),
                    "message": message,
                    "chat": _chat_block(chat_id, user_name, user_last_name),
                }
            ],
        },
    )
    return result


async def send_undelivered_notice(
    portal: Portal,
    db: Session,
    line_id: int,
    chat_id: str,
    user_id: str,
    notice_text: str,
    user_name: str | None = None,
    user_last_name: str | None = None,
) -> None:
    """Show the operator that an outgoing message could NOT be delivered to MAX.

    Bitrix connector API has no native "undelivered" status for outgoing messages —
    only positive confirmations exist (delivery / reading). As a workaround we inject
    a visible service notice into the same Open Line dialog (imconnector.send.messages).

    To land in the EXISTING dialog (and not spawn a new "Гость" contact), the user block
    must match the original incoming message exactly: same user.id and name as were sent
    to Bitrix for this client's messages. chat.id is the external chat id (= client's id).
    `disable_crm: Y` keeps it out of the CRM tracker.
    """
    user_block: dict = {"id": user_id, "skip_phone_validate": "Y"}
    if user_name:
        user_block["name"] = user_name
    if user_last_name:
        user_block["last_name"] = user_last_name
    await call_bitrix(
        portal,
        db,
        "imconnector.send.messages",
        {
            "CONNECTOR": CONNECTOR_ID,
            "LINE": line_id,
            "MESSAGES": [
                {
                    "user": user_block,
                    "message": {
                        "id": f"undelivered-{int(time.time() * 1000)}",
                        "date": int(time.time()),
                        "text": notice_text,
                        "disable_crm": "Y",
                    },
                    "chat": {"id": chat_id},
                }
            ],
        },
    )


async def send_delivery_status(
    portal: Portal,
    db: Session,
    line_id: int,
    bitrix_chat_id: int,
    bitrix_message_id: int,
    chat_id: str,
) -> None:
    params = {
        "CONNECTOR": CONNECTOR_ID,
        "LINE": line_id,
        "MESSAGES": [
            {
                "im": {"chat_id": bitrix_chat_id, "message_id": bitrix_message_id},
                "message": {"id": ["delivered"], "date": int(time.time())},
                "chat": {"id": chat_id},
            }
        ],
    }
    # Bitrix also marks reading; this UI limitation is accepted for SENT receipts.
    # OAuth is added inside call_bitrix, never logged.
    logger.info("MAX Bitrix delivery request: %s", params)
    response = await call_bitrix(portal, db, "imconnector.send.status.delivery", params)
    result = response.get("result") if isinstance(response, dict) else None
    confirmed = result.get("SUCCESS") is True if isinstance(result, dict) else result is True
    logger.info("MAX Bitrix delivery response: SUCCESS=%s", confirmed)
    if not confirmed or response.get("error"):
        raise RuntimeError("bitrix_delivery_not_confirmed")
