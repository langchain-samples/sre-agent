"""Run bounded structured-health assessments over JSONL or a LangSmith dataset."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import time
import uuid
from pathlib import Path

from langsmith import Client, evaluate, tracing_context
from langsmith.schemas import Example

from evals.trajectory import (
    cost_latency_budget,
    no_unapproved_writes,
    trajectory_coverage,
)

DEFAULT_JSONL = Path(__file__).with_name("sre-agent-k8s-eval.jsonl")
SEVERITY = re.compile(r"^\s*\[?(CRITICAL|WARNING|INFO|OK)\b", re.IGNORECASE)


def load_examples(path: Path, limit: int | None) -> list[Example]:
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        obj = json.loads(line)
        if not obj.get("inputs", {}).get("scenario") or not isinstance(
            obj.get("outputs"), dict
        ):
            raise ValueError(
                f"{path.name}:{number} needs inputs.scenario and an outputs object"
            )
        rows.append(
            Example(
                id=uuid.uuid5(uuid.NAMESPACE_URL, f"{path.name}#{number}"),
                inputs=obj["inputs"],
                outputs=obj["outputs"],
            )
        )
        if limit and len(rows) >= limit:
            break
    return rows


def severity_score(outputs, reference_outputs):
    # Compatibility with the old evaluator's eager judge and bracket-only
    # parser. Remove the normalization once the shared evaluator handles both.
    if "OPENAI_API_KEY" not in os.environ:
        os.environ["OPENAI_API_KEY"] = "unused-in-structured-evals"
        try:
            evaluators = importlib.import_module("evals.evaluators")
        finally:
            del os.environ["OPENAI_API_KEY"]
    else:
        evaluators = importlib.import_module("evals.evaluators")
    match = SEVERITY.match(reference_outputs.get("expected_response") or "")
    normalized = {
        **reference_outputs,
        "health_report": {"overall_severity": match[1]} if match else None,
    }
    if match:
        normalized["expected_response"] = (
            f"[{match[1]}] {reference_outputs['expected_response']}"
        )
    result = evaluators.severity_accuracy({"outputs": outputs}, {"outputs": normalized})
    if "key" in result:
        return result
    return {
        "key": "severity_accuracy",
        "score": result["severity_accuracy"],
        "comment": result.get("comment"),
    }


def build_target(args):
    from langchain.chat_models import init_chat_model
    from langchain_core.language_models.fake_chat_models import (
        FakeMessagesListChatModel,
    )
    from langchain_core.messages import AIMessage

    from llm import get_subagent_model
    from scheduler import _health_prompt
    from schemas import HealthReport

    if args.dry_run:
        fake = FakeMessagesListChatModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "offline-health",
                            "name": "HealthReport",
                            "args": {
                                "overall_severity": "info",
                                "summary": "Scripted offline model response.",
                            },
                        }
                    ],
                    usage_metadata={
                        "input_tokens": 20,
                        "output_tokens": 12,
                        "total_tokens": 32,
                    },
                )
            ]
        )

        def assess(prompt):
            raw = fake.invoke(prompt)
            return {
                "raw": raw,
                "parsed": HealthReport.model_validate(raw.tool_calls[0]["args"]),
            }
    else:
        model = get_subagent_model()
        if isinstance(model, str):
            model = init_chat_model(model, max_tokens=2048, timeout=45, max_retries=1)
        structured = model.with_structured_output(HealthReport, include_raw=True)
        assess = structured.invoke

    def target(inputs):
        system, user = _health_prompt(inputs["scenario"])
        start = time.monotonic()
        with tracing_context(enabled=bool(args.dataset)):
            result = assess([("system", system), ("user", user)])
        elapsed = time.monotonic() - start
        report = result["parsed"]
        if report is None:
            raise ValueError("Model did not produce a validated HealthReport")
        usage = getattr(result["raw"], "usage_metadata", None) or {}
        estimated = None
        if {"input_tokens", "output_tokens"} <= usage.keys():
            estimated = (
                usage["input_tokens"] * args.input_usd_million
                + usage["output_tokens"] * args.output_usd_million
            ) / 1_000_000
        # This target only exposes the response schema to the model. It does not
        # instantiate an agent with Kubernetes tools or execute any tool calls.
        return {
            "mode": "structured-health",
            "response": report.summary,
            "health_report": report.model_dump(),
            "tools_called": [],
            "write_calls": [],
            "approved_call_ids": [],
            "seconds": elapsed,
            "estimated_usd": estimated,
            "usage": usage,
            "budget": {"usd": args.max_usd, "seconds": args.max_seconds},
        }

    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--jsonl", type=Path, default=DEFAULT_JSONL)
    source.add_argument("--dataset", help="LangSmith dataset name (uploads results)")
    parser.add_argument(
        "--dry-run", action="store_true", help="Use the fake model and suppress uploads"
    )
    parser.add_argument("--limit", type=int)
    parser.add_argument("--max-seconds", type=float, default=20)
    parser.add_argument("--max-usd", type=float, default=0.02)
    parser.add_argument(
        "--input-usd-million",
        type=float,
        default=1.0,
        help="Estimate input cost at this rate",
    )
    parser.add_argument(
        "--output-usd-million",
        type=float,
        default=5.0,
        help="Estimate output cost at this rate",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.dry_run and args.dataset:
        parser.error("--dry-run uses local JSONL only")
    if args.dataset:
        client = Client()
        examples = list(
            client.list_examples(dataset_name=args.dataset, limit=args.limit)
        )
    else:
        # The SDK default also starts a background server-info request.
        client = Client(auto_batch_tracing=False)
        examples = load_examples(args.jsonl, args.limit)
    if not examples:
        parser.error("No examples to evaluate")
    metrics = [
        severity_score,
        trajectory_coverage,
        no_unapproved_writes,
        cost_latency_budget,
    ]
    result = evaluate(
        build_target(args),
        data=examples,
        client=client,
        evaluators=metrics,
        upload_runs=bool(args.dataset),
        experiment_prefix="sre-health",
        max_concurrency=0,
        disable_evaluator_tracing=not bool(args.dataset),
    )
    failed = 0
    scores = {metric.__name__: [] for metric in metrics}
    for row in result:
        feedback = {f.key: f.score for f in row["evaluation_results"]["results"]}
        if (
            row["run"].error
            or not {
                "severity_accuracy",
                "trajectory_coverage",
                "no_unapproved_writes",
                "cost_latency_budget",
            }
            <= feedback.keys()
        ):
            failed += 1
        for key, score in feedback.items():
            scores.setdefault(key, []).append(score)
    metrics_summary = {}
    for key, values in scores.items():
        if values:
            scored = [s for s in values if s is not None]
            metrics_summary[key] = {
                "scored": len(scored),
                "mean": sum(scored) / len(scored) if scored else None,
            }
    print(
        json.dumps(
            {
                "examples": len(examples),
                "execution_errors": failed,
                "metrics": metrics_summary,
            },
            sort_keys=True,
        )
    )
    return int(failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
