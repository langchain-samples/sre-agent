"""Negotiate raw Kubernetes JSON without enabling a full-object fallback."""
import json

from kubernetes.client.exceptions import ApiException


def get_json(api_client, path, *, accept='application/json', query=(), timeout=5):
    headers = {'Accept': accept}
    if hasattr(api_client, 'param_serialize'):
        # Kubernetes client 37+ splits URL/auth serialization and raw transport.
        method, url, headers, body, post = api_client.param_serialize(
            'GET', path, query_params=list(query), header_params=headers, auth_settings=['BearerToken'],
        )
        response = api_client.call_api(method, url, headers, body, post, _request_timeout=timeout)
        if not 200 <= response.status < 300:
            raise ApiException(status=response.status)
        return json.loads(response.read())

    # Earlier supported clients serialize and authenticate within call_api.
    response = api_client.call_api(
        path, 'GET', header_params=headers, auth_settings=['BearerToken'],
        query_params=list(query), _return_http_data_only=True,
        _preload_content=False, _request_timeout=timeout,
    )
    try:
        return json.loads(response.data)
    finally:
        if hasattr(response, 'release_conn'):
            response.release_conn()
