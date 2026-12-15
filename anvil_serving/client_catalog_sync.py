"""Fail-closed router capability reconciliation for Mini-side LLM clients."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_OPENCLAW_CONFIG = "~/.openclaw/openclaw.json"
DEFAULT_HERMES_CONFIG = "~/.hermes/config.yaml"
DEFAULT_HERMES_BIN = "~/.local/bin/hermes"
DEFAULT_HERMES_HOME = "~/.hermes"
DEFAULT_HERMES_MEDIA_SKILL = "~/.hermes/skills/anvil-media/SKILL.md"
DEFAULT_PI_MEDIA_MCP = "~/.pi/agent/mcp.json"
DEFAULT_PI_MEDIA_BACKUP_ROOT = "~/.anvil-serving/backups/pi-media"
DEFAULT_HERMES_MEDIA_BACKUP_ROOT = "~/.anvil-serving/backups/hermes-media"
DEFAULT_PI_MODELS = "~/.pi/agent/models.json"
DEFAULT_PI_SETTINGS = "~/.pi/agent/settings.json"
DEFAULT_STATE = "~/.anvil-serving/state/client-catalog.json"
DEFAULT_BACKUP_ROOT = "~/.anvil-serving/backups/client-catalog"
DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_ROUTE_SNAPSHOT_RETRIES = 3
PI_ALIASES = ("llm.primary", "llm.secondary", "vision.general", "vision.ocr")
OPENCLAW_EXCLUDED_ALIASES = frozenset({"llm.auxiliary"})
COMPACTION_EXCLUDED_ALIASES = frozenset({"llm.voice"})
CLIENT_TARGETS = ("openclaw", "hermes", "pi")
HERMES_PROFILE_KEYS = (
    "model",
    "compression",
    "auxiliary.vision",
    "auxiliary.compression",
    "providers",
    "custom_providers",
)
HERMES_LEGACY_TEXT_ALIASES = ("llm.primary", "llm.secondary")
HERMES_MEDIA_TOOLS = (
    "media_capabilities",
    "media_workflow_list",
    "media_workflow_show",
    "media_workflow_validate",
    "media_workflow_prepare",
    "media_workflow_run",
    "media_job_status",
    "media_job_cancel",
    "media_artifact_inspect",
)
PI_ANVIL_COMPAT = {
    "maxTokensField": "max_tokens",
    "sendSessionAffinityHeaders": True,
    "sessionAffinityFormat": "openai",
    "supportsDeveloperRole": False,
    "supportsReasoningEffort": True,
    "supportsStore": False,
    "supportsUsageInStreaming": True,
    "thinkingFormat": "openai",
}
_PI_REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
_PI_THINKING_MAP_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def _supported_reasoning_efforts(model: Mapping) -> tuple[str, ...]:
    """Return the router-declared effort set in its published order.

    The capability payload is deliberately permissive about future effort names.
    Clients retain that published declaration in their model ``compat`` block;
    Pi's narrower map is derived separately below.
    """
    compat = model.get("compat")
    if not isinstance(compat, Mapping) or "supportedReasoningEfforts" not in compat:
        return ()
    efforts = compat["supportedReasoningEfforts"]
    if (
        not efforts
        or any(
            not isinstance(effort, str) or effort not in _PI_REASONING_EFFORTS
            for effort in efforts
        )
        or len(set(efforts)) != len(efforts)
    ):
        raise ClientCatalogError(
            "router supportedReasoningEfforts must be a unique non-empty Pi level list"
        )
    return tuple(efforts)


def _pi_thinking_level_map(model: Mapping) -> dict[str, str | None]:
    """Map Pi's named levels to only router-declared reasoning efforts.

    Pi has user-facing ``minimal``, ``high``, and ``max`` levels while the
    routed model can declare a smaller OpenAI-compatible effort set.  This is
    a capability translation, not a model- or engine-specific policy.
    """
    supported = set(_supported_reasoning_efforts(model))
    mapping: dict[str, str | None] = {"off": None}
    for level in _PI_THINKING_MAP_LEVELS[1:]:
        if level in supported:
            mapping[level] = level
        elif level == "minimal" and "low" in supported:
            mapping[level] = "low"
        elif level in {"high", "max"} and "xhigh" in supported:
            mapping[level] = "xhigh"
        elif level == "xhigh" and "max" in supported:
            mapping[level] = "max"
        else:
            mapping[level] = None
    return mapping


class ClientCatalogError(ValueError):
    """A remote catalog or local client invariant failed before mutation."""


def _normalize_clients(value: str) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise ClientCatalogError("clients must be a comma-separated string")
    requested = [item.strip() for item in value.split(",") if item.strip()]
    invalid = sorted(set(requested) - set(CLIENT_TARGETS))
    if not requested or invalid:
        raise ClientCatalogError(
            "clients must select one or more of: openclaw, hermes, pi"
        )
    return tuple(target for target in CLIENT_TARGETS if target in requested)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _safe_base_url(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ClientCatalogError("base_url must be a non-empty http(s) URL ending in /v1")
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ClientCatalogError("base_url must be a non-empty http(s) URL ending in /v1")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ClientCatalogError("base_url must not contain credentials, a query, or a fragment")
    if parsed.path.rstrip("/") != "/v1":
        raise ClientCatalogError("base_url must end in exactly /v1")
    host = (parsed.hostname or "").lower().rstrip(".")
    if host == "localhost":
        raise ClientCatalogError("base_url must use 127.0.0.1 instead of localhost")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Credential-bearing discovery permits only a TLS-authenticated
        # tailnet name when the address class cannot be proven from the URL.
        # This prevents a typo or hostile public hostname from receiving the
        # router bearer token.
        if parsed.scheme != "https" or not host.endswith(".ts.net"):
            raise ClientCatalogError(
                "hostname base_url must be an HTTPS tailnet .ts.net name"
            ) from None
    else:
        tailnet = address.version == 4 and address in ipaddress.ip_network("100.64.0.0/10")
        if (
            not (address.is_loopback or address.is_private or tailnet)
            or address.is_unspecified
            or address.is_multicast
        ):
            raise ClientCatalogError(
                "base_url host must be loopback, private, or tailnet-safe"
            )
    return value.rstrip("/")


def _bounded_json_response(response, *, max_bytes: int) -> dict:  # noqa: ANN001
    content_length = response.headers.get("Content-Length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise ClientCatalogError("router metadata response exceeds the size limit")
        except ValueError:
            pass
    raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ClientCatalogError("router metadata response exceeds the size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ClientCatalogError("router metadata response is not valid UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise ClientCatalogError("router metadata response must be a JSON object")
    return payload


def _fetch_json(
    base_url: str,
    endpoint: str,
    *,
    token: str,
    timeout_seconds: int,
    max_bytes: int,
    opener=None,
) -> dict:
    opener = opener or urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect()
    )
    request = urllib.request.Request(
        base_url + endpoint,
        headers={"Accept": "application/json", "Authorization": "Bearer " + token},
        method="GET",
    )
    try:
        with opener.open(request, timeout=timeout_seconds) as response:
            return _bounded_json_response(response, max_bytes=max_bytes)
    except urllib.error.HTTPError as exc:
        raise ClientCatalogError(
            "router metadata request failed with HTTP %s" % exc.code
        ) from exc
    except urllib.error.URLError as exc:
        raise ClientCatalogError("router metadata request failed: %s" % exc.reason) from exc


def fetch_client_catalog(
    *,
    base_url: str,
    api_key_env: str = "ANVIL_ROUTER_TOKEN",
    timeout_seconds: int = 15,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    environ: Mapping[str, str] | None = None,
    opener=None,
) -> dict:
    """Fetch and cross-check the authenticated router status/capability contract."""
    from .harness import _validate_env

    base_url = _safe_base_url(base_url)
    _validate_env(api_key_env, "api_key_env")
    environ = os.environ if environ is None else environ
    token = environ.get(api_key_env, "")
    if not token:
        raise ClientCatalogError("required router credential environment variable is unset")
    if not isinstance(timeout_seconds, int) or isinstance(timeout_seconds, bool) or timeout_seconds < 1:
        raise ClientCatalogError("timeout_seconds must be a positive integer")
    # Existing metadata endpoints are independently captured. Refuse to write
    # a mixed catalog if a live-route publication lands between these requests.
    status = capabilities = None
    for _attempt in range(_ROUTE_SNAPSHOT_RETRIES):
        status = _fetch_json(base_url, "/router/status", token=token,
                            timeout_seconds=timeout_seconds, max_bytes=max_response_bytes, opener=opener)
        capabilities = _fetch_json(base_url, "/models/capabilities", token=token,
                                  timeout_seconds=timeout_seconds, max_bytes=max_response_bytes, opener=opener)
        status_has_route = "route_revision" in status or "effective_route_sha256" in status
        capability_has_route = "route_revision" in capabilities or "effective_route_sha256" in capabilities
        if not status_has_route and not capability_has_route:
            # Older routers have no hot overlay. Their immutable boot config is
            # the only available snapshot fence during a rolling upgrade.
            status["route_revision"] = capabilities["route_revision"] = 0
            status["effective_route_sha256"] = capabilities["effective_route_sha256"] = status.get("config_sha256")
            break
        if (status.get("route_revision") == capabilities.get("route_revision")
                and status.get("effective_route_sha256") == capabilities.get("effective_route_sha256")):
            break
    else:
        raise ClientCatalogError("router route snapshot changed while reading catalog")
    config_sha256 = status.get("config_sha256")
    route_revision = status.get("route_revision")
    effective_route_sha256 = status.get("effective_route_sha256")
    aliases = status.get("model_aliases")
    if (
        not isinstance(config_sha256, str)
        or len(config_sha256) != 64
        or any(character not in "0123456789abcdef" for character in config_sha256)
    ):
        raise ClientCatalogError("router status has no valid config_sha256")
    if not isinstance(aliases, list) or any(not isinstance(alias, str) for alias in aliases):
        raise ClientCatalogError("router status has no valid model_aliases list")
    if (type(route_revision) is not int or route_revision < 0
            or not isinstance(effective_route_sha256, str) or len(effective_route_sha256) != 64
            or any(character not in "0123456789abcdef" for character in effective_route_sha256)):
        raise ClientCatalogError("router status has no valid live route revision")
    if len(set(aliases)) != len(aliases):
        raise ClientCatalogError("router status contains duplicate model aliases")
    rows = capabilities.get("data")
    if capabilities.get("object") != "list" or not isinstance(rows, list):
        raise ClientCatalogError("router capability response has an invalid list shape")

    models: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("aliases"), list):
            raise ClientCatalogError("router capability row has an invalid shape")
        context = row.get("context_limit_tokens")
        limits = row.get("limits")
        output = limits.get("max_output_tokens") if isinstance(limits, dict) else None
        # ``video_per_request`` is validated now but not yet consumed by any
        # client renderer (Pi has no video input-limit field); carried so a
        # future client can adopt it without a second router change.
        images_per_request = (
            limits.get("images_per_request") if isinstance(limits, dict) else None
        )
        video_per_request = (
            limits.get("video_per_request") if isinstance(limits, dict) else None
        )
        if (
            not isinstance(context, int)
            or isinstance(context, bool)
            or context <= 0
            or not isinstance(output, int)
            or isinstance(output, bool)
            or output <= 0
            or output > context
        ):
            raise ClientCatalogError(
                "every routed tier must declare valid context_limit_tokens and max_output_tokens"
            )
        if (
            images_per_request is not None
            and (isinstance(images_per_request, bool) or not isinstance(images_per_request, int) or images_per_request < 0)
        ):
            raise ClientCatalogError("router capability row has an invalid images_per_request limit")
        if (
            video_per_request is not None
            and (isinstance(video_per_request, bool) or not isinstance(video_per_request, int) or video_per_request < 0)
        ):
            raise ClientCatalogError("router capability row has an invalid video_per_request limit")
        modalities = row.get("modalities")
        if not isinstance(modalities, list) or any(not isinstance(item, str) for item in modalities):
            raise ClientCatalogError("router capability row has invalid modalities")
        inputs = ["text"]
        if "image" in modalities or "video" in modalities:
            inputs.append("image")
        thinking = row.get("thinking")
        reasoning = bool(isinstance(thinking, dict) and thinking.get("supported") is True)
        compat = row.get("compat") if isinstance(row.get("compat"), dict) else {}
        for alias in row["aliases"]:
            if not isinstance(alias, str) or not alias:
                raise ClientCatalogError("router capability row contains an invalid alias")
            if alias in models:
                raise ClientCatalogError("router capability rows contain a duplicate alias")
            models[alias] = {
                "id": alias,
                "context_window": context,
                "max_output_tokens": output,
                "input": inputs,
                "reasoning": reasoning,
                "compat": compat,
                "images_per_request": images_per_request,
                "video_per_request": video_per_request,
            }
    if set(models) != set(aliases):
        raise ClientCatalogError(
            "router status and capability alias sets do not match exactly"
        )
    return {
        "config_sha256": config_sha256,
        "route_revision": route_revision,
        "effective_route_sha256": effective_route_sha256,
        "package_version": status.get("package_version"),
        "models": {alias: models[alias] for alias in sorted(models)},
    }


def _catalog_fence(catalog: Mapping) -> tuple[str, int | None, str | None]:
    """The immutable live route identity carried through client journals."""
    return (catalog["config_sha256"], catalog.get("route_revision"),
            catalog.get("effective_route_sha256"))


def _prior_catalog_fence(state: Mapping, key: str, config_sha256: str):
    """Read an old marker as a boot-only route fence during rolling upgrade."""
    value = state.get(key)
    if isinstance(value, list) and len(value) == 3:
        return tuple(value)
    return (config_sha256, 0, config_sha256)


def _managed_model(existing: Mapping | None, model: Mapping, *, name_prefix: str, pi: bool = False) -> dict:
    result = dict(existing) if isinstance(existing, Mapping) else {}
    result.update({
        "id": model["id"],
        "name": result.get("name") or "%s %s" % (name_prefix, model["id"]),
        "reasoning": model["reasoning"],
        "input": list(model["input"]),
        "contextWindow": model["context_window"],
        "maxTokens": model["max_output_tokens"],
    })
    # The gateway exposes the OpenAI reasoning contract regardless of its
    # upstream. Retained model-specific template switches can disable parsing.
    compat = dict(result.get("compat", {})) if isinstance(result.get("compat"), Mapping) else {}
    if not pi:
        compat["thinkingFormat"] = "openai"
    efforts = _supported_reasoning_efforts(model)
    if efforts:
        compat["supportedReasoningEfforts"] = list(efforts)
    if compat:
        result["compat"] = compat
    if pi:
        # ``inputLimits`` is a Pi model-config concept; OpenClaw rows keep
        # their own schema and never receive it.
        _sync_pi_image_limit(result, model)
    return result


def _sync_pi_image_limit(result: dict, model: Mapping) -> None:
    """Keep ``inputLimits.images.maxPerRequest`` managed from the router limit.

    The router declares ``images_per_request`` per tier; Pi's model config
    accepts positive values as ``inputLimits.images.maxPerRequest``. Zero
    removes the image input modality because Pi requires numeric caps >= 1.
    Positive limits merge into user-set ``inputLimits``; zero or an absent
    declaration removes only the managed cap, preserving sibling fields.
    """
    limit = model.get("images_per_request")
    declared = (
        isinstance(limit, int) and not isinstance(limit, bool) and limit >= 0
    )
    input_limits = result.get("inputLimits")
    if not isinstance(input_limits, Mapping):
        input_limits = {}
    if declared and limit == 0:
        result["input"] = [value for value in result["input"] if value != "image"]
    if declared and limit > 0:
        images = input_limits.get("images")
        if not isinstance(images, Mapping):
            images = {}
        images = dict(images)
        images["maxPerRequest"] = limit
        input_limits = dict(input_limits)
        input_limits["images"] = images
        result["inputLimits"] = input_limits
        return
    # Zero or undeclared: drop the managed cap, preserve all sibling fields.
    images = input_limits.get("images")
    if isinstance(images, Mapping) and "maxPerRequest" in images:
        images = {key: value for key, value in images.items() if key != "maxPerRequest"}
        input_limits = dict(input_limits)
        if images:
            input_limits["images"] = images
        else:
            input_limits.pop("images", None)
        if input_limits:
            result["inputLimits"] = input_limits
        else:
            result.pop("inputLimits", None)


def _models_by_id(value) -> dict[str, Mapping]:  # noqa: ANN001
    if not isinstance(value, list):
        return {}
    return {
        item["id"]: item
        for item in value
        if isinstance(item, Mapping) and isinstance(item.get("id"), str)
    }


def _validate_compaction(
    *,
    label: str,
    compaction: Mapping,
    models: list[Mapping],
    reserve_key: str,
    recent_key: str,
    align_reserve: bool = False,
) -> None:
    # OpenClaw 2026.12 replaced compaction.mode with an optional boolean
    # "enabled" and rejects the old key, so accept either schema.
    if label == "OpenClaw" and compaction.get("mode", "safeguard") != "safeguard":
        raise ClientCatalogError("OpenClaw compaction mode must remain safeguard")
    if label == "OpenClaw" and compaction.get("enabled", True) is not True:
        raise ClientCatalogError("OpenClaw compaction must remain enabled")
    if label == "Pi" and compaction.get("enabled") is not True:
        raise ClientCatalogError("Pi compaction must remain enabled")
    reserve_declared = reserve_key in compaction
    reserve = compaction.get(reserve_key)
    recent = compaction.get(recent_key)
    thresholds = (reserve, recent) if reserve_declared else (recent,)
    if any(
        not isinstance(value, int) or isinstance(value, bool) or value < 0
        for value in thresholds
    ):
        raise ClientCatalogError("%s compaction token thresholds must be non-negative integers" % label)
    if label == "Pi" and not reserve_declared:
        raise ClientCatalogError("Pi compaction reserveTokens must remain configured")
    if label == "OpenClaw":
        # OpenClaw 2026.10 removed reserveTokens and reserveTokensFloor. Its
        # current safeguard schema requires a positive recent-token budget;
        # retain the legacy form unchanged for existing installed clients.
        legacy_reserve_schema = reserve_declared or "reserveTokensFloor" in compaction
        if not legacy_reserve_schema and recent == 0:
            raise ClientCatalogError(
                "OpenClaw current compaction keepRecentTokens must be a positive integer"
            )
        floor = compaction.get("reserveTokensFloor")
        if floor is not None and (
            not isinstance(floor, int)
            or isinstance(floor, bool)
            or floor < 0
            or (reserve_declared and floor < reserve)
        ):
            raise ClientCatalogError(
                "OpenClaw reserveTokensFloor must be a non-negative integer no lower than reserveTokens"
            )
    max_output = max(model["max_output_tokens"] for model in models)
    min_context = min(model["context_window"] for model in models)
    if align_reserve and reserve_declared and reserve < max_output:
        # Explicit promotion policy raises only headroom; retain enabled/mode/recent.
        compaction[reserve_key] = reserve = max_output
        if label == "OpenClaw" and "reserveTokensFloor" in compaction:
            compaction["reserveTokensFloor"] = max(compaction["reserveTokensFloor"], reserve)
    if reserve_declared and reserve < max_output:
        raise ClientCatalogError(
            "%s compaction reserve must be at least the largest selected max output" % label
        )
    effective_reserve = reserve if reserve_declared else max_output
    if effective_reserve + recent >= min_context:
        raise ClientCatalogError(
            "%s compaction reserve plus recent tokens must fit the smallest selected context" % label
        )


def _excluded_aliases(value: str, models: Mapping) -> frozenset[str]:
    """Validate an explicit client exposure restriction without changing routes."""
    if not isinstance(value, str) or len(value) > 4096:
        raise ClientCatalogError("excluded aliases must be a bounded comma-separated string")
    aliases = [item.strip() for item in value.split(",") if item.strip()]
    if len(aliases) != len(set(aliases)) or any(alias not in models for alias in aliases):
        raise ClientCatalogError("excluded aliases must name distinct current router aliases")
    if "llm.primary" in aliases:
        raise ClientCatalogError("llm.primary cannot be excluded from the managed client")
    return frozenset(aliases)


def _contains_excluded_reference(value, excluded):
    if isinstance(value, str):
        return value in {"anvil/" + alias for alias in excluded}
    if isinstance(value, Mapping):
        return any(_contains_excluded_reference(item, excluded) for item in value.values())
    if isinstance(value, list):
        return any(_contains_excluded_reference(item, excluded) for item in value)
    return False


def _openclaw_allowed_aliases(value: str, models: Mapping, excluded: frozenset[str]) -> tuple[str, ...]:
    """Validate explicit additions to existing restrictive override allowlists."""
    if not isinstance(value, str) or len(value) > 4096:
        raise ClientCatalogError("allowed aliases must be a bounded comma-separated string")
    aliases = tuple(item.strip() for item in value.split(",") if item.strip())
    if len(aliases) != len(set(aliases)) or any(alias not in models for alias in aliases):
        raise ClientCatalogError("allowed aliases must name distinct current router aliases")
    if set(aliases) & (excluded | OPENCLAW_EXCLUDED_ALIASES):
        raise ClientCatalogError("allowed aliases must not include excluded OpenClaw aliases")
    return aliases


def _render_openclaw_document(catalog: Mapping, openclaw: Mapping, *, align_compaction_reserve: bool = False, exclude_aliases: str = "", allow_aliases: str = "") -> dict:
    models = catalog.get("models")
    if not isinstance(models, Mapping):
        raise ClientCatalogError("catalog models are invalid")
    excluded = _excluded_aliases(exclude_aliases, models)
    additions = _openclaw_allowed_aliases(allow_aliases, models, excluded)
    openclaw_aliases = [
        alias for alias in models if alias not in OPENCLAW_EXCLUDED_ALIASES | excluded
    ]
    rendered_openclaw = json.loads(json.dumps(openclaw))
    agents = rendered_openclaw.get("agents", {})
    entries = agents.get("entries", {})
    scopes = [agents.get("defaults", {})]
    if isinstance(entries, Mapping):
        scopes.extend(value for value in entries.values() if isinstance(value, Mapping))
    listed = agents.get("list", [])
    if isinstance(listed, list):
        scopes.extend(value for value in listed if isinstance(value, Mapping))
    for scope in scopes:
        policy = scope.get("modelPolicy", {})
        if isinstance(policy, dict) and "allow" in policy:
            allowed = policy["allow"]
            if not isinstance(allowed, list) or any(not isinstance(item, str) for item in allowed):
                raise ClientCatalogError("OpenClaw modelPolicy.allow must be a list of model names")
            policy["allow"] = [item for item in allowed if item not in {"anvil/" + alias for alias in excluded}]
            if allowed:
                # An absent or empty allowlist is unrestricted; never create a
                # restriction there. Preserve unrelated providers and selections.
                for alias in additions:
                    reference = "anvil/" + alias
                    if reference not in policy["allow"]:
                        policy["allow"].append(reference)
            if allowed and not policy["allow"]:
                raise ClientCatalogError("Exclusion would empty the OpenClaw allowlist and make overrides unrestricted")
    selected = {key: value for key, value in agents.get("defaults", {}).items() if key != "models"}
    if _contains_excluded_reference([selected, agents.get("list", []), agents.get("entries", {}), openclaw.get("talk", {})], excluded):
        raise ClientCatalogError("OpenClaw configured model selection references an excluded alias")
    provider = (
        rendered_openclaw.setdefault("models", {})
        .setdefault("providers", {})
        .get("anvil")
    )
    if not isinstance(provider, dict):
        raise ClientCatalogError("OpenClaw Anvil provider is missing")
    old_models = _models_by_id(provider.get("models"))
    provider["models"] = [
        _managed_model(old_models.get(alias), models[alias], name_prefix="Anvil")
        for alias in openclaw_aliases
    ]
    defaults = rendered_openclaw.setdefault("agents", {}).setdefault("defaults", {})
    enabled = defaults.get("models")
    if not isinstance(enabled, dict):
        raise ClientCatalogError("OpenClaw agents.defaults.models must be an object")
    for key in tuple(enabled):
        if key.startswith("anvil/"):
            enabled.pop(key)
    enabled.update({"anvil/" + alias: {} for alias in openclaw_aliases})
    if "vision.general" in openclaw_aliases:
        image_model = defaults.get("imageModel")
        if isinstance(image_model, dict):
            if not isinstance(image_model.get("primary"), str) or image_model["primary"].startswith("anvil/"):
                image_model["primary"] = "anvil/vision.general"
        elif not isinstance(image_model, str) or image_model.startswith("anvil/"):
            defaults["imageModel"] = {"primary": "anvil/vision.general"}
    else:
        # Keep a selection of a still-listed model that accepts images.
        image_refs = {
            "anvil/" + alias for alias in openclaw_aliases if "image" in models[alias]["input"]
        }

        def is_stale(item) -> bool:
            return isinstance(item, str) and item.startswith("anvil/") and item not in image_refs

        image_model = defaults.get("imageModel")
        if isinstance(image_model, dict):
            if is_stale(image_model.get("primary")):
                image_model.pop("primary")
            fallbacks = image_model.get("fallbacks")
            if isinstance(fallbacks, list):
                retained = [item for item in fallbacks if not is_stale(item)]
                if retained or (not fallbacks and "primary" in image_model):
                    image_model["fallbacks"] = retained
                else:
                    image_model.pop("fallbacks")
            if not image_model:
                defaults.pop("imageModel")
        elif is_stale(image_model):
            defaults.pop("imageModel")
    compaction_models = [
        models[alias]
        for alias in openclaw_aliases
        if alias not in COMPACTION_EXCLUDED_ALIASES
    ]
    compaction = defaults.get("compaction")
    if not isinstance(compaction, Mapping):
        raise ClientCatalogError("OpenClaw compaction policy is missing")
    _validate_compaction(
        label="OpenClaw",
        compaction=compaction,
        models=compaction_models,
        reserve_key="reserveTokens",
        recent_key="keepRecentTokens",
        align_reserve=align_compaction_reserve,
    )
    return rendered_openclaw


def _render_pi_documents(
    catalog: Mapping,
    pi_models: Mapping,
    pi_settings: Mapping,
    *,
    base_url: str,
    api_key_env: str,
    align_compaction_reserve: bool = False,
    exclude_aliases: str = "",
) -> tuple[dict, dict]:
    models = catalog.get("models")
    if not isinstance(models, Mapping):
        raise ClientCatalogError("catalog models are invalid")
    excluded = _excluded_aliases(exclude_aliases, models)
    pi_aliases = [alias for alias in PI_ALIASES if alias in models and alias not in excluded]
    if "llm.primary" not in pi_aliases or ("llm.secondary" not in pi_aliases and "llm.secondary" not in excluded):
        raise ClientCatalogError("Pi requires llm.primary and llm.secondary in the router catalog")

    rendered_pi_models = json.loads(json.dumps(pi_models))
    providers = rendered_pi_models.setdefault("providers", {})
    pi_provider = providers.get("anvil")
    if pi_provider is None:
        pi_provider = {
            "api": "openai-completions",
            "apiKey": "$" + api_key_env,
            "authHeader": True,
            "baseUrl": _safe_base_url(base_url),
            "compat": dict(PI_ANVIL_COMPAT),
            "models": [],
        }
        providers["anvil"] = pi_provider
    elif not isinstance(pi_provider, dict):
        raise ClientCatalogError("Pi Anvil provider must be an object")
    provider_compat = pi_provider.get("compat")
    if provider_compat is None:
        provider_compat = {}
    if not isinstance(provider_compat, Mapping):
        raise ClientCatalogError("Pi Anvil provider compat must be an object")
    pi_provider["compat"] = {
        **provider_compat,
        "sendSessionAffinityHeaders": PI_ANVIL_COMPAT["sendSessionAffinityHeaders"],
        "sessionAffinityFormat": PI_ANVIL_COMPAT["sessionAffinityFormat"],
    }
    if pi_provider.get("apiKey") == api_key_env:
        pi_provider["apiKey"] = "$" + api_key_env
    old_pi_models = _models_by_id(pi_provider.get("models"))
    rendered_rows = []
    for alias in pi_aliases:
        row = _managed_model(old_pi_models.get(alias), models[alias], name_prefix="Anvil", pi=True)
        efforts = _supported_reasoning_efforts(models[alias])
        if efforts:
            row["thinkingLevelMap"] = _pi_thinking_level_map(models[alias])
        row.setdefault("api", "openai-completions")
        row.setdefault("cost", {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0})
        rendered_rows.append(row)
    pi_provider["models"] = rendered_rows

    rendered_pi_settings = json.loads(json.dumps(pi_settings))
    # Pi treats a missing enabledModels as "all available models". Writing a list
    # here would hide every other provider, so only an existing list is managed.
    if "enabledModels" in rendered_pi_settings:
        enabled_models = rendered_pi_settings["enabledModels"]
        if not isinstance(enabled_models, list):
            raise ClientCatalogError("Pi enabledModels must be a list")
        retained = [
            value
            for value in enabled_models
            if isinstance(value, str) and not value.startswith("anvil/")
        ]
        rendered_pi_settings["enabledModels"] = retained + [
            "anvil/" + alias for alias in pi_aliases
        ]
    if rendered_pi_settings.get("defaultProvider") == "anvil":
        default_model = rendered_pi_settings.get("defaultModel")
        if default_model not in pi_aliases:
            raise ClientCatalogError("Pi default Anvil model is not present in the router catalog")
    pi_compaction = rendered_pi_settings.get("compaction")
    if not isinstance(pi_compaction, Mapping):
        raise ClientCatalogError("Pi compaction policy is missing")
    _validate_compaction(
        label="Pi",
        compaction=pi_compaction,
        models=[models[alias] for alias in pi_aliases],
        reserve_key="reserveTokens",
        recent_key="keepRecentTokens",
        align_reserve=align_compaction_reserve,
    )
    return rendered_pi_models, rendered_pi_settings


def render_client_documents(
    catalog: Mapping,
    *,
    openclaw: Mapping,
    pi_models: Mapping,
    pi_settings: Mapping,
    base_url: str = "http://127.0.0.1:8000/v1",
    api_key_env: str = "ANVIL_ROUTER_TOKEN",
) -> tuple[dict, dict, dict]:
    """Render client documents while preserving credentials and compaction policy."""
    rendered_openclaw = _render_openclaw_document(catalog, openclaw)
    rendered_pi_models, rendered_pi_settings = _render_pi_documents(
        catalog,
        pi_models,
        pi_settings,
        base_url=base_url,
        api_key_env=api_key_env,
    )
    return rendered_openclaw, rendered_pi_models, rendered_pi_settings


def _read_json_file(path: Path, *, required: bool = True) -> dict:
    payload, _, _ = _read_json_document(path, required=required)
    return payload


def _read_json_document(path: Path, *, required: bool = True, journal=None) -> tuple[dict, bytes | None, int | None]:
    """Read one regular JSON document and retain its exact source bytes."""
    if journal is not None:
        source = journal.read(path)
        if source is None:
            if required:
                raise ClientCatalogError("required client config is unavailable")
            return {}, None, None
        if len(source) > DEFAULT_MAX_RESPONSE_BYTES:
            raise ClientCatalogError("client config exceeds the size limit")
        try:
            payload = json.loads(source)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ClientCatalogError("client config is not valid UTF-8 JSON") from None
        if not isinstance(payload, dict):
            raise ClientCatalogError("client config must contain a JSON object")
        return payload, source, journal.files.mode(path)
    if path.is_symlink():
        raise ClientCatalogError("refusing symbolic-link client config: %s" % path)
    if not path.exists():
        if required:
            raise ClientCatalogError("required client config does not exist: %s" % path)
        return {}, None, None
    if not path.is_file():
        raise ClientCatalogError("client config is not a regular file: %s" % path)
    if path.stat().st_size > DEFAULT_MAX_RESPONSE_BYTES:
        raise ClientCatalogError("client config exceeds the size limit: %s" % path)
    try:
        source = path.read_bytes()
        payload = json.loads(source.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ClientCatalogError("client config is not valid UTF-8 JSON: %s" % path) from exc
    if not isinstance(payload, dict):
        raise ClientCatalogError("client config must contain a JSON object: %s" % path)
    return payload, source, stat.S_IMODE(path.stat().st_mode)


def sync_pi_media(
    *,
    mcp_config: str | None = None,
    backup_root: str = DEFAULT_PI_MEDIA_BACKUP_ROOT,
    withdraw: bool = False,
    dry_run: bool = True,
    confirm: bool = False,
    fence=None,
    grant=None,
    canonical_contract: bytes | None = None,
) -> dict:
    """Withdraw Pi media config, optionally under an owner native fence."""

    if not dry_run and confirm and fence is None and (grant is not None or canonical_contract is not None):
        raise ClientCatalogError("owner apply requires a native fence")

    if fence is None or dry_run or not confirm:
        from .propagation_fencing import NativeMutationFence
        target = Path(os.path.expanduser(DEFAULT_PI_MEDIA_MCP if mcp_config is None else mcp_config))
        root = Path.home() if target.is_relative_to(Path.home()) else target.parent
        guard = NativeMutationFence.legacy_catalog_write(root) if not dry_run and confirm else nullcontext()
        with guard:
            return _sync_pi_media(
                mcp_config=mcp_config, backup_root=backup_root, withdraw=withdraw,
                dry_run=dry_run, confirm=confirm,
            )
    if canonical_contract is None:
        raise ClientCatalogError("fenced Pi media sync requires an owner contract")
    selected_path = DEFAULT_PI_MEDIA_MCP if mcp_config is None else mcp_config
    target = Path(os.path.expanduser(selected_path))
    fence.validate_backup_root(Path(os.path.expanduser(backup_root)))
    with fence.transaction(
        grant, canonical_contract=canonical_contract, target_paths=(target,),
    ) as journal:
        return _sync_pi_media(
            mcp_config=mcp_config, backup_root=backup_root, withdraw=withdraw,
            dry_run=dry_run, confirm=confirm, journal=journal,
        )


def _sync_pi_media(
    *,
    mcp_config: str | None = None,
    backup_root: str = DEFAULT_PI_MEDIA_BACKUP_ROOT,
    withdraw: bool = False,
    dry_run: bool = True,
    confirm: bool = False,
    journal=None,
) -> dict:
    """Withdraw only Pi's retired direct Anvil media MCP entry."""
    if not withdraw:
        raise ClientCatalogError("pi media sync requires --withdraw")
    implicit_default = mcp_config is None
    selected_path = DEFAULT_PI_MEDIA_MCP if implicit_default else mcp_config
    path = Path(os.path.expanduser(selected_path))
    payload, source, mode = _read_json_document(path, required=not implicit_default, journal=journal)
    servers = payload.get("mcpServers", {})
    if not isinstance(servers, Mapping):
        raise ClientCatalogError("Pi MCP mcpServers must be an object")
    key = "anvil-media-mcp"
    if key in servers and not isinstance(servers[key], Mapping):
        raise ClientCatalogError("Pi Anvil media MCP entry must be an object")
    changed = key in servers
    summary = {
        "schema": "anvil-serving.pi-media-withdraw/v1",
        "entry": key,
        "changed": changed,
        "backupCreated": False,
        "dryRun": True,
        "status": "not-configured" if source is None else "ready",
    }
    if dry_run or not confirm or not changed:
        return summary
    if source is None or mode is None:
        raise ClientCatalogError("Pi MCP config disappeared before withdrawal")
    desired = json.loads(json.dumps(payload))
    del desired["mcpServers"][key]
    desired_bytes = _json_bytes(desired)
    _, observed_source, _ = _read_json_document(path, journal=journal)
    if observed_source != source:
        raise ClientCatalogError("Pi MCP config changed before withdrawal; retry")
    if journal is not None:
        journal.begin_effect("pi-media", path, source, desired_bytes)
    backup = _backup([path], Path(os.path.expanduser(backup_root)), _sha256_bytes(desired_bytes), **({"journal": journal} if journal is not None else {}))
    if journal is not None:
        journal.bind_backup("pi-media", backup)
    _, observed_source, _ = _read_json_document(path, journal=journal)
    if observed_source != source:
        raise ClientCatalogError("Pi MCP config changed before withdrawal; retry")
    try:
        if journal is not None:
            journal.require_before_bytes("pi-media", _read_json_document(path, journal=journal)[1])
        _atomic_write(path, desired_bytes, mode=0o600, **({"journal": journal, "effect_id": "pi-media"} if journal is not None else {}))
        checked, checked_bytes, _ = _read_json_document(path, journal=journal)
        if checked_bytes != desired_bytes or _sha256_bytes(checked_bytes) != _sha256_bytes(desired_bytes):
            raise ClientCatalogError("Pi MCP config verification hash did not match")
        if key in checked.get("mcpServers", {}):
            raise ClientCatalogError("Pi media withdrawal did not remove owned entry")
        if journal is not None:
            journal.observe_bytes("pi-media", checked_bytes)
    except (ClientCatalogError, OSError) as exc:
        if journal is not None:
            journal.mark_uncertain("pi-media")
            raise ClientCatalogError("Pi media withdrawal requires fenced recovery") from exc
        try:
            _, current_bytes, _ = _read_json_document(path, journal=journal)
            if current_bytes == desired_bytes:
                _atomic_write(path, source, mode=mode)
            elif current_bytes != source:
                raise ClientCatalogError(
                    "Pi MCP config changed during withdrawal; preserving concurrent change"
                ) from exc
        except (ClientCatalogError, OSError) as rollback_exc:
            raise ClientCatalogError(
                "Pi media withdrawal verification failed and could not safely restore the config"
            ) from rollback_exc
        raise ClientCatalogError("Pi media withdrawal verification failed; original config restored") from exc
    summary.update({"backupCreated": True, "backup": str(backup), "dryRun": False})
    return summary


def _read_text_file(path: Path) -> str:
    if path.is_symlink():
        raise ClientCatalogError("refusing symbolic-link client config: %s" % path)
    if not path.exists() or not path.is_file():
        raise ClientCatalogError("required client config does not exist: %s" % path)
    if path.stat().st_size > DEFAULT_MAX_RESPONSE_BYTES:
        raise ClientCatalogError("client config exceeds the size limit: %s" % path)
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ClientCatalogError("client config is not valid UTF-8 text: %s" % path) from exc


def _openclaw_secret_env_name(openclaw: Mapping) -> str | None:
    """Return an env name, or preserve a declared file reference without resolving it."""
    provider = (
        openclaw.get("models", {})
        .get("providers", {})
        .get("anvil")
    )
    api_key = provider.get("apiKey") if isinstance(provider, Mapping) else None
    if (isinstance(api_key, Mapping) and set(api_key) == {"source", "provider", "id"}
            and api_key.get("source") == "file"
            and all(isinstance(api_key.get(key), str) and api_key[key] for key in ("provider", "id"))):
        secrets = openclaw.get("secrets")
        providers = secrets.get("providers") if isinstance(secrets, Mapping) else None
        file_provider = providers.get(api_key["provider"]) if isinstance(providers, Mapping) else None
        if (isinstance(file_provider, Mapping) and file_provider.get("source") == "file"
                and file_provider.get("mode") == "singleValue" and api_key["id"] == "value"
                and isinstance(file_provider.get("path"), str) and file_provider["path"]):
            return None
    if isinstance(api_key, Mapping) and api_key.get("source") == "env":
        return _environment_reference(api_key.get("id"))
    if isinstance(api_key, str):
        reference = api_key.strip()
        if reference.startswith("${") and reference.endswith("}"):
            return _environment_reference(reference[2:-1])
        if reference.startswith("$"):
            return _environment_reference(reference[1:])
    raise ClientCatalogError(
        "OpenClaw Anvil apiKey must remain an environment SecretRef or a declared file SecretRef"
    )


def _read_optional_text_file(path: Path) -> str:
    if path.is_symlink():
        raise ClientCatalogError("refusing symbolic-link client config: %s" % path)
    if not path.exists():
        return ""
    if not path.is_file():
        raise ClientCatalogError("client config is not a regular file: %s" % path)
    if path.stat().st_size > DEFAULT_MAX_RESPONSE_BYTES:
        raise ClientCatalogError("client config exceeds the size limit: %s" % path)
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ClientCatalogError(
            "client config is not valid UTF-8 text: %s" % path
        ) from exc


def _dotenv_double_quote(value: str) -> str:
    if not isinstance(value, str) or not value or any(
        character in value for character in ("\x00", "\r", "\n")
    ):
        raise ClientCatalogError("router credential cannot be persisted safely")
    return json.dumps(value, ensure_ascii=False)


def _dotenv_assignment_value(source: str, *, name: str, label: str) -> str | None:
    name = _environment_reference(name)
    matches = []
    for line in source.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("export "):
            stripped = stripped[7:].lstrip()
        candidate, separator, remainder = stripped.partition("=")
        if separator and candidate.strip() == name:
            matches.append(remainder.strip())
    if len(matches) > 1:
        raise ClientCatalogError(
            "%s contains duplicate router credential assignments" % label
        )
    if not matches:
        return None
    raw = matches[0]
    if len(raw) >= 2 and raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1].replace("'\\''", "'")
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return value if isinstance(value, str) else None
    return raw


def _render_openclaw_state_env(source: str, *, name: str, value: str) -> bytes:
    """Replace one dotenv assignment while preserving unrelated OpenClaw state."""
    name = _environment_reference(name)
    newline = "\r\n" if "\r\n" in source else "\n"
    trailing_newline = source.endswith(("\n", "\r"))
    lines = source.splitlines()
    matches = []
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("export "):
            stripped = stripped[7:].lstrip()
        candidate, separator, _remainder = stripped.partition("=")
        if separator and candidate.strip() == name:
            matches.append(index)
    if len(matches) > 1:
        raise ClientCatalogError(
            "OpenClaw state env contains duplicate router credential assignments"
        )
    rendered = "%s=%s" % (name, _dotenv_double_quote(value))
    if matches:
        lines[matches[0]] = rendered
    else:
        lines.append(rendered)
        trailing_newline = True
    result = newline.join(lines)
    if trailing_newline:
        result += newline
    return result.encode("utf-8")


def _yaml_block(
    lines: list[str],
    *,
    key: str,
    indent: int,
    start: int = 0,
    end: int | None = None,
) -> tuple[int, int]:
    """Locate one ordinary block-mapping key without interpreting YAML values."""
    end = len(lines) if end is None else end
    prefix = " " * indent + key + ":"
    matches = []
    for index in range(start, end):
        line = lines[index]
        if line.startswith(prefix):
            suffix = line[len(prefix):].strip()
            if not suffix or suffix.startswith("#"):
                matches.append(index)
    if len(matches) != 1:
        raise ClientCatalogError(
            "Hermes config must contain exactly one %s mapping" % key
        )
    block_start = matches[0]
    block_end = end
    for index in range(block_start + 1, end):
        stripped = lines[index].lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        current_indent = len(lines[index]) - len(stripped)
        if current_indent <= indent:
            block_end = index
            break
    return block_start + 1, block_end


def _yaml_scalar(
    lines: list[str],
    *,
    key: str,
    indent: int,
    start: int,
    end: int,
) -> tuple[int, str, str]:
    prefix = " " * indent + key + ":"
    matches = []
    for index in range(start, end):
        line = lines[index]
        if line.startswith(prefix):
            matches.append((index, line[len(prefix):]))
    if len(matches) != 1:
        raise ClientCatalogError(
            "Hermes config must contain exactly one %s scalar in the selected block" % key
        )
    index, suffix = matches[0]
    value, marker, comment = suffix.partition("#")
    return index, value.strip(), ((" #" + comment) if marker else "")


def _replace_yaml_integer(
    lines: list[str],
    *,
    key: str,
    indent: int,
    start: int,
    end: int,
    value: int,
) -> None:
    index, current, comment = _yaml_scalar(
        lines,
        key=key,
        indent=indent,
        start=start,
        end=end,
    )
    try:
        parsed = int(current)
    except ValueError as exc:
        raise ClientCatalogError("Hermes %s must be an integer scalar" % key) from exc
    if isinstance(parsed, bool) or parsed <= 0:
        raise ClientCatalogError("Hermes %s must be a positive integer" % key)
    lines[index] = " " * indent + key + ": " + str(value) + comment


def _render_hermes_document(catalog: Mapping, source: str) -> bytes:
    """Patch the selected Hermes Anvil model limits without parsing credentials."""
    if "\t" in source:
        raise ClientCatalogError("Hermes config must use spaces for indentation")
    newline = "\r\n" if "\r\n" in source else "\n"
    trailing_newline = source.endswith(("\n", "\r"))
    lines = source.splitlines()

    models = catalog.get("models")
    if not isinstance(models, Mapping):
        raise ClientCatalogError("catalog models are invalid")

    model_start, model_end = _yaml_block(lines, key="model", indent=0)
    _, provider, _ = _yaml_scalar(
        lines, key="provider", indent=2, start=model_start, end=model_end
    )
    _, default_model, _ = _yaml_scalar(
        lines, key="default", indent=2, start=model_start, end=model_end
    )
    if provider != "anvil":
        raise ClientCatalogError("Hermes selected provider must be anvil")
    selected = models.get(default_model)
    if not isinstance(selected, Mapping):
        raise ClientCatalogError("Hermes selected model is absent from the router catalog")
    _replace_yaml_integer(
        lines,
        key="max_tokens",
        indent=2,
        start=model_start,
        end=model_end,
        value=selected["max_output_tokens"],
    )

    providers_start, providers_end = _yaml_block(lines, key="providers", indent=0)
    anvil_start, anvil_end = _yaml_block(
        lines,
        key="anvil",
        indent=2,
        start=providers_start,
        end=providers_end,
    )
    _replace_yaml_integer(
        lines,
        key="context_length",
        indent=4,
        start=anvil_start,
        end=anvil_end,
        value=selected["context_window"],
    )
    provider_models_start, provider_models_end = _yaml_block(
        lines,
        key="models",
        indent=4,
        start=anvil_start,
        end=anvil_end,
    )
    selected_start, selected_end = _yaml_block(
        lines,
        key=default_model,
        indent=6,
        start=provider_models_start,
        end=provider_models_end,
    )
    _replace_yaml_integer(
        lines,
        key="context_length",
        indent=8,
        start=selected_start,
        end=selected_end,
        value=selected["context_window"],
    )
    rendered = newline.join(lines)
    if trailing_newline:
        rendered += newline
    return rendered.encode("utf-8")


def _normalize_hermes_profiles(value: str) -> tuple[str, ...] | None:
    if not isinstance(value, str):
        raise ClientCatalogError("hermes_profiles must be 'all' or comma-separated names")
    requested = [item.strip() for item in value.split(",") if item.strip()]
    if not requested:
        raise ClientCatalogError("hermes_profiles must not be empty")
    if len(requested) == 1 and requested[0] == "all":
        return None
    for profile in requested:
        if (
            profile in {".", ".."}
            or "/" in profile
            or "\\" in profile
            or profile.startswith("-")
        ):
            raise ClientCatalogError("invalid Hermes profile name: %s" % profile)
    if len(set(requested)) != len(requested):
        raise ClientCatalogError("Hermes profile selection contains duplicates")
    return tuple(requested)


def _discover_hermes_profile_configs(
    hermes_home: str,
    hermes_profiles: str,
) -> dict[str, Path]:
    home = Path(os.path.expanduser(hermes_home))
    if home.is_symlink() or not home.is_dir():
        raise ClientCatalogError("Hermes home is not a regular directory")
    discovered: dict[str, Path] = {}
    default = home / "config.yaml"
    if default.exists():
        if default.is_symlink() or not default.is_file():
            raise ClientCatalogError("Hermes default config is not a regular file")
        discovered["default"] = default
    profiles = home / "profiles"
    if profiles.exists():
        if profiles.is_symlink() or not profiles.is_dir():
            raise ClientCatalogError("Hermes profiles path is not a regular directory")
        for directory in sorted(profiles.iterdir(), key=lambda item: item.name):
            if directory.is_symlink() or not directory.is_dir():
                continue
            config = directory / "config.yaml"
            if not config.exists():
                continue
            if config.is_symlink() or not config.is_file():
                raise ClientCatalogError(
                    "Hermes profile config is not a regular file: %s"
                    % directory.name
                )
            discovered[directory.name] = config
    selected = _normalize_hermes_profiles(hermes_profiles)
    if selected is None:
        if not discovered:
            raise ClientCatalogError("Hermes has no discoverable profile configs")
        return discovered
    missing = [profile for profile in selected if profile not in discovered]
    if missing:
        raise ClientCatalogError(
            "Hermes profile config is missing: %s" % ", ".join(missing)
        )
    return {profile: discovered[profile] for profile in selected}


def _run_hermes(
    hermes_bin: str,
    profile: str,
    arguments: list[str],
    *,
    timeout_seconds: int,
    run,
):
    try:
        return run(
            [os.path.expanduser(hermes_bin), "-p", profile, *arguments],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise ClientCatalogError(
            "Hermes profile command failed for %s" % profile
        ) from exc


def _read_hermes_profile_key(
    hermes_bin: str,
    profile: str,
    key: str,
    *,
    timeout_seconds: int,
    run,
    required: bool,
):
    completed = _run_hermes(
        hermes_bin,
        profile,
        ["config", "get", key, "--json"],
        timeout_seconds=timeout_seconds,
        run=run,
    )
    if completed.returncode:
        if required:
            raise ClientCatalogError(
                "Hermes profile %s has no readable %s configuration"
                % (profile, key)
            )
        return None
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise ClientCatalogError(
            "Hermes profile %s returned invalid JSON for %s" % (profile, key)
        ) from exc


def _read_hermes_profile(
    hermes_bin: str,
    profile: str,
    *,
    timeout_seconds: int,
    run,
    snapshot: bool = False,
) -> dict:
    if snapshot:
        completed = _run_hermes(hermes_bin, profile,
            ["config", "get", "--catalog-snapshot"],
            timeout_seconds=timeout_seconds, run=run)
        def unique(pairs):
            value = dict(pairs)
            if len(value) != len(pairs):
                raise ValueError("duplicate snapshot field")
            return value
        try:
            if (completed.returncode or not isinstance(completed.stdout, str)
                    or len(completed.stdout) > DEFAULT_MAX_RESPONSE_BYTES
                    or len(completed.stdout.encode("utf-8")) > DEFAULT_MAX_RESPONSE_BYTES):
                raise ValueError("snapshot unavailable")
            value = json.loads(completed.stdout, object_pairs_hook=unique)
            values, missing = value["values"], value["missing"]
            if (set(value) != {"schema", "values", "missing"}
                    or value["schema"] != "hermes-catalog-snapshot/v1"
                    or not isinstance(values, dict) or not isinstance(missing, list)
                    or any(not isinstance(key, str) for key in missing)
                    or len(set(missing)) != len(missing)
                    or set(values) & set(missing)
                    or set(values) | set(missing) != set(HERMES_PROFILE_KEYS)
                    or set(missing) & {"model", "compression", "providers"}):
                raise ValueError("snapshot shape differs")
        except (ValueError, TypeError, KeyError, UnicodeError):
            raise ClientCatalogError("Hermes profile %s native snapshot failed" % profile) from None
        return {key: values.get(key) for key in HERMES_PROFILE_KEYS}
    executor = ThreadPoolExecutor(max_workers=3)
    try:
        futures = {
            key: executor.submit(
                _read_hermes_profile_key,
                hermes_bin,
                profile,
                key,
                timeout_seconds=timeout_seconds,
                run=run,
                required=key in {"model", "compression", "providers"},
            )
            for key in HERMES_PROFILE_KEYS
        }
        return {key: future.result() for key, future in futures.items()}
    finally:
        # Keep scratch homes and owner fences alive until every running read exits.
        executor.shutdown(wait=True, cancel_futures=True)


def _hermes_ratio(value, *, label: str) -> float:  # noqa: ANN001
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ClientCatalogError("%s must be a numeric ratio" % label)
    parsed = float(value)
    if not 0 < parsed < 1:
        raise ClientCatalogError(
            "%s must be greater than zero and less than one" % label
        )
    return parsed


def render_hermes_profile_plan(
    catalog: Mapping,
    current: Mapping,
    *,
    profile: str,
) -> dict:
    """Return a secret-free plan for one isolated Hermes profile."""
    models = catalog.get("models")
    if not isinstance(models, Mapping):
        raise ClientCatalogError("catalog models are invalid")
    model = current.get("model")
    if not isinstance(model, Mapping):
        raise ClientCatalogError(
            "Hermes profile %s has no model configuration" % profile
        )
    provider = model.get("provider")
    alias = model.get("default")
    if provider != "anvil":
        return {
            "profile": profile,
            "managed": False,
            "provider": provider,
            "model": alias,
            "changed_keys": [],
            "updates": {},
        }
    selected = models.get(alias)
    if not isinstance(alias, str) or not isinstance(selected, Mapping):
        raise ClientCatalogError(
            "Hermes profile %s selects an Anvil alias absent from the router"
            % profile
        )

    compression = current.get("compression")
    if not isinstance(compression, Mapping) or compression.get("enabled") is not True:
        raise ClientCatalogError(
            "Hermes profile %s compression must remain enabled" % profile
        )
    threshold = _hermes_ratio(
        compression.get("threshold"), label="Hermes compression.threshold"
    )
    target_ratio = _hermes_ratio(
        compression.get("target_ratio"),
        label="Hermes compression.target_ratio",
    )
    if target_ratio >= threshold:
        raise ClientCatalogError(
            "Hermes compression target_ratio must remain below threshold"
        )
    if int(selected["context_window"] * (1 - threshold)) < selected["max_output_tokens"]:
        raise ClientCatalogError(
            "Hermes profile %s compression leaves less headroom than max output"
            % profile
        )

    vision = models.get("vision.general")
    vision_available = (
        isinstance(vision, Mapping) and "image" in vision.get("input", [])
    )
    raw_vision_current = current.get("auxiliary.vision")
    if raw_vision_current is not None and not isinstance(raw_vision_current, Mapping):
        raise ClientCatalogError(
            "Hermes profile %s auxiliary vision configuration must be a table"
            % profile
        )
    vision_current = raw_vision_current or {}
    compression_current = current.get("auxiliary.compression")
    compression_current = (
        compression_current if isinstance(compression_current, Mapping) else {}
    )
    updates = {
        "model.context_length": selected["context_window"],
        "model.max_tokens": selected["max_output_tokens"],
        "auxiliary.compression.context_length": selected["context_window"],
    }
    current_values = {
        "model.context_length": model.get("context_length"),
        "model.max_tokens": model.get("max_tokens"),
        "auxiliary.compression.context_length": compression_current.get(
            "context_length"
        ),
    }
    unsets = []
    if vision_available:
        updates.update({
            "auxiliary.vision.provider": "anvil",
            "auxiliary.vision.model": "vision.general",
        })
        current_values.update({
            "auxiliary.vision.provider": vision_current.get("provider"),
            "auxiliary.vision.model": vision_current.get("model"),
        })
    elif vision_current.get("provider") == "anvil":
        # The router is authoritative for Anvil aliases. Remove only the stale
        # Anvil-owned auxiliary block; an independently selected cloud vision
        # provider remains outside this reconciler's ownership.
        unsets.append("auxiliary.vision")

    providers = current.get("providers")
    provider_config = (
        providers.get(provider) if isinstance(providers, Mapping) else None
    )
    if not isinstance(provider_config, Mapping):
        raise ClientCatalogError(
            "Hermes profile %s has no Anvil provider configuration" % profile
        )
    old_provider_models = provider_config.get("models")
    old_provider_models = (
        old_provider_models if isinstance(old_provider_models, Mapping) else {}
    )
    rendered_provider_models = {}
    for model_id in HERMES_LEGACY_TEXT_ALIASES:
        metadata = models.get(model_id)
        if not isinstance(metadata, Mapping):
            continue
        existing = old_provider_models.get(model_id)
        row = dict(existing) if isinstance(existing, Mapping) else {}
        row["context_length"] = metadata["context_window"]
        rendered_provider_models[model_id] = row
    updates.update(
        {
            "providers.%s.default_model" % provider: alias,
            "providers.%s.context_length" % provider: selected["context_window"],
            "providers.%s.models" % provider: rendered_provider_models,
        }
    )
    current_values.update(
        {
            "providers.%s.default_model" % provider: provider_config.get(
                "default_model"
            ),
            "providers.%s.context_length" % provider: provider_config.get(
                "context_length"
            ),
            "providers.%s.models" % provider: old_provider_models,
        }
    )
    extra_body = provider_config.get("extra_body")
    if isinstance(extra_body, Mapping) and "chat_template_kwargs" in extra_body:
        remaining_extra_body = dict(extra_body)
        remaining_extra_body.pop("chat_template_kwargs")
        extra_body_key = "providers.%s.extra_body" % provider
        if remaining_extra_body:
            updates[extra_body_key] = remaining_extra_body
            current_values[extra_body_key] = extra_body
        else:
            unsets.append(extra_body_key)

    custom_providers = current.get("custom_providers")
    rendered_custom = (
        json.loads(json.dumps(custom_providers))
        if isinstance(custom_providers, list)
        else []
    )
    custom_changed = False
    anvil_custom_found = False
    for custom in rendered_custom:
        if not isinstance(custom, dict):
            continue
        name = custom.get("name")
        if not isinstance(name, str) or not name.casefold().startswith("anvil"):
            continue
        anvil_custom_found = True
        if custom.get("model") != alias:
            custom["model"] = alias
            custom_changed = True
        old_models = custom.get("models")
        rendered_models = dict(old_models) if isinstance(old_models, Mapping) else {}
        for model_id, metadata in models.items():
            existing = rendered_models.get(model_id)
            row = dict(existing) if isinstance(existing, Mapping) else {}
            if row.get("context_length") != metadata["context_window"]:
                row["context_length"] = metadata["context_window"]
                custom_changed = True
            rendered_models[model_id] = row
        for model_id in tuple(rendered_models):
            if model_id not in models:
                rendered_models.pop(model_id)
                custom_changed = True
        custom["models"] = rendered_models
    if not anvil_custom_found:
        raise ClientCatalogError(
            "Hermes profile %s has no Anvil custom provider catalog" % profile
        )
    if custom_changed:
        updates["custom_providers"] = rendered_custom
        current_values["custom_providers"] = custom_providers

    changed_update_keys = [
        key for key, value in updates.items() if current_values.get(key) != value
    ]
    changed_keys = [*changed_update_keys, *unsets]
    return {
        "profile": profile,
        "managed": True,
        "provider": provider,
        "model": alias,
        "context_window": selected["context_window"],
        "max_output_tokens": selected["max_output_tokens"],
        "compression": {
            "enabled": True,
            "threshold": threshold,
            "target_ratio": target_ratio,
        },
        "vision_model": "vision.general" if vision_available else None,
        "vision_context_window": vision["context_window"] if vision_available else None,
        "changed_keys": changed_keys,
        "updates": {key: updates[key] for key in changed_update_keys},
        "unsets": unsets,
    }


def plan_hermes_profiles(
    catalog: Mapping,
    *,
    hermes_bin: str,
    hermes_home: str,
    hermes_profiles: str,
    timeout_seconds: int,
    run=subprocess.run,
    snapshot: bool = False,
) -> tuple[list[dict], dict[str, Path]]:
    configs = _discover_hermes_profile_configs(hermes_home, hermes_profiles)
    rows = []
    for profile in configs:
        current = _read_hermes_profile(
            hermes_bin,
            profile,
            timeout_seconds=timeout_seconds,
            run=run,
            snapshot=snapshot,
        )
        rows.append(render_hermes_profile_plan(catalog, current, profile=profile))
    return rows, configs


def _hermes_config_value(value) -> str:  # noqa: ANN001
    if isinstance(value, (dict, list, bool, int, float)):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def _apply_hermes_profile_plans(
    rows: list[Mapping],
    *,
    hermes_bin: str,
    timeout_seconds: int,
    run=subprocess.run,
) -> None:
    for row in rows:
        profile = row["profile"]
        for key in row.get("unsets", []):
            completed = _run_hermes(
                hermes_bin,
                profile,
                ["config", "unset", key],
                timeout_seconds=timeout_seconds,
                run=run,
            )
            if completed.returncode:
                raise ClientCatalogError(
                    "Hermes profile %s removal failed for %s" % (profile, key)
                )
        for key, value in row.get("updates", {}).items():
            completed = _run_hermes(
                hermes_bin,
                profile,
                ["config", "set", key, _hermes_config_value(value)],
                timeout_seconds=timeout_seconds,
                run=run,
            )
            if completed.returncode:
                raise ClientCatalogError(
                    "Hermes profile %s update failed for %s" % (profile, key)
                )
        if row.get("updates") or row.get("unsets"):
            checked = _run_hermes(
                hermes_bin,
                profile,
                ["config", "check"],
                timeout_seconds=timeout_seconds,
                run=run,
            )
            if checked.returncode:
                raise ClientCatalogError(
                    "Hermes profile %s failed config validation" % profile
                )


def _render_fenced_hermes_profiles(configs, originals, catalog, *, hermes_bin, timeout_seconds, run, snapshot=False):
    """Read and render Hermes only from journal bytes in a disposable home."""
    try:
        import yaml
    except ImportError as exc:
        raise ClientCatalogError("fenced Hermes requires the pinned YAML renderer") from exc

    class UniqueLoader(yaml.SafeLoader):
        pass

    def unique_mapping(loader, node):
        loader.flatten_mapping(node)
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=True)
            try:
                if key in result:
                    raise ClientCatalogError("Hermes config contains duplicate keys")
                result[key] = loader.construct_object(value_node, deep=True)
            except TypeError as exc:
                raise ClientCatalogError("Hermes config contains an invalid mapping key") from exc
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)

    def path_for(document, key):
        if key == "custom_providers":
            return (key,)
        if key.startswith("providers.anvil.") and key.removeprefix("providers.anvil.") in {
                "default_model", "context_length", "models", "extra_body"}:
            return ("providers", "anvil", key.removeprefix("providers.anvil."))
        if key in {"model.context_length", "model.max_tokens",
                   "auxiliary.compression.context_length", "auxiliary.vision.provider",
                   "auxiliary.vision.model", "auxiliary.vision"}:
            for section in ("auxiliary.compression", "auxiliary.vision"):
                if section in document and (key == section or key.startswith(section + ".")):
                    return (section, *key[len(section) + 1:].split(".")) if key != section else (section,)
            return tuple(key.split("."))
        raise ClientCatalogError("unsupported fenced Hermes update")

    def change(document, key, value, *, remove=False):
        path = path_for(document, key)
        parent = document
        for part in path[:-1]:
            if not isinstance(parent, dict):
                raise ClientCatalogError("Hermes config section is not a mapping")
            if part not in parent:
                if remove:
                    return
                parent[part] = {}
            parent = parent[part]
        if not isinstance(parent, dict):
            raise ClientCatalogError("Hermes config section is not a mapping")
        if remove:
            parent.pop(path[-1], None)
        else:
            parent[path[-1]] = value

    def configured(document, key):
        if key in document:
            return document[key]
        value = document
        for part in key.split("."):
            if not isinstance(value, dict):
                return None
            value = value.get(part)
        return value

    selected = ",".join(configs)
    if _normalize_hermes_profiles(selected) != tuple(configs):
        raise ClientCatalogError("Hermes profile names cannot bind a scratch render")
    with tempfile.TemporaryDirectory(prefix="anvil-hermes-render-") as temporary:
        root = Path(temporary)
        for profile in configs:
            target = root / "config.yaml" if profile == "default" else root / "profiles" / profile / "config.yaml"
            target.parent.mkdir(parents=True, exist_ok=True)
            before = originals[profile]
            if before is None:
                raise ClientCatalogError("Hermes profile changed before scratch render")
            target.write_bytes(before)
            target.chmod(0o600)

        def scratch_run(argv, **kwargs):
            env = {**os.environ, "HOME": str(root), "HERMES_HOME": str(root),
                   "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "data"),
                   "XDG_CACHE_HOME": str(root / "cache")}
            return run(argv, env=env, **kwargs)

        rows = []
        for profile in configs:
            path = root / ("config.yaml" if profile == "default"
                           else "profiles/" + profile + "/config.yaml")
            try:
                source = path.read_bytes()
                if any(isinstance(event, yaml.events.AliasEvent) for event in yaml.parse(source)):
                    raise ClientCatalogError("Hermes config aliases are not supported for fenced writes")
                document = yaml.load(source, Loader=UniqueLoader)
            except yaml.YAMLError:
                raise ClientCatalogError("Hermes config cannot be parsed safely") from None
            if not isinstance(document, dict):
                raise ClientCatalogError("Hermes config is not a mapping")
            row = render_hermes_profile_plan(catalog,
                {key: configured(document, key) for key in HERMES_PROFILE_KEYS}, profile=profile)
            rows.append(row)
            if not row.get("changed_keys"):
                continue
            try:
                for key in row.get("unsets", ()):
                    change(document, key, None, remove=True)
                for key, value in row.get("updates", {}).items():
                    change(document, key, value)
                rendered = yaml.safe_dump(document, sort_keys=False,
                                          allow_unicode=True).encode("utf-8")
                if yaml.safe_load(rendered) != document:
                    raise ClientCatalogError("Hermes config did not round-trip")
                if render_hermes_profile_plan(catalog,
                        {key: configured(document, key) for key in HERMES_PROFILE_KEYS},
                        profile=profile)["changed_keys"]:
                    raise ClientCatalogError("Hermes source render did not converge")
                path.write_bytes(rendered)
            except yaml.YAMLError:
                raise ClientCatalogError("Hermes config cannot be rendered safely") from None
            if _run_hermes(hermes_bin, row["profile"],
                    ["config", "check"], timeout_seconds=timeout_seconds,
                    run=scratch_run).returncode:
                raise ClientCatalogError("Hermes scratch config failed validation")
        verified, discovered = plan_hermes_profiles(catalog, hermes_bin=hermes_bin,
            hermes_home=str(root), hermes_profiles=selected, timeout_seconds=timeout_seconds,
            run=scratch_run, snapshot=snapshot)
        observed_fields = ("profile", "managed", "provider", "model", "context_window",
                           "max_output_tokens", "compression", "vision_model",
                           "vision_context_window")
        if (set(discovered) != set(configs) or len(verified) != len(rows)
                or any(observed.get("changed_keys") or any(
                    observed.get(field) != planned.get(field) for field in observed_fields)
                    for planned, observed in zip(rows, verified))):
            raise ClientCatalogError("Hermes scratch render failed verification")
        rendered = {}
        for profile, path in discovered.items():
            if path.is_symlink() or not path.is_file():
                raise ClientCatalogError("Hermes scratch render is not a regular file")
            with path.open("rb") as stream:
                raw = stream.read(DEFAULT_MAX_RESPONSE_BYTES + 1)
            if len(raw) > DEFAULT_MAX_RESPONSE_BYTES:
                raise ClientCatalogError("Hermes scratch render exceeds native file limit")
            rendered[profile] = raw
        return rows, rendered


def _json_bytes(payload: Mapping) -> bytes:
    return (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _file_sha256(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write(path: Path, value: bytes, *, mode: int | None = None,
                  journal=None, effect_id: str | None = None) -> None:
    if journal is not None:
        journal.write(effect_id, value, mode=mode if mode is not None else 0o600)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".%s." % path.name, dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode if mode is not None else 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _backup(paths: list[Path], root: Path, config_sha256: str, *, journal=None) -> Path:
    files = journal.files if journal is not None else None
    if files is not None:
        files.directory(root, create=True, private=True)
    else:
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = root / (stamp + "-" + config_sha256[:12])
    suffix = 1
    while candidate.exists():
        candidate = root / (stamp + "-" + config_sha256[:12] + "-%d" % suffix)
        suffix += 1
    if files is not None:
        files.directory(candidate, create=True, private=True)
    else:
        candidate.mkdir(mode=0o700)
    entries = []
    for index, source in enumerate(paths):
        source_bytes = files.read(source) if files is not None else source.read_bytes() if source.exists() else None
        if source_bytes is None:
            entries.append({"source": str(source), "backup": None, "existed": False})
            continue
        target = candidate / ("%02d-%s" % (index, source.name))
        # Capture and verify the exact bytes before any mutation can rely on this
        # backup.  copy2 may otherwise race a concurrent writer after its copy.
        mode = files.mode(source) if files is not None else stat.S_IMODE(source.stat().st_mode)
        if files is not None:
            files.write(target, source_bytes, private=True, expected=None)
        else:
            _atomic_write(target, source_bytes, mode=mode)
        if (files.read(target, private=True) if files is not None else target.read_bytes()) != source_bytes:
            raise ClientCatalogError("backup verification did not preserve original bytes")
        entries.append({
            "source": str(source),
            "backup": target.name,
            "existed": True,
            "sha256": _sha256_bytes(source_bytes),
            "mode": mode,
        })
    manifest = {"config_sha256": config_sha256, "files": entries}
    manifest_path = candidate / "manifest.json"
    if files is not None:
        files.write(manifest_path, _json_bytes(manifest), private=True, expected=None)
    else:
        _atomic_write(manifest_path, _json_bytes(manifest), mode=0o600)
    if (json.loads(files.read(manifest_path, private=True)) if files is not None else _read_json_file(manifest_path)) != manifest:
        raise ClientCatalogError("backup manifest verification did not match")
    if os.name != "nt" and files is None:
        descriptor = os.open(candidate, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return candidate


def _restore_backup(bundle: Path) -> None:
    manifest = _read_json_file(bundle / "manifest.json")
    for entry in manifest.get("files", []):
        source = Path(entry["source"])
        if entry.get("existed"):
            backup = bundle / entry["backup"]
            _atomic_write(source, backup.read_bytes(), mode=entry.get("mode", 0o600))
        elif source.exists():
            source.unlink()


def _summary(
    catalog: Mapping,
    *,
    clients: tuple[str, ...],
    changed: list[str],
    backup: Path | None,
    restarted: bool,
    hermes_rows: list[Mapping] | None,
    hermes_restarted: bool,
    dry_run: bool,
    exclusions: Mapping | None = None,
    openclaw_allowed_aliases: tuple[str, ...] = (),
) -> dict:
    models = catalog["models"]
    return {
        "config_sha256": catalog["config_sha256"],
        "route_revision": catalog.get("route_revision"),
        "effective_route_sha256": catalog.get("effective_route_sha256"),
        "package_version": catalog.get("package_version"),
        "clients": list(clients),
        "client_excluded_aliases": dict(exclusions or {}),
        "openclaw_allowed_aliases": list(openclaw_allowed_aliases),
        "models": [
            {
                "id": alias,
                "context_window": models[alias]["context_window"],
                "max_output_tokens": models[alias]["max_output_tokens"],
            }
            for alias in models
        ],
        "changed": changed,
        "backup_created": backup is not None,
        "openclaw_restarted": restarted,
        "hermes_profiles": [
            {
                key: row[key]
                for key in (
                    "profile",
                    "managed",
                    "provider",
                    "model",
                    "context_window",
                    "max_output_tokens",
                    "compression",
                    "vision_model",
                    "vision_context_window",
                    "changed_keys",
                )
                if key in row
            }
            for row in (hermes_rows or [])
        ],
        "hermes_restarted": hermes_restarted,
        "dry_run": dry_run,
    }


def _environment_reference(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name
        or name[0] not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ_"
        or any(character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for character in name)
    ):
        raise ClientCatalogError("Hermes media environment reference is invalid")
    return name


def _hermes_media_skill_bytes() -> bytes:
    path = Path(__file__).resolve().parent / "_hermes_skills" / "anvil-media" / "SKILL.md"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
        raise ClientCatalogError("packaged Hermes media skill is unavailable")
    payload = path.read_bytes()
    if not payload.startswith(b"---\nname: anvil-media\n"):
        raise ClientCatalogError("packaged Hermes media skill is invalid")
    return payload


def _hermes_media_skill_path(hermes_home: str, skill_path: str) -> Path:
    home = Path(os.path.expanduser(hermes_home)).resolve(strict=False)
    root = (home / "skills").resolve(strict=False)
    target = Path(os.path.expanduser(skill_path)).resolve(strict=False)
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ClientCatalogError(
            "Hermes media skill path must remain under the Hermes skills directory"
        ) from exc
    if target.exists() and (target.is_symlink() or not target.is_file()):
        raise ClientCatalogError("Hermes media skill target is not a regular file")
    return target


def _hermes_media_server(
    *,
    anvil_command: str,
    mcp_url_env: str,
    token_env: str,
) -> dict:
    if (
        not isinstance(anvil_command, str)
        or not anvil_command
        or len(anvil_command) > 512
        or "\x00" in anvil_command
    ):
        raise ClientCatalogError("Anvil command for Hermes media is invalid")
    mcp_url_env = _environment_reference(mcp_url_env)
    token_env = _environment_reference(token_env)
    return {
        "command": anvil_command,
        "args": [
            "mcp",
            "serve",
            "--controller-url",
            "${%s}" % mcp_url_env,
            "--auth-env",
            token_env,
        ],
        "env": {token_env: "${%s}" % token_env},
        "tools": {
            "include": list(HERMES_MEDIA_TOOLS),
            "resources": False,
            "prompts": False,
        },
    }


def _hermes_media_raw_block(config: Path) -> str | None:
    """Return Hermes' raw ``mcp_servers.anvil-media`` YAML block.

    ``hermes config get`` intentionally returns a resolved value, including
    values loaded from the profile's ``.env`` file.  The reconciler must verify
    that the file still contains environment references without retaining or
    comparing the resolved credential.  Hermes itself owns this compact YAML
    shape; this scanner only locates the one mapping written by ``config set``
    and fails closed for duplicate or unexpected structure.
    """

    try:
        if config.stat().st_size > DEFAULT_MAX_RESPONSE_BYTES:
            return None
        lines = config.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    parents = [index for index, line in enumerate(lines) if line == "mcp_servers:"]
    if len(parents) != 1:
        return None
    parent = parents[0]
    parent_end = next(
        (
            index
            for index in range(parent + 1, len(lines))
            if lines[index] and not lines[index][0].isspace()
        ),
        len(lines),
    )
    children = [
        index
        for index in range(parent + 1, parent_end)
        if lines[index] == "  anvil-media:"
    ]
    if len(children) != 1:
        return None
    child = children[0]
    child_end = next(
        (
            index
            for index in range(child + 1, parent_end)
            if lines[index]
            and len(lines[index]) - len(lines[index].lstrip()) <= 2
        ),
        parent_end,
    )
    return "\n".join(lines[child:child_end])


def _hermes_media_server_matches(
    observed: object,
    expected: Mapping,
    *,
    config: Path,
    mcp_url_env: str,
    token_env: str,
) -> bool:
    """Compare a resolved Hermes value while proving raw env references."""

    if observed == expected:
        return True
    if not isinstance(observed, Mapping):
        return False
    block = _hermes_media_raw_block(config)
    if block is None:
        return False
    url_reference = "${%s}" % mcp_url_env
    token_reference = "${%s}" % token_env
    stripped = [line.strip() for line in block.splitlines()]
    if stripped.count("- " + url_reference) != 1:
        return False
    if stripped.count("%s: %s" % (token_env, token_reference)) != 1:
        return False
    try:
        normalized = json.loads(json.dumps(observed))
        expected_args = expected["args"]
        observed_args = normalized["args"]
        url_index = expected_args.index(url_reference)
        if not isinstance(observed_args[url_index], str) or not observed_args[url_index]:
            return False
        observed_args[url_index] = url_reference
        observed_token = normalized["env"][token_env]
        if not isinstance(observed_token, str) or not observed_token:
            return False
        normalized["env"][token_env] = token_reference
    except (KeyError, TypeError, ValueError, IndexError):
        return False
    return normalized == expected


def sync_hermes_media(
    *,
    hermes_bin: str = DEFAULT_HERMES_BIN,
    hermes_home: str = DEFAULT_HERMES_HOME,
    hermes_profiles: str = "default",
    skill_path: str = DEFAULT_HERMES_MEDIA_SKILL,
    backup_root: str = DEFAULT_HERMES_MEDIA_BACKUP_ROOT,
    anvil_command: str = "anvil-serving",
    mcp_url_env: str = "ANVIL_MEDIA_MCP_URL",
    token_env: str = "ANVIL_ROUTER_TOKEN",
    restart_hermes_on_change: bool = False,
    dry_run: bool = True,
    confirm: bool = False,
    timeout_seconds: int = 15,
    run=subprocess.run,
    restart_hermes: Callable[[], int] | None = None,
    fence=None,
    grant=None,
    canonical_contract: bytes | None = None,
) -> dict:
    """Legacy media path; fenced profile writes await the bounded owner writer."""
    if not dry_run and confirm and fence is None and (grant is not None or canonical_contract is not None):
        raise ClientCatalogError("owner apply requires a native fence")
    if fence is not None:
        from .propagation_fencing import PropagationFenceError
        raise PropagationFenceError("UnsupportedCapability")
    from .propagation_fencing import NativeMutationFence
    guard = NativeMutationFence.legacy_catalog_write(Path.home()) if not dry_run and confirm else nullcontext()
    with guard:
        return _sync_hermes_media(
            hermes_bin=hermes_bin, hermes_home=hermes_home, hermes_profiles=hermes_profiles,
            skill_path=skill_path, backup_root=backup_root, anvil_command=anvil_command,
            mcp_url_env=mcp_url_env, token_env=token_env,
            restart_hermes_on_change=restart_hermes_on_change, dry_run=dry_run,
            confirm=confirm, timeout_seconds=timeout_seconds, run=run,
            restart_hermes=restart_hermes,
        )


def _sync_hermes_media(
    *,
    hermes_bin: str = DEFAULT_HERMES_BIN,
    hermes_home: str = DEFAULT_HERMES_HOME,
    hermes_profiles: str = "default",
    skill_path: str = DEFAULT_HERMES_MEDIA_SKILL,
    backup_root: str = DEFAULT_HERMES_MEDIA_BACKUP_ROOT,
    anvil_command: str = "anvil-serving",
    mcp_url_env: str = "ANVIL_MEDIA_MCP_URL",
    token_env: str = "ANVIL_ROUTER_TOKEN",
    restart_hermes_on_change: bool = False,
    dry_run: bool = True,
    confirm: bool = False,
    timeout_seconds: int = 15,
    run=subprocess.run,
    restart_hermes: Callable[[], int] | None = None,
) -> dict:
    """Reconcile the narrow Anvil media MCP server and packaged Hermes skill."""

    if (
        not isinstance(timeout_seconds, int)
        or isinstance(timeout_seconds, bool)
        or timeout_seconds < 1
        or timeout_seconds > 120
    ):
        raise ClientCatalogError("timeout_seconds must be between 1 and 120")
    configs = _discover_hermes_profile_configs(hermes_home, hermes_profiles)
    target = _hermes_media_skill_path(hermes_home, skill_path)
    skill = _hermes_media_skill_bytes()
    server = _hermes_media_server(
        anvil_command=anvil_command,
        mcp_url_env=mcp_url_env,
        token_env=token_env,
    )
    rows = []
    for profile in configs:
        current = _read_hermes_profile_key(
            hermes_bin,
            profile,
            "mcp_servers.anvil-media",
            timeout_seconds=timeout_seconds,
            run=run,
            required=False,
        )
        rows.append(
            {
                "profile": profile,
                "changed": not _hermes_media_server_matches(
                    current,
                    server,
                    config=configs[profile],
                    mcp_url_env=mcp_url_env,
                    token_env=token_env,
                ),
                "config": configs[profile],
            }
        )
    skill_sha256 = _sha256_bytes(skill)
    changed = []
    if _file_sha256(target) != skill_sha256:
        changed.append("skill")
    changed.extend(
        "hermes:" + row["profile"] for row in rows if row["changed"]
    )
    summary = {
        "schema": "anvil-serving.hermes-media-sync/v1",
        "profiles": [
            {"profile": row["profile"], "changed": row["changed"]}
            for row in rows
        ],
        "changed": changed,
        "skillSha256": skill_sha256,
        "tools": list(HERMES_MEDIA_TOOLS),
        "mcpUrlEnv": mcp_url_env,
        "tokenEnv": token_env,
        "backupCreated": False,
        "hermesRestarted": False,
        "dryRun": True,
    }
    if dry_run or not confirm:
        return summary
    desired_sha256 = _sha256_bytes(
        skill + _json_bytes({"mcp_server": server})
    )
    backup = None
    if changed:
        backup_paths = []
        if "skill" in changed:
            backup_paths.append(target)
        backup_paths.extend(row["config"] for row in rows if row["changed"])
        backup = _backup(
            backup_paths,
            Path(os.path.expanduser(backup_root)),
            desired_sha256,
        )
        try:
            if "skill" in changed:
                _atomic_write(target, skill, mode=0o644)
            for row in rows:
                if not row["changed"]:
                    continue
                completed = _run_hermes(
                    hermes_bin,
                    row["profile"],
                    [
                        "config",
                        "set",
                        "mcp_servers.anvil-media",
                        _hermes_config_value(server),
                    ],
                    timeout_seconds=timeout_seconds,
                    run=run,
                )
                if completed.returncode:
                    raise ClientCatalogError(
                        "Hermes media MCP update failed for %s" % row["profile"]
                    )
                checked = _run_hermes(
                    hermes_bin,
                    row["profile"],
                    ["config", "check"],
                    timeout_seconds=timeout_seconds,
                    run=run,
                )
                if checked.returncode:
                    raise ClientCatalogError(
                        "Hermes profile %s failed config validation" % row["profile"]
                    )
            for row in rows:
                observed = _read_hermes_profile_key(
                    hermes_bin,
                    row["profile"],
                    "mcp_servers.anvil-media",
                    timeout_seconds=timeout_seconds,
                    run=run,
                    required=True,
                )
                if not _hermes_media_server_matches(
                    observed,
                    server,
                    config=row["config"],
                    mcp_url_env=mcp_url_env,
                    token_env=token_env,
                ):
                    raise ClientCatalogError(
                        "Hermes media MCP verification still reports configuration drift"
                    )
            if _file_sha256(target) != skill_sha256:
                raise ClientCatalogError(
                    "Hermes media skill verification still reports file drift"
                )
        except Exception:
            _restore_backup(backup)
            raise
    restarted = False
    if changed and restart_hermes_on_change:
        restart_hermes = restart_hermes or (lambda: 1)
        if restart_hermes() != 0:
            if backup is not None:
                _restore_backup(backup)
                if restart_hermes() != 0:
                    raise ClientCatalogError(
                        "Hermes media rollback was restored on disk but its restart failed"
                    )
            raise ClientCatalogError(
                "Hermes media configuration was restored after gateway restart failed"
            )
        restarted = True
    return {
        **summary,
        "backupCreated": backup is not None,
        "hermesRestarted": restarted,
        "dryRun": False,
    }


@dataclass(frozen=True)
class NativeCatalogTarget:
    """One protected client installation or Hermes profile in a catalog batch."""

    target_id: str
    installation_id: str
    profile_id: str
    runtime_id: str
    expected_identity_ref: str
    expected_identity_digest: str
    client: str
    state_path: str
    openclaw_config: str | None = None
    pi_models: str | None = None
    pi_settings: str | None = None
    hermes_home: str | None = None
    hermes_bin: str | None = None
    hermes_profile: str | None = None
    hermes_config: str | None = None
    pi_exclude_aliases: str = ""
    openclaw_exclude_aliases: str = ""
    openclaw_allow_aliases: str = ""
    align_compaction_reserve: bool = False


def native_catalog_effect_targets(target: NativeCatalogTarget) -> dict[str, Path]:
    """Derive exact native effect names and paths for one installed target."""
    from .control_plane.propagation import _id

    if not isinstance(target, NativeCatalogTarget):
        raise ClientCatalogError("invalid native catalog target")
    _id(target.target_id)
    if (target.client not in {"pi", "openclaw", "hermes"}
            or type(target.state_path) is not str
            or type(target.align_compaction_reserve) is not bool
            or any(type(value) is not str for value in (
                target.pi_exclude_aliases, target.openclaw_exclude_aliases,
                target.openclaw_allow_aliases))):
        raise ClientCatalogError("invalid native catalog target")
    paths = {"state": target.state_path}
    if target.client == "pi":
        if (type(target.pi_models) is not str or type(target.pi_settings) is not str
                or target.openclaw_config is not None
                or any(value is not None for value in (
                    target.hermes_home, target.hermes_bin, target.hermes_profile,
                    target.hermes_config))):
            raise ClientCatalogError("invalid native Pi paths")
        paths.update(pi_models=target.pi_models, pi_settings=target.pi_settings)
    elif target.client == "openclaw":
        if (type(target.openclaw_config) is not str or target.pi_models is not None
                or target.pi_settings is not None
                or any(value is not None for value in (
                    target.hermes_home, target.hermes_bin, target.hermes_profile,
                    target.hermes_config))):
            raise ClientCatalogError("invalid native OpenClaw path")
        paths["openclaw"] = target.openclaw_config
        paths["openclaw_env"] = str(Path(target.openclaw_config).parent / ".env")
    else:
        profile = target.hermes_profile
        home = target.hermes_home
        binary = target.hermes_bin
        config = target.hermes_config
        if (type(profile) is not str or _normalize_hermes_profiles(profile) != (profile,)
                or type(home) is not str or type(binary) is not str or type(config) is not str
                or not Path(binary).is_absolute() or ".." in Path(binary).parts
                or Path(config) != Path(home) / ("config.yaml" if profile == "default"
                                               else "profiles/" + profile + "/config.yaml")
                or any(value is not None for value in (
                    target.openclaw_config, target.pi_models, target.pi_settings))
                or target.pi_exclude_aliases or target.openclaw_exclude_aliases
                or target.openclaw_allow_aliases or target.align_compaction_reserve):
            raise ClientCatalogError("invalid native Hermes profile")
        paths["hermes:" + profile] = config
    suffix = hashlib.sha256(target.target_id.encode("ascii")).hexdigest()
    effects = {"catalog-" + suffix + "-" + name: Path(value) for name, value in paths.items()}
    if any(not path.is_absolute() or ".." in path.parts for path in effects.values()):
        raise ClientCatalogError("native catalog path must be absolute")
    if os.name == "nt" and any(
            part.endswith((" ", ".")) or ":" in part
            for path in effects.values() for part in path.parts[1:]):
        raise ClientCatalogError("noncanonical native catalog path")
    return effects


class _ScopedCatalogJournal:
    def __init__(self, journal, target_id: str) -> None:
        self.journal = journal
        self.prefix = "catalog-" + hashlib.sha256(target_id.encode("ascii")).hexdigest() + "-"
        self.files = journal.files
        self.catalog_digest = journal.catalog_digest

    def _name(self, effect: str) -> str:
        if not effect.startswith("catalog-"):
            raise ClientCatalogError("invalid scoped catalog effect")
        return self.prefix + effect[len("catalog-"):]

    @property
    def started_effects(self) -> tuple[str, ...]:
        return tuple("catalog-" + name[len(self.prefix):]
                     for name in self.journal.started_effects if name.startswith(self.prefix))

    def read(self, path):
        return self.journal.read(path)

    def begin_effect(self, effect, path, before, desired):
        return self.journal.begin_effect(self._name(effect), path, before, desired)

    def bind_backup(self, effect, backup):
        return self.journal.bind_backup(self._name(effect), backup)

    def require_before_bytes(self, effect, observed):
        return self.journal.require_before_bytes(self._name(effect), observed)

    def write(self, effect, value, *, mode=0o600):
        return self.journal.write(self._name(effect), value, mode=mode)

    def observe_bytes(self, effect, observed):
        return self.journal.observe_bytes(self._name(effect), observed)

    def mark_uncertain(self, effect):
        return self.journal.mark_uncertain(self._name(effect))

    def is_verified(self, effect):
        return self.journal.is_verified(self._name(effect))


def sync_client_catalog_batch(*, targets: tuple[NativeCatalogTarget, ...],
                              base_url: str, backup_root: str, expected_config_sha256: str,
                              environ: Mapping[str, str], fence, grant,
                              canonical_contract: bytes, dry_run: bool = True,
                              opener=None, hermes_run=subprocess.run,
                              hermes_snapshot: bool = False,
                              hermes_run_thread_safe: bool = False,
                              read_only: str | None = None,
                              completed_job: tuple[str, str] | None = None) -> list[dict]:
    """Reconcile distinct installations in one owner reservation.

    ``hermes_snapshot`` requires an explicitly qualified native launcher that
    supplies the fixed six-field snapshot protocol. Failure never downgrades
    that selected reader to separate queries. Its pre-apply inspection overlaps
    at most three independent targets, including their native config checks.
    Held-file I/O and all mutation paths stay serial. Caller-owned transports
    stay serial unless their native runner explicitly opts into thread safety.
    """
    from .control_plane.propagation import MAX_TARGETS, parse_contract

    if (type(targets) is not tuple or not targets or len(targets) > MAX_TARGETS
            or any(type(target) is not NativeCatalogTarget for target in targets)
            or type(dry_run) is not bool or type(hermes_snapshot) is not bool
            or type(hermes_run_thread_safe) is not bool
            or fence.owner.resource_id != "client-catalog"
            or read_only not in {None, "inspect", "completed"}
            or read_only is not None and not dry_run
            or read_only == "completed" and (type(completed_job) is not tuple
                or len(completed_job) != 2 or any(type(value) is not str for value in completed_job))
            or read_only != "completed" and completed_job is not None):
        raise ClientCatalogError("invalid native catalog batch")
    targets = tuple(sorted(targets, key=lambda target: target.target_id))
    bindings = [native_catalog_effect_targets(target) for target in targets]
    contract = parse_contract(canonical_contract)
    approved = {row["target_id"]: row for row in contract.value["targets"]
                if fence.owner.resource_id in row["resource_keys"]
                and "catalog-apply" in row["effects"]}
    identity_fields = ("target_id", "installation_id", "profile_id", "runtime_id",
                       "expected_identity_ref", "expected_identity_digest")
    if (len({target.target_id for target in targets}) != len(targets)
            or any(target.target_id not in approved or any(
                getattr(target, field) != approved[target.target_id][field]
                for field in identity_fields) for target in targets)):
        raise ClientCatalogError("native catalog target is not approved")
    paths = [path for binding in bindings for path in binding.values()]
    read_only_paths = {Path(target.openclaw_config).parent / "service-env" /
                       "ai.openclaw.gateway.env" for target in targets
                       if target.client == "openclaw"}
    home = fence.owner.storage_root.resolve(strict=True)
    if any(path.name.casefold() == ".env" and path.parent.resolve() == home
           for path in paths):
        raise ClientCatalogError("shared home environment is not a catalog target")
    if (len(set(paths)) != len(paths) or set(paths) & read_only_paths
            or expected_config_sha256 != grant.catalog_digest
            or dict(grant.effect_targets) != {name: str(path) for binding in bindings
                                              for name, path in binding.items()}):
        raise ClientCatalogError("native catalog file binding differs")
    fence.validate_backup_root(Path(backup_root))
    if read_only == "inspect":
        context = fence.inspect(grant, canonical_contract=canonical_contract, target_paths=paths)
    elif read_only == "completed":
        context = fence.observe_completed(grant, canonical_contract=canonical_contract,
            target_paths=paths, job_id=completed_job[0], job_digest=completed_job[1])
    else:
        context = (fence.preview(grant, canonical_contract=canonical_contract, target_paths=paths)
                   if dry_run else fence.transaction(grant, canonical_contract=canonical_contract,
                                                     target_paths=paths))
    with context as journal:
        parallel = (read_only == "inspect" and hermes_snapshot
                    and opener is None and len(targets) > 1
                    and (hermes_run is subprocess.run or hermes_run_thread_safe))
        if parallel:
            from threading import Lock
            from types import SimpleNamespace

            # Keep the held-directory cache on one serialized I/O path while
            # independent scratch homes run their native checks concurrently.
            source = journal
            read_lock = Lock()

            def read(path):
                with read_lock:
                    return source.read(path)

            def mode(path):
                with read_lock:
                    return source.files.mode(path)

            journal = SimpleNamespace(read=read, files=SimpleNamespace(mode=mode),
                                      catalog_digest=source.catalog_digest)

        def reconcile(target):
            result = _sync_clients(
                base_url=base_url, clients=target.client,
                openclaw_config=target.openclaw_config or DEFAULT_OPENCLAW_CONFIG,
                pi_models=target.pi_models or DEFAULT_PI_MODELS,
                pi_settings=target.pi_settings or DEFAULT_PI_SETTINGS,
                state_path=target.state_path, backup_root=backup_root,
                expected_config_sha256=expected_config_sha256, environ=environ,
                pi_exclude_aliases=target.pi_exclude_aliases,
                openclaw_exclude_aliases=target.openclaw_exclude_aliases,
                openclaw_allow_aliases=target.openclaw_allow_aliases,
                align_compaction_reserve=target.align_compaction_reserve,
                hermes_home=target.hermes_home or DEFAULT_HERMES_HOME,
                hermes_bin=target.hermes_bin or DEFAULT_HERMES_BIN,
                hermes_profiles=target.hermes_profile,
                expected_hermes_configs=(
                    {target.hermes_profile: Path(target.hermes_config)}
                    if target.client == "hermes" else None),
                hermes_run=hermes_run,
                hermes_snapshot=hermes_snapshot,
                dry_run=dry_run, confirm=not dry_run, opener=opener,
                journal=_ScopedCatalogJournal(journal, target.target_id))
            return {"target_id": target.target_id, "result": result}

        if parallel:
            executor = ThreadPoolExecutor(max_workers=3)
            try:
                results = list(executor.map(reconcile, targets))
            finally:
                # Every running native command must finish cleanup before the
                # owner closes its held directories or releases the fence.
                executor.shutdown(wait=True, cancel_futures=True)
        else:
            results = [reconcile(target) for target in targets]
    return results


def sync_clients(
    *,
    base_url: str,
    api_key_env: str = "ANVIL_ROUTER_TOKEN",
    clients: str = "openclaw,pi",
    openclaw_config: str = DEFAULT_OPENCLAW_CONFIG,
    hermes_config: str = DEFAULT_HERMES_CONFIG,
    hermes_bin: str = DEFAULT_HERMES_BIN,
    hermes_home: str = DEFAULT_HERMES_HOME,
    hermes_profiles: str | None = None,
    pi_models: str = DEFAULT_PI_MODELS,
    pi_settings: str = DEFAULT_PI_SETTINGS,
    state_path: str = DEFAULT_STATE,
    backup_root: str = DEFAULT_BACKUP_ROOT,
    restart_openclaw_on_change: bool = False,
    restart_hermes_on_change: bool = False,
    dry_run: bool = True,
    confirm: bool = False,
    timeout_seconds: int = 15,
    expected_config_sha256: str | None = None,
    align_compaction_reserve: bool = False,
    pi_exclude_aliases: str = "",
    openclaw_exclude_aliases: str = "",
    openclaw_allow_aliases: str = "",
    environ: Mapping[str, str] | None = None,
    opener=None,
    restart: Callable[[], int] | None = None,
    refresh_openclaw_service: Callable[[], int] | None = None,
    restart_hermes: Callable[[], int] | None = None,
    hermes_run=subprocess.run,
    fence=None,
    grant=None,
    canonical_contract: bytes | None = None,
) -> dict:
    """Reconcile selected clients, using a native owner fence when enrolled."""
    if not dry_run and confirm and fence is None and (grant is not None or canonical_contract is not None):
        raise ClientCatalogError("owner apply requires a native fence")
    if fence is not None and (dry_run == confirm or grant is None or canonical_contract is None):
        raise ClientCatalogError("fenced preview or apply requires a grant and contract")
    if fence is None or dry_run or not confirm:
        from .propagation_fencing import NativeMutationFence
        selected = _normalize_clients(clients)
        paths = [Path(os.path.expanduser(state_path))]
        if "openclaw" in selected:
            paths.append(Path(os.path.expanduser(openclaw_config)))
        if "hermes" in selected:
            paths.append(Path(os.path.expanduser(hermes_config)))
        if "pi" in selected:
            paths.extend((Path(os.path.expanduser(pi_models)), Path(os.path.expanduser(pi_settings))))
        root = Path.home() if any(path.is_relative_to(Path.home()) for path in paths) else paths[0].parent
        if fence is not None:
            if "hermes" in selected:
                raise ClientCatalogError("fenced Hermes preview is not supported")
            targets = [Path(os.path.expanduser(state_path))]
            if "openclaw" in selected:
                openclaw_path = Path(os.path.expanduser(openclaw_config))
                targets.extend((openclaw_path, openclaw_path.parent / ".env"))
            if "pi" in selected:
                targets.extend((Path(os.path.expanduser(pi_models)), Path(os.path.expanduser(pi_settings))))
            guard = fence.preview(grant, canonical_contract=canonical_contract, target_paths=targets)
        else:
            guard = NativeMutationFence.legacy_catalog_write(root) if not dry_run and confirm else nullcontext()
        with guard as journal:
            return _sync_clients(
            base_url=base_url, api_key_env=api_key_env, clients=clients,
            openclaw_config=openclaw_config, hermes_config=hermes_config,
            hermes_bin=hermes_bin, hermes_home=hermes_home, hermes_profiles=hermes_profiles,
            pi_models=pi_models, pi_settings=pi_settings, state_path=state_path,
            backup_root=backup_root, restart_openclaw_on_change=restart_openclaw_on_change,
            restart_hermes_on_change=restart_hermes_on_change, dry_run=dry_run,
            confirm=confirm, timeout_seconds=timeout_seconds,
            expected_config_sha256=expected_config_sha256,
            align_compaction_reserve=align_compaction_reserve,
            pi_exclude_aliases=pi_exclude_aliases,
            openclaw_exclude_aliases=openclaw_exclude_aliases,
            openclaw_allow_aliases=openclaw_allow_aliases, environ=environ, opener=opener,
            restart=restart, refresh_openclaw_service=refresh_openclaw_service,
            restart_hermes=restart_hermes, hermes_run=hermes_run, journal=journal,
            )
    if (canonical_contract is None or restart_openclaw_on_change
            or restart_hermes_on_change):
        raise ClientCatalogError("fenced client sync requires a contract, direct files, and no blind session restart")
    selected = _normalize_clients(clients)
    fence.validate_backup_root(Path(os.path.expanduser(backup_root)))
    targets = [Path(os.path.expanduser(state_path))]
    if "openclaw" in selected:
        targets.extend((Path(os.path.expanduser(openclaw_config)), Path(os.path.expanduser(openclaw_config)).parent / ".env"))
    if "hermes" in selected:
        if hermes_profiles:
            hermes_targets = _discover_hermes_profile_configs(hermes_home, hermes_profiles)
            targets.extend(hermes_targets.values())
        else:
            targets.append(Path(os.path.expanduser(hermes_config)))
    if "pi" in selected:
        targets.extend((Path(os.path.expanduser(pi_models)), Path(os.path.expanduser(pi_settings))))
    with fence.transaction(grant, canonical_contract=canonical_contract, target_paths=targets) as journal:
        return _sync_clients(
            base_url=base_url, api_key_env=api_key_env, clients=clients,
            openclaw_config=openclaw_config, hermes_config=hermes_config,
            hermes_bin=hermes_bin, hermes_home=hermes_home, hermes_profiles=hermes_profiles,
            pi_models=pi_models, pi_settings=pi_settings, state_path=state_path,
            backup_root=backup_root, restart_openclaw_on_change=restart_openclaw_on_change,
            restart_hermes_on_change=restart_hermes_on_change, dry_run=dry_run,
            confirm=confirm, timeout_seconds=timeout_seconds,
            expected_config_sha256=expected_config_sha256,
            align_compaction_reserve=align_compaction_reserve,
            pi_exclude_aliases=pi_exclude_aliases,
            openclaw_exclude_aliases=openclaw_exclude_aliases,
            openclaw_allow_aliases=openclaw_allow_aliases, environ=environ, opener=opener,
            restart=restart, refresh_openclaw_service=refresh_openclaw_service,
            restart_hermes=restart_hermes, hermes_run=hermes_run, journal=journal,
            expected_hermes_configs=hermes_targets if "hermes" in selected and hermes_profiles else None,
        )


def _sync_clients(
    *,
    base_url: str,
    api_key_env: str = "ANVIL_ROUTER_TOKEN",
    clients: str = "openclaw,pi",
    openclaw_config: str = DEFAULT_OPENCLAW_CONFIG,
    hermes_config: str = DEFAULT_HERMES_CONFIG,
    hermes_bin: str = DEFAULT_HERMES_BIN,
    hermes_home: str = DEFAULT_HERMES_HOME,
    hermes_profiles: str | None = None,
    pi_models: str = DEFAULT_PI_MODELS,
    pi_settings: str = DEFAULT_PI_SETTINGS,
    state_path: str = DEFAULT_STATE,
    backup_root: str = DEFAULT_BACKUP_ROOT,
    restart_openclaw_on_change: bool = False,
    restart_hermes_on_change: bool = False,
    dry_run: bool = True,
    confirm: bool = False,
    timeout_seconds: int = 15,
    expected_config_sha256: str | None = None,
    align_compaction_reserve: bool = False,
    pi_exclude_aliases: str = "",
    openclaw_exclude_aliases: str = "",
    openclaw_allow_aliases: str = "",
    environ: Mapping[str, str] | None = None,
    opener=None,
    restart: Callable[[], int] | None = None,
    refresh_openclaw_service: Callable[[], int] | None = None,
    restart_hermes: Callable[[], int] | None = None,
    hermes_run=subprocess.run,
    hermes_snapshot: bool = False,
    journal=None,
    expected_hermes_configs=None,
) -> dict:
    """Reconcile selected Mini clients from one authenticated router snapshot."""
    selected_clients = _normalize_clients(clients)
    environ = os.environ if environ is None else environ
    if expected_config_sha256 is not None:
        if (not isinstance(expected_config_sha256, str)
                or len(expected_config_sha256) != 64
                or any(c not in "0123456789abcdef" for c in expected_config_sha256)):
            raise ClientCatalogError("expected_config_sha256 must be a lowercase SHA-256")
    catalog = fetch_client_catalog(
        base_url=base_url,
        api_key_env=api_key_env,
        timeout_seconds=timeout_seconds,
        environ=environ,
        opener=opener,
    )
    if journal is not None and catalog["config_sha256"] != journal.catalog_digest:
        raise ClientCatalogError("router catalog differs from the fenced contract")
    if expected_config_sha256 is not None:
        if catalog["config_sha256"] != expected_config_sha256:
            raise ClientCatalogError("router configuration differs from the approved promotion")
    exclusions = {
        "pi": sorted(_excluded_aliases(pi_exclude_aliases, catalog["models"])),
        "openclaw": sorted(_excluded_aliases(openclaw_exclude_aliases, catalog["models"])),
    }
    exclusions = {client: aliases for client, aliases in exclusions.items() if client in selected_clients}
    additions = _openclaw_allowed_aliases(
        openclaw_allow_aliases, catalog["models"],
        _excluded_aliases(openclaw_exclude_aliases, catalog["models"]),
    ) if "openclaw" in selected_clients else ()
    paths = {
        "openclaw": Path(os.path.expanduser(openclaw_config)),
        "hermes": Path(os.path.expanduser(hermes_config)),
        "pi_models": Path(os.path.expanduser(pi_models)),
        "pi_settings": Path(os.path.expanduser(pi_settings)),
        "state": Path(os.path.expanduser(state_path)),
    }
    # These are the controlled before-images used for both effect identity and
    # the immediate pre-write comparison.  Later rendering must not adopt a
    # concurrent edit as an approved original.
    before_images = {}

    def read_json(name, *, required=True):
        value, raw, _ = _read_json_document(paths[name], required=required, journal=journal)
        before_images[name] = raw
        return value

    def read_text(name, *, required=True):
        if journal is None:
            return _read_text_file(paths[name]) if required else _read_optional_text_file(paths[name])
        raw = journal.read(paths[name])
        if raw is None and required:
            raise ClientCatalogError("required client config is unavailable")
        before_images[name] = raw
        if raw is not None and len(raw) > DEFAULT_MAX_RESPONSE_BYTES:
            raise ClientCatalogError("client config exceeds the size limit")
        try:
            return "" if raw is None else raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ClientCatalogError("client config is not valid UTF-8 text") from None
    desired = {}
    hermes_rows: list[dict] = []
    hermes_configs: dict[str, Path] = {}
    openclaw_service_tracking = False
    openclaw_service_env_matches = True
    if "openclaw" in selected_clients:
        current_openclaw = read_json("openclaw")
        openclaw_secret_env_name = _openclaw_secret_env_name(current_openclaw)
        desired["openclaw"] = _json_bytes(
            _render_openclaw_document(catalog, current_openclaw, align_compaction_reserve=align_compaction_reserve, exclude_aliases=openclaw_exclude_aliases, allow_aliases=openclaw_allow_aliases)
        )
        if openclaw_secret_env_name is not None:
            paths["openclaw_env"] = paths["openclaw"].parent / ".env"
            desired["openclaw_env"] = _render_openclaw_state_env(
                read_text("openclaw_env", required=False),
                name=openclaw_secret_env_name,
                value=environ[api_key_env],
            )
            paths["openclaw_service_env"] = (
                paths["openclaw"].parent
                / "service-env"
                / "ai.openclaw.gateway.env"
            )
            openclaw_service_tracking = paths["openclaw_service_env"].exists()
            if openclaw_service_tracking:
                openclaw_service_env_matches = (
                    _dotenv_assignment_value(
                        read_text("openclaw_service_env", required=False),
                        name=openclaw_secret_env_name,
                        label="OpenClaw generated service env",
                    )
                    == environ[api_key_env]
                )
    if "hermes" in selected_clients:
        if hermes_profiles:
            if journal is not None:
                pinned_configs = _discover_hermes_profile_configs(hermes_home, hermes_profiles)
                if pinned_configs != expected_hermes_configs:
                    raise ClientCatalogError("Hermes profile set changed before apply")
                for profile, path in pinned_configs.items():
                    before_images["hermes:" + profile] = journal.read(path)
                originals = {profile: before_images["hermes:" + profile] for profile in pinned_configs}
                hermes_rows, rendered = _render_fenced_hermes_profiles(
                    pinned_configs, originals, catalog, hermes_bin=hermes_bin,
                    timeout_seconds=timeout_seconds, run=hermes_run, snapshot=hermes_snapshot)
                if any(journal.read(path) != originals[profile] for profile, path in pinned_configs.items()):
                    raise ClientCatalogError("Hermes profile changed during preview")
                if _discover_hermes_profile_configs(hermes_home, hermes_profiles) != pinned_configs:
                    raise ClientCatalogError("Hermes profile set changed during preview")
                hermes_configs = pinned_configs
                for profile, path in pinned_configs.items():
                    name = "hermes:" + profile
                    paths[name] = path
                    desired[name] = rendered[profile]
            else:
                hermes_rows, hermes_configs = plan_hermes_profiles(
                    catalog, hermes_bin=hermes_bin, hermes_home=hermes_home,
                    hermes_profiles=hermes_profiles, timeout_seconds=timeout_seconds,
                    run=hermes_run)
        else:
            desired["hermes"] = _render_hermes_document(
                catalog, read_text("hermes")
            )
    if "pi" in selected_clients:
        rendered_pi = _render_pi_documents(
            catalog,
            read_json("pi_models"),
            read_json("pi_settings"),
            align_compaction_reserve=align_compaction_reserve,
            exclude_aliases=pi_exclude_aliases,
            base_url=base_url,
            api_key_env=api_key_env,
        )
        desired["pi_models"] = _json_bytes(rendered_pi[0])
        desired["pi_settings"] = _json_bytes(rendered_pi[1])
    changed = [
        name
        for name in desired
        if (before_images[name] != desired[name] if journal is not None
            else _file_sha256(paths[name]) != _sha256_bytes(desired[name]))
        or (
            name == "openclaw_env"
            and os.name != "nt"
            and paths[name].exists()
            and (journal.files.mode(paths[name]) if journal is not None
                 else stat.S_IMODE(paths[name].stat().st_mode)) != 0o600
        )
    ]
    if journal is None:
        changed.extend("hermes:" + row["profile"] for row in hermes_rows if row.get("changed_keys"))
    prior_state = read_json("state", required=False)
    prior_state_exists = before_images["state"] is not None if journal is not None else paths["state"].exists()
    prior_exclusions = prior_state.get("client_excluded_aliases", {})
    if not isinstance(prior_exclusions, Mapping):
        raise ClientCatalogError("prior client alias policy state must be an object")
    openclaw_service_refresh_pending = (
        "openclaw" in selected_clients
        and openclaw_service_tracking
        and not openclaw_service_env_matches
    )
    openclaw_service_marker_pending = (
        "openclaw" in selected_clients
        and openclaw_service_tracking
        and _prior_catalog_fence(prior_state, "openclaw_service_route_fence", catalog["config_sha256"])
        != _catalog_fence(catalog)
    )
    openclaw_policy_changed = (
        "openclaw" in selected_clients
        and (
            prior_exclusions.get("openclaw", []) != exclusions["openclaw"]
            or prior_state.get("openclaw_allowed_aliases", []) != list(additions)
        )
    )
    openclaw_restart_pending = (
        "openclaw" in selected_clients
        and restart_openclaw_on_change
        and (
            _prior_catalog_fence(prior_state, "openclaw_route_fence", catalog["config_sha256"])
            != _catalog_fence(catalog)
            or "openclaw_env" in changed
            or "openclaw" in changed
            or openclaw_policy_changed
            or openclaw_service_refresh_pending
            or openclaw_service_marker_pending
        )
    )
    hermes_restart_pending = (
        restart_hermes_on_change
        and any(
            row.get("profile") == "default" and row.get("changed_keys")
            for row in hermes_rows
        )
    )
    if expected_config_sha256 is not None:
        current = _fetch_json(
            _safe_base_url(base_url), "/router/status", token=environ[api_key_env],
            timeout_seconds=timeout_seconds, max_bytes=DEFAULT_MAX_RESPONSE_BYTES,
            opener=opener,
        )
        if "route_revision" not in current and "effective_route_sha256" not in current:
            current["route_revision"] = 0
            current["effective_route_sha256"] = current.get("config_sha256")
        if (current.get("config_sha256") != expected_config_sha256
                or current.get("route_revision") != catalog.get("route_revision")
                or current.get("effective_route_sha256") != catalog.get("effective_route_sha256")):
            raise ClientCatalogError("router configuration changed during client reconciliation")
    if dry_run or not confirm:
        summary = _summary(
            catalog,
            clients=selected_clients,
            changed=changed,
            backup=None,
            restarted=False,
            hermes_rows=hermes_rows,
            hermes_restarted=False,
            dry_run=True,
            exclusions=exclusions,
            openclaw_allowed_aliases=additions,
        )
        if journal is not None:
            recorded = prior_state.get("file_sha256")
            summary["state_converged"] = (
                prior_state_exists
                and prior_state.get("config_sha256") == catalog["config_sha256"]
                and _prior_catalog_fence(prior_state, "route_fence", catalog["config_sha256"])
                == _catalog_fence(catalog)
                and prior_exclusions == {**prior_exclusions, **exclusions}
                and ("openclaw" not in selected_clients
                     or prior_state.get("openclaw_allowed_aliases") == list(additions))
                and isinstance(recorded, Mapping)
                and all(recorded.get(name) == _sha256_bytes(data)
                        for name, data in desired.items() if name != "openclaw_env")
            )
        return summary

    backup = None
    if changed:
        if journal is not None:
            for name in desired:
                if name in changed:
                    journal.begin_effect(
                        "catalog-" + name, paths[name],
                        before_images[name],
                        desired[name],
                    )
        backup_paths = [
            (
                hermes_configs[name.split(":", 1)[1]]
                if name.startswith("hermes:")
                else paths[name]
            )
            for name in changed
        ]
        backup = _backup(
            backup_paths,
            Path(os.path.expanduser(backup_root)),
            catalog["config_sha256"],
            **({"journal": journal} if journal is not None else {}),
        )
        if journal is not None:
            for effect in journal.started_effects:
                journal.bind_backup(effect, backup)
        try:
            for name in desired:
                if name not in changed:
                    continue
                mode = 0o600
                if name != "openclaw_env":
                    if journal is not None and before_images[name] is not None:
                        mode = journal.files.mode(paths[name])
                    elif journal is None and paths[name].exists():
                        mode = stat.S_IMODE(paths[name].stat().st_mode)
                if journal is not None:
                    journal.require_before_bytes(
                        "catalog-" + name,
                        journal.read(paths[name]),
                    )
                _atomic_write(paths[name], desired[name], mode=mode, **({"journal": journal, "effect_id": "catalog-" + name} if journal is not None else {}))
                if journal is not None:
                    journal.observe_bytes("catalog-" + name, journal.read(paths[name]))
            if hermes_rows and journal is None:
                _apply_hermes_profile_plans(
                    hermes_rows,
                    hermes_bin=hermes_bin,
                    timeout_seconds=timeout_seconds,
                    run=hermes_run,
                )
                verified_rows, _ = plan_hermes_profiles(
                    catalog,
                    hermes_bin=hermes_bin,
                    hermes_home=hermes_home,
                    hermes_profiles=hermes_profiles or "default",
                    timeout_seconds=timeout_seconds,
                    run=hermes_run,
                )
                if any(row.get("changed_keys") for row in verified_rows):
                    raise ClientCatalogError(
                        "Hermes profile verification still reports configuration drift"
                    )
        except Exception as exc:
            if journal is not None:
                from .propagation_fencing import PropagationFenceError
                if isinstance(exc, PropagationFenceError):
                    raise
                for effect in journal.started_effects:
                    if not journal.is_verified(effect):
                        journal.mark_uncertain(effect)
                raise ClientCatalogError("client catalog sync requires fenced recovery") from None
            _restore_backup(backup)
            raise

    hermes_restarted = False
    if hermes_restart_pending:
        restart_hermes = restart_hermes or (lambda: 1)
        if restart_hermes() != 0:
            if backup is not None:
                _restore_backup(backup)
                restart_hermes()
            raise ClientCatalogError(
                "Hermes profile reconciliation was restored after gateway restart failed"
            )
        hermes_restarted = True

    prior_hashes = prior_state.get("file_sha256")
    file_hashes = dict(prior_hashes) if isinstance(prior_hashes, Mapping) else {}
    file_hashes.update(
        {
            name: (_sha256_bytes(journal.read(paths[name])) if journal is not None
                   else _file_sha256(paths[name]))
            for name in desired
            if name != "openclaw_env"
        }
    )
    if journal is None:
        file_hashes.update({"hermes:" + profile: _file_sha256(path)
                            for profile, path in hermes_configs.items()})
    state = {
        "config_sha256": catalog["config_sha256"],
        "route_revision": catalog.get("route_revision"),
        "effective_route_sha256": catalog.get("effective_route_sha256"),
        "route_fence": list(_catalog_fence(catalog)),
        "client_excluded_aliases": {**prior_exclusions, **exclusions},
        "openclaw_allowed_aliases": (
            list(additions) if "openclaw" in selected_clients
            else prior_state.get("openclaw_allowed_aliases", [])
        ),
        "file_sha256": file_hashes,
        "openclaw_restarted_sha256": prior_state.get("openclaw_restarted_sha256"),
        "openclaw_service_restarted_sha256": prior_state.get(
            "openclaw_service_restarted_sha256"
        ),
        "openclaw_route_fence": prior_state.get("openclaw_route_fence"),
        "openclaw_service_route_fence": prior_state.get("openclaw_service_route_fence"),
    }

    if "openclaw" in changed or openclaw_policy_changed:
        # Writing a catalog does not prove that the running gateway loaded it.
        # Retain a pending restart across a later call that requests no writes.
        state["openclaw_restarted_sha256"] = None
        state["openclaw_service_restarted_sha256"] = None

    def restore_prior_state() -> None:
        if prior_state_exists:
            _atomic_write(paths["state"], _json_bytes(prior_state), mode=0o600)
        elif paths["state"].exists():
            paths["state"].unlink()

    if openclaw_restart_pending:
        pending_state = dict(state)
        pending_state["openclaw_restarted_sha256"] = None
        pending_state["openclaw_service_restarted_sha256"] = None
        _atomic_write(paths["state"], _json_bytes(pending_state), mode=0o600)

    restart = restart or (lambda: 1)
    refresh_openclaw_service = refresh_openclaw_service or (lambda: 1)
    openclaw_service_refreshed = False
    refresh_pending = (
        openclaw_restart_pending
        and ("openclaw_env" in changed or openclaw_service_refresh_pending)
    )
    if refresh_pending:
        refresh_ok = refresh_openclaw_service() == 0
        if refresh_ok and openclaw_service_tracking:
            refresh_ok = (
                _dotenv_assignment_value(
                    read_text("openclaw_service_env", required=False),
                    name=openclaw_secret_env_name,
                    label="OpenClaw generated service env",
                )
                == environ[api_key_env]
            )
        if not refresh_ok:
            if backup is None:
                raise ClientCatalogError(
                    "OpenClaw service refresh failed; the next run will retry"
                )
            _restore_backup(backup)
            rollback_ok = refresh_openclaw_service() == 0
            rollback_ok = restart() == 0 and rollback_ok
            if hermes_restarted:
                rollback_ok = restart_hermes() == 0 and rollback_ok
            if not rollback_ok:
                raise ClientCatalogError(
                    "OpenClaw service refresh failed and rollback did not restore the clients"
                )
            restore_prior_state()
            raise ClientCatalogError(
                "OpenClaw configuration was restored after service refresh failed"
            )
        openclaw_service_refreshed = True

    restarted = False
    if openclaw_restart_pending:
        if restart() != 0:
            rollback_ok = backup is not None
            if backup is not None:
                _restore_backup(backup)
                if openclaw_service_refreshed:
                    rollback_ok = refresh_openclaw_service() == 0
                rollback_ok = restart() == 0 and rollback_ok
                if hermes_restarted:
                    rollback_ok = restart_hermes() == 0 and rollback_ok
            if not rollback_ok and backup is not None:
                raise ClientCatalogError(
                    "OpenClaw gateway restart failed and rollback did not restore the clients"
                )
            if backup is not None:
                restore_prior_state()
                raise ClientCatalogError(
                    "OpenClaw configuration was restored after gateway restart failed"
                )
            raise ClientCatalogError(
                "OpenClaw config was reconciled but gateway restart failed; the next run will retry"
            )
        restarted = True
        state["openclaw_restarted_sha256"] = catalog["config_sha256"]
        state["openclaw_service_restarted_sha256"] = catalog["config_sha256"]
        state["openclaw_route_fence"] = list(_catalog_fence(catalog))
        state["openclaw_service_route_fence"] = list(_catalog_fence(catalog))
    if expected_config_sha256 is not None:
        try:
            # A base config hash remains stable across a hot alias/tier
            # publication.  Re-read the coupled status/capabilities snapshot
            # and compare its complete fence before claiming this write
            # converged.
            current = fetch_client_catalog(
                base_url=base_url, api_key_env=api_key_env,
                timeout_seconds=timeout_seconds,
                max_response_bytes=DEFAULT_MAX_RESPONSE_BYTES,
                environ=environ, opener=opener,
            )
            if (current.get("config_sha256") != expected_config_sha256
                    or _catalog_fence(current) != _catalog_fence(catalog)):
                raise ClientCatalogError("router configuration changed during client reconciliation")
        except Exception as exc:
            # A fenced run records uncertainty and never overwrites concurrent
            # state merely to make bookkeeping look rolled back.
            if journal is not None:
                for effect in journal.started_effects:
                    journal.mark_uncertain(effect)
                raise ClientCatalogError("client catalog sync requires fenced recovery") from None
            restore_prior_state()
            if isinstance(exc, ClientCatalogError) and str(exc) == "router configuration changed during client reconciliation":
                raise
            raise ClientCatalogError("router configuration changed during client reconciliation") from exc
    state_bytes = _json_bytes(state)
    if journal is not None:
        if hermes_profiles and "hermes" in selected_clients and _discover_hermes_profile_configs(hermes_home, hermes_profiles) != expected_hermes_configs:
            raise ClientCatalogError("Hermes profile set changed during apply")
        if before_images["state"] != state_bytes:
            journal.begin_effect("catalog-state", paths["state"], before_images["state"], state_bytes)
            state_backup = _backup([paths["state"]], Path(os.path.expanduser(backup_root)), catalog["config_sha256"], journal=journal)
            journal.bind_backup("catalog-state", state_backup)
            if backup is None:
                backup = state_backup
            _atomic_write(paths["state"], state_bytes, mode=0o600, journal=journal, effect_id="catalog-state")
            journal.observe_bytes("catalog-state", journal.read(paths["state"]))
        if journal.read(paths["state"]) != state_bytes:
            raise ClientCatalogError("client catalog state changed during fenced readback")
        for name in desired:
            observed = journal.read(paths[name])
            if observed != desired[name]:
                if "catalog-" + name in journal.started_effects:
                    journal.mark_uncertain("catalog-" + name)
                raise ClientCatalogError("client catalog changed during fenced readback")
    else:
        _atomic_write(paths["state"], state_bytes, mode=0o600)
    return _summary(
        catalog,
        clients=selected_clients,
        changed=changed,
        backup=backup,
        restarted=restarted,
        hermes_rows=hermes_rows,
        hermes_restarted=hermes_restarted,
        dry_run=False,
        exclusions=exclusions,
        openclaw_allowed_aliases=additions,
    )


__all__ = [
    "ClientCatalogError",
    "fetch_client_catalog",
    "render_client_documents",
    "render_hermes_profile_plan",
    "plan_hermes_profiles",
    "sync_hermes_media",
    "sync_pi_media",
    "sync_clients",
]
