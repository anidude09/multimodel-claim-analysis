# Evaluation Report

## Final Strategy

The pipeline uses one vision pass per image and keeps all later correction text-only or deterministic:

1. Stage 1 extracts the claimed issue type, object part, and injection signals from the customer conversation.
2. Stage 2 performs a blind per-image VLM inspection and caches structured image observations on disk.
3. Stage 3 uses a text-only decision judge over the extracted claim, image observations, evidence requirements, and user history.
4. Stage 3 then applies deterministic skeptic/normalizer rules for object-part aliases, OCR/tamper-seal confusion, valid-image semantics, risk flag grounding, severity caps, and mismatch handling.
5. Stage 4 clamps all fields to the exact output schema and writes the final rows.

This keeps cost bounded: the system does not run a second VLM pass for hard cases.

## Sample Evaluation

Latest saved sample predictions:

```text
rows: 20
claim_status_accuracy: 1.000
evidence_standard_met_accuracy: 1.000
valid_image_accuracy: 1.000
issue_type_accuracy: 0.950
object_part_accuracy: 1.000
severity_accuracy: 0.900
risk_flags_precision_macro: 0.978
risk_flags_recall_macro: 0.983
risk_flags_f1_macro: 0.977
supporting_image_ids_f1_macro: 0.950
```

Run the harness to refresh metrics from live model calls:

```bash
python code/evaluation/main.py --trace-out code/evaluation/sample_traces.jsonl --cost
```

To recompute metrics from an existing prediction file without model calls:

```bash
python code/evaluation/main.py --from-predictions code/evaluation/sample_predictions.csv --no-write
```

## Strategy Comparison

### Prompt-only judge

An earlier version relied mostly on the Stage 3 prompt to classify status, issue type, object part, severity, risk flags, and supporting image IDs. It achieved acceptable claim-status accuracy but underperformed on issue taxonomy, severity, and object-part normalization because the model emitted natural phrases such as `display glass`, `hinge area`, `door panel`, and `package seal`.

### Judge plus deterministic normalizer

The final approach keeps the LLM judge but applies deterministic validation and correction where the schema and task policy are precise. This substantially improved object-part and issue-type accuracy while avoiding extra model calls.

## Operational Notes

- Stage 1: one cheap text model call per claim row, cached under `code/cache/stage1_extract/`.
- Stage 2: one VLM call per image, cached by image hash and prompt/policy version under `code/cache/stage2_inspect/`.
- Stage 3: one text model call per claim row, cached under `code/cache/stage3_decide/`.
- Stage 4: no model calls.

Images larger than the VLM payload limit are resized/recompressed before the API call. AVIF inputs are converted with Pillow. Bounded parallelism is available with `--workers` for rows and `--image-workers` for images within a row.

Usage is logged to `code/logs/usage_log.jsonl`. The evaluation harness reports per-run cost by filtering usage records from the current run start time:

```bash
python code/evaluation/main.py --trace-out code/evaluation/sample_traces.jsonl --cost
```

The final run over `dataset/claims.csv` should be executed with:

```bash
python code/main.py --workers 2 --image-workers 3 --output output.csv
```

## Known Risks

- The image reporter can still over-detect printed warning text as physical seal damage. Stage 3 has a conservative OCR/tamper-seal skeptic to reduce this.
- User-history flags are now grounded from `user_history.csv`, but risk flag scoring can still be sensitive to whether a row expects manual review for a borderline condition.
- Multi-image vehicle identity conflicts are handled conservatively as not enough information when the image set cannot reliably tie the damaged view to the same vehicle.
- Model API failures can interrupt long runs. Stage 1, Stage 2, and Stage 3 calls are cached, and `code/main.py --resume` can reuse rows already present in `output.csv`.

## Reproducibility Checklist

```bash
python -m py_compile code/*.py code/evaluation/*.py
python code/verify_stage3_stage4.py
python code/evaluation/main.py --trace-out code/evaluation/sample_traces.jsonl --cost
python code/main.py --output output.csv
python code/evaluation/validate_output.py --output output.csv
```

Before submission, confirm:

- `output.csv` exists at the repository root,
- row count matches `dataset/claims.csv`,
- columns match the required output schema exactly,
- `code/evaluation/evaluation_report.md` is included in the code zip.
