# Enroll a bot through Tailscale

Start with a [working owner installation](hindsight.md#prepare-the-owner-and-gateway).
You’ll give one device a home bank and test it before sharing anything.
For ChatGPT, perform the same enrollment on the **relay** that runs the
tunnel client. Never give a second bot a copy of the first bot’s key.

## 1. Identify both ends

On the bot device and again on the router host, check the signed-in account,
machine and tailnet address. On the router host also inspect existing Serve
listeners.

```sh
tailscale status
tailscale ip -4
tailscale serve status
```

Use the exact user login for the **source** node. A tagged machine has no
user login and cannot satisfy this example. Verify the device in the
Tailscale admin console. Record the router's HTTPS name and an unused port.
Confirm HTTPS is enabled on the tailnet.

| Value to replace | Device bot | ChatGPT relay |
| --- | --- | --- |
| Source | `100.64.0.11` | `100.64.0.12` |
| Destination | `100.64.0.10:8443` | `100.64.0.10:8444` |
| Application capability | `example.test/cap/reader-memory` | `example.test/cap/assistant-memory` |

Use a capability namespace under a domain you control. The same user might
own several devices. Selecting that user alone would include the other devices.

## 2. Give the device one app capability

1. Open the [Tailscale policy editor](https://login.tailscale.com/admin/acls/file).
   Select **Access controls** → **JSON editor**. Save a private copy of
   the current policy for comparison.

    ![Access controls menu with Policies, Tests, Definitions and JSON editor](../assets/memory/access-controls.jpg)

2. In the existing `grants` array, add the **one object** for the device
   you’re enrolling. The following fragment shows both eventual entries
   together. Keep all unrelated entries, tests and definitions. Avoid a
   duplicate `grants` property.

    ```json
    {
      "grants": [
        {
          "src": ["100.64.0.11"],
          "dst": ["100.64.0.10"],
          "app": { "example.test/cap/reader-memory": [{}] }
        },
        {
          "src": ["100.64.0.12"],
          "dst": ["100.64.0.10"],
          "app": { "example.test/cap/assistant-memory": [{}] }
        }
      ]
    }
    ```

3. Check [network grants](https://tailscale.com/docs/reference/syntax/grants)
   separately. If TCP access to the listener is missing, add just the
   matching network grant. For the relay substitute `100.64.0.12` and
   `tcp:8444`. Review existing broader rules, since grants are additive.

    ```json
    {"src":["100.64.0.11"],"dst":["100.64.0.10"],"ip":["tcp:8443"]}
    ```

4. Run the policy tests and review the diff. Check the source, destination
   and single empty parameter object `[{}]`. Ensure no other device gets the
   capability. Select **Save**. Use **Discard changes** if the diff is wrong.

    ![Save and Discard changes in the policy editor before any edits](../assets/memory/policy-save.jpg)

    Reopen the editor to verify the saved rule. Successful policy validation
    still leaves the router key and home bank to configure.

## 3. Prepare the key and route

On the Linux management host, have the installer prepare a new key in an
existing root-owned directory with mode `0700`. For an existing enrollment,
inspect it first and skip key creation. A new key changes the binding.

```sh
sudo anvil-serving router keys prepare-tailscale --out /etc/anvil-serving/keys/reader.key
```

Record the returned **key ID**. The key should still be inactive. Keep
the file root-owned, mode `0600`. In private router configuration, substitute
that ID in **both** places below. Merge the table into the existing server
configuration. For a second bot add a key entry and route, reusing the socket.

```toml
[server.tailscale]
socket = "/run/router-serve/ingress.sock"

[server.tailscale.keys.key_ts_0123456789abcdef]
category = "bot"
login = "operator@example.test"
capability = "example.test/cap/reader-memory"

[[router.memory_routes]]
alias = "memory.reader"
principal = "key_ts_0123456789abcdef"
backend = "hindsight"
bank = "reader"
base_url = "http://127.0.0.1:8888"
auth_env = "HINDSIGHT_GATEWAY_TOKEN"
timeout = 120
```

Use the same private Hindsight origin and credential reference as the
other governed routes. This example assumes the protected API is on the
router’s loopback interface. Supply the credential through managed secret
storage. Keep the regular authenticated TCP listener for Connect and
existing clients.

Mount a dedicated directory owned by the router UID, mode `0700`, writable
at `/run/router-serve`. The example host path is `/var/lib/anvil/router-serve`.
Deploy the reviewed configuration through the
[router maintenance procedure](../cli/router-maintenance-console.md).
Check the applied config, socket and existing client health before proceeding.

## 4. Forward only the verified identity

On the Linux router, use a current stable [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)
release from the vendor. Check the client and daemon versions and the
[Serve options](https://tailscale.com/docs/reference/tailscale-cli/serve).

```sh
tailscale version --daemon
tailscale serve --help
```

The [Tailscale changelog](https://tailscale.com/changelog) records the
per-request capability and Unix socket security fixes in v1.104.4.
App capability support alone (introduced in v1.92) is insufficient.
Use a supported release containing those fixes and subsequent security
updates. For example, v1.106.6 on Linux supports both
`--accept-app-caps` and `unix:` targets. If either is missing, stop and
update through your normal package process. No custom build is needed.

Use only the command for the selected listener.

**Device bot**

```sh
sudo tailscale serve --bg --https=8443 --accept-app-caps=example.test/cap/reader-memory unix:/var/lib/anvil/router-serve/ingress.sock
```

**ChatGPT relay**

```sh
sudo tailscale serve --bg --https=8444 --accept-app-caps=example.test/cap/assistant-memory unix:/var/lib/anvil/router-serve/ingress.sock
```

Check `tailscale serve status` for the expected HTTPS port and host-side
socket. Compare with step 1. Leave other listeners in place. Keep this
tailnet-only. The router accepts identity only from the root Serve process
on that socket. Never forward caller-supplied identity headers or enable
public Funnel access.

## 5. Register the profile and create the bank

The installer adds a profile to root-owned `/etc/anvil-serving/memory-enrollment.json`
(mode `0600`). Preserve other profiles. Supply your own reviewed absolute
paths. For the relay change `reader` to `assistant` throughout, use its
own key and capability, and set its device address to `100.64.0.12`.

```json
{
  "schema": "anvil-memory-enrollment/v1",
  "profiles": [{
    "kind": "bot",
    "principal": "bot:reader",
    "bank": "reader",
    "device_id": "100.64.0.11",
    "program": "/usr/local/libexec/anvil/protected-bank.py",
    "key_file": "/etc/anvil-serving/keys/reader.key",
    "operations": ["recall", "retain"]
  }]
}
```

- `device_id` is the canonical source address reported by Serve. If Serve
  sees IPv6, review that address and the matching policy. A machine name
  or stable node ID will fail.
- `program` is the backend owner’s trusted, root-owned Python provisioner.
  It must verify the binding, creation journal and effective blocking policy
  on readback. Follow the [provisioner contract](../HINDSIGHT.md#bot-enrollment).
  A program that simply returns success defeats the protection.

From the serving owner’s direct login, preview the enrollment.

```sh
sudo anvil-serving memory bank create --principal bot:reader
```

Check the subject, bank, allowed operations, readers and protection. If
anything differs, stop. Within five minutes replace `RECEIPT` with this
preview's private receipt and confirm once.

```sh
sudo anvil-serving memory bank create --confirm --receipt RECEIPT
sudo anvil-serving memory bank show --bank reader
```

Look for a verified binding and protected bank. This flow provisions the
bank and activates the scoped key together. Skip separate key creation and
legacy enrollment. If interrupted, use
`sudo anvil-serving memory bank show --receipt RECEIPT` before retrying.

## 6. Test from the intended device

Use protected provisioning to install only this bot’s key on its node.
For the curl example, have the secret manager render a private, mode `0600`
file at `/protected/reader.header` containing a single `Authorization: Bearer`
header with the key after a space. Keep the raw key file separate for MCP.
Use a unique, harmless marker in place of `orchid-741`.

```sh
curl --fail --silent --show-error --header @/protected/reader.header \
  --json '{"alias":"memory.reader","operation":"retain","arguments":{"content":"The practice project has the code orchid-741."}}' \
  https://router.example.ts.net:8443/v1/memory
```

Check the application result for acceptance. After processing, start a fresh
request that omits the answer.

```sh
curl --fail --silent --show-error --header @/protected/reader.header \
  --json '{"alias":"memory.reader","operation":"recall","arguments":{"query":"What code does the practice project use?"}}' \
  https://router.example.ts.net:8443/v1/memory
```

Expect the marker in the returned facts. Use an independent authorized
reader to check attribution. Confirm the same request **without** the
header is refused. Use an approved negative-test fixture to verify a second
device cannot use the binding. Keep the production key on its own device.
Recheck Connect and the existing fleet reader.

**Next step** — [Connect ChatGPT](chatgpt.md) after enrolling the relay,
or [share a bank](access.md) with an existing principal.
