"""Durable identities and absolute issuance targets for 3x-ui.

This is additive. It does not migrate or adopt H1 subscriptions.
"""
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

import aiosqlite


class ProvisioningConflict(RuntimeError):
    """A retry or legacy profile cannot be safely assigned to this operation."""


class Identity(Protocol):
    email: str
    client_id: str
    subscription_id: str


@dataclass(frozen=True)
class PreparedOperation:
    user_id: int
    operation_id: str
    email: str
    client_id: str
    subscription_id: str
    expires_at: int
    ip_limit: int
    completed: bool
    action: str
    deployment_id: str


async def init_xui_store(path: str | Path) -> None:
    async with aiosqlite.connect(path) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS xui_entitlement_bindings (
            user_id INTEGER PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            client_id TEXT NOT NULL UNIQUE,
            subscription_id TEXT NOT NULL UNIQUE,
            deployment_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS xui_entitlement_operations (
            operation_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES xui_entitlement_bindings(user_id),
            expires_at INTEGER NOT NULL,
            ip_limit INTEGER NOT NULL,
            action TEXT NOT NULL CHECK(action IN ('ensure', 'update', 'revoke')),
            completed INTEGER NOT NULL DEFAULT 0 CHECK(completed IN (0, 1))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS xui_one_pending_per_user
            ON xui_entitlement_operations(user_id) WHERE completed=0;
        """)
        await db.commit()


async def _one(db, sql, args=()):
    async with db.execute(sql, args) as cursor:
        return await cursor.fetchone()


async def prepare_operation(
    path: str | Path, user_id: int, operation_id: str,
    identity_factory: Callable[[], Identity], *, expires_at: int, ip_limit: int,
    deployment_id: str, action: str = "ensure", existing_only: bool = False,
) -> PreparedOperation | None:
    if (type(user_id) is not int or user_id <= 0 or not operation_id
            or len(operation_id) > 160 or type(expires_at) is not int or expires_at <= 0
            or type(ip_limit) is not int or ip_limit not in (3, 5, 7, 10)
            or not isinstance(deployment_id, str) or not deployment_id or len(deployment_id) > 128
            or action not in ("ensure", "update", "revoke")):
        raise ValueError("Некорректные параметры операции 3x-ui")

    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        binding = await _one(db, """
            SELECT email, client_id, subscription_id, deployment_id
            FROM xui_entitlement_bindings WHERE user_id=?
        """, (user_id,))
        if binding and binding[3] != deployment_id:
            raise ProvisioningConflict("Конфигурация панели или локаций изменилась")
        if binding:
            binding = binding[:3]
        old = await _one(db, """
            SELECT user_id, expires_at, ip_limit, completed, action
            FROM xui_entitlement_operations WHERE operation_id=?
        """, (operation_id,))
        if old:
            saved_user, saved_exp, saved_ip, completed, saved_action = old
            if not binding or saved_user != user_id or saved_action != action:
                raise ProvisioningConflict("Операция привязана к другому профилю или действию")
            return PreparedOperation(user_id, operation_id, *binding,
                                     saved_exp, saved_ip, bool(completed), saved_action, deployment_id)
        if existing_only:
            return None
        if await _one(db, """
            SELECT 1 FROM xui_entitlement_operations WHERE user_id=? AND completed=0
        """, (user_id,)):
            raise ProvisioningConflict("Сначала завершите предыдущую операцию 3x-ui")
        if binding and action == "ensure":
            raise ProvisioningConflict("Первая выдача уже привязана к сохранённой операции")
        if not binding:
            if action != "ensure":
                raise ProvisioningConflict("Нет подтверждённой привязки 3x-ui")
            if await _one(db, """
                SELECT 1 FROM subscriptions WHERE user_id=? AND COALESCE(vpn_client_id, '') <> ''
            """, (user_id,)):
                raise ProvisioningConflict("Старый профиль нельзя автоматически присвоить 3x-ui")
            identity = identity_factory()
            binding = (identity.email, identity.client_id, identity.subscription_id)
            if any(not isinstance(value, str) or not value for value in binding):
                raise ValueError("Некорректный идентификатор 3x-ui")
            await db.execute("INSERT INTO xui_entitlement_bindings VALUES (?, ?, ?, ?, ?)",
                             (user_id, *binding, deployment_id))
        await db.execute("""
            INSERT INTO xui_entitlement_operations
                (operation_id, user_id, expires_at, ip_limit, action)
            VALUES (?, ?, ?, ?, ?)
        """, (operation_id, user_id, expires_at, ip_limit, action))
        await db.commit()
    return PreparedOperation(user_id, operation_id, *binding, expires_at, ip_limit, False, action, deployment_id)


async def finish_operation(path: str | Path, op: PreparedOperation) -> None:
    """Call only after readback matches the stored identity and absolute target."""
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        result = await db.execute("""
            UPDATE xui_entitlement_operations SET completed=1
            WHERE operation_id=? AND user_id=? AND expires_at=? AND ip_limit=? AND action=?
              AND EXISTS (
                SELECT 1 FROM xui_entitlement_bindings b
                WHERE b.user_id=xui_entitlement_operations.user_id
                  AND b.email=? AND b.client_id=? AND b.subscription_id=? AND b.deployment_id=?
              )
        """, (op.operation_id, op.user_id, op.expires_at, op.ip_limit, op.action,
              op.email, op.client_id, op.subscription_id, op.deployment_id))
        if result.rowcount != 1:
            raise ProvisioningConflict("Параметры подтверждения не совпали с сохранённой операцией")
        await db.commit()
