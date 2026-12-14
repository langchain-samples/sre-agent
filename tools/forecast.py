"""Optional capacity/certificate/API-lifecycle checks, without Secret reads."""
from datetime import datetime, timezone
import math
import os
import re
from statistics import linear_regression

from kubernetes.utils.quantity import parse_quantity
from langchain_core.tools import tool

from integrations.alerts import timestamp
from integrations.kube_metadata import get_json
from schemas import Finding
from . import k8s_client as k8s
from .observability import range_query

_TIMEOUT = 5
_VOLUME_QUERY = 'max by(namespace,persistentvolumeclaim) (kubelet_volume_stats_used_bytes)'
_CAPACITY_QUERY = 'max by(namespace,persistentvolumeclaim) (kubelet_volume_stats_capacity_bytes)'
# Small, deliberately explicit examples. A served deprecated API is not usage.
_REMOVALS = (('extensions/v1beta1', 'ingresses', 22), ('networking.k8s.io/v1beta1', 'ingresses', 22),
             ('policy/v1beta1', 'poddisruptionbudgets', 25), ('batch/v1beta1', 'cronjobs', 25),
             ('autoscaling/v2beta2', 'horizontalpodautoscalers', 26),
             ('flowcontrol.apiserver.k8s.io/v1beta2', 'flowschemas', 29))


def fill_eta_hours(samples, capacity):
    samples = sorted({float(t): float(value) for t, value in samples if math.isfinite(float(t)) and math.isfinite(float(value))}.items())
    if len(samples) < 2 or capacity <= 0 or samples[-1][0] - samples[0][0] < 60:
        return None
    if samples[-1][1] >= capacity:
        return 0.0
    slope = linear_regression([t - samples[0][0] for t, _ in samples], [y for _, y in samples]).slope
    return (capacity - samples[-1][1]) / slope / 3600 if slope > 0 else None


def _latest_pvc(pool, cluster, current, now):
    if pool is None:
        return {}
    with pool.connection(timeout=_TIMEOUT) as conn, conn.transaction():
        conn.execute('SET LOCAL statement_timeout = 5000')
        conn.execute('''CREATE TABLE IF NOT EXISTS forecast_pvc_sample (
            cluster text NOT NULL, pvc text NOT NULL, observed double precision NOT NULL,
            used double precision NOT NULL, capacity double precision NOT NULL,
            PRIMARY KEY(cluster,pvc))''')
        conn.execute('DELETE FROM forecast_pvc_sample WHERE cluster=%s AND observed < %s', (cluster, now - 86400))
        rows = conn.execute('SELECT pvc,observed,used,capacity FROM forecast_pvc_sample WHERE cluster=%s', (cluster,)).fetchall()
        for key, sample in current.items():
            conn.execute('''INSERT INTO forecast_pvc_sample (cluster,pvc,observed,used,capacity)
                VALUES (%s,%s,%s,%s,%s) ON CONFLICT (cluster,pvc) DO UPDATE
                SET observed=excluded.observed, used=excluded.used, capacity=excluded.capacity
                WHERE forecast_pvc_sample.observed <= excluded.observed - 60''',
                (cluster, key, now, sample['used_bytes'], sample['capacity_bytes']))
    return {row['pvc']: row for row in rows}


def _volume_forecasts(data, db):
    usage = data.get('pvc_usage', {})
    series = {}
    now = datetime.now(timezone.utc).timestamp()
    if os.getenv('PROMETHEUS_URL'):
        try:
            def key(row):
                metric = row['metric']
                return f'{metric["namespace"]}/{metric["persistentvolumeclaim"]}'
            capacities = {key(row): float(row['values'][-1][1]) for row in range_query(_CAPACITY_QUERY, 360, now) if row['values']}
            for row in range_query(_VOLUME_QUERY, 360, now):
                name = key(row)
                capacity = capacities.get(name)
                if capacity and math.isfinite(capacity) and row['values'] and now - float(row['values'][-1][0]) < 900:
                    series[name] = (row['values'], capacity)
        except Exception:
            pass  # fall back to a prior kubelet snapshot in Postgres
    try:
        previous = _latest_pvc(getattr(db, '_pool', None), os.getenv('CLUSTER_NAME') or 'default', usage, now)
    except Exception:
        previous = {}
    for name, vol in usage.items():
        old = previous.get(name)
        if name not in series and old and old['capacity'] == vol['capacity_bytes']:
            series[name] = ([(old['observed'], old['used']), (now, vol['used_bytes'])], vol['capacity_bytes'])
    for name, (points, capacity) in series.items():
        hours = fill_eta_hours(points, capacity)
        if hours is not None and 0 <= hours <= 168:
            namespace, claim = name.split('/', 1)
            yield Finding(namespace=namespace, kind='PersistentVolumeClaim', resource_name=claim,
                          severity='critical' if hours <= 6 else 'warning', reason='PVCFillForecast',
                          title=f'PVC {claim} may fill within {hours:.1f}h',
                          detail='Linear extrapolation from kubelet volume usage; confirm the trend and capacity before acting.')


def _node_headroom(data):
    nodes = {n['name']: n for n in data.get('nodes', [])}
    for sample in data.get('node_metrics', []):
        node = nodes.get(sample['name']) or {}
        for resource in ('cpu', 'memory'):
            try:
                total = parse_quantity(node[f'{resource}_allocatable'])
                used = parse_quantity(sample[resource])
                spare = (total - used) / total * 100
            except (ArithmeticError, KeyError, TypeError, ValueError):
                continue
            if spare <= 15:
                yield Finding(kind='Node', resource_name=sample['name'], reason=f'Low{resource.title()}Headroom',
                              severity='warning', title=f'Low {resource} headroom on {sample["name"]}',
                              detail=f'{spare:.1f}% of allocatable {resource} remains (metrics-server point sample).')


def _certificates(namespace=None):
    api = k8s.custom_objects()
    args = ('cert-manager.io', 'v1')
    kwargs = {'limit': 200, '_request_timeout': _TIMEOUT}
    if namespace:
        payload = api.list_namespaced_custom_object(*args, namespace, 'certificates', **kwargs)
    else:
        payload = api.list_cluster_custom_object(*args, 'certificates', **kwargs)
    now = datetime.now(timezone.utc)
    for cert in payload['items']:
        expires = (cert.get('status') or {}).get('notAfter')
        if not expires:
            continue
        days = (timestamp(expires) - now).total_seconds() / 86400
        if days <= 30:
            meta = cert['metadata']
            yield Finding(namespace=meta['namespace'], kind='Certificate', resource_name=meta['name'],
                          reason='CertificateExpiry', severity='critical' if days <= 7 else 'warning',
                          title=f'TLS certificate {meta["name"]} expires in {days:.1f} days',
                          detail=f'cert-manager status.notAfter: {expires} (Secret data not inspected).')


def _deprecated():
    from kubernetes import client
    k8s.init_client()
    api = client.VersionApi()
    version = api.get_code(_request_timeout=_TIMEOUT)
    minor = int(re.match(r'\d+', version.minor).group())
    if int(version.major) != 1:
        return
    for group, resource, removal in _REMOVALS:
        if minor < removal - 3:
            continue
        try:
            response = get_json(api.api_client, '/apis/' + group, timeout=_TIMEOUT)
        except Exception as exc:
            if getattr(exc, 'status', None) == 404:
                continue
            raise
        if any(r.get('name') == resource for r in response['resources']):
            yield Finding(kind='APIResource', resource_name=f'{group}/{resource}', reason='DeprecatedAPI',
                          severity='warning', title=f'Deprecated API served: {group}/{resource}',
                          detail=f'Removed upstream in Kubernetes 1.{removal}. Discoverability is not proof of client traffic.')


def forecast_findings(data, db=None):
    if os.getenv('FORECAST_ENABLED') != 'true':
        return [], []
    findings, notes = [], []
    for name, detect in (('PVC', lambda: _volume_forecasts(data, db)), ('node', lambda: _node_headroom(data)),
                         ('TLS', _certificates), ('API', _deprecated)):
        try:
            findings.extend(detect())
        except Exception:
            notes.append(f'{name} forecast unavailable.')
    return findings, notes


@tool
def check_certificate_expiry(namespace: str) -> str:
    """Check cert-manager Certificate expiry for one namespace; does not fetch TLS Secrets."""
    if os.getenv('FORECAST_ENABLED') != 'true':
        return 'Forecasts disabled: FORECAST_ENABLED is unset.'
    if not re.fullmatch('[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?', namespace):
        return 'Expected an exact Kubernetes namespace.'
    try:
        return '\n'.join(f'{f.title}: {f.detail}' for f in _certificates(namespace)) or 'No cert-manager expiry within 30 days.'
    except Exception:
        return 'cert-manager certificate data unavailable.'
