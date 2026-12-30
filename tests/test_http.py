import pytest

from crm_reconcile.http import Http, HttpError
from fake_server import FakeServer, queue


@pytest.fixture
def serve():
    servers = []

    def start(handler):
        servers.append(FakeServer(handler))
        return servers[-1]

    yield start
    for s in servers:
        s.close()


def client(server):
    waits = []
    return Http(server.url, {"Authorization": "Bearer t"}, sleep=waits.append), waits


def test_rate_limit_waits_as_long_as_retry_after_says_then_returns_the_body(serve):
    server = serve(queue((429, {"Retry-After": "7"}, {"error": "slow down"}), (200, {}, {"id": "1"})))
    http, waits = client(server)
    assert http.request("POST", "/x", json={"a": 1}) == {"id": "1"}
    assert waits == [7.0]
    assert [r["body"] for r in server.requests] == [{"a": 1}, {"a": 1}]
    assert server.requests[0]["headers"]["Authorization"] == "Bearer t"


def test_server_errors_are_retried_with_growing_backoff(serve):
    server = serve(queue((503, {}, None), (502, {}, None), (200, {}, [1, 2])))
    http, waits = client(server)
    assert http.request("GET", "/x") == [1, 2]
    assert waits == [1.0, 2.0]


def test_a_client_error_raises_at_once_with_status_and_body(serve):
    server = serve(queue((400, {}, [{"errorCode": "INVALID_FIELD"}])))
    http, waits = client(server)
    with pytest.raises(HttpError) as e:
        http.request("PATCH", "/x", json={})
    assert e.value.status == 400 and "INVALID_FIELD" in str(e.value)
    assert waits == [] and len(server.requests) == 1


def test_gives_up_after_max_tries(serve):
    server = serve(lambda m, p, b: (500, {}, None))
    http, _ = client(server)
    with pytest.raises(HttpError, match="gave up"):
        http.request("GET", "/x")
    assert len(server.requests) == 5


def test_an_empty_success_body_returns_none(serve):
    server = serve(queue((204, {}, None)))
    http, _ = client(server)
    assert http.request("DELETE", "/x") is None


def test_a_client_error_keeps_the_full_body_parsed(serve):
    detail = [{"errorCode": "DUPLICATES_DETECTED", "message": "x" * 900}]
    server = serve(queue((400, {}, detail)))
    http, _ = client(server)
    with pytest.raises(HttpError) as e:
        http.request("POST", "/x", json={})
    assert e.value.body == detail
