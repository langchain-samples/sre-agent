"""LangSmith evaluators for the sre-agent-k8s-eval dataset.

Three evaluators:
1. severity_accuracy   — Custom Code: does the response use the correct severity level?
2. tool_coverage       — Custom Code: what fraction of expected tools were called?
3. response_quality    — LLM as Judge: is the response specific, actionable, and correct?
"""
from __future__ import annotations
import json
import re
from functools import lru_cache
from pydantic import BaseModel, Field
from monitor_state import SEVERITY_RANK


# ---------------------------------------------------------------------------
# 1. Severity Accuracy  (Custom Code)
# ---------------------------------------------------------------------------

_SEVERITY_PATTERN = re.compile(
    r"\[(CRITICAL|WARNING|INFO|OK)\]|^\s*(?:[>*#-]\s*)*(CRITICAL|WARNING|INFO|OK):",
    re.IGNORECASE | re.MULTILINE,
)


def _structured(output):
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except (TypeError, ValueError):
            return None
    if hasattr(output, "model_dump"):
        output = output.model_dump(mode="json")
    if isinstance(output, list):
        if all(isinstance(f, dict) and f.get("severity") in SEVERITY_RANK for f in output):
            return {"findings": output}
        return None
    if not isinstance(output, dict):
        return None
    if "overall_severity" in output or "findings" in output:
        return output
    for key in ("structured_response", "health_report", "audit_findings", "response"):
        found = _structured(output.get(key))
        if found is not None:
            return found
    return None


def _extract_severity(output) -> str | None:
    """Prefer typed severity, then structured findings, then legacy text."""
    structured = _structured(output)
    if structured is not None:
        severity = structured.get("overall_severity")
        if severity in {*SEVERITY_RANK, "ok"}:
            return severity.upper()
        findings = structured.get("findings")
        if isinstance(findings, list):
            severities = [f.get("severity") for f in findings if isinstance(f, dict)]
            valid = [s for s in severities if s in SEVERITY_RANK]
            if valid:
                return max(valid, key=SEVERITY_RANK.__getitem__).upper()
            if not findings:
                return "OK"
    text = output.get("expected_response", output.get("response", "")) if isinstance(output, dict) else output
    match = _SEVERITY_PATTERN.search(text if isinstance(text, str) else "")
    return next((group.upper() for group in match.groups() if group), None) if match else None


def _judge_response(output) -> str:
    structured = _structured(output)
    if structured is not None:
        return json.dumps(structured, ensure_ascii=False)
    if isinstance(output, dict):
        return str(output.get("expected_response", output.get("response", "")))
    return str(output or "")


def severity_accuracy(run, example):
    """Check whether the agent used the correct severity bracket.

    Reads a structured `overall_severity` when present, else looks for
    [CRITICAL] / [WARNING] / [INFO] / [OK] in the free-text response. Returns 1
    if expected and actual match, 0 otherwise. A missing severity in either is
    treated as a non-match.
    """
    actual_sev = _extract_severity(run["outputs"])
    expected_sev = _extract_severity(example["outputs"])

    if actual_sev is None or expected_sev is None:
        return {
            "severity_accuracy": 0,
            "comment": (
                f"Could not extract severity — actual='{actual_sev}', "
                f"expected='{expected_sev}'"
            ),
        }

    match = actual_sev == expected_sev
    return {
        "severity_accuracy": 1 if match else 0,
        "comment": f"actual={actual_sev}, expected={expected_sev}",
    }


# ---------------------------------------------------------------------------
# 2. Tool Coverage  (Custom Code)
# ---------------------------------------------------------------------------

def tool_coverage(run, example):
    """Fraction of expected tools that appear in the actual trajectory.

    Uses set-based overlap (order-agnostic) so partial credit is awarded.
    Returns a float in [0, 1].
    """
    output = run["outputs"]
    actual_traj = output.get("tool_trajectory", output.get("expected_trajectory", []))
    expected_traj = example["outputs"].get("expected_trajectory", [])

    if not expected_traj:
        return {
            "tool_coverage": 1.0,
            "comment": "No expected trajectory to check against",
        }

    actual_set = set(actual_traj)
    expected_set = set(expected_traj)
    covered = actual_set & expected_set
    score = len(covered) / len(expected_set)

    missing = expected_set - actual_set
    extra = actual_set - expected_set

    comment_parts = [f"covered {len(covered)}/{len(expected_set)} tools"]
    if missing:
        comment_parts.append(f"missing={sorted(missing)}")
    if extra:
        comment_parts.append(f"extra={sorted(extra)}")

    return {
        "tool_coverage": round(score, 3),
        "comment": ", ".join(comment_parts),
    }


# ---------------------------------------------------------------------------
# 3. Response Quality  (LLM as Judge)
# ---------------------------------------------------------------------------

class QualityGrade(BaseModel):
    reasoning: str = Field(description="Step-by-step reasoning for the score")
    score: int = Field(description="Integer score from 1 (poor) to 5 (excellent)")
    specific: bool = Field(description="True if the response names specific resources (pod names, namespaces, etc.)")
    actionable: bool = Field(description="True if the response provides clear next steps or remediation advice")
    correct_diagnosis: bool = Field(description="True if the root cause identified matches the expected response")


@lru_cache(maxsize=1)
def _judge():
    from langchain.chat_models import init_chat_model
    from llm import get_subagent_model

    model = get_subagent_model()
    if isinstance(model, str):
        model = init_chat_model(model, temperature=0)
    return model.with_structured_output(QualityGrade)

_QUALITY_PROMPT = """\
You are evaluating an SRE agent's response to a Kubernetes incident or health-check query.

## Expected response (ground truth)
{expected}

## Agent response (to evaluate)
{actual}

## Scoring rubric (1–5)
5 — Matches expected diagnosis; names specific resources; gives actionable remediation steps
4 — Correct diagnosis; mostly specific; remediation present but vague in one area
3 — Partially correct; some specifics missing; some actionable advice
2 — Diagnosis is off or too generic; little actionable content
1 — Wrong diagnosis or irrelevant response

Evaluate and return structured output."""


async def response_quality(run, example):
    """LLM-as-Judge: rate the response on specificity, actionability, and correctness."""
    agent_text = _judge_response(run["outputs"])
    expected_text = _judge_response(example["outputs"])
    prompt = _QUALITY_PROMPT.format(expected=expected_text, actual=agent_text)
    grade: QualityGrade = await _judge().ainvoke([{"role": "user", "content": prompt}])
    normalized = (grade.score - 1) / 4
    return {
        "response_quality": round(normalized, 3),
        "comment": (
            f"score={grade.score}/5 | specific={grade.specific}, actionable={grade.actionable}, "
            f"correct_diagnosis={grade.correct_diagnosis} | {grade.reasoning}"
        ),
    }
