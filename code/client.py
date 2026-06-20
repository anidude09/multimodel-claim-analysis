"""Anthropic client wrapper with structured tool output and usage logging."""
from __future__ import annotations
import json
import os
import time
from pathlib import Path
from typing import Any
from dotenv import load_dotenv

import anthropic

LOG_PATH = Path(__file__).parent / "logs" / "usage_log.jsonl"
load_dotenv(Path(__file__).parent.parent / ".env")
LOG_PATH.parent.mkdir(exist_ok=True)


PRICING = {
    "claude-haiku-4-5-20251001": {"input": 1.00, "output": 5.00},
    "claude-sonnet-4-6": {"input": 3.00, "output": 15.00},
}

_client: anthropic.Anthropic | None = None


def get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY not set. Export it before running the pipeline."
            )
        _client = anthropic.Anthropic(api_key=api_key)
    return _client


def _log_usage(stage: str, model: str, usage: Any, latency_ms: float, retries: int) -> None:
    record = {
        "stage": stage,
        "model": model,
        "input_tokens": getattr(usage, "input_tokens", None),
        "output_tokens": getattr(usage, "output_tokens", None),
        "latency_ms": round(latency_ms, 1),
        "retries": retries,
        "ts": time.time(),
    }
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(record) + "\n")


def call_with_tool(
    *,
    stage: str,
    model: str,
    system: str,
    messages: list[dict],
    tool_name: str,
    tool_schema: dict,
    max_tokens: int = 1500,
    temperature: float = 0.0,
    max_retries: int = 4,
) -> dict:
    """
    Forces structured output via Anthropic tool-use (more reliable than asking
    for raw JSON in prose). Returns the parsed tool_use input dict.
    Retries on transient errors with exponential backoff.
    """
    client = get_client()
    tools = [{
        "name": tool_name,
        "description": f"Return the {tool_name} result.",
        "input_schema": tool_schema,
    }]

    last_err = None
    for attempt in range(max_retries):
        start = time.time()
        try:
            resp = client.messages.create(
                model=model,
                max_tokens=max_tokens,
                temperature=temperature,
                system=system,
                messages=messages,
                tools=tools,
                tool_choice={"type": "tool", "name": tool_name},
            )
            latency_ms = (time.time() - start) * 1000
            _log_usage(stage, model, resp.usage, latency_ms, attempt)

            for block in resp.content:
                if block.type == "tool_use" and block.name == tool_name:
                    return block.input
            raise ValueError(f"No tool_use block named {tool_name} in response")

        except (anthropic.RateLimitError, anthropic.APIConnectionError,
                anthropic.InternalServerError) as e:
            last_err = e
            sleep_s = min(2 ** attempt, 30)
            time.sleep(sleep_s)
        except anthropic.APIStatusError as e:
            if e.status_code in (429, 500, 502, 503, 529):
                last_err = e
                time.sleep(min(2 ** attempt, 30))
            else:
                raise

    raise RuntimeError(f"call_with_tool failed after {max_retries} retries: {last_err}")


def estimate_cost_usd(usage_log_path: Path = LOG_PATH, since_ts: float | None = None) -> dict:
    """Aggregates the usage log into a cost/latency summary."""
    if not usage_log_path.exists():
        return {"total_calls": 0, "since_ts": since_ts}

    totals = {}
    total_calls = 0
    total_latency = 0.0
    by_stage = {}

    with open(usage_log_path) as f:
        for line in f:
            r = json.loads(line)
            if since_ts is not None and r.get("ts", 0) < since_ts:
                continue
            total_calls += 1
            total_latency += r["latency_ms"]
            model = r["model"]
            by_stage.setdefault(r["stage"], {"calls": 0, "input_tokens": 0, "output_tokens": 0})
            by_stage[r["stage"]]["calls"] += 1
            by_stage[r["stage"]]["input_tokens"] += r["input_tokens"] or 0
            by_stage[r["stage"]]["output_tokens"] += r["output_tokens"] or 0

            totals.setdefault(model, {"input_tokens": 0, "output_tokens": 0})
            totals[model]["input_tokens"] += r["input_tokens"] or 0
            totals[model]["output_tokens"] += r["output_tokens"] or 0

    cost = 0.0
    for model, t in totals.items():
        price = PRICING.get(model, {"input": 3.00, "output": 15.00})
        cost += t["input_tokens"] / 1e6 * price["input"]
        cost += t["output_tokens"] / 1e6 * price["output"]

    return {
        "total_calls": total_calls,
        "since_ts": since_ts,
        "avg_latency_ms": round(total_latency / max(total_calls, 1), 1),
        "by_model_tokens": totals,
        "by_stage": by_stage,
        "estimated_cost_usd": round(cost, 4),
    }
