import asyncio
import base64
import json

import httpx
import pytest
from fastmcp.exceptions import ToolError

from orbits_mcp import admin, content, server
from orbits_mcp.client import OrbitsClient

URL = "http://orbits.test/api/v1"


def jwt(role: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"sub": 3, "role": role}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/auth/token"):
            return httpx.Response(200, json={"token": jwt("ADMIN"), "expiresIn": 3600})
        seen.append((req.method, req.url.host, req.url.path.removeprefix("/api/v1"), dict(req.url.params), req.content))
        if req.method == "GET" and req.url.path.endswith("/test/5"):
            return httpx.Response(200, json={"edutestId": 5, "edutestName": "T1.1", "courseId": 71})
        if req.url.path.endswith("/document/request-upload-link"):
            return httpx.Response(200, json={"url": "https://s3.test/doc?sig=1"})
        return httpx.Response(204) if req.method in ("DELETE", "PUT") else httpx.Response(200, json={})

    monkeypatch.setattr(server, "_api", OrbitsClient(url=URL, pat="orb_test", transport=httpx.MockTransport(handler)))
    return seen


def run(coro):
    return asyncio.run(coro)


def test_delete_test_writes_nothing_until_confirmed(calls):
    res = run(content.delete_test(5, ctx=None))
    assert res["status"] == "confirmation_required" and "T1.1" in res["summary"]
    assert [c[0] for c in calls] == ["GET"]
    run(content.delete_test(5, confirm_token=res["confirmToken"], ctx=None))
    assert calls[-1][:3] == ("DELETE", "orbits.test", "/test/5")


def test_update_test_sends_explicit_null_only_to_remove_the_edubits_cap(calls):
    run(content.update_test(5, fixed_order=True))
    assert json.loads(calls[-1][4]) == {"fixedOrder": True}
    run(content.update_test(5, remove_max_edubits_per_student=True))
    assert json.loads(calls[-1][4]) == {"maxEdubitsPerStudent": None}
    with pytest.raises(ToolError):
        run(content.update_test(5))


def test_upload_document_registers_on_the_course_and_uploads_from_the_server(calls):
    pdf = b"%PDF-1.4 fake"
    run(content.upload_document(base64.b64encode(pdf).decode(), "pauta.pdf", course_id=71))
    (_, _, path, _, body), (method, host, _, _, sent) = calls
    assert path == "/document/request-upload-link"
    assert json.loads(body) == {"filename": "pauta.pdf", "contentLenght": len(pdf), "isPublic": False, "toAssociateWith": {"Course": 71}}
    assert (method, host, sent) == ("PUT", "s3.test", pdf)
    with pytest.raises(ToolError):
        run(content.upload_document("eA==", "x.pdf", course_id=71, topic_id=2))


def test_smtp_confirmation_is_bound_to_the_password_without_leaking_it(calls):
    args = dict(host="smtp.x.cl", port=587, username="u", from_email="no@x.cl", from_name="Orbits", use_tls=True)
    res = run(admin.update_smtp_settings(**args, password="secreta1", ctx=None))
    assert "secreta1" not in json.dumps(res)
    with pytest.raises(ToolError, match="confirm_token inválido"):
        run(admin.update_smtp_settings(**args, password="otra", confirm_token=res["confirmToken"], ctx=None))
    run(admin.update_smtp_settings(**args, password="secreta1", confirm_token=res["confirmToken"], ctx=None))
    assert json.loads(calls[-1][4])["password"] == "secreta1"
