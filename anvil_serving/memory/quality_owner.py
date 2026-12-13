"""Run an approved check through a separate device credential on the governed router."""
from hashlib import sha256
from pathlib import Path
import re
from time import monotonic

from .owner_config import _private_file
from .store import StoreError, _decode

_DIRECTORY = Path("/etc/anvil-serving/memory-checks")
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")


def check(store, snapshot, name):
    """Called only after owner admission. Management authority cannot read bank contents."""
    from .quality import QualityError, evaluate
    from .quality_transport import query_factory

    if type(name) is not str or not _NAME.fullmatch(name):
        raise StoreError("invalid check identifier")
    profile_path = _DIRECTORY / (name + ".json")
    suite_path = _DIRECTORY / (name + ".suite.json")
    try:
        profile_bytes = _private_file(profile_path)
        config = _decode(profile_bytes)
        if (type(config) is not dict or set(config) != {"schema", "bank", "origin", "credential", "suite_sha256"}
                or config["schema"] != "anvil-memory-check/v1"
                or type(config["credential"]) is not str or not _NAME.fullmatch(config["credential"])
                or not any(bank.bank_id == config["bank"] and bank.owner_kind == "human" for bank in snapshot.banks)):
            raise ValueError
        raw = _private_file(suite_path)
        if sha256(raw).hexdigest() != config["suite_sha256"]:
            raise ValueError
        suite = _decode(raw)
        if suite["id"] != name:
            raise ValueError
        credential = _DIRECTORY / (config["credential"] + ".key")
        secret = _private_file(credential)
        token = secret.decode("ascii").removesuffix("\n")
        if not re.fullmatch(r"[!-~]{1,8192}", token):
            raise ValueError
        request = query_factory(config["origin"], config["bank"], token)

        def recheck():
            try:
                current = (store.snapshot().revision == snapshot.revision
                           and _private_file(profile_path) == profile_bytes
                           and _private_file(suite_path) == raw
                           and _private_file(credential) == secret)
            except Exception:
                raise QualityError("bank check authority unavailable") from None
            if not current:
                raise QualityError("bank check authority changed")

        def query(operation, question, tokens, remaining):
            deadline = monotonic() + remaining
            recheck()
            available = deadline - monotonic()
            if available <= 0:
                raise TimeoutError
            result = request(operation, question, tokens, available)
            recheck()
            return result

        report = evaluate(suite, query)
        recheck()
        return {**report, "bank": config["bank"]}
    except Exception:
        raise StoreError("approved bank check unavailable") from None
