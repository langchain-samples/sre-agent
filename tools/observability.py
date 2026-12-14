"""Bounded Prometheus reads and multi-window SLO evaluation."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path

import httpx
import yaml
from langchain_core.tools import tool

# Each long and short window must breach, so recovered incidents stop paging.
_WINDOWS = (('page', '1h', '5m', 14.4), ('page', '6h', '30m', 6), ('ticket', '3d', '6h', 1))


def _request(endpoint, params):
    url = os.getenv('PROMETHEUS_URL', '').rstrip('/')
    if not url:
        raise ValueError('Prometheus not configured')
    headers = {}
    if token := os.getenv('PROMETHEUS_TOKEN'):
        headers['Authorization'] = f'Bearer {token}'
    with httpx.Client(timeout=5, headers=headers) as client:
        # POST is a read-only Prometheus query API; metrics may exceed proxy URL limits.
        with client.stream('POST', f'{url}/api/v1/{endpoint}', data=params) as response:
            response.raise_for_status()
            raw = bytearray()
            for chunk in response.iter_bytes():
                raw.extend(chunk)
                if len(raw) > 1_000_000:
                    raise ValueError('Prometheus response exceeded limit')
    data = json.loads(raw)
    if data.get('status') != 'success':
        raise ValueError('Prometheus reported query error')
    return data['data']['result']


def range_query(promql, minutes, end=None):
    end = end or datetime.now(timezone.utc).timestamp()
    seconds = 60 * max(1, min(minutes, 1440))
    return _request('query_range', {'query': promql, 'start': end - seconds, 'end': end,
                                    'step': max(15, math.ceil(seconds / 240))})


@tool
def prom_query(promql: str, minutes: int = 30, end_at: str = "") -> str:
    """Run bounded range PromQL (1–1440 minutes); end_at is optional ISO-8601 for historical comparisons."""
    if not os.getenv('PROMETHEUS_URL'):
        return 'Prometheus disabled: PROMETHEUS_URL is unset.'
    if not promql.strip() or len(promql) > 4000:
        return 'Error: expected a nonempty PromQL query of at most 4000 characters.'
    try:
        end = None
        if end_at:
            from integrations.alerts import timestamp
            end = timestamp(end_at).timestamp()
            now = datetime.now(timezone.utc).timestamp()
            if not now - 7 * 86400 <= end <= now:
                return 'Error: end_at must be in the previous seven days.'
        data = range_query(promql, minutes, end=end)
        output = json.dumps({'series': data[:12], 'omitted_series': max(0, len(data) - 12)})
        if len(output) > 35_000:
            return 'Error: result too large; narrow the selector or time range.'
        return output
    except Exception:
        return 'Prometheus query failed or returned oversized/unavailable data.'


@dataclass(frozen=True)
class Burn:
    service: str
    namespace: str
    level: str
    detail: str


def _slo_config():
    path = os.getenv('SLO_CONFIG_PATH')
    if not path or not os.getenv('PROMETHEUS_URL'):
        return {}
    with Path(path).open() as stream:
        return yaml.safe_load(stream).get('services', {})


def evaluate_burn(service, definition):
    budget = 1 - float(definition['objective'])
    query = definition['error_ratio_query']
    if not 0 < budget < 1 or '{window}' not in query or len(query) > 3900:
        raise ValueError('Invalid SLO objective or error-ratio query')
    rates = {}
    now = datetime.now(timezone.utc).timestamp()
    for level, long, short, threshold in _WINDOWS:
        for window in (long, short):
            if window not in rates:
                result = _request('query', {'query': query.replace('{window}', window), 'time': now})
                # An unaggregated query can hide impact. Require one finite ratio.
                ratio = float(result[0]['value'][1]) if len(result) == 1 else float('nan')
                rates[window] = ratio / budget if 0 <= ratio <= 1 else None
        if all(rates[w] is not None and rates[w] >= threshold - 1e-9 for w in (long, short)):
            return Burn(service, definition.get('namespace', ''), level,
                        f'{long}: {rates[long]:.1f}×; {short}: {rates[short]:.1f}× (threshold {threshold}×)')
    detail = 'Insufficient metric data for all windows.' if any(x is None for x in rates.values()) else 'No paired windows breached.'
    return Burn(service, definition.get('namespace', ''), 'unknown' if any(x is None for x in rates.values()) else 'ok', detail)


def scheduled_burns():
    try:
        services = _slo_config()
        names = list(services)[:8]
    except Exception:
        return ['Invalid SLO configuration.']
    results = []
    for service in names:
        try:
            results.append(evaluate_burn(service, services[service]))
        except Exception:
            results.append(f'{service}: SLO data unavailable.')
    return results


@tool
def slo_burn_rate(service: str) -> str:
    """Evaluate paired short/long error-budget burn windows for a configured service."""
    try:
        config = _slo_config()
        if service not in config:
            return 'Service not configured for SLO evaluation (requires SLO_CONFIG_PATH and PROMETHEUS_URL).'
        burn = evaluate_burn(service, config[service])
        return f'{burn.service}: {burn.level} — {burn.detail}'
    except Exception:
        return 'SLO evaluation failed: check the service definition and Prometheus availability.'
