"""Datadog webhook with stable alert cycle identity (see integration guide)."""
from .alerts import normalize


def parse(payload):
    transition = str(payload.get('alert_transition') or payload.get('status', '')).lower()
    status = {'triggered': 'firing', 'alert': 'firing', 'warning': 'firing', 'warn': 'firing', 'firing': 'firing', 're-triggered': 'firing',
              'recovered': 'resolved', 'ok': 'resolved', 'resolved': 'resolved',
              'renotify': 'ignored', 're-notify': 'ignored', 're-warn': 'ignored', 'no data': 'ignored'}.get(transition)
    labels = payload.get('labels') or {}
    tags = payload.get('tags', [])
    if isinstance(tags, str):
        tags = tags.split(',')
    labels = {**dict(tag.split(':', 1) for tag in tags if isinstance(tag, str) and ':' in tag), **labels}
    identity = payload.get('alert_cycle_key') or payload.get('alert_key')
    if not identity:
        raise ValueError('Expected Datadog alert_cycle_key or alert_key')
    return [normalize('datadog', status, labels, payload.get('date'), identity,
                      {'Datadog': payload.get('link')}, payload.get('alert_status') or payload.get('priority'))]
