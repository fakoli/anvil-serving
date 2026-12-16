# Connect ChatGPT to a home bank

Run an MCP server on a trusted relay with an outbound OpenAI tunnel.
ChatGPT can call the server without an inbound public port. Anvil sees
the enrolled relay bot on every request. A chat does not acquire its own
Tailscale login.

!!! warning "Choose who may act as the bot"
    Everyone allowed to use this connection can exercise the tools it exposes
    as the same bot when you use a shared identity. Use one dedicated tunnel
    and restrict it to the intended workspace. If you need to distinguish
    users, stop and provide per-user authentication and authorization first.

## 1. Verify the relay before opening Platform

[Enroll the relay](tailscale.md) as `bot:assistant`. Test a harmless write
and recall directly on the relay using `memory.assistant`, its own protected
credential and port `8444`. Confirm that an unrelated bank is unavailable.
Wait to start any temporary grants until ChatGPT can recall the home marker.

Choose **one** MCP server for the tunnel.

| Server | What the caller selects | When to use it |
| --- | --- | --- |
| Packaged Anvil stdio bridge | A home `alias` or an authorized `grant_id` | The workspace may use the complete authorized MCP catalog |
| Operator-supplied restricted adapter | A named `bank` from a small list | Only selected operations and banks should appear |

For the [packaged bridge](../HINDSIGHT.md#mcp-clients), install Anvil Serving
and Node.js 20 or later on the relay. Verify the installed executable path
with `command -v anvil-serving`. Give the service account read access to its
private raw token file. The stdio launch command is

```sh
anvil-serving mcp serve --controller-url https://router.example.ts.net:8444/v1/memory/mcp --auth-file /protected/assistant.key
```

Use an MCP client to initialize the server, list tools and call
`memory_recall` with `alias` set to `memory.assistant` and a marker query.
A stdio server waits for a protocol client. Running the command by itself
won't print a list of tools.

### Optional restricted adapter

For a connection that shows friendly bank names, the relay operator must
provide a separate reviewed MCP server. This is a deployment-specific
alternative to the packaged command. Check its behavior before publishing it.

1. Offer `memory_recall(bank, query)` and, only where approved,
   `memory_retain(bank, content)`. Map `assistant` to the fixed home
   alias on the server. Reject unknown fields and banks.
2. Keep a protected mapping for borrowed banks with their router grant ID,
   operations and UTC deadline. Resolve the selected name on **each** call.
   Send the [borrowed REST body](access.md#use-a-grant) with the relay's
   own key. Let the router check the live grant.
3. List only currently permitted choices for each tool. Check that an expired
   reference and a write to a recall-only bank both fail even with cached
   discovery. Never silently send a failed request to the home bank.

## 2. Create a workspace-scoped tunnel

Follow the [Secure MCP Tunnels guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
for current permissions. The creator needs **Tunnels Read + Manage**.
The runtime key and plugin creator need **Tunnels Read + Use**.

1. In [Platform → Tunnels](https://platform.openai.com/settings/organization/tunnels),
   verify the organization. Check for an existing dedicated tunnel with the
   right audience. If you need a new one, select **Create tunnel**.

    ![Platform toolbar with Read docs, Download tunnel-client and Create tunnel](../assets/memory/tunnels.jpg)

2. Enter a **Name** such as `assistant-memory` and a **Description** such
   as “Private memory for the research assistant”. Check **Organizations**.

    ![Blank Create tunnel form with required Name and Description fields](../assets/memory/new-tunnel.jpg)

3. Under **ChatGPT workspaces**, search by name or ID. Match the workspace
   you intend to use in ChatGPT. For a personal setup select only your
   personal workspace. Review any additional organization access and client
   network restrictions before creating the tunnel.

    ![ChatGPT workspaces search field for a workspace name or ID](../assets/memory/workspace.jpg)

4. Create the tunnel and record its `tunnel_…` ID privately. Check its row
   for the intended workspace. Select the intended Platform project under
   the same organization and verify the runtime credential's project
   membership and tunnel permissions. A familiar key name is insufficient.

## 3. Start the outbound client on the relay

1. Choose **Download tunnel-client** in Platform or use the official
   [client release](https://github.com/openai/tunnel-client/releases/latest).
   Check the installed syntax with `tunnel-client help quickstart`.
2. Have the service manager supply the restricted Platform credential as
   `CONTROL_PLANE_API_KEY` to the tunnel client. Keep it separate from
   `/protected/assistant.key`. Ensure the MCP child cannot inherit the
   Platform secret. On Linux the example below removes it from the child
   environment with `env -u`.
3. Initialize a named profile once. Replace `TUNNEL_ID` and the sample
   executable path. For the restricted adapter substitute its approved
   stdio launch command after `env -u CONTROL_PLANE_API_KEY`.

    ```sh
    tunnel-client init --sample sample_mcp_stdio_local --profile assistant \
      --tunnel-id TUNNEL_ID \
      --mcp-command "env -u CONTROL_PLANE_API_KEY /usr/local/bin/anvil-serving mcp serve --controller-url https://router.example.ts.net:8444/v1/memory/mcp --auth-file /protected/assistant.key"
    ```

4. Check the profile, then start one client. For persistent use have your
   service manager own this same profile and process.

    ```sh
    tunnel-client doctor --profile assistant --explain
    tunnel-client run --profile assistant
    ```

    **Check** that the client's local `/ui` reports a healthy, ready,
    connected client for this tunnel. Keep it running during setup and use.
    Do not publish the admin interface.

## 4. Add the ChatGPT plugin

1. Switch to the selected ChatGPT workspace. Open
   [Plugins](https://chatgpt.com/plugins), select **+** → **Add custom MCP server**.
   Enter a recognizable name such as **Assistant memory**.
2. Under **Connection**, select **Tunnel**. Select the dedicated tunnel or
   paste the matching tunnel ID. Leave private URLs and credentials out of
   this form.

    ![Add custom MCP server with Tunnel selected beside Server URL and the tunnel ID field](../assets/memory/plugin-tunnel.jpg)

3. Review **Authentication**. **No authentication** means no additional
   user sign-in to the MCP server. Use it only for a deliberately shared
   service identity within the approved audience. The tunnel still
   authenticates to Platform and the relay to Anvil.
4. Review the risk warning and the tools the server can invoke. If you
   accept that scope, select **I understand and want to continue**, then
   **Create as a plugin**.

    ![Authentication selector, acknowledgment checkbox and Create as a plugin button](../assets/memory/plugin-auth.jpg)

## 5. Verify a real tool call

In a fresh chat enable **Assistant memory** and ask the following question
without supplying the answer.

> Use the memory tool to recall the practice project's code from your home
> bank. Show me whether the tool succeeded. Do not write anything.

Inspect the tool invocation. Check the chosen bank or alias and compare
the answer with the marker saved from the relay. A plausible answer
without a tool call proves nothing about the connection. If discovery
succeeds but recall fails, [isolate the failing hop](troubleshooting.md#chatgpt-cannot-reach-the-bank).

**Next step** — [Give the assistant access to a second bank](access.md).
To retire the connection, disable the plugin, stop its dedicated client,
remove the tunnel association and review the bot’s outstanding grants.
Disconnecting the plugin alone leaves those grants in force.
