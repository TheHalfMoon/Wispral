#!/usr/bin/env python3
"""Wispral Ecosystem — Automated Identity, Attribution & License Isolation Census."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SKIPPED_BINARY_SUFFIXES = {
    ".png",
    ".ico",
    ".icns",
    ".woff",
    ".woff2",
    ".ttf",
    ".wav",
    ".mp3",
    ".ogg",
    ".bin",
    ".lock",
}


def git_tracked_files(repo: Path) -> list[Path]:
    res = subprocess.run(
        ["git", "-C", str(repo), "ls-files"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return [repo / line.strip() for line in res.stdout.splitlines() if line.strip()]


def git_head(repo: Path) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return res.stdout.strip()


def scan_patterns(
    repo: Path,
    include_prefixes: tuple[str, ...],
    forbidden_substrings: dict[str, str],
    exempt_relpaths: set[str] | None = None,
) -> list[dict[str, Any]]:
    exempt = exempt_relpaths or set()
    hits: list[dict[str, Any]] = []
    for path in git_tracked_files(repo):
        rel = path.relative_to(repo).as_posix()
        if rel in exempt:
            continue
        if include_prefixes and not rel.startswith(include_prefixes):
            continue
        if path.suffix.lower() in SKIPPED_BINARY_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for label, needle in forbidden_substrings.items():
            if needle in text:
                hits.append({"file": rel, "rule": label, "needle": needle})
    return hits


def check_license_and_notice(
    name: str,
    repo: Path,
    expected_lic: str,
    notice_terms: list[str],
) -> dict[str, Any]:
    lic_path = repo / "LICENSE"
    notice_path = repo / "NOTICE"
    lic_ok = (
        lic_path.exists()
        and expected_lic.lower()
        in lic_path.read_text(encoding="utf-8", errors="ignore").lower()
    )
    notice_txt = (
        notice_path.read_text(encoding="utf-8", errors="ignore")
        if notice_path.exists()
        else ""
    )
    missing_terms = [t for t in notice_terms if t.lower() not in notice_txt.lower()]
    return {
        "check": f"{name}:license_and_notice",
        "ok": lic_ok and notice_path.exists() and not missing_terms,
        "detail": {
            "head": git_head(repo),
            "license_present": lic_ok,
            "notice_present": notice_path.exists(),
            "missing_notice_terms": missing_terms,
        },
    }


def run_census(
    wispral_repo: Path,
    wisprside_repo: Path | None = None,
    wisprstudio_repo: Path | None = None,
    *,
    require_all_repos: bool = False,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    repositories: dict[str, str | None] = {"wispral": git_head(wispral_repo)}

    # 1. Wispral License & NOTICE
    checks.append(
        check_license_and_notice(
            "Wispral",
            wispral_repo,
            "Apache License",
            ["Halfmoon", "Wispral", "Klaint", "Omalla"],
        )
    )

    # 2. Wispral License isolation: zero AGPL-3.0 or FSL-1.1-MIT inside crates/ or services/
    wispral_license_hits = scan_patterns(
        wispral_repo,
        ("crates/", "services/"),
        {
            "agpl_contamination": "AGPL-3.0",
            "fsl_enterprise_contamination": "FSL-1.1-MIT",
        },
        exempt_relpaths={
            "services/klaint/NOTICE",
            "services/omalla/docs/DONOR_TRANSPLANT_MAP.md",
            "services/omalla/docs/SOURCE_INVENTORY.md",
            "services/omalla/scripts/check-licenses.mjs",
        },
    )
    checks.append(
        {
            "check": "wispral_license_isolation_agpl_and_fsl",
            "ok": len(wispral_license_hits) == 0,
            "detail": {"wispral_hits": wispral_license_hits},
        }
    )

    # 3. Approved Quiet Signal design tokens present in canonical token registry
    tokens_file = wispral_repo / "docs" / "design" / "tokens" / "wispral.tokens.json"
    tokens_txt = (
        tokens_file.read_text(encoding="utf-8", errors="ignore")
        if tokens_file.exists()
        else ""
    )
    expected_accents = ["#3E4BC9", "#6340D0", "#0B6E64", "#7E22CE"]
    missing_accents = [c for c in expected_accents if c.lower() not in tokens_txt.lower()]
    checks.append(
        {
            "check": "quiet_signal_design_tokens_unified",
            "ok": tokens_file.exists() and not missing_accents,
            "detail": {"missing_accents": missing_accents},
        }
    )

    # 4. WisprSide checks (when directory supplied, or fail if --require-all-repos)
    if wisprside_repo is not None and wisprside_repo.is_dir():
        repositories["wisprside"] = git_head(wisprside_repo)
        checks.append(
            check_license_and_notice(
                "WisprSide",
                wisprside_repo,
                "MIT License",
                ["CJ Pais", "WisprSide", "Wispral"],
            )
        )
        wisprside_license_hits = scan_patterns(
            wisprside_repo,
            ("src/", "src-tauri/src/"),
            {
                "agpl_contamination": "AGPL-3.0",
                "fsl_enterprise_contamination": "FSL-1.1-MIT",
            },
        )
        checks.append(
            {
                "check": "wisprside_license_isolation_agpl_and_fsl",
                "ok": len(wisprside_license_hits) == 0,
                "detail": {"wisprside_hits": wisprside_license_hits},
            }
        )
        wisprside_leak_hits = scan_patterns(
            wisprside_repo,
            ("src/", "src-tauri/src/", "src-tauri/tauri.conf.json", ".github/workflows/"),
            {
                "donor_blob_mirror": "blob.handy.computer",
                "donor_domain": "handy.computer",
                "donor_cachix": "cjpais.cachix.org",
                "removed_external_script_variant": "PasteMethod::ExternalScript",
            },
        )
        hook_deleted = not (
            wisprside_repo / "src-tauri" / "src" / "transcription_hook.rs"
        ).exists()
        checks.append(
            {
                "check": "wisprside_donor_mirrors_and_rce_surface_removed",
                "ok": len(wisprside_leak_hits) == 0 and hook_deleted,
                "detail": {
                    "hits": wisprside_leak_hits,
                    "transcription_hook_deleted": hook_deleted,
                },
            }
        )
    else:
        repositories["wisprside"] = None
        missing_ok = not require_all_repos
        checks.append(
            {
                "check": "wisprside_repo_checks",
                "ok": missing_ok,
                "skipped": missing_ok,
                "detail": {"reason": "wisprside directory not provided or missing"},
            }
        )

    # 5. WisprStudio checks (when directory supplied, or fail if --require-all-repos)
    if wisprstudio_repo is not None and wisprstudio_repo.is_dir():
        repositories["wisprstudio"] = git_head(wisprstudio_repo)
        checks.append(
            check_license_and_notice(
                "WisprStudio",
                wisprstudio_repo,
                "GNU AFFERO GENERAL PUBLIC LICENSE",
                ["VoiceStudio", "WisprStudio"],
            )
        )
        wisprstudio_leak_hits = scan_patterns(
            wisprstudio_repo,
            ("app/", "src/", "electron/", "backend/", ".github/workflows/"),
            {
                "posthog_telemetry": "posthog.com",
                "sentry_telemetry": "ingest.sentry.io",
                "donor_repo_update_url": "debpalash/VoiceStudio",
            },
        )
        checks.append(
            {
                "check": "wisprstudio_offline_and_donor_endpoints_removed",
                "ok": len(wisprstudio_leak_hits) == 0,
                "detail": {"hits": wisprstudio_leak_hits},
            }
        )
    else:
        repositories["wisprstudio"] = None
        missing_ok = not require_all_repos
        checks.append(
            {
                "check": "wisprstudio_repo_checks",
                "ok": missing_ok,
                "skipped": missing_ok,
                "detail": {"reason": "wisprstudio directory not provided or missing"},
            }
        )

    all_ok = all(bool(c["ok"]) for c in checks)
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "status": "PASS" if all_ok else "FAIL",
        "repositories": repositories,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    default_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description="Run the Wispral ecosystem identity, attribution, and license isolation census."
    )
    parser.add_argument(
        "--wispral-dir",
        type=Path,
        default=default_root,
        help="Path to the Wispral repository root (default: repo root containing this script).",
    )
    parser.add_argument(
        "--wisprside-dir",
        type=Path,
        default=None,
        help="Optional path to sibling TheHalfMoon/wisprside checkout.",
    )
    parser.add_argument(
        "--wisprstudio-dir",
        type=Path,
        default=None,
        help="Optional path to sibling TheHalfMoon/wisprstudio checkout.",
    )
    parser.add_argument(
        "--require-all-repos",
        action="store_true",
        help="Fail if either --wisprside-dir or --wisprstudio-dir is omitted or missing.",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional file path where the census JSON report will be written.",
    )
    args = parser.parse_args(argv)

    wispral_dir = args.wispral_dir.resolve()
    if not wispral_dir.is_dir():
        print(f"error: --wispral-dir does not exist: {wispral_dir}", file=sys.stderr)
        return 2

    wisprside_dir = args.wisprside_dir.resolve() if args.wisprside_dir else None
    wisprstudio_dir = args.wisprstudio_dir.resolve() if args.wisprstudio_dir else None

    report = run_census(
        wispral_dir,
        wisprside_dir,
        wisprstudio_dir,
        require_all_repos=args.require_all_repos,
    )
    rendered = json.dumps(report, indent=2) + "\n"
    if args.output_json is not None:
        out_path = args.output_json.resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
