"""Time-bounded, namespace-scoped change evidence. Never request Secret bodies."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
import re
import subprocess

import httpx
from langchain_core.tools import tool

from . import k8s_client as k8s
from integrations.alerts import timestamp
from integrations.kube_metadata import get_json

_TIMEOUT = 5
_DNS = re.compile(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?\Z')
_METADATA_TYPE = 'application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1'


@dataclass(frozen=True)
class _Change:
    at: datetime
    source: str
    detail: str
    score: int


def _metadata_list(api_client, namespace, resource):
    # Generated list_namespaced_secret() requests full Secret objects. This
    # negotiated response deliberately has no JSON fallback on older servers.
    data = get_json(api_client, f'/api/v1/namespaces/{namespace}/{resource}',
                    accept=_METADATA_TYPE, query=[('limit', 200)], timeout=_TIMEOUT)
    if data.get('kind') != 'PartialObjectMetadataList':
        raise ValueError('API did not return metadata list')
    return [x.get('metadata', {}) for x in data['items']]


def _github(namespace, workload, since):
    token, settings = os.getenv('GITHUB_TOKEN'), os.getenv('GITHUB_REPO_MAP')
    if not token or not settings:
        return []
    repo = json.loads(settings).get(f'{namespace}/{workload}')
    if not repo:
        return []
    if not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+', repo) or repo.split('/')[-1] in ('.', '..'):
        raise ValueError('Invalid GitHub repository')
    with httpx.Client(timeout=_TIMEOUT, headers={'Authorization': f'Bearer {token}',
                                               'Accept': 'application/vnd.github+json'}) as client:
        resp = client.get(f'https://api.github.com/repos/{repo}/deployments', params={'per_page': 30})
        resp.raise_for_status()
        return [item for item in resp.json() if timestamp(item['created_at']) >= since]


@tool
def what_changed(namespace: str, workload: str, since_minutes: int = 60) -> str:
    """Correlate Kubernetes rollouts, metadata changes, events and optional deploy sources for an exact workload."""
    if not _DNS.fullmatch(namespace) or '.' in namespace or len(namespace) > 63 or not _DNS.fullmatch(workload):
        return 'Error: provide an exact Kubernetes namespace and workload name.'
    now = datetime.now(timezone.utc)
    since = now - timedelta(minutes=max(1, min(since_minutes, 1440)))
    changes, errors = [], []

    def add(date, source, detail, score):
        if not date:
            return
        try:
            at = timestamp(date)
        except (ValueError, TypeError, OverflowError):
            return
        if since <= at <= now:
            changes.append(_Change(at, source, detail, score))

    release = workload
    refs = set()
    related = {workload}
    try:
        apps = k8s.apps_v1()
        deployment = apps.read_namespaced_deployment(workload, namespace, _request_timeout=_TIMEOUT)
        annotations = deployment.metadata.annotations or {}
        candidate = annotations.get('meta.helm.sh/release-name')
        if candidate and _DNS.fullmatch(candidate):
            release = candidate
        spec = deployment.spec.template.spec
        for volume in spec.volumes or []:
            if volume.config_map:
                refs.add(volume.config_map.name)
            if volume.secret:
                refs.add(volume.secret.secret_name)
            for source in (getattr(volume.projected, 'sources', None) or []):
                for ref in (source.config_map, source.secret):
                    if ref:
                        refs.add(ref.name)
        for container in (spec.containers or []) + (spec.init_containers or []):
            for env in container.env_from or []:
                for ref in (env.config_map_ref, env.secret_ref):
                    if ref:
                        refs.add(ref.name)
            for env in container.env or []:
                for ref in (getattr(env.value_from, 'config_map_key_ref', None),
                            getattr(env.value_from, 'secret_key_ref', None)):
                    if ref:
                        refs.add(ref.name)
        for rs in apps.list_namespaced_replica_set(namespace, limit=200, _request_timeout=_TIMEOUT).items:
            m = rs.metadata
            if any(ref.kind == 'Deployment' and ref.uid == deployment.metadata.uid for ref in m.owner_references or []):
                related.add(m.name)
                rev = (m.annotations or {}).get('deployment.kubernetes.io/revision', '?')
                add(m.creation_timestamp, 'Rollout', f'ReplicaSet {m.name} created (revision {rev})', 5)
    except Exception:
        errors.append('Deployment/ReplicaSet evidence unavailable')

    try:
        api = k8s.core_v1()
        for e in api.list_namespaced_event(namespace, limit=200, _request_timeout=_TIMEOUT).items:
            name = e.involved_object.name or ''
            if name in related or (e.involved_object.kind == 'Pod' and any(name.startswith(f'{r}-') for r in related - {workload})):
                add(e.last_timestamp or e.event_time or e.metadata.creation_timestamp,
                    'Event', f'{e.reason} on {e.involved_object.kind}/{name}', 1)
    except Exception:
        errors.append('Events unavailable')

    for resource in ('configmaps', 'secrets') if refs else ():
        try:
            for meta in _metadata_list(k8s.core_v1().api_client, namespace, resource):
                if meta.get('name') not in refs:
                    continue
                for date in {meta.get('creationTimestamp'), *(m.get('time') for m in meta.get('managedFields', []))}:
                    add(date, resource, f'{meta["name"]} metadata (current resourceVersion {meta.get("resourceVersion", "?")})', 3)
        except Exception:
            errors.append(f'{resource} metadata unavailable')

    try:
        from config import K8S_CONTEXT
        cmd = ['helm', 'history', release, '-n', namespace, '--max', '20', '-o', 'json']
        if K8S_CONTEXT:
            cmd.extend(['--kube-context', K8S_CONTEXT])
        result = subprocess.run(cmd, capture_output=True, check=True, timeout=_TIMEOUT)
        for row in json.loads(result.stdout):
            # Helm adds a numeric offset and timezone abbreviation to updated.
            updated = re.sub(r' [A-Za-z]+$', '', str(row['updated']))
            add(updated, 'Helm', f'{release} revision {row["revision"]}: {row["status"]}', 5)
    except Exception:
        errors.append('Helm history unavailable or no matching release')

    for group, versions, plural in (
        ('argoproj.io', ['v1alpha1'], 'applications'),
        ('kustomize.toolkit.fluxcd.io', ['v1', 'v1beta2'], 'kustomizations'),
        ('helm.toolkit.fluxcd.io', ['v2', 'v2beta2'], 'helmreleases'),
    ):
        try:
            for version in versions:
                try:
                    items = k8s.custom_objects().list_namespaced_custom_object(
                        group, version, namespace, plural, limit=100, _request_timeout=_TIMEOUT)['items']
                    break
                except Exception as exc:
                    if getattr(exc, 'status', None) != 404:
                        raise
            else:
                continue  # optional CRD absent
            for item in items:
                name = item['metadata']['name']
                status = item.get('status') or {}
                managed = any(r.get('name') == workload and r.get('namespace', namespace) == namespace
                              for r in status.get('resources', []))
                if name not in (workload, release) and not managed:
                    continue
                sync = status.get('operationState') or {}
                add(sync.get('finishedAt') or sync.get('startedAt'), plural,
                    f'{name}: {sync.get("phase", "sync")} ({(status.get("sync") or {}).get("status", "unknown")})', 4)
                for condition in status.get('conditions', []):
                    if condition.get('type') == 'Ready':
                        add(condition.get('lastTransitionTime'), plural, f'{name}: Ready={condition.get("status")}', 4)
        except Exception:
            errors.append(f'{plural} sync evidence unavailable')

    try:
        for deployment in _github(namespace, workload, since):
            add(deployment['created_at'], 'GitHub', f'Deployment {deployment["id"]} requested for {deployment.get("environment", "?")}', 4)
    except Exception:
        errors.append('GitHub deploy evidence unavailable')

    suspicious = max((entry for entry in changes if entry.score > 1), key=lambda entry: (entry.score, entry.at), default=None)
    timeline = [f'- {c.at.isoformat()} [{c.source}] {c.detail}' + (' ← candidate change (not proof)' if c is suspicious else '')
                for c in sorted(changes, key=lambda c: c.at)[-100:]]
    return '\n'.join([f'Change evidence for {namespace}/{workload} since {since.isoformat()}',
                      *(timeline or ['No timestamped change evidence found.']),
                      *(['Incomplete evidence: ' + '; '.join(errors)] if errors else [])])
