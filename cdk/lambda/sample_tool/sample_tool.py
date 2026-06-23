"""Sample MCP tool: returns a greeting."""

import json


def handler(event, context):
    name = event.get("name", "World")
    return {"content": [{"type": "text", "text": json.dumps({"greeting": f"Hello, {name}!"})}]}
