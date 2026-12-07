"""Export the canonical OpenAPI contract used by the TypeScript client.

The output is deterministic so CI can fail on an unreviewed contract drift.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
API_SOURCE = REPOSITORY_ROOT / "apps" / "api" / "src"
DEFAULT_OUTPUT = REPOSITORY_ROOT / "packages" / "api-client" / "openapi.json"
ASYNCAPI_OUTPUT = DEFAULT_OUTPUT.with_name("agent-sse.asyncapi.json")


def agent_asyncapi(openapi: dict) -> dict:
    """Project the public event model into AsyncAPI without a second schema."""
    source = openapi["components"]["schemas"]
    event_mapping = source["AgentEvent"]["discriminator"]["mapping"]
    schemas: dict[str, dict] = {}

    def collect(name: str) -> None:
        if name in schemas:
            return
        schema = source[name]
        schemas[name] = schema

        def visit(value) -> None:
            if isinstance(value, dict):
                ref = value.get("$ref", "")
                if ref.startswith("#/components/schemas/"):
                    collect(ref.rsplit("/", 1)[-1])
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)

        visit(schema)

    messages = {}
    for event, reference in event_mapping.items():
        collect(reference.rsplit("/", 1)[-1])
        messages[event] = {"name": event, "payload": {"$ref": reference}}

    return {
        "asyncapi": "2.6.0",
        "info": {
            "title": "MarkiNote Agent SSE",
            "version": "1.0.0",
            "description": "Events from POST /api/v1/agent/chat. A done frame ends the connection; the tool result status identifies pending user decisions.",
        },
        "servers": {"local": {"url": "http://127.0.0.1:8000", "protocol": "http"}},
        "channels": {
            "/api/v1/agent/chat": {
                "subscribe": {
                    "operationId": "receiveAgentEvents",
                    "message": {"oneOf": [{"$ref": f"#/components/messages/{event}"} for event in messages]},
                },
            }
        },
        "components": {"schemas": schemas, "messages": messages},
    }


def export_openapi(output: Path = DEFAULT_OUTPUT) -> Path:
    sys.path.insert(0, str(REPOSITORY_ROOT))
    sys.path.insert(0, str(API_SOURCE))

    from markinote_api.application import app

    output.parent.mkdir(parents=True, exist_ok=True)
    schema = app.openapi()
    output.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if output.resolve() == DEFAULT_OUTPUT.resolve():
        ASYNCAPI_OUTPUT.write_text(
            json.dumps(agent_asyncapi(schema), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return output


if __name__ == "__main__":
    destination = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else DEFAULT_OUTPUT
    print(export_openapi(destination))
