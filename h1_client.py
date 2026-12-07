import asyncio
import os
from decimal import Decimal
from typing import Any
from urllib.parse import quote, urlsplit
import aiohttp

H1_PANEL_API_URL = os.getenv("H1_PANEL_API_URL", "").rstrip("/")
H1_PANEL_API_TOKEN = os.getenv("H1_PANEL_API_TOKEN", "")
H1_INBOUND_ID = os.getenv("H1_INBOUND_ID", "").strip()
H1_API_TIMEOUT_SECONDS = float(os.getenv("H1_API_TIMEOUT_SECONDS", "15"))
ORDINARY_CHANNELS = ("main", "reality")

class H1APIError(RuntimeError):
    pass


class H1NotFound(H1APIError):
    client_missing = False


def _check_config(url: str, token: str) -> None:
    address = urlsplit(url)
    if address.scheme != "https" or not address.hostname or address.username or address.query or address.fragment:
        raise H1APIError("H1_PANEL_API_URL должен быть адресом HTTPS без параметров и учётных данных")
    if not token:
        raise H1APIError("Не задана переменная H1_PANEL_API_TOKEN")

async def _request(
    method: str,
    endpoint: str,
    *,
    json_body: dict[str, Any] | None = None,
    panel: tuple[str, str] | None = None,
) -> dict[str, Any]:
    base_url, token = panel or (H1_PANEL_API_URL, H1_PANEL_API_TOKEN)
    _check_config(base_url, token)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if json_body is not None:
        headers["Content-Type"] = "application/json"

    timeout = aiohttp.ClientTimeout(total=H1_API_TIMEOUT_SECONDS)
    url = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method, url, headers=headers, json=json_body, ssl=True, allow_redirects=False
            ) as response:
                try:
                    data = await response.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    data = None

                if not 200 <= response.status < 300:
                    if response.status == 404:
                        error = H1NotFound("H1 API вернул HTTP 404")
                        error.client_missing = isinstance(data, dict) and data.get("error") == "user_not_found"
                        raise error
                    raise H1APIError(f"H1 API вернул HTTP {response.status}")

                if not isinstance(data, dict):
                    raise H1APIError("H1 API вернул неожиданный формат ответа")
                if data.get("ok") is False:
                    raise H1APIError("H1 API отклонил запрос")
                return data
    except H1APIError:
        raise
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise H1APIError(f"Не удалось связаться с H1 API: {type(exc).__name__}") from None

async def get_inbounds() -> list[dict[str, Any]]:
    data = await _request("GET", "/inbounds")
    items = data.get("inbounds", data.get("items", []))
    if not isinstance(items, list):
        raise H1APIError("H1 API вернул некорректный список инбаундов")
    return [item for item in items if isinstance(item, dict)]

async def get_client(name: str) -> dict[str, Any] | None:
    return await get_client_replica(name)


async def set_lte_limit(name: str, limit_bytes: int, bytes_per_gb: int, *, panel=None) -> None:
    if limit_bytes <= 0 or bytes_per_gb <= 0:
        raise ValueError("Для LTE нужен положительный индивидуальный лимит")
    gb = float(Decimal(limit_bytes) / Decimal(bytes_per_gb))
    options = {"panel": panel} if panel else {}
    await _request("POST", f"{client_endpoint(name)}/h1cli", json_body={"bs_limit_gb": gb}, **options)


async def get_lte_node_client(name: str, panel: tuple[str, str]) -> dict[str, Any]:
    data = await _request("GET", client_endpoint(name), panel=panel)
    client = data.get("client")
    return client if isinstance(client, dict) else data


def client_endpoint(name: str, node_id: str | None = None) -> str:
    path = f"/clients/{quote(name, safe='')}"
    return f"/fed/lproxy/{quote(node_id, safe='')}{path}" if node_id else path


async def get_client_replica(name: str, node_id: str | None = None, *, strict: bool = False) -> dict[str, Any] | None:
    try:
        data = await _request("GET", client_endpoint(name, node_id))
    except H1NotFound as exc:
        if strict and not exc.client_missing:
            raise
        return None
    client = data.get("client")
    return client if isinstance(client, dict) else data


async def get_replica_nodes() -> tuple[str, ...]:
    data = await _request("GET", "/fed/lagg")
    nodes = data.get("nodes")
    if not isinstance(nodes, list) or any(not isinstance(node, dict) or not node.get("id") for node in nodes):
        raise H1APIError("H1 не подтвердил список реплик")
    ids = tuple(str(node["id"]) for node in nodes)
    if len(set(ids)) != len(ids):
        raise H1APIError("H1 вернул повторяющиеся ID реплик")
    return ids


async def remove_client_replica(name: str, node_id: str | None = None):
    try:
        await _request("DELETE", client_endpoint(name, node_id))
    except H1NotFound as exc:
        if not exc.client_missing:
            raise


async def unfunded_lte_node() -> str:
    data = await _request("GET", "/fed/lagg")
    nodes = data.get("nodes")
    if not isinstance(nodes, list):
        raise H1APIError("H1 не подтвердил список реплик")
    configured = os.getenv("LTE_H1_NODE_ID", "").strip()
    matches = [
        str(node["id"]) for node in nodes if isinstance(node, dict) and node.get("id") and (
            str(node["id"]) == configured if configured
            else "обход бс" in str(node.get("name", "")).casefold()
        )
    ]
    if len(matches) != 1:
        raise H1APIError("Нужна одна подтверждённая реплика LTE")
    return matches[0]


async def block_unfunded_lte(name: str, profile_uuid: str, node_id: str | None = None):
    node = node_id or await unfunded_lte_node()
    for delay in (0, 1, 2, 4, 6):
        if delay:
            await asyncio.sleep(delay)
        client = await get_client_replica(name, node, strict=True)
        if client is not None:
            if client.get("uuid") != profile_uuid:
                raise H1APIError("Польская реплика не подтвердила принадлежность профиля")
            break
    else:
        raise H1APIError("Профиль ещё не поступил на польскую реплику")
    await _request("PATCH", client_endpoint(name, node),
                   json_body={"channels": list(ORDINARY_CHANNELS), "inbound_ids": []})
    client = await get_client_replica(name, node, strict=True)
    if (not client or client.get("uuid") != profile_uuid or client.get("inbound_ids")
            or not isinstance(client.get("channels"), list) or "bs" in client["channels"]):
        raise H1APIError("Польская реплика не подтвердила отключение LTE")

async def get_provisioning_inbound_ids() -> list[str]:
    inbounds = await get_inbounds()
    available = []
    for inbound in inbounds:
        identifier = inbound.get("id") or inbound.get("inbound_id")
        enabled = inbound.get("enabled", inbound.get("enable"))
        if identifier and enabled is True and str(inbound.get("protocol", "")).lower() == "vless":
            available.append(str(identifier))
    if H1_INBOUND_ID:
        if H1_INBOUND_ID not in available:
            raise H1APIError("Заданный инбаунд отсутствует среди активных VLESS-инбаундов")
        return [H1_INBOUND_ID]
    if not available:
        raise H1APIError("Панель не вернула активные VLESS-инбаунды")
    return list(dict.fromkeys(available))

async def create_vpn_client(
    user_id: int,
    days: int,
    device_limit: int,
    traffic_limit_gb: float = 0,
    *,
    lte_limit_bytes: int = 0,
    lte_bytes_per_gb: int = 0,
) -> dict[str, Any]:
    if user_id <= 0:
        raise ValueError("user_id должен быть положительным")
    if days <= 0:
        raise ValueError("days должен быть больше нуля")
    if device_limit not in (3, 5, 7, 10):
        raise ValueError("device_limit должен быть 3, 5, 7 или 10")
    if traffic_limit_gb < 0:
        raise ValueError("traffic_limit_gb не может быть отрицательным")
    if lte_limit_bytes < 0 or (lte_limit_bytes and lte_bytes_per_gb <= 0):
        raise ValueError("LTE требует подтверждённый положительный лимит")

    name = f"tg_{user_id}"
    existing = await get_client(name)
    if existing is not None:
        raise H1APIError("Клиент уже существует в H1; требуется сверка перед повторной выдачей")

    inbound_ids = await get_provisioning_inbound_ids()
    node = None if lte_limit_bytes else await unfunded_lte_node()
    payload = {
        "name": name,
        "days": days,
        "device_limit": device_limit,
        "traffic_limit_gb": traffic_limit_gb,
        "manual": True,
        "channels": [*ORDINARY_CHANNELS, "bs"] if lte_limit_bytes else list(ORDINARY_CHANNELS),
        "inbound_ids": inbound_ids,
    }
    if lte_limit_bytes:
        payload["bs_limit_gb"] = float(Decimal(lte_limit_bytes) / Decimal(lte_bytes_per_gb))
    data = await _request("POST", "/create", json_body=payload)
    client = data.get("client")
    if not isinstance(client, dict):
        raise H1APIError("H1 не вернул объект созданного клиента")
    if node is not None:
        if not client.get("uuid"):
            raise H1APIError("H1 не подтвердил UUID нового профиля")
        await block_unfunded_lte(name, client["uuid"], node)
    return client

async def update_client_device_limit(name: str, device_limit: int) -> dict[str, Any]:
    if device_limit not in (3, 5, 7, 10):
        raise ValueError("device_limit должен быть 3, 5, 7 или 10")
    payload = {"device_limit": device_limit}
    data = await _request("PATCH", f"/clients/{quote(name, safe='')}", json_body=payload)
    client = data.get("client")
    if not isinstance(client, dict):
        raise H1APIError("H1 не вернул объект обновлённого клиента")
    return client


async def update_client_expiry(name: str, expires_at: int, device_limit: int | None = None):
    payload = {"expires_at": expires_at}
    if device_limit is not None:
        payload["device_limit"] = device_limit
    data = await _request("PATCH", f"/clients/{quote(name, safe='')}", json_body=payload)
    client = data.get("client")
    if not isinstance(client, dict) or str(client.get("expires_at")) != str(expires_at):
        raise H1APIError("Панель не подтвердила целевой срок подписки")
    if device_limit is not None and str(client.get("device_limit")) != str(device_limit):
        raise H1APIError("Панель не подтвердила лимит устройств")
    return client
