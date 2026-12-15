"""Deterministic example agent for recorded re-execution.

It answers one question with a model that may ask for one tool. The same code
runs once against real implementations to produce a recording and again in the
isolated runner, where the supervisor serves every call from that recording.
"""

import hashlib
import json

ADAPTER = "anvil-example"
ADAPTER_VERSION = "1.0.0"
MODEL = "example-model"
SYSTEM = "Answer inventory questions. Call inventory.lookup before answering."
TOOL_NAME = "inventory.lookup"
TOOL_SCHEMA = {"type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"]}
TOOL_SCHEMA_DIGEST = "sha256:" + hashlib.sha256(
    json.dumps(TOOL_SCHEMA, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
MAX_STEPS = 8


def model_request(messages: list) -> dict:
    return json.loads(json.dumps({
        "model": MODEL, "messages": messages,
        "tools": [{"name": TOOL_NAME, "schema_digest": TOOL_SCHEMA_DIGEST}],
        "system_instruction": SYSTEM,
        "generation": {"temperature": 0, "top_p": 1, "max_output_tokens": 256},
    }))


def run(call_model, call_tool, question: str = "Is SKU ABC-123 in stock?") -> dict:
    """Run the agent loop. ``call_model(request)`` returns a JSON response and
    ``call_tool(name, schema_digest, arguments)`` returns a JSON result."""
    messages = [{"role": "user", "content": {"text": question}}]
    for _ in range(MAX_STEPS):
        response = call_model(model_request(messages))
        messages.append({"role": "assistant", "content": response})
        call = response.get("tool_call")
        if call is None:
            return response
        if call.get("name") != TOOL_NAME:
            raise RuntimeError("model requested an unknown tool")
        messages.append({"role": "tool",
                         "content": call_tool(TOOL_NAME, TOOL_SCHEMA_DIGEST, call["arguments"])})
    raise RuntimeError("agent exceeded its step limit")
