"""路演视频 API 回归测试（浏览器直传 COS 版本）。

测试只把 COS SDK 替换成内存 fake：视频字节不会经过 FastAPI，播放接口也只返回
COS 临时签名 URL，不验证或实现服务端视频流。
"""

from __future__ import annotations

import struct
from contextlib import contextmanager
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from qcloud_cos.cos_exception import CosServiceError

from app.api import roadshow
from app.config import CosConfig, get_config
from app.main import create_app


MANAGE = {"X-Roadshow-Manage": "1"}
BASE_URL = "http://127.0.0.1:8600"


class _FakeCos:
    """实现路演 API 用到的预签名、直传和 head_object 最小接口。"""

    def __init__(self):
        self.objects: dict[tuple[str, str], dict] = {}
        self.presign_calls: list[dict] = []
        self.head_calls: list[dict] = []
        self._presigned: dict[str, tuple[str, str]] = {}

    def get_presigned_url(self, *, Method, Bucket, Key, Expired, Headers=None, **kwargs):
        call = {"Method": Method, "Bucket": Bucket, "Key": Key, "Expired": Expired,
                "Headers": Headers or {}, **kwargs}
        self.presign_calls.append(call)
        token = f"https://{Bucket}.cos.ap-shanghai.myqcloud.com/{Key}?signed={len(self.presign_calls)}"
        self._presigned[token] = (Bucket, Key)
        return token

    def direct_put(self, upload_url: str, headers: dict, body: bytes):
        """模拟浏览器对 upload_url 的 PUT；不经过 FastAPI。"""
        bucket, key = self._presigned[upload_url]
        content_type = headers.get("Content-Type") or headers.get("content-type") or ""
        self.objects[(bucket, key)] = {"body": bytes(body), "ContentLength": len(body),
                                       "ContentType": content_type}

    def head_object(self, *, Bucket, Key, **kwargs):
        self.head_calls.append({"Bucket": Bucket, "Key": Key, **kwargs})
        obj = self.objects.get((Bucket, Key))
        if obj is None:
            raise CosServiceError("HEAD", "", 404)
        # qcloud_cos 的真实 head_object 使用带连字符的 HTTP 头字段。
        return {"Content-Length": str(obj["ContentLength"]), "Content-Type": obj["ContentType"]}

    def tamper_head(self, upload_url: str, *, size=None, content_type=None):
        bucket, key = self._presigned[upload_url]
        obj = self.objects[(bucket, key)]
        if size is not None:
            obj["ContentLength"] = size
        if content_type is not None:
            obj["ContentType"] = content_type


def _cos_config(*, secret_id="test", secret_key="test", max_bytes=1 << 30):
    return CosConfig(bucket="demo-1234567890", region="ap-shanghai", secret_id=secret_id,
                     secret_key=secret_key, max_bytes=max_bytes)


@contextmanager
def _client(*, client_addr=("127.0.0.1", 1234)):
    with TestClient(create_app(), base_url=BASE_URL, client=client_addr) as client:
        yield client


@pytest.fixture
def fake_cos(monkeypatch):
    fake = _FakeCos()
    monkeypatch.setattr(get_config(), "cos", _cos_config(), raising=False)
    monkeypatch.setattr(roadshow, "cos_client", lambda *_args, **_kwargs: fake)
    return fake


@pytest.fixture
def client(session, fake_cos):
    # session 确保使用现有内存样例库；路演数据不应依赖客户样例。
    with _client() as c:
        yield c


def _mp4(extra: bytes = b"") -> bytes:
    # box length + ftypisom，满足最小 MP4 头校验。
    return struct.pack(">I", 16) + b"ftypisom" + b"\x00" * 4 + extra


def _webm(extra: bytes = b"") -> bytes:
    return b"\x1a\x45\xdf\xa3\x42\x82\x84webm" + extra


def _request_upload(client, name: str, size: int, headers=None):
    return client.post("/api/roadshow/uploads", headers=headers or MANAGE,
                       json={"name": name, "size": size})


def _direct_upload(fake: _FakeCos, reservation: dict, body: bytes, *, content_type=None):
    headers = dict(reservation.get("headers") or {})
    if content_type is not None:
        headers["Content-Type"] = content_type
    fake.direct_put(reservation["upload_url"], headers, body)


def _assert_video_shape(video: dict, *, name: str, size: int):
    assert set(video) == {"id", "name", "size", "created_at", "published", "cos_url"}
    assert isinstance(video["id"], str) and video["id"]
    assert video["name"] == name
    assert video["size"] == size
    assert video["published"] is False
    datetime.fromisoformat(video["created_at"].replace("Z", "+00:00"))
    assert video["cos_url"] == f"https://demo-1234567890.cos.ap-shanghai.myqcloud.com/roadshow/{video['id']}.mp4"


def test_public_catalog_only_published_and_management_list_requires_header(client, fake_cos):
    assert client.get("/api/roadshow/videos").status_code == 403

    body = _mp4(b"A")
    reservation = _request_upload(client, "intro.mp4", len(body)).json()
    assert set(reservation) == {"id", "upload_url", "headers"}
    assert isinstance(reservation["id"], str) and reservation["id"]
    assert isinstance(reservation["upload_url"], str) and reservation["upload_url"].startswith("https://")
    assert isinstance(reservation["headers"], dict)
    put_call = next(call for call in fake_cos.presign_calls if call["Method"] == "PUT")
    signed_headers = {str(k).lower(): v for k, v in put_call["Headers"].items()}
    assert signed_headers == {"content-type": "video/mp4", "content-length": str(len(body)),
                              "x-cos-forbid-overwrite": "true"}
    assert reservation["headers"] == {"Content-Type": "video/mp4", "x-cos-forbid-overwrite": "true"}
    assert put_call["Key"] == f"roadshow/{reservation['id']}.mp4"
    assert client.get("/api/roadshow/videos", headers=MANAGE).json() == []
    assert client.get(f"/api/roadshow/videos/{reservation['id']}/play", headers=MANAGE).status_code == 404
    _direct_upload(fake_cos, reservation, body, content_type="video/mp4")
    complete = client.post(f"/api/roadshow/uploads/{reservation['id']}/complete",
                           headers=MANAGE)
    assert complete.status_code == 200
    video = complete.json()
    _assert_video_shape(video, name="intro.mp4", size=len(body))
    assert fake_cos.head_calls[-1]["Bucket"] == "demo-1234567890"

    managed = client.get("/api/roadshow/videos", headers=MANAGE)
    assert managed.status_code == 200
    assert [v["id"] for v in managed.json()] == [video["id"]]
    public = client.get("/api/roadshow")
    assert public.status_code == 200
    page = public.json()
    assert set(page) == {"videos", "can_manage", "configured", "max_bytes"}
    assert page["videos"] == []
    assert page["can_manage"] is True
    assert page["configured"] is True
    assert page["max_bytes"] == 1 << 30


def test_publish_unpublish_and_play_url_access_rules(client, fake_cos):
    body = _webm(b"launch")
    reservation = _request_upload(client, "launch.webm", len(body)).json()
    _direct_upload(fake_cos, reservation, body, content_type="video/webm")
    video = client.post(f"/api/roadshow/uploads/{reservation['id']}/complete",
                        headers=MANAGE).json()

    # 未发布视频只能由本机管理者申请播放 URL；公开访问被拒。
    hidden = client.get(f"/api/roadshow/videos/{video['id']}/play")
    assert hidden.status_code == 403
    managed_play = client.get(f"/api/roadshow/videos/{video['id']}/play", headers=MANAGE)
    assert managed_play.status_code == 200
    assert set(managed_play.json()) == {"url"}
    assert managed_play.json()["url"].startswith("https://")
    assert fake_cos.presign_calls[-1]["Method"] == "GET"

    published = client.put(f"/api/roadshow/videos/{video['id']}", headers=MANAGE,
                           json={"published": True})
    assert published.status_code == 200 and published.json()["published"] is True
    public_play = client.get(f"/api/roadshow/videos/{video['id']}/play")
    assert public_play.status_code == 200 and set(public_play.json()) == {"url"}
    assert public_play.headers["Cache-Control"] == "no-store"
    assert public_play.json()["url"].split("?")[0] == video["cos_url"]
    assert fake_cos.presign_calls[-1]["Method"] == "GET"
    assert [v["id"] for v in client.get("/api/roadshow").json()["videos"]] == [video["id"]]

    unpublished = client.put(f"/api/roadshow/videos/{video['id']}", headers=MANAGE,
                             json={"published": False})
    assert unpublished.status_code == 200 and unpublished.json()["published"] is False
    assert client.get("/api/roadshow").json()["videos"] == []
    assert client.put(f"/api/roadshow/videos/{video['id']}", json={"published": True}).status_code == 403
    assert client.put(f"/api/roadshow/videos/{video['id']}", headers=MANAGE,
                      json={}).status_code == 422
    assert client.put("/api/roadshow/videos/missing", headers=MANAGE,
                      json={"published": True}).status_code == 404

    # 网络中断后重复确认仍返回同一条视频，不重复登记。
    again = client.post(f"/api/roadshow/uploads/{reservation['id']}/complete", headers=MANAGE)
    assert again.status_code == 200 and again.json() == unpublished.json()
    assert client.get("/api/roadshow/videos", headers=MANAGE).json() == [again.json()]


def test_upload_rejects_bad_name_size_and_unfinished_or_bad_cos_metadata(client, fake_cos):
    cases = [("bad.txt", 3), ("bad.mp4", -1), ("bad.mp4", 1 << 31), ("../x.mp4", 2),
             ("x.mp4", 0), ("x\\y.mp4", 1), ("x\ny.mp4", 10)]
    for name, size in cases:
        assert _request_upload(client, name, size).status_code == 400

    body = _mp4(b"tampered")
    reservation = _request_upload(client, "tampered.mp4", len(body)).json()
    assert client.post(f"/api/roadshow/uploads/{reservation['id']}/complete",
                       headers=MANAGE).status_code in (400, 404, 409)
    _direct_upload(fake_cos, reservation, body, content_type="video/webm")
    wrong_type = client.post(f"/api/roadshow/uploads/{reservation['id']}/complete",
                             headers=MANAGE)
    assert wrong_type.status_code == 400

    reservation = _request_upload(client, "wrong-size.mp4", len(body)).json()
    _direct_upload(fake_cos, reservation, body, content_type="video/mp4")
    fake_cos.tamper_head(reservation["upload_url"], size=len(body) + 1)
    wrong_size = client.post(f"/api/roadshow/uploads/{reservation['id']}/complete",
                             headers=MANAGE)
    assert wrong_size.status_code == 400
    assert client.get("/api/roadshow/videos", headers=MANAGE).json() == []


def test_upload_without_cos_credentials_is_reported_unconfigured(session, monkeypatch):
    fake = _FakeCos()
    monkeypatch.setattr(get_config(), "cos", _cos_config(secret_id="", secret_key=""), raising=False)
    monkeypatch.setattr(roadshow, "cos_client", lambda *_args, **_kwargs: fake)
    with _client() as c:
        page = c.get("/api/roadshow")
        assert page.status_code == 200
        assert page.json()["configured"] is False
        assert page.json()["videos"] == []
        assert _request_upload(c, "no-key.mp4", len(_mp4())).status_code == 503
        assert fake.presign_calls == []


def test_management_is_loopback_and_local_hostname_only(session, fake_cos):
    with _client(client_addr=("10.20.30.40", 1234)) as remote:
        assert remote.get("/api/roadshow/videos", headers=MANAGE).status_code == 403
    with _client() as local:
        assert local.get("/api/roadshow/videos", headers={**MANAGE, "Host": "evil.example"}).status_code == 403
        assert local.post("/api/roadshow/uploads", headers={**MANAGE, "Host": "evil.example"},
                          json={"name": "x.mp4", "size": len(_mp4())}).status_code == 403
        assert local.get("/api/roadshow/videos", headers={**MANAGE, "Host": "localhost:8600"}).status_code == 200


def test_sample_reload_does_not_delete_roadshow_video(session, fake_cos, client):
    body = _webm(b"keep")
    reservation = _request_upload(client, "keep.webm", len(body)).json()
    _direct_upload(fake_cos, reservation, body, content_type="video/webm")
    video = client.post(f"/api/roadshow/uploads/{reservation['id']}/complete",
                        headers=MANAGE).json()
    assert client.put(f"/api/roadshow/videos/{video['id']}", headers=MANAGE,
                      json={"published": True}).status_code == 200

    # 样例重载只影响业务样例表，路演元数据和 COS 对象保持独立。
    reset = client.post("/api/sample-data/load")
    assert reset.status_code == 200
    listed = client.get("/api/roadshow/videos", headers=MANAGE)
    assert listed.status_code == 200
    kept = next(v for v in listed.json() if v["id"] == video["id"])
    assert kept["name"] == "keep.webm" and kept["published"] is True
    assert client.get("/api/roadshow").json()["videos"] == [kept]


def test_upload_and_complete_management_requests_require_header(client, fake_cos):
    body = _mp4()
    reservation = _request_upload(client, "guard.mp4", len(body), headers=MANAGE).json()
    assert client.post("/api/roadshow/uploads", json={"name": "x.mp4", "size": len(body)}).status_code == 403
    assert client.post(f"/api/roadshow/uploads/{reservation['id']}/complete").status_code == 403
    _direct_upload(fake_cos, reservation, body, content_type="video/mp4")
    assert client.post(f"/api/roadshow/uploads/{reservation['id']}/complete",
                       headers=MANAGE).status_code == 200
