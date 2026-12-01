"""
Web UI - FastAPI 后端
深色护眼主题，模板化设计
"""
from contextlib import asynccontextmanager
import hashlib
import hmac
import logging
import secrets
import ssl
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request, HTTPException, Depends, Form, Query, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
import aiohttp
import yaml

try:
    import certifi
except ImportError:
    certifi = None

import database as db
from config import get_proxy_url
from profiler import process_feedback_in_db
from utils import normalize_feedback_action

logger = logging.getLogger(__name__)

# 配置路径
CONFIG_PATH = Path(__file__).parent.parent / "config.yaml"
STATIC_DIR = Path(__file__).parent / "static"
TEMPLATES_DIR = Path(__file__).parent / "templates"

# 确保目录存在
STATIC_DIR.mkdir(exist_ok=True)
TEMPLATES_DIR.mkdir(exist_ok=True)

# 初始化模板引擎
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# 会话存储（简易实现）
sessions: dict[str, datetime] = {}
SESSION_EXPIRE_HOURS = 24

PLACEHOLDER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="300" height="300" viewBox="0 0 300 300">'
    '<rect width="300" height="300" fill="#2a2a3e"/>'
    '<text x="150" y="155" fill="#9aa0b4" font-family="sans-serif" font-size="16" '
    'text-anchor="middle">Image Load Failed</text>'
    '</svg>'
).encode("utf-8")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Web 应用生命周期：确保 SQLite 表与 WAL 已初始化，并复用单个 HTTP 连接池"""
    await db.init_db()
    timeout = aiohttp.ClientTimeout(total=10)
    app.state.http_session = aiohttp.ClientSession(timeout=timeout)
    try:
        yield
    finally:
        session = getattr(app.state, "http_session", None)
        if session and not session.closed:
            await session.close()


app = FastAPI(title="Pixiv-XP-Pusher", lifespan=lifespan)


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def save_config(config: dict):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.dump(config, f, allow_unicode=True, default_flow_style=False)


def hash_password(password: str) -> str:
    """使用随机盐 + scrypt 生成密码哈希"""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> tuple[bool, bool]:
    """
    校验密码，返回 (is_valid, needs_upgrade)。
    兼容新版 scrypt$<salt>$<hash> 与旧版无盐 SHA-256。
    """
    if not stored_hash:
        return False, False
    if stored_hash.startswith("scrypt$"):
        parts = stored_hash.split("$")
        if len(parts) != 3:
            return False, False
        try:
            salt = bytes.fromhex(parts[1])
            expected = bytes.fromhex(parts[2])
        except ValueError:
            return False, False
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(dk, expected), False

    # 兼容旧版无盐 SHA-256
    legacy_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()
    matched = hmac.compare_digest(legacy_hash, stored_hash)
    return matched, matched


def _build_ssl_param(verify_ssl: bool):
    """构造 aiohttp SSL 参数：默认启用证书校验，优先使用 certifi CA 避免 slim 容器缺根证书"""
    if not verify_ssl:
        return False
    if certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return True


def verify_session(request: Request) -> bool:
    session_id = request.cookies.get("session_id")
    if not session_id or session_id not in sessions:
        return False
    if (datetime.now() - sessions[session_id]).total_seconds() > SESSION_EXPIRE_HOURS * 3600:
        del sessions[session_id]
        return False
    return True


async def require_auth(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="未登录")


# ============ 页面路由 ============

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """主页/登录页"""
    config = load_config()
    web_cfg = config.get("web", {})
    
    if not web_cfg.get("password"):
        return RedirectResponse("/setup")
    
    if verify_session(request):
        return RedirectResponse("/dashboard")
    
    return templates.TemplateResponse(request, "login.html", {"active_page": ""})


@app.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request):
    """首次设置密码页"""
    config = load_config()
    if config.get("web", {}).get("password"):
        return RedirectResponse("/")
    
    return templates.TemplateResponse(request, "setup.html", {"active_page": ""})


@app.post("/setup")
async def do_setup(password: str = Form(...), confirm: str = Form(...)):
    """设置密码"""
    if password != confirm:
        raise HTTPException(400, "密码不一致")
    if len(password) < 6:
        raise HTTPException(400, "密码至少6位")
    
    config = load_config()
    if "web" not in config or not isinstance(config["web"], dict):
        config["web"] = {}
    config["web"]["password"] = hash_password(password)
    save_config(config)
    
    return RedirectResponse("/", status_code=303)


@app.post("/login")
async def login(password: str = Form(...)):
    """登录（支持旧版 SHA-256 密码无感升级为带盐 scrypt）"""
    config = load_config()
    stored_hash = config.get("web", {}).get("password", "")
    
    is_valid, needs_upgrade = verify_password(password, stored_hash)
    if not is_valid:
        raise HTTPException(401, "密码错误")

    if needs_upgrade:
        try:
            config.setdefault("web", {})["password"] = hash_password(password)
            save_config(config)
            logger.info("Web 管理密码已自动升级为加盐 scrypt 哈希")
        except Exception as e:
            logger.warning(f"自动升级密码哈希失败（不影响本次登录）: {e}")
    
    session_id = secrets.token_hex(32)
    sessions[session_id] = datetime.now()
    
    response = RedirectResponse("/dashboard", status_code=303)
    response.set_cookie("session_id", session_id, httponly=True, samesite="lax")
    return response


@app.get("/logout")
async def logout(request: Request):
    """登出"""
    session_id = request.cookies.get("session_id")
    if session_id and session_id in sessions:
        del sessions[session_id]
    
    response = RedirectResponse("/")
    response.delete_cookie("session_id")
    return response


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, _=Depends(require_auth)):
    """仪表盘"""
    xp_profile = await db.get_xp_profile()
    top_tags = sorted(xp_profile.items(), key=lambda x: x[1], reverse=True)[:20]
    
    stats = await db.get_push_stats(days=7)
    
    if stats["total_pushed"] > 0:
        like_rate = f"{stats['likes'] / stats['total_pushed'] * 100:.1f}%"
    else:
        like_rate = "0%"
    
    return templates.TemplateResponse(request, "dashboard.html", {
        "active_page": "dashboard",
        "top_tags": top_tags,
        "stats": stats,
        "like_rate": like_rate
    })


@app.get("/gallery", response_class=HTMLResponse)
async def gallery(request: Request, page: int = Query(1, ge=1), _=Depends(require_auth)):
    """推送历史画廊"""
    limit = 24
    offset = (page - 1) * limit
    
    items, total = await db.get_push_history_paginated(limit=limit, offset=offset)
    
    return templates.TemplateResponse(request, "gallery.html", {
        "active_page": "gallery",
        "items": items,
        "total": total,
        "page": page,
        "limit": limit
    })


# ============ API 路由 ============

class FeedbackRequest(BaseModel):
    illust_id: int
    action: str  # 'like' | 'dislike'


@app.post("/api/feedback")
async def api_feedback(req: FeedbackRequest, request: Request, _=Depends(require_auth)):
    """统一反馈接口（复用数据层共享幂等处理器，与 Bot 端完全对齐）"""
    normalized_action = normalize_feedback_action(req.action)
    if normalized_action not in ("like", "dislike"):
        raise HTTPException(400, "无效的action")
    
    config = load_config()
    result = await process_feedback_in_db(
        illust_id=req.illust_id,
        action=normalized_action,
        config=config.get("feedback", {}),
        update_mab=True,
    )
    return {
        "success": True,
        "applied": result.get("applied", False),
        "suggested_block_tag": result.get("suggested_block_tag"),
        "message": (
            f"已记录对作品 {req.illust_id} 的 {normalized_action}"
            if result.get("applied")
            else f"作品 {req.illust_id} 的 {normalized_action} 反馈已存在（幂等跳过）"
        )
    }


@app.get("/api/xp-profile")
async def api_xp_profile(request: Request, _=Depends(require_auth)):
    """获取XP画像"""
    profile = await db.get_xp_profile()
    return {"profile": profile}


@app.get("/health")
async def health():
    """健康检查端点 (无需认证)"""
    return {"status": "ok", "timestamp": datetime.now().isoformat()}


@app.get("/api/stats")
async def api_stats(request: Request, days: int = 7, _=Depends(require_auth)):
    """获取推送效果统计"""
    stats = await db.get_push_stats(days)
    
    if stats["total_pushed"] > 0:
        like_rate = stats["likes"] / stats["total_pushed"] * 100
    else:
        like_rate = 0
        
    return {
        "days": days,
        "total_pushed": stats["total_pushed"],
        "likes": stats["likes"],
        "dislikes": stats["dislikes"],
        "like_rate": f"{like_rate:.1f}%",
        "top_artists": stats.get("top_artists", []),
        "top_tags": stats.get("top_tags", [])
    }


@app.get("/api/gallery")
async def api_gallery(request: Request, page: int = 1, limit: int = 24, _=Depends(require_auth)):
    """获取推送历史 (API)"""
    offset = (page - 1) * limit
    items, total = await db.get_push_history_paginated(limit=limit, offset=offset)
    
    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "pages": (total // limit) + (1 if total % limit else 0)
    }


@app.get("/api/proxy/image/{illust_id}")
async def proxy_image(illust_id: int, request: Request, _=Depends(require_auth)):
    """
    服务端图片代理（需登录鉴权，防止公网被白嫖当开放图床代理）
    """
    config = load_config()
    proxy = get_proxy_url(config)
    verify_ssl = bool(config.get("web", {}).get("proxy_verify_ssl", True))
    ssl_param = _build_ssl_param(verify_ssl)
        
    urls = [
        f"https://pixiv.cat/{illust_id}.jpg",
        f"https://c.pixiv.re/img-master/img/{illust_id}.jpg",
        f"https://c.pixiv.re/img-master/img/{illust_id}_p0.jpg"
    ]

    shared_session = getattr(request.app.state, "http_session", None)
    temp_session = None
    if shared_session is None or shared_session.closed:
        temp_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        session = temp_session
    else:
        session = shared_session

    try:
        for url in urls:
            try:
                async with session.get(url, proxy=proxy, ssl=ssl_param) as resp:
                    if resp.status == 200:
                        content = await resp.read()
                        content_type = resp.headers.get("Content-Type", "image/jpeg")
                        return Response(content, media_type=content_type)
            except Exception as e:
                logger.warning(f"代理请求 {url} 失败 (proxy={proxy}): {e}")
                continue
    finally:
        if temp_session is not None:
            await temp_session.close()
                
    # 失败时返回本地内联 SVG 占位图（替换已停服的 via.placeholder.com）
    return Response(PLACEHOLDER_SVG, media_type="image/svg+xml")
