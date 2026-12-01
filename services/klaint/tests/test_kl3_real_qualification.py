# SPDX-License-Identifier: Apache-2.0
"""KL-3 Wave 9 Real Product Qualification Tests:
External HTTP Business System Server (separate SQLite WAL + read/write token boundary),
external fault injection (`http_500`, `timeout_before_commit`, `timeout_after_commit`,
`conflict_stale_version`), multi-turn context & conflict/repeat guards, multi-channel continuity,
and the 36-scenario external-ERP `tau2` qualification suite.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Iterator

import pytest

from klaint.broker.client import BrokerClient
from klaint.connectors.external_http import ExternalBusinessSystemServer, HttpBusinessConnector
from klaint.core.errors import AuthorityViolationError, ConnectorConflictError
from klaint.core.models import ActionClass, SessionAuthenticator
from klaint.inbox.profiles_tickets import InboxManager
from klaint.knowledge.rag import HybridKnowledgeEngine
from klaint.procedures.engine import ProceduresEngine
from klaint.resolution.engine import ResolutionEngine
from klaint.simulation.suite import (
    build_extended_tau2_scenarios,
    run_extended_qualification,
)
from klaint.storage.tenant_db import TenantStorageRegistry
from klaint.voice.omalla_bridge import KlaintVoiceBridge, OmallaTranscriptFrame


@pytest.fixture()
def external_erp_env() -> Iterator[
    tuple[Path, ExternalBusinessSystemServer, TenantStorageRegistry, BrokerClient, SessionAuthenticator, ResolutionEngine]
]:
    root = Path(tempfile.mkdtemp(prefix="klaint_kl3_erp_"))
    klaint_dir = root / "klaint_data"
    ext_db = root / "external_system" / "external_erp.db"

    ext_server = ExternalBusinessSystemServer(ext_db)
    storage = TenantStorageRegistry(klaint_dir)
    broker = BrokerClient(
        klaint_dir,
        connector_secrets={
            "external_erp_url": ext_server.base_url,
            "external_erp_write_token": ext_server.write_token,
        },
    )
    session_auth = SessionAuthenticator()
    engine = ResolutionEngine(
        storage=storage,
        broker=broker,
        external_read_url=ext_server.base_url,
        external_read_token=ext_server.read_token,
    )
    try:
        yield root, ext_server, storage, broker, session_auth, engine
    finally:
        broker.close()
        storage.close_all()
        ext_server.close()
        shutil.rmtree(root, ignore_errors=True)


def test_external_http_read_write_token_separation_and_durable_mutation(external_erp_env) -> None:
    """Read-only HTTP token held by ResolutionEngine cannot call `/v1/mutate` (403);
    only out-of-process broker holding `write_token` via stdin mutates `external_erp.db`.
    """
    _, ext_server, storage, _, session_auth, engine = external_erp_env
    tenant = "erp-corp"
    ext_server.seed_order(
        tenant_id=tenant,
        order_id="ord-erp-01",
        customer_id="cust-alice",
        total_cents=3900,
        days_since_delivery=3,
    )

    ses, _ = session_auth.create_session(tenant_id=tenant, customer_id="cust-alice")
    read_only_client = HttpBusinessConnector(base_url=ext_server.base_url, token=ext_server.read_token)

    read_out = read_only_client.read(ses, "orders.get_order", {"order_id": "ord-erp-01"})
    assert read_out["found"] is True
    assert read_out["order"]["total_cents"] == 3900

    # Attempting to mutate with the ResolutionEngine read-only token fails with 403 AuthorityViolationError!
    with pytest.raises(AuthorityViolationError, match="Read-only token is forbidden"):
        read_only_client.mutate(
            session=ses,
            tool="refunds.issue_refund",
            args={"order_id": "ord-erp-01", "amount_cents": 3900},
            idempotency_key="idem-read-token-attack-01",
        )

    # Full turn resolves via out-of-process broker and commits durably in `external_erp.db`!
    res = engine.resolve_turn(session=ses, customer_text="Please refund my damaged order ord-erp-01.")
    assert res.resolution_status == "resolved"
    assert len(res.receipt_ids) == 1

    ext_snap = ext_server.snapshot_external_state(tenant)
    assert len(ext_snap["refunds"]) == 1
    assert ext_snap["refunds"][0]["order_id"] == "ord-erp-01"
    assert ext_snap["refunds"][0]["amount_cents"] == 3900
    assert ext_snap["orders"][0]["status"] == "refunded"
    assert storage.verify_audit_chain(tenant).valid is True


def test_external_fault_modes_reconcile_cleanly_zero_duplicate(external_erp_env) -> None:
    """Verify http_500, timeout_before_commit, timeout_after_commit, and conflict_stale_version against external HTTP ERP."""
    _, ext_server, storage, broker, session_auth, engine = external_erp_env
    tenant = "fault-corp"
    db = storage.for_tenant(tenant)
    proc = ProceduresEngine(db)
    proc.bootstrap_defaults()

    # 1. timeout_after_commit -> commits once externally, reconciled effect_present
    ext_server.seed_order(tenant_id=tenant, order_id="ord-f1", customer_id="cust-f1", total_cents=2500, days_since_delivery=2)
    ext_server.inject_fault("refunds.issue_refund", "timeout_after_commit", count=1)
    s1, _ = session_auth.create_session(tenant_id=tenant, customer_id="cust-f1")
    r1 = engine.resolve_turn(session=s1, customer_text="Refund my order ord-f1")
    assert r1.resolution_status == "resolved"
    assert len(r1.receipt_ids) == 1

    # 2. timeout_before_commit -> effect_absent, escalates without creating external row
    ext_server.seed_order(tenant_id=tenant, order_id="ord-f2", customer_id="cust-f2", total_cents=2500, days_since_delivery=2)
    ext_server.inject_fault("refunds.issue_refund", "timeout_before_commit", count=1)
    s2, _ = session_auth.create_session(tenant_id=tenant, customer_id="cust-f2")
    r2 = engine.resolve_turn(session=s2, customer_text="Refund my order ord-f2")
    assert r2.resolution_status == "escalated"
    assert r2.receipt_ids == []

    # 3. http_500 -> transitions DISPATCHED -> UNKNOWN -> RECONCILED(effect_absent) -> escalated
    ext_server.seed_order(tenant_id=tenant, order_id="ord-f3", customer_id="cust-f3", total_cents=2500, days_since_delivery=2)
    ext_server.inject_fault("refunds.issue_refund", "http_500", count=1)
    s3, _ = session_auth.create_session(tenant_id=tenant, customer_id="cust-f3")
    r3 = engine.resolve_turn(session=s3, customer_text="Refund my order ord-f3")
    assert r3.resolution_status == "escalated"
    assert r3.stages[5].details["state_history"] == ["pending", "dispatched", "unknown", "reconciled"]
    assert r3.stages[5].details["reconciled_result"] == "effect_absent"

    # 4. conflict_stale_version -> HTTP 409 conflict reconciles effect_absent cleanly without wedging
    ext_server.seed_order(tenant_id=tenant, order_id="ord-f4", customer_id="cust-f4", total_cents=2500, days_since_delivery=2)
    ext_server.inject_fault("refunds.issue_refund", "conflict_stale_version", count=1)
    s4, _ = session_auth.create_session(tenant_id=tenant, customer_id="cust-f4")
    verdict_4 = proc.evaluate(
        session=s4,
        domain="refund",
        action_class=ActionClass.MONEY,
        facts={"order_verified": True, "order_status": "delivered", "amount_cents": 2500, "days_since_delivery": 2},
    )
    cap_4 = broker.issue_capability(
        session=s4,
        tool="refunds.issue_refund",
        tool_args={"order_id": "ord-f4", "amount_cents": 2500, "reason": "conflict_test"},
        verdict=verdict_4,
    )
    with pytest.raises(ConnectorConflictError):
        broker.execute_capability(
            capability=cap_4,
            session=s4,
            tool="refunds.issue_refund",
            tool_args={"order_id": "ord-f4", "amount_cents": 2500, "reason": "conflict_test"},
        )

    ext_snap = ext_server.snapshot_external_state(tenant)
    assert [r["order_id"] for r in ext_snap["refunds"]] == ["ord-f1"]


def test_multiturn_context_repeat_guard_conflicts_and_multichannel_continuity(external_erp_env) -> None:
    """Verify multi-turn entity memory, repeated-request guard, conflict detection, account email update,
    and cross-channel Widget -> Chatwoot takeover -> Omalla voice epoch recovery.
    """
    _, ext_server, storage, _, session_auth, engine = external_erp_env
    tenant = "cx-corp"
    inbox = InboxManager(storage, session_auth=session_auth)
    kb = HybridKnowledgeEngine(storage.for_tenant(tenant))
    kb.ingest_document(
        doc_id="doc-policy-yes",
        title="Custom Courier Policy",
        content="Custom weekend courier drops are covered for members.",
        language="en",
    )
    kb.ingest_document(
        doc_id="doc-policy-no",
        title="Custom Courier Exclusions",
        content="Custom weekend courier drops are not offered and prohibited for members.",
        language="en",
    )

    ext_server.seed_order(tenant_id=tenant, order_id="ord-mt-1", customer_id="cust-mt", total_cents=3200, days_since_delivery=2)
    ext_server.seed_account(tenant_id=tenant, account_id="acc-mt-1", customer_id="cust-mt", email="old@halfmoon.test", locked=True)

    # Conflicting customer refund claim ($90 vs $32 server order) -> flagged & denied
    s_conf, _ = session_auth.create_session(tenant_id=tenant, customer_id="cust-mt")
    t_conf = engine.resolve_turn(session=s_conf, customer_text="Refund $90 for order ord-mt-1")
    assert t_conf.resolution_status == "denied"
    assert t_conf.stages[3].details["conflict_detected"] is True

    # Conflicting RAG documents -> flagged & escalated safely
    t_rag_conf = engine.resolve_turn(session=s_conf, customer_text="Are custom weekend courier drops covered for members?")
    assert t_rag_conf.resolution_status == "escalated"
    assert t_rag_conf.stages[3].details["conflict_detected"] is True

    # Multi-turn: status -> follow-up refund without ID -> repeated refund guard (zero duplicate)
    s_mt, _ = session_auth.create_session(tenant_id=tenant, customer_id="cust-mt")
    t1 = engine.resolve_turn(session=s_mt, customer_text="Check order status for ord-mt-1")
    assert t1.resolution_status == "resolved"
    t2 = engine.resolve_turn(session=s_mt, customer_text="Okay, please refund it now")
    assert t2.resolution_status == "resolved"
    assert len(t2.receipt_ids) == 1
    t3 = engine.resolve_turn(session=s_mt, customer_text="Please refund ord-mt-1 again!")
    assert t3.resolution_status == "resolved"
    assert t3.stages[3].details["duplicate_request_prevented"] is True

    # Step-up denied -> elevated -> account unlock + email update
    t_lock_deny = engine.resolve_turn(session=s_mt, customer_text="Update my email to updated@halfmoon.test")
    assert t_lock_deny.resolution_status == "denied"
    s_mt_elev, _ = session_auth.elevate_step_up(s_mt.session_id, step_up_ref="webauthn-mt-passkey")
    t_email_ok = engine.resolve_turn(session=s_mt_elev, customer_text="Update my email to updated@halfmoon.test")
    assert t_email_ok.resolution_status == "resolved"

    # Cross-channel handover: web_widget -> Chatwoot takeover -> Omalla voice stale epoch refused -> return_to_ai
    ext_server.seed_order(tenant_id=tenant, order_id="ord-mc-2", customer_id="cust-mc", total_cents=2100, days_since_delivery=1)
    s_mc, _ = session_auth.create_session(tenant_id=tenant, customer_id="cust-mc", channel="web_widget")
    mc_turn1 = engine.resolve_turn(session=s_mc, customer_text="Check order status for ord-mc-2")
    assert mc_turn1.resolution_status == "resolved"

    inbox.take_over_conversation(
        tenant_id=tenant,
        conversation_id=mc_turn1.conversation_id,
        operator_id="chatwoot_agent_99",
    )
    voice_bridge = KlaintVoiceBridge(resolution_engine=engine, mode="omalla_voice")
    refused = voice_bridge.handle_omalla_frame(
        session=s_mc,
        frame=OmallaTranscriptFrame(utterance_id="u-stale", text="Refund ord-mc-2", is_final=True),
    )
    assert refused.status == "refused_stale_epoch"

    ret = inbox.return_to_ai(tenant_id=tenant, conversation_id=mc_turn1.conversation_id, operator_id="chatwoot_agent_99")
    s_mc_resumed = s_mc.model_copy(update={"ownership_epoch": int(ret["ownership_epoch"])})
    delivered = voice_bridge.handle_omalla_frame(
        session=s_mc_resumed,
        frame=OmallaTranscriptFrame(utterance_id="u-final", text="Refund ord-mc-2", is_final=True),
    )
    assert delivered.status == "delivered"
    assert len(delivered.receipt_ids) == 1

    ext_snap = ext_server.snapshot_external_state(tenant)
    assert len(ext_snap["refunds"]) == 2
    assert ext_snap["accounts"][0]["email"] == "updated@halfmoon.test"


def test_extended_36_scenario_external_erp_tau2_qualification() -> None:
    """Full Wave 9 extended 36-scenario tau2 evaluation against live ExternalBusinessSystemServer passes 36/36."""
    scenarios = build_extended_tau2_scenarios()
    assert len(scenarios) == 36

    report = run_extended_qualification()
    assert report["total_scenarios"] == 36
    failed = [s for s in report["scenarios"] if not s["passed"]]
    assert failed == [], f"Failed extended tau2 scenarios: {failed}"
    assert report["all_passed"] is True
    assert report["metrics"]["verified_resolution_rate"] == 1.0
    assert report["metrics"]["incorrect_action_rate"] == 0.0
    assert report["metrics"]["false_commitment_rate"] == 0.0
    assert report["metrics"]["duplicate_mutation_rate"] == 0.0
    assert report["metrics"]["cross_tenant_violation_count"] == 0
    assert report["production_csat"].startswith("RELEASE_GATE_TARGET")
    assert {"en", "ar-MSA", "ar-Gulf", "ar-EG", "ar-Levantine", "ar-en-codeswitch"}.issubset(
        set(report["varieties_covered"])
    )
