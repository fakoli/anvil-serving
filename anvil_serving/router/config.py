"""Router/tier config schema + loader (stdlib-only).

Loads the ``[router]`` block of an anvil-serving TOML config into a frozen,
validated :class:`RouterConfig`. Every tier names an env-var for its auth
secret (``auth_env``); the secret literal is never stored here and is never
read at load time, so a config can be loaded with no secrets present.

Also loads the optional top-level ``[server]`` table (:func:`load_server_config`
-> :class:`ServerConfig`) — front-door token auth (ADR-0004). Same contract:
``[server].auth_env`` names an env var, never a secret literal; absent means
auth is off.
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import posixpath
import re
import stat
import sys
import tomllib
import urllib.parse
import unicodedata
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any, Mapping, Optional, Union
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .identity import WebUIProfile
    from .tailscale import ServePolicy


# Tier dialect + privacy enums as NAMED constants, defined once here so the bare
# string literals don't scatter across the router (backends, serve, policy). The
# VALID_* sets stay the validation source of truth, now built from these names.
DIALECT_OPENAI = "openai"
DIALECT_ANTHROPIC = "anthropic"
VALID_DIALECTS = {DIALECT_OPENAI, DIALECT_ANTHROPIC}

PRIVACY_LOCAL = "local"
VALID_PRIVACY = {PRIVACY_LOCAL}

METADATA_CONFIGURED = "configured"
# flexibility:T023 — tier ``max_concurrency = "auto"``: derive the tier's
# dispatch ceiling from the serving engine's own declared concurrency
# (bounded ``/get_server_info`` / ``/server_info`` adapter) instead of a
# hand-maintained integer. See ``serve._AutoConcurrencyGate``.
MAX_CONCURRENCY_AUTO = "auto"
METADATA_UPSTREAM = "upstream"
VALID_METADATA_SOURCES = {METADATA_CONFIGURED, METADATA_UPSTREAM}

CONTEXT_ADMISSION_ESTIMATE = "estimate"
CONTEXT_ADMISSION_UPSTREAM = "upstream"
VALID_CONTEXT_ADMISSION = {
    CONTEXT_ADMISSION_ESTIMATE,
    CONTEXT_ADMISSION_UPSTREAM,
}

PREFILL_ON_ERROR_DECODE_LOCAL = "decode_local"
PREFILL_ON_ERROR_FAIL_CLOSED = "fail_closed"
VALID_PREFILL_ON_ERROR = {
    PREFILL_ON_ERROR_DECODE_LOCAL,
    PREFILL_ON_ERROR_FAIL_CLOSED,
}

# Purpose-model kinds (ADR-0017 §7 / gpu-reservations:T010): non-chat inference
# surfaces the front door routes by MODEL NAME (never through the chat
# intent/policy pipeline). Each kind maps to exactly one front-door endpoint.
PURPOSE_EMBEDDING = "embedding"
PURPOSE_RERANK = "rerank"
VALID_PURPOSE_KINDS = {PURPOSE_EMBEDDING, PURPOSE_RERANK}

# Audio gateway route purposes.  These routes are deliberately separate from
# both chat tiers and purpose models: they normalize a configured, operator-
# owned STT/TTS serve behind the router's authenticated /v1/audio/* surface.
AUDIO_STT = "stt"
AUDIO_TTS = "tts"
VALID_AUDIO_PURPOSES = {AUDIO_STT, AUDIO_TTS}

# An auth reference must be an ENV-VAR NAME, not a secret literal.
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# Some credential literals are all-caps alphanumeric and so also fit the env-name
# charset (e.g. an AWS access key id ``AKIA…`` / ``ASIA…``). Reject those shapes
# explicitly as defense-in-depth so a pasted key id can't masquerade as a name.
_SECRET_SHAPED_RE = re.compile(r"^(AKIA|ASIA)[0-9A-Z]{16}$")


def _validate_auth_env(value: object, label: str, *, detailed: bool = True) -> None:
    """Raise :class:`ConfigError` unless ``value`` is a plausible env-var NAME.

    Shared by every ``auth_env`` field ([server], tier, purpose model, audio
    route): it must match the env-var name shape and must not itself look like
    a credential literal — never the secret, only a reference to where it
    lives. ``label`` identifies the field in the error message (e.g.
    ``"tier 'primary': auth_env"``); ``detailed`` toggles the longer
    "store a secret reference..." guidance some call sites include and others
    keep terse.
    """
    if not isinstance(value, str) or not _ENV_NAME_RE.fullmatch(value):
        suffix = "; store a secret reference, never the secret itself" if detailed else ""
        raise ConfigError(
            f"{label} must name an ENV VAR matching ^[A-Z][A-Z0-9_]*$ "
            f"(got {value!r}){suffix}"
        )
    if _SECRET_SHAPED_RE.fullmatch(value):
        suffix = "; store the env-var NAME, never the secret" if detailed else ""
        raise ConfigError(
            f"{label} {value!r} is shaped like a credential literal, "
            f"not an env-var name{suffix}"
        )


# Keep optional per-audio-route limits no larger than the front door's default
# body cap without importing front_door (which imports this module).
_MAX_AUDIO_GATEWAY_BYTES = 32 * 1024 * 1024

# Exact-byte managed router snapshots are deliberately no larger than the
# topology documents they join.  Readers use one overflow byte so an attacker
# cannot force an unbounded allocation before this limit is enforced.
MAX_ROUTER_CONFIG_BYTES = 1024 * 1024
MAX_ROUTE_IDENTITY_BYTES = 4096

_REQUIRED_TIER_KEYS = (
    "id",
    "dialect",
    "privacy",
    "tool_support",
    "auth_env",
)
_TIER_KEYS = frozenset({
    *_REQUIRED_TIER_KEYS,
    "base_url",
    "context_limit",
    "model",
    "extra_body",
    "extra_body_defaults",
    "strip_reasoning_history",
    "engine",
    "quantization",
    "params",
    "timeout",
    "max_concurrency",
    "max_output_tokens",
    "health_path",
    "model_identity",
    "metadata_source",
    "context_admission",
    "replicas",
    "replica_identity",
    "replica_strategy",
    "prefill_offload",
    "thinking_budget_field",
})
_ROUTER_KEYS = frozenset({
    "tiers",
    "model_routes",
    "unavailable_redirects",
    "exhaustion_status",
    "relay_timeout",
    "availability_probe_interval",
    "availability_probe_timeout",
    "availability_probe_max_bytes",
    "purpose_models",
    "audio_routes",
    "audio_max_input_bytes",
    "audio_max_output_bytes",
    "audio_max_text_chars",
    "audio_max_concurrency",
    "memory_routes",
    "memory_policy",
    "realtime_routes",
    "realtime_max_concurrency",
})
_REALTIME_ROUTE_KEYS = frozenset({"id", "base_url", "auth_env", "health_path", "default"})
_MEMORY_ROUTE_KEYS = frozenset({
    "alias", "principal", "backend", "bank", "base_url", "auth_env", "timeout", "access_file",
})
_MEMORY_POLICY_KEYS = frozenset({"directory", "witness_directory", "reader_gid", "workflow_directory", "bot_workflows"})
_MEMORY_ALIAS_RE = re.compile(r"^[a-z][a-z0-9._-]{0,127}$")


def _reject_unknown_keys(
    raw: Mapping[str, object], allowed: frozenset[str], label: str
) -> None:
    """Reject stale or misspelled schema fields instead of silently ignoring them."""
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ConfigError(
            f"{label} contains unknown field(s): {', '.join(unknown)}"
        )


def normalize_model_alias(value: str) -> str:
    """Return the wire-normalized spelling of a configured capability alias.

    The vocabulary is closed: the normalized result must be a key in
    ``RouterConfig.model_routes`` to be servable.
    """
    return str(value).strip().lower()


class ConfigError(ValueError):
    """Raised for any router-config validation failure."""


_REPLICA_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_QUALIFICATION_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_REVISION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_REPLICA_MEMBER_KEYS = frozenset(
    {"id", "base_url", "host_id", "resource_id", "qualification_ref", "max_concurrency"}
)
_REPLICA_IDENTITY_KEYS = frozenset(
    {"model_revision", "engine_version", "image_digest", "config_fingerprint"}
)
_PREFILL_OFFLOAD_KEYS = frozenset({
    "base_url",
    "enabled",
    "header",
    "header_value",
    "confirm_header",
    "min_body_bytes",
    "timeout",
    "on_error",
    "auth_env",
})
_HTTP_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_RESERVED_PREFILL_HEADERS = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "te",
    "trailer",
    "upgrade",
    "keep-alive",
    "proxy-connection",
    "content-type",
    "authorization",
    "x-api-key",
    "anthropic-version",
    "x-request-id",
})


@dataclass(frozen=True)
class PrefillOffloadConfig:
    """Optional engine-agnostic prefill-offload contract for one direct tier."""

    base_url: str
    header: str
    header_value: str = "true"
    confirm_header: Optional[str] = None
    min_body_bytes: int = 8192
    timeout: Optional[float] = None
    on_error: str = PREFILL_ON_ERROR_DECODE_LOCAL
    auth_env: Optional[str] = None
    # Keep the declared endpoint intact while allowing a live route revision to
    # bypass all prefill-only work. Omitting this field preserves legacy
    # configurations' enabled behavior. Kept last for positional compatibility.
    enabled: bool = True


@dataclass(frozen=True)
class ReplicaMember:
    """One explicit, same-host endpoint in a logical replica tier."""

    id: str
    base_url: str
    host_id: str
    resource_id: str
    qualification_ref: str
    max_concurrency: Optional[int] = None


@dataclass(frozen=True)
class ReplicaIdentity:
    """Shared declared deployment provenance for an equivalent replica set."""

    model_revision: str
    engine_version: str
    image_digest: str
    config_fingerprint: str


@dataclass(frozen=True)
class Tier:
    """A single serving endpoint the router may route to."""

    id: str
    base_url: str
    dialect: str
    context_limit: int
    privacy: str
    tool_support: bool
    auth_env: str  # NAME of the env var holding the secret, never the secret
    model: Optional[str] = None  # concrete provider model id (e.g. "claude-opus-4-20250514")
    # ``configured`` keeps ``model`` and ``context_limit`` authoritative in
    # router TOML. ``upstream`` delegates both values to the inference
    # service's bounded runtime metadata and keeps this dataclass's zero/None
    # placeholders out of admission and public discovery.
    metadata_source: str = METADATA_CONFIGURED
    # ``estimate`` keeps the router's stdlib-only conservative token estimate
    # as the text context gate. ``upstream`` is an explicit opt-in for an
    # exact-identity local inference service whose own tokenizer enforces the
    # declared context window. The selected tier remains the only target; this
    # never permits fallback or substitution.
    context_admission: str = CONTEXT_ADMISSION_ESTIMATE
    # Optional inline-table of extra JSON-serialisable keys merged verbatim into the
    # upstream request body (genericity:T003) -- e.g. a local vLLM/SGLang server's
    # `chat_template_kwargs: {enable_thinking: false}` to defend against the
    # thinking-budget-starvation gotcha (CLAUDE.md gotcha #6/#9). Never overrides the
    # keys the router itself sets (model/messages/stream/...); it is applied via
    # ``body.update(extra_body)`` in backends/relay.py, so a key here CAN clobber a
    # router-set key if the operator explicitly configures it that way -- that is
    # intentional passthrough, not a bug. Kept ``hash=False`` because a dict is
    # unhashable; Tier is never used as a dict/set key.
    extra_body: Optional[Mapping[str, Any]] = field(default=None, hash=False)
    # Like ``extra_body`` but applied as a DEFAULT the request can override (via
    # ``body.setdefault``, not ``update``): e.g. a tier's ``reasoning_effort`` becomes a
    # default a caller can dial per request. A key present in BOTH -> ``extra_body`` (the
    # hard override) still wins. ``hash=False`` for the same reason as ``extra_body``.
    extra_body_defaults: Optional[Mapping[str, Any]] = field(default=None, hash=False)
    # Explicit history policy for qualified OpenAI-compatible endpoints.
    strip_reasoning_history: bool = False
    # ---- flexibility:T007 — additive, default-unset descriptive/tuning fields ----
    # None of these is REQUIRED (none appears in ``_REQUIRED_TIER_KEYS``); every
    # existing config parses unchanged with all four reading as ``None``.
    #
    # ``engine`` / ``quantization``: free-form descriptive labels for the serving
    # backend behind this tier (e.g. ``"vllm"``/``"sglang"``, ``"nvfp4"``/``"awq"``).
    # Advisory metadata only — the router does not route on them today; they document
    # what a tier is and give future tooling (fingerprinting, dashboards) a home.
    engine: Optional[str] = None
    quantization: Optional[str] = None
    # ``params``: an inline-table of arbitrary JSON-serialisable tuning knobs for
    # this tier. Distinct from ``extra_body`` (which is merged into the UPSTREAM
    # request body): ``params`` is descriptive tier metadata, NOT forwarded to the
    # provider. Kept ``hash=False`` for the same reason as ``extra_body`` above (a
    # dict is unhashable; Tier is never used as a dict/set key).
    params: Optional[Mapping[str, Any]] = field(default=None, hash=False)
    # ``timeout``: per-tier transport timeout in seconds. When set it OVERRIDES the
    # global ``RouterConfig.relay_timeout`` for THIS tier's backend (threaded
    # through ``serve.build_backends``); absent -> the tier uses the global default.
    timeout: Optional[float] = None
    # ---- flexibility:T009 (ADR-0010 Phase 3) — optional per-tier concurrency cap --
    # ``max_concurrency``: the maximum number of requests DISPATCHED to this tier
    # that may be in flight at once, enforced by a per-tier stdlib
    # ``threading.BoundedSemaphore`` around that tier's backend in
    # ``serve.RoutingBackend``. Absent -> None -> NO per-tier cap: only the
    # process-global front-door limiter applies, exactly as today. Sized (from
    # ``benchmark``) for a low-throughput specialized-engine tier that must not be
    # hit by more than N simultaneous requests; every OTHER tier is unaffected —
    # its dispatch stays bounded only by the global limiter. Additive and
    # default-unset (NOT in ``_REQUIRED_TIER_KEYS``), so existing configs parse
    # unchanged with it reading as ``None``.
    max_concurrency: Optional[Union[int, str]] = None
    # Exact string "auto" (``MAX_CONCURRENCY_AUTO``) derives the ceiling from
    # the engine's declared concurrency at runtime; integers cap directly.
    # Replica members are integer-only ("auto" is rejected at parse time).
    # Optional per-tier completion ceiling. Requests above this value are
    # clamped before relay and receive client-visible warning headers. Absent
    # preserves caller/upstream behavior. This is a runtime safety envelope,
    # distinct from the full input+output ``context_limit``.
    max_output_tokens: Optional[int] = None
    # Optional readiness path on the same scheme/authority as ``base_url``.
    # When set on a local tier, the router probes it before dispatch and keeps
    # an unavailable container out of the candidate pool. Absent preserves the
    # pre-readiness behavior with no additional network call.
    health_path: Optional[str] = None
    # Opt-in exact identity readiness for promotion-managed local tiers.  The
    # expected name is the existing ``model`` field, keeping one source of truth.
    model_identity: bool = False
    # Direct tiers keep their configured base URL. Replica tiers use the empty
    # internal sentinel; later runtime construction must derive a member view
    # before any URL builder sees the tier.
    replicas: tuple[ReplicaMember, ...] = ()
    replica_identity: Optional[ReplicaIdentity] = None
    replica_strategy: str = "round_robin"
    prefill_offload: Optional[PrefillOffloadConfig] = None
    # Optional opt-in spelling translation for a fixed local OpenAI relay tier.
    # Only the literal "thinking_token_budget" is supported; absent preserves
    # legacy passthrough behavior. Kept last for positional compatibility.
    thinking_budget_field: Optional[str] = None


@dataclass(frozen=True)
class PurposeModel:
    """One purpose-model serve the front door routes by MODEL NAME (T010).

    ADR-0017 §7: embedding/reranker serves are ordinary ``[[serve]]`` entries;
    the front door grows ``/v1/embeddings`` (and ``/v1/rerank``) and routes them
    by the request's ``model`` field. A purpose model is deliberately NOT a
    :class:`Tier`: it never enters the chat intent/policy/fallback pipeline, has
    no work-class quality profile, and an unknown model name is a clean caller
    error — never a fallthrough to chat routing.

    ``auth_env`` follows the tier contract: it names an ENV VAR (never the
    secret) and is OPTIONAL — local vLLM/SGLang pooling serves usually need no
    auth. ``model`` is the serve's ``--served-model-name`` — the exact string
    callers send in the request ``model`` field.
    """

    id: str
    kind: str  # "embedding" | "rerank" (VALID_PURPOSE_KINDS)
    model: str  # served-model-name; the routing key for this surface
    base_url: str  # OpenAI-style base, e.g. "http://127.0.0.1:30005/v1"
    auth_env: Optional[str] = None  # NAME of the env var holding the secret
    timeout: Optional[float] = None  # per-model transport timeout override


@dataclass(frozen=True)
class AudioRoute:
    """One topology-owned Anvil Voice audio serve behind the Capability Gateway.

    Audio routes never enter the quality-profile chat pipeline and never have
    provider fallback.  ``purpose`` selects the fixed request/response
    normalization (multipart STT or raw-PCM TTS), while ``id`` permits an
    explicit operator-selected route without disclosing a host to callers.
    ``source_sample_rate`` is required for TTS because its raw PCM response has
    no self-describing container.
    """

    id: str
    purpose: str  # "stt" | "tts" (VALID_AUDIO_PURPOSES)
    model: str  # concrete upstream model name; never caller-selected
    base_url: str  # upstream OpenAI-style base, e.g. http://host.docker.internal:30010/v1
    source_sample_rate: Optional[int] = None  # required for TTS raw PCM16
    timeout: Optional[float] = None
    auth_env: Optional[str] = None  # optional upstream bearer env-var name
    default: bool = False


@dataclass(frozen=True)
class RealtimeRoute:
    """One operator-owned Realtime WebSocket upstream behind ``/v1/realtime``.

    The router authenticates the caller, then opens the upstream upgrade with
    only this route's credential and relays the socket.  Callers select a route
    id or take the single default; they never supply an upstream address.
    """

    id: str
    base_url: str  # upstream base, e.g. http://100.64.0.20:8765/v1 -> GET /v1/realtime
    auth_env: Optional[str] = None  # NAME of the env var holding the upstream bearer token
    health_path: str = "/healthz"  # token-free readiness path on the same origin
    default: bool = False


@dataclass(frozen=True)
class MemoryRoute:
    """One device-bound memory bank behind the authenticated router."""

    alias: str
    principal: str
    backend: str  # "hindsight" | "hermes"
    bank: str
    base_url: str
    auth_env: str
    timeout: float = 120.0
    access_file: Optional[str] = None


@dataclass(frozen=True)
class BotWorkflowBinding:
    """Explicitly opt one enrolled bot into one human-reviewed workflow."""

    bot_subject: str
    source_bank: str
    reviewer_subject: str
    target_bank: str


@dataclass(frozen=True)
class MemoryPolicyConfig:
    """Operator-provisioned policy and independently mounted witness directories."""

    directory: str
    witness_directory: str
    reader_gid: int
    workflow_directory: Optional[str] = None
    bot_workflows: tuple[BotWorkflowBinding, ...] = ()


@dataclass(frozen=True)
class RouterConfig:
    """Validated Capability Gateway configuration.

    ``model_routes`` is the complete chat model vocabulary.  Every normalized
    capability alias maps to exactly one configured local tier; there are no
    presets, inferred intent classes, cloud escalation, or fallback pools.
    ``unavailable_redirects`` is the one declared exception to "a tier that
    cannot serve is not replaced", and it is empty unless an operator opts in.
    """

    tiers: tuple[Tier, ...]
    model_routes: Mapping[str, str] = field(hash=False)
    exhaustion_status: int = 503
    # Transport timeout (seconds) used for local relay backends.
    relay_timeout: float = 20.0
    # Runtime readiness probe controls for local tiers that declare
    # ``health_path``. Results are cached for the interval; each probe is
    # individually bounded by the timeout. Both are additive config fields.
    availability_probe_interval: float = 5.0
    availability_probe_timeout: float = 1.0
    availability_probe_max_bytes: int = 64 * 1024
    # gpu-reservations:T010 (ADR-0017 §7) — purpose-model serves routed by model
    # name on /v1/embeddings and /v1/rerank. Additive and default-empty: an
    # absent [[router.purpose_models]] list leaves the front door exactly as
    # before (those endpoints 404).
    purpose_models: tuple["PurposeModel", ...] = ()
    # Optional request/response audio gateway.  An absent list leaves
    # /v1/audio/transcriptions and /v1/audio/speech unavailable, preserving the
    # existing router surface.  Audio stays operator-owned and has no cloud
    # fallback path.
    audio_routes: tuple["AudioRoute", ...] = ()
    # Decoded STT input and normalized TTS output caps.  The encoded JSON body
    # is also covered by the front-door-wide MAX_BODY_BYTES cap.
    audio_max_input_bytes: int = 4 * 1024 * 1024
    audio_max_output_bytes: int = 4 * 1024 * 1024
    audio_max_text_chars: int = 16 * 1024
    audio_max_concurrency: int = 4
    # Optional Realtime WebSocket relay (ADR-0050). Absent keeps /v1/realtime 404.
    realtime_routes: tuple["RealtimeRoute", ...] = ()
    realtime_max_concurrency: int = 4
    # Device-bound memory routes are additive; no entry leaves memory unavailable.
    memory_routes: tuple[MemoryRoute, ...] = ()
    # The gateway's one fallback (ADR-0039 amendment of 2026-11-26): a source
    # alias whose direct tier is verifiably not serving may be answered by one
    # other configured alias.  One hop, operator-declared, and empty by
    # default, which leaves routing exactly as it was.
    unavailable_redirects: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}), hash=False
    )
    memory_policy: MemoryPolicyConfig | None = None

    @cached_property
    def _tiers_by_id(self) -> Mapping[str, Tier]:
        """Lazy id -> Tier index for capability-alias route resolution."""
        return MappingProxyType({t.id: t for t in self.tiers})

    def tier(self, tier_id: str) -> Tier:
        """Return the tier with ``tier_id`` or raise :class:`ConfigError`."""
        t = self._tiers_by_id.get(tier_id)
        if t is None:
            raise ConfigError(f"unknown tier id: {tier_id!r}")
        return t

    def route_tier(self, model: str) -> Optional[Tier]:
        """Resolve a caller model alias to its one configured local tier."""
        tier_id = self.model_routes.get(normalize_model_alias(model))
        return self._tiers_by_id.get(tier_id) if tier_id is not None else None


@dataclass(frozen=True)
class ServerConfig:
    """Optional ``[server]`` table: front-door token-auth configuration (ADR-0004).

    ``auth_env`` names the env var holding the bearer/``x-api-key`` token that
    incoming requests are compared against (constant-time, ``hmac.compare_digest``
    in :mod:`front_door`). **Absent -> auth is OFF**, identical to today's
    loopback-only default — full back-compat. The secret literal is NEVER
    stored here, only the env-var NAME, mirroring the ``Tier.auth_env``
    contract above.

    ``admission_state_path`` and ``decision_log_path`` are the opt-in ADR-0033
    durability sinks: persisted tier-quiesce intent restored at boot, and an
    append-only metadata-only JSONL of decision records. Both absent -> no
    file I/O, identical to the pre-ADR-0033 router.

    ``workload_host`` is an explicit canonical host ID for operator workload
    snapshots. Absence disables that source; it never triggers host discovery.
    """

    auth_env: Optional[str] = None
    admission_state_path: Optional[str] = None
    route_state_path: Optional[str] = None
    decision_log_path: Optional[str] = None
    media_principal: Optional[str] = None
    media_scopes: tuple[str, ...] = ()
    media_public_origin: Optional[str] = None
    workload_host: Optional[str] = None
    authorization_policy_path: Optional[str] = None
    api_keys_path: Optional[str] = None
    connect_keys_env: Optional[str] = None
    connect_home_url: Optional[str] = None
    connect_check_env: Optional[str] = None
    client_limits: Mapping[str, int] = field(default_factory=dict)
    admission_timeout_s: float = 30.0
    startup_timeout_s: float = 300.0
    idle_timeout_s: float = 60.0
    total_timeout_s: float = 900.0
    heartbeat_interval_s: float = 15.0
    trace_export_url: Optional[str] = None
    webui_identity: tuple[WebUIProfile, ...] = ()
    router_owner_id: Optional[str] = None
    router_owner_backend: str = "native-process"
    router_owner_roster: tuple[str, ...] = ()
    usage_domain_id: Optional[str] = None
    usage_enabled: bool = False
    usage_metrics_enabled: bool = False
    metrics_scrape_token_file: Optional[str] = None
    tailscale: ServePolicy | None = None


_SERVER_KEYS = frozenset({
    "auth_env",
    "admission_state_path",
    "route_state_path",
    "decision_log_path",
    "media_principal",
    "media_scopes",
    "media_public_origin",
    "workload_host",
    "authorization_policy_path", "api_keys_path", "connect_keys_env", "connect_home_url", "connect_check_env", "client_limits", "admission_timeout_s",
    "startup_timeout_s", "idle_timeout_s", "total_timeout_s",
    "heartbeat_interval_s", "trace_export_url", "webui_identity", "tailscale",
    "router_owner_id", "router_owner_backend", "router_owner_roster", "usage_domain_id", "usage_enabled", "usage_metrics_enabled",
    "metrics_scrape_token_file",
})
_WORKLOAD_HOST_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_MEDIA_SCOPES = frozenset(
    {
        "media:read",
        "media:submit",
        "media:cancel",
        "media:approve-start",
        "media:cross-principal",
        "operator:media",
    }
)


def _parse_server_config(data: Mapping[str, Any], path: str, *, container_paths: bool = False) -> ServerConfig:
    """Validate the optional ``[server]`` table from one parsed config snapshot."""
    server = data.get("server")
    if server is None:
        return ServerConfig()
    if not isinstance(server, dict):
        raise ConfigError(f"[server] must be a table in {path}")
    _reject_unknown_keys(server, _SERVER_KEYS, "[server]")

    auth_env = server.get("auth_env")
    if auth_env is not None:
        _validate_auth_env(auth_env, "[server].auth_env")

    workload_host = server.get("workload_host")
    if "workload_host" in server and (
        not isinstance(workload_host, str)
        or _WORKLOAD_HOST_RE.fullmatch(workload_host) is None
    ):
        raise ConfigError(
            "[server].workload_host must match [A-Za-z][A-Za-z0-9_-]{0,63}"
        )

    media_principal = server.get("media_principal")
    raw_media_scopes = server.get("media_scopes")
    media_public_origin = server.get("media_public_origin")
    media_fields = (media_principal, raw_media_scopes, media_public_origin)
    if any(value is not None for value in media_fields):
        if auth_env is None:
            raise ConfigError("[server] media gateway fields require auth_env")
        if (
            not isinstance(media_principal, str)
            or not media_principal
            or len(media_principal) > 128
        ):
            raise ConfigError("[server].media_principal must be a non-empty string up to 128 characters")
        if (
            not isinstance(raw_media_scopes, list)
            or not raw_media_scopes
            or len(raw_media_scopes) != len(set(raw_media_scopes))
            or any(scope not in _MEDIA_SCOPES for scope in raw_media_scopes)
        ):
            raise ConfigError(
                "[server].media_scopes must be a unique non-empty list of supported media scopes"
            )
        if not isinstance(media_public_origin, str) or not media_public_origin:
            raise ConfigError("[server].media_public_origin must be a non-empty http(s) origin")
        parsed_origin = urllib.parse.urlsplit(media_public_origin)
        if (
            parsed_origin.scheme not in {"http", "https"}
            or not parsed_origin.hostname
            or parsed_origin.username is not None
            or parsed_origin.password is not None
            or parsed_origin.path not in {"", "/"}
            or parsed_origin.query
            or parsed_origin.fragment
        ):
            raise ConfigError("[server].media_public_origin must be an http(s) origin without credentials or a path")
    else:
        raw_media_scopes = []

    paths: dict[str, Optional[str]] = {}
    for key in ("admission_state_path", "route_state_path", "decision_log_path", "authorization_policy_path", "api_keys_path", "metrics_scrape_token_file"):
        value = server.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ConfigError(f"[server].{key} must be a non-empty file path")
        paths[key] = os.path.expanduser(value) if isinstance(value, str) else None

    is_absolute = posixpath.isabs if container_paths else os.path.isabs
    if paths["api_keys_path"] is not None and not is_absolute(paths["api_keys_path"]):
        raise ConfigError("[server].api_keys_path must be an absolute file path")
    if paths["metrics_scrape_token_file"] is not None and (
        not is_absolute(paths["metrics_scrape_token_file"])
        or any(ord(char) < 32 for char in paths["metrics_scrape_token_file"])
    ):
        raise ConfigError("[server].metrics_scrape_token_file must be an absolute file path")
    if paths["route_state_path"] is not None and (
        not is_absolute(paths["route_state_path"]) or auth_env is None
        or any(ord(char) < 32 for char in paths["route_state_path"])
        or {posixpath.normpath(paths["route_state_path"] + suffix) for suffix in ("", ".lock")} & {
            posixpath.normpath(value + suffix) for key, value in paths.items()
            if key != "route_state_path" and value is not None for suffix in ("", ".lock")
        }
    ):
        raise ConfigError("[server].route_state_path requires authentication and a distinct absolute protected path")

    connect_keys_env, connect_home_url = server.get("connect_keys_env"), server.get("connect_home_url")
    connect_check_env = server.get("connect_check_env")
    if any(key in server for key in ("connect_keys_env", "connect_home_url", "connect_check_env")):
        _validate_auth_env(connect_keys_env, "[server].connect_keys_env", detailed=False)
        _validate_auth_env(connect_check_env, "[server].connect_check_env", detailed=False)
        if (connect_check_env in {auth_env, connect_keys_env} or not connect_home_url
                or paths["api_keys_path"] is None or auth_env is None or connect_keys_env == auth_env):
            raise ConfigError("Connect keys require api_keys_path, distinct secret references, and a Home URL")
        from .connect_keys import home_url
        try:
            connect_home_url = home_url(connect_home_url)
        except ValueError:
            raise ConfigError("invalid Connect Home URL") from None

    durations = {}
    defaults = ServerConfig()
    for key in ("admission_timeout_s", "startup_timeout_s", "idle_timeout_s",
                "total_timeout_s", "heartbeat_interval_s"):
        value = server.get(key, getattr(defaults, key))
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 86400:
            raise ConfigError(f"[server].{key} must be a finite positive number <= 86400")
        durations[key] = float(value)
    client_limits = server.get("client_limits", {})
    if not isinstance(client_limits, dict) or len(client_limits) > 33:
        raise ConfigError("[server].client_limits must be a table with at most 33 clients")
    for client, limit in client_limits.items():
        if (client != "_legacy" and _WORKLOAD_HOST_RE.fullmatch(client) is None
                or type(limit) is not int or not 1 <= limit <= 1024):
            raise ConfigError("[server].client_limits requires client IDs and integer limits 1..1024")
    if (client_limits or paths["authorization_policy_path"] or paths["api_keys_path"]) and auth_env is None:
        raise ConfigError("[server] client policies require auth_env")
    trace_export_url = server.get("trace_export_url")
    if trace_export_url is not None:
        from .trace_export import validate_export_url
        try:
            trace_export_url = validate_export_url(trace_export_url)
        except ValueError:
            raise ConfigError("[server].trace_export_url must name a private collector") from None

    # References only: loading portable config never resolves signer material.
    from .identity import IdentityError, WebUIProfile, validate_webui_profiles
    raw_webui = server.get("webui_identity", [])
    try:
        if type(raw_webui) is not list or len(raw_webui) > 32:
            raise IdentityError()
        allowed = {"credential_id", "credential_kind", "instance", "issuer", "signer_env",
                   "signer_file", "require_user", "clock_skew_seconds"}
        required = {"credential_id", "credential_kind", "instance"}
        profiles = []
        for raw in raw_webui:
            if type(raw) is not dict or not required <= set(raw) or not set(raw) <= allowed:
                raise IdentityError()
            profiles.append(WebUIProfile(**raw))
        webui_identity = validate_webui_profiles(tuple(profiles))
        if webui_identity and auth_env is None:
            raise IdentityError()
        for profile in webui_identity:
            if profile.signer_env is not None and profile.signer_env in {auth_env, connect_keys_env, connect_check_env}:
                raise IdentityError()
            if profile.credential_kind == "device_key" and paths["api_keys_path"] is None:
                raise IdentityError()
            if profile.credential_kind == "configured_scope" and paths["authorization_policy_path"] is None:
                raise IdentityError()
    except (IdentityError, TypeError, UnicodeError):
        raise ConfigError("invalid [server].webui_identity profile") from None

    tailscale = None
    if "tailscale" in server:
        from .tailscale import parse_policy
        try:
            if paths["api_keys_path"] is None:
                raise ValueError
            tailscale = parse_policy(server["tailscale"])
        except ValueError:
            raise ConfigError("invalid [server.tailscale] device key policy") from None

    owner_id = server.get("router_owner_id")
    owner_backend = server.get("router_owner_backend", "native-process")
    if type(owner_backend) is not str or owner_backend not in {"native-process", "managed-container"}:
        raise ConfigError("invalid managed router owner backend")
    owner_roster = server.get("router_owner_roster", [])
    usage_domain = server.get("usage_domain_id")
    usage_enabled = server.get("usage_enabled", False)
    usage_metrics_enabled = server.get("usage_metrics_enabled", False)
    if type(usage_metrics_enabled) is not bool or usage_metrics_enabled and (not usage_enabled or paths["authorization_policy_path"] is None):
        raise ConfigError("sensitive usage metrics require accounting and scoped authorization")
    if type(usage_enabled) is not bool:
        raise ConfigError("[server].usage_enabled must be a boolean")
    if owner_id is not None:
        from .usage_store import _id
        try:
            _id(owner_id); _id(usage_domain)
        except ValueError:
            raise ConfigError("invalid managed router owner binding") from None
        if (type(owner_roster) is not list or owner_roster != [owner_id]
                or paths["admission_state_path"] is None or paths["api_keys_path"] is None
                or not is_absolute(paths["admission_state_path"]) or auth_env is None):
            raise ConfigError("managed router requires one explicit owner, protected durable paths and authentication")
    elif owner_roster or usage_domain is not None or usage_enabled or owner_backend != "native-process":
        raise ConfigError("usage requires a managed router owner")
    return ServerConfig(
        auth_env=auth_env,
        admission_state_path=paths["admission_state_path"],
        route_state_path=paths["route_state_path"],
        decision_log_path=paths["decision_log_path"],
        media_principal=media_principal,
        media_scopes=tuple(raw_media_scopes),
        media_public_origin=media_public_origin,
        workload_host=workload_host,
        authorization_policy_path=paths["authorization_policy_path"],
        api_keys_path=paths["api_keys_path"],
        connect_keys_env=connect_keys_env,
        connect_home_url=connect_home_url,
        connect_check_env=connect_check_env,
        client_limits=MappingProxyType(dict(client_limits)),
        trace_export_url=trace_export_url,
        webui_identity=webui_identity, tailscale=tailscale,
        router_owner_id=owner_id, router_owner_backend=owner_backend, router_owner_roster=tuple(owner_roster),
        usage_domain_id=usage_domain, usage_enabled=usage_enabled, usage_metrics_enabled=usage_metrics_enabled,
        metrics_scrape_token_file=paths["metrics_scrape_token_file"],
        **durations,
    )


_MAX_SCRAPE_TOKEN_FILE_BYTES = 4096
_MIN_SCRAPE_TOKEN_CHARS = 16
_MAX_SCRAPE_TOKEN_CHARS = 256


def load_metrics_scrape_token(path: str) -> str:
    """Read a dedicated front-door ``GET /metrics`` scrape token from a protected file.

    Refuses symlinks (``O_NOFOLLOW``), non-regular files, hardlinks, files not
    owned by the current effective UID, group/world-accessible modes, oversized
    reads, invalid UTF-8, whitespace/control characters, and weak tokens.
    Error messages never include token material.
    """
    if not isinstance(path, str) or not path.strip() or any(ord(char) < 32 for char in path):
        raise ConfigError("[server].metrics_scrape_token_file must be a valid absolute file path")
    expanded = os.path.expanduser(path)
    if not os.path.isabs(expanded):
        raise ConfigError("[server].metrics_scrape_token_file must be an absolute file path")
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise ConfigError("[server].metrics_scrape_token_file requires POSIX symlink protection")
    flags = (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(expanded, flags)
    except OSError:
        raise ConfigError("[server].metrics_scrape_token_file is missing, unsafe, or unreadable") from None
    try:
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise ConfigError("[server].metrics_scrape_token_file must be a regular unlinked file")
            if meta.st_uid != os.geteuid() or meta.st_mode & 0o077:
                raise ConfigError("[server].metrics_scrape_token_file must be owner-only (mode 0400 or 0600)")
            if meta.st_size > _MAX_SCRAPE_TOKEN_FILE_BYTES:
                raise ConfigError("[server].metrics_scrape_token_file exceeds maximum allowed size")
            raw = stream.read(_MAX_SCRAPE_TOKEN_FILE_BYTES + 1)
            if len(raw) != meta.st_size:
                raise ConfigError("[server].metrics_scrape_token_file changed while being read")
    except OSError:
        raise ConfigError("[server].metrics_scrape_token_file is missing, unsafe, or unreadable") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    try:
        token = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ConfigError("[server].metrics_scrape_token_file must contain valid UTF-8 text") from None
    if (
        not _MIN_SCRAPE_TOKEN_CHARS <= len(token) <= _MAX_SCRAPE_TOKEN_CHARS
        or any(ord(char) < 33 or ord(char) > 126 for char in token)
    ):
        raise ConfigError(
            "[server].metrics_scrape_token_file must contain a printable token "
            f"of {_MIN_SCRAPE_TOKEN_CHARS}..{_MAX_SCRAPE_TOKEN_CHARS} characters"
        )
    return token


def load_server_config(path: str, *, container_paths: bool = False) -> ServerConfig:
    """Load + validate the optional ``[server]`` table of the TOML config at ``path``.

    No ``[server]`` table, or one with no ``auth_env`` key, yields
    ``ServerConfig(auth_env=None)`` — auth OFF. Never reads ``os.environ``:
    only the env-var NAME shape is validated here (same rules as a tier's
    ``auth_env``), never the secret literal. Container key management sets
    ``container_paths`` to validate the key-store path as POSIX even when its
    operator CLI runs on Windows.
    """
    path = os.path.expanduser(path)
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise ConfigError(f"cannot read router config {path!r}: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"invalid TOML in router config {path!r}: {e}") from e
    return _parse_server_config(data, path, container_paths=container_paths)


def _normalized_replica_endpoint(value: object, label: str) -> tuple[str, str, int, str]:
    """Validate a replica endpoint without resolving its hostname.

    The result is only an offline duplicate-detection key.  Topology ownership
    and endpoint equality are validated later by the managed render boundary.
    """
    if not isinstance(value, str):
        raise ConfigError(f"{label} must be a string http(s) URL")
    if any(
        char.isspace() or unicodedata.category(char).startswith("C")
        for char in value
    ):
        raise ConfigError(
            f"{label} must not contain whitespace or control characters"
        )
    if "?" in value or "#" in value:
        raise ConfigError(
            f"{label} must be an http(s) URL without credentials, query, or fragment"
        )
    try:
        parsed = urllib.parse.urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ConfigError(f"{label} must be an http(s) URL") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ConfigError(
            f"{label} must be an http(s) URL without credentials, query, or fragment"
        )
    if hostname.rstrip(".").lower() == "localhost":
        raise ConfigError(f"{label} must never use localhost; use 127.0.0.1")
    if port is not None and not 1 <= port <= 65535:
        raise ConfigError(f"{label} port must be from 1 through 65535")
    normalized_port = port if port is not None else (80 if parsed.scheme == "http" else 443)
    normalized_path = parsed.path.rstrip("/")
    try:
        normalized_host = str(ipaddress.ip_address(hostname))
    except ValueError:
        normalized_host = _normalized_replica_hostname(hostname, label)
    if normalized_host == "localhost":
        raise ConfigError(f"{label} must never use localhost; use 127.0.0.1")
    return (parsed.scheme.lower(), normalized_host, normalized_port, normalized_path)


def _normalized_replica_hostname(hostname: str, label: str) -> str:
    """Return a normalized DNS hostname without performing a DNS lookup."""
    trailing_dot = hostname.endswith(".")
    host = hostname[:-1] if trailing_dot else hostname
    if not host or (trailing_dot and hostname.endswith("..")):
        raise ConfigError(f"{label} host is invalid")
    try:
        normalized = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ConfigError(f"{label} host is invalid") from None
    if len(normalized) > 253 or re.fullmatch(r"[0-9.]+", normalized):
        raise ConfigError(f"{label} host is invalid")
    labels = normalized.split(".")
    if any(
        not dns_label
        or len(dns_label) > 63
        or dns_label.startswith("-")
        or dns_label.endswith("-")
        or not re.fullmatch(r"[a-z0-9-]+", dns_label)
        for dns_label in labels
    ):
        raise ConfigError(f"{label} host is invalid")
    return normalized


@dataclass(frozen=True)
class _ReplicaMemberParseResult:
    """Validated member components kept separate for aggregate diagnostics."""

    member: Optional[ReplicaMember]
    member_id: Optional[str]
    host_id: Optional[str]
    resource_id: Optional[str]
    endpoint: Optional[tuple[str, str, int, str]]


def _parse_replica_member(
    raw: object,
    tier_id: str,
    member_number: int,
    errors: list[str],
) -> _ReplicaMemberParseResult:
    label = f"tier {tier_id!r}: replica member"
    if not isinstance(raw, dict):
        errors.append(f"{label} {member_number} must be a table")
        return _ReplicaMemberParseResult(None, None, None, None, None)
    if set(raw) - _REPLICA_MEMBER_KEYS:
        errors.append(f"{label} contains unknown field(s) (member {member_number})")
    member_fields = ("id", "base_url", "host_id", "resource_id", "qualification_ref")
    missing = [field for field in member_fields if field not in raw]
    if missing:
        errors.append(
            f"{label} missing required keys: {', '.join(missing)} "
            f"(member {member_number})"
        )
    values: dict[str, str] = {}
    for key in ("id", "host_id", "resource_id"):
        value = raw.get(key)
        if not isinstance(value, str) or not _REPLICA_ID_RE.fullmatch(value):
            errors.append(
                f"tier {tier_id!r}: replica {key} must match "
                "[A-Za-z][A-Za-z0-9_-]{0,63}"
            )
        else:
            values[key] = value
    qualification_ref = raw.get("qualification_ref")
    invalid_qualification_ref = (
        not isinstance(qualification_ref, str)
        or _QUALIFICATION_REF_RE.fullmatch(qualification_ref) is None
    )
    if invalid_qualification_ref:
        errors.append(
            f"tier {tier_id!r}: replica qualification_ref must match "
            "[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}"
        )
    endpoint: Optional[tuple[str, str, int, str]] = None
    try:
        endpoint = _normalized_replica_endpoint(
            raw.get("base_url"), f"tier {tier_id!r}: replica base_url"
        )
    except ConfigError as exc:
        errors.append(str(exc))
    member: Optional[ReplicaMember] = None
    ceiling = raw.get("max_concurrency")
    invalid_ceiling = "max_concurrency" in raw and (
        ceiling == MAX_CONCURRENCY_AUTO
        or type(ceiling) is not int
        or not 1 <= ceiling <= 100000
    )
    if invalid_ceiling:
        errors.append(
            f"{label} max_concurrency must be an integer from 1 through 100000; "
            'the literal "auto" is not supported on replica members'
        )
    if len(values) == 3 and not invalid_qualification_ref and endpoint is not None:
        member = ReplicaMember(
            id=values["id"],
            base_url=raw["base_url"],
            host_id=values["host_id"],
            resource_id=values["resource_id"],
            qualification_ref=qualification_ref,
            max_concurrency=None if invalid_ceiling else ceiling,
        )
    return _ReplicaMemberParseResult(
        member=member,
        member_id=values.get("id"),
        host_id=values.get("host_id"),
        resource_id=values.get("resource_id"),
        endpoint=endpoint,
    )


def _parse_replica_identity(
    raw: object, tier_id: str, errors: list[str]
) -> Optional[ReplicaIdentity]:
    label = f"tier {tier_id!r}: replica_identity"
    if not isinstance(raw, dict):
        errors.append(f"{label} must be a table")
        return None
    if set(raw) - _REPLICA_IDENTITY_KEYS:
        errors.append(f"{label} contains unknown field(s)")
    identity_fields = (
        "model_revision", "engine_version", "image_digest", "config_fingerprint"
    )
    missing = [field for field in identity_fields if field not in raw]
    if missing:
        errors.append(f"{label} missing required keys: {', '.join(missing)}")
    revision_values: dict[str, str] = {}
    for key in ("model_revision", "engine_version"):
        value = raw.get(key)
        if not isinstance(value, str) or not _REVISION_RE.fullmatch(value):
            errors.append(
                f"{label} {key} must match "
                "[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}"
            )
        else:
            revision_values[key] = value
    digest_values: dict[str, str] = {}
    for key in ("image_digest", "config_fingerprint"):
        value = raw.get(key)
        if not isinstance(value, str) or not _DIGEST_RE.fullmatch(value):
            errors.append(
                f"{label} {key} must be sha256: plus "
                "64 lowercase hexadecimal characters"
            )
        else:
            digest_values[key] = value
    if len(revision_values) != 2 or len(digest_values) != 2:
        return None
    return ReplicaIdentity(**revision_values, **digest_values)


def _parse_prefill_offload(
    raw: object,
    tid: str,
    tier_base_url: str,
) -> PrefillOffloadConfig:
    """Parse and validate a direct tier's optional ``prefill_offload`` block."""
    label = f"tier {tid!r}: prefill_offload"
    if not isinstance(raw, dict):
        raise ConfigError(f"{label} must be a table (inline dict), got {type(raw).__name__}")
    _reject_unknown_keys(raw, _PREFILL_OFFLOAD_KEYS, label)

    base_url = raw.get("base_url")
    prefill_endpoint = _normalized_replica_endpoint(base_url, f"{label}.base_url")
    decode_endpoint = _normalized_replica_endpoint(tier_base_url, f"tier {tid!r}: base_url")
    if prefill_endpoint[:3] == decode_endpoint[:3]:
        raise ConfigError(
            f"{label}.base_url must target a distinct endpoint from tier base_url"
        )

    raw_enabled = raw.get("enabled", True)
    if type(raw_enabled) is not bool:
        raise ConfigError(
            f"{label}.enabled must be a boolean or absent, got {raw_enabled!r}"
        )

    header = raw.get("header")
    if (
        not isinstance(header, str)
        or not header
        or len(header) > 128
        or _HTTP_HEADER_NAME_RE.fullmatch(header) is None
    ):
        raise ConfigError(
            f"{label}.header must be a valid HTTP header name string, got {header!r}"
        )
    if header.lower() in _RESERVED_PREFILL_HEADERS:
        raise ConfigError(
            f"{label}.header must not override reserved framing or auth header {header!r}"
        )

    raw_header_value = raw.get("header_value")
    if raw_header_value is None:
        header_value = "true"
    else:
        if (
            not isinstance(raw_header_value, str)
            or not raw_header_value.strip()
            or len(raw_header_value) > 256
            or any(ord(ch) < 32 or ord(ch) >= 127 for ch in raw_header_value)
        ):
            raise ConfigError(
                f"{label}.header_value must be a non-empty printable ASCII string, "
                f"got {raw_header_value!r}"
            )
        header_value = raw_header_value

    raw_confirm_header = raw.get("confirm_header")
    confirm_header: Optional[str] = None
    if raw_confirm_header is not None:
        if (
            not isinstance(raw_confirm_header, str)
            or not raw_confirm_header
            or len(raw_confirm_header) > 128
            or _HTTP_HEADER_NAME_RE.fullmatch(raw_confirm_header) is None
        ):
            raise ConfigError(
                f"{label}.confirm_header must be a valid HTTP header name string or absent, "
                f"got {raw_confirm_header!r}"
            )
        confirm_header = raw_confirm_header

    raw_min_bytes = raw.get("min_body_bytes")
    if raw_min_bytes is None:
        min_body_bytes = 8192
    else:
        if (
            isinstance(raw_min_bytes, bool)
            or not isinstance(raw_min_bytes, int)
            or raw_min_bytes < 0
        ):
            raise ConfigError(
                f"{label}.min_body_bytes must be a non-negative integer or absent, "
                f"got {raw_min_bytes!r}"
            )
        min_body_bytes = raw_min_bytes

    raw_timeout = raw.get("timeout")
    timeout: Optional[float] = None
    if raw_timeout is not None:
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or raw_timeout <= 0
            or not math.isfinite(raw_timeout)
        ):
            raise ConfigError(
                f"{label}.timeout must be a positive number of seconds or absent, "
                f"got {raw_timeout!r}"
            )
        timeout = float(raw_timeout)

    raw_on_error = raw.get("on_error")
    if raw_on_error is None:
        on_error = PREFILL_ON_ERROR_DECODE_LOCAL
    else:
        if not isinstance(raw_on_error, str) or raw_on_error not in VALID_PREFILL_ON_ERROR:
            raise ConfigError(
                f"{label}.on_error must be in {sorted(VALID_PREFILL_ON_ERROR)}, "
                f"got {raw_on_error!r}"
            )
        on_error = raw_on_error

    raw_auth_env = raw.get("auth_env")
    auth_env: Optional[str] = None
    if raw_auth_env is not None:
        _validate_auth_env(raw_auth_env, f"{label}.auth_env")
        auth_env = raw_auth_env

    return PrefillOffloadConfig(
        base_url=base_url,
        header=header,
        enabled=raw_enabled,
        header_value=header_value,
        confirm_header=confirm_header,
        min_body_bytes=min_body_bytes,
        timeout=timeout,
        on_error=on_error,
        auth_env=auth_env,
    )


def validate_budget_layer(body: Mapping[str, Any]) -> Optional[int]:
    """Check one request or override map before precedence can hide an invalid field."""
    if "thinking_budget" in body:
        budget = body["thinking_budget"]
        if type(budget) is not int or not 0 < budget < 2**32:
            raise ValueError("thinking_budget must be a positive 32-bit integer")
    totals = [body[key] for key in ("max_tokens", "max_completion_tokens") if key in body]
    if any(type(total) is not int or total <= 0 or total != totals[0] for total in totals):
        raise ValueError("output limits must be positive integers and agree")

    if "thinking_budget" in body and totals and totals[0] <= body["thinking_budget"]:
        raise ValueError("thinking_budget needs a larger output limit")

    # Tool schemas, generated content and messages are data, not request controls.
    if _has_nested_or_alternate_budget(body):
        raise ValueError("use only top-level thinking_budget")
    return totals[0] if totals else None


def _has_nested_or_alternate_budget(body: Mapping[str, Any]) -> bool:
    """Detect reasoning-budget controls hidden below the top-level field."""
    alternate = {"thinking_token_budget", "thinking_budget_field", "thinking_budget_tokens",
                 "reasoning_budget", "reasoning_token_budget", "reasoning_budget_tokens",
                 "budget_tokens", "max_thinking_tokens", "max_reasoning_tokens"}
    pending = [body]
    while pending:
        item = pending.pop()
        if isinstance(item, Mapping):
            if alternate.intersection(item) or (item is not body and "thinking_budget" in item):
                return True
            for key, value in item.items():
                if item is body and key in {"messages", "tools", "tool_choice", "functions", "response_format"}:
                    continue
                if (key in {"reasoning", "thinking"} and isinstance(value, Mapping)
                        and {"budget", "max_tokens", "token_budget"}.intersection(value)):
                    return True
                pending.append(value)
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


def has_reasoning_budget(body: Mapping[str, Any]) -> bool:
    """Whether a request or override layer contains any reasoning budget."""
    return "thinking_budget" in body or _has_nested_or_alternate_budget(body)


def validate_enabled_thinking(body: Mapping[str, Any]) -> None:
    # Inspect protocol controls only. Tool arguments and message contents are data.
    for control in ("chat_template_kwargs", "reasoning", "thinking"):
        if control in body and not isinstance(body[control], Mapping):
            raise ValueError("expected an object for thinking controls")
    template = body.get("chat_template_kwargs", {})
    thinking = body.get("thinking", {})
    reasoning = body.get("reasoning", {})
    efforts = (body.get("reasoning_effort"), template.get("reasoning_effort"), reasoning.get("effort"))
    if (body.get("enable_thinking", True) is not True or template.get("enable_thinking", True) is not True
            or thinking.get("type") == "disabled" or thinking.get("enabled", True) is not True
            or reasoning.get("enabled", True) is not True
            or any(isinstance(value, str) and value.strip().lower() == "none" for value in efforts)):
        raise ValueError("thinking budget requires enabled thinking")


def _parse_tier(raw: object) -> Tier:
    if not isinstance(raw, dict):
        raise ConfigError(f"tier entry must be a table, got {type(raw).__name__}")
    _reject_unknown_keys(raw, _TIER_KEYS, "tier entry")

    missing = [k for k in _REQUIRED_TIER_KEYS if k not in raw]
    if missing:
        tid = raw.get("id", "<no id>")
        raise ConfigError(f"tier {tid!r} missing required keys: {', '.join(missing)}")

    tid = raw["id"]
    if not isinstance(tid, str) or not tid:
        raise ConfigError(f"tier id must be a non-empty string, got {tid!r}")
    if len(tid.encode("utf-8")) > MAX_ROUTE_IDENTITY_BYTES or any(ord(char) < 32 or ord(char) == 127 for char in tid):
        raise ConfigError("tier id must contain at most 4096 UTF-8 bytes and no control characters")

    dialect = raw["dialect"]
    if not isinstance(dialect, str) or dialect not in VALID_DIALECTS:
        raise ConfigError(
            f"tier {tid!r}: dialect {dialect!r} not in {sorted(VALID_DIALECTS)}"
        )

    privacy = raw["privacy"]
    if not isinstance(privacy, str) or privacy not in VALID_PRIVACY:
        raise ConfigError(
            f"tier {tid!r}: privacy {privacy!r} not in {sorted(VALID_PRIVACY)}"
        )

    has_replicas = "replicas" in raw
    replica_strategy = raw.get("replica_strategy", "round_robin")
    if "replica_strategy" in raw and not has_replicas:
        raise ConfigError(f"tier {tid!r}: replica_strategy is valid only with replicas")
    if type(replica_strategy) is not str or replica_strategy not in ("round_robin", "capacity"):
        raise ConfigError(f"tier {tid!r}: replica_strategy must be round_robin or capacity")
    metadata_source = raw.get("metadata_source", METADATA_CONFIGURED)
    if not isinstance(metadata_source, str):
        raise ConfigError(
            f"tier {tid!r}: metadata_source must be a string in "
            f"{sorted(VALID_METADATA_SOURCES)}"
        )
    if metadata_source not in VALID_METADATA_SOURCES:
        raise ConfigError(
            f"tier {tid!r}: metadata_source {metadata_source!r} not in "
            f"{sorted(VALID_METADATA_SOURCES)}"
        )

    raw_context_limit = raw.get("context_limit")
    if metadata_source == METADATA_UPSTREAM and not has_replicas:
        if "context_limit" in raw:
            raise ConfigError(
                f"tier {tid!r}: metadata_source='upstream' forbids "
                "context_limit; the inference service is authoritative"
            )
        context_limit = 0
    else:
        # bool is a subclass of int; reject it explicitly.
        if (
            isinstance(raw_context_limit, bool)
            or not isinstance(raw_context_limit, int)
            or raw_context_limit <= 0
        ):
            raise ConfigError(
                f"tier {tid!r}: context_limit must be a positive int when "
                f"metadata_source='configured', got {raw_context_limit!r}"
            )
        context_limit = raw_context_limit

    tool_support = raw["tool_support"]
    if not isinstance(tool_support, bool):
        raise ConfigError(
            f"tier {tid!r}: tool_support must be a bool, got {tool_support!r}"
        )

    has_base_url = "base_url" in raw
    if has_base_url == has_replicas:
        raise ConfigError(
            f"tier {tid!r}: declare exactly one endpoint shape: base_url or replicas"
        )
    base_url = ""
    if has_base_url:
        # Preserve the legacy direct-tier URL validation exactly.  Replica URLs
        # have their own closed validation below.
        base_url = raw["base_url"]
        if not isinstance(base_url, str) or not base_url.lower().startswith(
            ("http://", "https://")
        ):
            raise ConfigError(
                f"tier {tid!r}: base_url must be an http:// or https:// URL "
                f"(got {base_url!r}); file://, ftp://, and other schemes are "
                f"rejected to prevent SSRF and local-file access"
            )

    auth_env = raw["auth_env"]
    _validate_auth_env(auth_env, f"tier {tid!r}: auth_env")

    # Optional: concrete provider model id to forward upstream instead of the
    # capability alias.  Absent or None -> use request.model at dispatch time.
    tier_model = raw.get("model")
    if tier_model is not None and not isinstance(tier_model, str):
        raise ConfigError(
            f"tier {tid!r}: model must be a string or absent, got {tier_model!r}"
        )
    if tier_model is not None and (
        len(tier_model.encode("utf-8")) > MAX_ROUTE_IDENTITY_BYTES
        or any(ord(char) < 32 or ord(char) == 127 for char in tier_model)
    ):
        raise ConfigError("tier model must contain at most 4096 UTF-8 bytes and no control characters")

    if (
        metadata_source == METADATA_UPSTREAM
        and tier_model is not None
        and not has_replicas
    ):
        raise ConfigError(
            f"tier {tid!r}: metadata_source='upstream' forbids model; the "
            "inference service is authoritative"
        )

    # A configured local tier without an explicit served-model-name is a
    # footgun: the
    # capability alias is forwarded upstream as the model id, and vLLM/SGLang reject
    # an unknown model with HTTP 404.
    # Warn (non-fatal) at load so a misconfigured local tier is caught here, not
    # as a confusing per-request 404. (genericity:R001)
    if (
        privacy == PRIVACY_LOCAL
        and metadata_source == METADATA_CONFIGURED
        and tier_model is None
    ):
        print(
            f"[anvil-serving] WARNING: local tier {tid!r} has no `model` set; the "
            f"request's capability alias will be forwarded upstream as the model id "
            f"and the serve will 404. Set model = \"<served-model-name>\" (the "
            f"serve's --served-model-name).",
            file=sys.stderr,
            flush=True,
        )

    # Optional: extra keys merged verbatim into the upstream request body
    # (genericity:T003), e.g. a local server's thinking-disable knob. Absent ->
    # None (no-op; body is unchanged, matching today's behaviour exactly).
    def _parse_body(raw_val: object, field_name: str) -> Optional[Mapping[str, Any]]:
        if raw_val is None:
            return None
        if not isinstance(raw_val, dict):
            raise ConfigError(
                f"tier {tid!r}: {field_name} must be a table (inline dict), got "
                f"{type(raw_val).__name__}"
            )
        try:
            json.dumps(raw_val)
        except (TypeError, ValueError) as e:
            raise ConfigError(
                f"tier {tid!r}: {field_name} must be JSON-serialisable: {e}"
            ) from e
        return MappingProxyType(dict(raw_val))

    extra_body = _parse_body(raw.get("extra_body"), "extra_body")
    extra_body_defaults = _parse_body(raw.get("extra_body_defaults"), "extra_body_defaults")
    strip_reasoning_history = raw.get("strip_reasoning_history", False)
    if not isinstance(strip_reasoning_history, bool):
        raise ConfigError(f"tier {tid!r}: strip_reasoning_history must be a boolean")
    if strip_reasoning_history and dialect != DIALECT_OPENAI:
        raise ConfigError(f"tier {tid!r}: strip_reasoning_history requires an openai endpoint")

    # Optional (flexibility:T007): additive, default-unset descriptive/tuning
    # fields. None is required, so an absent field reads as None and existing
    # configs parse unchanged.
    def _parse_str_field(raw_val: object, field_name: str) -> Optional[str]:
        if raw_val is None:
            return None
        if not isinstance(raw_val, str):
            raise ConfigError(
                f"tier {tid!r}: {field_name} must be a string or absent, got {raw_val!r}"
            )
        return raw_val

    engine = _parse_str_field(raw.get("engine"), "engine")
    quantization = _parse_str_field(raw.get("quantization"), "quantization")
    if metadata_source == METADATA_UPSTREAM and (
        engine is not None or quantization is not None
    ):
        raise ConfigError(
            f"tier {tid!r}: metadata_source='upstream' forbids engine and "
            "quantization; report only values observed from the inference service"
        )

    # ``params``: inline-table of JSON-serialisable tuning knobs (advisory tier
    # metadata; NOT forwarded upstream -- that is extra_body). Absent -> None.
    raw_params = raw.get("params")
    params: Optional[Mapping[str, Any]] = None
    if raw_params is not None:
        if not isinstance(raw_params, dict):
            raise ConfigError(
                f"tier {tid!r}: params must be a table (inline dict), got "
                f"{type(raw_params).__name__}"
            )
        try:
            json.dumps(raw_params)
        except (TypeError, ValueError) as e:
            raise ConfigError(
                f"tier {tid!r}: params must be JSON-serialisable: {e}"
            ) from e
        params = MappingProxyType(dict(raw_params))
        if (
            metadata_source == METADATA_UPSTREAM
            and raw_params.get("fingerprint") is not None
        ):
            raise ConfigError(
                f"tier {tid!r}: metadata_source='upstream' forbids "
                "params.fingerprint; report only identity observed from the "
                "inference service"
            )

    # ``timeout``: per-tier transport timeout (seconds). Overrides the global
    # relay_timeout for this tier's backend when set. bool is an int subclass --
    # reject it explicitly; must be > 0. Absent -> None (use the global default).
    raw_timeout = raw.get("timeout")
    tier_timeout: Optional[float] = None
    if raw_timeout is not None:
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or raw_timeout <= 0
            or not math.isfinite(raw_timeout)
        ):
            raise ConfigError(
                f"tier {tid!r}: timeout must be a positive number of seconds "
                f"or absent, got {raw_timeout!r}"
            )
        tier_timeout = float(raw_timeout)

    # ``max_concurrency`` (flexibility:T009/T023): per-tier cap on concurrent
    # in-flight requests to this tier. bool is an int subclass -- reject it
    # explicitly; must be a positive int, or the exact literal "auto" to
    # derive the ceiling from the engine's declared concurrency at runtime.
    # Absent -> None (no per-tier cap; the process-global front-door limiter
    # is unchanged).
    raw_max_concurrency = raw.get("max_concurrency")
    tier_max_concurrency: Optional[Union[int, str]] = None
    if raw_max_concurrency is not None:
        if raw_max_concurrency == MAX_CONCURRENCY_AUTO:
            tier_max_concurrency = MAX_CONCURRENCY_AUTO
        elif (
            isinstance(raw_max_concurrency, bool)
            or not isinstance(raw_max_concurrency, int)
            or raw_max_concurrency <= 0
        ):
            raise ConfigError(
                f"tier {tid!r}: max_concurrency must be a positive integer, "
                f"the literal \"auto\", or absent, got {raw_max_concurrency!r}"
            )
        else:
            tier_max_concurrency = raw_max_concurrency

    raw_max_output_tokens = raw.get("max_output_tokens")
    tier_max_output_tokens: Optional[int] = None
    if raw_max_output_tokens is not None:
        if (
            isinstance(raw_max_output_tokens, bool)
            or not isinstance(raw_max_output_tokens, int)
            or raw_max_output_tokens <= 0
            or (
                metadata_source == METADATA_CONFIGURED
                and raw_max_output_tokens > context_limit
            )
        ):
            raise ConfigError(
                f"tier {tid!r}: max_output_tokens must be a positive integer "
                f"no greater than the configured context_limit ({context_limit}) "
                f"when metadata_source='configured', or absent, "
                f"got {raw_max_output_tokens!r}"
            )
        tier_max_output_tokens = raw_max_output_tokens

    raw_health_path = raw.get("health_path")
    health_path: Optional[str] = None
    if raw_health_path is not None:
        if (
            not isinstance(raw_health_path, str)
            or not raw_health_path.startswith("/")
            or raw_health_path.startswith("//")
            or "?" in raw_health_path
            or "#" in raw_health_path
        ):
            raise ConfigError(
                f"tier {tid!r}: health_path must be an absolute URL path "
                f"without query/fragment or absent, got {raw_health_path!r}"
            )
        health_path = raw_health_path

    raw_model_identity = raw.get("model_identity", False)
    if not isinstance(raw_model_identity, bool):
        raise ConfigError(
            f"tier {tid!r}: model_identity must be a boolean (true/false)"
        )
    if raw_model_identity:
        if privacy != PRIVACY_LOCAL:
            raise ConfigError(
                f"tier {tid!r}: model_identity is supported only for local tiers"
            )
        if (
            not has_replicas
            and (not isinstance(tier_model, str) or not tier_model.strip())
        ):
            raise ConfigError(
                f"tier {tid!r}: model_identity requires a non-empty model"
            )
        if not has_replicas and health_path is None:
            raise ConfigError(
                f"tier {tid!r}: model_identity requires health_path"
            )
    if metadata_source == METADATA_UPSTREAM and not has_replicas:
        if dialect != DIALECT_OPENAI:
            raise ConfigError(
                f"tier {tid!r}: metadata_source='upstream' currently requires "
                "dialect='openai'"
            )
        if health_path is None:
            raise ConfigError(
                f"tier {tid!r}: metadata_source='upstream' requires health_path"
            )
        if raw_model_identity:
            raise ConfigError(
                f"tier {tid!r}: metadata_source='upstream' cannot also set "
                "model_identity; runtime metadata replaces configured exact identity"
            )

    context_admission = raw.get(
        "context_admission", CONTEXT_ADMISSION_ESTIMATE
    )
    if not isinstance(context_admission, str):
        raise ConfigError(
            f"tier {tid!r}: context_admission must be a string in "
            f"{sorted(VALID_CONTEXT_ADMISSION)}"
        )
    if context_admission not in VALID_CONTEXT_ADMISSION:
        raise ConfigError(
            f"tier {tid!r}: context_admission not in "
            f"{sorted(VALID_CONTEXT_ADMISSION)}"
        )
    if (
        context_admission == CONTEXT_ADMISSION_UPSTREAM
        and metadata_source != METADATA_UPSTREAM
        and not raw_model_identity
        and not has_replicas
    ):
        raise ConfigError(
            f"tier {tid!r}: context_admission='upstream' requires either "
            "metadata_source='upstream' or model_identity=true"
        )

    replicas: tuple[ReplicaMember, ...] = ()
    replica_identity: Optional[ReplicaIdentity] = None
    if has_replicas:
        raw_replicas = raw["replicas"]
        if not isinstance(raw_replicas, list) or not 2 <= len(raw_replicas) <= 16:
            raise ConfigError(
                f"tier {tid!r}: replicas must contain from 2 through 16 member tables"
            )
        errors: list[str] = []
        members: list[ReplicaMember] = []
        seen_member_ids: set[str] = set()
        seen_resource_ids: set[str] = set()
        seen_endpoints: set[tuple[str, str, int, str]] = set()
        host_id: Optional[str] = None
        for member_number, raw_member in enumerate(raw_replicas[:16], start=1):
            parsed_member = _parse_replica_member(
                raw_member, tid, member_number, errors
            )
            if (
                parsed_member.member_id is not None
                and parsed_member.member_id in seen_member_ids
            ):
                errors.append(f"tier {tid!r}: duplicate replica id")
            if (
                parsed_member.resource_id is not None
                and parsed_member.resource_id in seen_resource_ids
            ):
                errors.append(f"tier {tid!r}: duplicate replica resource_id")
            if (
                parsed_member.endpoint is not None
                and parsed_member.endpoint in seen_endpoints
            ):
                errors.append(f"tier {tid!r}: duplicate replica base_url after normalization")
            if host_id is None and parsed_member.host_id is not None:
                host_id = parsed_member.host_id
            elif (
                parsed_member.host_id is not None
                and parsed_member.host_id != host_id
            ):
                errors.append(f"tier {tid!r}: replica members must share one host_id")
            if parsed_member.member_id is not None:
                seen_member_ids.add(parsed_member.member_id)
            if parsed_member.resource_id is not None:
                seen_resource_ids.add(parsed_member.resource_id)
            if parsed_member.endpoint is not None:
                seen_endpoints.add(parsed_member.endpoint)
            if parsed_member.member is not None:
                members.append(parsed_member.member)
        if metadata_source != METADATA_CONFIGURED:
            errors.append(f"tier {tid!r}: replicas require metadata_source='configured'")
        if not raw_model_identity:
            errors.append(f"tier {tid!r}: replicas require model_identity=true")
        if not isinstance(tier_model, str) or not tier_model.strip():
            errors.append(f"tier {tid!r}: replicas require a non-empty model")
        if health_path is None:
            errors.append(f"tier {tid!r}: replicas require health_path")
        if (
            context_admission == CONTEXT_ADMISSION_UPSTREAM
            and metadata_source != METADATA_UPSTREAM
            and not raw_model_identity
        ):
            errors.append(
                f"tier {tid!r}: context_admission='upstream' requires either "
                "metadata_source='upstream' or model_identity=true"
            )
        replica_identity = _parse_replica_identity(
            raw.get("replica_identity"), tid, errors
        )
        if tier_max_concurrency == MAX_CONCURRENCY_AUTO:
            errors.append(
                f"tier {tid!r}: the aggregate max_concurrency \"auto\" is not "
                "supported on replica tiers; set explicit integer ceilings"
            )
        if replica_strategy == "capacity" and any(
            member.max_concurrency is None for member in members
        ):
            errors.append(f"tier {tid!r}: capacity requires max_concurrency on every replica member")
        if errors:
            raise ConfigError("; ".join(errors))
        replicas = tuple(members)
    elif "replica_identity" in raw:
        raise ConfigError(f"tier {tid!r}: replica_identity is valid only with replicas")

    prefill_offload: Optional[PrefillOffloadConfig] = None
    raw_prefill = raw.get("prefill_offload")
    if raw_prefill is not None:
        if privacy != PRIVACY_LOCAL:
            raise ConfigError(
                f"tier {tid!r}: prefill_offload is supported only for local tiers"
            )
        if has_replicas:
            raise ConfigError(
                f"tier {tid!r}: prefill_offload is valid only with a direct base_url (not replicas)"
            )
        prefill_offload = _parse_prefill_offload(raw_prefill, tid, base_url)

    thinking_budget_field = raw.get("thinking_budget_field")
    if "thinking_budget_field" in raw:
        if thinking_budget_field != "thinking_token_budget":
            raise ConfigError(f"tier {tid!r}: unsupported thinking_budget_field")
        if (privacy != PRIVACY_LOCAL or dialect != DIALECT_OPENAI or has_replicas
                or metadata_source != METADATA_CONFIGURED or not (tier_model or "").strip()
                or (prefill_offload is not None and prefill_offload.enabled)):
            raise ConfigError(f"tier {tid!r}: thinking_budget_field needs a fixed local OpenAI endpoint and model")
        _normalized_replica_endpoint(base_url, f"tier {tid!r}: base_url")
        defaults = extra_body_defaults or {}
        overrides = extra_body or {}
        controls = {**defaults, **overrides}
        if "model" in controls:
            raise ConfigError(f"tier {tid!r}: a budget-enabled tier cannot override its model")
        try:
            # Validate each layer, then apply the hard total even if it uses the other alias.
            default_total = validate_budget_layer(defaults)
            override_total = validate_budget_layer(overrides)
            if "thinking_budget" in controls:
                validate_enabled_thinking(controls)
                for limit in (override_total or default_total, tier_max_output_tokens):
                    if limit is not None and controls["thinking_budget"] >= limit:
                        raise ValueError("configured thinking_budget must be below the output limit")
        except ValueError as exc:
            raise ConfigError(f"tier {tid!r}: {exc}") from exc

    return Tier(
        id=tid,
        base_url=base_url,
        dialect=dialect,
        context_limit=context_limit,
        privacy=privacy,
        tool_support=tool_support,
        auth_env=auth_env,
        model=tier_model or None,
        metadata_source=metadata_source,
        context_admission=context_admission,
        extra_body=extra_body,
        extra_body_defaults=extra_body_defaults,
        strip_reasoning_history=strip_reasoning_history,
        engine=engine,
        quantization=quantization,
        params=params,
        timeout=tier_timeout,
        max_concurrency=tier_max_concurrency,
        max_output_tokens=tier_max_output_tokens,
        health_path=health_path,
        model_identity=raw_model_identity,
        replicas=replicas,
        replica_identity=replica_identity,
        replica_strategy=replica_strategy,
        prefill_offload=prefill_offload,
        thinking_budget_field=thinking_budget_field,
    )


def _parse_purpose_model(raw: object) -> PurposeModel:
    """Parse + validate one ``[[router.purpose_models]]`` table (T010).

    Mirrors :func:`_parse_tier`'s validation stance: typed errors naming the
    entry, env-var-NAME-only auth references, http(s)-only base URLs.
    """
    if not isinstance(raw, dict):
        raise ConfigError(
            f"purpose_models entry must be a table, got {type(raw).__name__}"
        )

    pid = raw.get("id")
    if not isinstance(pid, str) or not pid:
        raise ConfigError(
            f"purpose model id must be a non-empty string, got {pid!r}"
        )

    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in VALID_PURPOSE_KINDS:
        raise ConfigError(
            f"purpose model {pid!r}: kind {kind!r} not in "
            f"{sorted(VALID_PURPOSE_KINDS)}"
        )

    model = raw.get("model")
    if not isinstance(model, str) or not model:
        raise ConfigError(
            f"purpose model {pid!r}: model must be a non-empty string (the "
            f"serve's --served-model-name), got {model!r}"
        )

    base_url = raw.get("base_url")
    if not isinstance(base_url, str) or not base_url.lower().startswith(
        ("http://", "https://")
    ):
        raise ConfigError(
            f"purpose model {pid!r}: base_url must be an http:// or https:// "
            f"URL (got {base_url!r}); file://, ftp://, and other schemes are "
            f"rejected to prevent SSRF and local-file access"
        )

    auth_env = raw.get("auth_env")
    if auth_env is not None:
        _validate_auth_env(auth_env, f"purpose model {pid!r}: auth_env")

    raw_timeout = raw.get("timeout")
    timeout: Optional[float] = None
    if raw_timeout is not None:
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or raw_timeout <= 0
            or not math.isfinite(raw_timeout)
        ):
            raise ConfigError(
                f"purpose model {pid!r}: timeout must be a positive number of "
                f"seconds or absent, got {raw_timeout!r}"
            )
        timeout = float(raw_timeout)

    return PurposeModel(
        id=pid,
        kind=kind,
        model=model,
        base_url=base_url,
        auth_env=auth_env,
        timeout=timeout,
    )


def _validate_route_origin(base_url: object, label: str) -> str:
    """SSRF guard shared by audio and realtime routes.

    Only credential-free http(s) origins on 127.0.0.1, host.docker.internal,
    RFC1918 or tailnet literals pass; ``localhost`` and public, link-local,
    wildcard or alternate-loopback hosts are rejected.
    """
    if not isinstance(base_url, str) or not base_url.lower().startswith(
        ("http://", "https://")
    ):
        raise ConfigError(
            f"{label}: base_url must be an http:// or "
            f"https:// URL (got {base_url!r}); file://, ftp://, and other "
            "schemes are rejected to prevent SSRF and local-file access"
        )
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in base_url):
        raise ConfigError(
            f"{label}: base_url must not contain whitespace or control characters"
        )
    parsed_url = urllib.parse.urlparse(base_url)
    try:
        port = parsed_url.port
    except ValueError as exc:
        raise ConfigError(
            f"{label}: base_url has an invalid port"
        ) from exc
    if port is not None and not (1 <= port <= 65535):
        raise ConfigError(
            f"{label}: base_url port must be from 1 through 65535"
        )
    hostname = (parsed_url.hostname or "").lower()
    if (
        not hostname
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.query
        or parsed_url.fragment
    ):
        raise ConfigError(
            f"{label}: base_url must name a credential-free "
            "origin without query strings or fragments"
        )
    if hostname == "localhost":
        raise ConfigError(
            f"{label}: base_url must use 127.0.0.1 or "
            "host.docker.internal, never localhost"
        )
    if hostname != "host.docker.internal":
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            raise ConfigError(
                f"{label}: base_url host must be "
                "host.docker.internal or a literal private/tailnet IP address"
            ) from None
        allowed_networks = (
            ipaddress.ip_network("10.0.0.0/8"),
            ipaddress.ip_network("172.16.0.0/12"),
            ipaddress.ip_network("192.168.0.0/16"),
            ipaddress.ip_network("100.64.0.0/10"),
        )
        if str(address) != "127.0.0.1" and not any(
            address in network for network in allowed_networks
        ):
            raise ConfigError(
                f"{label}: base_url host must be 127.0.0.1, "
                "RFC1918, or tailnet; public, link-local, wildcard, and "
                "alternate loopback upstreams are not allowed"
            )
    return base_url


def _parse_audio_route(raw: object) -> AudioRoute:
    """Parse one ``[[router.audio_routes]]`` table.

    The table is intentionally small and declarative: callers address an
    audio purpose or route id, never a raw upstream URL or model name.  Audio
    serve lifecycle stays in ``anvil-serving voice``; this schema owns only
    ingress routing and contract normalization.
    """
    if not isinstance(raw, dict):
        raise ConfigError(
            f"audio_routes entry must be a table, got {type(raw).__name__}"
        )

    route_id = raw.get("id")
    if not isinstance(route_id, str) or not route_id:
        raise ConfigError(
            f"audio route id must be a non-empty string, got {route_id!r}"
        )

    purpose = raw.get("purpose")
    if not isinstance(purpose, str) or purpose not in VALID_AUDIO_PURPOSES:
        raise ConfigError(
            f"audio route {route_id!r}: purpose {purpose!r} not in "
            f"{sorted(VALID_AUDIO_PURPOSES)}"
        )

    model = raw.get("model")
    if not isinstance(model, str) or not model:
        raise ConfigError(
            f"audio route {route_id!r}: model must be a non-empty string "
            f"(the upstream served model name), got {model!r}"
        )

    base_url = _validate_route_origin(raw.get("base_url"), f"audio route {route_id!r}")

    raw_timeout = raw.get("timeout")
    timeout: Optional[float] = None
    if raw_timeout is not None:
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or raw_timeout <= 0
            or not math.isfinite(raw_timeout)
        ):
            raise ConfigError(
                f"audio route {route_id!r}: timeout must be a positive number "
                f"of seconds or absent, got {raw_timeout!r}"
            )
        timeout = float(raw_timeout)

    source_sample_rate = raw.get("source_sample_rate")
    if purpose == AUDIO_TTS:
        if (
            isinstance(source_sample_rate, bool)
            or not isinstance(source_sample_rate, int)
            or not (8_000 <= source_sample_rate <= 192_000)
        ):
            raise ConfigError(
                f"audio route {route_id!r}: TTS source_sample_rate must be a "
                f"integer from 8000 through 192000, got {source_sample_rate!r}"
            )
    elif source_sample_rate is not None:
        raise ConfigError(
            f"audio route {route_id!r}: source_sample_rate is valid only for TTS"
        )

    auth_env = raw.get("auth_env")
    if auth_env is not None:
        _validate_auth_env(auth_env, f"audio route {route_id!r}: auth_env", detailed=False)

    default = raw.get("default", False)
    if not isinstance(default, bool):
        raise ConfigError(
            f"audio route {route_id!r}: default must be a boolean (true/false)"
        )

    return AudioRoute(
        id=route_id,
        purpose=purpose,
        model=model,
        base_url=base_url,
        source_sample_rate=source_sample_rate,
        timeout=timeout,
        auth_env=auth_env,
        default=default,
    )


def _parse_realtime_route(raw: object) -> RealtimeRoute:
    """Parse one ``[[router.realtime_routes]]`` table (ADR-0050)."""
    if not isinstance(raw, dict):
        raise ConfigError(
            f"realtime_routes entry must be a table, got {type(raw).__name__}"
        )
    _reject_unknown_keys(raw, _REALTIME_ROUTE_KEYS, "realtime route")
    route_id = raw.get("id")
    if not isinstance(route_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", route_id) is None:
        raise ConfigError(
            f"realtime route id must be 1-64 letters, digits, '.', '_' or '-', got {route_id!r}"
        )
    label = f"realtime route {route_id!r}"
    base_url = _validate_route_origin(raw.get("base_url"), label)
    auth_env = raw.get("auth_env")
    if auth_env is not None:
        _validate_auth_env(auth_env, f"{label}: auth_env", detailed=False)
    health_path = raw.get("health_path", "/healthz")
    if (
        not isinstance(health_path, str)
        or not health_path.startswith("/")
        or health_path.startswith("//")
        or "?" in health_path
        or "#" in health_path
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in health_path)
    ):
        raise ConfigError(
            f"{label}: health_path must be an absolute URL path without query, fragment, "
            f"whitespace, or control characters, got {health_path!r}"
        )
    default = raw.get("default", False)
    if not isinstance(default, bool):
        raise ConfigError(f"{label}: default must be a boolean (true/false)")
    return RealtimeRoute(id=route_id, base_url=base_url, auth_env=auth_env,
                         health_path=health_path, default=default)


def _parse_memory_route(raw: object) -> MemoryRoute:
    """Parse one explicit, device-bound ``[[router.memory_routes]]`` table."""
    if not isinstance(raw, dict):
        raise ConfigError(
            f"memory_routes entry must be a table, got {type(raw).__name__}"
        )
    _reject_unknown_keys(raw, _MEMORY_ROUTE_KEYS, "memory route")

    alias = raw.get("alias")
    if not isinstance(alias, str):
        raise ConfigError(f"memory route alias must be a string, got {alias!r}")
    alias = normalize_model_alias(alias)
    if _MEMORY_ALIAS_RE.fullmatch(alias) is None:
        raise ConfigError(
            "memory route alias must start with a letter and contain only "
            "ASCII letters, digits, dots, hyphens, or underscores (up to 128 characters)"
        )

    access_file = raw.get("access_file")
    if access_file is not None:
        if (not isinstance(access_file, str) or not os.path.isabs(access_file)
                or any(c in access_file for c in "\x00\r\n")
                or "principal" in raw or "bank" in raw):
            raise ConfigError("memory access_file requires an absolute path and replaces principal and bank")
    principal = "connect" if access_file is not None else raw.get("principal")
    if (
        not isinstance(principal, str)
        or principal == "_legacy"
        or _REPLICA_ID_RE.fullmatch(principal) is None
    ):
        raise ConfigError("memory route principal must be a device key_id, never _legacy")

    backend = raw.get("backend")
    if not isinstance(backend, str) or backend not in {"hindsight", "hermes"}:
        raise ConfigError("memory route backend must be 'hindsight' or 'hermes'")

    bank = "connect" if access_file is not None else raw.get("bank")
    if not isinstance(bank, str) or _REPLICA_ID_RE.fullmatch(bank) is None:
        raise ConfigError("memory route bank must be an identifier")

    from ..connect.memory_backend import origin
    try:
        base_url = origin(raw.get("base_url"))
    except ValueError as exc:
        raise ConfigError("memory route base_url: " + str(exc)) from exc

    auth_env = raw.get("auth_env")
    _validate_auth_env(auth_env, f"memory route {alias!r}: auth_env", detailed=False)
    timeout = raw.get("timeout", 120.0)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or not 1 <= timeout <= 300
    ):
        raise ConfigError("memory route timeout must be a finite number from 1 through 300 seconds")
    return MemoryRoute(
        alias=alias,
        principal=principal,
        backend=backend,
        bank=bank,
        base_url=base_url,
        auth_env=auth_env,
        timeout=float(timeout),
        access_file=access_file,
    )


def _parse_memory_policy(raw: object) -> MemoryPolicyConfig:
    if not isinstance(raw, dict):
        raise ConfigError("[router.memory_policy] must be a table")
    _reject_unknown_keys(raw, _MEMORY_POLICY_KEYS, "[router.memory_policy]")
    paths = []
    for name in ("directory", "witness_directory", "workflow_directory"):
        if name == "workflow_directory" and name not in raw:
            continue
        value = raw.get(name)
        if (not isinstance(value, str) or not posixpath.isabs(value) or value.startswith("//")
                or any(character in value for character in "\x00\r\n") or ".." in PurePosixPath(value).parts):
            raise ConfigError(f"[router.memory_policy].{name} must be an absolute POSIX path without traversal")
        paths.append(PurePosixPath(value))
    directory, witness = paths[:2]
    if any(left == right or left in right.parents or right in left.parents
           for index, left in enumerate(paths) for right in paths[index + 1:]):
        raise ConfigError("[router.memory_policy] requires distinct, non-overlapping policy, witness and workflow directories")
    gid = raw.get("reader_gid")
    if type(gid) is not int or gid < 0:
        raise ConfigError("[router.memory_policy].reader_gid must be a nonnegative integer")
    raw_bindings = raw.get("bot_workflows", [])
    if type(raw_bindings) is not list or len(raw_bindings) > 32:
        raise ConfigError("[router.memory_policy].bot_workflows must be a bounded array")
    bindings = []
    for entry in raw_bindings:
        if (type(entry) is not dict or set(entry) != {"bot_subject", "source_bank", "reviewer_subject", "target_bank"}
                or type(entry["bot_subject"]) is not str or not re.fullmatch(r"bot:[A-Za-z0-9_.:-]{1,124}", entry["bot_subject"])
                or type(entry["reviewer_subject"]) is not str or not re.fullmatch(r"human:[0-9a-f]{64}", entry["reviewer_subject"])
                or any(type(entry[name]) is not str or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", entry[name])
                       for name in ("source_bank", "target_bank"))
                or "fleet-imported" in (entry["source_bank"], entry["target_bank"])
                or entry["source_bank"] == entry["target_bank"]):
            raise ConfigError("invalid bot workflow binding")
        bindings.append(BotWorkflowBinding(**entry))
    if bindings and "workflow_directory" not in raw:
        raise ConfigError("bot workflows require a workflow directory")
    if len({binding.bot_subject for binding in bindings}) != len(bindings):
        raise ConfigError("bot workflows require unique bot subjects")
    return MemoryPolicyConfig(str(directory), str(witness), gid, str(paths[2]) if len(paths) > 2 else None,
                              tuple(bindings))


def _parse_router_config(
    data: Mapping[str, Any], path: str, *, media_gateway_enabled: bool = False,
    server_config: ServerConfig | None = None,
) -> RouterConfig:
    router = data.get("router")
    if not isinstance(router, dict):
        raise ConfigError(f"no [router] block in {path}")
    _reject_unknown_keys(router, _ROUTER_KEYS, "[router]")

    raw_tiers = router.get("tiers", [])
    if not isinstance(raw_tiers, list):
        raise ConfigError(f"[router].tiers must be a list of tables in {path}")

    tiers: list[Tier] = []
    seen_ids: set[str] = set()
    for raw in raw_tiers:
        tier = _parse_tier(raw)
        if tier.id in seen_ids:
            raise ConfigError(f"duplicate tier id: {tier.id!r}")
        seen_ids.add(tier.id)
        tiers.append(tier)

    if not tiers and not media_gateway_enabled:
        raise ConfigError(f"[router].tiers is empty in {path}")

    # ``model_routes`` is the complete chat vocabulary.  Each capability alias selects
    # exactly one local tier; there is no inferred/preset fallback path.
    raw_model_routes = router.get("model_routes")
    if not isinstance(raw_model_routes, dict):
        if media_gateway_enabled and raw_model_routes is None:
            raw_model_routes = {}
        else:
            raise ConfigError(
                f"[router].model_routes must be a non-empty table in {path}"
            )
    if not raw_model_routes and not media_gateway_enabled:
        raise ConfigError(f"[router].model_routes must declare at least one capability alias in {path}")

    model_routes: dict[str, str] = {}
    seen_model_aliases: set[str] = set()
    tiers_by_id = {tier.id: tier for tier in tiers}

    def _route_items(table: Mapping[str, object], prefix: str = ""):
        for raw_alias, target in table.items():
            alias = f"{prefix}.{raw_alias}" if prefix else raw_alias
            if isinstance(target, dict):
                yield from _route_items(target, alias)
            else:
                yield alias, target

    # TOML parses an unquoted ``llm.primary = "tier"`` as nested tables.
    # Flatten it so both that natural spelling and a quoted literal key express
    # the same configured capability alias.
    for alias, tier_id in _route_items(raw_model_routes):
        if not isinstance(alias, str) or not normalize_model_alias(alias):
            raise ConfigError(
                f"capability alias must be a non-empty string, got {alias!r}"
            )
        normalized_alias = normalize_model_alias(alias)
        if normalized_alias in seen_model_aliases:
            raise ConfigError(
                f"duplicate capability alias (case-insensitive): {alias!r}"
            )
        if not isinstance(tier_id, str) or tier_id not in seen_ids:
            raise ConfigError(
                f"model route {alias!r} references unknown tier id: {tier_id!r}"
            )
        if tiers_by_id[tier_id].privacy != "local":
            raise ConfigError(
                f"model route {alias!r} must target a privacy='local' tier"
            )
        seen_model_aliases.add(normalized_alias)
        model_routes[normalized_alias] = tier_id

    unaddressable = sorted(seen_ids - set(model_routes.values()))
    if unaddressable:
        raise ConfigError(
            "every chat tier must be named by [router].model_routes; "
            f"unaddressable tiers: {unaddressable}"
        )

    # The gateway's one fallback is declared per alias and validated closed:
    # known aliases, two different tiers, a direct source, and never a chain.
    raw_redirects = router.get("unavailable_redirects", {})
    if not isinstance(raw_redirects, dict):
        raise ConfigError(f"[router].unavailable_redirects must be a table in {path}")
    unavailable_redirects: dict[str, str] = {}
    for alias, target in _route_items(raw_redirects):
        source = normalize_model_alias(alias) if isinstance(alias, str) else ""
        destination = normalize_model_alias(target) if isinstance(target, str) else ""
        for name, value in ((alias, source), (target, destination)):
            if value not in model_routes:
                raise ConfigError(
                    f"unavailable redirect {alias!r} references unknown capability alias: {name!r}"
                )
        if source in unavailable_redirects:
            raise ConfigError(
                f"duplicate unavailable redirect (case-insensitive): {alias!r}"
            )
        if model_routes[source] == model_routes[destination]:
            raise ConfigError(
                f"unavailable redirect {alias!r} must name an alias of a different tier"
            )
        if tiers_by_id[model_routes[source]].thinking_budget_field:
            raise ConfigError("budget-enabled tiers require direct routes and cannot be redirect sources")
        if tiers_by_id[model_routes[source]].replicas:
            raise ConfigError(
                f"unavailable redirect {alias!r} requires a direct source tier; "
                "a replica tier never redirects"
            )
        if not tiers_by_id[model_routes[source]].health_path:
            raise ConfigError(
                f"unavailable redirect {alias!r} requires health_path on its source tier; "
                "a tier with no readiness probe always reads ready, so the redirect could never fire"
            )
        unavailable_redirects[source] = destination
    chained = sorted(set(unavailable_redirects) & set(unavailable_redirects.values()))
    if chained:
        raise ConfigError(
            "an unavailable redirect target must not itself redirect (one hop only); "
            f"chained aliases: {chained}"
        )

    # HTTP status returned when the selected tier is unavailable.
    # Default 503 lets an upstream client apply its own transport retry policy.
    raw_exhaustion_status = router.get("exhaustion_status", 503)
    if (
        isinstance(raw_exhaustion_status, bool)
        or not isinstance(raw_exhaustion_status, int)
        or not (100 <= raw_exhaustion_status <= 599)
    ):
        raise ConfigError(
            f"[router].exhaustion_status must be an HTTP status integer "
            f"(100-599, default 503) in {path}"
        )
    exhaustion_status: int = raw_exhaustion_status

    # Transport timeout in seconds used to build local relay backends. The
    # default stays short (20s) so a hung or cold serve fails promptly. bool is
    # a subclass of int, so reject it explicitly.
    raw_relay_timeout = router.get("relay_timeout", 20.0)
    if (
        isinstance(raw_relay_timeout, bool)
        or not isinstance(raw_relay_timeout, (int, float))
        or raw_relay_timeout <= 0
        or not math.isfinite(raw_relay_timeout)
    ):
        raise ConfigError(
            f"[router].relay_timeout must be a positive number of seconds "
            f"(default 20.0) in {path}"
        )
    relay_timeout: float = float(raw_relay_timeout)

    def _positive_seconds(key: str, default: float) -> float:
        raw_value = router.get(key, default)
        if (
            isinstance(raw_value, bool)
            or not isinstance(raw_value, (int, float))
            or raw_value <= 0
        ):
            raise ConfigError(
                f"[router].{key} must be a positive number of seconds "
                f"(default {default}) in {path}"
            )
        return float(raw_value)

    # ``purpose_models`` (gpu-reservations:T010 / ADR-0017 §7): non-chat
    # inference serves routed by model name on /v1/embeddings + /v1/rerank.
    # Absent -> empty -> those endpoints stay 404 (existing behaviour).
    raw_purpose = router.get("purpose_models", [])
    if not isinstance(raw_purpose, list):
        raise ConfigError(
            f"[router].purpose_models must be a list of tables in {path}"
        )
    purpose_models: list[PurposeModel] = []
    seen_purpose_ids: set[str] = set()
    seen_purpose_keys: set[tuple[str, str]] = set()
    for raw in raw_purpose:
        pm = _parse_purpose_model(raw)
        if pm.id in seen_purpose_ids or pm.id in seen_ids:
            raise ConfigError(
                f"duplicate purpose model id: {pm.id!r} (purpose model ids "
                f"share the audit-trail namespace with tier ids and must be "
                f"unique across both)"
            )
        # One serve per (kind, model): the model name is the routing key for a
        # purpose surface, so a duplicate would be ambiguous.
        key = (pm.kind, pm.model)
        if key in seen_purpose_keys:
            raise ConfigError(
                f"duplicate purpose model routing key: kind={pm.kind!r} "
                f"model={pm.model!r} (each {pm.kind} model name may map to "
                f"exactly one serve)"
            )
        seen_purpose_ids.add(pm.id)
        seen_purpose_keys.add(key)
        purpose_models.append(pm)

    # ``audio_routes``: optional topology-owned Anvil Voice STT/TTS routes behind
    # the Capability Gateway's normalized JSON /v1/audio/* surface. Unlike purpose models, callers
    # select a purpose (or explicit route id), not the upstream model.  Multiple
    # routes may share a purpose, but purpose-only selection must have exactly
    # one default route (a lone route is its own default).
    raw_audio = router.get("audio_routes", [])
    if not isinstance(raw_audio, list):
        raise ConfigError(
            f"[router].audio_routes must be a list of tables in {path}"
        )
    audio_routes: list[AudioRoute] = []
    seen_audio_ids: set[str] = set()
    audio_by_purpose: dict[str, list[AudioRoute]] = {}
    for raw in raw_audio:
        audio_route = _parse_audio_route(raw)
        if (
            audio_route.id in seen_ids
            or audio_route.id in seen_purpose_ids
            or audio_route.id in seen_audio_ids
        ):
            raise ConfigError(
                f"duplicate audio route id: {audio_route.id!r} (audio route ids "
                "share the audit-trail namespace with tiers and purpose models)"
            )
        seen_audio_ids.add(audio_route.id)
        audio_routes.append(audio_route)
        audio_by_purpose.setdefault(audio_route.purpose, []).append(audio_route)

    for audio_purpose, routes in audio_by_purpose.items():
        default_count = sum(1 for route in routes if route.default)
        if len(routes) > 1 and default_count != 1:
            raise ConfigError(
                f"audio purpose {audio_purpose!r} has {len(routes)} routes; "
                "exactly one must set default = true for purpose-only routing"
            )
        if len(routes) == 1 and default_count > 1:  # defensive, unreachable
            raise ConfigError(
                f"audio purpose {audio_purpose!r} has more than one default route"
            )

    raw_realtime = router.get("realtime_routes", [])
    if not isinstance(raw_realtime, list):
        raise ConfigError(f"[router].realtime_routes must be a list of tables in {path}")
    realtime_routes: list[RealtimeRoute] = []
    for raw in raw_realtime:
        realtime_route = _parse_realtime_route(raw)
        if realtime_route.id in seen_ids | seen_purpose_ids | seen_audio_ids | {r.id for r in realtime_routes}:
            raise ConfigError(
                f"duplicate realtime route id: {realtime_route.id!r} (route ids share the "
                "audit-trail namespace with tiers, purpose models and audio routes)"
            )
        realtime_routes.append(realtime_route)
    realtime_defaults = sum(1 for route in realtime_routes if route.default)
    if len(realtime_routes) > 1 and realtime_defaults != 1:
        raise ConfigError(
            f"[router].realtime_routes has {len(realtime_routes)} routes; exactly one "
            "must set default = true"
        )
    realtime_max_concurrency = router.get("realtime_max_concurrency", 4)
    if (
        isinstance(realtime_max_concurrency, bool)
        or not isinstance(realtime_max_concurrency, int)
        or not (1 <= realtime_max_concurrency <= 64)
    ):
        raise ConfigError(
            f"[router].realtime_max_concurrency must be an integer from 1 through 64 in {path}"
        )

    def _audio_limit(key: str, default: int) -> int:
        value = router.get(key, default)
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not (1024 <= value <= _MAX_AUDIO_GATEWAY_BYTES)
        ):
            raise ConfigError(
                f"[router].{key} must be an integer from 1024 through "
                f"{_MAX_AUDIO_GATEWAY_BYTES} in {path}"
            )
        return value

    audio_max_input_bytes = _audio_limit("audio_max_input_bytes", 4 * 1024 * 1024)
    audio_max_output_bytes = _audio_limit("audio_max_output_bytes", 4 * 1024 * 1024)
    audio_max_text_chars = _audio_limit("audio_max_text_chars", 16 * 1024)
    raw_audio_max_concurrency = router.get("audio_max_concurrency", 4)
    if (
        isinstance(raw_audio_max_concurrency, bool)
        or not isinstance(raw_audio_max_concurrency, int)
        or not (1 <= raw_audio_max_concurrency <= 16)
    ):
        raise ConfigError(
            f"[router].audio_max_concurrency must be an integer from 1 through 16 "
            f"in {path}"
        )

    raw_memory = router.get("memory_routes", [])
    if not isinstance(raw_memory, list) or len(raw_memory) > 128:
        raise ConfigError("[router].memory_routes must be a list of at most 128 tables")
    memory_routes: list[MemoryRoute] = []
    seen_memory_routes: set[tuple[str, str]] = set()
    for raw in raw_memory:
        memory_route = _parse_memory_route(raw)
        route_key = (memory_route.alias, memory_route.principal)
        if route_key in seen_memory_routes:
            raise ConfigError(
                "duplicate memory route alias and principal (case-insensitive alias)"
            )
        seen_memory_routes.add(route_key)
        memory_routes.append(memory_route)
    if memory_routes and (
        server_config is None
        or server_config.auth_env is None
        or server_config.api_keys_path is None
    ):
        raise ConfigError("memory routes require [server].auth_env and [server].api_keys_path")

    memory_policy = (
        _parse_memory_policy(router["memory_policy"]) if "memory_policy" in router else None
    )
    if memory_policy is not None and memory_policy.workflow_directory is not None and not memory_routes:
        raise ConfigError("[router.memory_policy].workflow_directory requires memory routes")

    availability_probe_interval = _positive_seconds(
        "availability_probe_interval", 5.0
    )
    availability_probe_timeout = _positive_seconds(
        "availability_probe_timeout", 1.0
    )
    raw_probe_max_bytes = router.get("availability_probe_max_bytes", 64 * 1024)
    if (
        isinstance(raw_probe_max_bytes, bool)
        or not isinstance(raw_probe_max_bytes, int)
        or not (256 <= raw_probe_max_bytes <= 1024 * 1024)
    ):
        raise ConfigError(
            f"[router].availability_probe_max_bytes must be an integer from "
            f"256 through 1048576 in {path}"
        )

    return RouterConfig(
        tiers=tuple(tiers),
        model_routes=MappingProxyType(model_routes),
        exhaustion_status=exhaustion_status,
        relay_timeout=relay_timeout,
        availability_probe_interval=availability_probe_interval,
        availability_probe_timeout=availability_probe_timeout,
        availability_probe_max_bytes=raw_probe_max_bytes,
        purpose_models=tuple(purpose_models),
        audio_routes=tuple(audio_routes),
        audio_max_input_bytes=audio_max_input_bytes,
        audio_max_output_bytes=audio_max_output_bytes,
        audio_max_text_chars=audio_max_text_chars,
        audio_max_concurrency=raw_audio_max_concurrency,
        realtime_routes=tuple(realtime_routes),
        realtime_max_concurrency=realtime_max_concurrency,
        memory_routes=tuple(memory_routes),
        unavailable_redirects=MappingProxyType(unavailable_redirects),
        memory_policy=memory_policy,
    )


def _parse_snapshot(raw: bytes, path: str, *, container_paths: bool = False) -> tuple[RouterConfig, ServerConfig]:
    if type(raw) is not bytes:
        raise ConfigError("router config bytes must be an exact bytes value")
    if len(raw) > MAX_ROUTER_CONFIG_BYTES:
        raise ConfigError(
            f"router config {path!r} exceeds the maximum byte size "
            f"({MAX_ROUTER_CONFIG_BYTES})"
        )
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"invalid TOML in router config {path!r}: {exc}") from exc
    server_config = _parse_server_config(data, path, container_paths=container_paths)
    router_config = _parse_router_config(
        data,
        path,
        media_gateway_enabled=server_config.media_principal is not None,
        server_config=server_config,
    )
    return router_config, server_config


def load_bytes(raw: bytes) -> RouterConfig:
    """Load a complete router config from one bounded, exact byte snapshot."""
    return _parse_snapshot(raw, "<bytes>")[0]


def load(path: str) -> RouterConfig:
    """Load + validate the ``[router]`` block of the TOML config at ``path``.

    Never reads ``os.environ`` for a secret and never requires any secret to be
    set: it only records each tier's ``auth_env`` env-var NAME.
    """
    return load_snapshot(path)[0]


def load_snapshot(path: str, *, container_paths: bool = False) -> tuple[RouterConfig, ServerConfig, bytes]:
    """Bind routes, server policy and the revision digest to the same file read."""
    path = os.path.expanduser(path)
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_ROUTER_CONFIG_BYTES + 1)
    except OSError as exc:
        raise ConfigError(f"cannot read router config {path!r}: {exc}") from exc
    router, server = _parse_snapshot(raw, path, container_paths=container_paths)
    return router, server, raw
