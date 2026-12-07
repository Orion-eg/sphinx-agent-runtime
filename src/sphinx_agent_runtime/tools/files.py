"""Jailed file tools: the safe way to give an agent write access.

``files.write`` is verified by reading the file back from disk, so a handler
that lies about writing cannot make a run succeed.
"""

from __future__ import annotations

from typing import Any

from ..security.sandbox import SandboxPolicy, resolve_under
from ..types import VerificationResult
from .base import ToolSpec

MAX_READ_BYTES = 200_000
MAX_WRITE_BYTES = 200_000


def files_tools(policy: SandboxPolicy) -> list[ToolSpec]:
    def read(args: dict[str, Any]) -> dict[str, Any]:
        path = resolve_under(policy.root, args["path"], allow_absolute=policy.allow_absolute_paths)
        if not path.is_file():
            raise FileNotFoundError(f"no such file in the sandbox: {args['path']}")
        data = path.read_bytes()[:MAX_READ_BYTES]
        return {"path": args["path"], "bytes": len(data), "content": data.decode("utf-8", "replace")}

    def write(args: dict[str, Any]) -> dict[str, Any]:
        content = args["content"]
        if len(content.encode("utf-8")) > MAX_WRITE_BYTES:
            raise ValueError(f"content exceeds {MAX_WRITE_BYTES} bytes")
        path = resolve_under(policy.root, args["path"], allow_absolute=policy.allow_absolute_paths)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return {"path": args["path"], "bytes": len(content.encode("utf-8"))}

    def verify_write(args: dict[str, Any], output: dict[str, Any]) -> VerificationResult:
        path = resolve_under(policy.root, args["path"], allow_absolute=policy.allow_absolute_paths)
        stored = path.read_text(encoding="utf-8") if path.is_file() else None
        ok = stored == args["content"]
        return VerificationResult(
            verified=ok,
            method="files.write",
            detail="re-read the file from disk after the write" if ok else "file content does not match what was written",
            evidence={"path": args["path"], "bytes": output.get("bytes", 0)},
        )

    return [
        ToolSpec(
            name="files.read",
            description="Read a UTF-8 file inside the sandbox.",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "maxLength": 200}},
                "required": ["path"],
                "additionalProperties": False,
            },
            handler=read,
        ),
        ToolSpec(
            name="files.write",
            description="Write a UTF-8 file inside the sandbox (verified by reading it back).",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "maxLength": 200},
                    "content": {"type": "string", "maxLength": MAX_WRITE_BYTES},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            handler=write,
            side_effects=True,
            requires_approval=True,
            verifier=verify_write,
        ),
    ]
