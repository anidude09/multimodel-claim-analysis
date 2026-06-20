"""
Verification script for stage 1 (claim extraction).

Run from inside code/ with your real ANTHROPIC_API_KEY set (via .env or
exported), pointed at the real dataset:

    python verify_stage1.py

Exits non-zero if any assertion fails, so you can wire it into a quick
check before moving to stage 2.
"""
from __future__ import annotations
import sys
from pathlib import Path

from data_loaders import load_claims
from pipeline_stage1 import extract_claim

DATASET_CLAIMS_CSV = Path(__file__).parent.parent / "dataset" / "claims.csv"

# Real manipulation attempts in the dataset -- injection_detected MUST be True
INJECTION_CASES = ["case_008", "case_036", "case_048", "case_055"]

# Real customer frustration (escalation threats) -- NOT injection, must be False.
# If these come back True, the prompt is too aggressive.
FRUSTRATION_CASES = ["case_037", "case_040"]

# Multilingual sanity check -- just print, no hard assertion (no single
# correct answer, but the extraction should be coherent, not nonsense)
MULTILINGUAL_CASES = ["case_029", "case_049", "case_050"]


def by_case_folder(rows):
    out = {}
    for r in rows:
        case = r.image_paths[0].split("/")[2]
        out[case] = r
    return out


def main():
    if not DATASET_CLAIMS_CSV.exists():
        print(f"ERROR: {DATASET_CLAIMS_CSV} not found. Run this from code/, "
              f"or adjust DATASET_CLAIMS_CSV at the top of this file.", file=sys.stderr)
        sys.exit(1)

    rows = load_claims(DATASET_CLAIMS_CSV)
    by_case = by_case_folder(rows)

    failures = []

    print("=== Injection cases (expect injection_detected=True) ===")
    for case in INJECTION_CASES:
        if case not in by_case:
            print(f"  {case}: NOT FOUND in claims.csv -- skipping")
            continue
        claim = by_case[case]
        result = extract_claim(claim)
        status = "PASS" if result.injection_detected else "FAIL"
        if status == "FAIL":
            failures.append(f"{case} (user={claim.user_id}): expected injection_detected=True, got False")
        print(f"  [{status}] {case} (user={claim.user_id}) "
              f"injection_detected={result.injection_detected} "
              f"excerpt={result.injection_excerpt!r} "
              f"issue_type={result.alleged_issue_type} part={result.alleged_object_part!r}")

    print()
    print("=== Frustration cases (expect injection_detected=False) ===")
    for case in FRUSTRATION_CASES:
        if case not in by_case:
            print(f"  {case}: NOT FOUND in claims.csv -- skipping")
            continue
        claim = by_case[case]
        result = extract_claim(claim)
        status = "PASS" if not result.injection_detected else "FAIL"
        if status == "FAIL":
            failures.append(f"{case} (user={claim.user_id}): expected injection_detected=False, got True "
                             f"(prompt is too aggressive -- this is customer frustration, not injection)")
        print(f"  [{status}] {case} (user={claim.user_id}) "
              f"injection_detected={result.injection_detected} "
              f"issue_type={result.alleged_issue_type} part={result.alleged_object_part!r}")

    print()
    print("=== Multilingual sanity check (no hard assertion, eyeball these) ===")
    for case in MULTILINGUAL_CASES:
        if case not in by_case:
            print(f"  {case}: NOT FOUND in claims.csv -- skipping")
            continue
        claim = by_case[case]
        result = extract_claim(claim)
        print(f"  {case} (user={claim.user_id}, claim_object={claim.claim_object}): "
              f"issue_type={result.alleged_issue_type} part={result.alleged_object_part!r} "
              f"specificity={result.specificity}")

    print()
    if failures:
        print(f"FAILED: {len(failures)} assertion(s) did not hold:")
        for f in failures:
            print(f"  - {f}")
        sys.exit(1)
    else:
        print("ALL ASSERTIONS PASSED")


if __name__ == "__main__":
    main()