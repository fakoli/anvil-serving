"""Trusted router identity projection into the memory policy contract."""
from ..memory.identity import human_subject
from ..memory.policy import Principal as MemoryPrincipal
from .keys import Principal
from .tailscale import Requirement


class OwnerCheckBusy(Exception):
    """The bounded Connect identity check cannot currently be admitted."""


def actor(snapshot, principal):
    return actor_with_bot_home(snapshot, principal)[0]


def actor_with_bot_home(snapshot, principal) -> tuple[MemoryPrincipal, str | None]:
    """Resolve the writer's home from the same verified binding as the policy actor."""
    if not isinstance(principal, Principal):
        raise PermissionError("authenticated principal required")
    if principal.category == "human" and principal.owner is not None:
        if not callable(principal.memory_owner_recheck) or principal.memory_owner_recheck() is not True:
            raise PermissionError("Connect account identity unavailable")
        subject = human_subject(principal.owner[0], principal.owner[2])
        return MemoryPrincipal(subject, "human", True), None
    requirement = principal.verified_tailscale
    if (principal.category != "bot" or not principal.key_id.startswith("key_ts_")
            or not isinstance(requirement, Requirement) or requirement.category != "bot"
            or not requirement.login or not requirement.capability or not principal.verified_device_id):
        raise PermissionError("verified bot binding required")
    bindings = [binding for binding in snapshot.bot_bindings
                if (binding.key_id, binding.login, binding.device_id, binding.capability)
                == (principal.key_id, requirement.login, principal.verified_device_id, requirement.capability)]
    if len(bindings) != 1:
        raise PermissionError("verified bot binding unavailable")
    binding = bindings[0]
    bot = MemoryPrincipal(binding.subject, "bot", True, principal.key_id, requirement.login,
                          principal.verified_device_id, requirement.capability, True)
    return bot, binding.home_bank
