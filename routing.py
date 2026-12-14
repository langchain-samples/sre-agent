"""Resolve owners from Kubernetes metadata before assigning Slack destinations."""
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path

import yaml

log = logging.getLogger(__name__)


def read_config(env):
    path = os.getenv(env)
    if not path:
        return {}
    try:
        with Path(path).open() as stream:
            config = yaml.safe_load(stream)
        return config if isinstance(config, dict) else {}
    except (OSError, yaml.YAMLError):
        log.warning('Could not load %s', env)
        return {}


def owner(metadata):
    labels = getattr(metadata, 'labels', None) or {}
    annotations = getattr(metadata, 'annotations', None) or {}
    for key in ('team', 'app.kubernetes.io/part-of', 'owner'):
        if team := labels.get(key) or annotations.get(key):
            return team
    return ''


@dataclass
class TeamRouting:
    namespaces: dict = field(default_factory=dict)
    teams: dict = field(default_factory=dict)

    @classmethod
    def load(cls):
        config = read_config('TEAM_ROUTING_PATH')
        return cls(*(config.get(key) if isinstance(config.get(key), dict) else {} for key in ('namespaces', 'teams')))

    def channel(self, namespace, workload_owner=None):
        team = workload_owner or self.namespaces.get(namespace)
        if not isinstance(team, str):
            return None
        channel = self.teams.get(team)
        return channel if isinstance(channel, str) and channel else None


def send_team_reports(notifier, db, report, diff, data, *, digest_due, notify_resolved):
    """Deliver per-channel views. Never forward a cluster-wide model summary to a team."""
    from grouping import group_findings, split_diff
    from monitor_state import SEVERITY_RANK, normalize_resource_name, parse_fingerprint
    from schemas import HealthReport

    routing = TeamRouting.load()
    pods = {(p['namespace'], p['name']): p for p in data.get('pods', [])}
    deployments = {(d['namespace'], d['name']): d for d in data.get('deployments', [])}
    pod_owners = {(ns, normalize_resource_name('pod', name)): item.get('owner')
                  for (ns, name), item in pods.items() if item.get('owner')}

    def channel_for(entry):
        f = getattr(entry, 'finding', None)
        ns, kind, name = ((f.namespace, f.kind.lower(), f.resource_name) if f else
                          (parse_fingerprint(entry.fingerprint) or (entry.namespace, '', '')))
        team = None
        if kind == 'pod':
            pod_name = normalize_resource_name(kind, name)
            team = (pods.get((ns, name), {}).get('owner') or pod_owners.get((ns, pod_name))
                    or deployments.get((ns, pod_name), {}).get('owner'))
        elif kind == 'deployment':
            team = deployments.get((ns, name), {}).get('owner')
        return routing.channel(ns, team)

    partitions = split_diff(diff, channel_for)
    if not partitions:
        partitions[None] = diff
    for channel, view in partitions.items():
        if db.available and not (digest_due or view.should_notify(notify_resolved)):
            continue
        findings = [d.finding for d in view.active]
        groups = [g for g in group_findings(findings, pods) if len(g.children) > 1]
        # Even the default bucket must not include the other teams' data.
        scoped = bool(routing.teams) or len(findings) != len(report.findings)
        displayed = HealthReport(
            findings=findings, summary=f'{os.getenv("CLUSTER_NAME") or "default"}: {view.summary_line()}.',
            overall_severity=max((f.severity for f in findings), key=SEVERITY_RANK.get, default='ok'),
        ) if scoped else report
        report_id = db.save_report([d.fingerprint for d in view.active])
        notifier.send_structured_report(
            displayed, source='scheduled digest' if digest_due and not view.should_notify(notify_resolved) else 'scheduled',
            diff=view if db.available else None, report_id=report_id,
            **({'channel': channel} if channel else {}), **({'finding_groups': groups} if groups else {}),
        )
