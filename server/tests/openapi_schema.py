"""Validate payloads against a schema published in api/openapi.yaml (OpenAPI 3.0 to JSON Schema)."""

from __future__ import annotations

from pathlib import Path

import jsonschema
import yaml

ROOT = Path(__file__).resolve().parents[2]


def published_validator(name: str) -> jsonschema.Draft202012Validator:
    schemas = yaml.safe_load((ROOT / "api/openapi.yaml").read_text())["components"]["schemas"]

    def convert(node):
        if isinstance(node, dict):
            converted = {key: convert(value) for key, value in node.items() if key != "nullable"}
            if "$ref" in converted:
                converted["$ref"] = converted["$ref"].replace("#/components/schemas/", "#/$defs/")
            if node.get("nullable"):
                return {"anyOf": [converted, {"type": "null"}]}
            return converted
        return [convert(item) for item in node] if isinstance(node, list) else node

    return jsonschema.Draft202012Validator(
        {"$ref": f"#/$defs/{name}", "$defs": {key: convert(value) for key, value in schemas.items()}})
