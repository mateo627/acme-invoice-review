"""Structured completion prompt builder for base/completion Qwen2.5 GGUF models.

Formats bounded tool-selection and disposition tasks using aligned Input/Output
few-shot blocks whose bracketed label boundary (`Output: [choice]`) matches
space-free grammar-constrained decoding (`root ::= "a" | "b" | ...`).
"""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any


# Domain-generic few-shot schemas keyed by a canonical member of the bounded
# choice set. Examples describe the policy only; they contain no invoice IDs,
# sample figures, vendor names, or evaluation records.
_SCHEMAS: dict[str, tuple[tuple[str, ...], tuple[tuple[dict[str, Any], str], ...]]] = {
    "approve": (
        ("validation_failed", "requires_review"),
        (
            ({"validation_failed": False, "requires_review": False}, "approve"),
            ({"validation_failed": False, "requires_review": True}, "hold"),
            ({"validation_failed": True, "requires_review": False}, "reject"),
            ({"validation_failed": True, "requires_review": True}, "reject"),
            ({"validation_failed": False, "requires_review": True}, "hold"),
            ({"validation_failed": False, "requires_review": False}, "approve"),
            ({"validation_failed": True, "requires_review": False}, "reject"),
            ({"validation_failed": False, "requires_review": True}, "hold"),
        ),
    ),
    "inspect_fields": (
        ("documents", "has_revision"),
        (
            ({"documents": 1, "has_revision": False}, "inspect_fields"),
            ({"documents": 2, "has_revision": False}, "compare_sources"),
            ({"documents": 1, "has_revision": True}, "compare_sources"),
            ({"documents": 1, "has_revision": False}, "inspect_fields"),
            ({"documents": 2, "has_revision": True}, "compare_sources"),
            ({"documents": 1, "has_revision": False}, "inspect_fields"),
        ),
    ),
    "recalculate": (
        ("difference_cents", "exceptions"),
        (
            ({"difference_cents": -300, "exceptions": ["total_mismatch"]}, "recalculate"),
            ({"difference_cents": 0, "exceptions": ["high_value"]}, "review_policy"),
            ({"difference_cents": 0, "exceptions": []}, "check_inventory"),
            ({"difference_cents": 500, "exceptions": ["total_mismatch", "high_value"]}, "recalculate"),
            ({"difference_cents": 0, "exceptions": ["non_usd_currency"]}, "review_policy"),
            ({"difference_cents": 0, "exceptions": ["insufficient_stock"]}, "check_inventory"),
            ({"difference_cents": -800, "exceptions": ["total_mismatch", "insufficient_stock"]}, "recalculate"),
            ({"difference_cents": 0, "exceptions": ["revised_invoice"]}, "review_policy"),
            ({"difference_cents": 0, "exceptions": ["unknown_item"]}, "check_inventory"),
        ),
    ),
    "verify_stock": (
        ("flags",),
        (
            ({"flags": ["revised_invoice"]}, "verify_documents"),
            ({"flags": ["insufficient_stock"]}, "verify_stock"),
            ({"flags": ["non_usd_currency"]}, "verify_policy"),
            ({"flags": ["document_conflict"]}, "verify_documents"),
            ({"flags": ["insufficient_stock", "high_value"]}, "verify_stock"),
            ({"flags": ["high_value"]}, "verify_policy"),
            ({"flags": []}, "verify_policy"),
        ),
    ),
}


def _safe_json(value: Any) -> str:
    """Serialize evidence as single-line ASCII JSON with `<` escaped."""
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).replace("<", r"\u003c")


def _format_value(value: Any) -> str:
    """Render a scalar or structured value consistently across examples and target."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return _safe_json(value)


def _format_row(mapping: Mapping[str, Any], keys: Sequence[str]) -> str:
    return ", ".join(f"{key}={_format_value(mapping[key])}" for key in keys)


def _match_schema(choices: Sequence[str]):
    choice_set = set(choices)
    for trigger, spec in _SCHEMAS.items():
        if trigger in choice_set:
            return spec
    return None


def build_prompt(
    role: str,
    task: str,
    evidence: Mapping[str, Any],
    choices: Sequence[str],
) -> str:
    """Build a completion prompt for a bounded-choice role step.

    Places sanitized untrusted evidence above the few-shot pattern so content
    inside invoice fields cannot act as prompt boundaries, then ends on an
    exact `[` token boundary matching every `Output: [choice]` example.
    """
    choice_list = list(choices)
    context = _safe_json(evidence)
    header = (
        f"Role: {role}\n"
        f"Policy: {task}\n"
        f"Choices: {', '.join(choice_list)}\n"
        f"Context: {context}"
    )

    spec = _match_schema(choice_list)
    if spec is None or not isinstance(evidence, Mapping) or not all(k in evidence for k in spec[0]):
        if isinstance(evidence, Mapping) and evidence:
            target = _format_row(evidence, tuple(evidence.keys()))
        else:
            target = context
        return f"{header}\n\nInput: {target}\nOutput: ["

    keys, examples = spec
    choice_set = set(choice_list)
    blocks = [header]
    for example_fields, label in examples:
        if label not in choice_set:
            continue
        blocks.append(f"Input: {_format_row(example_fields, keys)}\nOutput: [{label}]")
    blocks.append(f"Input: {_format_row(evidence, keys)}\nOutput: [")
    return "\n\n".join(blocks)
