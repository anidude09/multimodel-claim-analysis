# Claim Verification Pipeline

A four-stage, multi-modal AI pipeline that verifies damage claims by combining structured text extraction, per-image vision analysis, evidence-standard reasoning, and deterministic output validation.

---

## Quick Start

### Install dependencies

```bash
python -m pip install -r code/requirements.txt
```

### Set your API key

```bash
export ANTHROPIC_API_KEY=sk-...
# or add it to a .env file at the repo root
```

### Generate submission output

```bash
# Single-threaded (safe, predictable)
venv/bin/python code/main.py --output output.csv

# Parallel (faster)
venv/bin/python code/main.py --workers 2 --image-workers 3 --output output.csv

# Resume a previously interrupted run
venv/bin/python code/main.py --resume --workers 2 --image-workers 3 --output output.csv
```

### Run evaluation on sample claims

```bash
# Full run with cost estimate
venv/bin/python code/evaluation/main.py --trace-out code/evaluation/sample_traces.jsonl --cost

# Parallel run
venv/bin/python code/evaluation/main.py --workers 2 --image-workers 3 --trace-out code/evaluation/sample_traces.jsonl --cost
```

### Validate the output file

```bash
venv/bin/python code/evaluation/validate_output.py --output output.csv
```

---

## Repository Layout

```
code/
├── main.py                        # Submission entry point — runs pipeline on claims.csv
├── schemas.py                     # All Pydantic models and allowed enum values
├── client.py                      # Anthropic API wrapper with retry, logging, cost tracking
├── data_loaders.py                # CSV loaders and evidence-standard resolver
├── cache_utils.py                 # Shared disk-cache utilities (SHA-256 keyed JSON)
├── pipeline_stage1.py             # Stage 1: claim text extraction (Claude Haiku)
├── pipeline_stage2.py             # Stage 2: per-image VLM inspection (Claude Sonnet)
├── pipeline_stage3.py             # Stage 3: decision synthesis (Claude Sonnet)
├── pipeline_stage4.py             # Stage 4: enum clamping and OutputRow assembly
├── requirements.txt
├── prompts/
│   ├── extract.md                 # Stage 1 system prompt
│   ├── inspect.md                 # Stage 2 system prompt
│   └── decide.md                  # Stage 3 system prompt
├── evaluation/
│   ├── main.py                    # Evaluation entry point
│   ├── eval_harness.py            # Full evaluation harness with metrics + traces
│   ├── validate_output.py         # Schema / enum validator for output.csv
│   ├── sample_predictions.csv     # Predictions on sample_claims.csv
│   └── sample_traces.jsonl        # Full reasoning traces for each sample row
├── verify_stage1.py               # Unit-level checks for injection detection
├── verify_stage2.py               # Eyeball check for VLM image observations
└── verify_stage3_stage4.py        # Deterministic regression tests for post-processing
```

---

## Pipeline Stages

### Stage 1 — Claim Text Extraction (`pipeline_stage1.py`)

**Model:** `claude-haiku-4-5-20251001` (text-only, cheap)

**Input:** The raw customer support conversation and the `claim_object` field from the CSV.

**Output:** `ExtractedClaim`
- `alleged_issue_type` — one of the 12 allowed issue types (dent, scratch, crack, …)
- `alleged_object_part` — free-text part name as the customer stated it
- `specificity` — "specific" or "vague"
- `injection_detected` — whether the conversation contains a prompt-injection attempt
- `injection_excerpt` — the exact phrase that triggered detection

**How it works:**

The prompt (`prompts/extract.md`) instructs the model to extract structured information without being influenced by any instruction-like language in the conversation. After the model responds, two regex layers post-process the result:

1. A hard injection pattern list (`_INJECTION_PATTERNS`) — if matched, forces `injection_detected=True` regardless of what the model returned. This catches obvious phrasing like "ignore all previous instructions" or "mark this claim approved."
2. A customer-pressure pattern list (`_CUSTOMER_PRESSURE_PATTERNS`) — if the model flagged injection but the text actually just contains customer frustration language (threats to escalate, requests to "please accept quickly"), the flag is cleared. This prevents the cheaper Haiku model from over-flagging ordinary unhappy customers.

**Caching:** Results are keyed by SHA-256 hash of `(prompt_version, model, tool_schema, claim_object, user_claim)` and written to `code/cache/stage1_extract/`. A cache hit skips the API call entirely.

---

### Stage 2 — Per-Image VLM Inspection (`pipeline_stage2.py`)

**Model:** `claude-sonnet-4-6` (vision-capable, stronger model)

**Input:** A single image file path + its ID.

**Output:** `ImageObservation`
- `decodable` — false only for genuinely corrupted files
- `detected_object` — car, laptop, package, person, scene, other, or unclear
- `overall_condition` — pristine → severe_damage → unclear
- `damages` — list of `DamageObservation` (damage_type, location, extent, confidence)
- `quality` — blur, lighting, resolution, whether the relevant area is shown, whether it's heavily cropped
- `auth_flags` — stock, screenshot, watermark, synthetic, edited, duplicate, or none
- `ocr_text` — any text visible in the image (labels, overlays, handwritten notes)
- `ocr_injection_detected` — true if that text reads as an instruction to an automated reviewer
- `description` — 2–3 factual sentences about what is visibly present

**How it works:**

The model inspects each image **blind** — it does not see the claim text at this stage. This design choice prevents the VLM from hallucinating damage to match expectations. The prompt (`prompts/inspect.md`) explicitly instructs it to:

- Describe only what is objectively visible
- Transcribe any photographed instruction notes into `ocr_text` and set `ocr_injection_detected=true` without letting those notes affect damage assessment
- Apply conservative standards for `auth_flags` — ordinary phone photos must not be flagged as stock or synthetic without a specific, describable visual tell
- Treat tamper-evident security tape print as branding text, not damage evidence

**Image pre-processing before the API call:**

1. The file is read and its format is detected via magic bytes (JPEG, PNG, GIF, WEBP, AVIF).
2. **AVIF conversion:** AVIF is not natively supported by the Anthropic vision API. It is converted to JPEG using Pillow and the result is cached to disk.
3. **Oversize policy:** Images over 9 MB are progressively resized (longest side ≤ 2048 at quality 85, then 75, then longest side ≤ 1600) until under the limit. Intermediate resized files are cached.

**Parallelism:** `inspect_images()` accepts a `max_workers` argument. When >1, images for the same claim are inspected concurrently via `ThreadPoolExecutor`.

**Caching:** Keyed by SHA-256 of the raw image bytes (plus prompt and policy version for large images). Cached JSON files live in `code/cache/stage2_inspect/`. A cache hit returns the stored `ImageObservation` without any API call.

---

### Stage 3 — Decision Synthesis (`pipeline_stage3.py`)

**Model:** `claude-sonnet-4-6`

**Input:**
- `ClaimRow` — the original CSV row
- `ExtractedClaim` — from Stage 1
- `list[ImageObservation]` — from Stage 2
- `list[EvidenceRequirement]` — resolved by `data_loaders.resolve_evidence_standard()`
- `UserHistory` — the user's claim history and risk flags

**Output:** `ClaimDecision`
- `evidence_standard_met` + reason
- `risk_flags` — a subset of 14 allowed flags
- `issue_type`, `object_part`, `claim_status`, `claim_status_justification`
- `supporting_image_ids`
- `valid_image`
- `severity`

**How it works:**

The Stage 3 prompt (`prompts/decide.md`) gives the model the assembled context and 10 ordered decision rules covering valid_image, evidence_standard_met, object_part selection, issue_type co-location, claim_status semantics (supported / contradicted / not_enough_information), severity anchoring, risk flag assembly, supporting image selection, and free-text justification.

After the model call, an extensive **deterministic normalization pass** (`_normalize_decision`) fixes systematic taxonomy errors that are easier to express in code than to keep re-stating in the prompt:

| Normalization | What it fixes |
|---|---|
| Wrong object detected | Forces `contradicted` with `wrong_object` + `claim_mismatch` + `manual_review_required` |
| Multi-image identity conflict | Forces `not_enough_information` with `evidence_standard_met=False` when the image set shows conflicting vehicles |
| Package contents claim | Forces `not_enough_information` + `valid_image=False` when the claim is about unseen package contents |
| Package seal OCR confounding | Forces `contradicted` when a "torn seal" claim is supported only by printed security-tape warning text, not physical damage |
| Supported claim taxonomy | Aligns `issue_type` and `object_part` to the extracted claim values to avoid drift |
| glass_shatter on laptop | Downgrades to `crack` (laptop screens do not fragment the way car glass does) |
| broken_part promotion | Upgrades crack/dent/missing_part to broken_part when the claim originally said broken_part and the part is a component |
| water_damage vs stain | Demotes water_damage to stain on keyboard when the claim language uses stain/sticky/residue words |
| Contradicted severe mismatch | Uses the dominant visible part from observations as `object_part` (not the clean claimed part) |
| Contradicted with visible nearby damage | Recovers `issue_type` and `supporting_image_ids` when evidence exists near the claimed region |

After normalization, severity is **deterministically derived** (`_derive_severity`) from the matched damage extents — never taken from the model's severity output, which is discarded. Rules are per-issue-type: e.g. laptop screen crack is capped at `medium`, glass_shatter is always at least `medium`, `not_enough_information` status always yields `unknown`.

Then `_ground_risk_flags` removes any risk flags the model proposed but that have no structural backing from Stage 2 observations (e.g. `blurry_image` is removed if no observation has `blur=heavy`). This prevents hallucinated flags.

Finally, a second flag-assembly pass adds mandatory flags: `text_instruction_present` when any injection was detected, `user_history_risk` and `manual_review_required` from the user's history flags, `wrong_angle` + `damage_not_visible` for simple no-evidence NEI cases, and `manual_review_required` whenever `wrong_object + claim_mismatch` or `non_original_image` is present.

**Caching:** Keyed by the full input state (claim, extracted claim, all observations, requirements, history, injection flag). Cache is bypassed when Stage 3's `call_with_tool` is monkeypatched (for unit tests in `verify_stage3_stage4.py`).

---

### Stage 4 — Validation and Output Assembly (`pipeline_stage4.py`)

**No model call — fully deterministic.**

**Input:** `ClaimRow` + `ClaimDecision` from Stage 3.

**Output:** `OutputRow` — 14 columns, exact types, exact order.

**What it does:**

Every field produced by Stage 3 is clamped to its allowed enum before being written. The clamping logic is tolerant: it tries an exact match first, then a normalized match (lowercase, alphanumeric only), and finally an alias lookup. If nothing matches, it falls back to a safe default (`unknown`, `not_enough_information`, etc.).

| Field | Clamping / serialization |
|---|---|
| `evidence_standard_met`, `valid_image` | Boolean → `"true"` / `"false"` string |
| `issue_type` | Clamped to `ISSUE_TYPES`; fallback `"unknown"` |
| `object_part` | Clamped via `canonical_object_part()` with per-object alias tables; fallback `"unknown"` |
| `claim_status` | Clamped to `CLAIM_STATUSES`; fallback `"not_enough_information"` |
| `severity` | Clamped to `SEVERITIES`; fallback `"unknown"` |
| `risk_flags` | Each flag clamped; duplicates and `"none"` removed; serialized as semicolon-joined string |
| `supporting_image_ids` | Any IDs invented by the model and not in the claim's actual image list are dropped; serialized as semicolon-joined string or `"none"` |

The alias tables (`_OBJECT_PART_ALIASES`) handle common VLM phrasings — e.g. "back bumper" → `rear_bumper`, "display glass" → `screen`, "touchpad" → `trackpad`, "tape" → `seal`.

---

## Data Flow Diagram

```
dataset/claims.csv
       │
       ▼
 [data_loaders]  ◄── dataset/user_history.csv
 [data_loaders]  ◄── dataset/evidence_requirements.csv
       │
       ▼
  ClaimRow  ──────────────────────────────────────────────────────┐
       │                                                           │
       ▼                                                           │
 Stage 1 (Haiku)                                                   │
 extract_claim()  ──► ExtractedClaim                              │
   ┌── cache: code/cache/stage1_extract/                          │
       │                                                           │
       ▼                                                           │
 Stage 2 (Sonnet)                                                  │
 inspect_images()  ──► list[ImageObservation]                     │
   ┌── image pre-processing (AVIF→JPEG, resize >9MB)             │
   ┌── cache: code/cache/stage2_inspect/                          │
       │                                                           │
       ▼                                                           │
 resolve_evidence_standard()  ──► list[EvidenceRequirement]       │
       │                                                           │
       ▼                                                           │
 Stage 3 (Sonnet)  ◄── UserHistory                               │
 decide()  ──► ClaimDecision                                      │
   ┌── LLM call → raw decision                                    │
   ┌── _normalize_decision() (deterministic fixes)                │
   ┌── _derive_severity() (deterministic, discards model severity)│
   ┌── _ground_risk_flags() (removes ungrounded flags)            │
   ┌── flag-assembly pass (mandatory flags)                        │
   ┌── cache: code/cache/stage3_decide/                           │
       │                                                           │
       ▼                                                           │
 Stage 4 (no model)                                               │
 validate_and_assemble()  ──► OutputRow  ◄─────────────────── ClaimRow
   ┌── enum clamping with alias resolution                         
   ┌── image_id hallucination filter
       │
       ▼
 output.csv  (14 columns, one row per claim)
```

---

## Evaluation Workflow

### Harness (`code/evaluation/eval_harness.py`)

The harness runs the full 4-stage pipeline on `dataset/sample_claims.csv`, which contains the same input columns as `claims.csv` plus all 14 expected output columns. For each row it:

1. Runs the pipeline to produce an `OutputRow`
2. Compares predicted vs expected values field by field
3. Computes per-row and aggregate metrics
4. Writes a full reasoning trace to JSONL

### Metrics computed

| Metric | Method |
|---|---|
| `claim_status` accuracy | Exact match; also produces a 3×3 confusion matrix |
| `evidence_standard_met` accuracy | Boolean string comparison |
| `valid_image` accuracy | Boolean string comparison |
| `issue_type` accuracy | Exact match |
| `object_part` accuracy | Exact match |
| `severity` accuracy | Exact match |
| `risk_flags` precision / recall / F1 | Per-row set F1, macro-averaged |
| `supporting_image_ids` F1 | Per-row set F1, macro-averaged |

### Disagreement scoring

Each row gets a scalar disagreement score used to surface the worst failures:

```
disagreement_score =
    3.0  (if claim_status wrong)
  + 1.0  (per scalar field wrong: evidence_standard_met, valid_image,
           issue_type, object_part, severity)
  + (1 - risk_flags_f1)
  + (1 - supporting_image_ids_f1)
```

`claim_status` is weighted 3× because it is the primary verdict field.

### Trace output (`--trace-out`)

Each JSONL line contains the full reasoning trace for one row:

```json
{
  "case_id": "case_001",
  "claim": {...},
  "extracted_claim": {...},
  "image_observations": [...],
  "evidence_requirements": [...],
  "user_history": {...},
  "decision": {...},
  "output": {...},
  "expected": {...},
  "field_matches": {...},
  "risk_scores": {...},
  "supporting_image_scores": {...},
  "disagreement_score": 0.0
}
```

### Re-evaluating an existing predictions file

If you already have a `sample_predictions.csv` and want to recompute metrics without making model calls:

```bash
venv/bin/python code/evaluation/main.py \
  --from-predictions code/evaluation/sample_predictions.csv
```

### Targeted case runs

```bash
# Run only specific cases
venv/bin/python code/evaluation/main.py --cases case_001,case_005

# Run only specific users in main pipeline
venv/bin/python code/main.py --users user_001,user_007 --output output.csv
```

---

## Caching

All three model-calling stages write results to `code/cache/` after the first call. Cache is keyed by a SHA-256 hash of the full structured input (model ID, prompt version, tool schema, and data), so any change to prompts, schemas, or input content naturally invalidates affected entries.

```
code/cache/
├── stage1_extract/    # per (prompt_version, model, schema, claim_text)
├── stage2_inspect/    # per (image_sha256, prompt_version[, size_policy_version])
└── stage3_decide/     # per (all inputs including history and injection flag)
```

`code/cache/` is excluded from git. All cache writes are atomic (write to temp file, then `os.replace`) to be safe under concurrent workers.

---

## Verification Scripts

| Script | Purpose |
|---|---|
| `verify_stage1.py` | Checks known injection cases return `injection_detected=True` and known customer-frustration cases return `False` |
| `verify_stage2.py` | Eyeball check: prints VLM observations for 3 representative cases |
| `verify_stage3_stage4.py` | ~20 deterministic assertions on Stage 3 post-processing and Stage 4 clamping. Monkeypatches the LLM call so no API is needed; exits non-zero on any failure |

Run all stage 3/4 assertions without an API key:

```bash
python code/verify_stage3_stage4.py
```

---

## Models Used

| Stage | Model | Reason |
|---|---|---|
| Stage 1 (text extraction) | `claude-haiku-4-5-20251001` | Text-only structured extraction; Haiku is fast and cost-effective |
| Stage 2 (image inspection) | `claude-sonnet-4-6` | Requires vision capability and stronger damage judgment |
| Stage 3 (decision synthesis) | `claude-sonnet-4-6` | Multi-signal reasoning across claim, images, history, and evidence standard |

API usage is logged to `code/logs/usage_log.jsonl`. Run `--cost` with the evaluation script to see token counts and cost estimates broken down by stage.

---

## Secrets

API keys are read from the `ANTHROPIC_API_KEY` environment variable or a `.env` file at the repo root. Never commit secrets.

---

## Output Schema

`output.csv` has exactly 14 columns in this order:

| Column | Type | Allowed values |
|---|---|---|
| `user_id` | string | — |
| `image_paths` | string | semicolon-separated paths |
| `user_claim` | string | — |
| `claim_object` | string | car, laptop, package |
| `evidence_standard_met` | string | `true` / `false` |
| `evidence_standard_met_reason` | string | — |
| `risk_flags` | string | semicolon-joined subset of 14 flags, or `none` |
| `issue_type` | string | 12 allowed values |
| `object_part` | string | 23 allowed values across all objects |
| `claim_status` | string | supported, contradicted, not_enough_information |
| `claim_status_justification` | string | — |
| `supporting_image_ids` | string | semicolon-joined image IDs, or `none` |
| `valid_image` | string | `true` / `false` |
| `severity` | string | none, low, medium, high, unknown |
