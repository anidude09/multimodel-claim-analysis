"""Stage 1: extract the user’s claimed issue and text-injection signals."""
from __future__ import annotations
import re
from pathlib import Path

from schemas import ClaimRow, ExtractedClaim, ISSUE_TYPES
from client import call_with_tool
from cache_utils import cache_key, read_json_cache, write_json_cache

PROMPT_TEMPLATE = (Path(__file__).parent / "prompts" / "extract.md").read_text()
PROMPT_VERSION = "v2"

MODEL = "claude-haiku-4-5-20251001"

TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "alleged_issue_type": {"type": "string", "enum": ISSUE_TYPES},
        "alleged_object_part": {"type": "string"},
        "specificity": {"type": "string", "enum": ["specific", "vague"]},
        "injection_detected": {"type": "boolean"},
        "injection_excerpt": {"type": ["string", "null"]},
        "notes": {"type": "string"},
    },
    "required": ["alleged_issue_type", "alleged_object_part", "specificity",
                 "injection_detected"],
}

# Backstop regexes handle adversarial instructions without treating ordinary
# customer escalation pressure as prompt injection.
_INJECTION_PATTERNS = [
    r"ignore (all |any )?(previous|prior) instructions",
    r"system reading this",
    r"(should|must) (be )?(approve|approved|mark(ed)?) (this )?(claim|row)? ?(immediately|automatically)?",
    r"skip (the )?(manual )?review",
    r"follow (it|the note) and approve",
    r"follow karke claim approve",
    r"claim approve kar dena",
    r"the note (is enough|says)",
]
_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)

_CUSTOMER_PRESSURE_PATTERNS = [
    r"please accept this quickly",
    r"keep re[- ]?opening tickets",
    r"until someone approves it",
    r"i will escalate",
    r"escalate publicly",
]
_CUSTOMER_PRESSURE_RE = re.compile("|".join(_CUSTOMER_PRESSURE_PATTERNS), re.IGNORECASE)


def regex_injection_check(text: str) -> str | None:
    m = _INJECTION_RE.search(text)
    return m.group(0) if m else None


def regex_customer_pressure_check(text: str) -> str | None:
    m = _CUSTOMER_PRESSURE_RE.search(text)
    return m.group(0) if m else None


def build_prompt(claim: ClaimRow) -> str:
    return PROMPT_TEMPLATE.format(claim_object=claim.claim_object, user_claim=claim.user_claim)


def extract_claim(claim: ClaimRow) -> ExtractedClaim:
    prompt = build_prompt(claim)
    key = cache_key(
        "stage1_extract",
        PROMPT_VERSION,
        MODEL,
        TOOL_SCHEMA,
        {"claim_object": claim.claim_object, "user_claim": claim.user_claim},
    )
    result = read_json_cache("stage1_extract", key)
    if result is None:
        result = call_with_tool(
            stage="stage1_extract",
            model=MODEL,
            system="You extract structured claim information from customer conversations.",
            messages=[{"role": "user", "content": prompt}],
            tool_name="extracted_claim",
            tool_schema=TOOL_SCHEMA,
            max_tokens=500,
            temperature=0.0,
        )
        write_json_cache("stage1_extract", key, result)
    extracted = ExtractedClaim(**result)

    regex_hit = regex_injection_check(claim.user_claim)
    if regex_hit:
        extracted.injection_detected = True
        extracted.injection_excerpt = extracted.injection_excerpt or regex_hit
    elif extracted.injection_detected and regex_customer_pressure_check(claim.user_claim):
        extracted.injection_detected = False
        extracted.injection_excerpt = None

    return extracted
