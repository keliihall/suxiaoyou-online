"""The engine callback exception never bypasses cloud cookie/tenant ownership."""

from tests.test_cloud.test_runtime_gateway import gateway  # noqa: F401


async def test_browser_callback_still_needs_cloud_cookie_and_routes_to_its_owner(gateway):
    _, clients, owners, received = gateway
    path = "/api/connectors/oauth/callback?code=test-code&state=test-state"
    response = await clients["anonymous"].get(path)
    assert response.status_code == 401
    assert not received

    for name in ("alice", "bob"):
        response = await clients[name].get(path)
        assert response.status_code == 200
        assert response.json()["engine"] == owners[name] + ".internal"
        outgoing = received[-1]
        assert outgoing.url.path == "/api/connectors/oauth/callback"
        assert outgoing.url.params["state"] == "test-state"
        assert outgoing.headers["authorization"] == "Bearer private-engine-" + owners[name]
        assert "cookie" not in outgoing.headers
