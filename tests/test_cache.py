import math

import httpx2
import pytest

from rooster._cache import _set_cache_headers, cached_graphql_client


@pytest.mark.parametrize(
    ("body", "cacheable"),
    [
        (b'{"data": {}}', True),
        (b'{"errors": [{"message": "Unavailable"}]}', False),
        (b"<html>Unavailable</html>", False),
        (b"[]", False),
    ],
)
def test_graphql_cache_rejects_invalid_responses(body, cacheable):
    response = httpx2.Response(
        200, headers={"Cache-Control": "max-age=3600"}, content=body
    )
    _set_cache_headers(response)
    assert response.headers["Cache-Control"] == (
        "max-age=3600" if cacheable else "no-store"
    )


@pytest.mark.parametrize("cache_enabled", [True, False])
def test_cached_graphql_requests_retain_finite_transport_timeouts(
    monkeypatch, tmp_path, cache_enabled
):
    monkeypatch.chdir(tmp_path)
    if cache_enabled:
        monkeypatch.delenv("ROOSTER_NO_CACHE", raising=False)
    else:
        monkeypatch.setenv("ROOSTER_NO_CACHE", "1")
    requests = []

    def handle(request):
        requests.append(request)
        return httpx2.Response(200, json={"data": {"viewer": {"login": "author"}}})

    monkeypatch.setattr(httpx2, "HTTPTransport", lambda: httpx2.MockTransport(handle))
    with cached_graphql_client() as client:
        response = client.post(
            "https://api.github.com/graphql", json={"query": "{viewer{login}}"}
        )
        assert response.status_code == 200

    timeout = requests[0].extensions["timeout"]
    assert set(timeout) == {"connect", "read", "write", "pool"}
    assert all(
        value is not None and math.isfinite(value) and value > 0
        for value in timeout.values()
    )
