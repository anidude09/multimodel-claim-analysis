"""Submission entrypoint.

Runs each claim through extraction, image inspection, decision synthesis, and
final schema assembly, then writes the required output.csv columns.
"""
from __future__ import annotations

import argparse
import csv
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CODE_DIR.parent
DATASET_ROOT = REPO_ROOT / "dataset"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from data_loaders import (  # noqa: E402
    load_claims,
    load_evidence_requirements,
    load_user_history,
    resolve_evidence_standard,
)
from pipeline_stage1 import extract_claim  # noqa: E402
from pipeline_stage2 import inspect_images  # noqa: E402
from pipeline_stage3 import decide  # noqa: E402
from pipeline_stage4 import canonical_object_part, validate_and_assemble  # noqa: E402
from schemas import OUTPUT_COLUMNS, OutputRow, UserHistory  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run pipeline on claims.csv and write output.csv.")
    parser.add_argument("--claims-csv", type=Path, default=DATASET_ROOT / "claims.csv")
    parser.add_argument("--output", type=Path, default=REPO_ROOT / "output.csv")
    parser.add_argument("--limit", type=int, default=None, help="Run only the first N rows.")
    parser.add_argument("--workers", type=int, default=1, help="Parallel claim rows to process.")
    parser.add_argument("--image-workers", type=int, default=1, help="Parallel image inspections per claim.")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Reuse rows already present in the output file and process only missing selected rows.",
    )
    parser.add_argument(
        "--users",
        default=None,
        help="Comma-separated user_ids to run, useful for targeted checks.",
    )
    return parser.parse_args()


def default_history(user_id: str) -> UserHistory:
    return UserHistory(
        user_id=user_id,
        past_claim_count=0,
        accept_claim=0,
        manual_review_claim=0,
        rejected_claim=0,
        last_90_days_claim_count=0,
        history_flags=[],
        history_summary="No user history found.",
    )


def write_output(path: Path, rows: list[OutputRow]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row.model_dump())


def output_key_from_values(user_id: str, image_paths: str, user_claim: str) -> tuple[str, str, str]:
    return user_id, image_paths, user_claim


def output_key(row: OutputRow) -> tuple[str, str, str]:
    return output_key_from_values(row.user_id, row.image_paths, row.user_claim)


def claim_key(claim) -> tuple[str, str, str]:
    return output_key_from_values(claim.user_id, ";".join(claim.image_paths), claim.user_claim)


def load_existing_output(path: Path) -> dict[tuple[str, str, str], OutputRow]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if rows and list(rows[0].keys()) != OUTPUT_COLUMNS:
        raise ValueError(f"Existing output has unexpected columns: {list(rows[0].keys())}")
    return {output_key(row): row for row in (OutputRow(**raw) for raw in rows)}


def run_claim(claim, histories, requirements, image_workers: int) -> OutputRow:
    history = histories.get(claim.user_id, default_history(claim.user_id))
    extracted = extract_claim(claim)
    observations = inspect_images(claim.image_paths, claim.image_ids, DATASET_ROOT, max_workers=image_workers)
    canonical_part = canonical_object_part(extracted.alleged_object_part, claim.claim_object)
    evidence_requirements = resolve_evidence_standard(
        claim.claim_object,
        canonical_part,
        len(claim.image_paths),
        requirements,
    )
    decision = decide(claim, extracted, observations, evidence_requirements, history)
    return validate_and_assemble(claim, decision)


def main() -> None:
    args = parse_args()
    claims = load_claims(args.claims_csv)

    if args.users:
        wanted = {u.strip() for u in args.users.split(",") if u.strip()}
        claims = [claim for claim in claims if claim.user_id in wanted]
    if args.limit is not None:
        claims = claims[:args.limit]
    if not claims:
        print("No claim rows selected.", file=sys.stderr)
        sys.exit(2)

    histories = load_user_history()
    requirements = load_evidence_requirements()
    existing = load_existing_output(args.output) if args.resume else {}

    outputs_by_index: dict[int, OutputRow] = {}
    pending: list[tuple[int, object]] = []
    for idx, claim in enumerate(claims):
        cached = existing.get(claim_key(claim))
        if cached is not None:
            outputs_by_index[idx] = cached
        else:
            pending.append((idx, claim))

    if existing:
        print(f"Reusing {len(outputs_by_index)} existing rows from {args.output}")

    workers = max(1, args.workers)
    image_workers = max(1, args.image_workers)
    if workers == 1:
        for done, (idx, claim) in enumerate(pending, 1):
            print(f"[{done}/{len(pending)}] running user={claim.user_id} object={claim.claim_object}")
            outputs_by_index[idx] = run_claim(claim, histories, requirements, image_workers)
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(run_claim, claim, histories, requirements, image_workers): (idx, claim)
                for idx, claim in pending
            }
            for done, future in enumerate(as_completed(futures), 1):
                idx, claim = futures[future]
                outputs_by_index[idx] = future.result()
                print(f"[{done}/{len(pending)}] finished user={claim.user_id} object={claim.claim_object}")

    outputs = [outputs_by_index[idx] for idx in range(len(claims))]

    write_output(args.output, outputs)
    print(f"Wrote {len(outputs)} prediction rows: {args.output}")


if __name__ == "__main__":
    main()
