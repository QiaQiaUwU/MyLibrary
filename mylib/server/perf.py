# -*- coding: utf-8 -*-
"""加载速度：压缩 + 协商缓存。

书房「加载很慢」的三个原因（v4.7.5 排查）：
  1. 没有任何压缩。书房页 HTML 约 190KB、home.js 拼起来约 380KB、阅读器 200KB，
     全量书架 JSON 在 13 万本时有十几 MB —— 局域网 / 手机上每次都原样传。
  2. 页面和 JS 一律 no-store：每次打开都整份重下，浏览器缓存完全用不上。
  3. 前端用 sessionStorage 缓存书架，但 13 万本的 JSON 远超它 5MB 的上限，setItem 静默失败，
     等于没缓存；随后的「后台静默刷新」又把整库再拉一遍、服务端再全表查一遍。

这里的办法：
  · GZip：文本类响应 ≥1KB 就压缩，JSON 通常压到 1/6~1/10。
  · 页面 / JS：no-store 改成 no-cache + ETag。内容没变时浏览器只收一个 304，
    改了代码刷新照样立刻生效（ETag 按内容算），原来「改了没效果」的顾虑不存在。
  · /api/shelf：按「数据库文件 + WAL 的修改时间 + 查询参数」做 ETag，并在内存里缓存最近几份结果。
    书库没变时第二次打开直接 304，服务端也不用再查 13 万行。
"""
import hashlib
from pathlib import Path

from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import Response

from _state import app, get_lib



def etag_of(content) -> str:
    b = content.encode('utf-8') if isinstance(content, str) else content
    return '"' + hashlib.md5(b).hexdigest() + '"'


def cached_text(request: Request, content: str, media_type: str) -> Response:
    """按内容算 ETag；浏览器带着同一个 ETag 来就回 304。"""
    tag = etag_of(content)
    headers = {'Cache-Control': 'no-cache', 'ETag': tag}
    if request.headers.get('if-none-match') == tag:
        return Response(status_code=304, headers=headers)
    return Response(content=content, media_type=media_type, headers=headers)


def _db_stamp() -> str:
    try:
        lib = get_lib()
        p = Path(lib.db_path)
        parts = []
        for f in (p, p.with_name(p.name + '-wal')):
            if f.exists():
                st = f.stat()
                parts.append(f'{st.st_mtime_ns}:{st.st_size}')
        return '|'.join(parts)
    except Exception:
        return ''


_SHELF_CACHE: dict = {}   # key -> (etag, body, media_type)
_SHELF_MAX = 6


# 书架协商缓存：v4.7.5 初版因中间件顺序把书架弄坏过，沙箱里又测不了真实请求，先停用。
# 想重新启用：在上一行加回 @app.middleware('http')，并确认它注册在 GZip 之前。
async def shelf_etag(request: Request, call_next):
    if request.method != 'GET' or request.url.path != '/api/shelf':
        return await call_next(request)
    stamp = _db_stamp()
    if not stamp:
        return await call_next(request)
    key = stamp + '?' + str(request.url.query)
    tag = '"' + hashlib.md5(key.encode('utf-8')).hexdigest() + '"'
    headers = {'Cache-Control': 'no-cache', 'ETag': tag}
    if request.headers.get('if-none-match') == tag:
        return Response(status_code=304, headers=headers)
    hit = _SHELF_CACHE.get(key)
    if hit:
        return Response(content=hit[1], media_type=hit[2], headers=headers)
    resp = await call_next(request)
    if resp.status_code != 200 or resp.headers.get('content-encoding'):
        return resp
    body = b''
    async for chunk in resp.body_iterator:
        body += chunk
    # 出错的结果（打不开库）不缓存
    if b'"error"' not in body[:400]:
        if len(_SHELF_CACHE) >= _SHELF_MAX:
            _SHELF_CACHE.pop(next(iter(_SHELF_CACHE)))
        _SHELF_CACHE[key] = (tag, body, 'application/json')
        return Response(content=body, media_type='application/json', headers=headers)
    return Response(content=body, media_type='application/json')


# 必须在 shelf_etag 之后注册。Starlette 里后注册的中间件在外层：
# v4.7.5 初版先注册 GZip、后注册 shelf_etag，结果 shelf_etag 在外层，读到的是已经压缩过的字节，
# 又当成普通 JSON（不带 Content-Encoding）发回去，浏览器解析失败 → 书房「加载失败，请检查服务」。
# 现在 GZip 在最外层：shelf_etag 处理原始 JSON，出去时统一压缩。
app.add_middleware(GZipMiddleware, minimum_size=1024)
