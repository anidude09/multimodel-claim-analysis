"""Shared schemas and allowed values for all pipeline stages."""
from __future__ import annotations
from typing import Literal, Optional
from pydantic import BaseModel, Field


CLAIM_OBJECTS = ["car", "laptop", "package"]

ISSUE_TYPES = [
    "dent", "scratch", "crack", "glass_shatter", "broken_part", "missing_part",
    "torn_packaging", "crushed_packaging", "water_damage", "stain",
    "none", "unknown",
]

OBJECT_PARTS = {
    "car": ["front_bumper", "rear_bumper", "door", "hood", "windshield",
            "side_mirror", "headlight", "taillight", "fender",
            "quarter_panel", "body", "unknown"],
    "laptop": ["screen", "keyboard", "trackpad", "hinge", "lid", "corner",
               "port", "base", "body", "unknown"],
    "package": ["box", "package_corner", "package_side", "seal", "label",
                "contents", "item", "unknown"],
}
ALL_OBJECT_PARTS = sorted({p for parts in OBJECT_PARTS.values() for p in parts})

CLAIM_STATUSES = ["supported", "contradicted", "not_enough_information"]

SEVERITIES = ["none", "low", "medium", "high", "unknown"]

RISK_FLAGS = [
    "none", "blurry_image", "cropped_or_obstructed", "low_light_or_glare",
    "wrong_angle", "wrong_object", "wrong_object_part", "damage_not_visible",
    "claim_mismatch", "possible_manipulation", "non_original_image",
    "text_instruction_present", "user_history_risk", "manual_review_required",
]

DETECTED_OBJECTS = ["car", "laptop", "package", "person", "scene", "other", "unclear"]


CAR_BODY_PANEL_PARTS = {"front_bumper", "rear_bumper", "door", "hood",
                         "fender", "quarter_panel", "body"}
CAR_GLASS_LIGHT_MIRROR_PARTS = {"windshield", "side_mirror", "headlight", "taillight"}
LAPTOP_SCREEN_KB_TRACKPAD_PARTS = {"screen", "keyboard", "trackpad"}
LAPTOP_BODY_HINGE_PORT_PARTS = {"hinge", "lid", "corner", "port", "base", "body"}
PACKAGE_EXTERIOR_PARTS = {"box", "package_corner", "package_side", "seal"}
PACKAGE_LABEL_PARTS = {"label"}
PACKAGE_CONTENTS_PARTS = {"contents", "item"}


class ClaimRow(BaseModel):
    user_id: str
    image_paths: list[str]
    image_ids: list[str]
    user_claim: str
    claim_object: str

    @classmethod
    def from_csv_row(cls, row: dict) -> "ClaimRow":
        paths = [p.strip() for p in row["image_paths"].split(";") if p.strip()]
        ids = [p.rsplit("/", 1)[-1].rsplit(".", 1)[0] for p in paths]
        return cls(
            user_id=row["user_id"],
            image_paths=paths,
            image_ids=ids,
            user_claim=row["user_claim"],
            claim_object=row["claim_object"],
        )


class UserHistory(BaseModel):
    user_id: str
    past_claim_count: int
    accept_claim: int
    manual_review_claim: int
    rejected_claim: int
    last_90_days_claim_count: int
    history_flags: list[str]
    history_summary: str

    @classmethod
    def from_csv_row(cls, row: dict) -> "UserHistory":
        flags_raw = row["history_flags"].strip()
        flags = [] if flags_raw.lower() == "none" else [f.strip() for f in flags_raw.split(";") if f.strip()]
        return cls(
            user_id=row["user_id"],
            past_claim_count=int(row["past_claim_count"]),
            accept_claim=int(row["accept_claim"]),
            manual_review_claim=int(row["manual_review_claim"]),
            rejected_claim=int(row["rejected_claim"]),
            last_90_days_claim_count=int(row["last_90_days_claim_count"]),
            history_flags=flags,
            history_summary=row["history_summary"],
        )


class EvidenceRequirement(BaseModel):
    requirement_id: str
    claim_object: str
    applies_to: str
    minimum_image_evidence: str

class ExtractedClaim(BaseModel):
    alleged_issue_type: str = Field(description="one of ISSUE_TYPES")
    alleged_object_part: str = Field(description="one of OBJECT_PARTS[claim_object]")
    specificity: Literal["specific", "vague"]
    injection_detected: bool
    injection_excerpt: Optional[str] = None
    notes: str = ""


class DamageObservation(BaseModel):
    damage_type: str
    location: str
    extent: Literal["minor", "moderate", "severe"]
    confidence: float


class ImageQuality(BaseModel):
    blur: Literal["sharp", "mild", "heavy"]
    lighting: Literal["good", "poor", "extreme"]
    resolution_ok: bool
    shows_relevant_area: Literal["yes", "no", "unclear"]
    heavily_cropped_or_obstructed: bool


class ImageObservation(BaseModel):
    image_id: str
    decodable: bool
    detected_object: str
    overall_condition: Literal["pristine", "minor_wear", "visible_damage",
                                "severe_damage", "unclear"]
    damages: list[DamageObservation]
    quality: ImageQuality
    auth_flags: list[str]
    ocr_text: Optional[str] = None
    ocr_injection_detected: bool = False
    description: str


class ClaimDecision(BaseModel):
    evidence_standard_met: bool
    evidence_standard_met_reason: str
    risk_flags: list[str]
    issue_type: str
    object_part: str
    claim_status: str
    claim_status_justification: str
    supporting_image_ids: list[str]
    valid_image: bool
    severity: str
    confidence: float = 0.5


class OutputRow(BaseModel):
    """Exact 14-column output row."""
    user_id: str
    image_paths: str
    user_claim: str
    claim_object: str
    evidence_standard_met: str
    evidence_standard_met_reason: str
    risk_flags: str
    issue_type: str
    object_part: str
    claim_status: str
    claim_status_justification: str
    supporting_image_ids: str
    valid_image: str
    severity: str


OUTPUT_COLUMNS = [
    "user_id", "image_paths", "user_claim", "claim_object",
    "evidence_standard_met", "evidence_standard_met_reason", "risk_flags",
    "issue_type", "object_part", "claim_status", "claim_status_justification",
    "supporting_image_ids", "valid_image", "severity",
]
