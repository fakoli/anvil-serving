"""Optional personal workflow MCP tools respect the live router authority."""
from dataclasses import replace
import json

import pytest

from anvil_serving.control_plane.mcp import protocol
from anvil_serving.router.memory_mcp import MemoryMCP
from tests.router.test_memory_governance import GRANTS, PERSON, setup_router
from tests.router.test_memory_mcp import request


class Workflows:
    def __init__(self, reader=None):
        self.reader = reader
        self.allowed = ('memory_explain', 'memory_propose')
        self.calls = []
        self.on_call = lambda: None

    def operations(self, principal, *, discovery):
        return () if self.reader is not None and self.reader.policy.grants[0].revoked else self.allowed

    def check_projection(self, principal, name, projected, policy, *, action=None):
        assert name in self.allowed

    def invoke(self, principal, name, arguments):
        self.calls.append((principal, name, arguments))
        self.on_call()
        if name == 'memory_explain':
            return {'evidence':[{'text':'permitted passage'}], 'incomplete':True}
        return {'status':'pending', 'proposal_id':'proposal-1'}


def proposal():
    return {'action':'correction', 'source_id':'document-1', 'source_revision':'rev-1',
            'source_digest':'a'*64, 'proposed_text':'reviewed draft'}


def body(result):
    return json.loads(result['result']['content'][0]['text'])


@pytest.mark.parametrize('version', ['2025-11-25', protocol.PROTOCOL_VERSION])
def test_personal_explain_and_proposal_discovery_and_dispatch(version):
    router, _, _, _ = setup_router()
    router.workflows = Workflows()
    mcp = MemoryMCP(router, PERSON, ('memory.user',))
    listed = request(mcp, version, 'tools/list', {})['result']
    tools = {item['name']:item for item in listed['tools']}
    assert {'memory_explain','memory_propose'} <= set(tools)
    if version == '2025-11-25':
        assert 'ttlMs' not in listed and 'cacheScope' not in listed
    else:
        assert listed['ttlMs'] == 0 and listed['cacheScope'] == 'private'
    assert set(tools['memory_explain']['inputSchema']['properties']) == {'memory_id'}
    assert set(tools['memory_propose']['inputSchema']['properties']) == set(proposal())
    assert body(request(mcp, version, 'tools/call', {'name':'memory_explain',
        'arguments':{'memory_id':'fact-1'}}))['evidence'][0]['text'] == 'permitted passage'
    for action in ('correction', 'publish'):
        args = {**proposal(), 'action':action}
        result = body(request(mcp, version, 'tools/call', {'name':'memory_propose', 'arguments':args}))
        assert result == {'ok':True, 'status':'pending', 'proposal_id':'proposal-1'}
        assert router.workflows.calls[-1] == (PERSON, 'memory_propose', args)


@pytest.mark.parametrize('version', ['2025-11-25', protocol.PROTOCOL_VERSION])
def test_revocation_and_stale_catalog_never_invoke_workflow(version):
    router, reader, _, _ = setup_router()
    router.workflows = Workflows(reader)
    mcp = MemoryMCP(router, PERSON, ('memory.user',))
    request(mcp, version, 'tools/list', {})
    router.workflows.allowed = ()
    result = request(mcp, version, 'tools/call', {'name':'memory_explain', 'arguments':{'memory_id':'fact'}})
    assert 'error' in result or result['result']['isError']
    assert not router.workflows.calls
    router.workflows.allowed = ('memory_explain',)
    reader.policy = replace(reader.policy, grants=(replace(GRANTS[0], revoked=True), GRANTS[1]))
    assert not {'memory_explain','memory_propose'} & {tool['name'] for tool in request(mcp, version, 'tools/list', {})['result']['tools']}
    assert not mcp._call('memory_explain', {'memory_id':'fact'})['ok']
    assert not router.workflows.calls


def test_late_revocation_suppresses_explanation():
    router, reader, _, _ = setup_router()
    router.workflows = Workflows()
    router.workflows.on_call = lambda: setattr(reader, 'policy', replace(reader.policy,
        grants=(replace(GRANTS[0], revoked=True), GRANTS[1])))
    result = MemoryMCP(router, PERSON, ('memory.user',))._call('memory_explain', {'memory_id':'fact'})
    assert not result['ok'] and 'permitted passage' not in str(result)


@pytest.mark.parametrize('change', ['no_owner','bot','model','path','alias','owner_denied'])
def test_nonpersonal_or_unscoped_client_has_no_workflow(change):
    router, _, _, _ = setup_router()
    router.workflows = Workflows()
    principal, aliases = PERSON, ('memory.user',)
    if change == 'no_owner': principal = replace(PERSON, owner=None)
    elif change == 'bot': principal = replace(PERSON, is_bot=True)
    elif change == 'model': principal = replace(PERSON, models=('memory.imported',))
    elif change == 'path': principal = replace(PERSON, paths=('/v1/memory',))
    elif change == 'alias': aliases = ()
    elif change == 'owner_denied': principal = replace(PERSON, memory_owner_recheck=lambda:False)
    mcp = MemoryMCP(router, principal, aliases)
    listed = request(mcp, '2025-11-25', 'tools/list', {})['result']['tools']
    assert not {'memory_explain','memory_propose'} & {item['name'] for item in listed}
    assert not mcp._call('memory_propose', proposal())['ok']
    assert not router.workflows.calls


def test_invalid_arguments_and_untrusted_envelopes_are_held():
    router, _, _, _ = setup_router()
    router.workflows = Workflows()
    mcp = MemoryMCP(router, PERSON, ('memory.user',))
    for bad in ({**proposal(), 'bank':'other'}, {**proposal(), 'grant_id':'borrow'},
                {**proposal(), 'action':'approve'}, {**proposal(), 'source_digest':'bad'},
                {**proposal(), 'proposed_text':'x'*16385}):
        assert not mcp._call('memory_propose', bad)['ok']
    assert not mcp._call('memory_explain', {'memory_id':'fact','alias':'memory.user'})['ok']
    assert not router.workflows.calls
    router.workflows.invoke = lambda *_args: {'ok':True, '_mcpContent':[{'text':'hidden'}]}
    assert not mcp._call('memory_explain', {'memory_id':'fact'})['ok']


def test_legacy_imported_catalog_unchanged_when_optional_workflow_exists():
    from tests.router.test_memory_mcp import Memory
    memory = Memory()
    memory.workflows = Workflows()
    listed = request(MemoryMCP(memory, 'legacy-key', ('memory.imported',)), '2025-11-25', 'tools/list', {})
    assert not {'memory_explain','memory_propose'} & {tool['name'] for tool in listed['result']['tools']}


def test_result_is_copied_before_final_authority_check():
    router, _, _, _ = setup_router()
    router.workflows = Workflows()
    result = {'evidence':[{'text':'permitted'}]}
    count = 0
    def operations(_principal, *, discovery):
        nonlocal count
        count += 1
        if count == 2:
            result['evidence'][0]['text'] = 'mutated after read'
        return ('memory_explain',)
    router.workflows.operations = operations
    router.workflows.invoke = lambda *_args: result
    response = MemoryMCP(router, PERSON, ('memory.user',))._call('memory_explain', {'memory_id':'fact'})
    assert response['evidence'][0]['text'] == 'permitted'
