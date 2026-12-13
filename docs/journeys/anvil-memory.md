# Anvil Memory

Use the management host to inspect a bank, decide whether a person or
bot needs access and check what remains when a grant ends.

<!-- product-journey:anvil-memory -->

## Check a temporary grant

Preview the bank, principal, allowed operations and UTC deadline. Confirm the
exact receipt, then check the same principal with `memory access show`.
After expiry or revocation, verify the grant disappears from tool discovery
and a previously valid call is denied. Check overlapping grants separately.
The owner commands do not read memory content or change the fixed fleet
import path.

See [bank health and permissions](../HINDSIGHT.md#owner-commands) for the
commands and installation requirements.
