#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
mylib_server_v2.py — MyLibrary Web 服务 (FastAPI)
===================================================
完整功能：图书馆浏览 + 在线阅读 + AI agent + 笔记 + 全文检索 + 快速带走

用法:
  pip install fastapi uvicorn python-multipart
  python mylib_server_v2.py F:/MyLibrary
"""

import argparse, json, os, re, shutil, socket, subprocess, sys, threading, webbrowser
from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime

try:
    from fastapi import FastAPI, Query, HTTPException, Request, UploadFile, File
    from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
    import uvicorn
except ImportError:
    print('需要安装: pip install fastapi uvicorn python-multipart')
    sys.exit(1)

sys.path.insert(0, str(Path(__file__).parent))
from mylib_core import Library

APP_VERSION = '4.9.1'   # 版本号（设置页底部显示，/api/serverinfo 返回）

def _code_stamp() -> str:
    """服务端代码的指纹（mylib 下所有 .py 的路径 + 大小 + 修改时间）。
    启动时拿它跟端口上正在跑的实例比：一样 → 直接复用、秒开窗口；不一样（你覆盖了新代码）→ 关旧起新。"""
    import hashlib
    h = hashlib.md5()
    base = Path(__file__).resolve().parent.parent
    for p in sorted(base.rglob('*.py')):
        if '__pycache__' in p.parts:
            continue
        try:
            st = p.stat()
            h.update(f'{p.relative_to(base)}|{st.st_size}|{int(st.st_mtime)}'.encode('utf-8'))
        except OSError:
            pass
    return h.hexdigest()[:12]

CODE_STAMP = _code_stamp()
# v4.7.1：
#   1) mylib_server_v2.py _free_port() 杀端口前先认身份，不再误杀别的项目
#   2) 新增 pinned_authors 持久层（数据库表），置顶收藏作者不再随端口/浏览器 origin 漂移丢失
#   3) main.py 启动路径补上 migrate_db.migrate() 调用（以前只有打包 exe 路径会跑迁移）
# v4.7.2：
#   4) 每日播报订阅折叠分组改回默认收起（之前误写成默认展开）
#   5) 戳 Quill 情绪光点恢复"前两下害羞（左右摇）、第三下起开心（转圈）"的升级手感，
#      害羞摇摆动画本身也从"单次倾斜"改成真正来回摇几下
#   6) 元作者识别：修了微博/lofter 标记正则的零宽分隔符 bug（会把"微博超话"这类无关提及
#      误抓成作者名），并新增笔名/原作者/晋江/AO3/豆瓣/知乎/半次元几种同人圈常见标记——
#      只影响预览阶段的建议，合并仍要走 admin 面板人工确认才会真的改库
# v4.7.3：
#   7) find_clusters 以前"同一标记下作者取值只有一种就整组跳过"，把"全部都还是佚名、
#      只是彼此没被归一"的情况也一起跳过了——这类书是"元作者分不出"里能靠正文救回来的
#      大头，现在拆开处理：全部都是佚名/空时继续走归一（用标记本身当建议作者名）
# v4.7.4：
#   8) 元作者污染防护：同一标记下关联的已有作者名超过 8 个就整组丢弃不建议合并——
#      防的是盗版站广告/水印文字撞上提取正则、把几十个不相关作者的书糊成一个人这种事故
#   9) 去重 _split_dups 以前要求候选版本"章节数也不能比保留版少"才会清理，但章节数是
#      正文解析出来的派生指标、很容易因分章方式差异跟真实完整度对不上——这是"扫描出一堆
#      书名相似组、但执行完之后书架几乎没变化"的主因，改成只看更稳的 大小+字数，章节数
#      差距悬殊才拦下

# ============================================================
# 配置
# ============================================================
# 配置读写集中在 core/config.py
from config import load_config, save_config, static_dir, CONFIG_PATH  # noqa: E402
STATIC_DIR = static_dir()

CONFIG = load_config()
LIB: Optional[Library] = None
_HTML_CACHE = ''
# 最近一次初始化图书馆的提示（设置页/首页用来显示"为什么没就绪"）
LIB_ERROR = ''

def get_lib() -> Library:
    if LIB is None:
        raise HTTPException(status_code=503, detail='图书馆尚未配置，请到「设置 → 图书馆」填写书库路径')
    return LIB


def library_ready() -> bool:
    return LIB is not None


def read_conn(timeout: int = 30):
    """开一个独立的只读连接，专给"重活查询"（如全量书架）用。
    这样这类查询可以放到线程池里跑，不占用主连接、也不会卡住事件循环；
    配合 WAL，与后台写任务并存也安全。用完记得 close()。"""
    import sqlite3
    lib = get_lib()
    conn = sqlite3.connect(str(lib.db_path), check_same_thread=False, timeout=timeout)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA query_only = ON')
        conn.execute('PRAGMA busy_timeout = %d' % (timeout * 1000))
    except Exception:
        pass
    return conn


def _auto_backup(lib):
    """每天给 library.db 存一份自动备份（用 sqlite 备份 API，兼容 WAL），保留最近 5 份。
    这样万一简评/评分/数据丢了，可在「管理 → 找回丢失的简评」里从备份找回。后台线程跑，不挡启动。"""
    import sqlite3, glob, os, time
    try:
        root = Path(lib.root)
        db = root / 'library.db'
        if not db.exists():
            return
        now = time.time()
        existing = sorted(f for f in glob.glob(str(root / 'library.db.bak_auto_*')) if not f.endswith('.part'))
        # 20 小时内已有自动备份就跳过，避免每次开都备份
        for f in existing:
            try:
                if now - os.path.getmtime(f) < 20 * 3600:
                    return
            except Exception:
                pass
        dest = str(db) + '.bak_auto_' + time.strftime('%Y%m%d_%H%M%S')
        # v4.8.24 分段复制、段间歇一下：原来一步复制整个库（全文索引让它有几个 GB），每天第一次打开时磁盘被占满一阵
        src = sqlite3.connect(str(db)); dst = sqlite3.connect(dest + '.part')
        try:
            src.backup(dst, pages=2000, progress=lambda *a: time.sleep(0.05))
        finally:
            src.close(); dst.close()
        os.replace(dest + '.part', dest)
        # 只留最近 5 份自动备份
        for old in sorted(f for f in glob.glob(str(root / 'library.db.bak_auto_*')) if not f.endswith('.part'))[:-5]:
            try:
                os.remove(old)
            except Exception:
                pass
    except Exception:
        pass


def auto_backup_async(lib):
    import threading
    threading.Thread(target=_auto_backup, args=(lib,), daemon=True).start()


def init_library(root_str: str):
    """运行时(重新)初始化图书馆。成功 -> (True, 绝对路径)；失败 -> (False, 原因)。
    用于设置页改库路径后即时生效，无需重启。会做严格校验，避免误指到代码目录。"""
    global LIB, LIB_ERROR
    import _state as _st
    root_str = (root_str or '').strip()
    if not root_str:
        LIB_ERROR = '未填写图书馆路径'
        return False, LIB_ERROR
    root = Path(root_str)
    if not root.exists():
        LIB_ERROR = f'路径不存在：{root}'
        return False, LIB_ERROR
    if not root.is_dir():
        LIB_ERROR = f'不是文件夹：{root}'
        return False, LIB_ERROR
    if not (root / 'library.db').exists():
        LIB_ERROR = '该文件夹里没有 library.db。请填你的"书库数据"目录（放书和数据库的那个），不是代码目录。'
        return False, LIB_ERROR
    try:
        new_lib = Library(root)
        try:
            from migrate_db import migrate
            migrate(root / 'library.db')   # v4.6.1：这一步之前只有 scripts/launcher.py 会跑，main.py 的真实启动路径完全没调用过——
                                            # 意味着任何在某个功能加进 migrate_db.py 之前就建好的库，那张新表/新列永远不会补上，
                                            # 表现为聊天报 "no such table: quill_sessions" 这类错误。挪到这里：无论正常启动还是
                                            # 设置页里改库路径热切换，只要库被真正打开过一次，迁移就必然跑一次。
        except Exception as _e:
            print(f'  ⚠️  数据库迁移出错（不影响本次启动，但可能有功能因为缺表/缺列用不了）：{_e}')
        try:
            from database import open_threadsafe
            open_threadsafe(new_lib)
        except Exception:
            pass
        old = _st.LIB
        _st.LIB = new_lib
        globals()['LIB'] = new_lib
        try:
            auto_backup_async(new_lib)   # 启动时顺手存一份每日自动备份（后台、不挡启动）
        except Exception:
            pass
        try:
            if old is not None:
                old.close()
        except Exception:
            pass
        try:
            from mylib_admin import TASK_MANAGER
            TASK_MANAGER.set_state_file(root)
        except Exception:
            pass
        LIB_ERROR = ''
        return True, str(root)
    except Exception as e:
        LIB_ERROR = f'打开失败：{e}'
        return False, LIB_ERROR

# ============================================================
# 正文读取（共享，带小缓存）
# ============================================================
# 之前 books.py 调用了 _read_txt 却没定义它 —— 会 NameError 让 /content 直接 500，
# 正文加载不出来。这里集中提供，books/reader 都用它；并缓存解码结果，
# 分段取正文时不必每段都把整本重读一遍。
_TXT_CACHE: Dict[str, Any] = {}

def read_txt(path) -> str:
    raw = Path(path).read_bytes()
    for enc in ('utf-8', 'gbk', 'gb18030', 'big5', 'utf-16'):
        try:
            text = raw.decode(enc, errors='ignore')
            cn = sum(1 for c in text[:3000] if '\u4e00' <= c <= '\u9fff')
            if cn / max(len(text[:3000]), 1) > 0.05:
                return text
        except Exception:
            continue
    return raw.decode('utf-8', errors='ignore')

def read_txt_cached(path) -> str:
    key = str(path)
    try:
        sz = Path(path).stat().st_size
    except Exception:
        sz = -1
    c = _TXT_CACHE.get(key)
    if c and c[0] == sz:
        return c[1]
    text = read_txt(path)
    if len(_TXT_CACHE) > 2:
        _TXT_CACHE.clear()
    _TXT_CACHE[key] = (sz, text)
    return text

# ============================================================
# App
# ============================================================
app = FastAPI(title='MyLibrary', docs_url='/docs', redoc_url=None)


# ── 卡住自查（v4.8.24）──────────────────────────────────────────────────────
# 页面请求全在一个事件循环里处理：哪个请求卡住（等数据库锁、读大文件…），后面所有请求都跟着超时。
# 心跳协程每秒记一次时间；看门狗线程发现心跳停了 10 秒，就把所有线程正卡在哪一行写进书库目录的 _hang_report.txt，
# 一次卡顿只写一份。下次再「点什么都超时」，把这个文件发过来就能看到到底卡在哪。
_BEAT = {'t': 0.0, 'dumped': False}


async def _heartbeat():
    import asyncio
    import time as _t
    while True:
        _BEAT['t'] = _t.time()
        _BEAT['dumped'] = False
        await asyncio.sleep(1)


def _watchdog():
    import time as _t
    import traceback
    import threading as _th
    while True:
        _t.sleep(2)
        lag = _t.time() - _BEAT['t'] if _BEAT['t'] else 0
        if lag < 10 or _BEAT['dumped']:
            continue
        _BEAT['dumped'] = True
        try:
            names = {th.ident: th.name for th in _th.enumerate()}
            lines = [f'{_t.strftime("%Y-%m-%d %H:%M:%S")} 页面请求已经 {lag:.0f} 秒没有响应，各线程卡在：', '']
            for ident, frame in sys._current_frames().items():
                lines.append(f'── 线程 {names.get(ident, ident)}')
                lines.extend(x.rstrip() for x in traceback.format_stack(frame)[-12:])
                lines.append('')
            root = Path(LIB.root) if LIB else Path('.')
            with open(root / '_hang_report.txt', 'a', encoding='utf-8') as f:
                f.write('\n'.join(lines) + '\n\n')
        except Exception:
            pass


@app.on_event('startup')
async def _start_watchdog():
    import asyncio
    import threading as _th
    asyncio.get_event_loop().create_task(_heartbeat())
    _th.Thread(target=_watchdog, name='hang-watchdog', daemon=True).start()

# ── 页面路由 ─────────────────────────────────────────────────────────────────
