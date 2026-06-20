"""CSV loading and evidence-rule selection for the claim pipeline."""
from __future__ import annotations
import csv
from pathlib import Path

from schemas import (
    ClaimRow, UserHistory, EvidenceRequirement,
    CAR_BODY_PANEL_PARTS, CAR_GLASS_LIGHT_MIRROR_PARTS,
    LAPTOP_SCREEN_KB_TRACKPAD_PARTS, LAPTOP_BODY_HINGE_PORT_PARTS,
    PACKAGE_EXTERIOR_PARTS, PACKAGE_LABEL_PARTS, PACKAGE_CONTENTS_PARTS,
)

DATA_DIR = Path(__file__).parent.parent / "dataset"


def load_claims(path: Path) -> list[ClaimRow]:
    with open(path, newline="", encoding="utf-8") as f:
        return [ClaimRow.from_csv_row(row) for row in csv.DictReader(f)]


def load_user_history(path: Path = DATA_DIR / "user_history.csv") -> dict[str, UserHistory]:
    with open(path, newline="", encoding="utf-8") as f:
        rows = [UserHistory.from_csv_row(row) for row in csv.DictReader(f)]
    return {r.user_id: r for r in rows}


def load_evidence_requirements(path: Path = DATA_DIR / "evidence_requirements.csv") -> list[EvidenceRequirement]:
    with open(path, newline="", encoding="utf-8") as f:
        return [EvidenceRequirement(**row) for row in csv.DictReader(f)]


def load_sample_claims_labeled(path: Path = DATA_DIR / "sample_claims.csv") -> list[dict]:
    """Return raw rows with both input and expected output columns."""
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


_REQ_GROUP_MAP = {
    "car": [
        (CAR_BODY_PANEL_PARTS, "REQ_CAR_BODY_PANEL"),
        (CAR_GLASS_LIGHT_MIRROR_PARTS, "REQ_CAR_GLASS_LIGHT_MIRROR"),
    ],
    "laptop": [
        (LAPTOP_SCREEN_KB_TRACKPAD_PARTS, "REQ_LAPTOP_SCREEN_KEYBOARD_TRACKPAD"),
        (LAPTOP_BODY_HINGE_PORT_PARTS, "REQ_LAPTOP_BODY_HINGE_PORT"),
    ],
    "package": [
        (PACKAGE_EXTERIOR_PARTS, "REQ_PACKAGE_EXTERIOR"),
        (PACKAGE_LABEL_PARTS, "REQ_PACKAGE_LABEL_OR_STAIN"),
        (PACKAGE_CONTENTS_PARTS, "REQ_PACKAGE_CONTENTS"),
    ],
}

_ALWAYS_ON = {"REQ_GENERAL_OBJECT_PART", "REQ_GENERAL_MULTI_IMAGE", "REQ_REVIEW_TRUST"}


def resolve_evidence_standard(
    claim_object: str,
    alleged_object_part: str,
    n_images: int,
    requirements: list[EvidenceRequirement],
) -> list[EvidenceRequirement]:
    """Select the deterministic evidence requirements for a claim object/part."""
    by_id = {r.requirement_id: r for r in requirements}
    selected_ids: set[str] = set(_ALWAYS_ON)

    for parts, req_id in _REQ_GROUP_MAP.get(claim_object, []):
        if alleged_object_part in parts:
            selected_ids.add(req_id)

    if not any(req_id in selected_ids for _, req_id in _REQ_GROUP_MAP.get(claim_object, [])):
        for r in requirements:
            if r.claim_object == claim_object:
                selected_ids.add(r.requirement_id)

    if claim_object == "car" and n_images > 1:
        selected_ids.add("REQ_CAR_IDENTITY_OR_SIDE")

    return [by_id[i] for i in selected_ids if i in by_id]
