"""Notification-time root-cause grouping and expiring silences."""
from collections import defaultdict
from monitor_state import _slug
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import re

from integrations.alerts import timestamp
from monitor_state import ReportDiff, SEVERITY_RANK, parse_fingerprint
from routing import read_config


@dataclass(frozen=True)
class FindingGroup:
    cause: str
    children: tuple


def pod_context(pod):
    spec = getattr(pod, 'spec', None)
    metadata = pod.metadata
    controller = next((r for r in (getattr(metadata, 'owner_references', None) or []) if r.controller), None)
    failing_images = []
    for status in (getattr(pod.status, 'container_statuses', None) or []) + (getattr(pod.status, 'init_container_statuses', None) or []):
        waiting = getattr(status.state, 'waiting', None)
        if waiting and waiting.reason in ('ImagePullBackOff', 'ErrImagePull', 'InvalidImageName'):
            image = status.image or ''
            host, separator, _ = image.partition('/')
            if image:
                failing_images.append(host if separator and ('.' in host or ':' in host or host == 'localhost') else 'docker.io')
    pvcs = tuple(v.persistent_volume_claim.claim_name for v in getattr(spec, 'volumes', None) or []
                 if v.persistent_volume_claim)
    return {'node': getattr(spec, 'node_name', None),
            'controller': f'{controller.kind}/{controller.name}' if controller else None,
            'registry': failing_images[0] if len(set(failing_images)) == 1 else None, 'pvcs': pvcs}


def _cause(finding, pod, troubled_nodes, troubled_pvcs):
    namespace, name, kind = finding.namespace, finding.resource_name, finding.kind.lower()
    reason = re.sub('[^a-z]', '', finding.reason.lower())
    if kind == 'node' and name in troubled_nodes:
        return f'Node/{name}'
    if kind in ('pvc', 'persistentvolumeclaim'):
        return f'{namespace}/PVC/{name}'
    if kind != 'pod':
        return None
    if 'imagepull' in reason and pod.get('registry'):
        return f'Registry/{pod["registry"]}'
    if pod.get('node') in troubled_nodes and reason in ('pending', 'notready', 'evicted', 'nodenotready', 'failedscheduling'):
        return f'Node/{pod["node"]}'
    if any(token in reason for token in ('mount', 'pvc', 'volume')):
        candidate = [p for p in pod.get('pvcs', ()) if (namespace, p) in troubled_pvcs]
        if len(candidate) == 1:
            return f'{namespace}/PVC/{candidate[0]}'
    if pod.get('controller') and reason:
        return f'{namespace}/{pod["controller"]} · {finding.reason}'
    return None


def group_findings(findings, pods):
    """Collapse only explicit evidence. Keep independent failures separate."""
    buckets = defaultdict(list)
    nodes = {f.resource_name for f in findings if f.kind.lower() == 'node' and f.severity != 'info'}
    pvcs = {(f.namespace, f.resource_name) for f in findings if f.kind.lower() in ('pvc', 'persistentvolumeclaim')}
    for index, finding in enumerate(findings):
        pod = pods.get((finding.namespace, finding.resource_name), {})
        cause = _cause(finding, pod, nodes, pvcs)
        buckets[cause or index].append(finding)
    return [FindingGroup(str(cause), tuple(sorted(items, key=lambda f: -SEVERITY_RANK[f.severity])))
            for cause, items in buckets.items()]


def load_silences():
    silences = read_config('MONITOR_SILENCES_PATH').get('silences', [])
    return silences if isinstance(silences, list) else []


def silenced(silences, *, namespace='', kind='', resource_name='', reason='', severity='', now=None):
    now = now or datetime.now(timezone.utc)
    fields = {'namespace': namespace, 'kind': kind, 'resource_name': resource_name, 'reason': reason, 'severity': severity}
    for silence in silences:
        try:
            match = silence['match']
            expires = silence['expires_at']
            if not expires or timestamp(expires) <= now or (silence.get('starts_at') and timestamp(silence['starts_at']) > now):
                continue
            def matches(k, pattern):
                if k not in fields or not isinstance(pattern, str):
                    return False
                value = fields[k]
                if k == 'reason':
                    return fnmatchcase(_slug(value), pattern.lower())
                if k == 'kind':
                    return fnmatchcase(value.lower(), pattern.lower())
                return fnmatchcase(value, pattern)
            if match and all(matches(k, p) for k, p in match.items()):
                return True
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            continue
    return False


def filtered_diff(diff, silences, now):
    """Mute delivery only, leaving the stored child deltas and history intact."""
    def active(items):
        return [d for d in items if not silenced(silences, now=now, **{
            k: getattr(d.finding, k, '') for k in ('namespace', 'kind', 'resource_name', 'reason', 'severity')
        })]
    def resolved(items):
        result = []
        for r in items:
            ns, kind, name = parse_fingerprint(r.fingerprint) or (r.namespace, '', '')
            # Stored fingerprints contain only the canonical lowercase reason.
            reason = r.fingerprint.partition(':')[2]
            if not silenced(silences, namespace=ns, kind=kind, resource_name=name, reason=reason, severity=r.severity, now=now):
                result.append(r)
        return result
    return replace(diff, new=active(diff.new), escalated=active(diff.escalated),
                   ongoing=active(diff.ongoing), resolved=resolved(diff.resolved))


def split_diff(diff, channel_for):
    channels = defaultdict(ReportDiff)
    for bucket in ('new', 'escalated', 'ongoing', 'resolved'):
        for entry in getattr(diff, bucket):
            getattr(channels[channel_for(entry)], bucket).append(entry)
    return channels
