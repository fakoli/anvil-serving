"""Coordinate synchronous Hindsight writes with the router's inference barriers."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import logging
import threading
import time

from .admission import RouterAdmissionClosed
from .connect_keys import Denied
from .memory import DeferredRejected, DeferredUnavailable
from .memory_outbox import MemoryOutbox


_LOG = logging.getLogger(__name__)


def current_writer(keys, tailscale, intent, policy_reader=None):
    """Recheck the original key and account without storing bearer credentials."""
    key_id = intent["principal_key_id"]
    with keys._connect() as connection:
        connection.execute("BEGIN")
        principal = keys._caller_candidate(connection, key_id, time.time(), snapshot=True)
        connection.execute("COMMIT")
    if principal is None or not principal.allows_path("POST", intent["path"]):
        raise PermissionError
    if principal.owner is not None:
        def check_owner():
            return keys.owner_check is not None and keys.owner_check(*principal.owner) is True

        if not check_owner():
            raise PermissionError
        principal = replace(principal, memory_owner_recheck=check_owner)
    if key_id.startswith("key_ts_"):
        # This is completion of an already authenticated request. Retain the
        # original device binding and match the current requirement at dispatch.
        requirement = tailscale.keys.get(key_id) if tailscale else None
        if requirement is None:
            raise PermissionError
        device_id = None
        if principal.is_bot:
            if policy_reader is None:
                raise PermissionError
            devices = [item.device_id for item in policy_reader.snapshot().bot_bindings
                       if (item.key_id, item.login, item.capability)
                       == (key_id, requirement.login, requirement.capability)]
            if len(devices) != 1 or not devices[0] or devices[0] != intent["verified_device_id"]:
                raise PermissionError
            device_id = devices[0]
        principal = replace(principal, verified_tailscale=requirement, verified_device_id=device_id)
    return principal


class MemoryMaintenance:
    """Use one admission boundary for direct sends, queued sends and transitions."""

    def __init__(self, path, *, ready, owner, writer, deliver):
        self.outbox = MemoryOutbox(path)
        self._ready = ready
        self._owner = owner
        self._writer = writer
        self._deliver = deliver
        self._condition = threading.Condition()
        self._admission_lock = threading.Lock()
        self._active = 0
        self._pauses = 0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._worker = threading.Thread(target=self._run, name="memory-outbox", daemon=True)

    def start(self):
        self._worker.start()

    def close(self):
        self._stop.set()
        self._wake.set()
        if self._worker.is_alive():
            self._worker.join()
        self.outbox.close()

    def status(self):
        with self._condition:
            return {**self.outbox.counts(), "active": self._active,
                    "transitioning": bool(self._pauses)}

    @contextmanager
    def transition(self, timeout=2.0):
        # Freeze new sends *before* changing inference admission. Never wait
        # under an admission/route lock needed by the recursive extraction call.
        with self._condition:
            self._pauses += 1
        try:
            with self._condition:
                if not self._condition.wait_for(lambda: self._active == 0, timeout):
                    raise RuntimeError("memory retains still running")
            yield
        finally:
            with self._condition:
                self._pauses -= 1
            self._wake.set()

    @contextmanager
    def _reserve(self):
        with self._condition:
            allowed = not self._pauses and not self._stop.is_set()
            if allowed:
                self._active += 1
        try:
            yield allowed
        finally:
            if allowed:
                with self._condition:
                    self._active -= 1
                    self._condition.notify_all()

    def _available(self):
        try:
            return not self._owner._closed and self._ready()
        except Exception:
            return False

    @contextmanager
    def guard(self, intent):
        with self._reserve() as allowed:
            bank = intent["bank"]
            # A readmission must not let a newer retain jump a pending enqueue.
            # Never hold this lock across the Hindsight transport.
            with self._admission_lock:
                receipt = None
                if not allowed or self.outbox.has_pending(bank) or not self._available():
                    receipt = self.outbox.enqueue(bank, intent)
                    self._wake.set()
            yield receipt

    def deliver_one(self):
        """Only pending rows can be claimed. Uncertain sends remain in custody."""
        with self._reserve() as allowed:
            if not allowed or not self.outbox.counts()["pending"] or not self._available():
                return False
            permit = self._owner.acquire("memory")
            try:
                with permit.bind(), self.outbox.delivery_lock():
                    entry = self.outbox.claim_next()
                    if entry is None:
                        return False
                    try:
                        if entry.bank != entry.body["bank"]:
                            raise PermissionError
                        principal = self._writer(entry.body)
                    except (PermissionError, Denied):
                        self.outbox.reject_before_send(entry.entry_id)
                        return True
                    except Exception:
                        self.outbox.retry_before_send(entry.entry_id)
                        return True
                    try:
                        result = self._deliver(entry.body, principal)
                    except DeferredUnavailable:
                        self.outbox.retry_before_send(entry.entry_id)
                        return True
                    except DeferredRejected:
                        self.outbox.reject_before_send(entry.entry_id)
                        return True
                    ack = result["result"]
                    if entry.body["kind"] == "grant":
                        confirmed = ack.get("accepted") is True
                    else:
                        confirmed = (ack.get("success") is True and ack.get("bank_id") == entry.bank
                                     and ack.get("async") is False and type(ack.get("items_count")) is int
                                     and ack["items_count"] == 1)
                    if not confirmed:
                        raise ValueError("unconfirmed deferred retain")
                    self.outbox.acknowledge(entry.entry_id)
                    return True
            finally:
                permit.release()

    def _run(self):
        while not self._stop.is_set():
            try:
                if self.deliver_one():
                    continue
            except RouterAdmissionClosed:
                pass
            except Exception:
                # Keep payloads, bank names and identity out of diagnostics.
                _LOG.error("Memory outbox delivery stopped for an unconfirmed request")
            self._wake.wait(5)
            self._wake.clear()
