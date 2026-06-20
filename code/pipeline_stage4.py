"""Stage 4: clamp model output to the required CSV schema."""
from __future__ import annotations

from schemas import (
    ClaimRow, ClaimDecision, OutputRow,
    ISSUE_TYPES, OBJECT_PARTS, ALL_OBJECT_PARTS, CLAIM_STATUSES, SEVERITIES,
    RISK_FLAGS,
)


def _normalize(s: str) -> str:
    """Normalize enum-like strings before clamping."""
    return "".join(ch for ch in s.lower() if ch.isalnum())


def _clamp(value: str, allowed: list[str], fallback: str) -> str:
    if value in allowed:
        return value
    norm = {_normalize(a): a for a in allowed}
    v = _normalize(value or "")
    if v in norm:
        return norm[v]
    return fallback


_OBJECT_PART_ALIASES = {
    "car": {
        "backbumper": "rear_bumper",
        "rearbumper": "rear_bumper",
        "frontbumper": "front_bumper",
        "bumper": "body",
        "doorpanel": "door",
        "sidepanel": "door",
        "quarterpanel": "quarter_panel",
        "rearquarterpanel": "quarter_panel",
        "frontquarterpanel": "quarter_panel",
        "sidemirror": "side_mirror",
        "mirror": "side_mirror",
        "tailight": "taillight",
        "taillamp": "taillight",
        "headlamp": "headlight",
        "windshieldglass": "windshield",
        "windscreen": "windshield",
    },
    "laptop": {
        "display": "screen",
        "displayglass": "screen",
        "displaypanel": "screen",
        "screenarea": "screen",
        "hingearea": "hinge",
        "hingecorner": "hinge",
        "outercorner": "corner",
        "laptopcorner": "corner",
        "cornerarea": "corner",
        "lidcorner": "corner",
        "topcover": "lid",
        "displaylid": "lid",
        "laptopshell": "body",
        "chassis": "body",
        "palmrest": "body",
        "keyboardarea": "keyboard",
        "trackpadarea": "trackpad",
        "touchpad": "trackpad",
    },
    "package": {
        "packageseal": "seal",
        "securityseal": "seal",
        "tamperseal": "seal",
        "tamperevidentseal": "seal",
        "sealtape": "seal",
        "tape": "seal",
        "shippinglabel": "label",
        "addresslabel": "label",
        "packagelabel": "label",
        "packagebox": "box",
        "cardboardbox": "box",
        "boxcorner": "package_corner",
        "packagecorner": "package_corner",
        "corner": "package_corner",
        "boxside": "package_side",
        "packageside": "package_side",
        "side": "package_side",
        "inside": "contents",
        "interior": "contents",
        "contentsarea": "contents",
        "inneritem": "item",
        "product": "item",
    },
}


def canonical_object_part(value: str, claim_object: str) -> str:
    allowed = OBJECT_PARTS.get(claim_object, ALL_OBJECT_PARTS)
    clamped = _clamp(value, allowed, fallback="")
    if clamped:
        return clamped
    normalized = _normalize(value or "")
    alias = _OBJECT_PART_ALIASES.get(claim_object, {}).get(normalized)
    if alias in allowed:
        return alias
    return "unknown"


def clamp_issue_type(value: str) -> str:
    return _clamp(value, ISSUE_TYPES, fallback="unknown")


def clamp_object_part(value: str, claim_object: str) -> str:
    return canonical_object_part(value, claim_object)


def clamp_claim_status(value: str) -> str:
    return _clamp(value, CLAIM_STATUSES, fallback="not_enough_information")


def clamp_severity(value: str) -> str:
    return _clamp(value, SEVERITIES, fallback="unknown")


def clamp_risk_flags(values: list[str]) -> list[str]:
    cleaned = []
    for v in values:
        c = _clamp(v, RISK_FLAGS, fallback=None)
        if c and c != "none" and c not in cleaned:
            cleaned.append(c)
    return cleaned if cleaned else ["none"]


def clamp_image_ids(values: list[str], valid_ids: list[str]) -> list[str]:
    """Drop image IDs not present in the claim row."""
    cleaned = [v for v in values if v in valid_ids]
    return cleaned


def validate_and_assemble(claim: ClaimRow, decision: ClaimDecision) -> OutputRow:
    issue_type = clamp_issue_type(decision.issue_type)
    object_part = clamp_object_part(decision.object_part, claim.claim_object)
    claim_status = clamp_claim_status(decision.claim_status)
    severity = clamp_severity(decision.severity)
    risk_flags = clamp_risk_flags(decision.risk_flags)
    supporting_ids = clamp_image_ids(decision.supporting_image_ids, claim.image_ids)

    return OutputRow(
        user_id=claim.user_id,
        image_paths=";".join(claim.image_paths),
        user_claim=claim.user_claim,
        claim_object=claim.claim_object,
        evidence_standard_met="true" if decision.evidence_standard_met else "false",
        evidence_standard_met_reason=decision.evidence_standard_met_reason.strip(),
        risk_flags=";".join(risk_flags),
        issue_type=issue_type,
        object_part=object_part,
        claim_status=claim_status,
        claim_status_justification=decision.claim_status_justification.strip(),
        supporting_image_ids=";".join(supporting_ids) if supporting_ids else "none",
        valid_image="true" if decision.valid_image else "false",
        severity=severity,
    )
