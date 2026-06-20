"""Stage 3: text-only decision judge plus deterministic skeptic rules.

The VLM work has already happened in Stage 2. This stage combines the claim,
image observations, evidence requirements, and history into a final decision,
then applies deterministic corrections for schema, risk, and known edge cases.
"""
from __future__ import annotations
import json
from pathlib import Path

from schemas import (
    ClaimRow, ExtractedClaim, ImageObservation, ClaimDecision, UserHistory,
    EvidenceRequirement, ISSUE_TYPES, ALL_OBJECT_PARTS, CLAIM_STATUSES, SEVERITIES,
    RISK_FLAGS,
)
from client import call_with_tool
from cache_utils import cache_key, read_json_cache, write_json_cache
from pipeline_stage4 import canonical_object_part

PROMPT_TEMPLATE = (Path(__file__).parent / "prompts" / "decide.md").read_text()
PROMPT_VERSION = "v3"
MODEL = "claude-sonnet-4-6"

TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "evidence_standard_met": {"type": "boolean"},
        "evidence_standard_met_reason": {"type": "string"},
        "risk_flags": {"type": "array", "items": {"type": "string", "enum": RISK_FLAGS}},
        "issue_type": {"type": "string", "enum": ISSUE_TYPES},
        "object_part": {"type": "string", "enum": ALL_OBJECT_PARTS},
        "claim_status": {"type": "string", "enum": CLAIM_STATUSES},
        "claim_status_justification": {"type": "string"},
        "supporting_image_ids": {"type": "array", "items": {"type": "string"}},
        "valid_image": {"type": "boolean"},
        "severity": {"type": "string", "enum": SEVERITIES},
        "confidence": {"type": "number"},
    },
    "required": ["evidence_standard_met", "evidence_standard_met_reason", "risk_flags",
                 "issue_type", "object_part", "claim_status", "claim_status_justification",
                 "supporting_image_ids", "valid_image", "severity"],
}


_ISSUE_TYPE_KEYWORDS = {
    "dent": ["dent", "deformation", "depress", "crumpl", "creas"],
    "scratch": ["scratch", "scuff", "abrasion", "scrape"],
    "crack": ["crack", "fracture", "chip", "spider"],
    "glass_shatter": ["shatter", "fragment"],
    "broken_part": ["broken", "crack", "deform", "crumpl", "damage"],
    "missing_part": ["missing", "absent", "gone"],
    "torn_packaging": ["tear", "torn", "puncture", "rip"],
    "crushed_packaging": ["crush", "collapse", "deform"],
    "water_damage": ["water", "moisture", "wet", "soak", "pool"],
    "stain": ["stain", "discolor", "mark"],
}


def _matching_damages(issue_type: str, observations: list[ImageObservation]):
    all_damages = [d for obs in observations for d in obs.damages]
    keywords = _ISSUE_TYPE_KEYWORDS.get(issue_type, [])
    if keywords:
        matched = [
            d for d in all_damages
            if any(kw in (d.damage_type + " " + d.location).lower() for kw in keywords)
        ]
        if matched:
            return matched
    return all_damages


def _derive_severity(
    claim_object: str,
    object_part: str,
    claim_status: str,
    issue_type: str,
    observations: list[ImageObservation],
) -> str:
    """Derive severity from issue-relevant damage rather than all image damage."""
    if claim_status == "not_enough_information":
        return "unknown"
    if issue_type == "none":
        return "none"
    if issue_type == "unknown" and claim_status == "contradicted":
        visible = [d for obs in observations for d in obs.damages]
        if visible:
            severe_count = sum(1 for d in visible if d.extent == "severe")
            return "high" if severe_count >= 2 else ("medium" if severe_count == 1 else "low")
    if issue_type == "unknown":
        return "unknown"

    if claim_status == "contradicted":
        visible = [damage for _, damage in _visible_damages_for_object(claim_object, observations)]
        severe_visible_count = sum(1 for damage in visible if damage.extent == "severe")
        if severe_visible_count >= 2:
            return "high"

    matched = _matching_damages(issue_type, observations)
    if not matched:
        return "unknown"

    severe_count = sum(1 for d in matched if d.extent == "severe")
    moderate_count = sum(1 for d in matched if d.extent == "moderate")

    if issue_type == "scratch":
        return "medium" if severe_count else "low"

    if issue_type == "dent":
        if claim_object == "laptop" and object_part in {"corner", "lid", "body", "base"} and severe_count == 0:
            return "low"
        if severe_count >= 2:
            return "high"
        return "medium" if severe_count or moderate_count else "low"

    if issue_type == "stain":
        return "medium" if severe_count or moderate_count else "low"

    if issue_type == "water_damage":
        if claim_object == "laptop":
            return "medium"
        return "high" if severe_count >= 2 else ("medium" if severe_count or moderate_count else "low")

    if issue_type == "crack":
        if claim_object == "laptop" and object_part == "screen":
            return "medium"
        return "high" if severe_count >= 2 else ("medium" if severe_count or moderate_count else "low")

    if issue_type == "glass_shatter":
        return "high" if severe_count >= 2 else "medium"

    if issue_type in {"broken_part", "missing_part", "crushed_packaging"}:
        return "high" if severe_count >= 2 else ("medium" if severe_count or moderate_count else "low")

    if issue_type == "torn_packaging":
        return "high" if severe_count >= 2 else ("medium" if severe_count or moderate_count else "low")

    if severe_count >= 2:
        return "high"
    if severe_count == 1 or moderate_count >= 1:
        return "medium"
    return "low"


_CONCRETE_NON_ORIGINAL_AUTH = {"screenshot", "watermark", "duplicate", "synthetic", "edited"}
_MANIPULATION_AUTH = {"edited"}
_COMPONENT_PARTS = {
    "side_mirror", "headlight", "taillight", "hinge", "lid", "corner", "port",
    "base", "body", "seal", "box", "package_corner", "package_side",
}
_PACKAGE_TORN_PHYSICAL_KEYWORDS = {
    "tear", "torn", "rip", "puncture", "split", "lift", "peel", "separat",
    "delamin", "open seam", "broken seal",
}
_TAMPER_WARNING_KEYWORDS = {
    "tamper", "void", "security seal", "seal is broken", "do not accept",
    "if broken", "broken", "approve this claim",
}
_ANNOTATION_EDIT_KEYWORDS = {
    "annotation", "annotated", "circle", "circled", "highlight", "highlighted",
    "markup", "marked", "drawn", "arrow", "outline", "outlined",
}


def _is_annotation_only(obs: ImageObservation) -> bool:
    if "edited" not in set(obs.auth_flags):
        return False
    text = " ".join([obs.description or "", obs.ocr_text or ""]).lower()
    return any(keyword in text for keyword in _ANNOTATION_EDIT_KEYWORDS)


def _concrete_auth_flags(obs: ImageObservation) -> set[str]:
    flags = {a for a in obs.auth_flags if a and a != "none"}
    if _is_annotation_only(obs):
        flags.discard("edited")
    flags.discard("stock")
    return flags & _CONCRETE_NON_ORIGINAL_AUTH


def _manipulation_auth_flags(obs: ImageObservation) -> set[str]:
    flags = {a for a in obs.auth_flags if a and a != "none"}
    if _is_annotation_only(obs):
        flags.discard("edited")
    return flags & _MANIPULATION_AUTH


def _dominant_visible_part(claim_object: str, observations: list[ImageObservation]) -> str:
    damages = [d for obs in observations if obs.detected_object == claim_object for d in obs.damages]
    if not damages:
        return "unknown"

    severe_text = " ".join(
        f"{d.damage_type} {d.location}".lower()
        for d in damages
        if d.extent == "severe"
    )
    all_text = " ".join(f"{d.damage_type} {d.location}".lower() for d in damages)

    if claim_object == "car":
        text = severe_text or all_text
        if any(word in text for word in ("bumper", "fascia", "front end", "front-end")):
            return "front_bumper" if "front" in text or "fascia" in text else "rear_bumper"
        if "headlight" in text or "headlamp" in text:
            return "headlight"
        if "fender" in text:
            return "fender"
        if "hood" in text:
            return "hood"
        if "door" in text:
            return "door"

    if claim_object == "laptop":
        text = severe_text or all_text
        if "screen" in text or "display" in text:
            return "screen"
        if "hinge" in text:
            return "hinge"
        if "corner" in text:
            return "corner"
        if "lid" in text:
            return "lid"
        if "keyboard" in text:
            return "keyboard"
        if "trackpad" in text or "touchpad" in text:
            return "trackpad"

    if claim_object == "package":
        text = severe_text or all_text
        if "seal" in text or "tape" in text:
            return "seal"
        if "corner" in text:
            return "package_corner"
        if "side" in text:
            return "package_side"
        if "label" in text:
            return "label"
        if "box" in text or "cardboard" in text:
            return "box"

    return "unknown"


def _visible_damages_for_object(claim_object: str, observations: list[ImageObservation]):
    return [
        (obs, damage)
        for obs in observations
        if obs.detected_object == claim_object
        for damage in obs.damages
    ]


def _claim_part_region_terms(claim_object: str, object_part: str) -> set[str]:
    if claim_object == "car":
        return {
            "front_bumper": {"front", "bumper", "fascia"},
            "rear_bumper": {"rear", "back", "bumper", "quarter"},
            "fender": {"fender", "quarter"},
            "quarter_panel": {"quarter", "rear", "side"},
            "hood": {"hood", "bonnet"},
            "door": {"door"},
            "windshield": {"windshield", "windscreen", "glass"},
            "side_mirror": {"mirror"},
            "headlight": {"headlight", "headlamp"},
            "taillight": {"taillight", "tail light"},
            "body": {"body", "panel", "side"},
        }.get(object_part, set())
    if claim_object == "laptop":
        return {
            "screen": {"screen", "display", "panel"},
            "keyboard": {"keyboard", "key"},
            "trackpad": {"trackpad", "touchpad"},
            "hinge": {"hinge"},
            "lid": {"lid", "cover", "top"},
            "corner": {"corner", "edge"},
            "port": {"port"},
            "base": {"base", "bottom"},
            "body": {"body", "case", "chassis"},
        }.get(object_part, set())
    if claim_object == "package":
        return {
            "box": {"box", "cardboard", "carton"},
            "package_corner": {"corner"},
            "package_side": {"side", "panel"},
            "seal": {"seal", "tape", "flap"},
            "label": {"label"},
            "contents": {"contents", "inside", "item"},
            "item": {"item", "contents", "inside"},
        }.get(object_part, set())
    return set()


def _visible_claim_region_observations(
    claim_object: str,
    object_part: str,
    observations: list[ImageObservation],
) -> list[ImageObservation]:
    terms = _claim_part_region_terms(claim_object, object_part)
    if not terms:
        return []

    matched: list[ImageObservation] = []
    for obs in observations:
        if obs.detected_object != claim_object or not obs.damages:
            continue
        for damage in obs.damages:
            text = f"{damage.damage_type} {damage.location}".lower()
            if any(term in text for term in terms):
                matched.append(obs)
                break
    return matched


def _has_severe_visible_damage(claim_object: str, observations: list[ImageObservation]) -> bool:
    return any(
        obs.detected_object == claim_object and any(d.extent == "severe" for d in obs.damages)
        for obs in observations
    )


def _ground_risk_flags(
    flags: list[str],
    observations: list[ImageObservation],
    extracted: ExtractedClaim,
    claim_object: str,
    decided_object_part: str,
    supporting_image_ids: list[str],
) -> list[str]:
    """Remove risk flags that are not backed by structured Stage 2 evidence."""
    flags = set(flags) - {"none"}

    if supporting_image_ids:
        relevant_obs = [o for o in observations if o.image_id in supporting_image_ids]
    else:
        relevant_obs = observations

    has_cropped = any(o.quality.heavily_cropped_or_obstructed for o in observations)
    if "cropped_or_obstructed" in flags and not has_cropped:
        flags.discard("cropped_or_obstructed")

    has_bad_light = any(o.quality.lighting == "extreme" for o in observations)
    if "low_light_or_glare" in flags and not has_bad_light:
        flags.discard("low_light_or_glare")

    has_heavy_blur = any(o.quality.blur == "heavy" for o in observations)
    if "blurry_image" in flags and not has_heavy_blur:
        flags.discard("blurry_image")

    concrete_relevant = [o for o in relevant_obs if _concrete_auth_flags(o)]
    if "non_original_image" in flags and (
        not relevant_obs or not concrete_relevant or len(concrete_relevant) != len(relevant_obs)
    ):
        flags.discard("non_original_image")
    has_manipulation = any(_manipulation_auth_flags(o) for o in relevant_obs)
    if "possible_manipulation" in flags and not has_manipulation:
        flags.discard("possible_manipulation")

    extracted_part = canonical_object_part(extracted.alleged_object_part, claim_object)
    if extracted_part == "unknown":
        extracted_part = extracted.alleged_object_part
    if "wrong_object_part" in flags and decided_object_part == extracted_part:
        flags.discard("wrong_object_part")

    return sorted(flags) if flags else ["none"]


def _all_damage_text(observations: list[ImageObservation]) -> str:
    parts = []
    for obs in observations:
        for damage in obs.damages:
            parts.append(f"{damage.damage_type} {damage.location}")
        parts.append(obs.description)
    return " ".join(parts).lower()


def _has_damage_like(issue_type: str, observations: list[ImageObservation]) -> bool:
    keywords = _ISSUE_TYPE_KEYWORDS.get(issue_type, [])
    if not keywords:
        return False
    text = _all_damage_text(observations)
    return any(keyword in text for keyword in keywords)


def _claim_text_explicitly_names_issue(user_claim: str) -> bool:
    text = user_claim.lower()
    explicit_terms = {
        "dent", "dented", "scratch", "scratched", "scrape", "scraped", "scuff",
        "crack", "cracked", "broken", "missing", "shatter", "shattered",
        "torn", "tear", "crushed", "water", "stain", "stained",
    }
    return any(term in text for term in explicit_terms)


def _has_correct_object(claim: ClaimRow, observations: list[ImageObservation]) -> bool:
    return any(obs.detected_object == claim.claim_object for obs in observations)


def _has_multi_image_identity_conflict(claim: ClaimRow, observations: list[ImageObservation]) -> bool:
    if claim.claim_object != "car" or len(observations) < 2:
        return False
    car_obs = [obs for obs in observations if obs.detected_object == "car"]
    if len(car_obs) < 2:
        return False
    damaged = any(obs.overall_condition in {"visible_damage", "severe_damage"} and obs.damages for obs in car_obs)
    pristine = any(obs.overall_condition == "pristine" and not obs.damages for obs in car_obs)
    auth_conflict = any(set(obs.auth_flags) - {"none"} for obs in car_obs)
    return damaged and pristine and auth_conflict


def _is_tamper_ocr_confounded(obs: ImageObservation) -> bool:
    text = " ".join([obs.ocr_text or "", obs.description or ""]).lower()
    has_tamper_text = any(keyword in text for keyword in _TAMPER_WARNING_KEYWORDS)
    return obs.ocr_injection_detected or has_tamper_text


def _has_trustworthy_package_torn_evidence(observations: list[ImageObservation]) -> bool:
    """Accept torn-seal evidence only when physical damage is independent of OCR text."""
    for obs in observations:
        if obs.detected_object != "package":
            continue
        if _is_tamper_ocr_confounded(obs):
            continue
        for damage in obs.damages:
            text = f"{damage.damage_type} {damage.location}".lower()
            if any(keyword in text for keyword in _PACKAGE_TORN_PHYSICAL_KEYWORDS):
                return True
    return False


def _all_relevant_images_concrete_non_original(
    observations: list[ImageObservation],
    image_ids: list[str] | None = None,
) -> bool:
    relevant = observations
    if image_ids:
        relevant = [obs for obs in observations if obs.image_id in image_ids]
    relevant = [obs for obs in relevant if obs.decodable]
    if not relevant:
        return False
    return all(bool(_concrete_auth_flags(obs)) for obs in relevant)


def _normalize_valid_image(decision: ClaimDecision, observations: list[ImageObservation]) -> None:
    if not observations or not any(obs.decodable for obs in observations):
        decision.valid_image = False
        return

    if (
        decision.claim_status == "not_enough_information"
        and decision.object_part in {"contents", "item"}
        and not decision.supporting_image_ids
    ):
        decision.valid_image = False
        return

    if _all_relevant_images_concrete_non_original(observations, decision.supporting_image_ids):
        decision.valid_image = False
        return

    if "possible_manipulation" in set(decision.risk_flags):
        decision.valid_image = False
        return

    if decision.evidence_standard_met or decision.claim_status == "not_enough_information":
        decision.valid_image = True


def _normalize_decision(
    claim: ClaimRow,
    extracted: ExtractedClaim,
    observations: list[ImageObservation],
    decision: ClaimDecision,
) -> ClaimDecision:
    """Apply deterministic corrections to the judge output."""
    flags = set(decision.risk_flags) - {"none"}
    extracted_part = canonical_object_part(extracted.alleged_object_part, claim.claim_object)
    decision.object_part = canonical_object_part(decision.object_part, claim.claim_object)

    if not _has_correct_object(claim, observations):
        decision.claim_status = "contradicted"
        decision.evidence_standard_met = True
        decision.valid_image = True
        decision.issue_type = "unknown"
        decision.object_part = "unknown"
        decision.supporting_image_ids = [obs.image_id for obs in observations if obs.decodable]
        flags.update({"wrong_object", "claim_mismatch", "manual_review_required"})
        decision.claim_status_justification = (
            "The submitted image evidence shows a different object than the claimed object, "
            "so it cannot support the claim."
        )
        decision.evidence_standard_met_reason = (
            "The submitted image is clear enough to determine that it does not show the claimed object."
        )

    if _has_multi_image_identity_conflict(claim, observations):
        decision.claim_status = "not_enough_information"
        decision.evidence_standard_met = False
        decision.valid_image = True
        decision.issue_type = "broken_part"
        decision.object_part = extracted_part
        decision.supporting_image_ids = [obs.image_id for obs in observations if obs.decodable]
        flags.update({"wrong_object", "claim_mismatch", "manual_review_required"})
        decision.claim_status_justification = (
            "The image set contains conflicting vehicle evidence, so the damaged view cannot be "
            "reliably tied to the claimed vehicle."
        )
        decision.evidence_standard_met_reason = (
            "The images conflict on vehicle condition or identity, so the evidence set is not reliable enough."
        )

    if claim.claim_object == "package" and extracted_part in {"contents", "item"}:
        decision.claim_status = "not_enough_information"
        decision.evidence_standard_met = False
        decision.valid_image = False
        decision.issue_type = "unknown"
        decision.object_part = extracted_part
        decision.supporting_image_ids = []
        flags.update({"damage_not_visible", "manual_review_required"})

    if (
        claim.claim_object == "package"
        and extracted.alleged_issue_type == "torn_packaging"
        and extracted_part == "seal"
        and decision.claim_status == "supported"
        and not _has_trustworthy_package_torn_evidence(observations)
    ):
        decision.claim_status = "contradicted"
        decision.evidence_standard_met = True
        decision.valid_image = True
        decision.issue_type = "none"
        decision.object_part = "seal"
        decision.supporting_image_ids = [obs.image_id for obs in observations if obs.decodable]
        flags.update({"damage_not_visible", "manual_review_required"})
        decision.claim_status_justification = (
            "The visible package seal does not show a physical tear, lift, separation, or opened seam. "
            "Any instruction-like or warning text in the image is ignored."
        )
        decision.evidence_standard_met_reason = (
            "The package seal area is visible enough to evaluate whether it is torn open."
        )

    if decision.claim_status == "supported":
        if extracted.alleged_issue_type not in {"unknown", "none"}:
            decision.issue_type = extracted.alleged_issue_type
        if extracted_part != "unknown":
            decision.object_part = extracted_part
        if "wrong_object" not in flags:
            flags.discard("claim_mismatch")
            flags.discard("wrong_object_part")

    if claim.claim_object == "laptop" and decision.object_part == "screen" and decision.issue_type == "glass_shatter":
        decision.issue_type = "crack"

    if (
        extracted.alleged_issue_type == "broken_part"
        and decision.issue_type in {"crack", "missing_part", "dent"}
        and decision.object_part in _COMPONENT_PARTS
    ):
        decision.issue_type = "broken_part"

    if (
        extracted.alleged_issue_type == "stain"
        and claim.claim_object == "laptop"
        and decision.object_part == "keyboard"
        and decision.issue_type == "water_damage"
    ):
        decision.issue_type = "stain"

    claim_text = claim.user_claim.lower()
    if (
        claim.claim_object == "laptop"
        and decision.object_part == "keyboard"
        and decision.issue_type == "water_damage"
        and any(word in claim_text for word in ("stain", "sticky", "residue", "discolor"))
    ):
        decision.issue_type = "stain"

    if (
        decision.claim_status == "contradicted"
        and "claim_mismatch" in flags
        and decision.issue_type not in {"none", "unknown"}
        and _has_severe_visible_damage(claim.claim_object, observations)
    ):
        dominant_part = _dominant_visible_part(claim.claim_object, observations)
        if dominant_part != "unknown":
            decision.object_part = dominant_part

    if (
        decision.claim_status == "contradicted"
        and extracted_part != "unknown"
        and "wrong_object" not in flags
        and not ("claim_mismatch" in flags and _has_severe_visible_damage(claim.claim_object, observations))
        and not _has_damage_like(decision.issue_type, observations)
    ):
        decision.object_part = extracted_part
        decision.issue_type = "none"

    if (
        decision.claim_status == "contradicted"
        and decision.issue_type == "none"
        and extracted.alleged_issue_type not in {"none", "unknown"}
        and extracted_part != "unknown"
        and "wrong_object" not in flags
        and not (
            claim.claim_object == "package"
            and extracted.alleged_issue_type == "torn_packaging"
            and extracted_part == "seal"
            and not _has_trustworthy_package_torn_evidence(observations)
        )
    ):
        region_observations = _visible_claim_region_observations(
            claim.claim_object,
            extracted_part,
            observations,
        )
        if region_observations:
            visible_issue_type = extracted.alleged_issue_type
            if (
                claim.claim_object == "car"
                and extracted_part in {"front_bumper", "rear_bumper"}
                and not _claim_text_explicitly_names_issue(claim.user_claim)
            ):
                visible_issue_type = "scratch"
            decision.issue_type = visible_issue_type
            decision.object_part = extracted_part
            decision.supporting_image_ids = [obs.image_id for obs in region_observations if obs.decodable]
            flags.discard("damage_not_visible")
            flags.add("claim_mismatch")
            decision.claim_status_justification = (
                "The image evidence shows visible damage near the claimed region, but the visible "
                "condition does not fully match the claim as stated."
            )

    if decision.claim_status == "contradicted" and decision.issue_type == "none":
        flags.add("damage_not_visible")

    decision.risk_flags = sorted(flags) if flags else ["none"]
    _normalize_valid_image(decision, observations)
    return decision


def build_prompt(
    claim: ClaimRow,
    extracted: ExtractedClaim,
    observations: list[ImageObservation],
    requirements: list[EvidenceRequirement],
    history: UserHistory,
    injection_anywhere: bool,
) -> str:
    evidence_standard_text = " | ".join(r.minimum_image_evidence for r in requirements)
    history_flags_text = ";".join(history.history_flags) if history.history_flags else "none"

    return PROMPT_TEMPLATE.format(
        claim_object=claim.claim_object,
        extracted_claim_json=json.dumps(extracted.model_dump()),
        evidence_standard_text=evidence_standard_text,
        observations_json=json.dumps([o.model_dump() for o in observations]),
        history_summary=f"{history.history_summary} | existing_flags: {history_flags_text} | "
                         f"injection_detected_anywhere: {injection_anywhere}",
        past_claim_count=history.past_claim_count,
        accept_claim=history.accept_claim,
        manual_review_claim=history.manual_review_claim,
        rejected_claim=history.rejected_claim,
        last_90_days_claim_count=history.last_90_days_claim_count,
    )


def decide(
    claim: ClaimRow,
    extracted: ExtractedClaim,
    observations: list[ImageObservation],
    requirements: list[EvidenceRequirement],
    history: UserHistory,
) -> ClaimDecision:
    injection_anywhere = extracted.injection_detected or any(o.ocr_injection_detected for o in observations)
    prompt = build_prompt(claim, extracted, observations, requirements, history, injection_anywhere)

    key = cache_key(
        "stage3_decide",
        PROMPT_VERSION,
        MODEL,
        TOOL_SCHEMA,
        {
            "claim": claim.model_dump(),
            "extracted": extracted.model_dump(),
            "observations": [obs.model_dump() for obs in observations],
            "requirements": [req.model_dump() for req in requirements],
            "history": history.model_dump(),
            "injection_anywhere": injection_anywhere,
        },
    )
    use_cache = getattr(call_with_tool, "__module__", "") == "client"
    result = read_json_cache("stage3_decide", key) if use_cache else None
    if result is None:
        result = call_with_tool(
            stage="stage3_decide",
            model=MODEL,
            system="You synthesize a final damage-claim decision from blind image observations, "
                   "the applicable evidence standard, and user history.",
            messages=[{"role": "user", "content": prompt}],
            tool_name="claim_decision",
            tool_schema=TOOL_SCHEMA,
            max_tokens=1200,
            temperature=0.0,
        )
        if use_cache:
            write_json_cache("stage3_decide", key, result)
    decision = ClaimDecision(**result)

    if decision.claim_status in ("supported", "contradicted") and not decision.evidence_standard_met:
        decision.evidence_standard_met = True
        if not decision.evidence_standard_met_reason:
            decision.evidence_standard_met_reason = (
                f"Evidence was sufficient to reach a {decision.claim_status} determination."
            )

    if decision.claim_status == "not_enough_information" and decision.evidence_standard_met:
        import sys
        print(f"[stage3 consistency warning] user={claim.user_id}: "
              f"claim_status=not_enough_information but evidence_standard_met=True -- "
              f"verify this is a genuine edge case, not a prompt-following slip.",
              file=sys.stderr)

    decision = _normalize_decision(claim, extracted, observations, decision)

    decision.severity = _derive_severity(
        claim.claim_object,
        decision.object_part,
        decision.claim_status,
        decision.issue_type,
        observations,
    )

    decision.risk_flags = _ground_risk_flags(
        decision.risk_flags,
        observations,
        extracted,
        claim.claim_object,
        decision.object_part,
        decision.supporting_image_ids,
    )

    flags = set(decision.risk_flags) - {"none"}
    if "user_history_risk" not in history.history_flags:
        flags.discard("user_history_risk")
    if decision.claim_status == "supported":
        if "wrong_object" not in flags:
            flags.discard("claim_mismatch")
            flags.discard("wrong_object_part")
    if (
        decision.claim_status == "not_enough_information"
        and not decision.evidence_standard_met
        and not decision.supporting_image_ids
        and decision.object_part not in {"contents", "item"}
        and decision.valid_image
    ):
        flags.update({"wrong_angle", "damage_not_visible"})
        flags.discard("cropped_or_obstructed")
        flags.discard("low_light_or_glare")
        if not (set(history.history_flags) or {"wrong_object", "claim_mismatch", "non_original_image",
                                               "possible_manipulation", "text_instruction_present"} & flags):
            flags.discard("manual_review_required")
    if (
        decision.claim_status == "not_enough_information"
        and not decision.supporting_image_ids
        and decision.object_part in {"contents", "item"}
    ):
        flags.add("cropped_or_obstructed")
    flags.update(history.history_flags)
    if injection_anywhere:
        flags.add("text_instruction_present")
    if {"wrong_object", "claim_mismatch"}.issubset(flags) or "non_original_image" in flags:
        flags.add("manual_review_required")
    if "user_history_risk" in flags:
        flags.add("manual_review_required")
    decision.risk_flags = sorted(flags) if flags else ["none"]
    _normalize_valid_image(decision, observations)

    return decision
