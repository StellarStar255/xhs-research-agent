"""Local chat GUI (FastAPI). Started by xhs_reader.app: `python -m xhs_reader` or the packaged app."""
import re
import subprocess
import threading
import time
import tempfile
import sqlite3
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from . import agent, paths, procutil, remote, scraper, settings, store, updater
from .rendering import render_markdown as _md
app = FastAPI()

# What a phone (remote client, see remote.py) may not do: these stay on the computer.
REMOTE_DENY_POST = ("/api/shutdown", "/api/settings", "/api/update/start", "/api/ui", "/api/browser-window",
                    "/api/web-search", "/api/login", "/api/export/reveal")
LOCKED_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>种草调研助手</title><body style="font:16px/1.7 -apple-system,sans-serif;padding:40px 24px;text-align:center">
<h2>需要扫码连接</h2><p>请在电脑上打开「设置 → 手机访问」，用手机扫描那里的二维码。</p></body>"""


_LOOPBACK = {"localhost", "127.0.0.1", "[::1]"}


def _hostname(host):
    host = host.lower()
    if host.startswith("["):
        return host[:host.find("]") + 1]
    return host.rsplit(":", 1)[0]


@app.middleware("http")
async def remote_guard(request: Request, call_next):
    # Other websites open in the user's browser can send requests to this local server:
    # - DNS rebinding reaches it under a foreign host name → the loopback server only
    #   answers to localhost / 127.0.0.1;
    # - cross-site requests (CSRF) → no state change unless the request comes from our
    #   own pages. Clients that send no Origin (curl, the app's own helpers) aren't
    #   browsers acting for another site, so they pass.
    host = request.headers.get("host", "")
    if remote.main_port is not None and not remote.is_remote(request.scope) and _hostname(host) not in _LOOPBACK:
        return JSONResponse({"detail": "不允许的访问地址"}, status_code=403)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if request.headers.get("sec-fetch-site") == "cross-site" or (
                origin is not None and origin != f"{request.url.scheme}://{host}"):
            return JSONResponse({"detail": "拒绝来自其他网站的请求"}, status_code=403)
    if not remote.is_remote(request.scope):
        return await call_next(request)
    from_query = request.query_params.get("k")
    if not (remote.key_ok(from_query) or remote.key_ok(request.cookies.get(remote.COOKIE))):
        return HTMLResponse(LOCKED_PAGE, status_code=401)
    path = request.url.path
    if path.startswith(("/api/backup", "/api/storage", "/api/drafts", "/api/diagnostics")):
        return JSONResponse({"detail": "备份、导入和磁盘管理只能在电脑上进行"}, status_code=403)
    if path.startswith("/api/mobile") or (request.method != "GET" and path.startswith(REMOTE_DENY_POST)):
        return JSONResponse({"detail": "这个操作只能在电脑上进行"}, status_code=403)
    response = await call_next(request)
    if remote.key_ok(from_query):
        response.set_cookie(remote.COOKIE, from_query, max_age=400 * 86400, httponly=True, samesite="lax")
    return response


@app.get("/api/client")
def client(request: Request):
    return {"remote": remote.is_remote(request.scope)}


@app.get("/manifest.webmanifest")
def manifest():
    # No start_url: a home-screen shortcut opens the address it was added from (with its key).
    return JSONResponse({"name": "种草调研助手", "short_name": "调研助手", "display": "standalone",
                         "background_color": "#161617", "theme_color": "#ff2442",
                         "icons": [{"src": "/icon.png", "sizes": "256x256", "type": "image/png"}]},
                        media_type="application/manifest+json")


class MobileReq(BaseModel):
    enabled: bool


@app.get("/api/mobile")
def mobile_status():
    m = remote.conf()
    out = {"enabled": m["enabled"], "port": remote.running_port(), "url": None, "qr": None}
    if m["enabled"]:
        out["url"] = remote.url()
        out["qr"] = remote.qr_svg(out["url"]) if out["url"] else None
        if not out["url"]:
            out["error"] = "没有找到这台电脑的局域网地址，请确认已连接 Wi-Fi 或网线"
    return out


@app.post("/api/mobile")
def mobile_set(req: MobileReq):
    try:
        remote.set_enabled(req.enabled)
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    return mobile_status()


@app.post("/api/mobile/reset")
def mobile_reset():
    remote.reset_key()
    return mobile_status()
_status = {"at": 0, "value": None}
_login = {"proc": None, "state": "idle", "message": ""}
_twitter_login = {"proc": None, "state": "idle", "message": ""}
_login_lock = threading.Lock()
_status_probe = threading.Lock()


class Image(BaseModel):
    media_type: str
    data: str  # base64, no data: prefix


class ChatReq(BaseModel):
    message: str = ""  # bounded below before storing or sending to a model
    chat_id: str | None = None
    images: list[Image] = []
    source: Literal["auto", "twitter", "both"] = "auto"


class ApiConf(BaseModel):
    provider: str = "custom"
    base_url: str = ""
    model: str = ""
    api_key: str = ""  # empty = keep the saved key


class SettingsReq(BaseModel):
    backend: str
    api: ApiConf
    claude_model: str = ""
    codex_model: str = ""
    codex_effort: str = ""
    claude_effort: str = ""
    antigravity_model: str = ""
    antigravity_effort: str = ""


def _merged(req: SettingsReq, s=None):
    s = settings.load() if s is None else s
    if req.backend not in ("claude", "codex", "antigravity", "api"):
        raise HTTPException(400, "未知的后端")
    s["backend"] = req.backend
    for field, label in (("claude_model", "Claude 模型名"), ("codex_model", "Codex 模型名"),
                         ("antigravity_model", "Antigravity 模型名"), ("antigravity_effort", "Antigravity 思考强度")):
        value = getattr(req, field).strip()
        if not settings.valid_model(value):
            raise HTTPException(400, f"{label}格式不正确")
        s[field] = value
    for field, allowed in (("codex_effort", settings.CODEX_EFFORTS), ("claude_effort", settings.CLAUDE_EFFORTS)):
        value = getattr(req, field)
        if value not in allowed:
            raise HTTPException(400, "未知的思考强度")
        s[field] = value
    selected = next((m for m in settings.codex_models() if m["id"] == s["codex_model"]), None)
    if req.backend == "codex" and s["codex_effort"] and selected and s["codex_effort"] not in selected["efforts"]:
        raise HTTPException(400, "这个 Codex 模型不支持所选思考强度，请选择默认或支持的档位")
    old = s["api"]
    credentials = s.setdefault("api_credentials", {})
    if old.get("api_key"):
        credentials[settings.api_identity(old)] = old["api_key"]
    endpoint = req.api.base_url.strip().rstrip("/")
    key = req.api.api_key.strip() or credentials.get(endpoint, "")
    s["api"] = {"provider": req.api.provider, "base_url": req.api.base_url.strip().rstrip("/"),
                "model": req.api.model.strip(), "api_key": key}
    if key:
        credentials[endpoint] = key
    return s


@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html",
                        headers={"Cache-Control": "no-cache"})


@app.get("/icon.png")
def icon():
    return FileResponse(Path(__file__).parent / "static" / "icon.png")


@app.get("/favicon.ico")
def favicon():
    return FileResponse(Path(__file__).parent / "static" / "favicon.ico", media_type="image/x-icon")


@app.get("/api/chats")
def chats(q: str = "", scope: str = "all", view: str = "active", since: str = "", until: str = ""):
    if scope not in ("all", "user", "assistant") or view not in ("active", "archived", "all"):
        raise HTTPException(400, "未知的搜索范围")
    try:
        for value in (since, until):
            if value:
                date.fromisoformat(value)
        if since and until and since > until:
            raise ValueError()
    except ValueError:
        raise HTTPException(400, "日期范围不正确")
    return agent.list_chats(q, scope, view, since, until)


@app.get("/api/trash")
def trash():
    return agent.list_trash()


@app.get("/api/storage")
def storage_usage():
    from . import storage
    return storage.usage()


class DiagnosticReq(BaseModel):
    operation: str = Field(default='', max_length=200)
    error: str = Field(default='', max_length=6000)


@app.post('/api/diagnostics')
def diagnostic_report(req: DiagnosticReq):
    from . import diagnostics
    return {'report': diagnostics.report(req.operation, req.error)}


@app.post('/api/drafts/export')
async def export_drafts(request: Request):
    import json
    from starlette.concurrency import run_in_threadpool
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 64 * 1024 * 1024:
            raise HTTPException(413, '所选草稿超过 64 MB，请分批导出')
    try:
        value = json.loads(raw)
        if value.get('format') != 'xhs-drafts' or value.get('version') != 1 or not isinstance(value.get('drafts'), list):
            raise ValueError()
        if len(value['drafts']) > 1000 or any(not isinstance(d, dict) or not isinstance(d.get('text'), str) or not isinstance(d.get('images'), list) for d in value['drafts']):
            raise ValueError()
    except (ValueError, AttributeError):
        raise HTTPException(400, '草稿格式不正确')
    def save():
        folder = paths.downloads_dir(); folder.mkdir(parents=True, exist_ok=True)
        name = '种草调研助手-草稿-' + time.strftime('%Y%m%d-%H%M%S') + '-' + str(time.time_ns() % 1000000) + '.json'
        path = folder / name
        path.write_bytes(json.dumps(value, ensure_ascii=False, indent=2).encode('utf-8'))
        _last_export['path'] = path
        return {'name': name, 'saved': str(path)}
    return await run_in_threadpool(save)


class CleanupReq(BaseModel):
    categories: list[str]


@app.post("/api/storage/cleanup")
def cleanup_storage(req: CleanupReq):
    from . import storage
    try:
        return storage.cleanup(req.categories)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except (OSError, RuntimeError, sqlite3.Error) as e:
        raise HTTPException(409, str(e))


@app.post("/api/trash/{cid}/restore")
def restore_chat(cid: str):
    try:
        agent.restore(cid)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "回收站中找不到这个对话")
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.delete("/api/trash/{cid}")
def purge_chat(cid: str):
    try:
        agent.purge(cid)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "回收站中找不到这个对话")
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.post("/api/backup/export")
def export_backup(save: bool = False):
    from . import backup
    from starlette.background import BackgroundTask
    tmp = tempfile.TemporaryDirectory(prefix="xhs-backup-")
    name = "种草调研助手-历史备份-" + time.strftime("%Y%m%d-%H%M%S") + ".zip"
    dest = Path(tmp.name) / name
    try:
        backup.export_to(dest)
        if save:
            import shutil
            folder = paths.downloads_dir()
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / name
            if target.exists():
                target = folder / (dest.stem + "-" + str(time.time_ns()) + ".zip")
            shutil.copyfile(dest, target)
            _last_export["path"] = target
            tmp.cleanup()
            return {"saved": str(target), "name": target.name}
        return FileResponse(dest, filename=name, media_type="application/zip", background=BackgroundTask(tmp.cleanup))
    except (RuntimeError, ValueError) as e:
        tmp.cleanup()
        raise HTTPException(409, str(e))
    except Exception:
        tmp.cleanup()
        raise


@app.post("/api/backup/import")
async def import_backup(request: Request, preview: bool = False):
    from . import backup
    from starlette.concurrency import run_in_threadpool
    with tempfile.TemporaryDirectory(prefix="xhs-upload-") as tmp:
        f = Path(tmp) / "backup.zip"
        total = 0
        with f.open("wb") as out:
            async for chunk in request.stream():
                total += len(chunk)
                if total > backup.MAX_ARCHIVE:
                    raise HTTPException(413, "备份文件不能超过 256 MB")
                out.write(chunk)
        try:
            return await run_in_threadpool(backup.import_from, f, preview)
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        except (ValueError, TypeError, AttributeError, KeyError, OSError) as e:
            raise HTTPException(400, "无法导入备份：" + str(e))


def _require_notice():
    if not settings.notice_accepted():
        raise HTTPException(403, "请先阅读并同意「使用须知」")


@app.get("/api/notice")
def notice():
    return {"accepted": settings.notice_accepted(), "version": settings.NOTICE_VERSION}


@app.post("/api/notice/accept")
def notice_accept():
    settings.accept_notice()
    return notice()


@app.post("/api/chats")
def send(req: ChatReq):
    _require_notice()
    if not req.message.strip() and not req.images:
        raise HTTPException(400, "问题不能为空")
    if len(req.message) > 20000:
        raise HTTPException(400, "问题太长（最多 20000 字）")
    if len(req.images) > 6:
        raise HTTPException(400, "一次最多 6 张图片")
    for img in req.images:
        if img.media_type not in agent.EXT:
            raise HTTPException(400, f"不支持的图片格式：{img.media_type}")
        if len(img.data) > 7_000_000:  # ~5MB decoded
            raise HTTPException(400, "图片太大（单张最多约 5MB）")
    try:
        cid, queued = agent.submit(req.chat_id, req.message.strip(), [i.model_dump() for i in req.images],
                                   source=req.source)
        return {"id": cid, "queued": queued}
    except FileNotFoundError:
        raise HTTPException(404, "对话不存在")
    except RuntimeError as e:
        raise HTTPException(409, str(e))


def _running_progress(sessions):
    """Last log line of the research session currently scraping, if any."""
    for m in store.list_sessions():
        if m["status"] == "running" and m["id"] in sessions:
            log = store.read_meta(m["id"]).get("log") or []
            return {"session": m["id"], "line": log[-1] if log else "启动浏览器…"}
    return None


@app.get("/api/chats/{cid}")
def chat(cid: str, since: str = "", after: int = 0):
    try:
        # Sample before reading: a later atomic replacement must trigger another poll.
        st = agent._path(cid).stat()
        c = dict(_chat_snapshot(agent._path(cid), st.st_mtime_ns, st.st_ctime_ns, st.st_size))
    except (FileNotFoundError, ValueError):
        raise HTTPException(404)
    active = [p for msg in c["messages"] if msg["role"] == "assistant"
              for p in msg.get("parts", []) if p.get("type") in ("search", "open", "read") and p.get("status") == "running"]
    sessions = {p["session"] for p in active if p.get("session")}
    progress = _running_progress(sessions) if sessions else None
    c["running"] = agent.is_running(cid)
    c["revision"] = f"{st.st_mtime_ns}-{st.st_ctime_ns}-{st.st_size}-{int(c['running'])}-{progress}"
    if since == c["revision"]:
        return {"unchanged": True, "revision": c["revision"], "running": c["running"]}
    c.pop("llm_history", None)
    c.pop("model_config", None)
    if since and 0 <= after < len(c["messages"]):
        c["messages"] = c["messages"][after:]
        c["from_index"] = after
    c["messages"] = [{**m, **({"parts": [dict(p) for p in m.get("parts", [])]} if m["role"] == "assistant" else {})} for m in c["messages"]]
    for msg in c["messages"]:
        if msg["role"] != "assistant":
            continue
        for p in msg.get("parts", []):
            if p["type"] == "text":
                p["html"] = _md(p["text"])
            elif p in active:
                p["progress"] = progress
        if msg.get("draft"):
            msg["draft_html"] = _md(msg["draft"])
    return c


@lru_cache(maxsize=8)
def _chat_snapshot(path, modified, changed, size):
    """Immutable raw records; same-revision polls avoid parsing long JSON histories."""
    return agent.load(path.stem)


@app.get("/api/chats/{cid}/images/{name}")
def image(cid: str, name: str):
    try:
        f = agent.image_dir(cid) / name
    except ValueError:
        raise HTTPException(404)
    if "/" in name or ".." in name or not f.is_file():
        raise HTTPException(404)
    return FileResponse(f)


class ExportReq(BaseModel):
    format: str = "png"            # "png" (long image), "pdf" or "html" (standalone web page)
    index: int | None = None       # an assistant message: export just that Q&A; None = whole chat
    hide_names: bool = False       # replace commenters' nicknames with 某用户
    save: bool = False             # save into ~/Downloads (the native window can't download files)


_last_export = {"path": None}


@app.post("/api/chats/{cid}/export")
def export_chat(cid: str, req: ExportReq, request: Request):
    from urllib.parse import quote
    from fastapi.responses import Response
    from . import export
    if req.format not in ("png", "pdf", "html"):
        raise HTTPException(400, "未知的导出格式")
    try:
        title, page = export.build_html(cid, req.index, req.hide_names)
    except (FileNotFoundError, ValueError) as e:
        raise HTTPException(404, str(e) if isinstance(e, ValueError) else "找不到这个对话")
    name = re.sub(r'[\\/:*?"<>|\s]+', "_", title).strip("_")[:40] or "种草调研"
    if req.format == "html":
        body, mime, ext = page.encode("utf-8"), "text/html; charset=utf-8", "html"
    else:
        try:
            if req.format == "pdf":
                body, mime, ext = export.render_pdf(page), "application/pdf", "pdf"
            else:
                body, mime, ext = export.render_png(page), "image/png", "png"
        except Exception as e:
            raise HTTPException(500, f"生成{'PDF' if req.format == 'pdf' else '图片'}失败：{e}")
    if req.save and not remote.is_remote(request.scope):
        folder = paths.downloads_dir()
        folder.mkdir(parents=True, exist_ok=True)
        f, n = folder / f"{name}.{ext}", 1
        while f.exists():
            n += 1
            f = folder / f"{name} ({n}).{ext}"
        f.write_bytes(body)
        _last_export["path"] = f
        return {"saved": str(f), "name": f.name}
    return Response(body, media_type=mime,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}.{ext}"})


@app.post("/api/export/reveal")
def reveal_export():
    """Show the last saved export in Finder / Explorer."""
    import sys
    f = _last_export["path"]
    if not f or not f.exists():
        raise HTTPException(404, "文件不存在")
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(f)])
    elif sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", str(f)])
    else:
        subprocess.Popen(["xdg-open", str(f.parent)])
    return {"ok": True}


class RenameReq(BaseModel):
    title: str


class OrganizeReq(BaseModel):
    pinned: bool | None = None
    archived: bool | None = None


@app.post("/api/chats/{cid}/organize")
def organize_chat(cid: str, req: OrganizeReq):
    try:
        agent.organize(cid, req.pinned, req.archived)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "找不到这个对话")
    return {"ok": True}


@app.post("/api/chats/{cid}/rename")
def rename_chat(cid: str, req: RenameReq):
    title = " ".join(req.title.split())[:60]
    if not title:
        raise HTTPException(400, "名称不能为空")
    try:
        agent.rename(cid, title)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "找不到这个对话")
    return {"title": title}


@app.delete("/api/chats/{cid}/queue/{qid}")
def unqueue(cid: str, qid: str):
    try:
        if not agent.unqueue(cid, qid):
            raise HTTPException(404, "这条消息已经发出了")
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "找不到这个对话")
    return {"ok": True}


@app.post("/api/chats/{cid}/stop")
def stop(cid: str):
    agent.stop(cid)
    return {"ok": True}


@app.post("/api/chats/{cid}/queue/{qid}/retry")
def retry_queue(cid: str, qid: str):
    try:
        if not agent.retry_queue(cid, qid):
            raise HTTPException(409, "这条消息已处理或暂不可重试")
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "找不到这个对话")
    return {"ok": True}


@app.get("/api/chats/{cid}/messages/{index}/reuse")
def reuse_message(cid: str, index: int):
    try:
        chat = agent.load(cid)
        if index < 0 or index >= len(chat["messages"]):
            raise ValueError()
        message = chat["messages"][index]
        if message["role"] != "user":
            raise ValueError()
        names = message.get("images", [])
        if any(not isinstance(n, str) or '/' in n or '\\' in n or '..' in n for n in names):
            raise ValueError()
        if len(names) > 6 or any((agent.image_dir(cid) / n).exists() and (agent.image_dir(cid) / n).stat().st_size > 5_250_000 for n in names):
            raise HTTPException(413, "原消息图片过多或过大，请复制文字后重新选择图片")
        images = agent._user_images(cid, names)
        return {"text": message.get("text", ""), "images": images, "missing_images": len(names) - len(images),
                "source": message.get("source", "auto")}
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "找不到原消息或附件")


@app.delete("/api/chats/{cid}")
def delete(cid: str):
    try:
        agent.delete(cid)
    except ValueError:
        raise HTTPException(404)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.get("/api/sessions/{sid}")
def session(sid: str):
    try:
        return {"meta": store.read_meta(sid), "notes": store.read_notes(sid)}
    except (FileNotFoundError, ValueError):
        raise HTTPException(404)


_SAFE_NAME = re.compile(r"^[\w.-]+$")


@app.get("/api/sessions/{sid}/notes/{index}/images")
def note_images(sid: str, index: int):
    """The images the assistant looked at for one note (downloaded by view_note_images)."""
    try:
        notes = store.read_notes(sid)
        folder = store.path(sid) / "images"
    except (FileNotFoundError, ValueError):
        raise HTTPException(404)
    if not 1 <= index <= len(notes):
        raise HTTPException(404)
    n = notes[index - 1]
    nid = str(n.get("id") or index)
    files = sorted((folder / nid).glob("*"), key=lambda f: (len(f.stem), f.stem)) if _SAFE_NAME.match(nid) else []
    return {"title": n.get("title") or "", "url": n.get("url") or "", "author": n.get("author") or "",
            "images": [f"/api/sessions/{sid}/image/{nid}/{f.name}" for f in files if f.is_file()]}


@app.get("/api/sessions/{sid}/image/{nid}/{name}")
def note_image(sid: str, nid: str, name: str):
    if not (_SAFE_NAME.match(nid) and _SAFE_NAME.match(name)):
        raise HTTPException(404)
    try:
        f = store.path(sid) / "images" / nid / name
    except ValueError:
        raise HTTPException(404)
    if not f.is_file():
        raise HTTPException(404)
    return FileResponse(f)


@app.get("/api/suggestions")
def suggestions(ex: list[str] = Query(default=[]), more: bool = False):
    """Welcome-screen examples; ex = the ones on screen now (for 换一批)."""
    from . import suggestions as sug
    return sug.get(exclude=ex, more=more)


@app.get("/api/settings")
def get_settings():
    return settings.public()


@app.post("/api/settings")
def save_settings(req: SettingsReq):
    def merge(s):
        _merged(req, s)
        if s["backend"] == "antigravity" and not settings.find_antigravity():
            raise HTTPException(400, "未找到 Antigravity CLI（agy），请先安装并登录")
        if s["backend"] == "api" and not settings.api_ready(s):
            raise HTTPException(400, "使用大模型 API 需要填写接口地址、模型名和 API Key")
    s = settings.update(merge)
    return settings.public(s)


@app.post("/api/settings/antigravity-options")
def antigravity_options(model: str = ""):
    from . import antigravity_backend
    if not settings.valid_model(model):
        raise HTTPException(400, "Antigravity 模型名格式不正确")
    try:
        return antigravity_backend.choices(model)
    except Exception as exc:
        raise HTTPException(502, antigravity_backend._error(str(exc))) from exc


@app.post("/api/settings/test")
def test_settings(req: SettingsReq):
    from . import llm
    s = _merged(req)
    if not settings.api_ready(s):
        raise HTTPException(400, "请先填写接口地址、模型名和 API Key")
    try:
        return {"ok": True, "reply": llm.test(s)}
    except Exception as e:
        return {"ok": False, "error": llm.explain(e)}


@app.post("/api/settings/models")
def models(req: SettingsReq):
    from . import llm
    s = _merged(req)
    if not (s["api"]["base_url"] and s["api"]["api_key"]):
        raise HTTPException(400, "请先填写接口地址和 API Key")
    try:
        return {"ok": True, "models": llm.list_models(s)}
    except Exception as e:
        return {"ok": False, "error": llm.explain(e)}


@app.get("/api/status")
def status(refresh: bool = False):
    from . import twitter
    lim = scraper.limits()
    return {**_login_status(refresh), "limits": lim, "twitter_cooldown_until": twitter.cooldown_until()}


def _login_status(refresh):
    # Nothing touches Xiaohongshu before the user has accepted the usage notice.
    if not settings.notice_accepted():
        return {"logged_in": None, "needs_notice": True}
    # Checking login launches a browser. Coalesce probes across all open clients.
    with _login_lock:
        cached = _status["value"]
        if _login["proc"] is not None:
            return {**(cached or {}), "login_pending": True}
        if not refresh and cached and time.monotonic() - _status["at"] < (30 if cached.get("error") else 600):
            return cached
        if scraper.limits()["cooldown_until"] or not _status_probe.acquire(blocking=False):
            return cached or {"busy": True}
    try:
        try:
            value = scraper.status(wait_s=0)
        except TimeoutError:
            return cached or {"busy": True}
        except Exception as e:
            value = {"logged_in": None, **(cached or {}), "error": str(e)}
        with _login_lock:
            # A QR attempt can start while a status probe is ending. Its result wins.
            if _login["proc"] is not None:
                return {**(_status["value"] or {}), "login_pending": True}
            if _status["value"] is not cached:
                return _status["value"]
            _status.update(value=value, at=time.monotonic())
            return value
    finally:
        _status_probe.release()


@app.post("/api/login")
def login():
    """Open a visible Chrome window with the QR code; poll /api/login/status for the result."""
    return _start_login(_login, "login", _finish_login, "无法等待扫码结果，请重试")


@app.post("/api/login/twitter")
def twitter_login():
    return _start_login(_twitter_login, "x-login", _finish_twitter_login, "无法等待 X 登录结果，请重试")


def _start_login(state, command, finish, wait_error):
    _require_notice()
    with _login_lock:
        if server and server.should_exit:
            raise HTTPException(503, "应用正在退出，请重新打开后再登录")
        if state["proc"] is None:
            try:
                paths.DATA_DIR.mkdir(parents=True, exist_ok=True)
                p = procutil.popen(paths.cli_command(command), cwd=paths.DATA_DIR, env=paths.child_env(),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True)
            except OSError as e:
                raise HTTPException(503, f"无法启动登录程序：{e}") from e
            message = ""
            if command == "x-login":
                from . import twitter
                if twitter.manual_chrome() and twitter.login_state() != "done":
                    message = "登录后在专用 Chrome 按 ⌘Q 退出"
            state.update(state="waiting", message=message, proc=p)
            try:
                threading.Thread(target=finish, args=(p,), daemon=True).start()
            except RuntimeError:
                state.update(state="failed", message=wait_error, proc=None)
                procutil.kill_tree(p, timeout=1)
                raise HTTPException(503, wait_error)
        return {"state": state["state"], "message": state["message"]}


def _finish_login(p):
    try:
        out, _ = p.communicate()
    except OSError as e:
        out = str(e)
    with _login_lock:
        if _login["proc"] is not p:
            return
        m = re.search(r"^已登录：(.*)$", out, re.MULTILINE)
        if p.returncode == 0 and m:
            nickname = m.group(1).strip()
            _login.update(state="done", message=nickname, proc=None)
            _status.update(value={"logged_in": True, "nickname": nickname}, at=time.monotonic())
        else:
            timeout = "登录超时" in out
            details = [line for line in out.strip().splitlines() if not line.startswith("[PYI-")]
            _login.update(state="failed", proc=None, message="扫码超时（5 分钟），请再试一次" if timeout
                          else "登录没有完成：" + (details or ["未知错误"])[-1][:200])


@app.get("/api/login/status")
def login_status():
    with _login_lock:
        return {"state": _login["state"], "message": _login["message"]}


def _finish_twitter_login(p):
    from . import twitter
    try:
        out, _ = p.communicate()
    except OSError:
        out = ""
    with _login_lock:
        if _twitter_login["proc"] is not p:
            return
        done = p.returncode == 0 and "已登录 X" in out.splitlines()
        details = [line for line in out.strip().splitlines() if not line.startswith("[PYI-")]
        message = "已登录 X" if done else (details or ["X 登录没有完成，请重试。"])[-1][:200]
        # Keep the actionable failure until a subsequent browser observation changes it.
        _twitter_login.update(state="done" if done else "failed", message=message, proc=None,
                              failed_at_state=None if done else twitter.login_info())


@app.get("/api/login/twitter/status")
def twitter_login_status():
    from . import twitter
    with _login_lock:
        if _twitter_login["state"] != "waiting":
            observed, nickname = twitter.login_info()
            if (_twitter_login["state"] == "failed"
                    and _twitter_login.get("failed_at_state") != (observed, nickname)):
                _twitter_login.update(state="idle", message="")
            if _twitter_login["state"] == "failed":
                return {"state": "failed", "message": _twitter_login["message"]}
            if observed == "expired":
                return {"state": "expired", "message": "X 登录已过期"}
            if observed == "done":
                return {"state": "done", "message": "已登录 X", "nickname": nickname}
        return {"state": _twitter_login["state"], "message": _twitter_login["message"]}


@app.get("/api/ping")
def ping():
    """Lets a second launch find this already-running instance (and its version)."""
    from . import __version__
    return {"app": paths.APP_ID, "version": __version__, "profile": paths.data_profile()}


server = None       # the uvicorn.Server, set by xhs_reader.app
on_shutdown = None  # e.g. closes the native window
set_ui = None       # set by xhs_reader.app when running with a native shell: set_ui("window"|"browser")


class UiReq(BaseModel):
    mode: str


@app.get("/api/update")
def update_status():
    st = updater.status()
    st["notes_html"] = _md(st["notes"]) if st.get("notes") else ""
    return st


@app.post("/api/update/check")
def update_check():
    updater.check()
    return update_status()


@app.post("/api/update/start")
def update_start():
    """Download, verify, then quit so the helper can install and relaunch."""
    try:
        updater.start(on_ready_to_quit=lambda: (time.sleep(1.5), shutdown()))
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    return update_status()


class BrowserWindowReq(BaseModel):
    mode: str


@app.get("/api/browser-window")
def get_browser_window():
    import sys
    return {"mode": settings.load()["browser_window"], "platform": sys.platform}


@app.post("/api/browser-window")
def post_browser_window(req: BrowserWindowReq):
    if req.mode not in ("background", "visible"):
        raise HTTPException(400, "未知的浏览器窗口设置")
    settings.update(lambda s: s.update(browser_window=req.mode))
    return get_browser_window()


class WebSearchReq(BaseModel):
    enabled: bool


@app.post("/api/web-search")
def post_web_search(req: WebSearchReq):
    settings.update(lambda s: s.update(web_search=req.enabled))
    return {"enabled": s["web_search"]}


@app.get("/api/ui")
def get_ui():
    return {"native": set_ui is not None, "mode": settings.load()["ui"]}


@app.post("/api/ui")
def post_ui(req: UiReq):
    if req.mode not in ("window", "browser"):
        raise HTTPException(400, "未知的打开方式")
    settings.update(lambda s: s.update(ui=req.mode))
    if set_ui:
        set_ui(req.mode)
    return get_ui()


@app.post("/api/shutdown")
def shutdown():
    """Stop running turns and the server (the page's 退出 button, or the window closing)."""
    for cid in [c["id"] for c in agent.list_chats() if c["running"]]:
        agent.stop(cid)
    with _login_lock:
        if server:
            server.should_exit = True
        login_procs = []
        for state in (_login, _twitter_login):
            if state["proc"] is not None:
                login_procs.append(state["proc"])
                state.update(proc=None, state="idle", message="")
    for login_proc in login_procs:
        procutil.kill_tree(login_proc, timeout=1)
    if on_shutdown:
        threading.Thread(target=on_shutdown, daemon=True).start()  # don't block the response
    return {"ok": True}


if __name__ == "__main__":
    from .app import main
    main()
