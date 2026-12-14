"""Prometheus Alertmanager webhook v4."""
from .alerts import normalize


def parse(payload):
    if str(payload.get('version')) != '4' or not isinstance(payload.get('alerts'), list):
        raise ValueError('Expected Alertmanager v4 alerts')
    return [normalize('alertmanager', a.get('status', payload.get('status')),
                      a.get('labels', {}), a.get('startsAt'), a.get('fingerprint'),
                      {'Alertmanager': payload.get('externalURL'), 'Generator': a.get('generatorURL')})
            for a in payload['alerts']]
