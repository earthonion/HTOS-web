"""Validation for result formats that must not expose their contents in errors."""

import json
import os
import re


def validate_ppr_result_json(path: str) -> str | None:
    """Check the PPR result shape and hex lengths without returning key material."""
    try:
        if os.path.getsize(path) > 4096:
            return "PPR result exceeds size limit"
        with open(path, "r", encoding="utf-8") as result_file:
            result = json.load(result_file)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return "PPR result is not valid JSON"
    lengths = {"key1": 32, "key2": 32, "nonce1": 8, "nonce2": 8}
    if not isinstance(result, dict) or set(result) != set(lengths):
        return "PPR result has invalid fields"
    for field, length in lengths.items():
        value = result[field]
        if not isinstance(value, str) or len(value) != length or not re.fullmatch(r"[0-9a-fA-F]+", value):
            return "PPR result has invalid fields"
    return None
