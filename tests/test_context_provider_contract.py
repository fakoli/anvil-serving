from dataclasses import replace

import pytest

from anvil_serving.context import providers
from anvil_serving.context.export import ContextError
from tests.test_context_authority import authorized


def test_hydration_binds_source_and_limits_untrusted_iteration(tmp_path):
    _, permit, _, _ = authorized(tmp_path)

    def valid(catalog, revision, generation, check):
        source = catalog[0]
        yield providers.Candidate(
            source.file_id, revision, generation, source.blob, 0, 1, "n", "test/v1"
        )

    # Read the actual first byte from the authorized owner view.
    first = permit.evaluate(lambda files: next(iter(sorted(files.items())))[1][:1].decode())

    def candidate(catalog, revision, generation, check):
        source = catalog[0]
        return providers.Candidate(
            source.file_id, revision, generation, source.blob, 0, 1, first, "test/v1"
        )

    result = providers.hydrate(permit, lambda *args: [candidate(*args)])
    assert len(result) == 1 and result[0].text == first
    for mutation in (
        {"file_id": "foreign"},
        {"revision": "wrong"},
        {"text": "wrong"},
        {"blob": "wrong"},
    ):
        with pytest.raises(ContextError, match="invalid_candidate"):
            providers.hydrate(permit, lambda *args: [replace(candidate(*args), **mutation)])

    seen = []

    def unbounded(*args):
        while True:
            seen.append(1)
            yield candidate(*args)

    with pytest.raises(ContextError, match="candidate_overflow"):
        providers.hydrate(permit, unbounded, limit=2)
    assert len(seen) == 3
