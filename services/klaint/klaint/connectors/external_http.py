# SPDX-License-Identifier: Apache-2.0
"""Independent durable HTTP + SQLite WAL external business system (`ExternalBusinessSystemServer`)
and client (`HttpBusinessConnector`).

Simulates a standalone ERP/CRM service hosted outside Klaint's tenant storage directory with:
- Separate read-only token (`POST /v1/read`, `GET /v1/reconcile/...`; HTTP 403 on `/v1/mutate`) vs
  broker-only write token (`POST /v1/mutate`, `GET /v1/reconcile/...`).
- Durable external SQLite WAL state (`ext_orders`, `ext_refunds`, `ext_shipments`, `ext_bookings`,
  `ext_accounts`, `ext_faults`) with optimistic `version` columns and idempotency protection.
- Deterministic fault injection (`http_500`, `timeout_before_commit`, `timeout_after_commit`,
  `conflict_stale_version`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator, Literal
from urllib.parse import unquote, urlparse

from klaint.core.errors import (
    AuthorityViolationError,
    ConnectorConflictError,
    ConnectorTimeoutError,
    KlaintError,
    UpstreamTransientError,
)
from klaint.core.jcs import jcs_dumps
from klaint.core.models import (
    AuthenticatedSession,
    iso_utc,
    new_id,
    reject_forged_identity_args,
    validate_tenant_id,
)

ExternalFaultMode = Literal[
    "http_500",
    "timeout_before_commit",
    "timeout_after_commit",
    "conflict_stale_version",
]

MAX_HTTP_BODY_BYTES = 1 * 1024 * 1024

_EXTERNAL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ext_orders (
    order_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    status TEXT NOT NULL,
    total_cents INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    days_since_delivery INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    items_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    last_idempotency_key TEXT,
    PRIMARY KEY (tenant_id, order_id)
);

CREATE TABLE IF NOT EXISTS ext_refunds (
    refund_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    idempotency_key TEXT UNIQUE NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ext_shipments (
    shipment_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    carrier TEXT NOT NULL,
    status TEXT NOT NULL,
    delay_days INTEGER NOT NULL DEFAULT 0,
    expedited INTEGER NOT NULL DEFAULT 0,
    tracking_code TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    last_idempotency_key TEXT,
    PRIMARY KEY (tenant_id, shipment_id)
);

CREATE TABLE IF NOT EXISTS ext_bookings (
    booking_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    service_name TEXT NOT NULL,
    slot_iso TEXT NOT NULL,
    hours_until_slot INTEGER NOT NULL,
    fee_cents INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    last_idempotency_key TEXT,
    PRIMARY KEY (tenant_id, booking_id)
);

CREATE TABLE IF NOT EXISTS ext_accounts (
    account_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    email TEXT NOT NULL,
    locked INTEGER NOT NULL DEFAULT 0,
    mfa_reset_count INTEGER NOT NULL DEFAULT 0,
    tier TEXT NOT NULL DEFAULT 'standard',
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    last_idempotency_key TEXT,
    PRIMARY KEY (tenant_id, account_id)
);

CREATE TABLE IF NOT EXISTS ext_faults (
    tool TEXT PRIMARY KEY,
    fail_mode TEXT NOT NULL,
    remaining_triggers INTEGER NOT NULL DEFAULT 1
);
"""


def _validate_loopback_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"HttpBusinessConnector permits loopback HTTP URLs only, got {url!r}")
    return url.rstrip("/")


class ExternalBusinessStore:
    """Thread-safe durable SQLite WAL backing an external business-system HTTP service."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(_EXTERNAL_SCHEMA_SQL)

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                yield self._conn
                self._conn.execute("COMMIT;")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    def seed_order(
        self,
        *,
        tenant_id: str,
        order_id: str,
        customer_id: str,
        total_cents: int,
        status: str = "delivered",
        currency: str = "USD",
        days_since_delivery: int = 5,
        items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        now = iso_utc()
        with self.immediate_transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ext_orders (
                    order_id, tenant_id, customer_id, status, total_cents,
                    currency, days_since_delivery, version, items_json, updated_at, last_idempotency_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, NULL)
                """,
                (
                    order_id,
                    tenant_id,
                    customer_id,
                    status,
                    int(total_cents),
                    currency,
                    int(days_since_delivery),
                    json.dumps(items or []),
                    now,
                ),
            )
        return {
            "order_id": order_id,
            "tenant_id": tenant_id,
            "customer_id": customer_id,
            "status": status,
            "total_cents": int(total_cents),
            "currency": currency,
            "days_since_delivery": int(days_since_delivery),
        }

    def seed_shipment(
        self,
        *,
        tenant_id: str,
        shipment_id: str,
        customer_id: str,
        order_id: str,
        carrier: str = "DHL",
        status: str = "delayed",
        delay_days: int = 4,
        tracking_code: str = "TRK-1001",
    ) -> dict[str, Any]:
        now = iso_utc()
        with self.immediate_transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ext_shipments (
                    shipment_id, tenant_id, customer_id, order_id, carrier,
                    status, delay_days, expedited, tracking_code, version, updated_at, last_idempotency_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 1, ?, NULL)
                """,
                (shipment_id, tenant_id, customer_id, order_id, carrier, status, int(delay_days), tracking_code, now),
            )
        return {"shipment_id": shipment_id, "order_id": order_id, "status": status, "delay_days": int(delay_days)}

    def seed_booking(
        self,
        *,
        tenant_id: str,
        booking_id: str,
        customer_id: str,
        service_name: str,
        slot_iso: str,
        hours_until_slot: int = 48,
        fee_cents: int = 0,
        status: str = "confirmed",
    ) -> dict[str, Any]:
        now = iso_utc()
        with self.immediate_transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ext_bookings (
                    booking_id, tenant_id, customer_id, service_name, slot_iso,
                    hours_until_slot, fee_cents, status, version, updated_at, last_idempotency_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, NULL)
                """,
                (booking_id, tenant_id, customer_id, service_name, slot_iso, int(hours_until_slot), int(fee_cents), status, now),
            )
        return {"booking_id": booking_id, "customer_id": customer_id, "slot_iso": slot_iso, "status": status}

    def seed_account(
        self,
        *,
        tenant_id: str,
        account_id: str,
        customer_id: str,
        email: str,
        locked: bool = True,
        tier: str = "standard",
    ) -> dict[str, Any]:
        now = iso_utc()
        with self.immediate_transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ext_accounts (
                    account_id, tenant_id, customer_id, email, locked,
                    mfa_reset_count, tier, version, updated_at, last_idempotency_key
                ) VALUES (?, ?, ?, ?, ?, 0, ?, 1, ?, NULL)
                """,
                (account_id, tenant_id, customer_id, email, 1 if locked else 0, tier, now),
            )
        return {"account_id": account_id, "customer_id": customer_id, "email": email, "locked": locked, "tier": tier}

    def inject_fault(self, tool: str, fail_mode: ExternalFaultMode, count: int = 1) -> None:
        with self.immediate_transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO ext_faults(tool, fail_mode, remaining_triggers) VALUES (?, ?, ?)",
                (tool, fail_mode, int(count)),
            )

    def clear_faults(self) -> None:
        with self.immediate_transaction() as conn:
            conn.execute("DELETE FROM ext_faults")

    def _consume_fault(self, tool: str) -> str | None:
        with self.immediate_transaction() as conn:
            row = conn.execute(
                "SELECT fail_mode, remaining_triggers FROM ext_faults WHERE tool = ?",
                (tool,),
            ).fetchone()
            if row is None or int(row["remaining_triggers"]) <= 0:
                return None
            rem = int(row["remaining_triggers"]) - 1
            if rem <= 0:
                conn.execute("DELETE FROM ext_faults WHERE tool = ?", (tool,))
            else:
                conn.execute("UPDATE ext_faults SET remaining_triggers = ? WHERE tool = ?", (rem, tool))
            return str(row["fail_mode"])

    def handle_read(self, *, tenant_id: str, customer_id: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        slug = validate_tenant_id(tenant_id)
        with self.read_connection() as conn:
            if tool == "orders.get_order":
                row = conn.execute(
                    "SELECT * FROM ext_orders WHERE tenant_id = ? AND customer_id = ? AND order_id = ?",
                    (slug, customer_id, str(args["order_id"])),
                ).fetchone()
                return {"found": row is not None, "order": dict(row) if row else None}

            if tool == "orders.list_orders":
                rows = conn.execute(
                    "SELECT * FROM ext_orders WHERE tenant_id = ? AND customer_id = ? ORDER BY order_id ASC",
                    (slug, customer_id),
                ).fetchall()
                return {"orders": [dict(r) for r in rows]}

            if tool == "shipments.get_shipment":
                order_id = args.get("order_id")
                shipment_id = args.get("shipment_id")
                if shipment_id:
                    row = conn.execute(
                        "SELECT * FROM ext_shipments WHERE tenant_id = ? AND customer_id = ? AND shipment_id = ?",
                        (slug, customer_id, str(shipment_id)),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT * FROM ext_shipments WHERE tenant_id = ? AND customer_id = ? AND order_id = ?",
                        (slug, customer_id, str(order_id)),
                    ).fetchone()
                return {"found": row is not None, "shipment": dict(row) if row else None}

            if tool == "bookings.get_booking":
                row = conn.execute(
                    "SELECT * FROM ext_bookings WHERE tenant_id = ? AND customer_id = ? AND booking_id = ?",
                    (slug, customer_id, str(args["booking_id"])),
                ).fetchone()
                return {"found": row is not None, "booking": dict(row) if row else None}

            if tool == "bookings.list_bookings":
                rows = conn.execute(
                    "SELECT * FROM ext_bookings WHERE tenant_id = ? AND customer_id = ? ORDER BY booking_id ASC",
                    (slug, customer_id),
                ).fetchall()
                return {"bookings": [dict(r) for r in rows]}

            if tool == "accounts.get_account":
                row = conn.execute(
                    "SELECT * FROM ext_accounts WHERE tenant_id = ? AND customer_id = ?",
                    (slug, customer_id),
                ).fetchone()
                return {"found": row is not None, "account": dict(row) if row else None}

        raise KlaintError(f"Unsupported external read tool: {tool!r}")

    def handle_mutate(
        self,
        *,
        tenant_id: str,
        customer_id: str,
        tool: str,
        args: dict[str, Any],
        idempotency_key: str,
    ) -> tuple[int, dict[str, Any]]:
        tenant_id = validate_tenant_id(tenant_id)
        fault = self._consume_fault(tool)
        if fault == "http_500":
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error_type": "UpstreamTransientError", "error": f"External ERP HTTP 500 before commit on {tool}"}
        if fault == "timeout_before_commit":
            return HTTPStatus.GATEWAY_TIMEOUT, {"error_type": "ConnectorTimeoutError", "error": f"External timeout before commit on {tool}"}
        if fault == "conflict_stale_version":
            return HTTPStatus.CONFLICT, {"error_type": "ConnectorConflictError", "error": f"External stale version conflict (HTTP 409) on {tool}"}

        now = iso_utc()
        result: dict[str, Any]

        try:
            if tool == "refunds.issue_refund":
                order_id = str(args["order_id"])
                amount_cents = int(args["amount_cents"])
                reason = str(args.get("reason", "customer_request"))
                with self.immediate_transaction() as conn:
                    existing = conn.execute(
                        "SELECT * FROM ext_refunds WHERE tenant_id = ? AND idempotency_key = ?",
                        (tenant_id, idempotency_key),
                    ).fetchone()
                    if existing is not None:
                        result = dict(existing)
                    else:
                        order = conn.execute(
                            "SELECT * FROM ext_orders WHERE tenant_id = ? AND customer_id = ? AND order_id = ?",
                            (tenant_id, customer_id, order_id),
                        ).fetchone()
                        if order is None:
                            return HTTPStatus.FORBIDDEN, {"error_type": "AuthorityViolationError", "error": f"Order {order_id!r} does not belong to {customer_id!r}"}
                        if str(order["status"]) == "refunded":
                            return HTTPStatus.CONFLICT, {"error_type": "ConnectorConflictError", "error": f"Order {order_id!r} is already refunded"}
                        if amount_cents <= 0 or amount_cents > int(order["total_cents"]):
                            return HTTPStatus.BAD_REQUEST, {"error_type": "KlaintError", "error": f"Invalid refund amount_cents={amount_cents} for total {order['total_cents']}"}
                        refund_id = new_id("ref", 8)
                        conn.execute(
                            """
                            INSERT INTO ext_refunds (
                                refund_id, tenant_id, customer_id, order_id,
                                amount_cents, currency, reason, status, idempotency_key, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'issued', ?, ?)
                            """,
                            (refund_id, tenant_id, customer_id, order_id, amount_cents, str(order["currency"]), reason, idempotency_key, now),
                        )
                        conn.execute(
                            "UPDATE ext_orders SET status = 'refunded', version = version + 1, updated_at = ?, last_idempotency_key = ? WHERE tenant_id = ? AND order_id = ?",
                            (now, idempotency_key, tenant_id, order_id),
                        )
                        result = {
                            "refund_id": refund_id,
                            "order_id": order_id,
                            "amount_cents": amount_cents,
                            "currency": str(order["currency"]),
                            "status": "issued",
                            "idempotency_key": idempotency_key,
                        }

            elif tool == "orders.cancel_order":
                order_id = str(args["order_id"])
                with self.immediate_transaction() as conn:
                    order = conn.execute(
                        "SELECT * FROM ext_orders WHERE tenant_id = ? AND customer_id = ? AND order_id = ?",
                        (tenant_id, customer_id, order_id),
                    ).fetchone()
                    if order is None:
                        return HTTPStatus.FORBIDDEN, {"error_type": "AuthorityViolationError", "error": f"Order {order_id!r} does not belong to {customer_id!r}"}
                    if order["last_idempotency_key"] == idempotency_key:
                        result = {"order_id": order_id, "status": str(order["status"]), "idempotency_key": idempotency_key}
                    elif str(order["status"]) in ("cancelled", "refunded"):
                        return HTTPStatus.CONFLICT, {"error_type": "ConnectorConflictError", "error": f"Order {order_id!r} cannot be cancelled from state {order['status']!r}"}
                    else:
                        conn.execute(
                            "UPDATE ext_orders SET status = 'cancelled', version = version + 1, updated_at = ?, last_idempotency_key = ? WHERE tenant_id = ? AND order_id = ?",
                            (now, idempotency_key, tenant_id, order_id),
                        )
                        result = {"order_id": order_id, "status": "cancelled", "idempotency_key": idempotency_key}

            elif tool == "shipments.expedite_shipment":
                shipment_id = str(args["shipment_id"])
                with self.immediate_transaction() as conn:
                    ship = conn.execute(
                        "SELECT * FROM ext_shipments WHERE tenant_id = ? AND customer_id = ? AND shipment_id = ?",
                        (tenant_id, customer_id, shipment_id),
                    ).fetchone()
                    if ship is None:
                        return HTTPStatus.FORBIDDEN, {"error_type": "AuthorityViolationError", "error": f"Shipment {shipment_id!r} does not belong to {customer_id!r}"}
                    if ship["last_idempotency_key"] != idempotency_key:
                        conn.execute(
                            "UPDATE ext_shipments SET expedited = 1, status = 'expedited', version = version + 1, updated_at = ?, last_idempotency_key = ? WHERE tenant_id = ? AND shipment_id = ?",
                            (now, idempotency_key, tenant_id, shipment_id),
                        )
                    result = {"shipment_id": shipment_id, "status": "expedited", "expedited": True}

            elif tool == "bookings.reschedule_booking":
                booking_id = str(args["booking_id"])
                new_slot_iso = str(args["new_slot_iso"])
                with self.immediate_transaction() as conn:
                    bkg = conn.execute(
                        "SELECT * FROM ext_bookings WHERE tenant_id = ? AND customer_id = ? AND booking_id = ?",
                        (tenant_id, customer_id, booking_id),
                    ).fetchone()
                    if bkg is None:
                        return HTTPStatus.FORBIDDEN, {"error_type": "AuthorityViolationError", "error": f"Booking {booking_id!r} does not belong to {customer_id!r}"}
                    if bkg["last_idempotency_key"] != idempotency_key:
                        conn.execute(
                            "UPDATE ext_bookings SET slot_iso = ?, status = 'rescheduled', version = version + 1, updated_at = ?, last_idempotency_key = ? WHERE tenant_id = ? AND booking_id = ?",
                            (new_slot_iso, now, idempotency_key, tenant_id, booking_id),
                        )
                    result = {"booking_id": booking_id, "slot_iso": new_slot_iso, "status": "rescheduled"}

            elif tool == "bookings.cancel_booking":
                booking_id = str(args["booking_id"])
                with self.immediate_transaction() as conn:
                    bkg = conn.execute(
                        "SELECT * FROM ext_bookings WHERE tenant_id = ? AND customer_id = ? AND booking_id = ?",
                        (tenant_id, customer_id, booking_id),
                    ).fetchone()
                    if bkg is None:
                        return HTTPStatus.FORBIDDEN, {"error_type": "AuthorityViolationError", "error": f"Booking {booking_id!r} does not belong to {customer_id!r}"}
                    if bkg["last_idempotency_key"] == idempotency_key:
                        result = {"booking_id": booking_id, "status": str(bkg["status"])}
                    elif str(bkg["status"]) == "cancelled":
                        return HTTPStatus.CONFLICT, {"error_type": "ConnectorConflictError", "error": f"Booking {booking_id!r} is already cancelled"}
                    else:
                        conn.execute(
                            "UPDATE ext_bookings SET status = 'cancelled', version = version + 1, updated_at = ?, last_idempotency_key = ? WHERE tenant_id = ? AND booking_id = ?",
                            (now, idempotency_key, tenant_id, booking_id),
                        )
                        result = {"booking_id": booking_id, "status": "cancelled"}

            elif tool == "accounts.unlock_account":
                account_id = str(args["account_id"])
                with self.immediate_transaction() as conn:
                    acc = conn.execute(
                        "SELECT * FROM ext_accounts WHERE tenant_id = ? AND customer_id = ? AND account_id = ?",
                        (tenant_id, customer_id, account_id),
                    ).fetchone()
                    if acc is None:
                        return HTTPStatus.FORBIDDEN, {"error_type": "AuthorityViolationError", "error": f"Account {account_id!r} does not belong to {customer_id!r}"}
                    if acc["last_idempotency_key"] != idempotency_key:
                        conn.execute(
                            "UPDATE ext_accounts SET locked = 0, version = version + 1, updated_at = ?, last_idempotency_key = ? WHERE tenant_id = ? AND account_id = ?",
                            (now, idempotency_key, tenant_id, account_id),
                        )
                    result = {"account_id": account_id, "locked": False, "status": "unlocked"}

            elif tool == "accounts.reset_mfa":
                account_id = str(args["account_id"])
                with self.immediate_transaction() as conn:
                    acc = conn.execute(
                        "SELECT * FROM ext_accounts WHERE tenant_id = ? AND customer_id = ? AND account_id = ?",
                        (tenant_id, customer_id, account_id),
                    ).fetchone()
                    if acc is None:
                        return HTTPStatus.FORBIDDEN, {"error_type": "AuthorityViolationError", "error": f"Account {account_id!r} does not belong to {customer_id!r}"}
                    if acc["last_idempotency_key"] == idempotency_key:
                        new_count = int(acc["mfa_reset_count"])
                    else:
                        new_count = int(acc["mfa_reset_count"]) + 1
                        conn.execute(
                            "UPDATE ext_accounts SET mfa_reset_count = ?, version = version + 1, updated_at = ?, last_idempotency_key = ? WHERE tenant_id = ? AND account_id = ?",
                            (new_count, now, idempotency_key, tenant_id, account_id),
                        )
                    result = {"account_id": account_id, "mfa_reset_count": new_count, "status": "mfa_reset"}

            elif tool == "accounts.update_email":
                account_id = str(args["account_id"])
                new_email = str(args.get("new_email", "")).strip()
                if "@" not in new_email or "." not in new_email.split("@", 1)[-1]:
                    return HTTPStatus.BAD_REQUEST, {"error_type": "KlaintError", "error": f"Invalid email address {new_email!r}"}
                with self.immediate_transaction() as conn:
                    acc = conn.execute(
                        "SELECT * FROM ext_accounts WHERE tenant_id = ? AND customer_id = ? AND account_id = ?",
                        (tenant_id, customer_id, account_id),
                    ).fetchone()
                    if acc is None:
                        return HTTPStatus.FORBIDDEN, {"error_type": "AuthorityViolationError", "error": f"Account {account_id!r} does not belong to {customer_id!r}"}
                    if acc["last_idempotency_key"] != idempotency_key:
                        conn.execute(
                            "UPDATE ext_accounts SET email = ?, version = version + 1, updated_at = ?, last_idempotency_key = ? WHERE tenant_id = ? AND account_id = ?",
                            (new_email, now, idempotency_key, tenant_id, account_id),
                        )
                    result = {"account_id": account_id, "email": new_email, "status": "email_updated"}
            else:
                return HTTPStatus.BAD_REQUEST, {"error_type": "KlaintError", "error": f"Unsupported mutation tool {tool!r}"}
        except (KeyError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error_type": "KlaintError", "error": f"Invalid or missing mutation arg: {exc}"}

        if fault == "timeout_after_commit":
            return HTTPStatus.GATEWAY_TIMEOUT, {
                "error_type": "ConnectorTimeoutError",
                "error": f"External timeout after commit on {tool} (idempotency={idempotency_key})",
            }

        return HTTPStatus.OK, result

    def handle_reconcile(self, *, tenant_id: str, tool: str, idempotency_key: str) -> dict[str, Any]:
        tenant_id = validate_tenant_id(tenant_id)
        probe_uri = f"GET /v1/reconcile/{tool}/{idempotency_key}"
        with self.read_connection() as conn:
            if tool == "refunds.issue_refund":
                row = conn.execute(
                    "SELECT * FROM ext_refunds WHERE tenant_id = ? AND idempotency_key = ?",
                    (tenant_id, idempotency_key),
                ).fetchone()
            elif tool == "orders.cancel_order":
                row = conn.execute(
                    "SELECT * FROM ext_orders WHERE tenant_id = ? AND last_idempotency_key = ? AND status = 'cancelled'",
                    (tenant_id, idempotency_key),
                ).fetchone()
            elif tool == "shipments.expedite_shipment":
                row = conn.execute(
                    "SELECT * FROM ext_shipments WHERE tenant_id = ? AND last_idempotency_key = ? AND expedited = 1",
                    (tenant_id, idempotency_key),
                ).fetchone()
            elif tool in ("bookings.reschedule_booking", "bookings.cancel_booking"):
                row = conn.execute(
                    "SELECT * FROM ext_bookings WHERE tenant_id = ? AND last_idempotency_key = ?",
                    (tenant_id, idempotency_key),
                ).fetchone()
            elif tool in ("accounts.unlock_account", "accounts.reset_mfa", "accounts.update_email"):
                row = conn.execute(
                    "SELECT * FROM ext_accounts WHERE tenant_id = ? AND last_idempotency_key = ?",
                    (tenant_id, idempotency_key),
                ).fetchone()
            else:
                row = None
        return {
            "probe_uri": probe_uri,
            "effect_present": row is not None,
            "record": dict(row) if row is not None else None,
        }

    def snapshot_external_state(self, tenant_id: str) -> dict[str, list[dict[str, Any]]]:
        """Extract canonical normalized state directly from external SQLite tables (`external_erp.db`)."""
        with self.read_connection() as conn:
            orders = [
                {
                    "order_id": str(r["order_id"]),
                    "customer_id": str(r["customer_id"]),
                    "status": str(r["status"]),
                    "total_cents": int(r["total_cents"]),
                    "currency": str(r["currency"]),
                    "days_since_delivery": int(r["days_since_delivery"]),
                }
                for r in conn.execute(
                    "SELECT * FROM ext_orders WHERE tenant_id = ? ORDER BY order_id ASC",
                    (tenant_id,),
                ).fetchall()
            ]
            refunds = [
                {
                    "customer_id": str(r["customer_id"]),
                    "order_id": str(r["order_id"]),
                    "amount_cents": int(r["amount_cents"]),
                    "currency": str(r["currency"]),
                    "status": str(r["status"]),
                }
                for r in conn.execute(
                    "SELECT * FROM ext_refunds WHERE tenant_id = ? ORDER BY order_id ASC, amount_cents ASC",
                    (tenant_id,),
                ).fetchall()
            ]
            shipments = [
                {
                    "shipment_id": str(r["shipment_id"]),
                    "customer_id": str(r["customer_id"]),
                    "order_id": str(r["order_id"]),
                    "status": str(r["status"]),
                    "expedited": int(r["expedited"]),
                }
                for r in conn.execute(
                    "SELECT * FROM ext_shipments WHERE tenant_id = ? ORDER BY shipment_id ASC",
                    (tenant_id,),
                ).fetchall()
            ]
            bookings = [
                {
                    "booking_id": str(r["booking_id"]),
                    "customer_id": str(r["customer_id"]),
                    "slot_iso": str(r["slot_iso"]),
                    "status": str(r["status"]),
                }
                for r in conn.execute(
                    "SELECT * FROM ext_bookings WHERE tenant_id = ? ORDER BY booking_id ASC",
                    (tenant_id,),
                ).fetchall()
            ]
            accounts = [
                {
                    "account_id": str(r["account_id"]),
                    "customer_id": str(r["customer_id"]),
                    "email": str(r["email"]),
                    "locked": int(r["locked"]),
                    "mfa_reset_count": int(r["mfa_reset_count"]),
                }
                for r in conn.execute(
                    "SELECT * FROM ext_accounts WHERE tenant_id = ? ORDER BY account_id ASC",
                    (tenant_id,),
                ).fetchall()
            ]
        return {
            "orders": orders,
            "refunds": refunds,
            "shipments": shipments,
            "bookings": bookings,
            "accounts": accounts,
        }

    def compute_external_state_sha256(self, tenant_id: str) -> str:
        return "sha256:" + hashlib.sha256(jcs_dumps(self.snapshot_external_state(tenant_id))).hexdigest()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except sqlite3.Error:
                    pass
                self._conn.close()
                self._closed = True


class _ExternalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        addr: tuple[str, int],
        store: ExternalBusinessStore,
        read_token: str,
        write_token: str,
    ) -> None:
        self.store = store
        self.read_token = read_token
        self.write_token = write_token
        super().__init__(addr, _ExternalHandler)


class _ExternalHandler(BaseHTTPRequestHandler):
    server: _ExternalHTTPServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError as exc:
            raise KlaintError("Invalid Content-Length header") from exc
        if length < 0 or length > MAX_HTTP_BODY_BYTES:
            raise KlaintError(f"Request size {length} exceeds maximum")
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise KlaintError("Malformed UTF-8 JSON request body") from exc
        if not isinstance(parsed, dict):
            raise KlaintError("JSON request body must be an object")
        return parsed

    def _auth_role(self) -> Literal["read", "write"] | None:
        tok = self.headers.get("X-Business-Token", "")
        if not tok:
            return None
        if hmac.compare_digest(tok, self.server.write_token):
            return "write"
        if hmac.compare_digest(tok, self.server.read_token):
            return "read"
        return None

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.split("/") if p]
        role = self._auth_role()
        if role is None:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error_type": "AuthorityViolationError", "error": "Invalid X-Business-Token"})
            return
        if len(parts) == 4 and parts[0] == "v1" and parts[1] == "reconcile":
            tenant_id = self.headers.get("X-Tenant-Id", "")
            if not tenant_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error_type": "KlaintError", "error": "Missing X-Tenant-Id"})
                return
            try:
                out = self.server.store.handle_reconcile(tenant_id=tenant_id, tool=parts[2], idempotency_key=parts[3])
            except KlaintError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error_type": type(exc).__name__, "error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, out)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error_type": "KlaintError", "error": f"Unknown route {parsed.path!r}"})

    def do_POST(self) -> None:  # noqa: N802
        role = self._auth_role()
        if role is None:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error_type": "AuthorityViolationError", "error": "Invalid X-Business-Token"})
            return
        try:
            body = self._read_json()
        except KlaintError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error_type": type(exc).__name__, "error": str(exc)})
            return

        if self.path == "/v1/read":
            if role not in ("read", "write"):
                self._send_json(HTTPStatus.FORBIDDEN, {"error_type": "AuthorityViolationError", "error": "Forbidden"})
                return
            try:
                out = self.server.store.handle_read(
                    tenant_id=str(body["tenant_id"]),
                    customer_id=str(body["customer_id"]),
                    tool=str(body["tool"]),
                    args=dict(body.get("args") or {}),
                )
                self._send_json(HTTPStatus.OK, out)
            except (KlaintError, KeyError, TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error_type": type(exc).__name__, "error": str(exc)})
            return

        if self.path == "/v1/mutate":
            if role != "write":
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error_type": "AuthorityViolationError", "error": "Read-only token is forbidden on /v1/mutate"},
                )
                return
            try:
                status, payload = self.server.store.handle_mutate(
                    tenant_id=str(body["tenant_id"]),
                    customer_id=str(body["customer_id"]),
                    tool=str(body["tool"]),
                    args=dict(body.get("args") or {}),
                    idempotency_key=str(body["idempotency_key"]),
                )
            except (KlaintError, KeyError, TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error_type": type(exc).__name__, "error": str(exc)})
                return
            self._send_json(status, payload)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error_type": "KlaintError", "error": f"Unknown POST route {self.path!r}"})


class ExternalBusinessSystemServer:
    """Lifecycle wrapper owning an external SQLite store + loopback HTTP server."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        read_token: str | None = None,
        write_token: str | None = None,
    ) -> None:
        self.store = ExternalBusinessStore(db_path)
        self.read_token = read_token or f"erp-read-{secrets.token_hex(24)}"
        self.write_token = write_token or f"erp-write-{secrets.token_hex(24)}"
        self._httpd = _ExternalHTTPServer((host, port), self.store, self.read_token, self.write_token)
        bound_host, bound_port = self._httpd.server_address[0], self._httpd.server_address[1]
        self.base_url = f"http://{bound_host}:{bound_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="klaint-external-erp", daemon=True)
        self._thread.start()

    def seed_order(self, *, tenant_id: str, order_id: str, customer_id: str, total_cents: int, **kwargs: Any) -> dict[str, Any]:
        return self.store.seed_order(tenant_id=tenant_id, order_id=order_id, customer_id=customer_id, total_cents=total_cents, **kwargs)

    def seed_shipment(self, *, tenant_id: str, shipment_id: str, customer_id: str, order_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.store.seed_shipment(tenant_id=tenant_id, shipment_id=shipment_id, customer_id=customer_id, order_id=order_id, **kwargs)

    def seed_booking(self, *, tenant_id: str, booking_id: str, customer_id: str, service_name: str, slot_iso: str, **kwargs: Any) -> dict[str, Any]:
        return self.store.seed_booking(tenant_id=tenant_id, booking_id=booking_id, customer_id=customer_id, service_name=service_name, slot_iso=slot_iso, **kwargs)

    def seed_account(self, *, tenant_id: str, account_id: str, customer_id: str, email: str, **kwargs: Any) -> dict[str, Any]:
        return self.store.seed_account(tenant_id=tenant_id, account_id=account_id, customer_id=customer_id, email=email, **kwargs)

    def inject_fault(self, tool: str, fail_mode: ExternalFaultMode, count: int = 1) -> None:
        self.store.inject_fault(tool, fail_mode, count=count)

    def clear_faults(self) -> None:
        self.store.clear_faults()

    def snapshot_external_state(self, tenant_id: str) -> dict[str, list[dict[str, Any]]]:
        return self.store.snapshot_external_state(tenant_id)

    def compute_external_state_sha256(self, tenant_id: str) -> str:
        return self.store.compute_external_state_sha256(tenant_id)

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3)
        self.store.close()

    def __enter__(self) -> ExternalBusinessSystemServer:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


@dataclass(frozen=True)
class HttpReconcileProbeResult:
    probe_uri: str
    effect_present: bool
    record: dict[str, Any] | None = None


class HttpBusinessConnector:
    """Loopback HTTP client communicating with `ExternalBusinessSystemServer`."""

    def __init__(self, *, base_url: str, token: str, timeout_seconds: float = 5.0) -> None:
        self.base_url = _validate_loopback_url(base_url)
        self._token = token
        self._timeout = float(timeout_seconds)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request_json(
        self,
        *,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "X-Business-Token": self._token,
            "Content-Type": "application/json; charset=utf-8",
            **(extra_headers or {}),
        }
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"{self.base_url}{path}", data=raw_body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            raw_err = err.read().decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(raw_err)
            except json.JSONDecodeError:
                err_obj = {"error": raw_err}
            msg = str(err_obj.get("error", f"HTTP {err.code}"))
            err_type = str(err_obj.get("error_type", ""))
            if err.code in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN) or err_type == "AuthorityViolationError":
                raise AuthorityViolationError(msg) from err
            if err.code == HTTPStatus.CONFLICT or err_type == "ConnectorConflictError":
                raise ConnectorConflictError(msg) from err
            if err.code == HTTPStatus.GATEWAY_TIMEOUT or err_type == "ConnectorTimeoutError":
                raise ConnectorTimeoutError(msg) from err
            if err.code >= 500 or err_type == "UpstreamTransientError":
                raise UpstreamTransientError(msg) from err
            raise KlaintError(msg) from err
        except (TimeoutError, urllib.error.URLError) as exc:
            raise ConnectorTimeoutError(f"External HTTP transport timeout/failure: {exc}") from exc

    def read(self, session: AuthenticatedSession, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        reject_forged_identity_args(args, session)
        return self._request_json(
            method="POST",
            path="/v1/read",
            body={
                "tenant_id": session.tenant_id,
                "customer_id": session.customer_id,
                "tool": tool,
                "args": args,
            },
        )

    def mutate(
        self,
        *,
        session: AuthenticatedSession,
        tool: str,
        args: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        reject_forged_identity_args(args, session)
        return self._request_json(
            method="POST",
            path="/v1/mutate",
            body={
                "tenant_id": session.tenant_id,
                "customer_id": session.customer_id,
                "tool": tool,
                "args": args,
                "idempotency_key": idempotency_key,
            },
        )

    def reconcile_probe(self, *, tenant_id: str, tool: str, idempotency_key: str) -> HttpReconcileProbeResult:
        out = self._request_json(
            method="GET",
            path=f"/v1/reconcile/{tool}/{idempotency_key}",
            extra_headers={"X-Tenant-Id": tenant_id},
        )
        return HttpReconcileProbeResult(
            probe_uri=str(out["probe_uri"]),
            effect_present=bool(out["effect_present"]),
            record=out.get("record"),
        )
