"""Read integrations, notification policy and provider lifecycles with fakes."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock

import httpx
import pytest

from grouping import filtered_diff, group_findings
from integrations import incidents
from integrations.incident_io import IncidentIOProvider
from integrations.pagerduty import PagerDutyProvider
from monitor_state import StoredFinding, diff_report, fingerprint, parse_fingerprint
from routing import TeamRouting, owner, send_team_reports
from schemas import Finding, HealthReport
from tools import INCIDENT_INTERRUPT_ON, INCIDENT_WRITE_TOOLS, READ_TOOLS
from tools import change_tracking as changes, forecast, observability as prom


def f(**kwargs):
    return Finding(**{'severity': 'warning', 'title': 'Pod unhealthy', 'detail': 'Failed',
                      'namespace': 'shop', 'kind': 'Pod', 'resource_name': 'store-bcd42-bbcdf',
                      'reason': 'CrashLoopBackOff', **kwargs})


def report(*findings):
    return HealthReport(overall_severity='warning', summary='Private cluster-wide summary', findings=list(findings))


def test_default_fingerprint_legacy_and_other_clusters_isolated(monkeypatch):
    finding = f()
    legacy = 'shop/pod/store:crashloopbackoff'
    rows = {legacy: StoredFinding(legacy, 'warning'),
            f'cluster=west/{legacy}': StoredFinding(f'cluster=west/{legacy}', 'critical')}
    monkeypatch.delenv('CLUSTER_NAME', raising=False)
    assert fingerprint(finding) == legacy
    monkeypatch.setenv('CLUSTER_NAME', 'default')
    diff = diff_report(report(finding), rows)
    assert not diff.new and not diff.resolved and diff.ongoing[0].times_seen == 1
    monkeypatch.setenv('CLUSTER_NAME', 'west')
    fp = fingerprint(finding)
    assert fp == f'cluster=west/{legacy}'
    assert parse_fingerprint(fp) == ('shop', 'pod', 'store')
    assert [r.fingerprint for r in diff_report(report(), rows).resolved] == [fp]
    assert not diff_report(report(finding), rows).new


def test_team_owner_order_and_namespace_fallback(tmp_path, monkeypatch):
    path = tmp_path / 'teams.yaml'
    path.write_text('namespaces: {shop: shop, point: payments}\nteams: {shop: C01, payments: C02}\n')
    monkeypatch.setenv('TEAM_ROUTING_PATH', str(path))
    config = TeamRouting.load()
    assert config.channel('shop', owner(NS(labels={'team': 'payments'}, annotations={'owner': 'other'}))) == 'C02'
    assert config.channel('shop', owner(NS(labels={'app.kubernetes.io/part-of': 'payments'}, annotations={}))) == 'C02'
    assert config.channel('shop', owner(NS(labels={}, annotations={}))) == 'C01'
    assert config.channel('unmapped') is None


@pytest.mark.parametrize('mode', ['controller', 'node', 'registry', 'pvc'])
def test_root_cause_groups_only_related_findings(mode):
    a, b = f(resource_name='a'), f(resource_name='b')
    c = f(resource_name='unrelated', reason='Unknown')
    cause = {'controller': 'ReplicaSet/api-xyz', 'node': 'node-1', 'registry': 'reg.example.com', 'pvcs': ('vol',)}
    data = {('shop', 'a'): cause, ('shop', 'b'): cause}
    findings = [a, b, c]
    if mode == 'node':
        a.reason = b.reason = 'Evicted'
        findings.append(f(kind='Node', resource_name='node-1', reason='NodeNotReady'))
    if mode == 'pvc':
        a.reason = b.reason = 'FailedMount'
        findings.append(f(kind='PersistentVolumeClaim', resource_name='vol', reason='PVCFillForecast'))
    if mode == 'registry':
        a.reason = b.reason = 'ImagePullBackOff'
    groups = group_findings(findings, data)
    assert sorted(len(g.children) for g in groups) == [1, len(findings) - 1]


def test_silence_expiry_preserves_diff_state():
    now = datetime.now(timezone.utc)
    diff = diff_report(report(f()), {})
    pattern = {'match': {'namespace': 'shop', 'reason': 'Crash*'}, 'expires_at': (now + timedelta(hours=1)).isoformat()}
    assert diff.new
    assert not filtered_diff(diff, [pattern], now).new
    assert filtered_diff(diff, [pattern], now + timedelta(hours=2)).new
    assert diff.new  # persisted separately before mute


def test_routed_digest_does_not_show_other_teams(tmp_path, monkeypatch):
    path = tmp_path / 'teams.yaml'
    path.write_text('namespaces: {shop: shop, other: other}\nteams: {shop: C01, other: C02}\n')
    monkeypatch.setenv('TEAM_ROUTING_PATH', str(path))
    r = report(f(namespace='shop', title='shop-only'), f(namespace='other', title='other-only'))
    diff = diff_report(r, {})
    notifier = Mock()
    db = Mock(available=True)
    send_team_reports(notifier, db, r, diff, {}, digest_due=True, notify_resolved=True)
    assert notifier.send_structured_report.call_count == 2
    for call in notifier.send_structured_report.call_args_list:
        display = call.args[0]
        assert display.summary != r.summary
        assert call.kwargs['channel'] in ('C01', 'C02')
        assert len(display.findings) == len(call.kwargs['diff'].active) == 1
    assert db.save_report.call_count == 2


def _mock_http(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))


def test_prometheus_range_bounds_and_off_mode(monkeypatch):
    monkeypatch.delenv('PROMETHEUS_URL', raising=False)
    assert 'disabled' in prom.prom_query.invoke({'promql': 'up'})
    monkeypatch.setenv('PROMETHEUS_URL', 'https://prom.example.org')

    def remote(request):
        from urllib.parse import parse_qs
        params = parse_qs(request.content.decode())
        assert request.url.path == '/api/v1/query_range'
        assert float(params['end'][0]) - float(params['start'][0]) == 86400
        assert float(params['step'][0]) == 360
        return httpx.Response(200, json={'status': 'success', 'data': {'result': [{'metric': {}, 'values': [[1, '1']]}]}})

    _mock_http(monkeypatch, remote)
    assert json.loads(prom.prom_query.invoke({'promql': 'up', 'minutes': 100000}))['series']


@pytest.mark.parametrize('short,expected', [(0.02, 'page'), (0.0, 'ok'), ('NaN', 'unknown')])
def test_slo_requires_both_windows(short, expected, monkeypatch):
    ratios = {'1h': 0.02, '5m': short, '6h': 0.0, '30m': 0.0, '3d': 0.0}
    monkeypatch.setattr(prom, '_request', lambda route, params: [{'value': [1000, ratios[params['query']]]}])
    assert prom.evaluate_burn('store', {'objective': 0.999, 'error_ratio_query': '{window}'}).level == expected


def test_what_changed_metadata_only_sorted_timeline(monkeypatch):
    now = datetime.now(timezone.utc)
    rs_at, secret_at = now - timedelta(minutes=4), now - timedelta(minutes=6)
    deployment_meta = NS(uid='abc', annotations={})
    deployment = NS(metadata=deployment_meta, spec=NS(template=NS(spec=NS(
        volumes=[NS(config_map=None, secret=NS(secret_name='app-config'), projected=None)],
        containers=[], init_containers=[],
    ))))
    replica = NS(metadata=NS(name='store-dc46', creation_timestamp=rs_at, annotations={'deployment.kubernetes.io/revision': '9'},
                             owner_references=[NS(uid='abc', kind='Deployment')]))
    fake_apps = NS(read_namespaced_deployment=Mock(return_value=deployment),
                   list_namespaced_replica_set=Mock(return_value=NS(items=[replica])))
    monkeypatch.setattr(changes.k8s, 'apps_v1', lambda: fake_apps)
    fake_core = NS(list_namespaced_event=Mock(return_value=NS(items=[])), api_client=NS())
    requests = []

    def call_api(path, method, **kwargs):
        requests.append(path)
        assert kwargs['header_params']['Accept'] == changes._METADATA_TYPE
        assert method == 'GET'
        items = [{'metadata': {'name': 'app-config', 'resourceVersion': '53',
                               'managedFields': [{'time': secret_at.isoformat()}]}}] if path.endswith('/secrets') else []
        return NS(data=json.dumps({'kind': 'PartialObjectMetadataList', 'items': items}).encode())

    fake_core.api_client.call_api = call_api
    monkeypatch.setattr(changes.k8s, 'core_v1', lambda: fake_core)
    monkeypatch.setattr(changes.k8s, 'custom_objects', lambda: NS(list_namespaced_custom_object=Mock(return_value={'items': []})))
    monkeypatch.setattr(changes.subprocess, 'run', Mock(return_value=NS(stdout=b'[]')))
    monkeypatch.delenv('GITHUB_REPO_MAP', raising=False)
    timeline = changes.what_changed.invoke({'namespace': 'shop', 'workload': 'store'})
    assert requests == ['/api/v1/namespaces/shop/configmaps', '/api/v1/namespaces/shop/secrets']
    assert timeline.index('resourceVersion 53') < timeline.index('revision 9')
    assert 'revision 9) ← candidate change' in timeline
    assert 'exact Kubernetes namespace' in changes.what_changed.invoke({'namespace': '../bad', 'workload': 'store'})


def test_metadata_api_rejects_full_secret_response():
    api = NS(call_api=Mock(return_value=NS(data=b'{"kind":"SecretList","items":[]}')))
    with pytest.raises(ValueError, match='did not return metadata'):
        changes._metadata_list(api, 'shop', 'secrets')


def test_metadata_negotiation_with_current_kubernetes_client(monkeypatch):
    from kubernetes import client

    settings = client.Configuration(host='https://kube.example.org')
    settings.api_key['BearerToken'] = 'test-token'
    settings.api_key_prefix['BearerToken'] = 'Bearer'
    api = client.ApiClient(settings)
    if not hasattr(api, 'param_serialize'):
        pytest.skip('modern Kubernetes transport contract')
    fake = Mock(return_value=NS(status=200, read=lambda: b'{"kind":"PartialObjectMetadataList","items":[]}'))
    monkeypatch.setattr(api.rest_client, 'request', fake)
    assert changes._metadata_list(api, 'shop', 'secrets') == []
    assert fake.call_args.args == ('GET', 'https://kube.example.org/api/v1/namespaces/shop/secrets?limit=200')
    assert fake.call_args.kwargs['headers']['Accept'] == changes._METADATA_TYPE
    assert fake.call_args.kwargs['headers']['authorization'] == 'Bearer test-token'


def test_volume_forecast_trends_and_node_headroom():
    assert forecast.fill_eta_hours([(0, 10), (3600, 30), (7200, 50)], 100) == 2.5
    assert forecast.fill_eta_hours([(0, 50), (3600, 45)], 100) is None
    assert forecast.fill_eta_hours([(0, 100), (1, 100)], 100) is None
    values = list(forecast._node_headroom({'nodes': [{'name': 'node', 'cpu_allocatable': '1', 'memory_allocatable': '2Gi'}],
                                           'node_metrics': [{'name': 'node', 'cpu': '900m', 'memory': '1Gi'}]}))
    assert len(values) == 1 and values[0].reason == 'LowCpuHeadroom'


def test_certificate_forecasts_use_cert_manager_not_secret(monkeypatch):
    monkeypatch.setenv('FORECAST_ENABLED', 'true')
    date = (datetime.now(timezone.utc) + timedelta(days=4)).isoformat()
    api = Mock()
    api.list_namespaced_custom_object.return_value = {'items': [{'metadata': {'namespace': 'shop', 'name': 'store-tls'},
                                                                'status': {'notAfter': date}}]}
    monkeypatch.setattr(forecast.k8s, 'custom_objects', lambda: api)
    monkeypatch.setattr(forecast.k8s, 'core_v1', Mock(side_effect=AssertionError('never read secrets')))
    assert 'store-tls' in forecast.check_certificate_expiry.invoke({'namespace': 'shop'})
    api.list_namespaced_custom_object.assert_called_once_with('cert-manager.io', 'v1', 'shop', 'certificates', limit=200,
                                                               _request_timeout=5)


@pytest.mark.parametrize('provider_id', ['incident_io', 'pagerduty'])
def test_provider_lifecycle_http_contract(monkeypatch, provider_id):
    calls = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        method, path = request.method, request.url.path
        calls.append((method, path, body))
        if method == 'POST' and path.endswith('/incidents'):
            return httpx.Response(201, json={'incident': {'id': 'I01', 'permalink': 'https://app.incident.io/I01',
                                                          'html_url': 'https://pd.example.org/I01'}})
        if method == 'GET':
            return httpx.Response(200, json={key: [{'created_at': '2026-05-03T01:05:00Z',
                                                  'content': 'note', 'message': 'note'}]
                                             for key in ('incident_updates', 'notes')})
        return httpx.Response(204)

    _mock_http(monkeypatch, handler)
    provider = IncidentIOProvider('test', '', 'S01') if provider_id == 'incident_io' else PagerDutyProvider('test', 'A01', 'sre@example.org')
    assert provider.declare('title', 'context', 'dedup-key')[0] == 'I01'
    provider.add_timeline_entry('I01', 'note')
    provider.resolve('I01')
    assert provider.timeline('I01') == [('2026-05-03T01:05:00Z', 'note')]
    if provider_id == 'incident_io':
        assert calls[0][2]['idempotency_key'] == 'dedup-key'
        assert calls[2][2]['to_incident_status_id'] == 'S01'
    else:
        assert calls[0][2]['incident']['incident_key'] == 'dedup-key'
        assert calls[2][2]['incident']['status'] == 'resolved'


def test_declared_incident_known_findings_and_audit_scope(monkeypatch):
    monkeypatch.setenv('INCIDENT_PROVIDER', 'pagerduty')
    provider = NS(name='pagerduty', declare=Mock(return_value=('I01', 'https://pd.example.org/I01')),
                  timeline=Mock(return_value=[('2026-05-03T01:05:00Z', 'Provider timeline entry')]))
    monkeypatch.setattr(incidents, '_provider', lambda *_: provider)
    monkeypatch.setattr(incidents, '_records', {})
    mark = {'session_id': 'sess', 'ts': '2026-05-03T01:00:00Z', 'decision': 'approve', 'tool_name': 'rollout'}
    monkeypatch.setattr(incidents, '_get_db', lambda: NS(recent_decisions=lambda **_: [mark, {**mark, 'session_id': 'wrong', 'tool_name': 'do not leak'}],
                                                         find_known_fixes=lambda fp: [{'tool_name': 'rollout', 'times_confirmed': 2}]))
    write = INCIDENT_WRITE_TOOLS[0]
    assert write not in READ_TOOLS and INCIDENT_INTERRUPT_ON[write.name]['allowed_decisions'] == ['approve', 'reject']
    finding = f()
    args = {'title': 'Incident', 'summary': 'Scoped evidence', 'finding_fingerprint': fingerprint(finding)}
    langgraph = {'configurable': {'thread_id': 'sess'}}
    assert 'pagerduty:I01' in write.invoke(args, config=langgraph)
    assert 'already declared' in write.invoke(args, config=langgraph)
    provider.declare.assert_called_once()
    incidents.capture_findings(diff_report(report(finding), {}).new)
    result = incidents.draft_postmortem.invoke({'incident_id': 'pagerduty:I01'})
    assert 'Provider timeline entry' in result and 'Finding new' in result and 'HITL approve: rollout' in result
    assert '2 prior confirmations' in result and 'do not leak' not in result
    assert incidents.incident_link(fingerprint(finding)) == 'https://pd.example.org/I01'


def test_scheduler_includes_slo_and_forecast_evidence_without_model_downgrade(monkeypatch):
    import scheduler

    forecasted = f(kind='PersistentVolumeClaim', reason='PVCFillForecast', resource_name='data', title='PVC forecast')
    monkeypatch.setattr(scheduler, '_collect_cluster_data', lambda: {})
    monkeypatch.setattr(forecast, 'forecast_findings', lambda data, db: ([forecasted], []))
    monkeypatch.setattr(prom, 'scheduled_burns', lambda: [prom.Burn('store', 'shop', 'page', 'Both windows breached')])
    monkeypatch.setattr(scheduler, '_format_snapshot', lambda raw: '\n'.join(raw['enterprise_evidence']))

    def model(snapshot):
        assert 'PVC forecast' in snapshot and 'Both windows breached' in snapshot
        return report()

    monkeypatch.setattr(scheduler, '_analyse_snapshot', model)
    result, _ = scheduler.run_structured_health_check()
    assert result.overall_severity == 'critical'
    assert [item.reason for item in result.findings] == ['SLOBurnRate', 'PVCFillForecast']


def test_github_deployment_reads_only_configured_repo(monkeypatch):
    monkeypatch.setenv('GITHUB_TOKEN', 'fake-token')
    monkeypatch.setenv('GITHUB_REPO_MAP', '{"shop/storefront": "example/store"}')

    def remote(request):
        assert request.url.path == '/repos/example/store/deployments'
        assert request.headers['Authorization'] == 'Bearer fake-token'
        return httpx.Response(200, json=[{'id': 10, 'created_at': '2026-05-03T01:05:00Z'}])

    _mock_http(monkeypatch, remote)
    since = datetime(2026, 5, 3, 1, 0, tzinfo=timezone.utc)
    assert changes._github('shop', 'storefront', since)[0]['id'] == 10
    assert changes._github('wrong', 'storefront', since) == []


def test_slack_renders_one_parent_with_children_and_incident_link(monkeypatch):
    from slack_notifier import SlackNotifier

    first = f(resource_name='store-bcd42-bbcdf', title='Replica A')
    second = f(resource_name='store-bcb46-bbcdf', title='Replica B')
    monkeypatch.setattr(incidents, 'incident_link', lambda fp: 'https://incidents.example.com/1')
    notifier = SlackNotifier('', 'C01')
    notifier._client = Mock()
    notifier._client.chat_postMessage.return_value = {'ts': '1.1'}
    groups = group_findings([first, second], {('shop', f.resource_name): {'controller': 'Deployment/store'} for f in (first, second)})
    notifier.send_structured_report(report(first, second), finding_groups=groups)
    body = str(notifier._client.chat_postMessage.call_args.kwargs['attachments'])
    assert body.count('2 associated findings') == 1
    assert 'Replica A' in body and 'Replica B' in body
    assert '<https://incidents.example.com/1|Incident>' in body


def test_kubelet_forecast_falls_back_to_cluster_scoped_prior_db_snapshot(monkeypatch):
    import os
    from uuid import uuid4

    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    dsn = os.getenv('TEST_DATABASE_URL')
    if not dsn:
        pytest.skip('TEST_DATABASE_URL not set')
    cluster = f'forecast-test-{uuid4().hex}'
    now = datetime.now(timezone.utc).timestamp()
    monkeypatch.setenv('CLUSTER_NAME', cluster)
    monkeypatch.delenv('PROMETHEUS_URL', raising=False)
    current = {'shop/disk': {'used_bytes': 50, 'capacity_bytes': 100}}
    previous = {'shop/disk': {'used_bytes': 30, 'capacity_bytes': 100}}
    with ConnectionPool(dsn, kwargs={'autocommit': True, 'row_factory': dict_row}) as pool:
        try:
            assert forecast._latest_pvc(pool, cluster, previous, now - 3600) == {}
            assert not forecast._latest_pvc(pool, cluster + '-other', {}, now)
            findings = list(forecast._volume_forecasts({'pvc_usage': current}, NS(_pool=pool)))
            assert [(f.namespace, f.resource_name, f.reason) for f in findings] == [('shop', 'disk', 'PVCFillForecast')]
            assert '2.5h' in findings[0].title
        finally:
            with pool.connection() as conn:
                conn.execute('DELETE FROM forecast_pvc_sample WHERE cluster=%s', (cluster,))


def test_forecast_discovery_only_reports_served_legacy_api(monkeypatch):
    from kubernetes import client

    monkeypatch.setattr(forecast.k8s, 'init_client', lambda: None)
    fake = NS(get_code=Mock(return_value=NS(major='1', minor='25+')), api_client=object())
    monkeypatch.setattr(client, 'VersionApi', lambda: fake)
    monkeypatch.setattr(forecast, 'get_json', lambda api, path, **kw: {
        'resources': [{'name': 'poddisruptionbudgets'}] if path == '/apis/policy/v1beta1' else [],
    })
    results = list(forecast._deprecated())
    assert [f.resource_name for f in results] == ['policy/v1beta1/poddisruptionbudgets']
    assert 'not proof of client traffic' in results[0].detail
