"""Real locks/SQLite/owned child exit, with a controlled comparable-procfs view.

This host cannot read PID1 namespace metadata. The fixture supplies that view,
not a production override or a claim of live/native ownership qualification.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from anvil_serving import router_manage
from anvil_serving.router.config import load_server_config
from anvil_serving.router.keys import KeyStore
from anvil_serving.router.serve import build_server
from anvil_serving.router import usage_store as ledger
from tests.router.helpers import StaticBackend
from tests.router.key_fixtures import tmp_path as tmp_path

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='native owner requires comparable Linux procfs')


def visible_fixture_owner(host_domain_id, target_pid=None):
    pid = os.getpid()
    ns = os.stat('/proc/self/ns/pid')
    user = os.stat('/proc/self/ns/user')
    owner = ledger.RunOwner(host_domain_id, Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
        ns.st_dev, ns.st_ino, ns.st_dev, ns.st_ino, os.geteuid(), user.st_dev, user.st_ino,
        pid, ledger._stat_ticks(Path('/proc/self/stat').read_text(), pid))
    return owner, ()


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv('ANVIL_SERVING_HOME', str(tmp_path / 'operator-home'))
    monkeypatch.setattr(ledger, '_linux_owner', visible_fixture_owner)
    keys = KeyStore.initialize(tmp_path / 'owned' / 'keys.sqlite3')
    ledger.UsageStore(keys).migrate()
    path = tmp_path / 'router.toml'
    path.write_text(Path('configs/example.toml').read_text().replace('[server]\nauth_env = "ANVIL_ROUTER_TOKEN"\n', '') + '\n[server]\nauth_env="SYNTHETIC_AUTH"\n' +
                    'api_keys_path=' + json.dumps(str(keys.path)) + '\nadmission_state_path=' +
                    json.dumps(str(keys.path.parent / 'intent.json')) + '\nrouter_owner_id="fixture"\n' +
                    'router_owner_roster=["fixture"]\nusage_domain_id="fixture"\nusage_enabled=true\n')
    return path


CHILD = '''
import json, os, sys, uuid
from anvil_serving.router.serve import build_server
from anvil_serving.router.config import load_server_config
from anvil_serving.router.keys import KeyStore
from anvil_serving.router import usage_store as ledger
from anvil_serving.router.identity import legacy_caller
from anvil_serving.router.decision_log import TokenUsage, TokenDirection
from tests.router.helpers import StaticBackend
from tests.router.test_owner_recovery import visible_fixture_owner
ledger._linux_owner = visible_fixture_owner
server = build_server(sys.argv[1], host='127.0.0.1', port=0,
    backends={'primary-local':StaticBackend([]),'omni-local':StaticBackend([])},env={'SYNTHETIC_AUTH':'synthetic'})
owner = server.anvil_router_admission
usage = ledger.UsageStore(KeyStore(load_server_config(sys.argv[1]).api_keys_path))
run = owner.usage_run_id
committed = ledger.RequestStart(str(uuid.uuid4()),run,ledger._now(),legacy_caller(),'chat','llm.primary')
usage.start(committed,authority_scope=owner.usage_scope())
usage.finalize(ledger.Terminal(committed.request_id,ledger._now(),True,'success','success','success',
    ledger.RouteAssociation(),TokenUsage(TokenDirection(7,'measured'),TokenDirection(5,'measured'))))
if sys.argv[2]=='crash':
    incomplete=ledger.RequestStart(str(uuid.uuid4()),run,ledger._now(),legacy_caller(),'chat','llm.primary')
    usage.start(incomplete,authority_scope=owner.usage_scope())
    usage.note_dispatch(incomplete.request_id,ledger.RouteAssociation())
else:
    token=owner.quiesce_router(confirm=True,dry_run=False)['barrier_token']
    owner.consume(token)
    server.server_close()
print(json.dumps({'run':run,'committed':committed.request_id}),flush=True)
if sys.argv[2]=='crash':os._exit(0)
'''


def prior(config, mode):
    result = subprocess.run([sys.executable, '-c', CHILD, str(config), mode],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize('mode,renumbered', [('clean', False), ('crash', False), ('crash', True)])
def test_supported_native_restart_recovers_and_readmits_new_generation(config, monkeypatch, mode, renumbered):
    original = prior(config, mode)
    config.write_text(config.read_text() + '\n# reviewed successor configuration revision\n')
    settings = load_server_config(str(config))
    store = KeyStore(settings.api_keys_path)
    if renumbered:
        # A boot between the crash and this start gave the store's device another number.
        from tests.router.test_store_binding import earlier_boot
        earlier_boot(store)
    state = Path(settings.admission_state_path + '.router')
    previous = json.loads(state.read_text())['closure']
    with store._connect() as db:
        committed = db.execute('SELECT * FROM usage_details WHERE request_id=?', (original['committed'],)).fetchone()
    monkeypatch.setattr(router_manage, 'DEFAULT_INSTALLED_CONFIG', str(config))
    assert router_manage._offline_router_start()['offline'] is True
    # Read-only probe must not fabricate a new run or recovery event.
    with store._connect() as db:
        assert db.execute('SELECT state FROM usage_runs').fetchall() == [('live',)]

    server = build_server(str(config), host='127.0.0.1', port=0,
                         backends={'primary-local':StaticBackend([]),'omni-local':StaticBackend([])},
                         env={'SYNTHETIC_AUTH':'synthetic'})
    owner = server.anvil_router_admission
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        assert owner.status()['state'] == 'quiesced' and not owner.status()['cutover_pending']
        assert owner.status()['generation'] == (previous['generation'] if previous else 0) + 1
        assert owner.usage_run_id != original['run']
        with store._connect() as db:
            assert db.execute('SELECT state FROM usage_runs WHERE run_id=?', (original['run'],)).fetchone() == ('dead',)
            assert db.execute('SELECT * FROM usage_details WHERE request_id=?', (original['committed'],)).fetchone() == committed
            if mode == 'crash':
                payloads = [json.loads(row[0]) for row in db.execute('SELECT terminal_payload FROM usage_details WHERE request_id!=?', (original['committed'],))]
                assert len(payloads) == 1 and payloads[0]['outcome'] == 'interrupted'
                assert 'recovered_partial' in payloads[0]['coverage']
        def transition(action, **options):
            return router_manage.transition_request(action, scope='router',
                router_url='http://127.0.0.1:' + str(server.server_port),
                env={'ANVIL_ROUTER_TOKEN':'synthetic'}, confirm=True, dry_run=False, **options)['result']
        token = transition('quiesce')['barrier_token']
        assert transition('readmit', barrier_token=token)['applied']
        permit = owner.acquire('chat'); permit.release()
        token = owner.quiesce_router(confirm=True, dry_run=False)['barrier_token']
        assert owner.drain_router(token, 3)['drained']
        owner.consume(token)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        assert not thread.is_alive()


def test_managed_owner_queues_http_retain_without_dispatch(config, monkeypatch):
    from http.client import HTTPConnection
    from anvil_serving.router.memory import MemoryRouter

    keys = KeyStore(load_server_config(config).api_keys_path)
    from anvil_serving.router.availability import AvailabilityResult

    class Healthy:
        def probe_now(self, tier):
            return AvailabilityResult(True, "ready", "identity_passed", tier.model, tier.model)

        check = probe_now

    metadata, secret = keys.create("device", ["memory.fixture"], ["/v1/memory", "/v1/memory/mcp"])
    config.write_text(config.read_text().replace('id = "primary-local"', 'id = "primary-local"\nmodel_identity = true', 1))
    with config.open("a") as stream:
        stream.write(f'''
[[router.memory_routes]]
alias = "memory.fixture"
principal = "{metadata['key_id']}"
backend = "hindsight"
bank = "fixture-bank"
base_url = "http://127.0.0.1:4318"
auth_env = "TEST_HINDSIGHT"
''')
    dispatched = []
    server = build_server(str(config), host="127.0.0.1", port=0,
                          backends={"primary-local": StaticBackend([]), "omni-local": StaticBackend([])},
                          availability=Healthy(),
                          env={"SYNTHETIC_AUTH": "synthetic", "TEST_HINDSIGHT": "fixture"})
    owner = server.anvil_router_admission
    assert isinstance(server.anvil_memory, MemoryRouter)
    def send(*_args, **_kwargs):
        dispatched.append(json.loads(_kwargs["data"])["items"][0]["content"])
        return b'{"success":true,"bank_id":"fixture-bank","items_count":1,"async":false}'

    server.anvil_memory._transport = send
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    try:
        server.anvil_routing.quiesce_tier("primary-local")
        conn.request("POST", "/v1/memory", json.dumps({"alias": "memory.fixture", "operation": "retain",
                     "arguments": {"content": "private note"}}),
                     {"Authorization": "Bearer " + secret, "Content-Type": "application/json"})
        response = conn.getresponse()
        receipt = json.loads(response.read())
        assert response.status == 200, receipt
        assert receipt["queued"] and not receipt["ok"] and receipt["receipt_id"]
        conn.request("POST", "/v1/memory/mcp", json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "memory_retain", "arguments": {"alias": "memory.fixture", "content": "second"}},
        }), {"Authorization": "Bearer " + secret, "Content-Type": "application/json",
             "MCP-Protocol-Version": "2025-11-25"})
        response = conn.getresponse()
        envelope = json.loads(response.read())
        assert response.status == 200 and "result" in envelope, envelope
        queued = json.loads(envelope["result"]["content"][0]["text"])
        assert queued["queued"] and not queued["ok"] and queued["receipt_id"] != receipt["receipt_id"]
        assert not dispatched and owner.memory_maintenance.status()["pending"] == 2
        assert server.anvil_routing.readmit_tier("primary-local")["readmitted"]
        owner.memory_maintenance._wake.set()
        for _ in range(200):
            if owner.memory_maintenance.status()["total"] == 0:
                break
            threading.Event().wait(0.01)
        assert owner.memory_maintenance.status()["total"] == 0
        assert dispatched == ["private note", "second"]
    finally:
        conn.close()
        server.shutdown()
        thread.join(3)
        # This in-process fake has no remote terminal gap.
        monkeypatch.setitem(owner._observers, "memory", lambda: (0, False))
        token = owner.quiesce_router(confirm=True, dry_run=False)["barrier_token"]
        # The socket can close before the handler records terminal usage.
        drained = owner.drain_router(token, 5)
        assert drained["drained"], (drained["counts"], drained["unknown"])
        owner.consume(token)
        server.server_close()
    with keys._connect() as db:
        rows = db.execute("SELECT outcome,terminal_payload FROM usage_details").fetchall()
    assert [outcome for outcome, _ in rows] == ["rejected", "rejected"]
    for _, raw in rows:
        terminal = json.loads(raw)
        assert terminal["dispatched"] is False and terminal["generation_outcome"] == "rejected"


def test_preserved_outbox_requires_primary_before_taking_ownership(config):
    from anvil_serving.router.config import ConfigError

    state = load_server_config(config).admission_state_path
    Path(state + ".retains").mkdir(mode=0o700)
    config.write_text(config.read_text().replace("llm.primary =", "llm.other =") + '''
[[router.memory_routes]]
alias = "memory.fixture"
principal = "phone_1"
backend = "hindsight"
bank = "fixture-bank"
base_url = "http://127.0.0.1:4318"
auth_env = "TEST_HINDSIGHT"
''')
    with pytest.raises(ConfigError, match="preserved memory outbox"):
        build_server(str(config), host="127.0.0.1", port=0, env={"SYNTHETIC_AUTH": "synthetic"})


def test_removing_final_memory_route_cannot_orphan_receipts(config):
    from anvil_serving.router.config import ConfigError
    from anvil_serving.router.memory_outbox import MemoryOutbox

    state = load_server_config(config).admission_state_path
    path = Path(state + ".retains") / "outbox.sqlite3"
    with MemoryOutbox(path) as outbox:
        outbox.enqueue("fixture", {"n": 1})
        with pytest.raises(ConfigError, match="preserved memory outbox"):
            build_server(str(config), host="127.0.0.1", port=0, env={"SYNTHETIC_AUTH": "synthetic"})
        assert outbox.counts()["pending"] == 1
