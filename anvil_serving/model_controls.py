"""Shared reasoning-control validation for evaluation and relay requests."""

REASONING_EFFORT_CHOICES = (
    "none", "minimal", "low", "medium", "high", "max", "xhigh",
)


def validate_thinking_budget_tokens(value, *, max_output_tokens,
                                    reasoning_effort=None, thinking_enabled=None):
    """Require an explicit positive thinking ceiling below the whole-output cap."""
    if type(value) is not int or value <= 0:
        raise ValueError("thinking budget must be a positive integer token count")
    if type(max_output_tokens) is not int or max_output_tokens <= value:
        raise ValueError("thinking budget requires an explicit larger output-token cap")
    if reasoning_effort == "none" or thinking_enabled is False:
        raise ValueError("thinking budget requires enabled thinking")
    return value


def validate_reasoning_control(model, *, thinking_mode, no_thinking,
                               reasoning_effort):
    """Reject controls known to be ignored or unsupported by a model family.

    Unknown families remain operator-controlled. Only published, high-confidence
    incompatibilities fail closed here so a new model is not guessed into the
    wrong protocol.
    """
    normalized = (model or "").casefold()
    explicit_template_control = bool(
        no_thinking or thinking_mode in {"enabled", "disabled"}
    )
    qwen38 = "qwen3.8" in normalized or "qwen38" in normalized
    if "gpt-oss" in normalized:
        if explicit_template_control:
            raise ValueError(
                "GPT-OSS does not use Qwen chat_template_kwargs thinking control; "
                "use --reasoning-effort low|medium|high, or --thinking-mode "
                "unsupported when the endpoint cannot expose that control"
            )
        if reasoning_effort not in {None, "low", "medium", "high"}:
            raise ValueError(
                "GPT-OSS supports --reasoning-effort low, medium, or high"
            )
    if "deepseek-v4" in normalized or "deepseek_v4" in normalized:
        if reasoning_effort not in {None, "low", "high", "max"}:
            raise ValueError(
                "DeepSeek V4 supports --reasoning-effort low, high, or max"
            )
    if qwen38:
        if reasoning_effort not in {None, "low", "medium", "xhigh"}:
            raise ValueError(
                "Qwen3.8 supports --reasoning-effort low, medium, or xhigh"
            )
    elif "qwen" in normalized and reasoning_effort is not None:
        raise ValueError(
            "Qwen uses chat-template thinking control; use --thinking-mode "
            "enabled|disabled instead of --reasoning-effort"
        )


def validate_budget_control(observations, expected_identity, *, lower_boundary=None):
    """Check a private 256-token bracket and optional smaller bracket offline.

    Each bracket has three ordered rows: uncapped, capped, uncapped. A signal
    must name the capped request and its limit. Without one, require exact
    boundaries at both limits. The caller supplies independently pinned identity.
    """
    keys = {"route", "route_revision", "binding", "relay_build", "engine_build",
            "model", "effort", "prompt_digest", "override_digest"}
    if (type(expected_identity) is not dict or set(expected_identity) != keys
            or any(type(v) is not str or not v.strip() for v in expected_identity.values())):
        raise ValueError("incomplete control identity")
    seen = set()

    def check_bracket(rows, *, lower):
        if type(rows) is not list or len(rows) != 3:
            raise ValueError("expected before, capped, and after records")
        required = {"request_id", "identity", "total_output_tokens", "requested_limit",
                    "forwarded_limit", "forwarded_field", "reasoning_tokens", "visible_tokens",
                    "finish_reason", "answer_correct", "retries", "fallback", "cutoff"}
        for index, row in enumerate(rows):
            if type(row) is not dict or set(row) != required:
                raise ValueError("missing or unexpected control fields")
            request_id = row["request_id"]
            if type(request_id) is not str or not request_id.strip() or request_id in seen:
                raise ValueError("invalid or duplicate request ID")
            seen.add(request_id)
            if row["identity"] != expected_identity:
                raise ValueError("stale control identity")
            total = row["total_output_tokens"]
            reasoning, visible = row["reasoning_tokens"], row["visible_tokens"]
            if (type(total) is not int or total != 65536
                    or any(type(n) is not int or n <= 0 for n in (reasoning, visible))
                    or reasoning + visible > total):
                raise ValueError("invalid control usage or output allowance")
            if (row["finish_reason"] != "stop" or row["answer_correct"] is not True
                    or type(row["retries"]) is not int or row["retries"] != 0 or row["fallback"] is not False):
                raise ValueError("control did not return one correct answer")

            limit, forwarded, field = row["requested_limit"], row["forwarded_limit"], row["forwarded_field"]
            signal = row["cutoff"]
            if index != 1:
                if any(value is not None for value in (limit, forwarded, field, signal)) or reasoning <= 256:
                    raise ValueError("uncapped controls must exceed 256 without a limit or cutoff")
                continue
            if type(limit) is not int or not (0 < limit < 256 if lower else limit == 256):
                raise ValueError("expected a positive lower-cap sequence" if lower else "expected a 256-token limit")
            if type(forwarded) is not int or forwarded != limit or field != "thinking_token_budget":
                raise ValueError("requested and forwarded controls disagree")
            if reasoning > limit:
                raise ValueError("capped reasoning exceeded the limit")
            if signal is not None and (type(signal) is not dict or type(signal.get("limit")) is not int
                                       or signal != {"request_id": request_id, "limit": limit}):
                raise ValueError("cutoff does not match this request and limit")
        return rows[1]

    primary = check_bracket(observations, lower=False)
    secondary = check_bracket(lower_boundary, lower=True) if lower_boundary is not None else None
    if primary["cutoff"] is None:
        if secondary is None:
            raise ValueError("a single exact boundary cannot establish enforcement")
        if any(row["reasoning_tokens"] != row["requested_limit"] for row in (primary, secondary)):
            raise ValueError("lower-cap sequence requires two exact boundaries")
    elif (secondary is not None and secondary["cutoff"] is None
          and secondary["reasoning_tokens"] != secondary["requested_limit"]):
        raise ValueError("lower-cap sequence has an ambiguous early stop")
