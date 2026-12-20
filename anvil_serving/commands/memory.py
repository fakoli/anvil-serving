"""Owner-only Anvil Memory command declarations."""
from .family import command_family
from .spec import _handler, _node, _option

_QUEUE = _option("--queue", summary="Absolute private router outbox database path.", value_name="PATH")
_BANK = _option("--bank", summary="Exact bank identifier.", value_name="BANK")
_PRINCIPAL = _option("--principal", summary="Exact principal identifier.", value_name="PRINCIPAL")
_RECEIPT = _option("--receipt", summary="Exact operation receipt identifier.", value_name="ID")
_CONFIRM = _option("--confirm", summary="Confirm the reviewed receipt.", requires_confirmation=True)
_GRANT = _option("--grant", summary="Exact grant identifier.", value_name="ID")
_UNTIL = _option("--until", summary="New absolute ISO 8601 deadline with UTC offset.", value_name="TIMESTAMP")


def _leaf(group, action, summary, options, *, mutate=False):
    return _node(action, summary, options=options,
        handler=_handler("anvil_serving.memory.cli", attribute="dispatch", argv_prefix=(group, action),
                         forward_confirm_flag=mutate),
        mutation_class="mutate" if mutate else "read")


@command_family(category="Anvil Memory")
def commands():
    return _node("memory", "Inspect banks and manage scoped memory access.", docs_anchor="docs/HINDSIGHT.md#owner-commands",
        children=(
            _node("outbox", "Inspect and reconcile uncertain router receipts on the owner.",
                  docs_anchor="docs/HINDSIGHT.md#uncertain-router-receipts", children=(
                _leaf("outbox", "show", "List unresolved send receipts without their content.", (_QUEUE,)),
                _leaf("outbox", "settle", "Preview or confirm one reviewed outcome without sending.", (
                    _QUEUE, _RECEIPT, _option("--proof", summary="Private native outcome attestation.", value_name="PATH"),
                    _option("--proof-sha256", summary="Reviewed attestation digest from preview.", value_name="SHA256"),
                    _CONFIRM), mutate=True),
            )),
            _node("bank", "Inspect and create memory banks and inspect operation receipts.", children=(
                _leaf("bank", "show", "Show bank status or an operation receipt.", (_BANK, _RECEIPT)),
                _leaf("bank", "check", "Check a named set through a governed client.",
                      (_option("--set", summary="Required root-pinned check set identifier.", value_name="ID"),)),
                _leaf("bank", "create", "Create a bank or run an isolated rehearsal.",
                      (_PRINCIPAL, _option("--template", summary="Approved role template proposal identifier.", value_name="ID"),
                       _option("--rehearsal", summary="Installed synthetic rehearsal fixture identifier.", value_name="ID"),
                       _RECEIPT, _CONFIRM), mutate=True),
            )),
            _node("access", "Inspect or change scoped memory access.", children=(
                _leaf("access", "show", "Show access or explain effective access.", (_BANK, _PRINCIPAL)),
                _leaf("access", "grant", "Preview or confirm a scoped grant.", (
                    _BANK, _PRINCIPAL, _option("--for", summary="Temporary duration, such as 2h.", value_name="DURATION"),
                    _option("--permanent", summary="Explicitly grant without an expiry."),
                    _option("--operation", summary="Allowed operation; repeat for multiple operations.", value_name="OP"),
                    _RECEIPT, _CONFIRM), mutate=True),
                _leaf("access", "revoke", "Preview or confirm a grant revocation.", (
                    _GRANT, _RECEIPT, _CONFIRM), mutate=True),
                _leaf("access", "extend", "Review or extend one active temporary grant.", (
                    _GRANT, _UNTIL, _RECEIPT, _CONFIRM), mutate=True),
            )),
            _node("notes", "Publish or transfer a reviewed selection.", children=(
                _leaf("notes", "transfer", "Preview or confirm a reviewed transfer plan.", (
                    _option("--retire-copy", summary="Preview reversible source retirement for a verified copy receipt.", value_name="ID"),
                    _option("--plan", summary="Installed owner-approved transfer plan identifier.", value_name="ID"),
                    _RECEIPT, _CONFIRM), mutate=True),
                _leaf("notes", "publish", "Review or authorize a pinned publication recipe.", (
                    _option("--recipe", summary="Name of an installed recipe.", value_name="ID"),
                    _option("--disable", summary="Withdraw the owner authorization."),
                    _RECEIPT, _CONFIRM), mutate=True),
            )),
        ))
