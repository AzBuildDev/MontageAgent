"""Small JSON-Schema subset used by local interchange validators.

The checked-in JSON Schemas remain the interchange authority.  This helper
only implements the structural keywords used by the local contracts so the
runtime does not need a network-installed validator dependency.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any


class ContractSchemaError(ValueError):
    pass


def _is_type(value: Any, expected: str) -> bool:
    if expected == "object": return isinstance(value, dict)
    if expected == "array": return isinstance(value, list)
    if expected == "string": return isinstance(value, str)
    if expected == "integer": return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number": return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean": return isinstance(value, bool)
    if expected == "null": return value is None
    return True


def validate_schema(value: Any, schema: dict[str, Any], *, root: dict[str, Any] | None = None, path: str = "$") -> None:
    root = root or schema
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/$defs/"):
            raise ContractSchemaError(f"{path}: unsupported schema reference")
        name = ref.rsplit("/", 1)[1]
        validate_schema(value, root["$defs"][name], root=root, path=path)
        return
    # A discriminated closed-world union owns its object shape in the
    # alternative branch. Applying the union container's empty property map
    # as well would reject every valid branch before the branch is examined.
    if "anyOf" in schema:
        for alternative in schema["anyOf"]:
            try:
                validate_schema(value, alternative, root=root, path=path)
                return
            except ContractSchemaError:
                continue
        raise ContractSchemaError(f"{path}: no anyOf alternative matched")
    for child in schema.get("allOf", []):
        validate_schema(value, child, root=root, path=path)
    if "const" in schema and value != schema["const"]: raise ContractSchemaError(f"{path}: const mismatch")
    if "enum" in schema and value not in schema["enum"]: raise ContractSchemaError(f"{path}: enum mismatch")
    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        if not any(_is_type(value, item) for item in types): raise ContractSchemaError(f"{path}: invalid type")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value): raise ContractSchemaError(f"{path}: number must be finite")
        if "minimum" in schema and value < schema["minimum"]: raise ContractSchemaError(f"{path}: below minimum")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]: raise ContractSchemaError(f"{path}: below exclusive minimum")
        if "maximum" in schema and value > schema["maximum"]: raise ContractSchemaError(f"{path}: above maximum")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0): raise ContractSchemaError(f"{path}: too short")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value): raise ContractSchemaError(f"{path}: pattern mismatch")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0): raise ContractSchemaError(f"{path}: too few items")
        if "maxItems" in schema and len(value) > schema["maxItems"]: raise ContractSchemaError(f"{path}: too many items")
        if schema.get("uniqueItems") and len({json.dumps(item, sort_keys=True, allow_nan=False) for item in value}) != len(value): raise ContractSchemaError(f"{path}: duplicate items")
        for index, item in enumerate(value): validate_schema(item, schema.get("items", {}), root=root, path=f"{path}[{index}]")
    if isinstance(value, dict):
        missing = set(schema.get("required", [])) - value.keys()
        if missing: raise ContractSchemaError(f"{path}: missing {sorted(missing)}")
        properties = schema.get("properties", {})
        pattern_properties = schema.get("patternProperties", {})
        if schema.get("additionalProperties") is False:
            unknown = {key for key in value if key not in properties and not any(re.fullmatch(pattern, key) for pattern in pattern_properties)}
            if unknown: raise ContractSchemaError(f"{path}: unknown {sorted(unknown)}")
        elif isinstance(schema.get("additionalProperties"), dict):
            for key in set(value) - properties.keys():
                if not any(re.fullmatch(pattern, key) for pattern in pattern_properties):
                    validate_schema(value[key], schema["additionalProperties"], root=root, path=f"{path}.{key}")
        for key, child in properties.items():
            if key in value: validate_schema(value[key], child, root=root, path=f"{path}.{key}")
        for pattern, child in pattern_properties.items():
            for key in value:
                if key not in properties and re.fullmatch(pattern, key):
                    validate_schema(value[key], child, root=root, path=f"{path}.{key}")
