"""Inbound integrations with local fakes; no Slack, K8s, or model calls."""
from datetime import datetime, timedelta, timezone
import hmac
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from integrations.alerts import investigation_prompt
from integrations.webhooks import build_webhook_router


class Notifier:
    enabled = True

    def __init__(self):
        self.posts = []

    def send_alert_thread(self, text, thread_ts=None):
        self.posts.append((text, thread_ts))
        return '111.222'


@pytest.fixture
def handler(monkeypatch):
    for env in ('ALERTMANAGER_WEBHOOK_SECRET', 'DATADOG_WEBHOOK_SECRET', 'PAGERDUTY_WEBHOOK_SECRET', 'ALLOW_UNSIGNED_ALERT_WEBHOOKS'):
        monkeypatch.delenv(env, raising=False)
    app = FastAPI()
    calls = []
    notifier = Notifier()

    def investigate(alert):
        calls.append(alert)
        return 'Test investigation result'

    app.include_router(build_webhook_router(investigate, lambda: notifier))
    return TestClient(app, client=('127.0.0.1', 55000)), calls, notifier


def am(status='firing', namespace='shop', stamp='2026-05-03T01:05:00Z'):
    return {'version': '4', 'status': status, 'groupLabels': {'alertname': 'ServiceDown'},
            'externalURL': 'https://alerts.example.org', 'alerts': [{
                'fingerprint': 'd04fef7c3267a00a', 'status': status,
                'labels': {'alertname': 'ServiceDown', 'namespace': namespace, 'deployment': 'storefront', 'severity': 'critical'},
                'startsAt': stamp, 'generatorURL': 'https://prom.example.org/graph',
                'annotations': {'description': 'Untrusted alert annotation that never reaches the model.'},
            }]}


def test_alertmanager_deny_off_and_validate(handler, monkeypatch):
    client, calls, _ = handler
    route = '/webhooks/alertmanager'
    assert client.post(route, json=am()).status_code == 401
    monkeypatch.setenv('ALERTMANAGER_WEBHOOK_SECRET', 'am-token')
    assert client.post(route, json=am(), headers={'Authorization': 'Bearer wrong'}).status_code == 401
    assert client.post(route, json={}, headers={'Authorization': 'Bearer am-token'}).status_code == 400
    assert client.post(route, content=b'z' * (129 * 1024)).status_code == 413
    assert not calls


def test_alertmanager_renotify_resolve_and_reopen(handler, monkeypatch):
    monkeypatch.setenv('ALERTMANAGER_WEBHOOK_SECRET', 'am-token')
    client, calls, notifier = handler
    send = lambda data: client.post('/webhooks/alertmanager', json=data, headers={'Authorization': 'Bearer am-token'})
    assert send(am()).json() == {'accepted': 1}
    assert send(am(stamp='2026-05-03T01:05:01Z')).json() == {'accepted': 0}
    assert send(am('resolved')).json() == {'accepted': 0}
    assert send(am('resolved')).json() == {'accepted': 0}
    assert send(am()).json() == {'accepted': 0}
    assert send(am(stamp='2026-05-04T01:05:00Z')).json() == {'accepted': 1}
    assert len(calls) == 2
    assert notifier.posts[1:3] == [('Test investigation result', '111.222'), ('Alert resolved by source.', '111.222')]
    alert = calls[0]
    assert (alert.namespace, alert.workload, alert.severity) == ('shop', 'storefront', 'critical')
    now = datetime(2026, 5, 3, 1, 20, tzinfo=timezone.utc)
    prompt = investigation_prompt(alert, now)
    data = json.loads(prompt.split('\n\n', 1)[1])
    for baseline, delta in [('baseline_1h', timedelta(hours=1)), ('baseline_1d', timedelta(days=1))]:
        assert datetime.fromisoformat(data['current'][0]) - datetime.fromisoformat(data[baseline][0]) == delta
        assert datetime.fromisoformat(data['current'][1]) - datetime.fromisoformat(data[baseline][1]) == delta
    assert data['signal'] == 'ServiceDown'
    assert 'Untrusted alert annotation' not in prompt


def test_alertmanager_refuses_missing_scope_even_in_local_unsigned_mode(handler, monkeypatch):
    monkeypatch.setenv('ALLOW_UNSIGNED_ALERT_WEBHOOKS', 'true')
    client, calls, notifier = handler
    assert client.post('/webhooks/alertmanager', json=am(namespace='--invalid')).status_code == 202
    assert not calls
    assert 'no Kubernetes namespace' in notifier.posts[-1][0]
    monkeypatch.setenv('ALERTMANAGER_WEBHOOK_SECRET', 'am-token')
    assert client.post('/webhooks/alertmanager', json=am()).status_code == 401


def test_datadog_cycle_payload(handler, monkeypatch):
    client, calls, notifier = handler
    monkeypatch.setenv('DATADOG_WEBHOOK_SECRET', 'dd-token')
    payload = {'alert_cycle_key': 'group-412', 'alert_transition': 'Triggered', 'date': '1780000000000',
               'tags': 'kube_namespace:shop,kube_deployment:storefront', 'priority': 'P2',
               'link': 'https://app.datadoghq.com/monitors/123'}
    send = lambda: client.post('/webhooks/datadog', json=payload, headers={'Authorization': 'Bearer dd-token'})
    assert send().json() == {'accepted': 1}
    payload['alert_transition'] = 'Renotify'
    assert send().json() == {'accepted': 0}
    payload['alert_transition'] = 'Recovered'
    assert send().json() == {'accepted': 0}
    assert len(calls) == 1 and calls[0].workload == 'storefront'
    assert notifier.posts[-1] == ('Alert resolved by source.', '111.222')


def test_pagerduty_v3_signs_raw_body(handler, monkeypatch):
    client, calls, _ = handler
    monkeypatch.setenv('PAGERDUTY_WEBHOOK_SECRET', 'pd-secret')
    event = {'event': {'event_type': 'incident.triggered', 'occurred_at': '2026-05-03T01:05:00Z', 'data': {
        'id': 'P5A0CD3', 'type': 'incident', 'urgency': 'high', 'html_url': 'https://org.pagerduty.com/incidents/P5A0CD3',
        'custom_details': {'namespace': 'shop', 'workload': 'storefront'},
    }}}
    body = json.dumps(event).encode()
    signature = hmac.digest(b'pd-secret', body, 'sha256').hex()
    headers = {'X-PagerDuty-Signature': 'v1=old, v1=' + signature}
    assert client.post('/webhooks/pagerduty', content=body, headers=headers).json() == {'accepted': 1}
    assert client.post('/webhooks/pagerduty', content=body + b' ', headers=headers).status_code == 401
    assert len(calls) == 1 and calls[0].source == 'pagerduty'


def test_pagerduty_scope_for_standard_service_reference(handler, monkeypatch):
    client, calls, _ = handler
    monkeypatch.setenv('PAGERDUTY_WEBHOOK_SECRET', 'pd-secret')
    monkeypatch.setenv('PAGERDUTY_SCOPE_MAP', '{"PSERVICE": {"namespace":"shop","workload":"storefront"}}')
    payload = {'event': {'event_type': 'incident.triggered', 'occurred_at': '2026-05-03T01:05:00Z',
                         'data': {'id': 'PINCDNT', 'service': {'id': 'PSERVICE', 'type': 'service_reference'}}}}
    body = json.dumps(payload).encode()
    signature = hmac.digest(b'pd-secret', body, 'sha256').hex()
    assert client.post('/webhooks/pagerduty', content=body,
                       headers={'X-PagerDuty-Signature': f'v1={signature}'}).json() == {'accepted': 1}
    assert calls[0].namespace == 'shop' and calls[0].workload == 'storefront'


def test_api_mount_tags_agent_invocation(monkeypatch):
    import api

    monkeypatch.setenv('ALERTMANAGER_WEBHOOK_SECRET', 'am-token')
    config_seen = []

    def invoke(input_, config):
        config_seen.append(config)
        assert 'namespace' in input_['messages'][0]['content']
        return {'messages': [{'text': 'Scoped analysis'}]}

    monkeypatch.setattr(api, '_agent', SimpleNamespace(invoke=invoke))
    notifier = Notifier()
    monkeypatch.setattr(api, '_notifier', notifier)
    response = TestClient(api.app).post('/webhooks/alertmanager', json=am(), headers={'Authorization': 'Bearer am-token'})
    assert response.json() == {'accepted': 1}
    assert config_seen[0]['metadata']['trigger'] == 'alert'
    assert config_seen[0]['metadata']['namespace'] == 'shop'
    assert notifier.posts[-1] == ('Scoped analysis', '111.222')
