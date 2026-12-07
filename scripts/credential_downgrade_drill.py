#!/usr/bin/env python3
"""Credential downgrade drill entrypoint.

Runs the canonical sample that asks both whole-railway general regulations and the
Beijing depot section-specific operations, then reads back the same question's signed
issuance before and after the personal-credential downgrade (including the
same-key timeout-retry exactly-once check and the mid-query downgrade barrier).

Usage:
    python3 scripts/credential_downgrade_drill.py            # human-readable report
    python3 scripts/credential_downgrade_drill.py --json     # full JSON report
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from railway_signal_rag.cli import main  # noqa: E402


if __name__ == "__main__":
    raw_args = sys.argv[1:]
    as_json = "--json" in raw_args
    rest = [arg for arg in raw_args if arg != "--json"]
    cli_args = (["--json"] if as_json else []) + ["downgrade-drill", *rest]
    raise SystemExit(main(cli_args))
