"""视频数据由浏览器直接与私有 COS 桶传输。这里仅处理签名、元数据和路演编排。"""

from __future__ import annotations

import re
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from qcloud_cos import CosConfig as SdkConfig
from qcloud_cos import CosS3Client
from qcloud_cos.cos_exception import CosClientError, CosServiceError
from sqlmodel import Session, select

from ..config import CosConfig, get_config
from ..db import get_session
from ..models import RoadshowVideo

router = APIRouter(prefix="/api/roadshow", tags=["路演"])
VIDEO_TYPES = {"mp4": "video/mp4", "webm": "video/webm"}


class Upload(BaseModel):
    name: str
    size: int


class Publication(BaseModel):
    published: bool


def cos_client(config: CosConfig) -> CosS3Client:
    return CosS3Client(SdkConfig(Region=config.region, SecretId=config.secret_id,
                                 SecretKey=config.secret_key, Scheme="https", Timeout=6))


def _local(request: Request) -> bool:
    # 单机演示系统没有用户账号。限制管理入口，防止外站借浏览器请求签名。
    origin = request.headers.get("origin")
    return bool(
        request.client and request.client.host in ("127.0.0.1", "::1")
        and request.url.hostname in ("127.0.0.1", "::1", "localhost")
        and origin in (None, str(request.base_url).rstrip("/"))
        and request.headers.get("sec-fetch-site") not in ("cross-site", "same-site")
    )


def _manage(request: Request) -> None:
    if not _local(request) or request.headers.get("x-roadshow-manage") != "1":
        raise HTTPException(403, "仅可在本机的路演页面管理视频")


def _configured() -> CosConfig:
    config = get_config().cos
    if not config.configured:
        raise HTTPException(503, "请先在后端私有配置中填写腾讯云 COS 桶名、地域和签名凭证")
    return config


def _info(row: RoadshowVideo) -> dict:
    return dict(id=row.id, name=row.name, size=row.size, created_at=row.created_at,
                published=row.published,
                cos_url=f"https://{row.bucket}.cos.{row.region}.myqcloud.com/{row.object_key}")


def _videos(session: Session, *, published_only: bool) -> list[dict]:
    config = get_config().cos
    query = select(RoadshowVideo).where(
        RoadshowVideo.bucket == config.bucket, RoadshowVideo.region == config.region,
        RoadshowVideo.uploaded.is_(True),
    )
    if published_only:
        query = query.where(RoadshowVideo.published.is_(True))
    return [_info(row) for row in session.exec(query.order_by(RoadshowVideo.created_at.desc()))]


def _video(session: Session, video_id: str, *, pending_ok: bool = False) -> RoadshowVideo:
    config = get_config().cos
    row = session.get(RoadshowVideo, video_id)
    if (not row or row.bucket != config.bucket or row.region != config.region
            or (not pending_ok and not row.uploaded)):
        raise HTTPException(404, "找不到该视频")
    return row


@router.get("")
def catalog(request: Request, session: Session = Depends(get_session)):
    config = get_config().cos
    return dict(videos=_videos(session, published_only=True), can_manage=_local(request),
                configured=config.configured, max_bytes=config.max_bytes)


@router.get("/videos", dependencies=[Depends(_manage)])
def videos(session: Session = Depends(get_session)):
    return _videos(session, published_only=False)


@router.post("/uploads", dependencies=[Depends(_manage)])
def upload(body: Upload, response: Response, session: Session = Depends(get_session)):
    config = _configured()
    name = body.name.strip()
    stem, _, ext = name.rpartition(".")
    ext = ext.lower()
    if (not stem.strip() or len(name) > 255 or re.search(r"[/\\\x00-\x1f\x7f]", name)
            or ext not in VIDEO_TYPES):
        raise HTTPException(400, "请选择文件名有效的 MP4 或 WebM 视频")
    if not 0 < body.size <= config.max_bytes:
        raise HTTPException(400, "视频为空或超过大小限制")

    video_id = uuid4().hex
    row = RoadshowVideo(id=video_id, bucket=config.bucket, region=config.region,
                        name=name, size=body.size, content_type=VIDEO_TYPES[ext],
                        object_key=f"roadshow/{video_id}.{ext}")
    headers = {"Content-Type": row.content_type, "x-cos-forbid-overwrite": "true"}
    # 浏览器自动填写 Content-Length，JS 不能设置。将其纳入签名限制单次上传大小。
    url = cos_client(config).get_presigned_url(
        Method="PUT", Bucket=row.bucket, Key=row.object_key, Expired=1800,
        Headers={**headers, "Content-Length": str(body.size)},
    )
    session.add(row)
    session.commit()
    response.headers["Cache-Control"] = "no-store"
    return dict(id=video_id, upload_url=url, headers=headers)


@router.post("/uploads/{video_id}/complete", dependencies=[Depends(_manage)])
def complete(video_id: str, session: Session = Depends(get_session)):
    row = _video(session, video_id, pending_ok=True)
    if row.uploaded:
        return _info(row)
    try:
        meta = cos_client(_configured()).head_object(Bucket=row.bucket, Key=row.object_key)
    except CosServiceError as exc:
        if exc.get_status_code() == 404:
            raise HTTPException(409, "COS 中未找到文件，请先完成上传") from None
        raise HTTPException(502, "无法核对视频，请检查 COS 读取权限") from None
    except CosClientError:
        raise HTTPException(502, "暂时无法连接到 COS，请稍后重试") from None
    headers = {k.lower(): v for k, v in meta.items()}
    if (str(headers.get("content-length")) != str(row.size)
            or headers.get("content-type") != row.content_type):
        raise HTTPException(400, "COS 文件大小或类型与上传申请不符")
    row.uploaded = True
    session.commit()
    return _info(row)


@router.put("/videos/{video_id}", dependencies=[Depends(_manage)])
def publish(video_id: str, body: Publication, session: Session = Depends(get_session)):
    row = _video(session, video_id)
    row.published = body.published
    session.commit()
    return _info(row)


@router.get("/videos/{video_id}/play")
def play(video_id: str, request: Request, response: Response, session: Session = Depends(get_session)):
    row = _video(session, video_id)
    if not row.published:
        _manage(request)
    url = cos_client(_configured()).get_presigned_url(
        Method="GET", Bucket=row.bucket, Key=row.object_key, Expired=3600,
    )
    response.headers["Cache-Control"] = "no-store"
    return {"url": url}
