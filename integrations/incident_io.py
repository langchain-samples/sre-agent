"""incident.io API v2 lifecycle operations."""
from uuid import uuid4


class IncidentIOProvider:
    name = 'incident_io'

    def __init__(self, token, severity_id, resolved_status):
        self.headers = {'Authorization': f'Bearer {token}'}
        self.severity_id = severity_id
        self.resolved_status = resolved_status

    def _request(self, method, path, **kwargs):
        from .incidents import request_json
        return request_json(method, f'https://api.incident.io/v2{path}', self.headers, **kwargs)

    def declare(self, title, summary, key):
        payload = {'name': title, 'summary': summary, 'visibility': 'private', 'mode': 'standard', 'idempotency_key': key}
        if self.severity_id:
            payload['severity_id'] = self.severity_id
        data = self._request('POST', '/incidents', json=payload)['incident']
        return data['id'], data.get('permalink', '')

    def add_timeline_entry(self, incident_id, message):
        self._request('POST', '/incident_updates', json={'incident_id': incident_id, 'message': message,
                                                         'idempotency_key': str(uuid4())})

    def resolve(self, incident_id):
        if not self.resolved_status:
            raise ValueError('INCIDENT_IO_RESOLVED_STATUS_ID is unset')
        self._request('POST', '/incident_updates', json={'incident_id': incident_id,
                                                        'to_incident_status_id': self.resolved_status,
                                                        'idempotency_key': str(uuid4())})

    def timeline(self, incident_id):
        data = self._request('GET', '/incident_updates', params={'incident_id': incident_id, 'page_size': 50})
        return [(r['created_at'], r.get('message') or (r.get('new_incident_status') or {}).get('name', 'Status updated'))
                for r in data['incident_updates'][:50]]
