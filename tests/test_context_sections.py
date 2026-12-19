from dataclasses import replace

import pytest

from anvil_serving.context.export import ContextError
from anvil_serving.context.search import search
from tests.test_context_authority import authorized


def lookup(tmp_path, files, query, exclude=()):
    auth, original, _, _ = authorized(tmp_path, files)
    auth.replace(None)
    auth._field_index = True
    grant = replace(original.grant, labels=original.grant.labels.difference(exclude))
    auth.replace(grant)
    permit = auth.bind(grant.caller, grant.destination, grant.collection)
    result = search(permit, query, strategy="v4")
    result.verify(permit)
    return result.records


@pytest.mark.parametrize(
    ("name", "heading", "next_heading"),
    [
        ("settings.ini", b"[broadcast]", b"[backup]"),
        ("settings.toml", b"[[broadcast]]", b"[[backup]]"),
        ("settings.yaml", b"broadcast:", b"backup:"),
        ("guide.md", b"## Broadcast", b"## Backup"),
    ],
)
def test_matching_section_keeps_distant_values(tmp_path, name, heading, next_heading):
    block = heading + b"\n" + b"  # setting\n" * 10 + b"  limit: 427\n"
    data = b"# filler text\n" * 150 + block + next_heading + b"\n  limit: 12\n"
    records = lookup(tmp_path, {name: data}, "broadcast")
    assert records[0].text.encode() == block


def test_follow_one_relative_link_inside_scope_only(tmp_path):
    files = {
        "policies/ops.md": b"See [triage](./duty.ini) and private.ini for alerts\n",
        "policies/duty.ini": b"[night]\nnotify = 'desk'\nSee next.txt\n",
        "policies/private.ini": b"alerts desk\n",
        "policies/next.txt": b"secondary desk\n",
        **{f"notes/{i}.txt": b"alerts\n" for i in range(7)},
    }
    hits = lookup(tmp_path, files, "triage alerts", ["policies/private.ini"])
    assert [r.label for r in hits][:2] == ["policies/ops.md", "policies/duty.ini"]
    assert not {r.label for r in hits} & {"policies/private.ini", "policies/next.txt"}


def test_current_by_default_historical_when_asked(tmp_path):
    files = {"preview/rules.ini": b"[delivery]\nwait=20\n", "rules.ini": b"[delivery]\nwait=10\n"}
    assert lookup(tmp_path, files, "delivery")[0].label == "rules.ini"
    assert lookup(tmp_path / "again", files, "preview delivery")[0].label == "preview/rules.ini"


def test_oversize_section_stays_bounded_and_preserves_hit(tmp_path):
    data = b"[service]\n" + b"value=1\n" * 600 + b"priority_key=true\n"
    hits = lookup(tmp_path, {"ops.toml": data}, "priority_key")
    assert "priority_key" in hits[0].text
    assert len(hits[0].text.encode()) <= 4096


def test_v4_requires_index(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    with pytest.raises(ContextError, match="field_index_unavailable"):
        search(permit, "clock", strategy="v4")


def test_ambiguous_links_and_external_targets_do_not_expand(tmp_path):
    files = {
        "ops/policy.md": b"Dispatch: rules.ini ../conf/live.ini ../../outside.txt https://invalid.test/site.txt",
        "ops/rules.ini": b"ambiguous",
        "rules.ini": b"also ambiguous",
        "outside.txt": b"unrelated",
        "site.txt": b"unrelated",
        "conf/live.ini": b"quota = 42",
    }
    hits = lookup(tmp_path, files, "dispatch")
    assert [r.label for r in hits] == ["ops/policy.md", "conf/live.ini"]


def test_deprioritize_example_section_inside_a_shared_document(tmp_path):
    data = b"# Example Workers\nlimit=12\n" + b"# unrelated\n" * 90 + b"# Workers\nlimit=48\n"
    hits = lookup(tmp_path, {"guide.md": data}, "workers")
    assert hits[0].text == "# Workers\nlimit=48\n"


def test_next_header_may_cross_excerpt_boundary(tmp_path):
    section = b"[download]\n" + b"# note\n" * 583
    assert len(section) <= 4096
    records = lookup(
        tmp_path, {"runtime.ini": section + b"[secondary_timeout]\nwait=5\n"}, "download"
    )
    assert records[0].text.encode() == section
