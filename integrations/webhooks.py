"""Authenticated ingestion with bounded process-local alert lifecycle state."""
import hmac
from ipaddress import ip_address
import json
import logging
import os
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from types import ModuleType
from typing import Callable
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from . import alertmanager, datadog, pagerduty
from .alerts import Alert, investigation_prompt

log = logging.getLogger(__name__)
_SOURCES: dict[str, ModuleType] = {'alertmanager': alertmanager, 'datadog': datadog, 'pagerduty': pagerduty}
_MAX_BODY = 128 * 1024


def _verify(source, request, raw):
    secret = os.getenv(f'{source.upper()}_WEBHOOK_SECRET', '').encode()
    if not secret:
        if os.getenv('ALLOW_UNSIGNED_ALERT_WEBHOOKS') != 'true' or not request.client:
            return False
        try:
            return ip_address(request.client.host).is_loopback
        except ValueError:
            return False
    if source == 'pagerduty':
        expected = b'v1=' + hmac.digest(secret, raw, 'sha256').hex().encode()
        return any(hmac.compare_digest(expected, value.strip().encode())
                   for header in request.headers.getlist('x-pagerduty-signature')
                   for value in header.split(','))
    return hmac.compare_digest(b'Bearer ' + secret, request.headers.get('authorization', '').encode())


@dataclass
class _State:
    alert: Alert
    active: bool
    busy: bool = False
    thread: str | None = None


def build_webhook_router(investigate: Callable[[Alert], str], get_notifier: Callable):
    router = APIRouter(prefix='/webhooks')
    states: OrderedDict[str, _State] = OrderedDict()
    lock = Lock()
    in_flight = 0

    def deliver(alert, state, thread=None):
        nonlocal in_flight
        notifier = None
        try:
            notifier = get_notifier()
            if alert.status == 'resolved':
                if notifier and thread:
                    notifier.send_alert_thread('Alert resolved by source.', thread)
                return
            if notifier and notifier.enabled:
                opener = f'{alert.source} {alert.severity} alert · {alert.namespace or "unknown namespace"}/{alert.workload or "unspecified workload"}'
                if alert.links:
                    opener += '\n' + '\n'.join(alert.links.values())
                thread = notifier.send_alert_thread(opener)
            try:
                result = investigate(alert) if alert.namespace else 'Skipped investigation: no Kubernetes namespace in alert.'
            except Exception:
                log.warning('Alert investigation failed for %s', alert.fingerprint)
                result = 'Alert investigation failed; check the agent logs.'
            if notifier and thread:
                notifier.send_alert_thread(result or 'No investigation result returned.', thread)
        except Exception:
            log.warning('Alert notification failed for %s', alert.fingerprint)
        finally:
            if alert.status == 'firing':
                with lock:
                    state.thread = thread
                    state.busy = False
                    closed = not state.active
                    in_flight -= 1
                if closed and thread and notifier:
                    try:
                        notifier.send_alert_thread('Alert resolved by source.', thread)
                    except Exception:
                        log.warning('Alert closure notification failed for %s', alert.fingerprint)

    def handler(source):
        async def handle(request: Request, background: BackgroundTasks):
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > _MAX_BODY:
                    raise HTTPException(413, 'Alert payload too large')
                raw.extend(chunk)
            if not _verify(source, request, bytes(raw)):
                raise HTTPException(401, 'Webhook signature missing or invalid')
            try:
                alerts = _SOURCES[source].parse(json.loads(raw))
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
                raise HTTPException(400, 'Invalid alert payload') from None
            if len(alerts) > 64:
                raise HTTPException(413, 'Too many alerts in one webhook')
            accepted = submit(alerts, background)
            return {'accepted': accepted}
        return handle

    def submit(alerts, background):
        nonlocal in_flight
        accepted = 0
        with lock:
            new = {a.fingerprint for a in alerts if a.status == 'firing' and not (
                (s := states.get(a.fingerprint)) and (s.busy or s.active or a.started_at <= s.alert.started_at)
            )}
            if new and in_flight + len(new) > 64:
                raise HTTPException(503, 'Investigation queue full')
            for alert in alerts:
                key = alert.fingerprint
                state = states.get(key)
                if alert.status == 'resolved':
                    if state and state.active and alert.started_at >= state.alert.started_at:
                        state.active = False
                        state.alert = alert
                        if not state.busy and state.thread:
                            background.add_task(deliver, alert, state, state.thread)
                    if not state:
                        states[key] = _State(alert, False)
                elif alert.status == 'firing' and key in new and (state is None or (
                    not state.busy and not state.active and alert.started_at > state.alert.started_at
                )):
                    state = states[key] = _State(alert, True, busy=True)
                    states.move_to_end(key)
                    in_flight += 1
                    accepted += 1
                    background.add_task(deliver, alert, state)
            while len(states) > 4096:
                evict = next((key for key, entry in states.items() if not entry.active and not entry.busy), None)
                if evict is None:
                    evict = next(key for key, entry in states.items() if not entry.busy)
                states.pop(evict)
        return accepted

    for source in _SOURCES:
        router.add_api_route(f'/{source}', handler(source), methods=['POST'], status_code=202,
                             name=f'{source}_webhook')
    return router


def _alert_invoke_config(alert):
    from config import make_agent_config

    config = make_agent_config(str(uuid4()))
    config['metadata'] = {'trigger': 'alert', 'source': alert.source,
                          'cluster': os.getenv('CLUSTER_NAME') or 'default',
                          'namespace': alert.namespace, 'fingerprint': alert.fingerprint}
    return config


def mount_alert_webhooks(app, get_agent, get_notifier, get_db):
    """Attach production handlers. Unattended alert runs are never resumed."""
    from .incidents import set_incident_db
    from response_text import response_text

    def investigate(alert):
        agent = get_agent()
        if agent is None:
            return 'Agent unavailable; investigation not run.'
        config = _alert_invoke_config(alert)
        result = agent.invoke({'messages': [{'role': 'user', 'content': investigation_prompt(alert)}]}, config=config)
        if result.get('__interrupt__'):
            return 'Investigation halted at a change request. No approval was granted.'
        messages = result.get('messages') or []
        return response_text(messages[-1]) if messages else ''

    set_incident_db(get_db)
    app.include_router(build_webhook_router(investigate, get_notifier))
