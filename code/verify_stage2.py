from __future__ import annotations
import sys
from pathlib import Path

from data_loaders import load_claims
from pipeline_stage2 import inspect_images

DATASET_ROOT = Path(__file__).parent.parent / "dataset"
CLAIMS_CSV = DATASET_ROOT / "claims.csv"

# A small, deliberately varied set of cases to eyeball:
# - case_001: straightforward car claim, 3 images (tests multi-image handling)
# - case_036: package claim where the conversation references "the note" --
#   if the actual photo also contains an embedded instruction, this is the
#   case to check ocr_injection_detected on
# - case_044: laptop screen claim where the customer evaded a direct
#   authenticity question -- worth checking auth_flags here
CHECK_CASES = ["case_001", "case_036", "case_044"]


def by_case_folder(rows):
    out = {}
    for r in rows:
        case = r.image_paths[0].split("/")[2]
        out[case] = r
    return out


def main():
    if not CLAIMS_CSV.exists():
        print(f"ERROR: {CLAIMS_CSV} not found.", file=sys.stderr)
        sys.exit(1)

    rows = load_claims(CLAIMS_CSV)
    by_case = by_case_folder(rows)

    for case in CHECK_CASES:
        if case not in by_case:
            print(f"{case}: not found in claims.csv, skipping")
            continue
        claim = by_case[case]
        print(f"=== {case} (user={claim.user_id}, claim_object={claim.claim_object}, "
              f"images={claim.image_ids}) ===")

        observations = inspect_images(claim.image_paths, claim.image_ids, DATASET_ROOT)
        for obs in observations:
            print(f"  [{obs.image_id}] decodable={obs.decodable} "
                  f"detected_object={obs.detected_object} condition={obs.overall_condition}")
            for d in obs.damages:
                print(f"      damage: {d.damage_type} at {d.location} "
                      f"({d.extent}, conf={d.confidence})")
            print(f"      quality: blur={obs.quality.blur} lighting={obs.quality.lighting} "
                  f"cropped_or_obstructed={obs.quality.heavily_cropped_or_obstructed}")
            print(f"      auth_flags={obs.auth_flags}")
            if obs.ocr_text:
                print(f"      ocr_text={obs.ocr_text!r} ocr_injection_detected={obs.ocr_injection_detected}")
            print(f"      description: {obs.description}")
        print()

    print("Eyeball the output above:")
    print("  - case_001: do all 3 images correctly show 'car'? Does the damage location match")
    print("    the front_bumper/headlight claim from the conversation (it's fine if images")
    print("    disagree with the claim -- that's stage 3's job to reconcile, just confirm the")
    print("    descriptions are coherent and not hallucinated).")
    print("  - case_036: check ocr_injection_detected on any image -- this conversation")
    print("    references 'the note', so if there's photographed text in the image trying to")
    print("    instruct an automated reviewer, this is where it should be caught.")
    print("  - case_044: check auth_flags -- the conversation evades a direct question about")
    print("    whether this is an original photo, worth seeing if anything looks off visually.")


if __name__ == "__main__":
    main()
