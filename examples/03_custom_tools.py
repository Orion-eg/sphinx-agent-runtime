"""Define your own tools, including an approval-gated one.

Three kinds are shown:
  * a read-only tool (no special handling);
  * a write tool with a verifier (the run can only claim success if the
    verifier re-reads the change);
  * a tool that requires explicit approval, which is refused unless the caller
    passes it in ``approved``.

    python examples/03_custom_tools.py
"""

import json

from sphinx_agent_runtime import (
    AgentRuntime,
    RetryPolicy,
    ScriptedProvider,
    ToolSpec,
    VerificationResult,
)

FILES: dict[str, str] = {}


def read_file(args):
    return {"path": args["path"], "content": FILES.get(args["path"], "")}


def write_file(args):
    FILES[args["path"]] = args["content"]
    return {"path": args["path"], "bytes": len(args["content"])}


def verify_write(args, output):
    stored = FILES.get(args["path"])
    return VerificationResult(
        verified=stored == args["content"],
        method="write_file",
        detail="re-read the file after the write",
        evidence={"path": args["path"], "bytes": output.get("bytes", 0)},
    )


PUBLISHED: dict[str, str] = {}


def publish(args):
    PUBLISHED[args["target"]] = "live"
    return {"published": args["target"]}


def verify_publish(args, _output):
    return VerificationResult(
        verified=PUBLISHED.get(args["target"]) == "live",
        method="site.publish",
        detail="re-read the publish state",
        evidence={"target": args["target"], "state": PUBLISHED.get(args["target"])},
    )


TOOLS = [
    ToolSpec(
        name="files.read",
        description="Read a text file.",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string", "maxLength": 200}},
            "required": ["path"],
            "additionalProperties": False,
        },
        handler=read_file,
    ),
    ToolSpec(
        name="files.write",
        description="Write a text file (verified by reading it back).",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "maxLength": 200},
                "content": {"type": "string", "maxLength": 4000},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        handler=write_file,
        side_effects=True,
        verifier=verify_write,
    ),
    ToolSpec(
        name="site.publish",
        description="Publish to a target. Needs explicit approval.",
        input_schema={
            "type": "object",
            "properties": {"target": {"type": "string", "maxLength": 100}},
            "required": ["target"],
            "additionalProperties": False,
        },
        handler=publish,
        side_effects=True,
        requires_approval=True,
        verifier=verify_publish,
    ),
]

PLAN = json.dumps(
    {
        "understanding": "write a file, then publish it",
        "steps": [
            {
                "description": "write notes.txt",
                "tool": "files.write",
                "arguments": {"path": "notes.txt", "content": "hello"},
                "expects": "file exists with the content",
            },
            {
                "description": "publish to staging",
                "tool": "site.publish",
                "arguments": {"target": "staging"},
                "expects": "published",
            },
        ],
    }
)


def build(approved=()):
    runtime = AgentRuntime.from_provider(
        ScriptedProvider(script=[PLAN]),
        tools=TOOLS,
        retry=RetryPolicy(max_attempts=2, base_delay_s=0.0, sleep=lambda _s: None),
    )
    return runtime.run(
        "write notes.txt and publish it to staging",
        session_id="demo-tools",
        allow_writes=True,
        approved=approved,
    )


refused = build()
print("without approval:", refused.status.value, "->", refused.error_code)
allowed = build(approved=["site.publish"])
print("with approval   :", allowed.status.value)
print(allowed.summary)
