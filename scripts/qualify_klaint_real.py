# SPDX-License-Identifier: Apache-2.0
"""Wave 9 Klaint Real Product Qualification Harness.

Executes:
1. Full 36-scenario extended `tau2` qualification against an isolated live `ExternalBusinessSystemServer`
   backed by external SQLite WAL (`external_erp.db`) + read/write token privilege separation.
2. Live Playwright Chromium end-to-end UI qualification against a running `KlaintHTTPServer` across
   `/` (Klaint Studio) and `/widget` (Customer Widget), testing authentication feedback, Arabic RTL
   toggling, keyboard navigation, 'Why' 8-stage explainability panel, Approvals queue, Audit SHA-256
   verification, interactive simulation trigger, and zero dead controls / zero console errors.

Writes zero-host-path evidence report to `docs/benchmarks/real_qual/klaint-real-qualification.json`.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
KLAINT_ROOT = REPO_ROOT / "services" / "klaint"
if str(KLAINT_ROOT) not in sys.path:
    sys.path.insert(0, str(KLAINT_ROOT))

from klaint.server.app import KlaintApplication, start_background_server  # noqa: E402
from klaint.simulation.suite import run_extended_qualification  # noqa: E402

OUT_PATH = REPO_ROOT / "docs" / "benchmarks" / "real_qual" / "klaint-real-qualification.json"

FORBIDDEN_HOST_SUBSTRINGS = (
    "C:\\",
    "D:\\",
    "C:/",
    "D:/",
    "\\Users\\",
    "/Users/",
    "/home/",
    "Wispral-Master",
    "Shehr",
)


def _find_chromium_executable() -> Path | None:
    env_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if env_root:
        browsers_root = Path(env_root)
        if browsers_root.exists():
            matches = sorted(browsers_root.glob("chromium-*/chrome-win*/chrome.exe"))
            if matches:
                return matches[-1]
            linux_matches = sorted(browsers_root.glob("chromium-*/chrome-linux*/chrome"))
            if linux_matches:
                return linux_matches[-1]
    return None


def _run_playwright_ui_qualification(work_root: Path) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    chrome_exe = _find_chromium_executable()
    srv_dir = work_root / "live_ui_server"
    api_key = "klaint-ui-qual-key-01"
    app = KlaintApplication(
        srv_dir,
        default_tenant_id="acme-qual",
        default_api_key=api_key,
    )

    # Pre-seed an order so the live Widget customer message creates both a resolved turn AND an ASK item for Approvals UI!
    connectors = app.connectors("acme-qual")
    connectors.seed_order(
        order_id="ord-ui-ask",
        customer_id="cust-ui-web",
        total_cents=12500,
        days_since_delivery=3,
    )
    connectors.seed_order(
        order_id="ord-ui-allow",
        customer_id="cust-ui-web",
        total_cents=3200,
        days_since_delivery=2,
    )

    httpd, thread, base_url = start_background_server(app, host="127.0.0.1", port=0)
    console_errors: list[str] = []
    probe_401_seen: list[str] = []
    in_negative_auth_probe = False
    page_errors: list[str] = []
    checks: dict[str, Any] = {}

    def _on_console(msg: Any) -> None:
        if msg.type != "error":
            return
        if in_negative_auth_probe and "401" in msg.text:
            probe_401_seen.append(msg.text)
            return
        console_errors.append(msg.text)

    try:
        with sync_playwright() as p:
            launch_kwargs: dict[str, Any] = {"headless": True}
            if chrome_exe is not None:
                launch_kwargs["executable_path"] = str(chrome_exe)
            browser = p.chromium.launch(**launch_kwargs)
            context = browser.new_context(viewport={"width": 1280, "height": 840})
            page = context.new_page()
            page.on("console", _on_console)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            # 1. Load Klaint Studio `/`
            page.goto(f"{base_url}/", wait_until="networkidle")
            checks["studio_loaded"] = "Klaint Studio" in page.title()

            # 2. Negative feedback check: invalid API key triggers visible error banner & HTTP 401
            in_negative_auth_probe = True
            page.fill("#auth-api-key-input", "invalid-key-probe")
            page.fill("#auth-operator-id-input", "op_ui_tester")
            with page.expect_response(lambda r: "/api/v1/auth/operator-login" in r.url and r.status == 401, timeout=5000):
                page.click("#auth-login-btn")
            page.wait_for_selector("#studio-error-banner:not([hidden])", timeout=5000)
            page.wait_for_timeout(150)
            in_negative_auth_probe = False
            banner_txt = page.text_content("#studio-error-banner") or ""
            checks["invalid_auth_error_banner"] = len(banner_txt.strip()) > 0

            # 3. Valid operator sign-in
            page.fill("#auth-api-key-input", api_key)
            page.fill("#auth-operator-id-input", "op_ui_tester")
            page.click("#auth-login-btn")
            page.wait_for_function(
                "() => document.getElementById('auth-operator-badge')?.textContent === 'operator:op_ui_tester'",
                timeout=5000,
            )
            page.wait_for_load_state("networkidle")
            checks["valid_operator_signin"] = page.get_attribute("#studio-error-banner", "hidden") is not None

            # 4. Arabic RTL toggle & return to LTR
            page.click("#lang-toggle-btn")
            rtl_dir = page.get_attribute("html", "dir")
            rtl_lang = page.get_attribute("html", "lang")
            page.click("#lang-toggle-btn")
            ltr_dir = page.get_attribute("html", "dir")
            checks["rtl_toggle_roundtrip"] = (rtl_dir == "rtl" and rtl_lang == "ar" and ltr_dir == "ltr")

            # 5. Keyboard navigation (`Tab` + `Enter`) across sidebar nav buttons
            page.focus("button.nav-btn[data-view='overview']")
            page.keyboard.press("Tab")
            page.keyboard.press("Enter")
            inbox_visible = page.evaluate("() => !document.getElementById('view-inbox').hidden")
            checks["keyboard_nav_inbox"] = bool(inbox_visible)

            # Verify no dead controls in Studio DOM (every visible interactive control is enabled)
            dead_controls_studio = page.evaluate(
                """() => {
                    const els = Array.from(document.querySelectorAll('button, a[href], input, select'));
                    return els.filter(el => el.tagName !== 'SCRIPT' && el.disabled).map(el => el.id || el.textContent.trim());
                }"""
            )
            checks["studio_disabled_or_dead_controls"] = dead_controls_studio

            # 6. Seed authenticated widget conversation via REST and drive anonymous Customer Widget `/widget` in browser
            ses_resp = page.evaluate(
                """async (key) => {
                    const r = await fetch('/api/v1/widget/session', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json', 'X-Klaint-Api-Key': key },
                        body: JSON.stringify({ tenant_id: 'acme-qual', customer_id: 'cust-ui-web', language: 'en' })
                    });
                    return await r.json();
                }""",
                api_key,
            )
            # Trigger ASK item ($125 refund) cleanly for Approvals queue verification
            page.evaluate(
                """async (tok) => {
                    await fetch('/api/v1/widget/messages', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json', 'X-Klaint-Customer-Token': tok },
                        body: JSON.stringify({ message: 'Please refund my order ord-ui-ask' })
                    });
                }""",
                ses_resp["customer_token"],
            )

            # Open public Customer Widget `/widget` in real browser tab
            widget_page = context.new_page()
            widget_page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            widget_page.on("pageerror", lambda err: page_errors.append(str(err)))
            widget_page.goto(f"{base_url}/widget", wait_until="networkidle")
            checks["widget_loaded"] = "Klaint Customer Support" in widget_page.title()

            widget_page.fill("#widget-input", "Hello, please check order status or shipping policy")
            widget_page.click("#widget-send-btn")
            widget_page.wait_for_selector(".msg-agent", timeout=5000)

            # Toggle Arabic in widget + send Arabic escalation button
            widget_page.click("#widget-lang-btn")
            widget_rtl = widget_page.get_attribute("html", "dir")
            widget_page.click("#talk-to-person-btn")
            widget_page.wait_for_function(
                "() => (document.getElementById('handoff-badge')?.textContent || '').includes('المختصين')",
                timeout=5000,
            )
            widget_page.wait_for_function(
                "() => /[\\u0600-\\u06FF]/.test((Array.from(document.querySelectorAll('.msg-agent')).pop()?.textContent) || '')",
                timeout=5000,
            )
            checks["widget_rtl_and_handoff"] = widget_rtl == "rtl"
            widget_page.close()

            # 7. Studio Inbox -> open 'Why' Explainability Panel (8 stages) + Approvals -> Approve live item!
            page.click("button.nav-btn[data-view='inbox']")
            page.wait_for_selector("button:has-text('Why?')", timeout=5000)
            page.locator("button:has-text('Why?')").first.click()
            page.wait_for_function(
                "() => (document.querySelectorAll('#why-panel-content ol li').length === 8)",
                timeout=5000,
            )
            why_stages = page.locator("#why-panel-content ol li").count()
            checks["studio_why_panel_8_stages"] = why_stages == 8

            page.click("button.nav-btn[data-view='approvals']")
            page.wait_for_selector("button:has-text('Approve')", timeout=5000)
            page.locator("button:has-text('Approve')").first.click()
            page.wait_for_function(
                "() => (document.getElementById('approvals-list')?.textContent || '').includes('approved')",
                timeout=5000,
            )
            checks["studio_approval_executed"] = True

            # 8. Studio Audit & Simulation view -> SHA-256 chain verification + interactive 11-scenario simulation
            page.click("button.nav-btn[data-view='audit']")
            page.click("#verify-audit-btn")
            page.wait_for_function(
                "() => (document.getElementById('audit-verify-status')?.textContent || '').startsWith('VALID')",
                timeout=5000,
            )
            audit_status_txt = page.text_content("#audit-verify-status") or ""
            checks["studio_audit_chain_valid"] = audit_status_txt.startswith("VALID")

            page.click("#run-sim-btn")
            page.wait_for_function(
                "() => (document.getElementById('sim-run-status')?.textContent || '').includes('11/11 passed')",
                timeout=15000,
            )
            checks["studio_ui_sim_11_of_11"] = True

            # Verify external/live API metrics show zero fabricated CSAT
            overview_json = page.evaluate(
                """async (key) => {
                    const r = await fetch('/api/v1/overview', { headers: { 'X-Klaint-Api-Key': key } });
                    return await r.json();
                }""",
                api_key,
            )
            checks["zero_fabricated_csat"] = overview_json.get("csat_score") is None

            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        app.close()

    checks["console_error_count"] = len(console_errors)
    checks["negative_probe_expected_401_count"] = len(probe_401_seen)
    checks["page_error_count"] = len(page_errors)
    checks["console_errors"] = console_errors
    checks["page_errors"] = page_errors
    checks["all_ui_checks_passed"] = (
        all(
            bool(checks[k])
            for k in (
                "studio_loaded",
                "invalid_auth_error_banner",
                "valid_operator_signin",
                "rtl_toggle_roundtrip",
                "keyboard_nav_inbox",
                "widget_loaded",
                "widget_rtl_and_handoff",
                "studio_why_panel_8_stages",
                "studio_approval_executed",
                "studio_audit_chain_valid",
                "studio_ui_sim_11_of_11",
                "zero_fabricated_csat",
            )
        )
        and len(dead_controls_studio) == 0
        and len(console_errors) == 0
        and len(page_errors) == 0
    )
    return checks


def main() -> int:
    work_root = Path(tempfile.mkdtemp(prefix="klaint_real_qual_"))
    try:
        git_rev = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=str(REPO_ROOT),
            text=True,
        ).strip()
    except (subprocess.SubprocessError, OSError):
        git_rev = "unknown"

    try:
        tau2_report = run_extended_qualification(work_root / "tau2_ext")
        ui_report = _run_playwright_ui_qualification(work_root / "ui")
    finally:
        shutil.rmtree(work_root, ignore_errors=True)

    artifact = {
        "schema_version": "klaint-real-qual-v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "git_revision": git_rev,
        "host_profile": {
            "os": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python_version": platform.python_version(),
        },
        "tau2_external_erp": tau2_report,
        "playwright_studio_widget": ui_report,
        "limitations": [
            "Simulation conversations use synthetic customer personas (`klaint-synthetic-persona@1.0.0`), not real end-user production transcripts.",
            "Production CSAT remains `RELEASE_GATE_TARGET (NOT_MEASURED)` until real deployed customer survey responses are collected.",
        ],
    }

    serialized = json.dumps(artifact, indent=2, ensure_ascii=False)
    for bad in FORBIDDEN_HOST_SUBSTRINGS:
        if bad.lower() in serialized.lower():
            raise RuntimeError(f"Host path leak detected in qualification artifact: {bad!r}")

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(serialized + "\n", encoding="utf-8", newline="\n")

    print(
        f"tau2_external_erp: {tau2_report['passed_scenarios']}/{tau2_report['total_scenarios']} passed | "
        f"ui_checks_passed={ui_report['all_ui_checks_passed']} | "
        f"p50={tau2_report['metrics']['p50_turn_latency_ms']}ms p95={tau2_report['metrics']['p95_turn_latency_ms']}ms"
    )
    if not tau2_report["all_passed"] or not ui_report["all_ui_checks_passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
