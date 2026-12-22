"""Optional per-request reminder for a bounded SWE trial. Never submits a patch."""


def finalization_notice(remaining_output: int, remaining_calls: int) -> str:
    """Both counts include the pending request. Discard the notice after this turn."""
    if remaining_output <= 0 or remaining_calls <= 0:
        raise ValueError("trial budget exhausted")
    if remaining_output > 4096 and remaining_calls > 3:
        return ""
    return (
        f"\n\nBudget reminder: {remaining_output} output tokens (including reasoning) "
        f"and {remaining_calls} model calls remain, including this call. "
        "Reserve enough to submit explicitly using the required submission command. "
        "If you have edits, review the diff and run at most one focused test if it fits. "
        "Avoid broad exploration or retries of unavailable test runners. "
        "If this is your last opportunity, submit your best available patch now."
    )
