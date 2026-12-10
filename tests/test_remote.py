import asyncio
import io
import json
import time
import zipfile

import httpx

from mcp.shared.auth import OAuthClientInformationFull

from starlette.requests import Request

from orbits_mcp.client import OrbitsClient
from orbits_mcp.remote import OrbitsOAuthProvider


def provider(secret: str = "s3cret") -> OrbitsOAuthProvider:
    return OrbitsOAuthProvider(base_url="https://mcp.test", api_url="https://api.test/api/v1", secret=secret)


def registered(p: OrbitsOAuthProvider, auth_method: str) -> OAuthClientInformationFull:
    info = OAuthClientInformationFull(
        client_id="random-uuid", client_secret=None if auth_method == "none" else "random-secret",
        client_name="Claude Code", redirect_uris=["http://localhost:5555/callback"], token_endpoint_auth_method=auth_method,
    )
    asyncio.run(p.register_client(info))
    return info


def test_client_ids_are_self_contained_signed_and_survive_restarts():
    info = registered(provider(), "none")
    again = asyncio.run(provider().get_client(info.client_id))  # otra instancia = reinicio del pod
    assert again.client_name == "Claude Code"
    assert [str(u) for u in again.redirect_uris] == ["http://localhost:5555/callback"]
    assert again.client_secret is None


def test_tampered_or_foreign_client_ids_are_rejected():
    info = registered(provider(), "none")
    payload, _, sig = info.client_id.partition(".")
    assert asyncio.run(provider().get_client(payload + "x." + sig)) is None
    assert asyncio.run(provider(secret="otro").get_client(info.client_id)) is None


def test_confidential_client_secret_is_derived_not_embedded_in_id():
    p = provider()
    info = registered(p, "client_secret_post")
    assert info.client_secret not in ("random-secret", None)
    assert info.client_secret not in info.client_id
    assert asyncio.run(p.get_client(info.client_id)).client_secret == info.client_secret


def _bundle(name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("test.json", json.dumps({"name": name}))
        z.writestr("images/q1.png", b"png")
    return buf.getvalue()


def _download(p: OrbitsOAuthProvider, url: str):
    async def run():
        query = url.split("?", 1)[1].encode()
        resp = await p.download(Request({"type": "http", "method": "GET", "path": "/mcp-export", "query_string": query, "headers": []}))
        body = b"".join([c async for c in resp.body_iterator]) if hasattr(resp, "body_iterator") else resp.body
        return resp.status_code, body
    return asyncio.run(run())


def _api(p: OrbitsOAuthProvider, export_status: int = 200) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/auth/token"):
            return httpx.Response(200, json={"token": "h.e30.s", "expiresIn": 3600})
        if req.url.path.endswith("/tests"):
            assert req.url.params["courseId"] == "71"
            return httpx.Response(200, json={"total": 2, "tests": [{"edutestId": 251, "published": True}, {"edutestId": 252, "published": False}]})
        test_id = req.url.path.split("/")[-2]
        if export_status != 200:
            return httpx.Response(export_status, json={"message": "sin permiso"})
        return httpx.Response(200, content=_bundle(test_id), headers={"content-disposition": 'attachment; filename="mismo-nombre.zip"'})

    p.clients["orb_x"] = OrbitsClient(url="https://api.test/api/v1", pat="orb_x", transport=httpx.MockTransport(handler))


def test_course_download_link_streams_every_test_bundle_intact():
    p = provider()
    _api(p)
    status, body = _download(p, p.new_download("orb_x", 71))
    assert status == 200
    with zipfile.ZipFile(io.BytesIO(body)) as outer:
        # Mismo nombre en ambos tests: el id los separa; el no publicado también viaja.
        assert outer.namelist() == ["251-mismo-nombre.zip", "252-mismo-nombre.zip"]
        with zipfile.ZipFile(io.BytesIO(outer.read("252-mismo-nombre.zip"))) as inner:
            assert json.loads(inner.read("test.json")) == {"name": "252"} and inner.read("images/q1.png") == b"png"


def test_course_download_rejects_unknown_or_expired_links_and_reports_api_errors():
    p = provider()
    _api(p, export_status=403)
    url = p.new_download("orb_x", 71)
    assert _download(p, url)[0] == 403
    assert _download(p, url.replace("token=", "token=x"))[0] == 404
    token = url.split("token=")[1]
    p.downloads[token] = (*p.downloads[token][:2], time.time() - 1)
    assert _download(p, url)[0] == 404
