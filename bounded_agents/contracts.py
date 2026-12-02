"""Contracts: the declared shape of every value that is allowed to steer execution.

A small, strict JSON-Schema subset (type, enum, bounds, lengths, required,
additionalProperties, items). Tool arguments and model outputs both pass
through here before they can change anything. Numbers must be finite and
booleans must be real booleans: no coercion, so "false" is not False and
NaN never slips past a threshold.
"""
from __future__ import annotations

import math
from typing import Any


class ContractError(ValueError):
    """A value did not match its declared contract."""


_TYPES = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
}


def validate(schema: dict, value: Any, path: str = "$") -> Any:
    t = schema.get("type")
    if t and not _TYPES[t](value):
        raise ContractError(f"{path}: expected {t}, got {type(value).__name__}")
    if t in ("number", "integer") and not math.isfinite(value):
        raise ContractError(f"{path}: must be a finite number")
    if "enum" in schema and value not in schema["enum"]:
        raise ContractError(f"{path}: must be one of {schema['enum']}")
    if "minimum" in schema and value < schema["minimum"]:
        raise ContractError(f"{path}: must be >= {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        raise ContractError(f"{path}: must be <= {schema['maximum']}")
    if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
        raise ContractError(f"{path}: must be > {schema['exclusiveMinimum']}")
    if "minLength" in schema and len(value) < schema["minLength"]:
        raise ContractError(f"{path}: must be at least {schema['minLength']} characters")
    if "maxLength" in schema and len(value) > schema["maxLength"]:
        raise ContractError(f"{path}: must be at most {schema['maxLength']} characters")
    if t == "object":
        props = schema.get("properties", {})
        missing = [k for k in schema.get("required", []) if k not in value]
        if missing:
            raise ContractError(f"{path}: missing {missing}")
        if schema.get("additionalProperties") is False:
            extra = [k for k in value if k not in props]
            if extra:
                raise ContractError(f"{path}: unexpected {extra}")
        for k, sub in props.items():
            if k in value:
                validate(sub, value[k], f"{path}.{k}")
    if t == "array" and "items" in schema:
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ContractError(f"{path}: at most {schema['maxItems']} items")
        for i, item in enumerate(value):
            validate(schema["items"], item, f"{path}[{i}]")
    return value


def obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required if required is not None else list(props),
            "additionalProperties": False}


S = {"type": "string", "minLength": 1, "maxLength": 200}
TEXT = {"type": "string", "minLength": 1, "maxLength": 4000}

CATEGORIES = ["billing_autopay", "billing_dispute", "refund", "access", "move_out",
              "damage", "account_update", "other"]
PRIORITIES = ["low", "normal", "high", "urgent"]

# What any model backend must return. Enforced by the workflow, not the backend,
# so a scripted model, a live model and a test double are held to the same bar.
CLASSIFICATION = obj({
    "category": {"type": "string", "enum": CATEGORIES},
    "priority": {"type": "string", "enum": PRIORITIES},
    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    "injection": {"type": "boolean"},
})
DRAFT = obj({
    "intent": {"type": "string", "enum": ["guidance", "review", "request_refund"]},
    # Any text is reviewer material. It cannot authorize a customer reply.
    "text": {"type": "string", "maxLength": 2000},
    "citations": {"type": "array", "maxItems": 5, "items": {"type": "string", "minLength": 1, "maxLength": 64}},
})

# A separate semantic assessment may narrow routing, never authorize an effect
# or promote model prose into a customer reply.
REVIEW = obj({
    "decision": {"type": "string", "enum": ["allow", "review"]},
    "financial_content": {"type": "string", "enum": ["yes", "no", "uncertain"]},
    "unsupported_claims": {"type": "array", "maxItems": 8,
                           "items": {"type": "string", "minLength": 1, "maxLength": 300}},
    "reason": {"type": "string", "minLength": 1, "maxLength": 500},
})
