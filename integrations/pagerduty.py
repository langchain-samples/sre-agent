"""PagerDuty webhook v3."""
import json
import os

from .alerts import normalize


def parse(payload):
    event = payload['event']
    data = event['data']
    status = {'incident.triggered': 'firing', 'incident.reopened': 'firing',
              'incident.resolved': 'resolved'}.get(event['event_type'], 'ignored')
    if status == 'ignored':
        return []
    incident_id = data['id']
    if not incident_id:
        raise ValueError('Expected PagerDuty incident id')
    labels = data.get('custom_details') or {}
    service = (data.get('service') or {}).get('id')
    if service and (mapping := os.getenv('PAGERDUTY_SCOPE_MAP')):
        try:
            scope = json.loads(mapping).get(service)
        except (AttributeError, ValueError):
            scope = None
        if isinstance(scope, dict):
            # Operator-supplied scope is authoritative for a PD service.
            labels = {**labels, **{key: scope[key] for key in ('namespace', 'workload') if key in scope}}
    return [normalize('pagerduty', status, labels, event.get('occurred_at') or data.get('created_at'),
                      incident_id, {'PagerDuty': data.get('html_url')}, data.get('urgency'))]


class PagerDutyProvider:
    name = 'pagerduty'

    def __init__(self, token, service_id, actor):
        self.headers = {'Authorization': f'Token token={token}', 'From': actor,
                        'Accept': 'application/vnd.pagerduty+json;version=2'}
        self.service_id = service_id

    def _request(self, method, path, **kwargs):
        from .incidents import request_json
        return request_json(method, f'https://api.pagerduty.com{path}', self.headers, **kwargs)

    def declare(self, title, summary, key):
        data = self._request('POST', '/incidents', json={'incident': {
            'type': 'incident', 'title': title, 'service': {'id': self.service_id, 'type': 'service_reference'},
            'body': {'type': 'incident_body', 'details': summary}, 'incident_key': key,
        }})['incident']
        return data['id'], data.get('html_url', '')

    def add_timeline_entry(self, incident_id, message):
        self._request('POST', f'/incidents/{incident_id}/notes', json={'note': {'content': message}})

    def resolve(self, incident_id):
        self._request('PUT', f'/incidents/{incident_id}', json={'incident': {'type': 'incident_reference', 'status': 'resolved'}})

    def timeline(self, incident_id):
        data = self._request('GET', f'/incidents/{incident_id}/notes')
        return [(r['created_at'], r.get('content', '')) for r in data['notes'][:50]]
