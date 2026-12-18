"""POST /v1/audit/events: a producer's batch, idempotent per event key, workspace and actor from the token."""
import json
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from platform_backend_core import MigrationRunner
from psycopg import sql
from test_http import setup  # noqa: F401  (pytest fixture)

from platform_security.app import create_app
from platform_security.migrations import MIGRATIONS
from platform_security.store import MAX_AUDIT_BATCH


def ev(i, action='thai-business-api.admin.key.create', target=None):
    return {'idempotency_key': f'{i:032x}', 'action': action, 'target': target or f'k_{i}'}


@pytest.fixture
def ready(setup):  # noqa: F811
    temp, db, verifier, headers = setup
    MigrationRunner(temp.admin_dsn, namespace='security').apply(MIGRATIONS)
    temp.grant_schema('public')
    with psycopg.connect(temp.admin_dsn) as admin:
        # psycopg sql.Identifier composition, not SQLAlchemy and not string building.
        admin.execute(sql.SQL('REVOKE UPDATE,DELETE,TRUNCATE ON security_audit FROM {}').format(  # nosemgrep
            sql.Identifier(temp.runtime_role)))
    with TestClient(create_app(db, verifier)) as c:
        assert c.get('/readyz').status_code == 200
        yield c, headers


def test_batch_is_recorded_once_and_a_resend_is_a_no_op(ready):
    c, headers = ready
    w, service = uuid4(), uuid4()
    h = headers('audit:write audit:read', w, service)
    batch = [ev(i) for i in range(5)]
    first = c.post('/v1/audit/events', headers=h, json={'events': batch})
    assert first.status_code == 200
    assert first.json()['counts'] == {'created': 5, 'duplicate': 0, 'conflict': 0, 'rejected': 0}
    again = c.post('/v1/audit/events', headers=h, json={'events': batch[2:] + [ev(5)]})
    assert again.json()['counts'] == {'created': 1, 'duplicate': 3, 'conflict': 0, 'rejected': 0}
    rows = c.get('/v1/audit', headers=h).json()
    assert len(rows) == 6 and {r['actor'] for r in rows} == {str(service)}  # the service, from its token
    # The single-event route sees the same keys: one idempotency space.
    single = c.post('/v1/audit', headers=h | {'Idempotency-Key': f'{0:032x}'},
                    json={'action': 'thai-business-api.admin.key.create', 'target': 'k_0'})
    assert single.status_code == 200


def test_conflicts_and_bad_events_never_refuse_the_batch(ready):
    c, headers = ready
    h = headers('audit:write audit:read', uuid4(), uuid4())
    c.post('/v1/audit/events', headers=h, json={'events': [ev(1)]})
    events = [ev(1, target='other'), ev(2, action='Bad Action'), ev(3, target='/v1/raw/path'),
              {'idempotency_key': 'k 4', 'action': 'a', 'target': 'b'}, ev(5) | {'actor': str(uuid4())},
              'not an object', ev(6)]
    out = c.post('/v1/audit/events', headers=h, json={'events': events}).json()
    assert [r['status'] for r in out['results']] == ['conflict'] + ['rejected'] * 5 + ['created']
    assert [r['target'] for r in c.get('/v1/audit', headers=h).json() if r['action'].endswith('create')] \
        .count('k_1') == 1  # the first record stays


def test_workspaces_are_isolated_and_auth_is_required(ready):
    c, headers = ready
    w1, w2 = uuid4(), uuid4()
    assert c.post('/v1/audit/events', headers=headers('audit:write', w1), json={'events': [ev(1)]}).status_code == 200
    out = c.post('/v1/audit/events', headers=headers('audit:write', w2), json={'events': [ev(1)]}).json()
    assert out['counts']['created'] == 1  # the same key in another tenant is that tenant's own event
    assert len(c.get('/v1/audit', headers=headers('audit:read', w2)).json()) == 1
    assert c.post('/v1/audit/events', json={'events': [ev(1)]}).status_code == 401
    assert c.post('/v1/audit/events', headers=headers('audit:read', w1), json={'events': [ev(1)]}).status_code == 403


def test_batch_bounds(ready):
    c, headers = ready
    h = headers('audit:write', uuid4())
    assert c.post('/v1/audit/events', headers=h, json={'events': []}).status_code == 422
    assert c.post('/v1/audit/events', headers=h, json={'events': [ev(1)], 'x': 1}).status_code == 422
    too_many = [{'idempotency_key': str(i), 'action': 'a', 'target': 'b'} for i in range(MAX_AUDIT_BATCH + 1)]
    assert c.post('/v1/audit/events', headers=h, json={'events': too_many}).status_code == 422
    # The forwarder's largest batch (30 events of maximum size) fits the 8 KiB body limit.
    biggest = [ev(i, action='a' * 64, target='b' * 64) for i in range(30)]
    assert len(json.dumps({'events': biggest}, separators=(',', ':'))) < 8192
    assert c.post('/v1/audit/events', headers=h, json={'events': biggest}).json()['counts']['created'] == 30


def test_overlapping_batches_in_opposite_order_do_not_deadlock(setup):  # noqa: F811
    import threading

    from platform_security.store import SecurityStore
    temp, db, _verifier, _headers = setup
    MigrationRunner(temp.admin_dsn, namespace='security').apply(MIGRATIONS)
    temp.grant_schema('public')
    store, actor = SecurityStore(db), uuid4()
    for round_ in range(5):  # several rounds, each started together, so the transactions overlap
        workspace = uuid4()
        batch = [ev(i) for i in range(40)]
        errors: list[Exception] = []
        results: list[dict] = []
        start = threading.Barrier(4)

        def send(events, workspace=workspace, start=start, errors=errors, results=results):
            start.wait()
            try:
                results.append(store.append_batch(workspace, actor, events)['counts'])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=send, args=(b,)) for b in (batch, batch[::-1]) * 2]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors and sum(r['created'] for r in results) == 40, round_
    # Mixed outcomes in reverse order: each answer belongs to its own request item.
    mixed = [ev(100), ev(0, target='changed'), {'bad': 1}, ev(1), ev(101)][::-1]
    out = store.append_batch(workspace, actor, mixed)['results']
    assert [(r['index'], r['status']) for r in out] == [(0, 'created'), (1, 'duplicate'), (2, 'rejected'),
                                                       (3, 'conflict'), (4, 'created')]


def test_store_rejects_a_non_uuid_actor_and_bad_batches(setup):  # noqa: F811
    from platform_security.store import InvalidInput, SecurityStore
    _temp, db, _verifier, _headers = setup
    store = SecurityStore(db)
    with pytest.raises(TypeError):
        store.append_batch(uuid4(), 'not-a-uuid', [ev(1)])
    with pytest.raises(InvalidInput):
        store.append_batch(uuid4(), uuid4(), [])
