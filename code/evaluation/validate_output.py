"""Validate output.csv row count, columns, enums, and image IDs."""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = CODE_DIR.parent
DATASET_ROOT = REPO_ROOT / "dataset"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from schemas import (  # noqa: E402
    ALL_OBJECT_PARTS,
    CLAIM_STATUSES,
    ISSUE_TYPES,
    OUTPUT_COLUMNS,
    RISK_FLAGS,
    SEVERITIES,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate submission output.csv shape and enum values.")
    parser.add_argument("--claims-csv", type=Path, default=DATASET_ROOT / "claims.csv")
    parser.add_argument("--output", type=Path, default=REPO_ROOT / "output.csv")
    return parser.parse_args()


def split_set(value: str) -> list[str]:
    raw = (value or "").strip()
    if not raw or raw.lower() == "none":
        return []
    return [item.strip() for item in raw.split(";") if item.strip() and item.strip().lower() != "none"]


def load_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def fail(errors: list[str]) -> None:
    print(f"FAILED validation with {len(errors)} error(s):", file=sys.stderr)
    for error in errors[:50]:
        print(f"  - {error}", file=sys.stderr)
    if len(errors) > 50:
        print(f"  ... {len(errors) - 50} more", file=sys.stderr)
    sys.exit(1)


def main() -> None:
    args = parse_args()
    claims = load_csv(args.claims_csv)
    output = load_csv(args.output)
    errors: list[str] = []

    if output and list(output[0].keys()) != OUTPUT_COLUMNS:
        errors.append(f"output columns mismatch: {list(output[0].keys())}")
    if len(output) != len(claims):
        errors.append(f"row count mismatch: expected {len(claims)}, got {len(output)}")

    valid_risk_flags = set(RISK_FLAGS) - {"none"}
    for idx, row in enumerate(output, 1):
        for col in OUTPUT_COLUMNS:
            if col not in row:
                errors.append(f"row {idx}: missing column {col}")
            elif row[col] is None or str(row[col]).strip() == "":
                errors.append(f"row {idx}: empty required value {col}")

        if row.get("evidence_standard_met") not in {"true", "false"}:
            errors.append(f"row {idx}: invalid evidence_standard_met={row.get('evidence_standard_met')!r}")
        if row.get("valid_image") not in {"true", "false"}:
            errors.append(f"row {idx}: invalid valid_image={row.get('valid_image')!r}")
        if row.get("issue_type") not in ISSUE_TYPES:
            errors.append(f"row {idx}: invalid issue_type={row.get('issue_type')!r}")
        if row.get("object_part") not in ALL_OBJECT_PARTS:
            errors.append(f"row {idx}: invalid object_part={row.get('object_part')!r}")
        if row.get("claim_status") not in CLAIM_STATUSES:
            errors.append(f"row {idx}: invalid claim_status={row.get('claim_status')!r}")
        if row.get("severity") not in SEVERITIES:
            errors.append(f"row {idx}: invalid severity={row.get('severity')!r}")

        risk_flags = split_set(row.get("risk_flags", ""))
        bad_flags = sorted(set(risk_flags) - valid_risk_flags)
        if bad_flags:
            errors.append(f"row {idx}: invalid risk_flags={bad_flags}")

        if idx <= len(claims):
            allowed_ids = {
                path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                for path in claims[idx - 1]["image_paths"].split(";")
                if path.strip()
            }
            bad_ids = sorted(set(split_set(row.get("supporting_image_ids", ""))) - allowed_ids)
            if bad_ids:
                errors.append(f"row {idx}: supporting_image_ids not in claim images={bad_ids}")

    if errors:
        fail(errors)
    print(f"output valid: {len(output)} rows, columns and enums OK")


if __name__ == "__main__":
    main()
