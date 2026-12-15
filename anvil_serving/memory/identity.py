"""Stable memory subjects for independently verified Connect identities."""
import hashlib
import re


def human_subject(owner_id: str, fence: str) -> str:
    """Bind an account to its router incarnation; generation is checked separately."""
    if (type(owner_id) is not str or not re.fullmatch(r"human:[0-9a-f]{64}", owner_id)
            or type(fence) is not str or not re.fullmatch(r"[0-9a-f]{64}", fence)):
        raise ValueError("invalid Connect identity")
    return "human:" + hashlib.sha256((owner_id + "\0" + fence).encode()).hexdigest()
