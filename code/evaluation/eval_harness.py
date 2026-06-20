"""
Run the full pipeline on dataset/sample_claims.csv and compare row-by-row to
the provided expected outputs.

Metrics:
  - claim_status: accuracy + 3x3 confusion matrix
  - evidence_standard_met, valid_image: boolean accuracy
  - issue_type, object_part, severity: accuracy
  - risk_flags: per-row set precision/recall/F1, averaged
  - supporting_image_ids: per-row set F1, averaged
  - worst disagreements with full reasoning traces

Run:
    python code/evaluation/eval_harness.py
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CODE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = CODE_DIR.parent
DATASET_ROOT = REPO_ROOT / "dataset"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from data_loaders import (  # noqa: E402
    load_evidence_requirements,
    load_sample_claims_labeled,
    load_user_history,
    resolve_evidence_standard,
)
from pipeline_stage1 import extract_claim  # noqa: E402
from pipeline_stage2 import inspect_images  # noqa: E402
from pipeline_stage3 import decide  # noqa: E402
from pipeline_stage4 import canonical_object_part, validate_and_assemble  # noqa: E402
from schemas import (  # noqa: E402
    CLAIM_STATUSES,
    OUTPUT_COLUMNS,
    ClaimDecision,
    ClaimRow,
    OutputRow,
    UserHistory,
)
from client import estimate_cost_usd  # noqa: E402


SET_FIELDS = {"risk_flags", "supporting_image_ids"}
BOOL_FIELDS = {"evidence_standard_met", "valid_image"}
EXACT_FIELDS = {"issue_type", "object_part", "severity"}
STATUS_FIELD = "claim_status"


@dataclass
class RowResult:
    case_id: str
    claim: ClaimRow
    expected: dict[str, str]
    output: OutputRow
    trace: dict[str, Any]
    field_matches: dict[str, bool]
    risk_scores: dict[str, float]
    supporting_scores: dict[str, float]
    disagreement_score: float


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate full pipeline on sample_claims.csv.")
    parser.add_argument("--sample-csv", type=Path, default=DATASET_ROOT / "sample_claims.csv")
    parser.add_argument("--predictions-out", type=Path, default=CODE_DIR / "evaluation" / "sample_predictions.csv")
    parser.add_argument(
        "--from-predictions",
        type=Path,
        default=None,
        help="Evaluate an existing predictions CSV without running model calls.",
    )
    parser.add_argument(
        "--trace-out",
        type=Path,
        default=None,
        help="Write one JSON trace per evaluated row.",
    )
    parser.add_argument("--limit", type=int, default=None, help="Run only the first N sample rows.")
    parser.add_argument("--workers", type=int, default=1, help="Parallel sample rows to process.")
    parser.add_argument("--image-workers", type=int, default=1, help="Parallel image inspections per row.")
    parser.add_argument(
        "--cases",
        default=None,
        help="Comma-separated case folders to run, e.g. case_001,case_005.",
    )
    parser.add_argument("--worst", type=int, default=10, help="Number of disagreements to print.")
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Do not write the predictions CSV.",
    )
    parser.add_argument(
        "--cost",
        action="store_true",
        help="Print aggregate usage/cost estimate from code/logs/usage_log.jsonl.",
    )
    return parser.parse_args()


def case_id_from_row(row: dict[str, str]) -> str:
    first_path = row["image_paths"].split(";")[0]
    parts = first_path.split("/")
    return parts[2] if len(parts) >= 3 else first_path


def split_set(value: str) -> set[str]:
    raw = (value or "").strip()
    if not raw or raw.lower() == "none":
        return set()
    return {item.strip() for item in raw.split(";") if item.strip() and item.strip().lower() != "none"}


def normalize_bool(value: str) -> str:
    return str(value).strip().lower()


def set_scores(pred: set[str], gold: set[str]) -> dict[str, float]:
    if not pred and not gold:
        return {"precision": 1.0, "recall": 1.0, "f1": 1.0}
    tp = len(pred & gold)
    precision = tp / len(pred) if pred else 0.0
    recall = tp / len(gold) if gold else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if precision + recall else 0.0
    return {"precision": precision, "recall": recall, "f1": f1}


def accuracy(matches: list[bool]) -> float:
    return sum(1 for m in matches if m) / len(matches) if matches else 0.0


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


def run_one(
    raw_row: dict[str, str],
    histories: dict[str, UserHistory],
    all_requirements,
    image_workers: int = 1,
) -> RowResult:
    claim = ClaimRow.from_csv_row(raw_row)
    case_id = case_id_from_row(raw_row)
    history = histories.get(claim.user_id, default_history(claim.user_id))

    extracted = extract_claim(claim)
    observations = inspect_images(claim.image_paths, claim.image_ids, DATASET_ROOT, max_workers=image_workers)
    canonical_part = canonical_object_part(extracted.alleged_object_part, claim.claim_object)
    requirements = resolve_evidence_standard(
        claim.claim_object,
        canonical_part,
        len(claim.image_paths),
        all_requirements,
    )
    decision = decide(claim, extracted, observations, requirements, history)
    output = validate_and_assemble(claim, decision)

    expected = {col: raw_row[col] for col in OUTPUT_COLUMNS}
    actual = output.model_dump()

    field_matches: dict[str, bool] = {}
    for field in BOOL_FIELDS:
        field_matches[field] = normalize_bool(actual[field]) == normalize_bool(expected[field])
    for field in EXACT_FIELDS | {STATUS_FIELD}:
        field_matches[field] = actual[field] == expected[field]

    risk_scores = set_scores(split_set(actual["risk_flags"]), split_set(expected["risk_flags"]))
    supporting_scores = set_scores(
        split_set(actual["supporting_image_ids"]),
        split_set(expected["supporting_image_ids"]),
    )

    status_penalty = 3.0 if not field_matches[STATUS_FIELD] else 0.0
    scalar_penalty = sum(1.0 for field, matched in field_matches.items()
                         if field != STATUS_FIELD and not matched)
    disagreement_score = status_penalty + scalar_penalty
    disagreement_score += 1.0 - risk_scores["f1"]
    disagreement_score += 1.0 - supporting_scores["f1"]

    trace = {
        "case_id": case_id,
        "claim": claim.model_dump(),
        "extracted_claim": extracted.model_dump(),
        "image_observations": [obs.model_dump() for obs in observations],
        "evidence_requirements": [req.model_dump() for req in requirements],
        "user_history": history.model_dump(),
        "decision": decision.model_dump(),
        "output": actual,
        "expected": expected,
        "field_matches": field_matches,
        "risk_scores": risk_scores,
        "supporting_image_scores": supporting_scores,
        "disagreement_score": disagreement_score,
    }

    return RowResult(
        case_id=case_id,
        claim=claim,
        expected=expected,
        output=output,
        trace=trace,
        field_matches=field_matches,
        risk_scores=risk_scores,
        supporting_scores=supporting_scores,
        disagreement_score=disagreement_score,
    )


def result_from_prediction(raw_row: dict[str, str], pred_row: dict[str, str]) -> RowResult:
    claim = ClaimRow.from_csv_row(raw_row)
    case_id = case_id_from_row(raw_row)
    expected = {col: raw_row[col] for col in OUTPUT_COLUMNS}
    actual = {col: pred_row.get(col, "") for col in OUTPUT_COLUMNS}
    decision = ClaimDecision(
        evidence_standard_met=normalize_bool(actual["evidence_standard_met"]) == "true",
        evidence_standard_met_reason=actual["evidence_standard_met_reason"],
        risk_flags=sorted(split_set(actual["risk_flags"])) or ["none"],
        issue_type=actual["issue_type"],
        object_part=actual["object_part"],
        claim_status=actual["claim_status"],
        claim_status_justification=actual["claim_status_justification"],
        supporting_image_ids=sorted(split_set(actual["supporting_image_ids"])),
        valid_image=normalize_bool(actual["valid_image"]) == "true",
        severity=actual["severity"],
    )
    output = OutputRow(**actual)

    field_matches: dict[str, bool] = {}
    for field in BOOL_FIELDS:
        field_matches[field] = normalize_bool(actual[field]) == normalize_bool(expected[field])
    for field in EXACT_FIELDS | {STATUS_FIELD}:
        field_matches[field] = actual[field] == expected[field]

    risk_scores = set_scores(split_set(actual["risk_flags"]), split_set(expected["risk_flags"]))
    supporting_scores = set_scores(
        split_set(actual["supporting_image_ids"]),
        split_set(expected["supporting_image_ids"]),
    )
    status_penalty = 3.0 if not field_matches[STATUS_FIELD] else 0.0
    scalar_penalty = sum(1.0 for field, matched in field_matches.items()
                         if field != STATUS_FIELD and not matched)
    disagreement_score = status_penalty + scalar_penalty
    disagreement_score += 1.0 - risk_scores["f1"]
    disagreement_score += 1.0 - supporting_scores["f1"]

    trace = {
        "case_id": case_id,
        "claim": claim.model_dump(),
        "decision": decision.model_dump(),
        "output": actual,
        "expected": expected,
        "field_matches": field_matches,
        "risk_scores": risk_scores,
        "supporting_image_scores": supporting_scores,
        "disagreement_score": disagreement_score,
    }

    return RowResult(
        case_id=case_id,
        claim=claim,
        expected=expected,
        output=output,
        trace=trace,
        field_matches=field_matches,
        risk_scores=risk_scores,
        supporting_scores=supporting_scores,
        disagreement_score=disagreement_score,
    )


def filter_rows(rows: list[dict[str, str]], cases: str | None, limit: int | None) -> list[dict[str, str]]:
    selected = rows
    if cases:
        wanted = {case.strip() for case in cases.split(",") if case.strip()}
        selected = [row for row in selected if case_id_from_row(row) in wanted]
    if limit is not None:
        selected = selected[:limit]
    return selected


def write_predictions(path: Path, results: list[RowResult]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_COLUMNS)
        writer.writeheader()
        for result in results:
            writer.writerow(result.output.model_dump())


def write_traces(path: Path, results: list[RowResult]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for result in results:
            f.write(json.dumps(result.trace, ensure_ascii=False) + "\n")


def load_predictions(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    missing = [col for col in OUTPUT_COLUMNS if rows and col not in rows[0]]
    if missing:
        raise ValueError(f"Predictions file is missing required columns: {missing}")
    return rows


def row_key(row: dict[str, str]) -> tuple[str, str, str]:
    return row["user_id"], row["image_paths"], row["user_claim"]


def print_confusion(results: list[RowResult]) -> None:
    matrix = {gold: {pred: 0 for pred in CLAIM_STATUSES} for gold in CLAIM_STATUSES}
    for result in results:
        gold = result.expected[STATUS_FIELD]
        pred = result.output.claim_status
        matrix.setdefault(gold, {p: 0 for p in CLAIM_STATUSES})
        matrix[gold].setdefault(pred, 0)
        matrix[gold][pred] += 1

    print()
    print("claim_status confusion matrix (rows=expected, cols=predicted)")
    print("expected\\predicted," + ",".join(CLAIM_STATUSES))
    for gold in CLAIM_STATUSES:
        print(gold + "," + ",".join(str(matrix[gold].get(pred, 0)) for pred in CLAIM_STATUSES))


def print_metrics(results: list[RowResult]) -> None:
    print()
    print("=== Metrics ===")
    print(f"rows: {len(results)}")
    print(f"claim_status_accuracy: {accuracy([r.field_matches[STATUS_FIELD] for r in results]):.3f}")

    for field in sorted(BOOL_FIELDS):
        print(f"{field}_accuracy: {accuracy([r.field_matches[field] for r in results]):.3f}")
    for field in sorted(EXACT_FIELDS):
        print(f"{field}_accuracy: {accuracy([r.field_matches[field] for r in results]):.3f}")

    avg_risk_precision = sum(r.risk_scores["precision"] for r in results) / len(results)
    avg_risk_recall = sum(r.risk_scores["recall"] for r in results) / len(results)
    avg_risk_f1 = sum(r.risk_scores["f1"] for r in results) / len(results)
    avg_supporting_f1 = sum(r.supporting_scores["f1"] for r in results) / len(results)
    print(f"risk_flags_precision_macro: {avg_risk_precision:.3f}")
    print(f"risk_flags_recall_macro: {avg_risk_recall:.3f}")
    print(f"risk_flags_f1_macro: {avg_risk_f1:.3f}")
    print(f"supporting_image_ids_f1_macro: {avg_supporting_f1:.3f}")

    print_confusion(results)


def disagreement_fields(result: RowResult) -> list[str]:
    fields = [field for field, matched in result.field_matches.items() if not matched]
    if result.risk_scores["f1"] < 1.0:
        fields.append("risk_flags")
    if result.supporting_scores["f1"] < 1.0:
        fields.append("supporting_image_ids")
    return sorted(fields)


def print_worst(results: list[RowResult], n: int) -> None:
    worst = sorted(results, key=lambda r: r.disagreement_score, reverse=True)[:n]
    print()
    print(f"=== Worst {min(n, len(worst))} Disagreements ===")
    for i, result in enumerate(worst, 1):
        fields = disagreement_fields(result)
        if not fields:
            continue
        print()
        print(f"--- #{i}: {result.case_id} user={result.claim.user_id} score={result.disagreement_score:.3f}")
        print(f"fields: {', '.join(fields)}")
        print(json.dumps(result.trace, indent=2, ensure_ascii=False))


def main() -> None:
    run_started_ts = time.time()
    args = parse_args()
    rows = load_sample_claims_labeled(args.sample_csv)
    rows = filter_rows(rows, args.cases, args.limit)
    if not rows:
        print("No sample rows selected.", file=sys.stderr)
        sys.exit(2)

    results: list[RowResult] = []
    if args.from_predictions:
        pred_rows = load_predictions(args.from_predictions)
        by_key = {row_key(row): row for row in pred_rows}
        for row in rows:
            key = row_key(row)
            if key not in by_key:
                raise ValueError(f"No prediction row found for case={case_id_from_row(row)} user={row['user_id']}")
            results.append(result_from_prediction(row, by_key[key]))
        print(f"Loaded predictions: {args.from_predictions}")
    else:
        histories = load_user_history()
        requirements = load_evidence_requirements()
        image_workers = max(1, args.image_workers)
        workers = max(1, args.workers)
        if workers == 1:
            for idx, row in enumerate(rows, 1):
                case_id = case_id_from_row(row)
                print(f"[{idx}/{len(rows)}] running {case_id} user={row['user_id']} object={row['claim_object']}")
                results.append(run_one(row, histories, requirements, image_workers=image_workers))
        else:
            results_by_index: dict[int, RowResult] = {}
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {
                    executor.submit(run_one, row, histories, requirements, image_workers): (idx, row)
                    for idx, row in enumerate(rows)
                }
                for done, future in enumerate(as_completed(futures), 1):
                    idx, row = futures[future]
                    results_by_index[idx] = future.result()
                    case_id = case_id_from_row(row)
                    print(f"[{done}/{len(rows)}] finished {case_id} user={row['user_id']} object={row['claim_object']}")
            results = [results_by_index[idx] for idx in range(len(rows))]

    if not args.no_write and not args.from_predictions:
        write_predictions(args.predictions_out, results)
        print()
        print(f"Wrote predictions: {args.predictions_out}")

    if args.trace_out:
        write_traces(args.trace_out, results)
        print(f"Wrote traces: {args.trace_out}")

    print_metrics(results)
    print_worst(results, args.worst)

    if args.cost:
        print()
        print("=== Usage / Cost Estimate ===")
        print(json.dumps(estimate_cost_usd(since_ts=run_started_ts), indent=2))


if __name__ == "__main__":
    main()
