# Set up Hindsight for Anvil Memory

Give a bot a private notebook, then let another assistant consult it for a
limited time. At the end you’ll remove that access and check that both bots
can still use their own notebooks. Hindsight calls each notebook a **bank**.

## Choose your starting point

| What you already have | Where to start |
| --- | --- |
| A local model and a Linux host | [Try Hindsight locally](#try-hindsight-locally) |
| A running Hindsight API | [Prepare the owner and gateway](#prepare-the-owner-and-gateway) |
| An installed Anvil Memory owner | [Enroll a bot through Tailscale](tailscale.md) |
| An enrolled relay for a cloud assistant | [Connect ChatGPT](chatgpt.md) |
| Working clients with separate home banks | [Share a bank and withdraw access](access.md) |
| An unexpected result | [Find the failing step](troubleshooting.md) |

Two examples run through this manual. Replace every sample address, login,
domain, path, ID and port with the values from your installation.

| | Device bot | ChatGPT bot |
| --- | --- | --- |
| Runs on | A signed-in tailnet device | A dedicated relay on the tailnet |
| Subject in owner commands | `bot:reader` | `bot:assistant` |
| Home alias → bank | `memory.reader` → `reader` | `memory.assistant` → `assistant` |
| Client address | `100.64.0.11` | `100.64.0.12` |
| Router HTTPS port | `8443` | `8444` |

Both reach `router.example.ts.net` (`100.64.0.10`). The router checks each
client's credentials and selects a bank. Only the router and trusted services
talk to the private Hindsight API. ChatGPT reaches the relay through an
outbound tunnel. The relay supplies its own device identity.

!!! warning "What leaves the machine"
    A local Hindsight deployment can process memories using local models.
    A cloud assistant still receives the text its tools return. Use invented
    test data throughout setup. A grant covers a whole bank.

## Try Hindsight locally

Skip this exercise on a managed deployment. For a fresh lab use a disposable
Linux account with Python 3.12, a free loopback port and an already qualified
local model endpoint. Work in an empty directory with no inherited provider
keys or project environment files.

1. Create an isolated environment. This example pins the API package for
   the exercise. Check the [installation guide](https://hindsight.ai/oss/developer/installation)
   before choosing a release for a persistent service.

    ```sh
    python3.12 -m venv .venv-hindsight
    .venv-hindsight/bin/python -m pip install 'hindsight-api==1.2.1'
    ```

2. Point extraction at your local OpenAI-compatible endpoint. The sample
   assumes your router already serves `llm.primary` on port 8000 locally.
   Verify the alias supports structured JSON responses. Have the lab’s
   secret manager supply `HINDSIGHT_API_LLM_API_KEY` with a scoped **local**
   model credential. The provider setting selects the protocol.

    ```sh
    export HINDSIGHT_API_LLM_PROVIDER=openai
    export HINDSIGHT_API_LLM_BASE_URL=http://127.0.0.1:8000/v1
    export HINDSIGHT_API_LLM_MODEL=llm.primary
    ```

    Check the [model settings](https://hindsight.ai/oss/developer/configuration)
    for embeddings, reranking and any per-operation overrides. Select local
    providers throughout for local processing. First use may download weights.

3. Start the lab API in the foreground. In another terminal on that host,
   run the second command.

    ```sh
    .venv-hindsight/bin/hindsight-api --host 127.0.0.1 --port 8888
    ```

    ```sh
    curl --fail --silent --show-error http://127.0.0.1:8888/health
    ```

    **Check** that the health request succeeds. This proves reachability.
    Extraction still needs a write and a separate recall. Use Ctrl+C in the
    first terminal to stop the lab API. Keep this instance off the network.

## Prepare the owner and gateway

The [Hindsight services](https://hindsight.ai/oss/developer/services) supply the
API and an optional web control plane. The Anvil installer must supply the
following integration. A standalone Hindsight install cannot issue Anvil
grants. Stop here if your installation lacks a protected bank provisioner.

1. **Backend operator.** Deploy the approved API with persistent database
   storage, private authenticated access and backups. Verify restore in
   isolation, including replay of acknowledged writes and protected bank
   creation. Require sensitive-data blocking on new banks and check the
   effective policy after creation. Keep the backend service credential out
   of clients. Loopback addresses work only within the same network namespace.

2. **Installer.** Initialize the [governed policy and witness](../HINDSIGHT.md#governed-connect-accounts)
   once. The witness records the current policy generation independently of
   backups. Give the router read-only mounts of both root-owned directories.
   Keep the witness outside the restore set and management receipts private.
   Add this section to the private router configuration, using the actual
   reader group ID. Preserve existing `memory.user` and `memory.imported` routes.

    ```toml
    [router.memory_policy]
    directory = "/run/anvil-memory/policy"
    witness_directory = "/run/anvil-memory/witness"
    reader_gid = 2000
    ```

3. **Installer.** Install `/etc/anvil-serving/memory.json` as root, mode
   `0600`. Use schema `anvil-memory-owner/v1`. The installation supplies
   `owner_uid`, `machine_sha256` (SHA-256 of the trimmed machine ID),
   `reader_gid`, private `origin`, `auth_file` and the shared `policy`
   object. Keep the service key in the serving owner's protected file.
   Follow the [installation prerequisites](../cli/memory.md#installation-prerequisites)
   for the enrollment profiles, Connect and host networking requirements.

4. **Serving owner.** Sign in directly to the Linux management host as
   the installed owner. Run these commands from that login.

    ```sh
    anvil-serving --version
    anvil-serving router status --json
    sudo anvil-serving memory bank show
    ```

    **Check** that the intended router is serving and owner inspection
    returns inventory, including the banks you expect. Resolve any hold
    before granting access. A root shell or a Connect role cannot replace
    the installed login.

## Check Connect separately

If your deployment includes the admin console, sign in to Anvil Connect
with an authorized administrator account. Open **Hindsight Control Plane**.
Check that the console loads without opening any private records.

![Anvil Connect tile labeled Hindsight Control Plane with an ADMIN badge](../assets/memory/connect.jpg)

The console and a bot use different access paths. A working console proves
neither bot authentication nor access to a particular bank. If the tile
fails, [check the console separately](troubleshooting.md#connect-cannot-open-hindsight).

**Next step** — [Bind the first device and create its protected bank](tailscale.md).
