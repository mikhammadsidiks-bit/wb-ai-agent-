"""Small, read-only Wildberries API adapters used by the agent."""

from __future__ import annotations

import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from typing import Any


class WBError(RuntimeError):
    pass


def _request(token_env: str, host: str, path: str, *, method: str = "GET",
             query: dict[str, Any] | None = None, body: dict[str, Any] | None = None) -> Any:
    token = os.getenv(token_env, "").strip()
    if not token:
        return {"connected": False, "message": f"Не задан {token_env} в .env."}
    url = f"https://{host}{path}"
    if query:
        url += "?" + urlencode(query)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = Request(url, data=data, method=method, headers={
        "Authorization": token,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "WB-Seller-Agent/0.1",
    })
    try:
        with urlopen(request, timeout=25) as response:
            raw = response.read(2_000_000)
            if response.read(1):
                raise WBError("Ответ WB больше допустимого лимита 2 МБ.")
            return json.loads(raw.decode("utf-8")) if raw else {}
    except HTTPError as exc:
        if exc.code == 401:
            raise WBError(f"WB отклонил токен {token_env}: проверь категорию и срок действия.") from exc
        if exc.code == 403:
            raise WBError(f"У токена {token_env} нет прав для этого раздела WB.") from exc
        if exc.code == 429:
            raise WBError("WB ограничил частоту запросов. Подожди и повтори запрос позже.") from exc
        raise WBError(f"WB API вернул HTTP {exc.code}.") from exc
    except (URLError, TimeoutError) as exc:
        raise WBError("Не удалось связаться с WB API. Проверь интернет и попробуй позже.") from exc
    except json.JSONDecodeError as exc:
        raise WBError("WB API вернул ответ в неожиданном формате.") from exc


def get_product_cards(store_no: int, cursor_updated_at: str = "", cursor_nmid: int = 0) -> Any:
    cursor: dict[str, Any] = {"limit": 100}
    if cursor_updated_at and cursor_nmid:
        cursor.update(updatedAt=cursor_updated_at, nmID=cursor_nmid)
    return _request(f"WB_STORE_{store_no}_CONTENT_TOKEN", "content-api.wildberries.ru",
                    "/content/v2/get/cards/list", method="POST", body={
        "settings": {"sort": {"ascending": True}, "filter": {"withPhoto": -1}, "cursor": cursor}
    })


def get_new_fbs_orders(store_no: int) -> Any:
    return _request(f"WB_STORE_{store_no}_MARKETPLACE_TOKEN", "marketplace-api.wildberries.ru", "/api/v3/orders/new")


def execute_read_tool(name: str, args: dict[str, Any], store_no: int) -> str:
    if name == "wb_get_product_cards":
        result = get_product_cards(store_no, str(args.get("cursor_updated_at", "")), int(args.get("cursor_nmid", 0)))
    elif name == "wb_get_new_fbs_orders":
        result = get_new_fbs_orders(store_no)
    else:
        raise WBError("Этот WB-инструмент ещё не подключён.")
    if isinstance(result, dict) and result.get("connected") is False:
        summary = result
    elif name == "wb_get_product_cards" and isinstance(result, dict):
        cards = result.get("cards", [])
        summary = {
            "count_in_page": len(cards),
            "cards": [{key: card.get(key) for key in ("nmID", "vendorCode", "title", "brand", "subjectName", "updatedAt") if key in card}
                      for card in cards[:50]],
            "cursor": result.get("cursor"),
            "note": "Показано максимум 50 карточек; cursor можно передать для следующей страницы.",
        }
    elif name == "wb_get_new_fbs_orders" and isinstance(result, list):
        summary = {
            "count": len(result),
            "orders": [{key: order.get(key) for key in ("id", "nmId", "warehouseId", "price", "createdAt", "deliveryType") if key in order}
                       for order in result[:50] if isinstance(order, dict)],
        }
    else:
        summary = result
    return json.dumps(summary, ensure_ascii=False)

