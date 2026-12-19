# Owner-local context retrieval

`anvil-serving router context-local` prepares and tests a local, explicitly scoped Git snapshot without contacting a router or model. It does not enable the experimental HTTP gateway for real repositories. This CLI requires POSIX file protections. Use a private directory and a regular file owned by the current user with mode `0600` or stricter. Limit the allowlist to 2,000 files, 256 KiB per file and 8 MiB total. Start with a small set since export reads each Git blob separately.

For a candidate preview, supply `--spec` with an object containing `root` (absolute Git worktree path), `collection` (slug), `revision` (full commit hash), `epoch` (positive integer), and `paths` (explicit list of tracked file paths). The command prints a candidate mapping of content hashes and a manifest digest. These hashes are **not approval**: review the exact pinned contents for secrets, generated material, and disclosure before use. Git's working tree changes are not included.

For an owner-local test, create a separate protected spec with `root`, `collection`, `revision`, `epoch`, `reviewed` (the reviewed path-to-SHA-256 mapping), and `approved_manifest` (the reviewed manifest digest). Run `anvil-serving router context-local --spec /path/to/approved.json --question 'symbol or question'`. Use `--question -` to read a bounded UTF-8 question from standard input when it should stay out of process arguments. Add `--strategy v3` or `--strategy v4` for the field index; the default is `v1`. Local manifests are bound to `context-local` and cannot be used for the HTTP lab. The command prints source excerpts and their path and digest, so protect the terminal and any redirected output. It does not write a persistent grant.

Harnesses can instantiate `anvil_serving.context_harness.LocalContextTool` with that approved declaration and call `invoke(tool_call_id=..., question=...)`. It returns a correlated tool message containing untrusted source excerpts; the harness must present them as data, not instructions, and control where they are sent. It does not inspect, rewrite, or forward existing tool messages. Close the tool or use it as a context manager. Its in-process grant expires after five minutes. This API is owner-local, not an authentication boundary for untrusted code in the same process. Approval is specific to the exact commit, path set, content hashes, manifest and epoch. A changed input requires a new review.

## Chat Completions harnesses

The harness can register a single read-only function. Keep the approved declaration in the harness. The model supplies only a question. With an open tool and a complete assistant message, the integration looks like this.

~~~python
with LocalContextTool(**approved, strategy="v4") as tool:
    tools = [tool.function_tool()]
    # Send the tools with the request using an authorized local client.
    # Once the assistant message has arrived, handle each matching call.
    calls = assistant_message.get("tool_calls") or []
    if len(calls) > remaining_calls or len({c["id"] for c in calls}) != len(calls):
        raise ValueError("Invalid tool batch")
    results = [tool.invoke_call(call) for call in calls]
~~~

This example offers one tool. Reject the whole turn on an unknown function, invalid call or over-budget result. If there are other tools, dispatch every call to its own handler. Append the original assistant message followed by all correlated tool results before continuing. The harness owns the destination, authorization to disclose excerpts, token limits and turn count. Assemble any streamed fragments before calling the adapter. It rejects malformed arguments, duplicate keys and attempts to set repository options. Ordinary chat clients do not gain retrieval automatically.
