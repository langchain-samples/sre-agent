"""Normalized alert identity and bounded investigation context."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import json
import re
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Alert:
    source: str
    status: str
    labels: dict[str, str]
    namespace: str
    workload: str
    severity: str
    started_at: datetime
    fingerprint: str
    links: dict[str, str] = field(default_factory=dict)


def timestamp(value=None):
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        number = float(value)
        return datetime.fromtimestamp(number / 1000 if number >= 10**12 else number, timezone.utc)
    if value and not str(value).startswith('0001-01-01'):
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def normalize(source, status, labels, started=None, identity=None, links=None, severity=None):
    if status not in ('firing', 'resolved', 'ignored'):
        raise ValueError('Unknown alert status')
    labels = {str(k)[:100]: str(v)[:300] for k, v in list(labels.items())[:80]}
    ns = labels.get('namespace') or labels.get('kube_namespace') or ''
    workload = next((labels[k] for k in ('workload', 'deployment', 'statefulset', 'kube_deployment', 'kube_stateful_set', 'pod') if labels.get(k)), '')
    def dns(value):
        return value if len(value) <= 253 and re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', value) else ''
    stable = str(identity) if identity else json.dumps(labels, sort_keys=True)
    level = str(severity or labels.get('severity', '')).lower()
    safe_links = {}
    for key, value in (links or {}).items():
        if isinstance(value, str) and len(value) <= 1200 and not re.search(r'[\s<>|]', value):
            url = urlsplit(value)
            if url.scheme in ('http', 'https') and url.hostname and not url.username:
                safe_links[key] = value
    ns = ns if len(ns) <= 63 and '.' not in ns else ''
    return Alert(source, status, labels, dns(ns), dns(workload),
                 'critical' if level in ('critical', 'p1', 'p2', 'high', 'error', 'page') else 'warning',
                 timestamp(started), f'{source}:{sha256(stable.encode()).hexdigest()}', safe_links)


def investigation_prompt(alert, now=None):
    now = now or datetime.now(timezone.utc)
    start = max(now - timedelta(hours=1), min(alert.started_at - timedelta(minutes=5), now))
    context = {'source': alert.source, 'namespace': alert.namespace, 'workload': alert.workload,
               'severity': alert.severity, 'started_at': alert.started_at.isoformat()}
    signal = alert.labels.get('alertname') or alert.labels.get('monitor_id', '')
    if re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', signal):
        context['signal'] = signal
    for name, offset in [('current', 0), ('baseline_1h', 1), ('baseline_1d', 24)]:
        shift = timedelta(hours=offset)
        context[name] = [(start - shift).isoformat(), (now - shift).isoformat()]
    return Path(__file__).with_name('investigate.txt').read_text().format(context=json.dumps(context))
