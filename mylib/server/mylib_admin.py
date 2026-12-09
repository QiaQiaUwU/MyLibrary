#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
mylib_admin.py — 母库管理后台任务
===================================
封装长时间运行的维护任务（去重 / AI打标签 / 作者合并 / 补全核查），
带进度追踪，供 Web 管理面板调用。

所有任务都通过 TaskManager 异步运行，前端用 SSE 拉进度。
"""

import json, os, re, sqlite3, threading, time, queue
from pathlib import Path
from datetime import datetime
from collections import defaultdict, Counter


def _lib_conn(path, row=False, timeout=60.0):
    """打开 library.db 的写连接，统一配 WAL + busy_timeout。
    关键：原来各任务用裸 sqlite3.connect()，busy_timeout 默认为 0，
    两个后台任务同时写时第二个会瞬间撞 'database is locked' 直接报错——这就是“管理任务没法并发”的根。
    配上 WAL（写不阻塞读）+ 大 busy_timeout（写写冲突时排队等待而非立刻失败），
    互不冲突的任务就能并发跑、偶发争锁也会自动等待重试。"""
    conn = sqlite3.connect(str(path), timeout=timeout, check_same_thread=False)
    try:
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('PRAGMA synchronous = NORMAL')
        conn.execute('PRAGMA busy_timeout = %d' % int(timeout * 1000))
    except Exception:
        pass
    if row:
        conn.row_factory = sqlite3.Row
    return conn


# ============================================================
# 任务管理器：跟踪后台任务状态 + 进度
# ============================================================
class Task:
    def __init__(self, task_id: str, kind: str):
        self.id = task_id
        self.kind = kind                # dedup_scan / dedup_apply / classify / merge / audit
        self.status = 'pending'         # pending / running / done / error / cancelled
        self.progress = 0               # 0-100
        self.message = ''
        self.detail = {}                # 任务特定的结果数据
        self.logs = []                  # 日志行
        self.started_at = None
        self.finished_at = None
        self.error = None
        self._cancel = threading.Event()

    def log(self, msg: str):
        line = f'[{datetime.now():%H:%M:%S}] {msg}'
        self.logs.append(line)
        if len(self.logs) > 500:
            self.logs = self.logs[-500:]
        self.message = msg

    def set_progress(self, pct: int, msg: str = None):
        self.progress = max(0, min(100, int(pct)))
        if msg:
            self.log(msg)

    def cancel(self):
        self._cancel.set()

    def is_cancelled(self):
        return self._cancel.is_set()

    def to_dict(self):
        return {
            'id': self.id, 'kind': self.kind, 'status': self.status,
            'progress': self.progress, 'message': self.message,
            'detail': self.detail, 'logs': self.logs[-50:],
            'started_at': self.started_at, 'finished_at': self.finished_at,
            'error': self.error,
        }


class TaskManager:
    def __init__(self):
        self.tasks = {}
        self._lock = threading.Lock()
        self._state_file = None  # 持久化文件路径，运行时设置

    def set_state_file(self, root):
        """设置任务状态持久化文件（母库目录下）"""
        from pathlib import Path
        self._state_file = Path(root) / '_task_state.json'
        self._load_state()

    def _load_state(self):
        """启动时读回上次的任务状态"""
        if not self._state_file or not self._state_file.exists():
            return
        try:
            import json
            data = json.loads(self._state_file.read_text(encoding='utf-8'))
            for tid, td in data.items():
                t = Task(tid, td.get('kind', ''))
                t.status = td.get('status', 'pending')
                # 上次还在 running 的，标记为"中断"
                if t.status == 'running':
                    t.status = 'interrupted'
                t.progress = td.get('progress', 0)
                t.message = td.get('message', '')
                t.detail = td.get('detail', {})
                t.started_at = td.get('started_at')
                t.finished_at = td.get('finished_at')
                self.tasks[tid] = t
        except Exception:
            pass

    def _save_state(self):
        """把任务状态写到磁盘"""
        if not self._state_file:
            return
        try:
            import json
            data = {}
            # 只保存最近 20 个任务，避免文件无限增长
            for tid, t in list(self.tasks.items())[-20:]:
                data[tid] = {
                    'kind': t.kind, 'status': t.status, 'progress': t.progress,
                    'message': t.message, 'detail': _slim_detail(t.detail),
                    'started_at': t.started_at, 'finished_at': t.finished_at,
                }
            self._state_file.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        except Exception:
            pass

    def create(self, kind: str) -> Task:
        tid = f'{kind}_{int(time.time()*1000)}'
        task = Task(tid, kind)
        with self._lock:
            self.tasks[tid] = task
        return task

    def get(self, task_id: str) -> Task:
        return self.tasks.get(task_id)

    def latest_of(self, kind: str):
        """找某类任务最近的一个（用于判断能否续跑）"""
        matches = [t for t in self.tasks.values() if t.kind == kind]
        return matches[-1] if matches else None

    def run_in_process(self, task: Task, fn_key: str, *args, on_extra=None):
        """在子进程里跑 _PROC_FUNCS 里的任务；服务进程这边一个轻量线程收进度"""
        import multiprocessing as mp
        import queue as _queue

        def _pump():
            ctx = mp.get_context('spawn')
            q, cancel_evt = ctx.Queue(), ctx.Event()
            task.status = 'running'
            task.started_at = datetime.now().isoformat()
            self._save_state()
            proc = ctx.Process(target=_proc_entry, args=(fn_key, task.id, task.kind, args, q, cancel_evt), daemon=True)
            ended = False
            try:
                proc.start()
                while True:
                    if task.is_cancelled():
                        cancel_evt.set()
                    try:
                        m = q.get(timeout=0.5)
                    except _queue.Empty:
                        if not proc.is_alive():
                            break
                        continue
                    if m[0] == 'log':
                        task.logs.append(m[1])
                        task.logs = task.logs[-500:]
                        task.message = m[1].split('] ', 1)[-1]
                    elif m[0] == 'progress':
                        task.progress, task.message = m[1], m[2] or task.message
                    elif m[0] == 'end':
                        _, st, err, pct, msg, detail, extra = m
                        task.detail = detail or {}
                        task.progress = 100 if st == 'done' else pct
                        task.message = msg
                        task.error = err
                        task.status = st
                        if extra and on_extra:
                            on_extra(extra)
                        for k, v in (extra or {}).items():
                            setattr(task, k, v)
                        ended = True
                        break
                proc.join(timeout=10)
                if not ended:
                    task.status = 'cancelled' if task.is_cancelled() else 'error'
                    if task.status == 'error':
                        task.error = f'子进程意外退出（退出码 {proc.exitcode}）'
                        task.log(task.error)
            except Exception as e:
                task.status = 'error'
                task.error = str(e)
                task.log(f'出错: {e}')
            finally:
                task.finished_at = datetime.now().isoformat()
                self._save_state()
        threading.Thread(target=_pump, daemon=True).start()
        return task

    def run_async(self, task: Task, fn, *args, **kwargs):
        def _wrap():
            _background_thread()
            task.status = 'running'
            task.started_at = datetime.now().isoformat()
            self._save_state()
            try:
                fn(task, *args, **kwargs)
                if not task.is_cancelled():
                    task.status = 'done'
                    task.progress = 100
                else:
                    # v4.8.3：原来点了「停止」的任务状态永远停在 running——任务条一直转、别的任务被互斥挡住
                    task.status = 'cancelled'
            except Exception as e:
                task.status = 'error'
                task.error = str(e)
                task.log(f'出错: {e}')
                import traceback
                task.log(traceback.format_exc()[:1000])
            finally:
                task.finished_at = datetime.now().isoformat()
                self._save_state()
        t = threading.Thread(target=_wrap, daemon=True)
        t.start()
        return task


def _slim_detail(d):
    """存盘时去掉大列表（v4.8.24）：查重的预览一份就有几千组，原来最近 20 个任务的预览全写进 _task_state.json，
    每次任务开始、结束都整份重写一遍；这些只在当次页面上用，重开软件后反正要重新扫描"""
    if not isinstance(d, dict):
        return d
    out = {k: v for k, v in d.items() if k not in ('preview', 'suspects')}
    if isinstance(out.get('history'), dict):
        out['history'] = {k: v for k, v in out['history'].items() if k != 'suspects'}
    return out


# ============================================================
# 重任务放到子进程里跑（v4.8.24）
# ============================================================
# 原来查重、去重是服务进程里的一个线程。Python 一个进程只有一把 GIL：查重整本读书、规范化、在几 MB 的字符串里找子串，
# 这些都是一次占住 GIL 很久的 C 调用；页面上每个请求（取一行数据库、拼一次 JSON）都要重新拿 GIL，
# 每次都排在它后面 —— 一个几毫秒的请求被拖成几十秒，管理页上点什么都「超时」，连「隔离区」都打不开。
# 放进子进程后服务进程的 GIL 跟它无关；子进程整体降到后台优先级（CPU 和磁盘都让着前台）。
# 进度、日志、停止通过队列来回传；查重的结果（去重要用）跑完传回服务进程。
class _QueueLogs(list):
    """task.logs：有些任务直接 task.logs.append(...)（不走 log()），子进程里也要发回服务进程"""

    def __init__(self, q):
        super().__init__()
        self._q = q

    def append(self, line):
        super().append(line)
        try:
            self._q.put(('log', str(line)))
        except Exception:
            pass


class _ProcTask:
    """子进程里给任务函数用的 Task：接口跟 Task 一样，进度和日志发回服务进程"""

    def __init__(self, tid, kind, q, cancel_evt):
        self.id, self.kind = tid, kind
        self._q, self._cancel_evt = q, cancel_evt
        # v4.8.25 原来没有 logs：「清理原处残留」里 task.logs.append 直接报错，去重做完了却显示「出错」
        self.logs = _QueueLogs(q)
        self.status = 'running'
        self.progress = 0
        self.message = ''
        self.detail = {}
        self.error = None
        self._last = 0.0

    def log(self, msg: str):
        self.message = msg
        try:
            self._q.put(('log', f'[{datetime.now():%H:%M:%S}] {msg}'))
        except Exception:
            pass

    def set_progress(self, pct: int, msg: str = None):
        self.progress = max(0, min(100, int(pct)))
        now = time.time()
        if msg:
            self.log(msg)
        if msg or now - self._last > 0.5:
            self._last = now
            try:
                self._q.put(('progress', self.progress, self.message))
            except Exception:
                pass

    def cancel(self):
        self._cancel_evt.set()

    def is_cancelled(self):
        return self._cancel_evt.is_set()


def _background_process():
    """子进程整体降到后台优先级。Windows：PROCESS_MODE_BACKGROUND_BEGIN（CPU、磁盘、内存页都让着前台）"""
    try:
        if os.name == 'nt':
            import ctypes
            k32 = ctypes.windll.kernel32
            # v4.9.1 原来用 PROCESS_MODE_BACKGROUND_BEGIN：磁盘优先级被压到「极低」，前台一用盘它就几乎停住，
            # 看起来像卡在 0%。改成「低于正常」：CPU 照样让着前台，读盘靠 fulldedup 自己限速
            k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00004000)   # BELOW_NORMAL_PRIORITY_CLASS
        elif hasattr(os, 'nice'):
            os.nice(10)
    except Exception:
        pass


def _proc_dedup_apply(task, root, groups, overrides):
    """去重 + 顺手清掉「原处残留」（以前复制入库留在微信 / 下载目录里、和书库内容完全相同的那份）"""
    import types
    scan = types.SimpleNamespace(_dedup_groups=groups)
    try:
        task_dedup_apply(task, root, scan, overrides)
    finally:
        task._dedup_groups = groups        # 带回「哪些已经处理过」，停了再点去重时跳过
    if task.is_cancelled() or task.status == 'error':
        return
    d, msg = dict(task.detail or {}), task.message
    task_clean_sources(task, root, True, 'auto')
    d['sources'] = task.detail
    task.detail = d
    task.set_progress(100, msg + ' · 原处' + task.message)


_PROC_FUNCS = {'dedup_scan': 'task_dedup_scan', 'dedup_apply': '_proc_dedup_apply',
              # v4.9.0 清理隔离区、找回也要整本读文件：一样放子进程，页面不卡
              'purge_quarantine': 'task_purge_quarantine', 'restore_unique': 'task_restore_unique',
              'empty_quarantine': 'task_empty_quarantine', 'dedup_versions': 'task_dedup_versions',
              'dedup_auto': 'task_dedup_auto',
              # v4.9.2 打标签也放子进程：一跑几天，内存、GIL 跟服务进程分开，优先级降到后台
              'classify': 'task_classify'}


def _proc_entry(fn_key, tid, kind, args, q, cancel_evt):
    """子进程入口"""
    _background_process()
    t = _ProcTask(tid, kind, q, cancel_evt)
    status, err = 'done', None
    try:
        globals()[_PROC_FUNCS[fn_key]](t, *args)
        if t.is_cancelled():
            status = 'cancelled'
        elif t.status == 'error':
            status, err = 'error', t.error
    except Exception as e:
        import traceback
        status, err = 'error', str(e)
        t.log(f'出错: {e}')
        t.log(traceback.format_exc()[:1000])
    extra = {}
    if hasattr(t, '_dedup_groups'):
        extra['_dedup_groups'] = t._dedup_groups
    try:
        q.put(('end', status, err, t.progress, t.message, t.detail, extra))
    except Exception as e:
        q.put(('end', 'error', f'结果传不回来：{e}', t.progress, t.message, {}, {}))


def _background_thread():
    """后台任务线程降到「后台模式」（v4.8.22）：CPU 和磁盘都排在前台程序后面。
    去重、整理这类任务要连续读几万个文件，原来跟前台抢磁盘，整台电脑跟着卡。
    Windows：THREAD_MODE_BACKGROUND_BEGIN 同时降低 CPU、磁盘、内存页优先级；Linux：线程 nice 调到 10。"""
    try:
        if os.name == 'nt':
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.SetThreadPriority(k32.GetCurrentThread(), 0x00010000)   # THREAD_MODE_BACKGROUND_BEGIN
        elif hasattr(os, 'setpriority') and hasattr(threading, 'get_native_id'):
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except Exception:
        pass


TASK_MANAGER = TaskManager()


# ============================================================
# 工具函数
# ============================================================
def read_book_text(filepath: Path, max_chars: int = 3000) -> str:
    """读取书籍开头（多编码兼容）。
    v4.9.2：只读文件开头一小段。原来 filepath.read_bytes() 把整本读进来（几十上百 MB 的合集也一样），
    再按几种编码把整本各解一遍、整本拆成行——打标签只要前 3000 字，却把全库十万本从头到尾读一遍；
    5 个线程同时碰上大文件就是几个 GB 内存，连着跑几天把电脑拖到黑屏死机"""
    cap = max(256 * 1024, max_chars * 8 + 64 * 1024)     # 3000 字 → 256KB；5 万字 → 约 460KB，够跳过开头的声明
    try:
        with open(filepath, 'rb') as f:
            raw = f.read(cap)
    except Exception:
        return ''
    for enc in ('utf-8', 'gbk', 'gb18030', 'big5', 'utf-16'):
        try:
            text = raw.decode(enc, errors='ignore')
            cn = sum(1 for c in text[:1000] if '\u4e00' <= c <= '\u9fff')
            if cn / max(len(text[:1000]), 1) > 0.05:
                # 跳过开头的版权/网站声明，取正文
                return _skip_header(text)[:max_chars]
        except Exception:
            continue
    return raw.decode('utf-8', errors='ignore')[:max_chars]


def _skip_header(text: str) -> str:
    """跳过文件开头的下载站声明等噪音"""
    lines = text.split('\n')
    skip_keywords = ('本书由', '更多精彩', '下载', 'www.', 'http', '请勿用于商业',
                     '仅供', '版权', '声明', '【', '★', '☆')
    start = 0
    for i, line in enumerate(lines[:20]):
        if any(kw in line for kw in skip_keywords):
            start = i + 1
    return '\n'.join(lines[start:])


# ============================================================
# 任务 1: 去重扫描
# ============================================================
_ANON_NAMES = {'佚名', '匿名', '未知', '无名', '未知作者'}


def _is_anon(author) -> bool:
    a = str(author or '').strip()
    return not a or a in _ANON_NAMES

def task_dedup_scan_legacy(task: Task, root: Path):
    """v4.8.x 的查重（按作者 + 书名分组再核对）。v4.9.0 起界面上用 task_dedup_scan（全库按正文比），这个只留给回归用例"""
    from dedup_library import _cluster_by_title, _norm_title

    db_path = root / 'library.db'
    conn = _lib_conn(db_path)
    conn.row_factory = sqlite3.Row

    task.log('开始扫描母库...')
    total = conn.execute('SELECT COUNT(*) FROM books').fetchone()[0]
    task.detail['total_books'] = total

    # v4.8.24 先顺带复核以前清掉的副本（不单独放按钮）：可疑的跟扫描结果一起列出来，可以找回
    try:
        hist = _audit_history(task, root, AUDIT_MAX_READS, 1, 8)
        if hist.get('total'):
            task.log(f"以前的去重记录 {hist['total']} 条：无误 {hist['ok']} · 可疑 {hist['suspect']} · 无法核对 {hist['unverifiable']}"
                     + (f" · 这次没轮到 {hist['pending']} 条（下次扫描接着复核）" if hist.get('pending') else ''))
    except Exception as e:
        hist = None
        task.log(f'复核以前的记录出错，跳过：{e}')
    if task.is_cancelled():
        conn.close()
        return

    groups = {'hash': [], 'title': [], 'stub': []}
    removed_ids = set()

    # 第一层：content_hash
    task.set_progress(10, '第一层：content_hash 去重...')
    hash_groups = defaultdict(list)
    for r in conn.execute('''SELECT id, title, author, file_path, file_size, word_count, raw_hash,
                                    content_hash, quality_score, is_favorite, is_read,
                                    chapter_count, extra_count
                             FROM books WHERE content_hash IS NOT NULL AND content_hash != ""'''):
        hash_groups[r['content_hash']].append(dict(r))
    for h, books in hash_groups.items():
        if len(books) < 2:
            continue
        # v4.8.11 空文件（或去掉空白后没有内容的）内容指纹都一样，原来会被当成「内容相同」归成一组——
        # 截图里「可是他长得美啊」「女钳工」「丹霄万里」「陈木」几本毫不相干的空书被并成一组、只留一本。
        # 空书之间不是重复关系，不在这里处理
        if all((b['word_count'] or 0) < 50 or (b['file_size'] or 0) < 200 for b in books):
            continue
        books.sort(key=lambda b: (b['is_favorite'] or 0, b['quality_score'] or 0, b['word_count'] or 0), reverse=True)
        groups['hash'].append({'keep': books[0], 'remove': books[1:]})
        for b in books[1:]:
            removed_ids.add(b['id'])

    # 第二层：同作者书名相似
    task.set_progress(40, '第二层：同作者书名相似去重...')
    author_books = defaultdict(list)
    for r in conn.execute('''SELECT id, title, author, file_path, file_size, word_count, raw_hash,
                                    quality_score, is_favorite, is_read,
                                    chapter_count, extra_count
                             FROM books WHERE author IS NOT NULL AND author != ""'''):
        # v4.8.23 佚名不按「同作者」比书名：佚名不是一个人，几千本互相比书名既慢又容易撞名误判。
        # 佚名和有作者的同名书在第四层比，按正文在第五层找
        if _is_anon(r['author']):
            continue
        author_books[r['author']].append(dict(r))

    for author, books in author_books.items():
        books = [b for b in books if b['id'] not in removed_ids]
        if len(books) < 2:
            continue
        for cluster in _cluster_by_title(books):
            if len(cluster) < 2:
                continue
            # v4.7 修复：以前是"整组只挑字数最长的一本当基准，其余每本都只跟这一本比"——
            # 如果组里混进一本字数差很远的"完结版/合集"，会把基准"抢走"，导致组内真正接近的
            # 那几本互相之间从没被比较过，反而漏判（截图里"交易沦陷"×5、"本能游戏"×3 就是这样漏的：
            # 80000 和 81000 字这两本明明该判重，但组里还有一本 200000 字的，基准变成它，
            # 80000/81000 各自跟 200000 比差距都超 20%，谁都没跟谁比过）。
            # 改成组内两两比较字数接近度（并查集），字数相近的自动聚成一小组，各聚一个基准，
            # 不再被组里的"离群大部头"抢走比较对象。
            n = len(cluster)
            parent = list(range(n))
            def find(x):
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x
            def union(x, y):
                rx, ry = find(x), find(y)
                if rx != ry:
                    parent[ry] = rx
            for i in range(n):
                for j in range(i + 1, n):
                    wc1, wc2 = cluster[i]['word_count'] or 1, cluster[j]['word_count'] or 1
                    # v4.8.13 原来字数差 20% 以上就不比：同一本书的 70% 残本和全本永远进不了一组，两本一直都在。
                    # 现在差得再多也放进一组（不到 5% 的归第三层「残章」），删不删交给正文核对：
                    # 短的那本内容全在长的那本里才清，对不上、核对不了都两本留着
                    if min(wc1, wc2) / max(wc1, wc2) >= 0.05:
                        union(i, j)
            sub = defaultdict(list)
            for i in range(n):
                sub[find(i)].append(cluster[i])
            for members in sub.values():
                if len(members) < 2:
                    continue
                members.sort(key=lambda b: (b['is_favorite'] or 0, b['quality_score'] or 0, b['word_count'] or 0), reverse=True)
                best, dups = members[0], members[1:]
                groups['title'].append({'keep': best, 'remove': dups})
                for b in dups:
                    removed_ids.add(b['id'])

    # 第三层：空壳残章
    task.set_progress(70, '第三层：空壳/残章清理...')
    for author, books in author_books.items():
        books = [b for b in books if b['id'] not in removed_ids]
        for cluster in _cluster_by_title(books):
            if len(cluster) < 2:
                continue
            max_wc = max(b['word_count'] or 0 for b in cluster)
            if max_wc < 1000:
                continue
            best = max(cluster, key=lambda b: (b['word_count'] or 0))
            stubs = [b for b in cluster if b['id'] != best['id']
                     and (b['word_count'] or 0) < max_wc * 0.05 and b['id'] not in removed_ids]
            if stubs:
                groups['stub'].append({'keep': best, 'remove': stubs})
                for b in stubs:
                    removed_ids.add(b['id'])

    # 第四层：佚名/空作者跨状态去重——佚名或空作者的书 vs 有作者的同名书，前三层按作者 key 分组时照不了面，这里补上。
    # 只处理前三层完全没碰过的书（避免重叠、避免数据迁移链断裂），且仅在"同一规范化书名 + 恰好 1 个真实作者
    # + 至少 1 本佚名/空作者"时合并：真实作者锚定身份，佚名那些多半就是丢了作者的同一本。全佚名(无真实作者锚)
    # 的同名书容易撞名、稳妥不在这里合并（佚名互重仍由第二层按字数接近处理）。≥2 个真实作者也跳过。
    # keep/remove 先随便放，交给 _refine 按文件大小/章节重排；且有"不确定就并存"兜底，撞名也不会误删。
    task.set_progress(78, '第四层：佚名/空作者跨状态去重...')
    grouped_ids = set()
    for _ly in ('hash', 'title', 'stub'):
        for _g in groups[_ly]:
            grouped_ids.add(_g['keep']['id'])
            grouped_ids.update(b['id'] for b in _g['remove'])
    ANON_SET = {'佚名', '匿名', '未知', '无名', '未知作者'}
    title_pool = defaultdict(list)
    for r in conn.execute('''SELECT id, title, author, file_path, file_size, word_count, raw_hash,
                                    quality_score, is_favorite, is_read, chapter_count, extra_count
                             FROM books'''):
        if r['id'] in grouped_ids:
            continue
        nt = _norm_title(r['title'] or '')
        if not nt:
            continue
        title_pool[nt].append(dict(r))
    cross_added = 0
    for nt, bks in title_pool.items():
        if len(bks) < 2 or len(bks) > 60:   # >60 多半是规范化撞名的噪声组，跳过留人工
            continue
        real_authors = set()
        anon_n = 0
        for b in bks:
            a = (b['author'] or '').strip()
            if a and a not in ANON_SET:
                real_authors.add(a)
            else:
                anon_n += 1
        if len(real_authors) != 1 or anon_n == 0 or len(nt) < 2:
            continue
        # v4.8.0：和第二层一样要求字数接近（差 20% 以内）。原来这一层不看字数：
        # 佚名的短篇《重生》5 万字 和 某作者的《重生》80 万字 只因为同名就进一组，
        # 短的那本大小、字数都不如长的，会被当成残缺副本清掉。
        for members in _wc_subgroups(bks):
            has_real = any((b['author'] or '').strip() not in ANON_SET and (b['author'] or '').strip() for b in members)
            has_anon = any(not (b['author'] or '').strip() or (b['author'] or '').strip() in ANON_SET for b in members)
            if len(members) < 2 or not (has_real and has_anon):
                continue
            groups['title'].append({'keep': members[0], 'remove': members[1:]})
            for b in members[1:]:
                removed_ids.add(b['id'])
            cross_added += 1
    if cross_added:
        task.log(f'第四层跨状态：又找出 {cross_added} 组佚名漏掉作者、与有作者版同名的重复')

    # 第五层（v4.8.14）：按正文找——书名、作者都对不上，开头内容却高度重合的（改名的、文件名乱的、作者填错的）。
    # MinHash 签名找候选，候选组交给下面 _refine 的正文核对决定删不删；前几层已经分了组的不再管
    try:
        added = _content_layer(task, conn, root, groups)
        if added:
            task.log(f'第五层按正文：又找出 {added} 组书名不同、内容相同的候选（删不删由正文核对决定）')
    except Exception as e:
        task.log(f'按正文找候选出错，跳过这一层：{e}')

    n_merged = _merge_overlapping(groups)
    if n_merged:
        task.log(f'有 {n_merged} 处同一本书被分进了两个组：已并成一组一起核对，免得一组清它、另一组拿它当保留版')

    # 章节数据覆盖率：判断用户是否已经跑过『完结识别』（它会把 chapter_count 存进库）
    try:
        ch_have = conn.execute("SELECT COUNT(*) FROM books WHERE chapter_count IS NOT NULL").fetchone()[0]
    except Exception:
        ch_have = 0
    # v4.8.0：必须在关连接之前查。原来写在 conn.close() 后面，查询抛的异常被 _ids_with_user_data 吞掉，
    # 得到空集合 —— v4.7.5 的「有阅读痕迹的优先保留」实际从没生效过。
    ud = _ids_with_user_data(conn)
    conn.close()
    n_hash = sum(len(g['remove']) for g in groups['hash'])
    n_title = sum(len(g['remove']) for g in groups['title'])
    n_stub = sum(len(g['remove']) for g in groups['stub'])
    total_remove = n_hash + n_title + n_stub

    # v4.7.5：标出「有你阅读痕迹」的书（划线/笔记/书签/进度/日记）。
    # 原来保留哪版只看收藏、大小、章节 —— 你在上面划了几十条线的那本，
    # 可能因为文件小一点被判成副本清掉；划线只在保留版一条都没有时才搬，否则就丢了。
    for _ly in ('hash', 'title', 'stub'):
        for _g in groups[_ly]:
            for b in [_g['keep']] + _g.get('keep_extra', []) + _g['remove']:
                b['_ud'] = 1 if b['id'] in ud else 0

    task.set_progress(85, '数章节，挑最全的版本保留...')
    vstat = _refine_keep_by_chapters(groups, root, task=task)
    if task.is_cancelled():
        return
    if vstat and vstat.get('reads'):
        task.log(f"正文核对：读了 {vstat['reads']} 本，{vstat['hits']} 组用了上次的结果")
    # v4.8.25 「都保留」的各是什么原因：未核对（这次没读到）/ 内容不同 / 比保留版全 / 读不了…
    kept_why = Counter()
    for ly in ('hash', 'title', 'stub'):
        for g in groups[ly]:
            for b in g.get('keep_extra', []):
                kept_why[b.get('_chk') or '其他'] += 1
    task.detail['kept_why'] = dict(kept_why)
    _apply_exemptions(root, groups)
    # refine 之后重新统计：不确定的版本已挪进 keep_extra 一并保留，按真正会清理的 remove 重算
    n_hash = sum(len(g['remove']) for g in groups['hash'])
    n_title = sum(len(g['remove']) for g in groups['title'])
    n_stub = sum(len(g['remove']) for g in groups['stub'])
    total_remove = n_hash + n_title + n_stub
    # 给每组一个稳定编号 gid（顺序与 _build_preview / apply 遍历一致），供前端手动指定保留项
    _gid = 0
    for _layer in ('hash', 'title', 'stub'):
        for _g in groups[_layer]:
            _g['gid'] = _gid; _gid += 1
    preview = _build_preview(groups, root=root, limit=3000)

    # 统计异常组数量
    anomaly_count = sum(1 for p in preview if p.get('anomaly'))

    task.detail.update({
        'total_books': total,
        'dup_hash': n_hash,
        'dup_title': n_title,
        'dup_stub': n_stub,
        'total_removable': total_remove,
        'after_dedup': total - total_remove,
        'anomaly_count': anomaly_count,
        'chapters_ready': ch_have,
        'preview': preview,
        'history': hist,
    })
    # 把完整去重组缓存到任务，供 apply 用
    task._dedup_groups = groups
    msg = f'扫描完成：可清理 {total_remove} 本，清理后剩 {total - total_remove} 本'
    if vstat:
        st = _save_dedup_round(root, vstat)
        task.detail['verify'] = st
        if st['left']:
            # 一轮只核对 VERIFY_MAX_READS 本正文，剩下的两本都留；核对过的有缓存，再点扫描就是下一轮
            msg = (f"第 {st['round']} 轮：本轮核对 {num_cn(st['fresh'])} 对 · 已核对 {num_cn(st['done'])} / {num_cn(st['need'])} 对 · "
                   f"还剩 {num_cn(st['left'])} 对　可清理 {total_remove} 本")
            task.detail['unverified'] = st['left']
        else:
            msg = f"正文已全部核对（{num_cn(st['need'])} 对，第 {st['round']} 轮）　可清理 {total_remove} 本，清理后剩 {total - total_remove} 本"
        if st.get('missing'):
            msg += f"　{num_cn(st['missing'])} 条书库记录的文件早就不在磁盘上了（标「文件不在·清记录」）：去重时只删这条空记录，不动任何文件"
    if anomaly_count:
        msg += f'（⚠️ {anomaly_count} 组疑似异常，已标红，请检查）'
    if ch_have < total * 0.3:
        msg += '　提示：先跑一遍「完结识别」会统计章节，查重挑保留版本会更准。'
    task.set_progress(100, msg)


def _wc_subgroups(books, tol=0.20):
    """把一组书按字数接近（两两相差 < tol）用并查集分成小组。"""
    n = len(books)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n):
        for j in range(i + 1, n):
            w1, w2 = books[i]['word_count'] or 1, books[j]['word_count'] or 1
            if abs(w1 - w2) / max(w1, w2) < tol:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    sub = defaultdict(list)
    for i in range(n):
        sub[find(i)].append(books[i])
    return list(sub.values())


def _eff_chapters(b):
    # 取这本书的有效章节/番外（优先库里存的 chapter_count，其次现场数的 _ch）；防误数
    ch = b.get('chapter_count')
    ex = b.get('extra_count')
    if ch is None:
        ch = b.get('_ch')
    if ex is None:
        ex = b.get('_ex')
    ch = ch or 0
    ex = ex or 0
    return (0 if ch > 3000 else ch), (0 if ex > 60 else ex)


def _dup_comp(b):
    ch, ex = _eff_chapters(b)
    return {'sz': b.get('file_size') or 0, 'ch': ch,
            'wc': b.get('word_count') or 0, 'ex': ex,
            'fav': b.get('is_favorite') or 0}


def _has_positional_data(conn, bid) -> bool:
    for tbl in ('highlights', 'reading_notes', 'bookmarks', 'reading_progress'):
        try:
            if conn.execute(f'SELECT 1 FROM {tbl} WHERE book_id=? LIMIT 1', (bid,)).fetchone():
                return True
        except Exception:
            pass
    return False


def _ids_with_user_data(conn) -> set:
    ids = set()
    for tbl in ('highlights', 'reading_notes', 'bookmarks', 'reading_progress', 'reading_diary'):
        try:
            ids.update(r[0] for r in conn.execute(f'SELECT DISTINCT book_id FROM {tbl}'))
        except Exception:
            pass
    return ids


def _eff_wc(b):
    """这本书大概有多少字。优先用库里的字数（去空白后的字符数，和编码无关）；
    字数和文件大小明显对不上（过时、灌水、没算出来）时，用大小估一个。"""
    wc = b.get('word_count') or 0
    sz = b.get('file_size') or 0
    if sz > 0 and (wc > sz or wc < sz / 6):
        return int(sz / 3)
    return wc


def _dup_keyval(b):
    # 选「保留哪版」：有阅读痕迹 > 收藏 > 非空 > 有效字数 > 章节 > 大小 > 番外。
    # v4.8.4：原来以文件大小为主——同样的内容 UTF-8 比 GBK 大一半，一本 UTF-8 的残本会压过 GBK 的全本。
    # 现在比字数（和编码无关）；字数不可信时才退回用大小估。
    m = _dup_comp(b)
    not_empty = 0 if (m['sz'] < 8 * 1024 or _eff_wc(b) <= 0) else 1
    # v4.8.13 最全的优先。原来「有阅读痕迹 / 收藏」排第一，会为了保住笔记留下残本；
    # 现在笔记、划线、收藏、评分都会搬到保留版（位置按原文重新对上），所以只看全不全
    return (not_empty, _eff_wc(b), m['ch'], m['ex'], m['sz'], b.get('_ud', 0), m['fav'])


_BODY_NOISE = re.compile(r'[\W_]+', re.UNICODE)


# 章节标题行（「第一章 初遇」「第1章」「Chapter 3」「001.」）和网站广告 / 水印行：同一本书不同来源最常见的差别就在这几行
_HEAD_LINE = re.compile(r'^\s*(第\s*[0-9０-９零〇一二两三四五六七八九十百千万]+\s*[章节回卷集部篇幕]|chapter\s*\d+|[0-9０-９]{1,4}\s*[、.．])', re.I)
_AD_LINE = re.compile(r'https?://|www\.|\.(com|net|org|cc|cn)\b|小说网|整理|首发|txt下载|手机阅读|本书来自|更多精彩|求收藏|求月票|求推荐', re.I)


def _strip_noise_lines(t: str) -> str:
    """v4.8.25 去掉章节标题行、广告 / 水印行：原来取样正好落在「第一章」和「第1章」这种地方就判「内容不同」"""
    out = []
    for line in t.splitlines():
        s_ = line.strip()
        if not s_:
            continue
        if len(s_) <= 40 and _HEAD_LINE.match(s_):
            continue
        if len(s_) <= 80 and _AD_LINE.search(s_):
            continue
        out.append(s_)
    return '\n'.join(out)


def _norm_text(t: str) -> str:
    """v4.8.23 核对用的规范化：全角半角统一（NFKC），去掉空白和所有标点。
    原来只去空白：一版用全角逗号、一版用半角，或者一版「」一版“”，同一本书就判成「内容不同」两本都留"""
    import unicodedata
    return _BODY_NOISE.sub('', unicodedata.normalize('NFKC', _strip_noise_lines(t)))


def _norm_body(fp, cap=12_000_000):
    """整本读进来、规范化（见 _norm_text），用来核对「短的那本是不是长的那本的一部分」。"""
    try:
        with open(fp, 'rb') as f:
            raw = f.read(cap)
    except Exception:
        return ''
    for enc in ('utf-8', 'gb18030', 'big5', 'utf-16'):
        try:
            return _norm_text(raw.decode(enc))
        except Exception:
            continue
    return _norm_text(raw.decode('utf-8', errors='ignore'))


def _contained(short_txt: str, long_txt: str) -> bool:
    """短的那本是不是长的那本的一部分（v4.8.12 收紧）。

    原来只在短本 20%/40%/60%/80% 处各取 30 字、4 段中 3 段找得到就算。问题：
      · 80% 以后不查——番外、后记、结尾几章一般就在最后，短本恰好多出这几章时照样被判「包含」、被清掉；
      · 4 段里允许 1 段对不上，等于允许短本有四分之一的内容长本里没有。
    现在：从 3% 到 97% 均匀取 16 段、每段 40 字，**最后 15% 里取的几段必须全部找得到**，
    其余最多允许 1 段对不上（给网站水印、换了个标点留余地）。"""
    n = len(short_txt)
    if n < 400 or not long_txt:
        return False
    k = 16
    fracs = [0.03 + (0.97 - 0.03) * x / (k - 1) for x in range(k)]
    miss = 0
    for f in fracs:
        i = min(int(n * f), max(0, n - 40))
        # v4.8.23 这一段正好压在网站插的水印、一行广告上时，往前后挪一点再找一次（两本内容不同时挪了也找不到）
        if any(short_txt[j:j + 40] in long_txt for j in (i, min(i + 60, max(0, n - 40)), max(0, i - 60))):
            continue
        if f >= 0.85:
            return False                   # 结尾那段长本里没有：短本多出了东西，不能清
        miss += 1
        if miss > 1:
            return False
    return True


# ── 正文核对的节奏（v4.8.22）──
# 原来一次扫描把所有候选组的正文整本读一遍（预算 10 亿本），书多的时候要连续读几十 GB：
# 磁盘被占满、Windows 文件缓存被冲掉、杀毒软件每个文件都扫一遍，整台电脑卡死；这一段还不更新进度、点停止也停不下来。
# 现在：① 核对结果按两本书文件的哈希记进库里，书没变下次直接用，不再读；
#      ② 每读 VERIFY_BATCH 本歇 VERIFY_PAUSE 秒，把磁盘让出来；
#      ③ 一次扫描最多读 VERIFY_MAX_READS 本，剩下的组标「未核对」、两本都留（跟读不了正文时一样，不会误删），
#         再点一次扫描接着往下核对。
VERIFY_BATCH = 200
VERIFY_PAUSE = 0.5
# 一轮最多读这么多本正文（v4.8.26 改回 4000，分轮跑）。没轮到的「未核对」两本都留；
# 核对结果记在库里，再点一次扫描就是下一轮，接着往下核对。去重卡片的进度条显示「已核对 / 要核对」的对数，
# 不再是「去重跑完过一次」就满格
VERIFY_MAX_READS = 10 ** 9     # v4.8.31 不再分轮：一次核对完；中途停了，核对过的都记着，再点扫描接着往下
# 核对规则改了就换一张表：按旧规则得出的结果不能再拿来用（v4.8.23 起去标点、挪位重找）
VERDICT_TABLE = 'dedup_verdict_v3'     # v4.8.25 去掉章节标题行、广告行后再比


class _Verifier:
    """正文核对：读正文（限量、分批歇一下）+ 记住核对结果"""

    def __init__(self, root, task=None, max_reads=None):
        self.root = Path(root)
        self.task = task
        self.max_reads = VERIFY_MAX_READS if max_reads is None else max_reads
        self.reads = 0
        self.hits = 0
        self.capped = 0
        self.need = 0          # 这次扫描里要按正文核对的对数
        self.fresh_n = 0       # 这一轮新核对的对数
        self.unread = 0        # 读不出正文的（v4.8.28 结果也记住：下次不再整本重读）
        self.missing = 0       # v4.8.28 书库记录还在、文件已经不在磁盘上的：没法核对，不算进「要核对」
        self.cache = {}
        self.fresh = {}
        self.lens, self.fresh_lens = {}, {}     # v4.8.31 每本规范化后正文多长：组内按长短排序要用，算过就记住
        try:
            conn = _lib_conn(self.root / 'library.db')
            conn.execute(f'CREATE TABLE IF NOT EXISTS {VERDICT_TABLE} (short_hash TEXT, long_hash TEXT, verdict TEXT, '
                         'PRIMARY KEY (short_hash, long_hash))')
            conn.execute('CREATE TABLE IF NOT EXISTS dedup_len (k TEXT PRIMARY KEY, n INTEGER)')
            self.cache = {(a, b): v for a, b, v in conn.execute(f'SELECT short_hash, long_hash, verdict FROM {VERDICT_TABLE}')}
            self.lens = {k: n for k, n in conn.execute('SELECT k, n FROM dedup_len')}
            conn.commit()
            conn.close()
        except Exception:
            self.cache = {}

    @staticmethod
    def _id(b):
        # v4.8.28 没有 raw_hash 的书原来不进缓存，每次扫描都整本重读。退一步用「路径 + 大小」认这本书（文件换了大小也会变）
        h = b.get('raw_hash') or ''
        if h:
            return h
        fp = b.get('file_path') or ''
        return f"p:{fp}:{b.get('file_size') or 0}" if fp else ''

    @classmethod
    def _key(cls, v, keep):
        a, b = cls._id(v), cls._id(keep)
        return (a, b) if a and b else None

    def cached(self, v, keep):
        k = self._key(v, keep)
        hit = self.cache.get(k) if k else None
        if hit:
            self.hits += 1
        return hit

    def remember(self, v, keep, verdict):
        k = self._key(v, keep)
        if k:
            self.cache[k] = verdict
            self.fresh[k] = verdict

    def exhausted(self):
        return self.reads >= self.max_reads

    def length(self, b):
        k = self._id(b)
        return self.lens.get(k) if k else None

    def set_length(self, b, n):
        k = self._id(b)
        if k:
            self.lens[k] = n
            self.fresh_lens[k] = n

    def body(self, rel):
        self.reads += 1
        if self.reads % VERIFY_BATCH == 0:
            self.save()
            time.sleep(VERIFY_PAUSE)
        return _norm_body(self.root / rel)

    def save(self):
        if self.fresh_lens:
            try:
                conn = _lib_conn(self.root / 'library.db')
                conn.execute('CREATE TABLE IF NOT EXISTS dedup_len (k TEXT PRIMARY KEY, n INTEGER)')
                conn.executemany('INSERT OR REPLACE INTO dedup_len(k, n) VALUES(?, ?)', list(self.fresh_lens.items()))
                conn.commit()
                conn.close()
                self.fresh_lens = {}
            except Exception:
                pass
        if not self.fresh:
            return
        try:
            conn = _lib_conn(self.root / 'library.db')
            conn.executemany(f'INSERT OR REPLACE INTO {VERDICT_TABLE}(short_hash, long_hash, verdict) VALUES(?, ?, ?)',
                             [(a, b, v) for (a, b), v in self.fresh.items()])
            conn.commit()
            conn.close()
            self.fresh = {}
        except Exception:
            pass


_CHK_LABEL = {'remove': '内容包含', 'fuller': '比保留版全', 'extra': '内容不同'}


def num_cn(n) -> str:
    return f'{int(n or 0):,}'


def _save_dedup_round(root, vstat) -> dict:
    """记下这一轮核对到哪了（v4.8.26）：第几轮、要核对多少对、已核对多少、还剩多少。
    上一轮还有剩的，这一轮就是「第 N+1 轮」；上一轮已经核对完（或者第一次扫），从第 1 轮算"""
    need = int(vstat.get('need') or 0)
    left = int(vstat.get('capped') or 0)
    # v4.8.28 读不了正文的也算「核对过了」（结果记住了，两本都留，下次不再重读）。原来从「已核对」里扣掉，
    # 这几百对永远核对不了，进度条永远停在九成，下面却写着「已全部核对」
    st = {'need': need, 'left': left, 'done': max(0, need - left),
          'fresh': int(vstat.get('fresh') or 0), 'unread': int(vstat.get('unread') or 0),
          'missing': int(vstat.get('missing') or 0),
          'round': 1, 'at': datetime.now().isoformat(timespec='seconds')}
    try:
        conn = _lib_conn(Path(root) / 'library.db')
        conn.execute('CREATE TABLE IF NOT EXISTS dedup_progress (k TEXT PRIMARY KEY, v TEXT)')
        r = conn.execute("SELECT v FROM dedup_progress WHERE k='state'").fetchone()
        prev = json.loads(r[0]) if r else None
        if prev and prev.get('left'):
            st['round'] = int(prev.get('round') or 1) + 1
        conn.execute("INSERT OR REPLACE INTO dedup_progress(k, v) VALUES('state', ?)", (json.dumps(st, ensure_ascii=False),))
        conn.commit()
        conn.close()
    except Exception as e:
        st['save_error'] = str(e)        # v4.8.29 原来出错不吭声：卡片上的进度条一直停在上一次的数
    return st


def dedup_progress(root) -> dict:
    """去重卡片进度条用：上一轮扫描记下的核对进度；没扫过返回 None"""
    # 只读、只等 1 秒：这是页面请求里调用的，不能建表（建表要写锁，后台任务占着时会把整个事件循环卡住）
    try:
        conn = sqlite3.connect(str(Path(root) / 'library.db'), timeout=1.0)
        try:
            r = conn.execute("SELECT v FROM dedup_progress WHERE k='state'").fetchone()
        finally:
            conn.close()
        return json.loads(r[0]) if r else None
    except Exception:
        return None


def dedup_index_progress(root) -> dict:
    """v4.9.2 去重卡片：新版去重还没完整扫完过一轮时，显示「已取指纹多少本」——读过的都存在 _dedup_index.db，
    停了、死机了下次接着读。原来这一格显示的是 v4.8 旧版留下的「已全部核对」，看不出新版跑到哪了"""
    f = Path(root) / '_dedup_index.db'
    if not f.exists():
        return None
    try:
        conn = sqlite3.connect(f'file:{f.as_posix()}?mode=ro', uri=True, timeout=1.0)
        try:
            meta = dict(conn.execute('SELECT k, v FROM meta').fetchall())
            n = conn.execute("SELECT COUNT(*) FROM doc WHERE ident != 'unreadable'").fetchone()[0]
        finally:
            conn.close()
        return {'indexed': n, 'scanned_at': meta.get('scanned_at'), 'indexed_at': meta.get('indexed_at')}
    except Exception:
        return None


def _rank(b):
    return (0 if b.get('_gone') else 1,) + _dup_keyval(b)


def _group_split(allb, root, verifier):
    """v4.8.31 一组里的书两两按正文比，不再只跟一本「保留版」比。
    原来先按字数挑一本当保留版、其余每本只跟它比一次：保留版挑错了（没章节标题的合集、删减版…），
    同一版本的几份拷贝跟它都对不上、彼此又不比，全成了「并存」；比保留版全的那本也只能并存。
    现在：
      ① 每本读一次正文，按规范化后的长短从长到短排；
      ② 依次看每一本：它的内容整本在前面「留下」的某一本里 → 清（记下清进了哪一本，阅读记录搬过去）；
         不在任何一本里 → 它也留下，成为后面的书要比的对象。
    于是留下来的是「谁也不包含它」的那几本：同一版本只留最全的一份，真不同的版本各留一份；
    清掉的每一本都直接核对过「整本在某本留下的书里」，不靠传递、不靠猜。
    读不了的、不是 txt 的、这次没轮到核对的：都留着，不清。文件早就不在了的空记录：有书留下时清掉这条记录"""
    live = [b for b in allb if not b.get('_gone')]
    gone = [b for b in allb if b.get('_gone')]
    txt = {}

    def text(b):
        if id(b) not in txt:
            t = verifier.body(b['file_path']) if verifier else _norm_body(root / b['file_path'])
            txt[id(b)] = t
            if verifier:
                verifier.set_length(b, len(t))        # 读不出来的记 0：下次不再整本重读
        return txt[id(b)]

    def inside(a, k):
        """a 整本在 k 里？True / False / 'cap'（这次读够了，没核对）/ None（读不了）"""
        if verifier:
            verifier.need += 1
        hit = verifier.cached(a, k) if verifier else None
        if hit == 'unread':
            return None
        if hit:
            return hit == 'remove'
        if verifier and verifier.exhausted() and (id(a) not in txt or id(k) not in txt):
            if verifier.capped is not None:
                verifier.capped += 1
            return 'cap'
        ta, tk = text(a), text(k)
        if not ta or not tk:
            if verifier:
                verifier.unread += 1
                verifier.remember(a, k, 'unread')
            return None
        ok = len(ta) <= len(tk) * 1.02 and _contained(ta, tk)
        if verifier:
            verifier.remember(a, k, 'remove' if ok else ('fuller' if len(ta) > len(tk) and _contained(tk, ta) else 'extra'))
            verifier.fresh_n += 1
        return ok

    is_txt = lambda b: str(b.get('file_path', '')).lower().endswith('.txt')
    keep_extra, remove, cand = [], [], []
    for b in live:
        if not is_txt(b):
            b['_chk'] = '未核对'
            keep_extra.append(b)
            continue
        n = verifier.length(b) if verifier else None
        if n is None:
            if verifier and verifier.exhausted():
                b['_chk'] = '未核对'
                if verifier.capped is not None:
                    verifier.capped += 1
                keep_extra.append(b)
                continue
            n = len(text(b))
        if n <= 0:
            b['_chk'] = '读不了'
            keep_extra.append(b)
            continue
        b['_len'] = n
        cand.append(b)
    cand.sort(key=lambda b: (b['_len'], _rank(b)), reverse=True)
    kept = []
    for b in cand:
        into, unsure = None, False
        for k in kept:
            r = inside(b, k)
            if r is True:
                into = k
                break
            if r == 'cap':
                unsure = True
        if into is not None:
            b['_into'] = into
            b['_verified'] = True
            remove.append(b)
        elif unsure:
            b['_chk'] = '未核对'          # 这次没轮到跟前面的比：先留着，下次接着比
            keep_extra.append(b)
        else:
            kept.append(b)
    pool = kept or [b for b in live] or list(allb)
    keep = max(pool, key=_rank)
    for b in kept:
        if b is not keep:
            b['_chk'] = '另一版本'           # 谁也不包含它：真不同的版本，留着
            keep_extra.insert(0, b)
    for b in remove:
        b['_chk'] = '内容包含' if b['_into'] is keep else '含在另一版'
    keep.pop('_chk', None)
    keep_extra = [b for b in keep_extra if b is not keep]
    for b in gone:
        if b is keep:
            continue
        if kept:
            b['_chk'] = '文件不在·清记录'
            b['_into'] = keep
            if verifier:
                verifier.missing += 1
            remove.append(b)
        else:
            b['_chk'] = '文件不在'
            keep_extra.append(b)
    return keep, keep_extra, remove


def _merge_overlapping(groups) -> int:
    """v4.8.29 同一本书出现在两个组里（第一层内容相同组的保留版，又被第二层按书名分进另一组；第二层的保留版又进了第三层残章组…）：
    两组各自挑保留版，可能一组要清它、另一组又拿它当保留版去清别人——两本都没了；显示上也会自相矛盾
    （截图里「比保留版全」却标着清理）。现在凡是有同一本书的组并成一组，每本只出现一次，整组一起核对正文"""
    allg = [(ly, g) for ly in ('hash', 'title', 'stub') for g in groups[ly]]
    parent = list(range(len(allg)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    owner, merged = {}, 0
    for i, (_, g) in enumerate(allg):
        for b in [g['keep']] + g.get('keep_extra', []) + g['remove']:
            j = owner.setdefault(b['id'], i)
            if j != i and find(i) != find(j):
                parent[find(i)] = find(j)
                merged += 1
    if not merged:
        return 0
    comps = defaultdict(list)
    for i in range(len(allg)):
        comps[find(i)].append(i)
    new = {'hash': [], 'title': [], 'stub': []}
    for idx in sorted(comps.values(), key=min):
        if len(idx) == 1:
            ly, g = allg[idx[0]]
            new[ly].append(g)
            continue
        seen, members = set(), []
        for i in idx:
            g = allg[i][1]
            for b in [g['keep']] + g.get('keep_extra', []) + g['remove']:
                if b['id'] not in seen:
                    seen.add(b['id'])
                    members.append(b)
        lys = {allg[i][0] for i in idx}
        ng = {'keep': members[0], 'remove': members[1:]}
        if all(allg[i][1].get('src') == 'content' for i in idx):
            ng['src'] = 'content'
        new['hash' if lys == {'hash'} else 'title'].append(ng)     # 混了书名组的要核对正文
    groups.update(new)
    return merged


def _refine_keep_by_chapters(groups, root, limit_per=400, task=None, max_reads=None):
    """在每个重复组里挑'最全'的那本保留。
    优先用『完结识别』已经算好并存进库的 chapter_count / extra_count（可靠、且不限组数）；
    没有存过的，才现场数一遍（仍限 limit_per，避免太慢）。这样'先补章节再查重'就生效了。"""
    from chapter_counter import count_chapters

    # v4.8.11 原来一次扫描只核对 1500 本的正文，剩下一万多组全靠字数猜。现在书名相同的都核对
    # v4.8.22 都核对，但分批、限量、记住结果（见 _Verifier）
    budget = [10 ** 9]
    verifier = _Verifier(root, task, max_reads) if root else None
    n_all = sum(len(groups[ly]) for ly in ('hash', 'title', 'stub'))
    done = 0
    # v4.8.28 现场数过的章节记住（按文件认）：原来每次扫描都把没跑过「完结识别」的书重新整本数一遍，每层最多 400 本
    ch_cache, ch_new = {}, []
    if root:
        try:
            c = _lib_conn(Path(root) / 'library.db')
            c.execute('CREATE TABLE IF NOT EXISTS dedup_chcount (k TEXT PRIMARY KEY, ch INTEGER, ex INTEGER)')
            ch_cache = {k: (a, b) for k, a, b in c.execute('SELECT k, ch, ex FROM dedup_chcount')}
            c.commit(); c.close()
        except Exception:
            ch_cache = {}

    def save_ch():
        if not ch_new or not root:
            return
        try:
            c = _lib_conn(Path(root) / 'library.db')
            c.executemany('INSERT OR REPLACE INTO dedup_chcount(k, ch, ex) VALUES(?, ?, ?)', ch_new)
            c.commit(); c.close()
            ch_new.clear()
        except Exception:
            pass
    for layer in ('hash', 'title', 'stub'):
        counted = 0
        for g in groups[layer]:
            done += 1
            if task is not None:
                if task.is_cancelled():      # 每组都看一眼：点停止马上停（核对过的都记着，下次接着）
                    if verifier:
                        verifier.save()
                    save_ch()
                    return None
                if done % 50 == 0:
                    task.set_progress(85 + int(10 * done / max(n_all, 1)), f'核对正文 {done:,}/{n_all:,} 组')
            allb = [g['keep']] + g.get('keep_extra', []) + g['remove']
            if root:
                for b in allb:
                    if '_gone' not in b:
                        b['_gone'] = not (Path(root) / (b.get('file_path') or '')).is_file()
            # 谁的章节数据缺失，且还没超过现场计数预算，就数一下
            for b in allb:
                if b.get('chapter_count') is not None or '_ch' in b:
                    continue
                ck = _Verifier._id(b)
                if ck and ck in ch_cache:
                    b['_ch'], b['_ex'] = ch_cache[ck]
                    continue
                if b.get('_gone'):
                    b['_ch'] = b['_ex'] = 0
                    continue
                if counted >= limit_per:
                    b['_ch'] = b['_ex'] = 0
                    continue
                ch = ex = 0
                try:
                    if root:
                        fp = root / b['file_path']
                        if fp.exists():
                            r = count_chapters(fp)
                            ch = r.get('chapters') or 0
                            ex = r.get('extras') or 0
                            counted += 1
                            if ck:
                                ch_cache[ck] = (ch, ex)
                                ch_new.append((ck, ch, ex))
                except Exception:
                    pass
                b['_ch'], b['_ex'] = ch, ex
            # 选最全的那版保留（文件大小为主，见 _dup_keyval）；其余拿不准的一并保留、只清严格更差的
            # v4.8.28 文件已经不在磁盘上的永远不当保留版（原来它字数大就被选中，组里其余几本全成了「读不了」）
            allb.sort(key=lambda b: (0 if b.get('_gone') else 1,) + _dup_keyval(b), reverse=True)
            keep = allb[0]
            # 残章那层也核对正文（v4.8.13）：同名的短篇可能是另一本书，内容对上了才清
            if layer in ('title', 'stub') and root:
                keep, keep_extra, remove = _group_split(allb, root, verifier)
            else:
                # 内容指纹相同（去掉空白后一字不差）：不用读正文，留最全的那份
                keep_extra, remove = [], [b for b in allb if b is not keep]
                for b in remove:
                    b['_chk'] = '文件不在·清记录' if b.get('_gone') else '内容完全相同'
                    b['_into'] = keep
                    b['_verified'] = not b.get('_gone')
            # v4.8.13 有阅读痕迹的不再强留：去重时划线、笔记、书签、进度按原文换算位置搬到保留版
            g['keep'] = keep
            g['keep_extra'] = keep_extra
            g['remove'] = remove
            # 把有效章节回填，供预览展示
            for b in allb:
                ch, ex = _eff_chapters(b)
                b.setdefault('_ch', ch); b.setdefault('_ex', ex)
    save_ch()
    if verifier:
        verifier.save()
        return {'reads': verifier.reads, 'hits': verifier.hits, 'capped': verifier.capped,
                'need': verifier.need, 'fresh': verifier.fresh_n, 'unread': verifier.unread,
                'missing': verifier.missing}
    return None


_EXEMPT_SCHEMA = 'CREATE TABLE IF NOT EXISTS dedup_exempt (a INTEGER, b INTEGER, PRIMARY KEY (a, b))'


def _exempt_pairs(conn) -> set:
    conn.execute(_EXEMPT_SCHEMA)
    return {(r[0], r[1]) for r in conn.execute('SELECT a, b FROM dedup_exempt')}


def mark_not_duplicate(root: Path, ids):
    """用户在预览里点「不是重复」：这几本两两记下来，以后扫描不再当重复（参考 calibre Find Duplicates 的 exemptions）"""
    ids = sorted({int(i) for i in ids})
    conn = _lib_conn(root / 'library.db')
    try:
        conn.execute(_EXEMPT_SCHEMA)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                conn.execute('INSERT OR IGNORE INTO dedup_exempt(a, b) VALUES(?, ?)', (ids[i], ids[j]))
        conn.commit()
    finally:
        conn.close()


def _apply_exemptions(root, groups):
    """标过「不是重复」的：从要清理的里拿出来、一并保留"""
    try:
        conn = _lib_conn(root / 'library.db')
        ex = _exempt_pairs(conn)
        conn.close()
    except Exception:
        return
    if not ex:
        return
    for layer in ('hash', 'title', 'stub'):
        for g in groups[layer]:
            kid = g['keep']['id']
            stay = [b for b in g['remove'] if (min(kid, b['id']), max(kid, b['id'])) in ex]
            if stay:
                for b in stay:
                    b['_chk'] = '你标了不是重复'
                g['remove'] = [b for b in g['remove'] if b not in stay]
                g['keep_extra'] = g.get('keep_extra', []) + stay


def _content_layer(task, conn, root, groups) -> int:
    import content_sketch as cs
    grouped = set()
    for ly in ('hash', 'title', 'stub'):
        for g in groups[ly]:
            grouped.add(g['keep']['id'])
            grouped.update(b['id'] for b in g['remove'] + g.get('keep_extra', []))
    conn.execute('CREATE TABLE IF NOT EXISTS dedup_sketch (raw_hash TEXT PRIMARY KEY, sig BLOB)')
    cache = {r[0]: r[1] for r in conn.execute('SELECT raw_hash, sig FROM dedup_sketch')}
    rows = [dict(r) for r in conn.execute('''SELECT id, title, author, file_path, file_size, word_count, raw_hash,
                                                    quality_score, is_favorite, is_read, chapter_count, extra_count
                                             FROM books WHERE lower(file_ext) IN ('txt', '.txt')''')]
    by_id = {r['id']: r for r in rows}
    sigs, fresh = {}, 0
    # v4.8.24 算出来的指纹先攒着、50 条一次写完马上提交：原来边算边写，写锁一直拿着（500 本才提交一次、歇的时候也拿着），
    # 页面上任何要写库的请求都得等满 8 秒，整个服务跟着卡住。实测：页面写一次库从 5~7 秒降到 1 毫秒
    pending = []

    def flush():
        if pending:
            conn.executemany('INSERT OR REPLACE INTO dedup_sketch(raw_hash, sig) VALUES(?, ?)', pending)
            conn.commit()
            pending.clear()
    for i, r in enumerate(rows):
        if task.is_cancelled():
            flush()
            return 0
        if i % 500 == 0:
            task.set_progress(80 + int(4 * i / max(len(rows), 1)), f'第五层：按正文算指纹 {i}/{len(rows)}（算过的有缓存）')
        h = _Verifier._id(r)          # v4.8.28 没有 raw_hash 的按「路径 + 大小」记，原来这些书每次扫描都重读开头
        blob = cache.get(h) if h else None
        if blob is None:
            sig = cs.signature(cs.read_head(root / r['file_path']))
            blob = cs.pack(sig) if sig else b''
            if h:
                pending.append((h, blob))
                fresh += 1
                if len(pending) >= 50:
                    flush()
            if (i + 1) % VERIFY_BATCH == 0:
                flush()
                time.sleep(VERIFY_PAUSE / 2)     # 第一次算指纹要读每本开头：分批歇一下，别把磁盘占满
        if blob:
            sigs[r['id']] = cs.unpack(blob)
    flush()
    pairs = [(a, b) for a, b, _ in cs.candidate_pairs(sigs) if not (a in grouped and b in grouped)
             and not (_is_anon(by_id[a].get('author')) and _is_anon(by_id[b].get('author')))]   # v4.8.23 两本都是佚名不比
    ex = _exempt_pairs(conn)
    pairs = [(a, b) for a, b in pairs if (min(a, b), max(a, b)) not in ex]
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b in pairs:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
    comps = defaultdict(list)
    for x in list(parent):
        comps[find(x)].append(x)
    added = 0
    for members in comps.values():
        members = [m for m in members if m not in grouped]
        if len(members) < 2 or len(members) > 30:
            continue
        # v4.8.23 剩下的全是佚名：不成组。原来两本佚名可以经由一本有作者的书（已在别的组里）连成一串、自己凑成一组
        if all(_is_anon(by_id[m].get('author')) for m in members):
            continue
        bs = [by_id[m] for m in members]
        groups['title'].append({'keep': bs[0], 'remove': bs[1:], 'src': 'content'})
        added += 1
    return added


def _build_preview(groups, root=None, limit=200):
    """构建去重预览，含章节数对比和异常标记"""
    from chapter_counter import count_chapters, detect_hash_anomaly
    preview = []
    for layer, label in [('hash', 'hash相同'), ('title', '书名相似'), ('stub', '空壳残章')]:
        for g in groups[layer][:limit//3]:
            all_books = [g['keep']] + g.get('keep_extra', []) + g['remove']

            # hash 层检测异常（内容相同但书名差异大）
            is_anomaly = False
            if layer == 'hash':
                is_anomaly = detect_hash_anomaly(all_books)

            # 对每本统计章节数（_refine 已数过就直接用，避免重复读文件）
            def book_info(b):
                info = {'title': b['title'], 'author': b['author'], 'chk': b.get('_chk', ''),
                        'wc': b['word_count'] or 0,
                        'size': b.get('file_size', 0) or 0,
                        'path': b['file_path'], 'id': b['id'],
                        'chapters': b.get('_ch'), 'extras': b.get('_ex')}
                if info['chapters'] is None and root and layer in ('hash', 'title'):
                    fp = root / b['file_path']
                    if fp.exists():
                        ch = count_chapters(fp)
                        info['chapters'] = ch['chapters']
                        info['extras'] = ch['extras']
                return info

            preview.append({
                'layer': '内容相似' if g.get('src') == 'content' else label,
                'anomaly': is_anomaly,
                'gid': g.get('gid'),
                'keep': book_info(g['keep']),
                'keep_extra': [book_info(b) for b in g.get('keep_extra', [])],
                'remove': [book_info(b) for b in g['remove']],
            })
    return preview


# ============================================================
# 任务 2: 去重执行
# ============================================================
def _reader_text(path) -> str:
    """和阅读器（/api/book/{id}/content）完全一样的解码方式——划线、书签、进度的 position 都是这串字里的下标"""
    try:
        raw = Path(path).read_bytes()
    except Exception:
        return ''
    for enc in ('utf-8', 'gbk', 'gb18030', 'big5', 'utf-16'):
        try:
            text = raw.decode(enc, errors='ignore')
            cn = sum(1 for c in text[:3000] if '\u4e00' <= c <= '\u9fff')
            if cn / max(len(text[:3000]), 1) > 0.05:
                return text
        except Exception:
            continue
    return raw.decode('utf-8', errors='ignore')


class _PosMap:
    """把旧版本里的位置换算到新版本：拿旧版本这个位置附近的原文（或者划线的原句）去新版本里找，
    有好几处就取离「按比例估的位置」最近的那处；实在找不到才按比例估。"""
    def __init__(self, old_text: str, new_text: str):
        self.old, self.new = old_text or '', new_text or ''
        self.ratio = (len(self.new) / len(self.old)) if self.old else 1.0
        self.found = self.guessed = 0

    def _nearest(self, needle, guess):
        best, i = None, self.new.find(needle)
        while i >= 0:
            if best is None or abs(i - guess) < abs(best - guess):
                best = i
            if i > guess and best is not None:
                break
            i = self.new.find(needle, i + 1)
        return best

    def pos(self, p, anchor: str = '') -> int:
        p = max(0, int(p or 0))
        guess = int(p * self.ratio)
        if self.new:
            cands = []
            a = (anchor or '').strip()
            if len(a) >= 4:
                cands.append((a[:60], 0))
            if self.old:
                seg = self.old[p:p + 40]
                k = len(seg) - len(seg.lstrip())
                if len(seg.strip()) >= 8:
                    cands.append((seg.strip()[:30], k))
                back = self.old[max(0, p - 30):p]
                if len(back.strip()) >= 8:
                    cands.append((back, -len(back)))
            for needle, off in cands:
                at = self._nearest(needle, guess)
                if at is not None:
                    self.found += 1
                    return max(0, at - off) if off < 0 else at + off
        self.guessed += 1
        return min(guess, max(0, len(self.new) - 1)) if self.new else guess


def _move_positional_data(conn, from_id, to_id, pm: '_PosMap'):
    """划线、书签、笔记、进度、阅读日记全部搬到保留的那本，位置按新版本重算。
    v4.8.13 前：保留的那本只要已经有一条，旧书的就一条都不搬——表上是 ON DELETE CASCADE，删书时跟着全没了；
    而且搬过去的位置还是旧版本里的下标，版本一换就错位。"""
    def pct(newpos, old_pct):
        n = len(pm.new) or 1
        v = newpos / n
        return v if (old_pct is not None and 0 <= float(old_pct or 0) <= 1) else round(v * 100, 2)
    try:
        have = {r[0] for r in conn.execute('SELECT text FROM highlights WHERE book_id=?', (to_id,))}
        for r in conn.execute('SELECT id, position, text FROM highlights WHERE book_id=?', (from_id,)).fetchall():
            if r[2] in have:
                conn.execute('DELETE FROM highlights WHERE id=?', (r[0],))     # 新版本上已经划过同一句
                continue
            conn.execute('UPDATE highlights SET book_id=?, position=? WHERE id=?', (to_id, pm.pos(r[1], r[2]), r[0]))
    except Exception:
        pass
    for tbl in ('bookmarks', 'reading_notes'):
        try:
            cols = [c[1] for c in conn.execute(f'PRAGMA table_info({tbl})')]
            for r in conn.execute(f'SELECT * FROM {tbl} WHERE book_id=?', (from_id,)).fetchall():
                r = dict(zip(cols, r))
                np_ = pm.pos(r.get('position'))
                if 'percentage' in cols:
                    conn.execute(f'UPDATE {tbl} SET book_id=?, position=?, percentage=? WHERE id=?',
                                 (to_id, np_, pct(np_, r.get('percentage')), r['id']))
                else:
                    conn.execute(f'UPDATE {tbl} SET book_id=?, position=? WHERE id=?', (to_id, np_, r['id']))
        except Exception:
            pass
    try:   # 进度：每个设备一条。保留那本在这台设备上也有进度时，取更新的那条
        for r in conn.execute('SELECT id, device_id, position, percentage, updated_at FROM reading_progress WHERE book_id=?',
                              (from_id,)).fetchall():
            k = conn.execute('SELECT id, updated_at FROM reading_progress WHERE book_id=? AND device_id=?', (to_id, r[1])).fetchone()
            np_ = pm.pos(r[2])
            if k and str(k[1] or '') >= str(r[4] or ''):
                conn.execute('DELETE FROM reading_progress WHERE id=?', (r[0],))
                continue
            if k:
                conn.execute('DELETE FROM reading_progress WHERE id=?', (k[0],))
            conn.execute('UPDATE reading_progress SET book_id=?, position=?, percentage=? WHERE id=?',
                         (to_id, np_, pct(np_, r[3]), r[0]))
    except Exception:
        pass
    try:   # 阅读日记：同一天两本都有记录就把时长、字数加起来
        for r in conn.execute('SELECT id, date, chars_read, minutes_read FROM reading_diary WHERE book_id=?', (from_id,)).fetchall():
            k = conn.execute('SELECT id FROM reading_diary WHERE book_id=? AND date=?', (to_id, r[1])).fetchone()
            if k:
                conn.execute('UPDATE reading_diary SET chars_read=chars_read+?, minutes_read=minutes_read+? WHERE id=?',
                             (r[2] or 0, r[3] or 0, k[0]))
                conn.execute('DELETE FROM reading_diary WHERE id=?', (r[0],))
            else:
                conn.execute('UPDATE reading_diary SET book_id=? WHERE id=?', (to_id, r[0]))
    except Exception:
        pass


def _carry_user_data(conn, from_id, to_id, pm: '_PosMap' = None):
    """去重删掉旧版本前，把用户在那本上留下的东西搬到"保留"的那本，
    避免简评/评分/收藏/已读/最近阅读/标签/划线/书签/笔记/进度丢失（即"版本更新沿用旧笔记"）。"""
    try:
        # 老库可能缺其中某列：缺一列原来整段 SELECT 报错、收藏评分一样都不搬。缺的列补成 NULL
        have = {r[1] for r in conn.execute('PRAGMA table_info(books)')}
        want = ['user_notes', 'rating', 'is_favorite', 'is_read', 'reading_status', 'last_open']
        cols = ', '.join(c if c in have else 'NULL' for c in want)
        a = conn.execute(f"SELECT {cols} FROM books WHERE id=?", (from_id,)).fetchone()
        k = conn.execute(f"SELECT {cols} FROM books WHERE id=?", (to_id,)).fetchone()
        if a and k:
            sets, vals = [], []
            # 简评：保留项没写过才用旧的
            if not (str(k[0] or '').strip()) and str(a[0] or '').strip():
                sets.append("user_notes=?"); vals.append(a[0])
            # 评分：取较大（非空）
            if (a[1] or 0) > (k[1] or 0):
                sets.append("rating=?"); vals.append(a[1])
            # 收藏 / 已读：或运算
            if (a[2] or 0) and not (k[2] or 0):
                sets.append("is_favorite=1")
            if (a[3] or 0) and not (k[3] or 0):
                sets.append("is_read=1")
            # 阅读状态：finished > reading > unread，取更靠后的
            rank = {'finished': 3, 'reading': 2, 'unread': 1, '': 0, None: 0}
            if 'reading_status' in have and rank.get(a[4], 0) > rank.get(k[4], 0):
                sets.append("reading_status=?"); vals.append(a[4])
            # 最近阅读时间：取更晚的
            if 'last_open' in have and str(a[5] or '') > str(k[5] or ''):
                sets.append("last_open=?"); vals.append(a[5])
            sets = [x for x in sets if x.split('=')[0] in have]
            if sets:
                vals.append(to_id)
                conn.execute(f"UPDATE books SET {','.join(sets)} WHERE id=?", vals)
    except Exception:
        pass
    # 标签并集：把旧书的标签关系搬给保留项
    try:
        conn.execute("INSERT OR IGNORE INTO book_tags(book_id, tag_id) "
                     "SELECT ?, tag_id FROM book_tags WHERE book_id=?", (to_id, from_id))
    except Exception:
        pass
    # 位置相关（划线/书签/笔记/进度/日记）：见 _move_positional_data，调用方传入新旧版本的正文换算位置
    if pm is not None:
        _move_positional_data(conn, from_id, to_id, pm)


def _copy_user_data(conn, from_id, to_id):
    """把 from_id 的用户数据【复制】给 to_id（两本都保留，区别于去重的搬移）。
    书级字段：目标空着才填；位置相关(划线/书签/笔记/进度/日记)：目标该表为空才整表复制，避免重复。"""
    try:
        # 老库可能缺其中某列：缺一列原来整段 SELECT 报错、收藏评分一样都不搬。缺的列补成 NULL
        have = {r[1] for r in conn.execute('PRAGMA table_info(books)')}
        want = ['user_notes', 'rating', 'is_favorite', 'is_read', 'reading_status', 'last_open']
        cols = ', '.join(c if c in have else 'NULL' for c in want)
        a = conn.execute(f"SELECT {cols} FROM books WHERE id=?", (from_id,)).fetchone()
        k = conn.execute(f"SELECT {cols} FROM books WHERE id=?", (to_id,)).fetchone()
        if a and k:
            sets, vals = [], []
            if not str(k[0] or '').strip() and str(a[0] or '').strip():
                sets.append("user_notes=?"); vals.append(a[0])
            if (a[1] or 0) > (k[1] or 0): sets.append("rating=?"); vals.append(a[1])
            if (a[2] or 0) and not (k[2] or 0): sets.append("is_favorite=1")
            if (a[3] or 0) and not (k[3] or 0): sets.append("is_read=1")
            rank = {'finished': 3, 'reading': 2, 'unread': 1, '': 0, None: 0}
            if rank.get(a[4], 0) > rank.get(k[4], 0): sets.append("reading_status=?"); vals.append(a[4])
            if str(a[5] or '') > str(k[5] or ''): sets.append("last_open=?"); vals.append(a[5])
            if sets:
                vals.append(to_id)
                conn.execute(f"UPDATE books SET {','.join(sets)} WHERE id=?", vals)
    except Exception:
        pass
    try:
        conn.execute("INSERT OR IGNORE INTO book_tags(book_id, tag_id) "
                     "SELECT ?, tag_id FROM book_tags WHERE book_id=?", (to_id, from_id))
    except Exception:
        pass
    for tbl in ('highlights', 'bookmarks', 'reading_notes', 'reading_progress', 'reading_diary'):
        try:
            kc = conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE book_id=?", (to_id,)).fetchone()[0]
            if kc:
                continue
            tcols = [r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall() if r[1] != 'id']
            if 'book_id' not in tcols:
                continue
            sel = ', '.join((str(int(to_id)) if c == 'book_id' else c) for c in tcols)
            conn.execute(f"INSERT INTO {tbl} ({', '.join(tcols)}) SELECT {sel} FROM {tbl} WHERE book_id=?", (from_id,))
        except Exception:
            pass


def _book_richness(conn, bid):
    """这本书上用户数据有多少（用来在同名几本里挑‘最全’的那本当来源）"""
    n = 0
    for tbl in ('highlights', 'reading_notes', 'bookmarks'):
        try:
            n += conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE book_id=?", (bid,)).fetchone()[0]
        except Exception:
            pass
    try:
        r = conn.execute("SELECT user_notes, rating FROM books WHERE id=?", (bid,)).fetchone()
        if r and str(r[0] or '').strip():
            n += 2
        if r and (r[1] or 0):
            n += 1
    except Exception:
        pass
    return n


def task_sync_same_title(task: Task, root: Path, apply: bool = False):
    """同名书笔记互通：把同一本书的不同版本（含‘更全的版本’，书名带 精校/全本/番外 等也能认）里，
    已有的划线/笔记/书签/简评/评分/收藏/已读/进度，复制到同组里【还是空白】的那些版本上。
    非破坏：只往空版本里补，不动已有数据的版本；两本都保留。先预览，确认后执行。"""
    import re as _re
    from collections import defaultdict
    from dedup_library import _cluster_by_title
    db = root / 'library.db'
    conn = _lib_conn(db, row=True)
    rows = conn.execute("SELECT id, title, author FROM books").fetchall()

    def norm_author(a):
        return _re.sub(r'\s', '', (a or '')).lower()

    by_author = defaultdict(list)
    for r in rows:
        by_author[norm_author(r['author'])].append({'id': r['id'], 'title': r['title'] or '', 'author': r['author'] or ''})

    plan = []   # (src_id, src_title, [target_ids...])
    for _au, books in by_author.items():
        if len(books) < 2:
            continue
        for cluster in _cluster_by_title(books):
            ids = [b['id'] for b in cluster]
            src = max(ids, key=lambda i: _book_richness(conn, i))
            if _book_richness(conn, src) == 0:
                continue
            targets = [i for i in ids if i != src and _book_richness(conn, i) == 0]
            if targets:
                title = next((b['title'] for b in cluster if b['id'] == src), '')
                plan.append((src, title, targets))

    n_targets = sum(len(t[2]) for t in plan)
    if not apply:
        preview = [{'title': p[1], 'from_id': p[0], 'to_count': len(p[2])} for p in plan[:60]]
        task.detail = {'groups': len(plan), 'targets': n_targets, 'preview': preview}
        task.message = (f'预览：{len(plan)} 组同名书里，有 {n_targets} 本空白版本可以接上已有的笔记/划线/简评/进度。确认后点「执行互通」写入。'
                        if plan else '没有可互通的：要么没有同名多版本，要么每组里要么都空、要么都已各自有数据。')
        conn.close()
        return

    # 执行前自动备份
    try:
        import shutil
        bak = str(db) + '.bak_before_sync'
        shutil.copy2(str(db), bak)
        task.log(f'已备份到 {bak}')
    except Exception as e:
        task.log(f'备份失败（继续执行）：{e}')

    done = 0
    for src, title, targets in plan:
        for tgt in targets:
            _copy_user_data(conn, src, tgt)
            done += 1
        task.progress = min(99, int(done / max(1, n_targets) * 100))
    conn.commit(); conn.close()
    task.detail = {'groups': len(plan), 'synced': done}
    task.message = f'完成：在 {len(plan)} 组同名书里，把已有的笔记/划线/简评/进度等接到了 {done} 本空白版本上。'


def _throttled_backup(task, db_path, bak) -> bool:
    """分段备份数据库：每段 2000 页（约 8MB），段与段之间歇一下；能停，停了删掉没写完的备份"""
    tmp = bak.with_suffix(bak.suffix + '.part')
    try:
        src = sqlite3.connect(str(db_path), timeout=60)
        dst = sqlite3.connect(str(tmp))

        def prog(status, remaining, total):
            if total:
                task.set_progress(int(5 * (total - remaining) / total), f'备份数据库 {int(100 * (total - remaining) / total)}%')
            if task.is_cancelled():
                raise KeyboardInterrupt
            time.sleep(0.05)
        try:
            src.backup(dst, pages=2000, progress=prog)
        finally:
            dst.close()
            src.close()
        tmp.replace(bak)
        return True
    except KeyboardInterrupt:
        task.log('已取消')
    except Exception as e:
        task.log(f'备份失败，未去重：{e}')
        task.status = 'error'
        task.error = f'备份失败：{e}'
    try:
        tmp.unlink()
    except Exception:
        pass
    return False


_QNAME = {}


def _quar_by_name(root: Path, name: str):
    key = str(root)
    if key not in _QNAME:
        idx = defaultdict(list)
        q = root / '_quarantine'
        if q.exists():
            for dp, _, fs in os.walk(q):
                for fn in fs:
                    idx[fn].append(Path(dp) / fn)
        _QNAME[key] = idx
    hits = _QNAME[key].get(name)
    return sorted(hits)[-1] if hits else None


def _record_quarantine_ok(root, qok, task=None):
    """v4.9.6 去重刚挪进隔离区、核对过的副本：结论记进 _dedup_index.db 的 qdoc，清理隔离区时直接用"""
    if not qok:
        return 0
    try:
        import fulldedup as fd
        idx = fd.Index(root)
    except Exception as e:
        if task is not None:
            task.log(f'记隔离区核对结论失败（清理时会重新核对）：{e}')
        return 0
    n = 0
    try:
        idents = {}
        for qrel, kid in qok:
            if kid not in idents:
                r = idx.conn.execute('SELECT ident FROM doc WHERE book_id=?', (kid,)).fetchone()
                idents[kid] = r[0] if r and r[0] != 'unreadable' else None
            iid = idents[kid]
            if not iid:
                continue                  # 保留版没有指纹（不是 txt / 读不了）：留给清理时核对
            try:
                st = (Path(root) / qrel).stat()
            except OSError:
                continue
            idx.conn.execute('INSERT OR REPLACE INTO qdoc(path, sig, verdict, into_id, into_ident, size, ver) VALUES(?,?,?,?,?,?,?)',
                             (qrel, f'{st.st_size}:{st.st_mtime_ns}', 'ok', kid, iid, st.st_size, fd.CHECK_VER))
            n += 1
        idx.conn.commit()
    finally:
        try:
            idx.close()
        except Exception:
            idx.conn.close()
    if task is not None and n:
        task.log(f'{n:,} 个刚挪进隔离区的副本已核对过，清理隔离区时直接删、不再重读')
    return n


def task_dedup_apply(task: Task, root: Path, scan_task: Task, overrides=None, qprefix='dedup', reason=None):
    """执行去重：把重复文件移到隔离区。
    overrides: {gid: keep_book_id} —— 用户在预览里手动选定的"保留"项（章节数不准时人工纠正）。"""
    import shutil
    if not hasattr(scan_task, '_dedup_groups'):
        raise RuntimeError('请先运行扫描')

    groups = scan_task._dedup_groups
    # 先套用用户的手动指定：把某组的保留项换成用户点的那本
    if overrides:
        ov = {str(k): v for k, v in overrides.items()}
        swapped = 0
        for layer in ('hash', 'title', 'stub'):
            for g in groups[layer]:
                gid = str(g.get('gid'))
                if gid in ov:
                    want = ov[gid]
                    allb = [g['keep']] + g.get('keep_extra', []) + g['remove']
                    chosen = next((b for b in allb if b['id'] == want), None)
                    if chosen and chosen is not g['keep']:
                        # v4.8.31 你手动指定保留哪本：它一定留下，原来的保留版也留着；
                        # 只清那些核对过、整本在某本「仍然留下的书」里的，绝不因为换了保留版多清一本
                        old = g['keep']
                        stay = {id(old), id(chosen)} | {id(b) for b in g.get('keep_extra', [])}
                        rm = []
                        for b in g['remove']:
                            if b is chosen:
                                continue
                            if b.get('_into') is not None and id(b['_into']) in stay:
                                rm.append(b)
                            else:
                                stay.add(id(b))
                        g['keep'] = chosen
                        g['remove'] = rm
                        g['keep_extra'] = [b for b in allb if id(b) in stay and b is not chosen]
                        swapped += 1
        if swapped:
            task.log(f'已按你手动指定调整 {swapped} 组的保留项')
    _apply_exemptions(root, groups)             # 扫描之后又点了「不是重复」的，这里也跳过
    db_path = root / 'library.db'
    quarantine = root / '_quarantine' / f'{qprefix}_{datetime.now():%Y%m%d_%H%M%S}'

    # 备份
    # v4.8.23 原来 shutil.copy2 一口气复制整个库——全文索引（trigram）让 library.db 动辄几个 GB，
    # 复制那一阵磁盘被占满。改用 SQLite 的备份接口分段复制、每段歇一下，进度条上看得到
    bak = db_path.with_suffix('.db.bak_before_dedup')
    if not bak.exists():
        if not _throttled_backup(task, db_path, bak):
            return
        task.log(f'已备份: {bak.name}')

    _QNAME.pop(str(root), None)
    quarantine.mkdir(parents=True, exist_ok=True)
    conn = _lib_conn(db_path)
    conn.execute('CREATE INDEX IF NOT EXISTS idx_dup_primary ON duplicates(primary_book_id)')
    _audit_table(conn)

    all_removes = []
    skipped_anomaly = 0
    from chapter_counter import detect_hash_anomaly
    for layer in ('hash', 'title', 'stub'):
        for g in groups[layer]:
            # hash 层：内容相同但书名差异大的，跳过不删（可能是空壳/错误文件）
            if layer == 'hash':
                all_books = [g['keep']] + g.get('keep_extra', []) + g['remove']
                # 内容指纹相同、书名差很多：原来一律跳过（怕是空壳 / 错误文件）。空书 v4.8.11 起已经不进这一层，
                # 现在只有字数很少的才跳过——有正文的就是同一本改了名（佚名、文件名乱），照常去重并把作者书名带过去
                if detect_hash_anomaly(all_books) and max((x.get('word_count') or 0) for x in all_books) < 3000:
                    skipped_anomaly += len(g['remove'])
                    continue
            for b in g['remove']:
                all_removes.append((layer, b, b.get('_into') or g['keep']))    # v4.8.29 清进组里另一版的，阅读记录搬到那一版

    total = len(all_removes)
    moved = 0
    adopted = 0
    if skipped_anomaly:
        task.log(f'⚠️ 跳过 {skipped_anomaly} 本疑似异常文件（内容相同但书名不同，需人工检查）')
    task.log(f'开始隔离 {total} 个重复文件...')

    keep_text = {}                     # 保留版的正文：同一组几本副本只读一次
    reads = 0
    skipped_done = 0
    qok = []                           # v4.9.6 刚核对过「整本在保留版里」、挪进隔离区的：(隔离区里的位置, 保留版 id)
    for i, (layer, b, keep) in enumerate(all_removes):
        if task.is_cancelled():
            task.log('已取消')
            break
        if b.get('_done'):
            skipped_done += 1          # v4.8.23 上次（停止前）已经处理过的：再点去重接着做，不重复搬
            continue
        if i % 50 == 0:
            task.set_progress(int(i / max(total, 1) * 100), f'进度 {i}/{total}')

        src = root / b['file_path']
        qrel = b['file_path']          # 文件本来就不在：没有隔离实体，记原路径
        if not src.exists():
            hit = _quar_by_name(root, src.name)        # v4.8.29 老版本挪进隔离区、没删记录的：在隔离区里找到那份，记下来供复核、找回
            if hit:
                qrel = str(hit.relative_to(root)).replace('\\', '/')
        # 这本上有划线 / 书签 / 笔记 / 进度：先把新旧两版的正文读出来，搬过去时按内容换算位置
        pm = None
        if _has_positional_data(conn, b['id']):
            old_t = _reader_text(src) if src.exists() else ''
            if keep['id'] not in keep_text:
                keep_text.clear()
                keep_text[keep['id']] = _reader_text(root / keep['file_path'])
            pm = _PosMap(old_t, keep_text[keep['id']])
            reads += 2
            if reads % VERIFY_BATCH == 0:
                time.sleep(VERIFY_PAUSE)
        if src.exists():
            dst = quarantine / src.name
            if dst.exists():
                dst = quarantine / f'{src.stem}_{b["id"]}{src.suffix}'
            try:
                shutil.move(str(src), str(dst))
                moved += 1
                qrel = str(dst.relative_to(root)).replace('\\', '/')
            except Exception as e:
                task.log(f'移动失败 {src.name}: {e}')
                continue
        # 删除前先把这本上的简评/评分/标签/划线等搬到"保留"的那本，避免丢失
        _carry_user_data(conn, b['id'], keep['id'], pm or _PosMap('', ''))
        # v4.8.17 保留的那本是佚名、清掉的那本有作者（内容核对过是同一本）：作者和书名带过去
        try:
            kr = conn.execute('SELECT author, title FROM books WHERE id=?', (keep['id'],)).fetchone()
            br = conn.execute('SELECT author, title FROM books WHERE id=?', (b['id'],)).fetchone()
            anon = lambda x: str(x or '').strip() in ('', '佚名', '匿名', '未知', '无名', '未知作者')
            if kr and br and anon(kr[0]) and not anon(br[0]):
                conn.execute('UPDATE books SET author=?, title=? WHERE id=?', (br[0], br[1] or kr[1], keep['id']))
                adopted += 1
                task.log(f'《{kr[1]}》（佚名）← 同内容的《{br[1]}》 {br[0]}：作者、书名带过来')
        except Exception:
            pass
        if pm and (pm.found or pm.guessed):
            task.log(f'《{b.get("title")}》的阅读记录搬到保留版：{pm.found} 处按原文对上，{pm.guessed} 处按比例估')
        # 从 books 表删记录 + 记到 duplicates
        try:
            # v4.7.5：按表结构的原意记录 —— dup_path 是隔离区里的位置，original_path 是副本原来的位置。
            # 原来把副本原路径写进 dup_path，文件已经挪进隔离区了，「找回」永远报「副本文件不在隔离区」。
            conn.execute('''INSERT INTO duplicates (reason, dup_path, original_path, quarantine_time, primary_book_id)
                           VALUES (?, ?, ?, datetime('now'), ?)''',
                        (reason or f'dedup_{layer}', qrel, b['file_path'], keep['id']))
        except Exception:
            pass
        # v4.8.28 以前清掉的副本里有的当时「保留」的就是这本：现在它也被清了，那些记录改指向新的保留版。
        # 原来不改，记录指着一本已经不在库里的书，复核时就成了「保留版不在」——「以前清掉的 · 可疑」十几万条大都是这样来的
        # v4.8.31 改了指向的那些记录，以前复核的结论是对着旧保留版下的：作废，重新复核
        conn.execute('DELETE FROM dedup_audit WHERE dup_id IN (SELECT id FROM duplicates WHERE primary_book_id=?)', (b['id'],))
        conn.execute('UPDATE duplicates SET primary_book_id=? WHERE primary_book_id=?', (keep['id'], b['id']))
        # 这次清的是刚核对过「整本在保留版里」的：直接记为复核无误，清理隔离区时就能删
        if b.get('_verified') and qrel != b['file_path']:
            qok.append((qrel, keep['id']))
            did = conn.execute('SELECT id FROM duplicates WHERE dup_path=? AND primary_book_id=? ORDER BY id DESC LIMIT 1',
                               (qrel, keep['id'])).fetchone()
            if did:
                conn.execute('INSERT OR REPLACE INTO dedup_audit(dup_id, verdict, at, sig) VALUES(?, ?, ?, ?)',
                             (did[0], 'ok', datetime.now().isoformat(timespec='seconds'), f"pid:{keep['id']}"))
        conn.execute('DELETE FROM books WHERE id=?', (b['id'],))
        # v4.8.24 一本一提交：原来 50 本提交一次，挪文件、读正文时写锁都拿着，页面上要写库的请求排队等（实测最慢 3 秒 → 2 毫秒）
        conn.commit()
        b['_done'] = True

    try:
        conn.execute('UPDATE books SET proc_dedup_at=?', (datetime.now().isoformat(timespec='seconds'),))
    except Exception:
        pass
    conn.commit()
    conn.close()
    # v4.9.6 这些文件刚刚核对过「整本内容在保留那本里」：把结论直接记进隔离区的核对表（带算法版本、文件签名、
    # 保留版当时的指纹身份）。紧接着的「清理隔离区」看到结论还对得上（文件没动、保留版没变、还在）就直接删，
    # 不用再把刚挪进去的文件一本本读一遍、和书库重新核对 —— 原来一键去重第 3 步就是在重读第 2 步刚挪的那批
    _record_quarantine_ok(root, qok, task)
    task.detail = {'moved': moved, 'total': total, 'quarantine': str(quarantine)}
    if skipped_done:
        task.log(f'上次已处理 {skipped_done} 本，这次跳过')
    task.set_progress(100, f'去重完成：{moved} 个文件移到隔离区' + (f'，{adopted} 本佚名从同内容的书上找回了作者' if adopted else ''))


# ============================================================
# 任务 2b: 复核去重记录（v4.8.23）
# ============================================================
AUDIT_MAX_READS = 10 ** 9     # 每次扫描顺带复核以前的记录，最多读这么多本（核对过没问题的记住，下次不再读）


def task_dedup_audit(task: Task, root: Path, max_reads=None):
    """单独复核（测试用；界面上不单独放按钮，扫描时顺带做，见 task_dedup_scan）"""
    stat = _audit_history(task, root, max_reads)
    task.detail = stat
    msg = f"复核完成：无误 {stat['ok']} · 可疑 {stat['suspect']} · 无法核对 {stat['unverifiable']}"
    if stat['pending']:
        msg += f" · 未核对 {stat['pending']} 条"
    task.set_progress(100, msg)


_AUDIT_SCHEMA = 'CREATE TABLE IF NOT EXISTS dedup_audit (dup_id INTEGER PRIMARY KEY, verdict TEXT, at TEXT)'


def _audit_table(conn):
    conn.execute(_AUDIT_SCHEMA)
    try:
        conn.execute('ALTER TABLE dedup_audit ADD COLUMN sig TEXT')     # v4.8.28 记下核对时两本文件的样子，没变就不再读
    except Exception:
        pass


def _fstat_sig(p) -> str:
    try:
        st = Path(p).stat()
        return f'{st.st_size}:{st.st_mtime_ns}'
    except Exception:
        return '-'


def _repair_orphan_primaries(conn, root: Path, task=None) -> int:
    """v4.8.28 以前清掉的副本，记录里的「保留版」后来自己也被清掉了（当时没改指向）→ 复核报「保留版不在」。
    顺着链找到现在真正的保留版：从备份库里查出那本书当时的路径和 raw_hash，
    ① 它被清掉时也记了一条（original_path 就是它的路径）→ 那条的保留版，一直往下找；
    ② 找不到就按 raw_hash 找库里内容一字不差的那本。找到了就改指向，之后照常复核。只动 duplicates 表的指向"""
    # v4.8.29 没有这条索引时，下面每改一条指向都要把十几万行的 duplicates 整张表扫一遍：
    # 几万本孤儿 × 十几万行，「开始扫描母库…」一停就是几个小时
    conn.execute('CREATE INDEX IF NOT EXISTS idx_dup_primary ON duplicates(primary_book_id)')
    conn.commit()
    have = {r[0] for r in conn.execute('SELECT id FROM books')}
    orphan_pids = {r[0] for r in conn.execute('SELECT DISTINCT primary_book_id FROM duplicates')} - have - {None}
    if not orphan_pids:
        return 0
    # 上次已经找过、找不到的那批（孤儿没变、备份也没新的）：不再每次扫描都把备份库翻一遍
    baks_all = sorted(root.glob('library.db.bak*'))
    mark = json.dumps([len(orphan_pids), max(orphan_pids), [x.name for x in baks_all]], ensure_ascii=False)
    try:
        conn.execute('CREATE TABLE IF NOT EXISTS dedup_progress (k TEXT PRIMARY KEY, v TEXT)')
        r = conn.execute("SELECT v FROM dedup_progress WHERE k='orphan_try'").fetchone()
        if r and r[0] == mark:
            return 0
    except Exception:
        pass
    info = {}
    baks = sorted(root.glob('library.db.bak*'), key=lambda x: x.stat().st_mtime, reverse=True)
    want = sorted(orphan_pids)
    if task is not None:
        task.log(f'以前清掉的副本里有 {len(orphan_pids):,} 本「保留版」已经不在库里：去 {len(baks)} 份备份库里找它们当时的路径…')
    for bk in baks:
        if bk.suffix == '.part' or not want:
            continue
        if task is not None:
            if task.is_cancelled():
                return 0
            task.log(f'查备份 {bk.name}（还差 {len(want):,} 本）')
        try:
            bc = sqlite3.connect(f'file:{bk}?mode=ro', uri=True, timeout=1.0)
            for i in range(0, len(want), 900):
                chunk = want[i:i + 900]
                for bid, fp, rh in bc.execute(f'SELECT id, file_path, raw_hash FROM books WHERE id IN ({",".join("?" * len(chunk))})', chunk):
                    info.setdefault(bid, (fp or '', rh or ''))
            bc.close()
        except Exception:
            continue
        want = [x for x in want if x not in info]
    by_path = {}
    for op, pid in conn.execute('SELECT original_path, primary_book_id FROM duplicates ORDER BY id'):
        if op:
            by_path[str(op).replace('\\', '/')] = pid
    by_hash = {}
    for bid, rh in conn.execute("SELECT id, raw_hash FROM books WHERE raw_hash IS NOT NULL AND raw_hash != ''"):
        by_hash.setdefault(rh, bid)
    fixed = 0
    for k, pid in enumerate(orphan_pids):
        if task is not None and k % 2000 == 0:
            task.set_progress(1, f'改指向 {k:,}/{len(orphan_pids):,}')
            conn.commit()
            if task.is_cancelled():
                return fixed
        cur, seen = pid, set()
        while cur not in have and cur not in seen and cur in info:
            seen.add(cur)
            fp, rh = info[cur]
            nxt = by_path.get(fp.replace('\\', '/')) if fp else None
            if nxt is None and rh:
                nxt = by_hash.get(rh)
            if nxt is None:
                break
            cur = nxt
        if cur in have and cur != pid:
            conn.execute('DELETE FROM dedup_audit WHERE dup_id IN (SELECT id FROM duplicates WHERE primary_book_id=?)', (pid,))
            conn.execute('UPDATE duplicates SET primary_book_id=? WHERE primary_book_id=?', (cur, pid))
            fixed += 1
    left = orphan_pids - {r[0] for r in conn.execute('SELECT DISTINCT primary_book_id FROM duplicates')}
    left = orphan_pids - left        # 还没找到的
    if left:
        conn.execute("INSERT OR REPLACE INTO dedup_progress(k, v) VALUES('orphan_try', ?)",
                     (json.dumps([len(left), max(left), [x.name for x in baks_all]], ensure_ascii=False),))
    conn.commit()
    if fixed and task is not None:
        task.log(f'以前清掉的副本里，{fixed} 本「保留版」后来自己也被清了：已顺着记录找到现在的保留版，改了指向')
    return fixed


def _dup_locator(root: Path):
    """按一条 duplicates 记录找它在隔离区里的副本文件（复核、找回、清理隔离区用同一套找法）"""
    qidx = None

    def qindex():
        # 隔离区的文件按文件名建索引：只有真用得上（记录里的路径找不到文件）时才建，而且只建一次
        nonlocal qidx
        if qidx is None:
            qidx = defaultdict(list)
            qroot = root / '_quarantine'
            if qroot.exists():
                for dp, _, fs in os.walk(qroot):
                    for fn in fs:
                        qidx[fn].append(Path(dp) / fn)
        return qidx

    def locate(r):
        if r['dup_path']:
            p = root / r['dup_path']
            if p.is_file():
                return p
        elif str(r['reason'] or '') == 'exact':
            return None        # 入库时字节完全相同、当时就没留副本：按文件名去隔离区找只会找到别的同名书
        for name in {Path(r['dup_path'] or '').name, Path(r['original_path'] or '').name} - {''}:
            hits = qindex().get(name)
            if hits:
                return sorted(hits)[-1]
        return None
    return locate


def _audit_history(task, root: Path, max_reads=None, p0=0, p1=100) -> dict:
    """把以前去重清掉的副本（duplicates 表 + 隔离区里的文件）按现在的规则再核对一遍：
      · 副本的内容整个在保留版里 → 没问题，记下来，以后复核不再看
      · 对不上 / 保留版已经不在了 → 可疑，列出来，可以一键找回
      · 副本文件不在隔离区（老版本没留实体）、不是 txt → 核对不了
    v4.8.28 每一条的结论都记住（原来只记「无误」）：可疑的、核对不了的每次扫描都从头再查一遍——
    十几万条记录每次都要过一遍、把整个隔离区再走一遍、再读上千本正文，删两本书扫一次也要跑半天。
    现在可疑的记下当时两本文件的大小和修改时间，没变就直接用上次的结论，变了（你换了保留版、找回了）才重新读"""
    db_path = root / 'library.db'
    conn = _lib_conn(db_path)
    conn.row_factory = sqlite3.Row
    _audit_table(conn)
    try:
        _repair_orphan_primaries(conn, root, task)
    except Exception as e:
        task.log(f'修正以前记录的保留版出错，跳过：{e}')
    prev = {r['dup_id']: (r['verdict'] or '', r['sig'] or '') for r in conn.execute('SELECT dup_id, verdict, sig FROM dedup_audit')}
    rows = [dict(r) for r in conn.execute('''SELECT d.id AS dup_id, d.dup_path, d.original_path, d.reason, d.quarantine_time,
                                                   d.primary_book_id AS pid,
                                                   b.id AS keep_id, b.title, b.author, b.file_path AS keep_path
                                            FROM duplicates d LEFT JOIN books b ON b.id = d.primary_book_id
                                            ORDER BY d.id''')]
    conn.close()
    total = len(rows)
    n_ok_before = sum(1 for r in rows if prev.get(r['dup_id'], ('',))[0] == 'ok')
    task.log(f'去重记录 {total} 条，上次已核对无误 {n_ok_before} 条')

    locate = _dup_locator(root)

    budget = VERIFY_MAX_READS if max_reads is None else max_reads
    reads = 0
    stat = {'ok': 0, 'suspect': 0, 'unverifiable': 0, 'pending': 0}
    suspects, verdicts = [], []

    def flush():
        # v4.8.31 边复核边存：中途点停止，复核过的都记着，下次接着往下
        if not verdicts:
            return
        c = _lib_conn(db_path)
        _audit_table(c)
        now = datetime.now().isoformat(timespec='seconds')
        c.executemany('INSERT OR REPLACE INTO dedup_audit(dup_id, verdict, at, sig) VALUES(?, ?, ?, ?)',
                      [(d, v, now, s_) for d, v, s_ in verdicts])
        c.commit()
        c.close()
        verdicts.clear()

    def as_suspect(r, reason, sig, title, item):
        item['reason'] = reason
        stat['suspect'] += 1
        suspects.append(item)
        verdicts.append((r['dup_id'], 'suspect:' + reason, sig))

    for i, r in enumerate(rows):
        if task.is_cancelled():
            break
        if i % 2000 == 0 or len(verdicts) >= 200:
            if i % 2000 == 0:
                task.set_progress(p0 + int((p1 - p0) * i / max(total, 1)), f'复核以前清掉的 {i:,}/{total:,}')
            flush()
        pv, psig = prev.get(r['dup_id'], ('', ''))
        if pv == 'ok' and psig in ('', f"pid:{r['pid']}"):
            stat['ok'] += 1
            continue
        title = r['title'] or Path(r['original_path'] or '').stem
        item = {'dup_id': r['dup_id'], 'title': title, 'author': r['author'] or '',
                'dup_name': Path(r['original_path'] or r['dup_path'] or '').name, 'reason': ''}
        keep = (root / r['keep_path']) if r['keep_path'] else None
        keep_ok = bool(r['keep_id'] and keep and keep.exists())
        # 上次的结论还算数吗：保留版的指向、文件大小和修改时间都没变 → 直接用
        if pv == 'unverifiable' and psig == f"pid:{r['pid']}":
            stat['unverifiable'] += 1
            continue
        if pv.startswith('suspect:'):
            reason = pv.split(':', 1)[1]
            if not keep_ok:
                if psig == f"nokeep:{r['pid']}":
                    stat['suspect'] += 1
                    suspects.append(dict(item, reason=reason))
                    continue
            elif '|' in psig:
                kpart, dpath = psig.split('|', 1)
                dp, _, dsig = dpath.rpartition('@')
                if kpart == f"{r['keep_id']}:{_fstat_sig(keep)}" and dp and _fstat_sig(dp) == dsig:
                    stat['suspect'] += 1
                    suspects.append(dict(item, reason=reason))
                    continue
        if not keep_ok:
            if str(r['reason'] or '') == 'exact' and not r['dup_path']:
                stat['unverifiable'] += 1          # 当时就没留副本，保留版也找不到了：没什么可找回的
                verdicts.append((r['dup_id'], 'unverifiable', f"pid:{r['pid']}"))
                continue
            dup = locate(r)
            if dup is None:
                stat['unverifiable'] += 1
                verdicts.append((r['dup_id'], 'unverifiable', f"pid:{r['pid']}"))
                continue
            as_suspect(r, '保留版不在', f"nokeep:{r['pid']}", title, item)
            continue
        if str(r['reason'] or '') == 'exact' and not r['dup_path']:
            stat['ok'] += 1                        # 入库时和保留版字节完全相同，保留版还在
            verdicts.append((r['dup_id'], 'ok', f"pid:{r['pid']}"))
            continue
        dup = locate(r)
        if dup is None or dup.suffix.lower() != '.txt' or keep.suffix.lower() != '.txt':
            stat['unverifiable'] += 1
            verdicts.append((r['dup_id'], 'unverifiable', f"pid:{r['pid']}"))
            continue
        if reads >= budget:
            stat['pending'] += 1
            continue
        reads += 2
        if reads % VERIFY_BATCH == 0:
            time.sleep(VERIFY_PAUSE)
        a, b = _norm_body(dup), _norm_body(keep)
        if a and b and (a == b or (len(a) <= len(b) * 1.02 and _contained(a, b))):
            stat['ok'] += 1
            verdicts.append((r['dup_id'], 'ok', f"pid:{r['pid']}"))
        else:
            reason = '保留版更短' if a and b and len(a) > len(b) * 1.02 else '内容不同'
            as_suspect(r, reason, f"{r['keep_id']}:{_fstat_sig(keep)}|{dup}@{_fstat_sig(dup)}", title, item)
    flush()
    return dict(stat, total=total, suspects=suspects[:2000])


# ============================================================
# 任务 2c: 可疑的全部找回 / 清理隔离区（v4.8.29）
# ============================================================
def _register_file(conn, abs_path: Path, rel: str, title: str, source: str):
    """把一个文件登记成一本书（跟拖拽导入同一套算法：字数、内容指纹）。file_path 已存在返回 None"""
    import hashlib
    if conn.execute('SELECT 1 FROM books WHERE file_path=?', (rel,)).fetchone():
        return None
    try:
        data = abs_path.read_bytes()
    except Exception:
        return None
    raw_hash = hashlib.sha256(data).hexdigest()
    ext = abs_path.suffix.lower().lstrip('.') or 'txt'
    content_hash, wc = raw_hash, 0
    if ext == 'txt':
        try:
            from mylib_core import content_fingerprint
            _rh, content_hash, _enc, wc = content_fingerprint(abs_path, '.txt')
        except Exception:
            pass
    now = datetime.now().isoformat(timespec='seconds')
    return conn.execute('''INSERT INTO books (title, author, raw_title, file_path, file_size, file_ext, content_hash, raw_hash,
                                              encoding, word_count, quality_score, source, import_time)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (title or abs_path.stem, '', abs_path.name, rel, len(data), ext, content_hash, raw_hash,
                         'utf-8', wc, 0, source, now)).lastrowid


def task_restore_suspects(task: Task, root: Path):
    """复核列为可疑的（内容不同 / 保留版更短 / 保留版不在）全部找回：副本从隔离区挪回 books/_restored/、重新入库。
    不判断谁对谁错——找回之后两本都在库里，下次查重按现在的规则（核对正文）重新判断，真重复的再清，不是的两本都留"""
    import shutil
    db_path = root / 'library.db'
    conn = _lib_conn(db_path)
    conn.row_factory = sqlite3.Row
    _audit_table(conn)
    rows = [dict(r) for r in conn.execute('''SELECT d.id AS dup_id, d.dup_path, d.original_path, d.reason
                                            FROM dedup_audit a JOIN duplicates d ON d.id = a.dup_id
                                            WHERE a.verdict LIKE 'suspect%' ORDER BY d.id''')]
    task.log(f'可疑的 {len(rows):,} 条，开始找回…')
    locate = _dup_locator(root)
    dest = root / 'books' / '_restored'
    dest.mkdir(parents=True, exist_ok=True)
    done, missing, dup_again = 0, 0, 0
    for i, r in enumerate(rows):
        if task.is_cancelled():
            break
        if i % 50 == 0:
            task.set_progress(int(100 * i / max(len(rows), 1)), f'找回 {i:,}/{len(rows):,}')
        src = locate(r)
        if src is None:
            missing += 1
            continue
        target = dest / src.name
        k = 1
        while target.exists():
            target = dest / f'{src.stem}_{k}{src.suffix}'
            k += 1
        try:
            shutil.move(str(src), str(target))        # 挪回来（不是复制）：记录删了，隔离区里那份也就用不着了
        except Exception as e:
            task.log(f'挪不回来 {src.name}：{e}')
            continue
        rel = str(target.relative_to(root)).replace('\\', '/')
        try:
            nid = _register_file(conn, target, rel, target.stem, '副本找回')
        except Exception:
            nid = None
        if not nid:
            dup_again += 1
        conn.execute('DELETE FROM duplicates WHERE id=?', (r['dup_id'],))
        conn.execute('DELETE FROM dedup_audit WHERE dup_id=?', (r['dup_id'],))
        conn.commit()
        done += 1
    conn.close()
    task.detail = {'restored': done, 'missing': missing}
    msg = f'找回 {done:,} 本，放在 books/_restored/'
    if missing:
        msg += f'；{missing:,} 条在隔离区里找不到副本文件（已经删掉了），跳过'
    task.set_progress(100, msg + '。下次「扫描」会按现在的规则重新判断：真重复的核对后再清，不是的两本都留')


def _sha256_file(p: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    try:
        with open(p, 'rb') as f:
            for chunk in iter(lambda: f.read(1 << 20), b''):
                h.update(chunk)
    except Exception:
        return ''
    return h.hexdigest()


def task_purge_quarantine_legacy(task: Task, root: Path, apply: bool = False):
    """（v4.8.x，按去重记录 + 复核结论）清理隔离区：只删「书库里确定还有一份」的文件，别的一律不动。能删的两种：
      ① 复核过无误（副本内容整个在保留版里）、而且保留版现在还在书库、文件也在；
      ② 跟书库里某本书字节完全相同（不管有没有记录、有没有复核）。
    可疑的、还没复核到的、核对不了的、corrupted 文件夹，都留着。apply=False 只统计能腾出多少地方"""
    qroot = root / '_quarantine'
    if not qroot.exists():
        task.set_progress(100, '隔离区是空的')
        return
    conn = _lib_conn(root / 'library.db')
    conn.row_factory = sqlite3.Row
    _audit_table(conn)
    rows = [dict(r) for r in conn.execute('''SELECT d.id AS dup_id, d.dup_path, d.original_path, d.reason, a.verdict,
                                                   b.file_path AS keep_path
                                            FROM duplicates d LEFT JOIN dedup_audit a ON a.dup_id = d.id
                                            LEFT JOIN books b ON b.id = d.primary_book_id''')]
    lib_hash = {r[0]: r[1] for r in conn.execute("SELECT raw_hash, file_path FROM books WHERE raw_hash IS NOT NULL AND raw_hash != ''")}
    conn.close()
    locate = _dup_locator(root)
    ok_files, held = set(), set()
    for i, r in enumerate(rows):
        if task.is_cancelled():
            return
        if i % 5000 == 0:
            task.set_progress(int(30 * i / max(len(rows), 1)), f'对记录 {i:,}/{len(rows):,}')
        f = locate(r)
        if f is None:
            continue
        f = f.resolve()
        if r['verdict'] == 'ok' and r['keep_path'] and (root / r['keep_path']).is_file():
            ok_files.add(f)
        else:
            held.add(f)              # 有记录、但没确认无误：这个文件先留着
    files = []
    for dp, _, fs in os.walk(qroot):
        if Path(dp).resolve() == (qroot / 'corrupted').resolve() or (qroot / 'corrupted').resolve() in Path(dp).resolve().parents:
            continue                 # 入库时读不了的坏文件，跟去重无关，不碰
        files += [Path(dp) / fn for fn in fs]
    can, keep_n, keep_sz, can_sz = [], 0, 0, 0
    for i, f in enumerate(files):
        if task.is_cancelled():
            return
        if i % 200 == 0:
            task.set_progress(30 + int(65 * i / max(len(files), 1)), f'看隔离区的文件 {i:,}/{len(files):,}（没有确认的要算一下指纹）')
        try:
            sz = f.stat().st_size
        except Exception:
            continue
        rf = f.resolve()
        sure = rf in ok_files and rf not in held
        if not sure:
            h = _sha256_file(f)
            twin = lib_hash.get(h) if h else None
            sure = bool(twin and (root / twin).is_file())
            if i % VERIFY_BATCH == 0:
                time.sleep(VERIFY_PAUSE / 2)
        if sure:
            can.append(f)
            can_sz += sz
        else:
            keep_n += 1
            keep_sz += sz
    mb = lambda x: f'{x / 1048576:,.0f} MB' if x < 1 << 30 else f'{x / (1 << 30):,.1f} GB'
    task.detail = {'can': len(can), 'can_size': can_sz, 'keep': keep_n, 'keep_size': keep_sz}
    if not apply:
        task.set_progress(100, f'能删 {len(can):,} 个文件、腾出 {mb(can_sz)}（书库里确定还有一份）；'
                               f'留着 {keep_n:,} 个（{mb(keep_sz)}：可疑的、还没复核到的、核对不了的）')
        return
    gone = 0
    for i, f in enumerate(can):
        if task.is_cancelled():
            break
        if i % 200 == 0:
            task.set_progress(95 + int(5 * i / max(len(can), 1)), f'删除 {i:,}/{len(can):,}')
        try:
            f.unlink()
            gone += 1
        except Exception:
            try:
                os.chmod(f, 0o666)
                f.unlink()
                gone += 1
            except Exception:
                pass
    for dp, ds, fs in sorted(os.walk(qroot), key=lambda x: -len(x[0])):     # 删空了的文件夹也删掉
        if Path(dp) != qroot and not os.listdir(dp):
            try:
                os.rmdir(dp)
            except Exception:
                pass
    task.set_progress(100, f'删了 {gone:,} 个文件、腾出约 {mb(can_sz)}；留着 {keep_n:,} 个（{mb(keep_sz)}）。'
                           f'可疑的找回、再扫描几轮复核完以后，再点一次能删得更多')


# ============================================================
# v4.9.0 全库按正文互相比对的去重 / 隔离区清理（实现见 tools/fulldedup.py）
# ============================================================
def dedup_lib_sig(root) -> str:
    """书库有没有变过的粗略签名：本数、最大 id、总大小、路径总长。扫描完记一个，点「去重」时再算一个：
    一样就直接用扫描结果，不重扫（v4.9.5）。只读一次 books 表的几列，十万本几十毫秒"""
    try:
        conn = sqlite3.connect(str(Path(root) / 'library.db'), timeout=5.0)
        try:
            r = conn.execute('SELECT COUNT(*), IFNULL(MAX(id), 0), IFNULL(SUM(file_size), 0), '
                             'IFNULL(SUM(LENGTH(file_path)), 0) FROM books').fetchone()
        finally:
            conn.close()
        return ':'.join(str(x) for x in r)
    except Exception:
        return ''


def task_dedup_scan(task: Task, root: Path, cached: bool = False):
    """查重：每本书和全库每本书按正文比，内存有上限、读过的书记住指纹（第二次起只读新书）。
    结果的结构和以前一样：预览、手动指定保留版、「不是重复」、去重执行都照旧。
    cached=True：不扫描，只按上次扫描存下的核对结论排出要清的（「去重」用，见 fulldedup.scan）"""
    import fulldedup as fd
    root = Path(root)
    sig0 = dedup_lib_sig(root)
    groups, st = fd.scan(task, root, cached=cached)
    if groups is None:
        return
    gid = 0
    for ly in ('hash', 'title', 'stub'):
        for g in groups[ly]:
            g['gid'] = gid
            gid += 1
    n_hash = sum(len(g['remove']) for g in groups['hash'])
    n_title = sum(len(g['remove']) for g in groups['title'])
    n_stub = sum(len(g['remove']) for g in groups['stub'])
    total, rm = st['total'], n_hash + n_title + n_stub
    task.detail.update({'total_books': total, 'dup_hash': n_hash, 'dup_title': n_title, 'dup_stub': n_stub,
                        'total_removable': rm, 'after_dedup': total - rm, 'anomaly_count': 0,
                        'kept_why': st['kept_why'], 'preview': fd.build_preview(groups, 3000), 'history': None,
                        'engine': 'full'})
    sig1 = dedup_lib_sig(root)
    # 扫描中途书库变了（自动入库、收件箱监控）：不留签名，之后点「去重」会重扫
    task.detail['lib_sig'] = sig1 if sig1 == sig0 else ''
    task.detail['scanned_at'] = datetime.now().isoformat(timespec='seconds')
    task._dedup_groups = groups
    if cached:
        task.set_progress(100, f"按上次扫描的结论：可清理 {rm:,} 本" +
                          (f"（扫描后新加 / 改过的 {st.get('new', 0) + st.get('changed', 0):,} 本这次不动）"
                           if st.get('new') or st.get('changed') else ''))
        return
    sv = _save_dedup_round(root, {'need': st['need'], 'capped': 0, 'fresh': st['fresh'], 'unread': 0, 'missing': st['missing']})
    task.detail['verify'] = sv
    msg = (f"全库按正文比对完：可清理 {rm:,} 本，清理后剩 {total - rm:,} 本"
           f"（正文核对 {st['need']:,} 对，这次新读 {st['reads']:,} 本，其余用上次的结果）")
    if st.get('non_txt'):
        msg += f"　{st['non_txt']:,} 本不是 txt：只清和别的文件内容完全相同的"
    if st.get('gone_left'):
        msg += f"　{st['gone_left']:,} 条记录的文件早就不在磁盘上、库里也没有同内容的书：没动"
    task.set_progress(100, msg)


def task_purge_quarantine(task: Task, root: Path, apply: bool = False):
    """清理隔离区：每个文件按正文核对，书库里确定还有完整一份的才删（不看历史记录对不对得上）"""
    import fulldedup as fd
    fd.purge(task, Path(root), apply)


def task_dedup_versions(task: Task, root: Path, apply: bool = False):
    """v4.9.8 同书多版本：每组留最全的一本（章节 → 番外 → 字数；章节没识别出来就按字数），
    其余挪进 _quarantine/versions_时间/（阅读记录、划线搬到留下那本，「以前清掉的」里能找回）。apply=false 只列出来"""
    import fulldedup as fd
    out = fd.versions(task, Path(root), apply=False)
    if not apply or not out:
        return

    class _S:
        pass
    st = _S()
    st._dedup_groups = {'hash': [], 'stub': [], 'title': [{'keep': g['keep'], 'remove': g['remove'], 'gid': f"v{i}"} for i, g in enumerate(out)]}
    task_dedup_apply(task, Path(root), st, qprefix='versions', reason='versions')


def task_empty_quarantine(task: Task, root: Path, apply: bool = False):
    """v4.9.7 手动清空隔离区：全部删掉、记录一起删；apply=false 只数一数"""
    import fulldedup as fd
    fd.empty_quarantine(task, Path(root), apply)


def task_restore_unique(task: Task, root: Path):
    """隔离区里书库没有的内容，挪回 books/_restored/ 重新入库"""
    import fulldedup as fd
    fd.restore_unique(task, Path(root))



class _Stage:
    """一键去重里的一步：进度换算到总进度的一段，日志前面标上第几步"""

    def __init__(self, task, n, total, p0, p1, name):
        self.t, self.p0, self.p1 = task, p0, p1
        self.tag = f'第 {n}/{total} 步 {name}：'
        self.logs = task.logs
        self.detail, self.status, self.error, self.message = {}, 'running', None, ''
        self.id, self.kind = getattr(task, 'id', ''), getattr(task, 'kind', '')

    def log(self, msg):
        self.message = msg
        self.t.log(self.tag + msg)

    def set_progress(self, pct, msg=None):
        self.t.set_progress(self.p0 + (self.p1 - self.p0) * max(0, min(100, pct)) / 100, (self.tag + msg) if msg else None)
        if msg:
            self.message = msg

    def is_cancelled(self):
        return self.t.is_cancelled()

    def cancel(self):
        self.t.cancel()


def task_dedup_auto(task: Task, root: Path, groups=None, scan_detail=None, overrides=None):
    """一键去重（v4.9.1）：扫描 → 清掉核对过的副本 → 清理隔离区 → 隔离区里书库没有的找回入库。
    全程不用人看：只清「整本内容在另一本留下的书里」的，有一个字独有的段落都留着；你以前标的「不是重复」照样算。
    停了再点：读过的指纹、核对过的结论、已经清掉的都记着，接着往下做。

    v4.9.5 groups：刚点过「扫描」、之后书库没变，就直接用那次的结果（含预览里手动改的保留版 overrides），
    跳过第 1 步。原来扫描完再点「去重」，又把全库检查、找候选、核对从头跑一遍"""
    import fulldedup as fd
    root = Path(root)
    if groups is None:
        # v4.9.5 扫描过一轮完整的：只按存下的核对结论排出要清的（不读正文、不检查全库文件），几分钟内开始清。
        # 从没完整扫描过（或扫描半路停了）才先跑扫描
        cached = fd.has_full_scan(root)
        if cached:
            s1 = _Stage(task, 1, 4, 0, 15, '按上次扫描的结论排出要清的')
        else:
            task.log('还没有完整扫描过一轮：先扫描')
            s1 = _Stage(task, 1, 4, 0, 70, '查重')
        task_dedup_scan(s1, root, cached=cached)
        if task.is_cancelled() or not hasattr(s1, '_dedup_groups'):
            return
        groups, d1 = s1._dedup_groups, dict(s1.detail)
        p2 = 15 if cached else 70
    else:
        d1 = dict(scan_detail or {})
        task.log(f"第 1/4 步 查重：直接用刚才扫描的结果（{d1.get('scanned_at') or ''}，之后书库没变），不再重扫")
        task._dedup_groups = groups            # 停了带回去：已经清掉的组下次跳过
        p2 = 0
    rm = d1.get('total_removable', 0)
    moved = 0
    if rm or overrides:
        s2 = _Stage(task, 2, 4, p2, 85, '去重')
        _proc_dedup_apply(s2, root, groups, overrides or {})
        if task.is_cancelled():
            return
        if s2.status == 'error':
            task.status, task.error = 'error', s2.error
            return
        moved = (s2.detail or {}).get('moved', 0)
    else:
        task.log('第 2/4 步 去重：没有要清的')
    s3 = _Stage(task, 3, 4, 85, 96, '清理隔离区')
    kept = {}
    # light：不再检查全库文件、不读新书（第 1 步刚扫过 / 刚按存下的结论排过），用到哪本确认哪本
    d3 = fd.purge(s3, root, True, keep=kept, light=True) or {}
    if task.is_cancelled():
        return
    restored = 0
    if d3.get('keep'):
        s4 = _Stage(task, 4, 4, 96, 100, '找回')
        restored = fd.restore_unique(s4, root, cls=kept.get('cls')) or 0
    mb = lambda x: f'{(x or 0) / (1 << 30):,.1f} GB' if (x or 0) >= 1 << 30 else f'{(x or 0) / 1048576:,.0f} MB'
    task.detail = {'removed': rm, 'moved': moved, 'purged': d3.get('deleted', 0), 'purged_size': d3.get('can_size', 0),
                   'restored': restored, 'total_books': d1.get('total_books'), 'kept_why': d1.get('kept_why')}
    msg = (f"一键去重完成：清掉 {rm:,} 本副本（每本都核对过整本内容在留下的那本里），书库剩 {d1.get('after_dedup', 0):,} 本；"
           f"隔离区删了 {d3.get('deleted', 0):,} 个文件、腾出 {mb(d3.get('can_size'))}")
    if restored:
        msg += f"；{restored:,} 个书库里没有的内容已找回到 books/_restored/（下次一键去重会再核对它们）"
    else:
        msg += '；隔离区已清空'
    task.set_progress(100, msg)


# ============================================================
# 任务 3: AI 内容打标签
# ============================================================
def estimate_classify_cost(root: Path, scope: str, scope_value: str = None) -> dict:
    """预估打标签的范围和成本"""
    conn = _lib_conn(root / 'library.db')
    conn.row_factory = sqlite3.Row

    where, params = _build_scope_where(scope, scope_value)
    sql = f'SELECT COUNT(*) FROM books WHERE {where}'
    n = conn.execute(sql, params).fetchone()[0]
    conn.close()

    # 粗略估算：每本约 1500 token 输入 + 100 输出
    # DeepSeek: 输入 ~1元/百万token, 输出 ~2元/百万token
    in_tokens = n * 1500
    out_tokens = n * 100
    cost_rmb = in_tokens / 1_000_000 * 1 + out_tokens / 1_000_000 * 2
    minutes = n * 1.5 / 60  # 每本约 1.5 秒（含限速）

    return {
        'count': n,
        'est_cost_rmb': round(cost_rmb, 2),
        'est_minutes': round(minutes, 1),
        'scope': scope,
        'scope_value': scope_value,
    }


def _build_scope_where(scope: str, scope_value: str = None):
    """根据范围构建 WHERE 子句"""
    if scope == 'all':
        return '1=1', []
    elif scope == 'untagged':
        # 没有体裁标签、而且没问过 AI 的书。v4.9.2：问过但 AI 没给标签的、正文太短的记在 proc_classify_at，
        # 原来每次重开都要再读一遍、再花一次钱；想重问选「全部」
        return '''proc_classify_at IS NULL AND id NOT IN (
            SELECT DISTINCT bt.book_id FROM book_tags bt
            JOIN tags t ON t.id=bt.tag_id WHERE t.kind='genre'
        )''', []
    elif scope == 'take':
        return 'take_to_tablet=1', []
    elif scope == 'author' and scope_value:
        return 'author=?', [scope_value]
    else:
        return '1=1', []


def task_import_folder(task: Task, root: Path, folder: str, move: bool = True):
    """批量入库：扫描一个文件夹里的所有小说文件，解压/去重后入库。
    用线程内独立的 Library（自带独立 sqlite 连接），不动主连接。"""
    task.set_progress(3, f'开始扫描：{folder}')
    p = Path(folder).expanduser()
    if not p.exists():
        task.set_progress(100, '找不到这个文件夹：' + folder)
        task.detail = {'error': 'not_found'}
        return
    try:
        from mylib_core import Library, scan_and_import
        lib2 = Library(str(root))
        task.set_progress(10, '正在扫描、去重、入库（大文件夹会比较久）…')
        # v4.8.3：默认「移入」——文件进了书库，原处就不留了（重复的那份进隔离区）。原来是复制，微信 / 下载目录里一直留着一份
        stats = scan_and_import(lib2, [str(p)], move=move, cleanup_orphans=False)
        try:
            lib2.conn.close()
        except Exception:
            pass
        new = stats.get('new', 0); dup = stats.get('dup', 0)
        task.detail = {'stats': stats}
        task.set_progress(100, f'完成：新增 {new} 本，重复跳过 {dup} 本')
    except Exception as e:
        import traceback
        task.log(traceback.format_exc()[:1000])
        task.set_progress(100, '入库出错：' + str(e))
        task.detail = {'error': str(e)}

def task_auto_collect(task: Task, root: Path, move: bool = False, dry_run: bool = True):
    """自动收拢散落的小说：扫微信/QQ 接收、下载、桌面等常见位置并入库。
    dry_run=True 只预览（不动任何文件）；move=True 时入库后把原文件移进书库（从原处移走）。"""
    from pathlib import Path as _P
    home = _P.home()
    docs = home / 'Documents'
    cand = []
    def add(p):
        try:
            if p and p.exists() and p.is_dir():
                cand.append(p)
        except Exception:
            pass
    # 微信（新版 xwechat_files / 旧版 WeChat Files），文件接收目录
    for base in (docs, home):
        try:
            for d in base.glob('WeChat Files/*/FileStorage/File'):
                add(d)
            for d in base.glob('xwechat_files/*/msg/file'):
                add(d)
        except Exception:
            pass
    # QQ / TIM 接收
    try:
        for d in docs.glob('Tencent Files/*/FileRecv'):
            add(d)
        for d in docs.glob('Tencent Files/*/nt_qq/*/file'):
            add(d)
    except Exception:
        pass
    # 下载 / 桌面
    add(home / 'Downloads')
    add(home / 'Desktop')
    # 路径去重
    seen, locs = set(), []
    for p in cand:
        s = str(p).lower()
        if s not in seen:
            seen.add(s); locs.append(str(p))
    task.detail['locations'] = locs
    if not locs:
        task.set_progress(100, '没找到常见的微信/QQ/下载/桌面目录。可用上面的「批量入库」手动指定文件夹。')
        return
    names = '、'.join(_P(x).name for x in locs)
    task.set_progress(8, ('预览（不动文件）：' if dry_run else '入库：') + '扫描 ' + names)
    try:
        from mylib_core import Library, scan_and_import
        lib2 = Library(str(root))
        stats = scan_and_import(lib2, locs, move=(move and not dry_run),
                                dry_run=dry_run, cleanup_orphans=False)
        try:
            lib2.conn.close()
        except Exception:
            pass
        new = stats.get('new', 0); dup = stats.get('dup', 0)
        task.detail['stats'] = stats
        if dry_run:
            task.set_progress(100, f'预览：约可新增 {new} 本（重复 {dup} 本会自动跳过）。确认无误后点「执行入库」，会把它们移进书库（原处移走）。')
        else:
            task.set_progress(100, f'完成：新增 {new} 本，重复跳过 {dup} 本。原文件已移入书库。')
    except Exception as e:
        import traceback
        task.log(traceback.format_exc()[:1000])
        task.set_progress(100, '出错：' + str(e))
        task.detail['error'] = str(e)

def task_classify(task: Task, root: Path, ai_config: dict, scope: str,
                  scope_value: str = None, apply: bool = True):
    """AI 读内容打标签。
    v4.9.2 修了几处会跑几天、把电脑拖死、停了又从头来的问题：
      · 只读每本书开头（见 read_book_text），不再整本读
      · 不再一口气把几万本全塞进线程池：同时只有十来本在排队，点「停止」马上停（原来停止后还会把排队的几万本跑完）
      · 每本书问完都记下来（proc_classify_at），AI 没给标签的、正文太短的下次不再重问；
        每 20 本或每 15 秒提交一次，断电、死机最多丢最后十几本
      · 进度按全库算：重开接着跑时从 26% 往上走，不再从 0% 开始、看着像重跑
      · key 无效、余额不足直接停；网络断了先歇一会再试，不会把剩下的书全刷成「失败」
      · 放在子进程里跑（见 _PROC_FUNCS），低优先级，内存跟服务进程分开"""
    import concurrent.futures as cf
    import urllib.error

    api_key = ai_config.get('api_key', '')
    base_url = ai_config.get('base_url', 'https://api.deepseek.com/v1').rstrip('/')
    model = ai_config.get('model', 'deepseek-chat')
    if not api_key:
        raise RuntimeError('API key 未配置')

    conn = _lib_conn(Path(root) / 'library.db')
    conn.row_factory = sqlite3.Row
    has_mark = 'proc_classify_at' in {r[1] for r in conn.execute('PRAGMA table_info(books)')}
    if not has_mark:
        try:
            conn.execute('ALTER TABLE books ADD COLUMN proc_classify_at TEXT DEFAULT NULL')
            conn.commit()
            has_mark = True
        except Exception:
            pass

    where, params = _build_scope_where(scope, scope_value)
    if not has_mark:
        where = where.replace('proc_classify_at IS NULL AND ', '')
    rows = conn.execute(
        f'SELECT id, title, author, file_path, file_ext FROM books WHERE {where} ORDER BY id',
        params).fetchall()
    todo = [r for r in rows if (r['file_ext'] or '').lower().lstrip('.') in ('txt', 'text')]
    lib_total = conn.execute('SELECT COUNT(*) FROM books').fetchone()[0]
    already = conn.execute("SELECT COUNT(DISTINCT bt.book_id) FROM book_tags bt "
                           "JOIN tags t ON t.id=bt.tag_id WHERE t.kind='genre'").fetchone()[0]
    task.detail['total'] = len(todo)
    task.log(f'这次要问 {len(todo):,} 本（全库 {lib_total:,} 本，已有标签 {already:,} 本，'
             f'不是 txt 的 {len(rows) - len(todo):,} 本跳过）')
    if not todo:
        conn.close()
        task.set_progress(100, '没有要打标签的书')
        return

    from classify_genres import CLASSIFY_PROMPT
    tag_ids = {r[1]: r[0] for r in conn.execute("SELECT id, name FROM tags WHERE kind='genre'")}

    CONCURRENCY = 5
    FATAL = {401: 'API key 无效或已过期，到设置里检查',
             402: '接口余额不足，充值后再点开始（问过的不会重复花钱）',
             403: '这个 key 没有调用权限（或被封禁），到接口平台查看'}

    def _prep_and_call(row):
        filepath = Path(root) / row['file_path']
        if not filepath.exists():
            return row['id'], 'gone', None
        text = read_book_text(filepath, max_chars=3000)
        if len(text) < 100:
            return row['id'], 'short', None
        prompt = CLASSIFY_PROMPT.format(title=row['title'] or '', author=row['author'] or '', text=text)
        try:
            return row['id'], 'ok', _classify_one(prompt, api_key, base_url, model)
        except urllib.error.HTTPError as e:
            if e.code in FATAL:
                return row['id'], 'fatal', FATAL[e.code]
            return row['id'], 'fail', f'HTTP {e.code}'
        except Exception as e:
            return row['id'], 'fail', str(e)[:80]

    st = {'tagged': 0, 'empty': 0, 'skipped': 0, 'failed': 0, 'done': 0}
    pending_marks = []
    last = {'commit': time.time(), 'prog': 0.0}
    by_id = {r['id']: r for r in todo}

    def save_tags(bid, genres):
        for g in genres:
            tid = tag_ids.get(g)
            if tid is None:
                tid = conn.execute("INSERT INTO tags (name, kind) VALUES (?, 'genre')", (g,)).lastrowid
                tag_ids[g] = tid
            conn.execute('INSERT OR IGNORE INTO book_tags (book_id, tag_id) VALUES (?, ?)', (bid, tid))

    def commit():
        if has_mark and pending_marks:
            ts = datetime.now().isoformat(timespec='seconds')
            conn.executemany('UPDATE books SET proc_classify_at=? WHERE id=?', [(ts, i) for i in pending_marks])
            pending_marks.clear()
        conn.commit()
        last['commit'] = time.time()

    def handle(bid, kind, payload):
        """处理一本的结果；返回 'fatal' 消息或 None"""
        st['done'] += 1
        if kind == 'ok':
            if payload and apply:
                save_tags(bid, payload)
                st['tagged'] += 1
            else:
                st['empty'] += 1
            pending_marks.append(bid)
        elif kind == 'short':
            st['skipped'] += 1
            pending_marks.append(bid)        # 正文不到 100 字：问了也白问，记下来不再读
        elif kind == 'gone':
            st['skipped'] += 1
        elif kind == 'fatal':
            return payload
        else:
            st['failed'] += 1
            if st['failed'] <= 200 or st['failed'] % 100 == 0:
                task.log(f'失败 {by_id[bid]["title"]}: {payload}')
        return None

    it = iter(todo)
    pool = cf.ThreadPoolExecutor(max_workers=CONCURRENCY)
    inflight = set()
    fatal_msg, fail_streak = None, 0
    try:
        while True:
            # 同时只有 2×并发 本在排队：读文件、等接口的都在这里，停止时不会再有几万本排着
            while len(inflight) < CONCURRENCY * 2 and fatal_msg is None and not task.is_cancelled():
                r = next(it, None)
                if r is None:
                    break
                inflight.add(pool.submit(_prep_and_call, r))
            if not inflight:
                break
            finished, _ = cf.wait(inflight, timeout=1.0, return_when=cf.FIRST_COMPLETED)
            for fut in finished:
                inflight.discard(fut)
                bid, kind, payload = fut.result()
                fm = handle(bid, kind, payload)
                if fm:
                    fatal_msg = fm
                fail_streak = fail_streak + 1 if kind == 'fail' else (0 if kind == 'ok' else fail_streak)
            if fatal_msg or task.is_cancelled():
                # 已经发出去的几个请求等它回来、照样记下（钱已经花了）；还没开始的直接取消
                for f in inflight:
                    f.cancel()
                for fut in cf.as_completed([f for f in inflight if not f.cancelled()]):
                    handle(*fut.result())
                inflight.clear()
                break
            if fail_streak >= 20:
                # 连着 20 本失败：多半是断网或接口限流。先存盘，歇一分钟再接着试，不把剩下的书全刷成失败
                commit()
                task.log(f'连续 {fail_streak} 本失败（网络断了或接口限流？），歇 60 秒再试')
                for _ in range(60):
                    if task.is_cancelled():
                        break
                    time.sleep(1)
                fail_streak = 0
            now = time.time()
            if len(pending_marks) >= 20 or now - last['commit'] > 15:
                commit()
            if now - last['prog'] > 2:
                last['prog'] = now
                task.set_progress(int(100 * (already + st['done']) / max(already + len(todo), 1)),
                                  f"全库已有标签 {already + st['tagged']:,} 本 · 这次 {st['done']:,}/{len(todo):,}"
                                  f"（新打 {st['tagged']:,}，AI 没给标签 {st['empty']:,}，"
                                  f"跳过 {st['skipped']:,}，失败 {st['failed']:,}）")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        try:
            commit()
        finally:
            conn.close()

    task.detail.update({k: st[k] for k in ('tagged', 'empty', 'skipped', 'failed')})
    summary = (f"新打 {st['tagged']:,} 本，AI 没给标签 {st['empty']:,}，跳过 {st['skipped']:,}，"
               f"失败 {st['failed']:,}" + ('（失败的下次点开始会再试）' if st['failed'] else ''))
    if fatal_msg:
        raise RuntimeError(fatal_msg + '　' + summary)
    if task.is_cancelled():
        task.log('已停止：' + summary + '。再点开始接着往下做，问过的不会再问')
        return
    task.set_progress(100, '完成：' + summary)


def _classify_one(prompt: str, api_key: str, base_url: str, model: str) -> list:
    """调用 API 分类单本书"""
    import urllib.request
    from classify_genres import GENRES_SET

    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 150,
    }, ensure_ascii=False).encode('utf-8')

    req = urllib.request.Request(
        f'{base_url}/chat/completions', data=payload,
        headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {api_key}'},
        method='POST')
    with urllib.request.urlopen(req, timeout=40) as resp:
        result = json.loads(resp.read())
    content = result['choices'][0]['message']['content']

    # 解析返回的标签
    genres = []
    for g in re.split(r'[,，、\s]+', content):
        g = g.strip().strip('。.').lower()
        if g in GENRES_SET:
            genres.append(g)
    return genres[:6]  # 最多6个


# ============================================================
# 任务 4: 作者合并
# ============================================================
def task_merge_authors(task: Task, root: Path, apply: bool = False):
    """作者别名发现/合并"""
    import merge_authors as ma
    conn = _lib_conn(root / 'library.db')

    alias_map = ma.build_full_alias_map(conn)
    conn.close()

    task.detail['alias_count'] = len(alias_map)
    task.log(f'共 {len(alias_map)} 条别名规则')

    if not apply:
        # 只预览
        preview = [{'alias': a, 'target': t} for a, t in list(alias_map.items())[:100]]
        task.detail['preview'] = preview
        task.set_progress(100, f'发现 {len(alias_map)} 条别名规则（预览模式）')
        return

    task.set_progress(20, '执行合并...')
    ma.apply_merge(root)
    task.set_progress(100, '作者合并完成')


import re as _re_na
# 这些是"描述性词"，不是作者名的一部分——书名里常被错当成作者
_NA_DESC = ['完结番外三篇','补全番外强推','完结+番外','番外三篇','近代架空','全EO文','番外强推',
            '完结','番外','补车番','补车','补番','补全','肉章','架空','全本','未删','无删减','原版',
            '更新','强推','换攻','正文','全文','合集','文包','每日更','日更','EO文','大哥']
def _core_author(name):
    """把'淮上-补车番/淮上肉章/priest完结番外三篇/火风L番外全EO文…'这类清成核心作者名。"""
    if not name:
        return name
    s = str(name).strip()
    # byXX / XX著 → 取作者部分，再清一次
    m = _re_na.search(r'(?:by|著)\s*([\u4e00-\u9fa5A-Za-z0-9]{2,16})\s*$', s, _re_na.I)
    if m:
        inner = m.group(1)
        return _core_author(inner) if inner != s else inner
    # 去日期 / 括注 / ※及其后
    s = _re_na.sub(r'\d{2,4}[.\-/年]\d{1,2}[.\-/月]?\d{0,2}日?', '', s)
    s = _re_na.sub(r'[（(【「][^）)】」]*[）)】」]', '', s)
    s = _re_na.split(r'[※★☆]', s)[0]
    # 作者名几乎不含句读/空格——出现就在第一处切断（通用兜底，覆盖我没枚举到的描述）
    s = _re_na.split(r'[，。！？；,;！\s]', s, 1)[0] or s
    # 砍掉"第一个出现的描述词"及其后面的所有内容（描述词不在开头时才砍）
    cut = len(s)
    for tok in _NA_DESC:
        i = s.find(tok)
        if 0 < i < cut:
            cut = i
    s = s[:cut].strip(' _-—、，,。.·\t')
    return s or str(name).strip()

def task_normalize_authors(task: Task, root: Path, apply: bool = False):
    """整理作者名：把书名解析残留（-补车番 / 肉章 / 完结番外 / byXX / 整句描述）规范成核心作者，
    并把'核心作者 + 纯英文数字尾巴'（如 火风L → 火风）并到一起。预览先看，执行会自动备份数据库。"""
    db = root / 'library.db'
    conn = _lib_conn(db, row=True)
    rows = conn.execute("SELECT id, author FROM books WHERE author IS NOT NULL AND author!=''").fetchall()
    # 第一遍：core_author
    new_of = {}
    for r in rows:
        ca = _core_author(r['author'])
        if ca:
            new_of[r['id']] = ca
    # 第二遍：前缀合并——若 A 是 B 的前缀(A≥2字)、且 B 去掉 A 后只剩英文/数字/符号（如 火风L→火风），把 B 并到 A
    cleaned = set(new_of.values())
    short_first = sorted(cleaned, key=len)
    remap = {}
    for b in cleaned:
        for a in short_first:
            if a != b and len(a) >= 2 and b.startswith(a) and _re_na.fullmatch(r'[A-Za-z0-9_\-]+', b[len(a):] or 'x'):
                remap[b] = a
                break
    if remap:
        for bid in list(new_of):
            new_of[bid] = remap.get(new_of[bid], new_of[bid])
    # 统计真正发生变化的
    changes = []
    for r in rows:
        old = r['author']; na = new_of.get(r['id'], old)
        if na and na != old:
            changes.append((r['id'], old, na))
    # 折叠了多少作者（变化前后不同名）
    affected_authors = sorted({c[1] for c in changes})
    examples = [{'from': c[1], 'to': c[2]} for c in changes[:40]]
    task.detail['changed'] = len(changes)
    task.detail['authors_affected'] = len(affected_authors)
    task.detail['examples'] = examples
    if not apply:
        conn.close()
        task.set_progress(100, f'预览：可规范 {len(changes)} 本、合并 {len(affected_authors)} 个杂作者名。确认后点「执行」写回（会先自动备份数据库）。')
        return
    import shutil, time
    try:
        shutil.copy(str(db), str(db) + '.bak_' + time.strftime('%Y%m%d_%H%M%S'))
    except Exception:
        pass
    task.set_progress(40, '写回作者名...')
    cur = conn.cursor()
    for bid, _old, na in changes:
        cur.execute("UPDATE books SET author=? WHERE id=?", (na, bid))
    conn.commit(); conn.close()
    task.set_progress(100, f'完成：规范了 {len(changes)} 本的作者名，合并了 {len(affected_authors)} 个杂名。回书房强刷即可看到。')

def task_author_by_content(task: Task, root: Path, apply: bool = False):
    """按正文找回/合并作者：扫正文开头的作者标记（微博@/lofter/by/作者：/首发平台），
    把"标记相同但作者名不一致"的书归一到同一作者（如 抗病毒口服液→送泥一条鱼）。
    预览先看；执行前自动备份数据库。"""
    import author_from_content as afc
    db = root / 'library.db'
    conn = _lib_conn(db, row=True)
    task.set_progress(5, '扫描正文里的作者标记...')

    def prog(i, total):
        if total:
            task.set_progress(min(85, 5 + int(i / total * 80)), f'扫描正文 {i}/{total}...')

    clusters = afc.find_clusters(conn, root, on_progress=prog)
    examples, changed = [], 0
    for c in clusters:
        for b in c['books']:
            if b['author'] != c['suggested']:
                changed += 1
        examples.append({
            'handle': c['handle'], 'to': c['suggested'],
            'froms': sorted({b['author'] for b in c['books'] if b['author'] != c['suggested']}),
            'n': len(c['books']),
        })
    task.detail['clusters'] = len(clusters)
    task.detail['changed'] = changed
    task.detail['examples'] = examples[:40]
    if not apply:
        conn.close()
        task.set_progress(100, f'预览：按正文标记找到 {len(clusters)} 组同一作者的不同笔名，可归一 {changed} 本。确认后点「执行」（会先自动备份数据库）。')
        return
    import shutil, time
    try:
        shutil.copy(str(db), str(db) + '.bak_' + time.strftime('%Y%m%d_%H%M%S'))
    except Exception:
        pass
    task.set_progress(90, '写回作者名...')
    n = afc.apply_clusters(conn, clusters)
    conn.close()
    task.set_progress(100, f'完成：按正文合并了 {len(clusters)} 组笔名，规范 {n} 本的作者。回书房强刷即可看到。')

def task_list_all_reviews(task: Task, root: Path):
    """把能找到的所有总评/简评都列出来（当前库的所有副本 + 所有备份），全文，供你自己复制粘贴。
    只把"书名+简评全文 一字不差"的重复合并成一条、并标出它出现在哪些来源；
    只要简评内容有一点不同，就当作不同的两条分开列——绝不按作者或别的规则省略。"""
    import glob, os
    db = root / 'library.db'

    def src_name(p):
        if os.path.abspath(p) == os.path.abspath(str(db)):
            return '当前库'
        b = os.path.basename(p)
        # library.db.bak_auto_20260620_xxxx → 自动备份 06-20；其它 .bak_xxx 原样短名
        if 'bak_auto_' in b:
            tail = b.split('bak_auto_')[-1]
            return '自动备份 ' + (tail[:8] if len(tail) >= 8 else tail)
        if 'bak_before_dedup' in b:
            return '去重前备份'
        if 'bak_before_merge' in b:
            return '合并作者前备份'
        return b.replace('library.db.', '')

    by_review = {}     # (title, review) -> {'title','author','review','sources':set}
    order = []
    sources = [str(db)] + sorted(set(glob.glob(str(root / 'library.db.bak*')) + glob.glob(str(db) + '.bak*')))
    bak_count = 0
    for src in sources:
        try:
            cn = sqlite3.connect(src); cn.row_factory = sqlite3.Row
            rows = cn.execute("SELECT title, author, user_notes FROM books "
                              "WHERE user_notes IS NOT NULL AND TRIM(user_notes)<>''").fetchall()
            cn.close()
        except Exception:
            continue
        if src != str(db):
            bak_count += 1
        nm = src_name(src)
        for r in rows:
            review = (r['user_notes'] or '').strip()
            if not review:
                continue
            title = (r['title'] or '').strip() or '(无题)'
            key = (title, review)
            if key not in by_review:
                by_review[key] = {'title': title, 'author': (r['author'] or '').strip(),
                                  'review': review, 'sources': set()}
                order.append(key)
            by_review[key]['sources'].add(nm)
    out = [{'title': by_review[k]['title'], 'author': by_review[k]['author'],
            'review': by_review[k]['review'], 'sources': '、'.join(sorted(by_review[k]['sources']))}
           for k in order]
    out.sort(key=lambda x: x['title'])
    task.detail['reviews'] = out
    task.set_progress(100, f'扫了当前库和 {bak_count} 份备份，列出全部 {len(out)} 条不同的简评（只合并一字不差的重复，按作者不省略）。下面逐条都能复制。')


def task_recover_reviews(task: Task, root: Path, apply: bool = False):
    """从数据库备份里找回丢失的简评/总评：扫 library.db 的各份 .bak 备份，
    找出"备份里写过简评、但现在库里这本是空的"，列出来或写回。"""
    import glob
    db = root / 'library.db'
    conn = _lib_conn(db, row=True)
    cur, cur_by_ta = {}, {}
    cur_by_title = {}
    try:
        for r in conn.execute("SELECT id, title, author, user_notes FROM books"):
            cur[r['id']] = r
            cur_by_ta[((r['title'] or '').strip(), (r['author'] or '').strip())] = r
            t = (r['title'] or '').strip()
            cur_by_title.setdefault(t, []).append(r)
    except Exception:
        pass
    baks = sorted(set(glob.glob(str(root / 'library.db.bak*')) + glob.glob(str(db) + '.bak*')))
    task.log(f'找到 {len(baks)} 份数据库备份')
    found = {}
    for bak in baks:
        try:
            b = sqlite3.connect(bak); b.row_factory = sqlite3.Row
            rows = b.execute("SELECT id, title, author, user_notes FROM books "
                             "WHERE user_notes IS NOT NULL AND TRIM(user_notes)<>''").fetchall()
        except Exception:
            continue
        for r in rows:
            review = (r['user_notes'] or '').strip()
            if not review:
                continue
            now = cur.get(r['id']) or cur_by_ta.get(((r['title'] or '').strip(), (r['author'] or '').strip()))
            if not now:
                # 作者可能被合并改过名 → 按书名兜底（只在该书名唯一时采用）
                same = cur_by_title.get((r['title'] or '').strip(), [])
                if len(same) == 1:
                    now = same[0]
            if now and not (now['user_notes'] or '').strip():
                key = now['id']
                # 同一本若多份备份都有，留最长的那条
                if key not in found or len(review) > len(found[key]['review']):
                    found[key] = {'id': now['id'], 'title': now['title'] or '', 'author': now['author'] or '', 'review': review}
        try:
            b.close()
        except Exception:
            pass
    # 库内同名找回：很多时候"总评"其实写在了这本书的另一个副本上（重复书还没去重）。
    # 把"有总评那一份"的总评，补给同名(同书名)但为空的那几本——不依赖任何备份。
    for title, rows in cur_by_title.items():
        if not title or len(rows) < 2:
            continue
        with_rv = [r for r in rows if (r['user_notes'] or '').strip()]
        empty = [r for r in rows if not (r['user_notes'] or '').strip()]
        if not with_rv or not empty:
            continue
        review = max((((r['user_notes'] or '').strip()) for r in with_rv), key=len)
        for r in empty:
            key = r['id']
            if key not in found or len(review) > len(found[key]['review']):
                found[key] = {'id': r['id'], 'title': r['title'] or '', 'author': r['author'] or '', 'review': review}
    task.detail['found'] = len(found)
    task.detail['examples'] = [{'title': v['title'], 'author': v['author'], 'review': v['review'][:80]}
                               for v in list(found.values())[:50]]
    if not apply:
        conn.close()
        msg = (f'从备份和同名副本里找到 {len(found)} 条现在库里缺失的简评，可恢复。确认后点「执行恢复」写回。'
               if found else '没找到可恢复的简评：备份里没有、同名的其它副本上也没有。可能这本确实没写过总评（评分≠总评），或写过的那份记录已被删除。')
        task.set_progress(100, msg)
        return
    conn.execute("PRAGMA busy_timeout=8000")
    n = 0
    restored = []
    for v in found.values():
        try:
            cur2 = conn.execute(
                "UPDATE books SET user_notes=? WHERE id=? AND (user_notes IS NULL OR TRIM(user_notes)='')",
                (v['review'], v['id']))
            if cur2.rowcount and cur2.rowcount > 0:
                n += 1
                restored.append(v['title'] or ('#' + str(v['id'])))
        except Exception as e:
            task.log(f'恢复 #{v["id"]} 失败: {e}')
    conn.commit(); conn.close()
    task.detail['restored'] = restored
    if n:
        more = '…' if len(restored) > 8 else ''
        task.set_progress(100, f'已恢复 {n} 条简评：' + '、'.join(restored[:8]) + more + '。回书房按 Ctrl+Shift+R 强刷查看。')
    else:
        task.set_progress(100, '没有写入：这些书现在库里要么已经有简评(不覆盖)、要么没匹配上。若你确定某本还空着，把书名发我单独查那一条。')


def task_recover_authors(task: Task, root: Path, apply: bool = False):
    """从书名找回佚名书的作者"""
    import recover_authors as ra
    conn = _lib_conn(root / 'library.db')
    conn.row_factory = sqlite3.Row

    task.set_progress(10, '读取已知作者...')
    known = ra.get_known_authors(conn)
    task.log(f'库里已知作者 {len(known)} 个')

    anon_list = [a for a in ra.ANON if a]
    placeholders = ','.join('?' * len(anon_list))
    rows = conn.execute(
        f'SELECT id, title, raw_title, author FROM books WHERE author IS NULL OR author IN ({placeholders})',
        anon_list).fetchall()
    task.set_progress(40, f'扫描 {len(rows)} 本佚名书...')

    # 从佚名书名里按词频推断作者（同一作者名作为首/尾段反复出现在多本不同书里），补进已知作者集，
    # 这样"书名_作者"这种没有 作者/by 标记、作者又还不在库里的，也能被匹配上。仍走预览，过目后再应用。
    anon_titles = [r['title'] or '' for r in rows]
    anon_titles += [r['raw_title'] for r in rows if r['raw_title']]
    inferred = ra.infer_authors_by_frequency(anon_titles, known)
    if inferred:
        known = known | inferred
        task.log(f'按书名词频推断出 {len(inferred)} 个疑似作者，一并用于匹配（如 {("、".join(sorted(inferred)[:8]))} …）')

    from collections import defaultdict
    recovered = defaultdict(list)
    updates = []
    for r in rows:
        # 先看清洗后的书名，没有再看原始文件名（作者常保留在原文件名里）
        author, how = ra.extract_author(r['title'] or '', known)
        if not author:
            try:
                author, how = ra.extract_author(r['raw_title'] or '', known)
            except Exception:
                author = None
        if author:
            recovered[author].append(r['title'])
            updates.append((author, r['id']))

    task.detail['recovered_count'] = len(updates)
    task.detail['author_count'] = len(recovered)
    task.detail['preview'] = [
        {'author': a, 'count': len(ts), 'samples': ts[:3]}
        for a, ts in sorted(recovered.items(), key=lambda x: -len(x[1]))[:50]
    ]
    task.log(f'能找回 {len(updates)} 本，归入 {len(recovered)} 个作者')

    if not apply:
        task.set_progress(100, f'可找回 {len(updates)} 本书的作者（预览模式）')
        conn.close()
        return

    task.set_progress(70, '写回作者...')
    conn.executemany('UPDATE books SET author=? WHERE id=?', updates)
    conn.commit()
    conn.close()
    task.set_progress(100, f'已找回 {len(updates)} 本书的作者')


# ============================================================
# 任务 5: 补全核查
# ============================================================
def task_audit_coverage(task: Task, root: Path, mrpro_path: Path):
    """母库 vs mrpro 逐作者补全核查"""
    from mrpro_utils import MrproFile
    from audit_author_coverage import _norm

    conn = _lib_conn(root / 'library.db')
    conn.row_factory = sqlite3.Row
    lib_authors = defaultdict(list)
    for r in conn.execute('SELECT title, author FROM books WHERE author IS NOT NULL AND author != ""'):
        lib_authors[r['author']].append(r['title'])
    conn.close()

    task.set_progress(40, '读取 mrpro...')
    with MrproFile(mrpro_path) as m:
        mrpro_books = m.get_books()

    mrpro_authors = defaultdict(list)
    for b in mrpro_books:
        author = (b.get('author') or '').strip()
        if not author:
            cat = b.get('category') or ''
            lines = [l.strip() for l in cat.split('\n') if l.strip()]
            if len(lines) >= 2:
                author = lines[-1]
        if author:
            mrpro_authors[author].append(b.get('book') or '')

    task.set_progress(70, '对比差额...')
    diffs = []
    for author, lib_books in lib_authors.items():
        tablet = mrpro_authors.get(author, [])
        diff = len(lib_books) - len(tablet)
        if diff > 0 and len(lib_books) >= 5:
            diffs.append({'author': author, 'lib': len(lib_books),
                          'tablet': len(tablet), 'diff': diff})
    diffs.sort(key=lambda x: -x['diff'])

    task.detail = {
        'lib_authors': len(lib_authors),
        'tablet_authors': len(mrpro_authors),
        'lib_total': sum(len(v) for v in lib_authors.values()),
        'tablet_total': len(mrpro_books),
        'diffs': diffs[:50],
    }
    task.set_progress(100, f'核查完成：{len(diffs)} 位作者有缺额')


def task_detect_finished(task: Task, root: Path, resume: bool = True):
    """全库扫描章节，识别完结/连载状态（纯本地，不花 API）。
    用 proc_finish_at 作"扫过没"的标记（之前用 chapter_count，但导入时就填了它，
    于是续跑总说'全扫过了'、其实没真扫）。resume=True 跳过 proc_finish_at 已填的，可中断续跑。"""
    from chapter_counter import count_chapters
    from datetime import datetime as _dt

    conn = _lib_conn(root / 'library.db')
    conn.row_factory = sqlite3.Row
    for col, ddl in [('is_finished', "ALTER TABLE books ADD COLUMN is_finished INTEGER DEFAULT NULL"),
                     ('chapter_count', "ALTER TABLE books ADD COLUMN chapter_count INTEGER DEFAULT NULL"),
                     ('extra_count', "ALTER TABLE books ADD COLUMN extra_count INTEGER DEFAULT NULL"),
                     ('proc_finish_at', "ALTER TABLE books ADD COLUMN proc_finish_at TEXT DEFAULT NULL")]:
        try:
            conn.execute(f'SELECT {col} FROM books LIMIT 1')
        except Exception:
            conn.execute(ddl)
            conn.commit()
    # 扫描记录表（进度备份/续跑）
    try:
        conn.execute('''CREATE TABLE IF NOT EXISTS processing_batch (
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, status TEXT DEFAULT 'running',
            total INTEGER DEFAULT 0, done INTEGER DEFAULT 0, last_book_id INTEGER DEFAULT 0,
            note TEXT DEFAULT '', started_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)''')
        conn.commit()
    except Exception:
        pass

    # 续跑：只扫 proc_finish_at 还没填的书
    if resume:
        rows = conn.execute('SELECT id, title, file_path FROM books WHERE proc_finish_at IS NULL').fetchall()
        already = conn.execute('SELECT COUNT(*) c FROM books WHERE proc_finish_at IS NOT NULL').fetchone()['c']
        if already > 0:
            task.log(f'续跑模式：已扫过 {already} 本，本次只扫剩下的 {len(rows)} 本')
    else:
        # 重新全扫：清掉所有标记，从头来
        conn.execute('UPDATE books SET proc_finish_at=NULL')
        conn.commit()
        rows = conn.execute('SELECT id, title, file_path FROM books').fetchall()
        already = 0
    total = len(rows)
    grand_total = total + already
    if total == 0:
        task.set_progress(100, '所有书都已扫描过（如想重扫，点"重新全扫"）')
        conn.close()
        return

    # 开一条扫描记录
    batch_id = None
    try:
        cur = conn.execute("INSERT INTO processing_batch(kind,status,total,done,note) VALUES('finish','running',?,0,?)",
                           (grand_total, f'续跑，剩 {total} 本' if resume else '全扫'))
        batch_id = cur.lastrowid
        conn.commit()
    except Exception:
        pass
    task.set_progress(5, f'开始扫描 {total} 本书的章节和完结状态...')

    now = lambda: _dt.now().strftime('%Y-%m-%d %H:%M:%S')
    finished_n = ongoing_n = unknown_n = done = 0
    last_id = 0
    batch = []

    def flush():
        if batch:
            conn.executemany('UPDATE books SET is_finished=?, chapter_count=?, extra_count=?, proc_finish_at=? WHERE id=?', batch)
            conn.commit()
            batch.clear()
        if batch_id:
            try:
                conn.execute("UPDATE processing_batch SET done=?, last_book_id=?, updated_at=? WHERE id=?",
                             (already + done, last_id, now(), batch_id)); conn.commit()
            except Exception:
                pass

    for r in rows:
        if task.is_cancelled():
            flush()
            if batch_id:
                try:
                    conn.execute("UPDATE processing_batch SET status='aborted', updated_at=? WHERE id=?", (now(), batch_id)); conn.commit()
                except Exception:
                    pass
            task.log(f'已暂停，本次扫了 {done} 本（已保存，下次可续跑）')
            conn.close()
            return
        fp = root / r['file_path']
        ts = now()
        is_fin = chap = extra = None
        if fp.exists():
            try:
                ch = count_chapters(fp)
                chap = ch.get('chapters') or 0
                extra = ch.get('extras') or 0
                conf = ch.get('finish_confidence', 'low')
                if conf in ('high', 'medium'):
                    is_fin = 1 if ch['finished'] else 0
                elif ch.get('finished'):
                    is_fin = 1
            except Exception:
                chap = 0
        else:
            chap = 0
        if is_fin == 1:
            finished_n += 1
        elif is_fin == 0:
            ongoing_n += 1
        else:
            unknown_n += 1
        batch.append((is_fin, chap, extra, ts, r['id']))
        last_id = r['id']
        done += 1
        if len(batch) >= 300:
            flush()
            task.detail = {'total': grand_total, 'scanned': already + done,
                           'finished': finished_n, 'ongoing': ongoing_n, 'unknown': unknown_n}
            task.set_progress(5 + int(done / total * 90),
                              f'已扫描 {already + done}/{grand_total}（完结 {finished_n}）')
    flush()
    if batch_id:
        try:
            conn.execute("UPDATE processing_batch SET status='done', updated_at=? WHERE id=?", (now(), batch_id)); conn.commit()
        except Exception:
            pass
    # 全库累计统计：续跑时本次可能只扫了几本，但用户想看的是全库到底多少完结
    # （之前只报"本次扫的"，断点续跑后看着像"只有 2 本完结"，其实那是这次新扫的 2 本）
    cum_fin = cum_ong = cum_unk = 0
    try:
        cum_fin = conn.execute('SELECT COUNT(*) c FROM books WHERE is_finished=1').fetchone()['c']
        cum_ong = conn.execute('SELECT COUNT(*) c FROM books WHERE is_finished=0').fetchone()['c']
        cum_unk = conn.execute('SELECT COUNT(*) c FROM books WHERE is_finished IS NULL').fetchone()['c']
    except Exception:
        pass
    conn.close()

    task.detail = {'total': grand_total, 'scanned': already + done,
                   'finished': finished_n, 'ongoing': ongoing_n, 'unknown': unknown_n,
                   'cum_finished': cum_fin, 'cum_ongoing': cum_ong, 'cum_unknown': cum_unk}
    task.set_progress(100,
        f'完结识别完成：本次扫 {done} 本（其中完结 {finished_n}）。全库累计：完结 {cum_fin}，连载/未完 {cum_ong}，未标记 {cum_unk}')


# ============================================================
# 任务：AI 整理作者别名 / 书名杂质（v4.7.5）
# ============================================================
# 本地规则（_core_author、按正文找回）处理不了的两类：
#   · 别名：同一个人的繁简体、拼音、换了笔名、带不带后缀（「淮上」「淮上_」「Huai Shang」）
#   · 书名杂质：「[更92] 我在虫族直播教做爱（总攻）」「在虫族努力生存的每一天（总攻）」这种
#     网站标签、更新进度、括号备注混在书名里，导致查重对不上、书架上一本书出现三次
# 做法：先在本地把「可疑」的挑出来，只把这些发给 AI（只发作者名和书名，不发正文），
# AI 只做判断，结果先预览、确认后才写回，写回前自动备份数据库。
# 不把全部 13 万本都发过去：大部分作者名、书名是干净的，发了既贵又容易让 AI 乱改。

_TITLE_NOISE = re.compile(
    r'(^\s*[\[【（(]\s*(更|完|连载|已完结|全本|精校|无删|番外|\d)[^\]】）)]{0,12}[\]】）)])'   # [更92] 【完结】
    r'|([（(【\[][^）)】\]]{1,12}[）)】\]]\s*$)'                                               # 结尾括号备注（总攻）
    r'|(txt|全本|精校版?|无删减?|完结\+?番外|作者[:：]|by\s*\S+$)', re.I)


_NO_THINK_UNSUPPORTED = {}        # base_url -> True：这个接口不认 thinking 参数

# 这次任务用了多少 token（输入 / 输出 / 其中思考），进度里显示出来，花了多少心里有数
_USAGE = {'in': 0, 'out': 0, 'think': 0, 'calls': 0}
_USAGE_LOCK = threading.Lock()


def _note_usage(i, o, t):
    with _USAGE_LOCK:
        _USAGE['in'] += int(i); _USAGE['out'] += int(o); _USAGE['think'] += int(t); _USAGE['calls'] += 1


def _usage_text():
    u = _USAGE
    if not u['calls']:
        return ''
    return f" · 已用 {u['calls']} 次请求，输入 {u['in'] / 1e4:.1f} 万 / 输出 {u['out'] / 1e4:.1f} 万 token" + \
        (f"（其中思考 {u['think'] / 1e4:.1f} 万）" if u['think'] else '')


class AiFatal(RuntimeError):
    """再发多少批也不会好的错误：余额不足、key 无效、没权限。碰到一次整个任务就停"""


_FATAL_HTTP = {
    401: 'API key 无效或已过期，到设置里检查',
    402: '接口余额不足，充值后再点开始（问过的不会重复花钱）',
    403: '这个 key 没有调用权限（或被封禁），到接口平台查看',
}


class AiTruncated(RuntimeError):
    """回复被截断（finish_reason = length）。thinking=True 表示是模型的思考过程把额度吃掉了。"""
    def __init__(self, msg, thinking=False):
        super().__init__(msg)
        self.thinking = thinking


def _ai_json(cfg: dict, prompt: str, max_tokens: int = 3000):
    import urllib.request
    import urllib.error
    base = (cfg.get('base_url') or 'https://api.deepseek.com').rstrip('/')

    def post(mt, no_think=True):
        body = {
            'model': cfg.get('model') or 'deepseek-chat',
            'messages': [{'role': 'user', 'content': prompt}],
            'temperature': 0, 'max_tokens': mt,
        }
        # v4.8.8 关掉思考。deepseek-v4-flash / v4-pro、V3.1 之后的混合模型默认是「先思考再回答」，
        # 思考过程也占输出额度，一批几十条就被截断 —— 这才是 v4.8.7 拆到 4 条还截断的原因。
        # 整理这种活不需要思考。不认识这个参数的接口会 400，那就去掉再发一次，并记住以后不再带。
        if no_think and not _NO_THINK_UNSUPPORTED.get(base):
            body['thinking'] = {'type': 'disabled'}
        payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(f'{base}/chat/completions', data=payload, method='POST',
                                     headers={'Content-Type': 'application/json', 'Authorization': f"Bearer {cfg.get('api_key', '')}"})
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read())
            u = data.get('usage') or {}
            det = u.get('completion_tokens_details') or {}
            _note_usage(u.get('prompt_tokens') or 0, u.get('completion_tokens') or 0,
                        det.get('reasoning_tokens') or 0)
            ch = data['choices'][0]
            ch['_reasoning_tokens'] = det.get('reasoning_tokens') or 0
            return ch
    def post_any(mt):
        try:
            return post(mt)
        except urllib.error.HTTPError as e:
            if e.code == 400 and not _NO_THINK_UNSUPPORTED.get(base):
                body = ''
                try:
                    body = e.read().decode('utf-8', 'ignore')[:300]
                except Exception:
                    pass
                if re.search(r'thinking|unknown|unrecognized|extra|not permitted|invalid', body, re.I):
                    _NO_THINK_UNSUPPORTED[base] = True
                    return post(mt, no_think=False)
                raise urllib.error.HTTPError(e.url, e.code, body, e.headers, None)
            raise

    try:
        choice = post_any(max_tokens)
    except urllib.error.HTTPError as e:
        # 有的模型 / 中转站输出上限比 8000 小，直接 400。降到 4096 再试一次
        body = ''
        try:
            body = e.read().decode('utf-8', 'ignore')[:300]
        except Exception:
            pass
        if not body:
            body = str(e.msg or '')[:300]
        if e.code in _FATAL_HTTP:
            raise AiFatal(_FATAL_HTTP[e.code])
        if e.code == 400 and max_tokens > 4096 and re.search(r'max_tokens|max_completion|token', body, re.I):
            choice = post_any(4096)
        else:
            raise RuntimeError(f'HTTP {e.code} {body[:120]}')
    msg = choice.get('message') or {}
    content = msg.get('content') or ''
    thinking = bool(msg.get('reasoning_content') or msg.get('reasoning') or re.search(r'<think>', content)
                    or choice.get('_reasoning_tokens'))
    if thinking:
        # v4.8.10 模型还在思考（关闭参数没生效）：思考的 token 照样收钱，而且量是答案的好几倍。
        # 原来是截断了才发现、再拆小重发——每次重发又思考一遍，钱就是这么烧掉的。现在第一次看到就整个停下
        raise AiFatal('这个模型在「先思考再回答」，关闭思考的参数没生效。思考也按 token 收钱，已经停下。'
                      '在设置里把模型换成 deepseek-chat（不思考），或者换官方接口')
    content = re.sub(r'<think>.*?(</think>|$)', '', content, flags=re.S)      # 有的中转把思考过程塞在正文里
    # v4.8.1：会「先思考再回答」的模型，思考过程也算在 max_tokens 里，正文可能是空的或者半截 JSON。
    # v4.8.7：截断不再整批作废 —— 抛 AiTruncated，由 _tidy_ai 把这一批拆小重发。
    if choice.get('finish_reason') == 'length':
        raise AiTruncated('回复被截断' + ('（模型的思考过程占满了输出额度）' if thinking else ''), thinking)
    if not content.strip():
        raise RuntimeError('回复为空' + ('（只有思考过程，没有答案）' if thinking else ''))
    m = re.search(r'\[.*\]|\{.*\}', content, re.S)
    if not m:
        raise RuntimeError('回复不是 JSON')
    return json.loads(m.group(0))


def _author_candidate_groups(rows, max_groups: int = 1500):
    """本地挑可疑的作者组：同一本书（规范化书名相同）挂在不同作者名下；或一个名字包含另一个。"""
    from dedup_library import _norm_title
    by_title = defaultdict(set)
    titles_of = defaultdict(list)
    for r in rows:
        a = (r['author'] or '').strip()
        if not a or a in ('佚名', '匿名', '未知', '无名', '未知作者'):
            continue
        nt = _norm_title(_TITLE_NOISE.sub('', r['title'] or ''))
        if len(nt) >= 2:
            by_title[nt].add(a)
        if len(titles_of[a]) < 3:
            titles_of[a].append(r['title'] or '')
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for authors in by_title.values():
        if 1 < len(authors) <= 6:
            al = sorted(authors)
            for x in al[1:]:
                union(al[0], x)
    names = sorted(titles_of, key=len)
    for i, a in enumerate(names):
        if len(a) < 2:
            continue
        for b in names[i + 1:i + 400]:
            if b != a and b.startswith(a) and len(b) - len(a) <= 6:
                union(a, b)
    groups = defaultdict(list)
    for a in titles_of:
        if a in parent:
            groups[find(a)].append(a)
    out = [sorted(g) for g in groups.values() if 1 < len(g) <= 8]
    return out[:max_groups], titles_of


def task_ai_clean(task: Task, root: Path, ai_config: dict, apply: bool = False, plan: dict = None):
    """预览：本地挑候选 → AI 判断 → 给出「作者合并」「书名清理」建议。
    执行：只写回预览里给出的建议（plan），不再重新问 AI，保证写回的就是你看过的。"""
    db = root / 'library.db'
    if apply:
        plan = plan or {}
        import shutil
        try:
            shutil.copy(str(db), str(db) + '.bak_' + time.strftime('%Y%m%d_%H%M%S'))
        except Exception:
            pass
        conn = _lib_conn(db)
        n_a = n_t = 0
        for m in plan.get('authors', []):
            to = (m.get('to') or '').strip()
            for src in m.get('from', []):
                if to and src and src != to:
                    n_a += conn.execute('UPDATE books SET author=? WHERE author=?', (to, src)).rowcount
        for t in plan.get('titles', []):
            if t.get('to') and t.get('id'):
                n_t += conn.execute('UPDATE books SET title=? WHERE id=? AND title=?', (t['to'], t['id'], t.get('from'))).rowcount
        conn.commit(); conn.close()
        task.detail = {'authors_changed': n_a, 'titles_changed': n_t}
        task.set_progress(100, f'完成：改了 {n_a} 本的作者、{n_t} 本的书名。数据库已备份。之后可以再跑一次查重。')
        return

    conn = _lib_conn(db, row=True)
    rows = conn.execute('SELECT id, title, author FROM books').fetchall()
    conn.close()
    task.set_progress(5, f'本地筛选候选（{len(rows)} 本）…')
    groups, titles_of = _author_candidate_groups(rows)
    noisy = [r for r in rows if r['title'] and _TITLE_NOISE.search(r['title'])]
    task.detail['candidates'] = {'author_groups': len(groups), 'noisy_titles': len(noisy)}

    author_plan = []
    B = 25
    for i in range(0, len(groups), B):
        if task.is_cancelled():
            return
        batch = groups[i:i + B]
        lines = [f'{k}. ' + ' | '.join(f'{a}（{"；".join(titles_of[a][:3])}）' for a in g) for k, g in enumerate(batch)]
        prompt = ('下面每行是一组中文网络小说作者名，括号里是他名下的几本书。判断每组里哪些名字是同一个作者'
                  '（繁简体、大小写、拼音、多了后缀/网站标记、明显的笔名变体）。书名完全不同、只是名字相似的不要合并。\n'
                  '只输出 JSON 数组，每个元素 {"row":行号,"same":[同一人的名字...],"canonical":"最规范的那个名字"}；'
                  '一组里没有同一人就不输出这一行。\n\n' + '\n'.join(lines))
        try:
            res = _ai_json(ai_config, prompt) or []
        except Exception as e:
            task.log(f'第 {i // B + 1} 批作者请求失败：{e}')
            continue
        for it in res:
            try:
                g = batch[int(it['row'])]
            except Exception:
                continue
            same = [a for a in it.get('same', []) if a in g]        # 只认候选组里真实存在的名字
            can = it.get('canonical') if it.get('canonical') in same else (same[0] if same else '')
            if len(same) >= 2 and can:
                author_plan.append({'to': can, 'from': [a for a in same if a != can]})
        task.set_progress(5 + int(45 * min(1, (i + B) / max(len(groups), 1))), f'作者别名：{min(i + B, len(groups))}/{len(groups)} 组')

    title_plan = []
    B = 80
    for i in range(0, len(noisy), B):
        if task.is_cancelled():
            return
        batch = noisy[i:i + B]
        prompt = ('下面是网络小说的书名，混了网站标签、更新进度、括号备注（如「[更92]」「（总攻）」「完结+番外」「txt」）。'
                  '给出干净的书名：只删杂质，不改写、不翻译、不补字；书名本身就带的副标题、续作序号（第二部、2、下）要保留；'
                  '看不出杂质就原样返回。\n只输出 JSON 数组，每个元素 {"i":序号,"t":"干净书名"}。\n\n'
                  + '\n'.join(f'{k}. {r["title"]}' for k, r in enumerate(batch)))
        try:
            res = _ai_json(ai_config, prompt, 4000) or []
        except Exception as e:
            task.log(f'第 {i // B + 1} 批书名请求失败：{e}')
            continue
        for it in res:
            try:
                r = batch[int(it['i'])]
            except Exception:
                continue
            t = (it.get('t') or '').strip()
            old = r['title']
            # 防 AI 乱改：新书名必须是原书名的子序列、不能短到只剩一两个字
            if t and t != old and len(t) >= 2 and _is_subseq(t, old):
                title_plan.append({'id': r['id'], 'from': old, 'to': t})
        task.set_progress(50 + int(48 * min(1, (i + B) / max(len(noisy), 1))), f'书名：{min(i + B, len(noisy))}/{len(noisy)} 本')

    task.detail['plan'] = {'authors': author_plan, 'titles': title_plan}
    task.detail['examples_authors'] = author_plan[:60]
    task.detail['examples_titles'] = title_plan[:60]
    task.set_progress(100, f'预览：{len(author_plan)} 组作者可合并，{len(title_plan)} 个书名可清理。确认后点「执行」。')


def _is_subseq(short: str, long_: str) -> bool:
    it = iter(long_)
    return all(ch in it for ch in short)


# ============================================================
# 整理（v4.8.0）：作者 + 书名一条龙
# ============================================================
# 原来是五张卡片五个任务，各自预览、各自执行、各自整库备份一次；顺序还要自己记。
# 现在一个任务按依赖顺序跑完：本地能确定的直接写，拿不准的才问 AI（没配 AI 就跳过并计数）。
# 不再「预览 → 勾选 → 执行」：每一处改动都记进 tidy_journal，结果里逐条可撤销，整次也可撤销。
# 规则全在 tools/tidy_pipeline.py；这里只管读库、调 AI、写库、记流水。
_TIDY_SCHEMA = '''
CREATE TABLE IF NOT EXISTS tidy_runs(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS tidy_journal(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, book_id INTEGER,
    field TEXT, old TEXT, new TEXT, rule TEXT, undone INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_tidy_journal_run ON tidy_journal(run_id, field);
CREATE INDEX IF NOT EXISTS idx_tidy_journal_book ON tidy_journal(book_id, field, id);
CREATE INDEX IF NOT EXISTS idx_tidy_journal_rule ON tidy_journal(rule, undone);
CREATE TABLE IF NOT EXISTS tidy_head_cache(book_id INTEGER PRIMARY KEY, size INTEGER, label TEXT, handles TEXT);
CREATE TABLE IF NOT EXISTS tidy_ai_cache(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS tidy_mark(book_id INTEGER, k TEXT, PRIMARY KEY(book_id, k));
'''
# 整理的步骤清单：界面上逐条显示做到哪了（v4.8.2 只有一根进度条和一个词，卡在哪一步、卡了多少都看不出来）
TIDY_STEPS = ['AI 解析', '修正字数', '作者名', '读取正文', '找回作者', '正文找作者', 'AI 正文作者', 'AI 作者名', 'AI 书名里的作者', '笔名', 'AI 别名', '书名', 'AI 书名', '写入']


class _SkipStep(Exception):
    pass


def _db_retry(task, conn, fn, tries=40, wait=6):
    """写库。库被别的连接占着（database is locked）就等一会儿再试，最多等 tries × wait 秒，进度里写明在等。
    v4.8.4 碰到占用直接报错退出，前面做的全丢。"""
    for i in range(tries):
        try:
            r = fn()
            conn.commit()
            return r
        except sqlite3.OperationalError as e:
            if 'locked' not in str(e) and 'busy' not in str(e):
                raise
            try:
                conn.rollback()
            except Exception:
                pass
            task.message = f'数据库被占用，等待中 {(i + 1) * wait} 秒'
            if task.is_cancelled() and i >= 2:
                raise
            time.sleep(wait)
    raise sqlite3.OperationalError('database is locked（等了 %d 秒：有别的 MyLibrary 进程在占用，结束它或重启电脑）' % (tries * wait))


def _tidy_step(task, name, pct=None, n=0, total=0):
    for s in task.detail.get('steps', []):
        if s['state'] == 'run' and s['name'] != name:
            s['state'] = 'done'
    for s in task.detail.get('steps', []):
        if s['name'] == name:
            s.update(state='run', n=n, total=total)
    if pct is not None:
        task.set_progress(pct, name + (f' {n}/{total}' if total else ''))


def _tidy_wait(task, name, n):
    """这一步没跑（AI 没开 / 已熔断）：记下有多少条在等。"""
    for s in task.detail.get('steps', []):
        if s['name'] == name:
            s.update(state='off', n=0, total=n)
TIDY_AI_WORKERS = 4
# 每条回答大概要多少输出 token（JSON 里一条 {"i":3,"t":"书名","a":"作者"} 二三十个，留一倍余量）
PER_ITEM_TOKENS = {'AI 正文作者': 25, 'AI 解析': 60, 'AI 书名': 50, 'AI 别名': 80, 'AI 作者名': 20, 'AI 书名里的作者': 20}
# 一次整理最多问 AI 多少条（所有 AI 步骤加起来）。13 万本的库一口气全问，钱一下就没了、出了问题也来不及停。
# 问过的都存着，再点一次「开始」接着问下一批。可以在 config.json 的 ai.tidy_max_items 里改
TIDY_ROUND_ITEMS = 3000      # AI 整理每轮问多少条：问完一轮写一次库，再自动接下一轮
TIDY_MAX_PER_RUN = 0          # v4.8.12 默认不限：一口气问完（有思考就停、余额不足就停，进度里看用量）。想分批就在 config 里填个数
TIDY_MAX_ALIAS_GROUPS = 3000      # 每次最多问这么多组；问过的记在 tidy_ai_cache，下次不重复问
TIDY_MAX_AI_TITLES = 20000


def _tidy_ai(task, cfg, items, size, prompt_fn, on_result, label, p0, p1):
    """把 items 按 size 一批发给 AI，TIDY_AI_WORKERS 路并发。on_result(batch, 解析后的 JSON)。
    返回 (请求次数, 失败的条目数)。"""
    import concurrent.futures as cf
    budget = getattr(task, '_ai_budget', None)
    if budget is not None:
        left = max(0, budget[0])
        if len(items) > left:
            task._ai_over = getattr(task, '_ai_over', 0) + len(items) - left
            items = items[:left]
        budget[0] = left - len(items)
    batches = [items[i:i + size] for i in range(0, len(items), size)]
    if not batches:
        return 0, 0
    if getattr(task, '_ai_dead', False) or task.is_cancelled():
        _tidy_wait(task, label, len(items))
        return 0, len(items)                       # 前面一步已经熔断 / 已点停止：后面几步不发了
    _tidy_step(task, label, p0, 0, len(items))
    done = failed = 0
    streak = [0, '']       # 连续失败的批数、最后一次的原因

    # v4.8.7 截断：原来一批截断就整批作废、还算进「连续失败 3 批就熔断」，
    # 一个批次偏大或者模型爱思考，几分钟内整个 AI 整理就停了 —— 就是「AI 整理一直截断跑不了」。
    # 现在截断的批次对半拆开重发（拆到 MIN_SPLIT 条为止），并记住能成功的批次大小，后面的批次直接按小的发。
    # 只有拆到最小还截断、或者其它错误，才计入熔断。
    MIN_SPLIT = 4
    cap = [size]
    per_item = [PER_ITEM_TOKENS.get(label, 60)]

    def ask(batch):
        """返回 [(子批次, 结果)]：一批截断就拆两半各自再问"""
        if len(batch) > cap[0]:
            mid = cap[0]
            return ask(batch[:mid]) + ask(batch[mid:])
        # v4.8.10 输出上限按条数给：每条 per_item 个 token。原来固定 8000——出一次意外（思考、复读）就是 8000 个 token 的钱
        try:
            return [(batch, _ai_json(cfg, prompt_fn(batch), min(8000, 300 + per_item[0] * len(batch))) or [])]
        except AiTruncated as e:
            # 不是思考（思考在 _ai_json 里已经直接停了）：就是给的额度不够。加额度重发一次，还不够再拆
            if per_item[0] < 160:
                per_item[0] *= 2
                task.logs.append(f'[{datetime.now():%H:%M:%S}] {label} 回复超出额度，每条额度加到 {per_item[0]} 重发'[:300])
                return ask(batch)
            if len(batch) <= MIN_SPLIT:
                raise RuntimeError(str(e) + '：批次已经拆到最小还是被截断')
            half = max(MIN_SPLIT, len(batch) // 2)
            cap[0] = min(cap[0], half)
            return ask(batch[:half]) + ask(batch[half:])

    def call(batch):
        if task.is_cancelled():
            return batch, None, 'cancelled'
        if streak[0] >= 3:
            return batch, None, 'skipped'          # 熔断：连续 3 批失败就不再发，免得白花钱
        if getattr(task, '_ai_fatal', None):
            return batch, None, 'skipped'
        try:
            parts = ask(batch)
            streak[0] = 0
            return batch, parts, None
        except AiFatal as e:
            task._ai_fatal = str(e)                # 余额不足 / key 无效：后面的批次一个都不再发
            streak[0], streak[1] = 99, str(e)
            return batch, None, str(e)
        except Exception as e:
            streak[0] += 1                         # 在发请求的线程里就记：等主线程按顺序收结果再记，路上的早发出去了
            streak[1] = str(e)
            return batch, None, str(e)

    with cf.ThreadPoolExecutor(max_workers=TIDY_AI_WORKERS) as ex:
        for batch, parts, err in ex.map(call, batches):
            done += 1
            if err:
                failed += len(batch)
                if err not in ('cancelled', 'skipped'):
                    task.logs.append(f'[{datetime.now():%H:%M:%S}] {label} 请求失败：{err}'[:300])
            else:
                for sub, res in parts:
                    try:
                        on_result(sub, res if isinstance(res, list) else [])
                    except Exception as e:
                        failed += len(sub)
                        task.logs.append(f'[{datetime.now():%H:%M:%S}] {label} 结果无法解析：{e}'[:300])
                getattr(task, '_flush', lambda: None)()        # 这一批问到的立刻存下来（花了钱的，不等到最后）
            _tidy_step(task, label, None, min(done * size, len(items)) - failed, len(items))
            task.set_progress(p0 + int((p1 - p0) * done / len(batches)),
                              f'{label} {min(done * size, len(items))}/{len(items)}' + _usage_text() + (f' · 失败：{streak[1]}'[:60] if streak[0] else ''))
    if streak[0] >= 3:
        task._ai_dead = True
        task.detail.setdefault('ai_errors', {})[label] = streak[1][:120]
    task._ai_failed_n = getattr(task, '_ai_failed_n', 0) + failed     # 这一轮有多少条没问成（分轮重试用）
    return len(batches), failed


def task_tidy(task: Task, root: Path, ai_config: dict, mode: str = 'all'):
    """mode：'ai' 只做 AI 判断、只写 AI 给出的改动，不读文件；'local' 只跑本地规则、不调 AI；'all' 两样都做（旧行为）"""
    try:
        if mode != 'ai':
            _task_tidy(task, root, ai_config if mode != 'local' else {}, mode)
            return
        # v4.8.13 AI 整理分轮自动跑：每轮问 TIDY_ROUND_ITEMS 条、写进库，接着自动开下一轮，直到问完。
        # 一轮出问题（思考、余额不足、被停止）就到此为止，前面几轮的已经写进库了，不用一遍遍点开始
        try:
            per_round = int((ai_config or {}).get('tidy_max_items') or TIDY_ROUND_ITEMS)
        except Exception:
            per_round = TIDY_ROUND_ITEMS
        # 一轮里连续失败熔断了（网络断、接口超时、限流、偶尔回的不是 JSON）：歇一会儿重试这一轮，
        # 等待时间逐次加长；连着 RETRY_ROUNDS 轮一条都没问到才放弃。
        # 只有这几种直接停：余额不足 / key 无效（AiFatal）、点了停止、模型在思考（重试也还是思考，只会白花钱）
        RETRY_ROUNDS, waits = 6, [30, 60, 120, 240, 300, 300]
        rounds, fails, last_left = 0, 0, None
        while True:
            rounds += 1
            task._ai_over = 0
            task._ai_dead = False
            task._ai_failed_n = 0
            task._round = rounds
            calls_before = _USAGE['calls']
            cfg = dict(ai_config or {}, tidy_max_items=per_round)
            _task_tidy(task, root, cfg, mode)
            if task.is_cancelled() or getattr(task, '_ai_fatal', None):
                break
            left = getattr(task, '_ai_over', 0)
            if getattr(task, '_ai_dead', False) or getattr(task, '_ai_failed_n', 0):
                progressed = last_left is None or left < last_left
                fails = 0 if progressed and _USAGE['calls'] > calls_before + 3 else fails + 1
                if fails >= RETRY_ROUNDS:
                    task.logs.append(f'[{datetime.now():%H:%M:%S}] 连续 {fails} 轮都失败，先停下（问到的都已写进库）')
                    break
                w = waits[min(fails, len(waits) - 1)]
                task.logs.append(f'[{datetime.now():%H:%M:%S}] 第 {rounds} 轮请求连续失败，{w} 秒后重试')
                task.set_progress(task.progress, f'请求连续失败，{w} 秒后重试（第 {fails + 1} 次）')
                for _ in range(w):
                    if task.is_cancelled():
                        break
                    time.sleep(1 if not getattr(task, '_test_fast', False) else 0)
                last_left = left
                continue
            fails = 0
            last_left = left
            if not left:
                break
            task.logs.append(f'[{datetime.now():%H:%M:%S}] 第 {rounds} 轮写完，还剩 {left} 条，接着下一轮')
    finally:
        getattr(task, '_flush', lambda: None)()      # 不管怎么结束，问到的先存下来


_ALIAS_JUNK = re.compile(
    r'^(?:完结|全本|全文|番外|精校|校对|整理|txt|TXT|著|作品集?|合集|新书|全集|系列|[0-9]+|[（(【\[].*|.*[）)】\]]|[-_·•.|/\\ ]+)+$')


def _name_variant(a: str, b: str, shared_title: bool = False) -> bool:
    """a 和 b 是不是同一个名字的不同写法（v4.8.21）。

    算同一个：
      1. 去掉空格标点、大小写后完全一样
      2. 一个是另一个加了杂质：「完结 / 番外 / txt / 全本 / 括号注释 / 编号」
      3. 一个是另一个加了一段英文 / 拼音：英文至少 4 个字母（淮上Huaishang、浅鱼ShallowFish），
         或者两个名字名下有同一本书（同一部作品，不同人上传时名字写法不同）
    不算：多出来的是别的汉字（水千丞 / 千风、春日负暄 / 春日、林啸也 / 林啸），哪怕有共同的字；
          多出来的英文很短又没有同一本书作证（雪碧oo / 雪碧）"""
    na = re.sub(r'[\s\-_·•.,，、|/\\]+', '', str(a or '')).lower()
    nb = re.sub(r'[\s\-_·•.,，、|/\\]+', '', str(b or '')).lower()
    if not na or not nb:
        return False
    if na == nb:
        return True
    long_, short = (str(a), str(b)) if len(na) > len(nb) else (str(b), str(a))
    ls, ss = long_.strip(), short.strip()
    if len(re.sub(r'[\s\W_]+', '', ss)) < 2:
        return False
    for rest in ((ls[len(ss):] if ls.startswith(ss) else None), (ls[:-len(ss)] if ls.endswith(ss) else None)):
        if rest is None:
            continue
        rest = rest.strip()
        if not rest or _ALIAS_JUNK.match(rest):
            return True
        latin = re.sub(r'[\s\-_·•.]+', '', rest)
        if re.fullmatch(r'[A-Za-z][A-Za-z0-9]*', latin or '-') and re.search(r'[\u4e00-\u9fff]', ss):
            if len(re.sub(r'[0-9]', '', latin)) >= 4 or shared_title:
                return True
    return False


def _variant_merges(W: dict) -> dict:
    """不靠 AI：库里每个作者名，看去掉尾巴 / 开头一段之后是不是库里另一个作者，是同一个名字的写法就并过去。
    返回 {原名: (并到的名字, '名字写法')}"""
    from collections import defaultdict as _dd
    books = _dd(int)
    titles = _dd(set)
    for w in W.values():
        a = w['author']
        books[a] += 1
        t = re.sub(r'[\s\W_]+', '', str(w['title'] or '')).lower()
        if t:
            titles[a].add(t)
    import tidy_pipeline as tp
    names = [a for a in books if a and not tp.is_anon(a)]
    out = {}
    for a in names:
        best = None
        for k in range(2, len(a)):
            for x in (a[:k], a[-k:]):
                if x == a or x not in books or tp.is_anon(x):
                    continue
                if _name_variant(a, x, bool(titles[a] & titles[x])):
                    if best is None or books[x] > books[best]:
                        best = x
        if best:
            out[a] = (best, '名字写法')
    # 也可能是 x 带了尾巴、a 才是干净的：上面只从长的往短的并，不会反过来
    return out


_AUTH_MARK = re.compile(r'作者|著|文\s*[/／]|作品|笔名|written|by\s', re.I)


def _head_lines(path, nchars=3000):
    """正文开头（和阅读器一样的解码），按行切，去掉空行"""
    try:
        with open(path, 'rb') as f:
            raw = f.read(nchars * 3)
    except Exception:
        return []
    text = ''
    for enc in ('utf-8', 'gb18030', 'big5', 'utf-16'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            try:
                text = raw[:-3].decode(enc)
                break
            except Exception:
                continue
    return [l.strip() for l in text[:nchars].splitlines() if l.strip()]


def _anon_snippet(lines):
    """给 AI 看的那一小段：前 4 行 + 带「作者 / 著 / 文/」的行，最多 200 字"""
    pick = lines[:4] + [l for l in lines[4:60] if _AUTH_MARK.search(l)][:4]
    out, seen = [], set()
    for l in pick:
        l = l[:80]
        if l not in seen:
            seen.add(l)
            out.append(l)
    return '｜'.join(out)[:200]


def _anon_from_text(task, root, W, rows, counts, set_author, cache, remember, use_ai, ai_config, ai_only):
    """佚名的书，从正文开头找作者。

    1. 本地（不花钱）：库里已经有的作者（至少 3 本书）里，哪个名字出现在开头带「作者 / 著 / 文/」的行里，
       而且只出现一个，就是它。名字至少 2 个字；只有 2 个字的要紧挨着「作者：」「著」这类标记才算（防「春日」这种普通词）
    2. AI（只在 AI 整理里跑）：本地找不到的，把开头一小段（前几行 + 作者行，最多 200 字）发给 AI 问作者。
       AI 给的名字**必须原样出现在这段文字里**，否则不认——编不出来
    """
    import tidy_pipeline as tp
    anon = [r for r in rows if r['id'] in W and tp.is_anon(W[r['id']]['author'])]
    if not anon:
        return
    known = {a for a, n in counts.items() if n >= 3 and not tp.is_anon(a) and not tp.bad_author(a) and 2 <= len(a) <= 16}
    maxlen = max((len(a) for a in known), default=0)
    _tidy_step(task, '正文找作者', 41, 0, len(anon))
    ask = []
    found = 0
    for i, r in enumerate(anon):
        if task.is_cancelled():
            break
        if i % 500 == 0:
            _tidy_step(task, '正文找作者', None, i, len(anon))
        bid = r['id']
        key = 'headauth:%d:%s' % (bid, r.get('file_size') or 0)
        v = cache.get(key)
        if v:
            set_author(bid, v, 'AI 正文作者' if cache.get(key + ':ai') else '正文作者')
            found += 1
            continue
        if (r.get('file_ext') or '').lower().lstrip('.') != 'txt':
            continue
        if ai_only and v is not None:
            continue
        lines = _head_lines(root / r['file_path'])
        if not lines:
            continue
        hits = set()
        title = W[bid]['title'] or ''
        for l in lines[:60]:
            if not _AUTH_MARK.search(l) and l not in lines[:3]:
                continue
            for st in range(len(l)):
                for ln in range(min(maxlen, len(l) - st), 1, -1):
                    nm = l[st:st + ln]
                    if nm in known and nm not in title:
                        if ln == 2 and not re.search(r'(作者|著|文\s*[/／])[:：\s]*' + re.escape(nm) + r'|' + re.escape(nm) + r'\s*著', l):
                            continue
                        hits.add(nm)
                        break
        if len(hits) == 1:
            nm = hits.pop()
            set_author(bid, nm, '正文作者')
            remember(key, nm)
            found += 1
        elif v is None:
            snip = _anon_snippet(lines)
            if snip:
                ask.append((bid, key, snip, title))
    task.logs.append(f'[{datetime.now():%H:%M:%S}] 正文找作者（本地）：{found} 本佚名找到了作者')
    if not (use_ai and ask):
        return

    def on_res(batch, res):
        got = {}
        for it in res:
            try:
                got[int(it['i'])] = str(it.get('a') or '').strip()
            except Exception:
                continue
        for k, (bid, key, snip, title) in enumerate(batch):
            a = got.get(k, '')
            ok = (a and 2 <= len(a) <= 16 and a in snip and a not in title and not tp.bad_author(a) and not tp.is_anon(a))
            remember(key, a if ok else '')
            if ok:
                remember(key + ':ai', '1')
                set_author(bid, a, 'AI 正文作者')

    def prompt(batch):
        lines = ['%d. 《%s》 %s' % (k, t, sn) for k, (_b, _k, sn, t) in enumerate(batch)]
        return ('下面每行是一本中文网络小说的书名和正文开头的几行（用｜隔开）。找出作者的笔名：通常写在「作者：」「著」「文/」后面。'
                '必须是原文里出现的字，原样抄下来；网站名、整理者、上传者、出版社、主角名都不是作者；看不出就给空字符串。\n'
                '只输出 JSON 数组，元素 {"i":序号,"a":"作者"}。\n\n' + '\n'.join(lines))
    _tidy_ai(task, ai_config, ask, 40, prompt, on_res, 'AI 正文作者', 41, 43)


def _guard_alias(ai_merge: dict, W: dict, heads: dict) -> list:
    """AI 判的「同一作者」再过一道关，不像的拿掉。返回被拿掉的 [(原名, 新名)]。

    v4.8.16：截图里「三团 → 两条腿的猪猪」781 本、「东边月亮圆 / 4円 / 冷山就木 → 5t5mine」——
    这些「新名字」多半是整理、上传 txt 的人（正文开头写着「作者：xxx」的其实是搬运者），
    候选组带的理由是「正文开头写的作者是另一个名字」，AI 顺着就合了。三条规则：
      1. 好几个名字都被并进同一个名字（≥3 个）：这是搬运者 / 合集，不是笔名，全部不合
      2. 两个名字一个字都不沾（不是繁简、大小写、加减后缀那种变体），
         又有不止一个名字并进它：不合
      3. 两个名字一个字都不沾时，要有正文证据：原名下至少六成的书，开头写的作者就是新名字；不够就不合
    """
    from collections import Counter, defaultdict as _dd
    norm = lambda x: re.sub(r'[\s\W_]+', '', str(x or '')).lower()
    def share(a, b):
        na, nb = norm(a), norm(b)
        return bool(na and nb and (set(na) & set(nb)))
    fan = _dd(set)
    for a, (t, _r) in ai_merge.items():
        fan[t].add(a)
    books_of = _dd(list)
    for bid, w in W.items():
        books_of[w['author']].append(bid)
    rejected = []
    for a in list(ai_merge):
        t = ai_merge[a][0]
        if _name_variant(a, t, True):
            continue                      # 同一个名字的写法（淮上完结 / 淮上Huaishang / 淮上（番外）→ 淮上）：几个都并进来也正常
        bad = False
        if len(fan[t]) >= 3:
            bad = True
        elif not share(a, t):
            if len(fan[t]) >= 2:
                bad = True
            else:
                ids = books_of.get(a) or []
                hit = sum(1 for bid in ids if (heads.get(bid) or ('',))[0] == t)
                if not ids or hit / len(ids) < 0.6:
                    bad = True
        if bad:
            rejected.append((a, t))
            ai_merge.pop(a, None)
    return rejected


def _task_tidy(task: Task, root: Path, ai_config: dict, mode: str = 'all'):
    import tidy_pipeline as tp
    db = root / 'library.db'
    conn = _lib_conn(db, row=True)
    task.detail = {'steps': []}
    _db_retry(task, conn, lambda: conn.executescript(_TIDY_SCHEMA))
    rows = [dict(r) for r in conn.execute(
        'SELECT id, title, author, raw_title, file_path, file_size, file_ext, word_count FROM books')]
    use_ai = bool((ai_config or {}).get('api_key'))
    ai_only = mode == 'ai'
    if getattr(task, '_round', 1) <= 1:          # 分轮跑时用量跨轮累计
        with _USAGE_LOCK:
            _USAGE.update({'in': 0, 'out': 0, 'think': 0, 'calls': 0})
    try:
        lim = int((ai_config or {}).get('tidy_max_items') or TIDY_MAX_PER_RUN)
    except Exception:
        lim = TIDY_MAX_PER_RUN
    task._ai_budget = [lim] if lim > 0 else None
    if ai_only and not use_ai:
        raise RuntimeError('没配 AI 的 API key，到设置里填上')
    W = {r['id']: {'author': (r['author'] or '').strip(), 'title': r['title'] or ''} for r in rows}
    class _Rules(dict):
        """(id, field) -> 规则。顺便记下哪些字段被 AI 动过：AI 整理时只写这些（AI 给的结果之后又被本地规范洗了一下的也算）"""
        def __setitem__(self, k, v):
            if str(v).startswith('AI'):
                ai_touched.add(k)
            super().__setitem__(k, v)
    ai_touched = set()
    rule_of = _Rules()                             # (id, field) -> 规则
    pending = Counter()
    task.detail = {'steps': [{'name': n, 'state': 'off' if (n.startswith('AI') and not use_ai) else 'wait', 'n': 0, 'total': 0}
                             for n in TIDY_STEPS]}
    ai_calls = 0

    def set_author(bid, new, rule):
        if new and W[bid]['author'] != new:
            W[bid]['author'] = new
            rule_of[(bid, 'author')] = rule

    def apply_author_map(mp):                      # {旧名: (新名, 规则)}
        if not mp:
            return
        for bid, w in W.items():
            hit = mp.get(w['author'])
            seen = 0
            while hit and hit[0] != w['author'] and seen < 6:
                set_author(bid, hit[0], hit[1])
                hit = mp.get(w['author'])
                seen += 1

    def author_counts():
        return Counter(w['author'] for w in W.values())

    cache = {r['k']: r['v'] for r in conn.execute('SELECT k, v FROM tidy_ai_cache')}
    new_cache = {}
    # AI 的每一条回答存两份：数据库 tidy_ai_cache + 书库目录 _logs/tidy_ai.jsonl（纯文本，一行一条）。
    # 数据库写不进去（被占用、出错）时文件里还有，下次启动先从文件补回来——问过的不会再花一遍钱。
    ai_log = root / '_logs' / 'tidy_ai.jsonl'
    try:
        ai_log.parent.mkdir(parents=True, exist_ok=True)
        if ai_log.exists():
            with open(ai_log, encoding='utf-8') as f:
                for line in f:
                    try:
                        it = json.loads(line)
                        if it['k'] not in cache:
                            cache[it['k']] = it['v']
                            new_cache[it['k']] = it['v']
                    except Exception:
                        continue
    except Exception:
        pass
    log_buf = []

    def remember(k, v):
        cache[k] = v
        new_cache[k] = v
        log_buf.append(json.dumps({'k': k, 'v': v}, ensure_ascii=False))

    def flush_cache():
        if log_buf:
            try:
                with open(ai_log, 'a', encoding='utf-8') as f:
                    f.write('\n'.join(log_buf) + '\n')
                log_buf.clear()
            except Exception:
                pass
        if new_cache:
            items = list(new_cache.items())
            try:
                conn.executemany('INSERT OR REPLACE INTO tidy_ai_cache(k,v) VALUES(?,?)', items)
                conn.commit()
                for k, _v in items:
                    new_cache.pop(k, None)
            except sqlite3.OperationalError:
                try:
                    conn.rollback()                 # 库被占着：文件里已经有了，稍后再写库
                except Exception:
                    pass
    task._flush = flush_cache

    # ── 旧版（v4.7.6）「AI 整理」预览出来但没写进库的结果：任务状态文件里还留着，捞回来用，不用再花一遍钱 ──
    old_n = 0
    try:
        st = json.loads((root / '_task_state.json').read_text(encoding='utf-8'))
        for td in st.values():
            plan = ((td or {}).get('detail') or {}).get('plan') if (td or {}).get('kind') == 'ai_clean' else None
            if not plan:
                continue
            for t in plan.get('titles') or []:
                w = W.get(t.get('id'))
                if w and w['title'] == t.get('from') and t.get('to') and tp.is_subseq(t['to'], t['from']):
                    w['title'] = t['to']; rule_of[(t['id'], 'title')] = '旧版 AI'; old_n += 1
            mp = {}
            for m in plan.get('authors') or []:
                for src in m.get('from') or []:
                    if m.get('to') and src != m['to']:
                        mp[src] = (m['to'], '旧版 AI')
            apply_author_map(mp)
    except Exception:
        pass
    # ── 乱码：编码错了的书名 / 作者名试着还原 ──
    garbled = 0
    for bid, w in W.items():
        for f in ('title', 'author'):
            fixed = tp.fix_mojibake(w[f])
            if fixed != w[f]:
                w[f] = fixed; rule_of[(bid, f)] = '乱码'
            elif tp.looks_garbled(w[f]):
                garbled += 1
    if garbled:
        pending['乱码'] += garbled

    # ── ① AI 解析（v4.8.7 挪到最前面）──
    # 原来是：修正字数 → 作者名规范 → 读取全部正文开头 → 才轮到 AI 解析。
    # 前面几步都是本地的、要读文件，书多的时候要跑很久，看起来就是「AI 整理没跑、直接跑了本地整理」；
    # 而且作者名规范是拿还没洗过的作者名算的，脏名字先被当成「已知作者」归了类。
    # 现在先让 AI 把乱七八糟的文件名拆成干净的书名和作者，后面的规范、找回、笔名、别名、去重都用洗过的结果。
    _tidy_step(task, 'AI 解析' if use_ai else '找回作者', 2)
    counts = author_counts()
    raw_of = {r['id']: r['raw_title'] or '' for r in rows}
    sure = {}                                      # 作者名规范还没跑：AI 给的名字原样用，下一步统一规范
    # ── AI 解析：本地规则洗过还不放心的（书名里还有符号 / 状态词 / 佚名但文件名分好几段），
    #    把原始文件名整个给 AI，让它挑出书名和作者。杂质的写法猜不完，这一步不靠规则。──
    parsed = set()
    ask = []
    for bid, w in W.items():
        t, rule = tp.clean_title(w['title'], w['author'])
        if rule and t != w['title']:
            w['title'] = t; rule_of[(bid, 'title')] = rule
        if not tp.needs_parse(w['title'], w['author'], raw_of[bid]):
            continue
        # v4.8.10 缓存按原始文件名记：原来的键里带着当前书名和作者，上一次整理把书名改了，键就变了，
        # 同一本书下次又问一遍、又花一遍钱。旧键的回答照样认
        v = cache.get('parse2:' + raw_of[bid]) if raw_of[bid] else None
        if v is None:
            v = cache.get('parse:' + raw_of[bid] + '\n' + w['title'] + '\n' + w['author'])
        if v is None:
            ask.append((bid, raw_of[bid], w['title'], w['author']))
            continue
        parsed.add(bid)
        try:
            t2, a2 = json.loads(v)
        except Exception:
            continue
        if t2:
            w['title'] = t2; rule_of[(bid, 'title')] = 'AI 解析'
        if a2 and tp.is_anon(w['author']):
            set_author(bid, sure.get(a2, (a2,))[0], 'AI 解析')
    if use_ai and ask:
        def on_parse(batch, res):
            got = {}
            for it in res:
                try:
                    got[int(it['i'])] = it
                except Exception:
                    continue
            for k, (bid, raw, title, author) in enumerate(batch):
                it = got.get(k) or {}
                t2, a2 = tp.accept_parse(raw, title, author, it.get('t'), it.get('a'), counts)
                remember(('parse2:' + raw) if raw else ('parse:\n' + title + '\n' + author), json.dumps([t2, a2], ensure_ascii=False))
                parsed.add(bid)
                if t2:
                    W[bid]['title'] = t2; rule_of[(bid, 'title')] = 'AI 解析'
                if a2:
                    set_author(bid, sure.get(a2, (a2,))[0], 'AI 解析')
        n, f = _tidy_ai(task, ai_config, ask, 50, tp.prompt_parse, on_parse, 'AI 解析', 2, 12)
        ai_calls += n
        pending['解析'] += f
    else:
        pending['解析'] += len(ask)
        _tidy_wait(task, 'AI 解析', len(ask))
        parsed.update(a[0] for a in ask)          # 没问成的也算在「解析」里，后面括号那一步不重复计数
    # ── 0 修正字数：拖拽导入 / 副本找回的书，字数是按「万字」存的（别处都是字数），查重时对不上 ──
    _tidy_step(task, '修正字数', 13)
    repaired = 0
    try:
        if ai_only:
            raise _SkipStep()                      # AI 整理不读文件：修正字数归本地整理
        from mylib_core import content_fingerprint
        import concurrent.futures as cf
        marked = {r[0] for r in conn.execute("SELECT book_id FROM tidy_mark WHERE k='wc'")}
        todo = [r for r in rows if r['id'] not in marked and (r['file_ext'] or '').lower().lstrip('.') == 'txt'
                and (r['file_size'] or 0) >= 20 * 1024 and (r['word_count'] or 0) < (r['file_size'] or 0) / 100]

        def fp_one(r):
            fp = root / r['file_path']
            try:
                return r, (content_fingerprint(fp, '.txt') if fp.exists() else None)
            except Exception:
                return r, None
        # v4.8.2 这里是一本一本顺序读整个文件、没有进度、每次都重来：字数为 0 的书多的话就一直停在 1%
        buf = []

        def write_buf():
            conn.executemany('UPDATE books SET word_count=?, content_hash=? WHERE id=?', [x for x in buf if x[0]])
            conn.executemany("INSERT OR IGNORE INTO tidy_mark(book_id,k) VALUES(?,'wc')", [(x[2],) for x in buf])   # 读过了：不管修没修成，下次不再读
        with cf.ThreadPoolExecutor(max_workers=8) as ex:
            for i, (r, res) in enumerate(ex.map(fp_one, todo), 1):
                ok = bool(res and res[3])
                buf.append((res[3] if ok else 0, res[1] if ok else '', r['id']))
                repaired += ok
                if i % 200 == 0 or i == len(todo):
                    _db_retry(task, conn, write_buf)
                    buf.clear()
                    _tidy_step(task, '修正字数', 13 + int(3 * i / len(todo)), i, len(todo))
                if task.is_cancelled():
                    break
        if buf:
            _db_retry(task, conn, write_buf)
    except _SkipStep:
        pass
    except Exception as e:
        task.logs.append(f'修正字数出错：{e}')

    # ── ① 作者名规范 ──
    _tidy_step(task, '作者名', 16)
    sure, unsure_norm = tp.normalize_authors(author_counts())
    apply_author_map(sure)

    # 作者名洗过了，再算一遍「已知作者」（后面找回作者、笔名、别名都靠它）
    counts = author_counts()
    known = {a for a in counts if not tp.is_anon(a) and not tp.bad_author(a)}
    # ── 读正文开头（有缓存：文件大小没变就不重读）──
    _tidy_step(task, '读取正文', 18)
    head_cache = {r['book_id']: (r['size'], r['label'], r['handles'])
                  for r in conn.execute('SELECT book_id, size, label, handles FROM tidy_head_cache')}
    heads, fresh = tp.scan_heads(
        rows if not ai_only else [r for r in rows if r['id'] in head_cache], root, head_cache,
        on_progress=lambda i, n: _tidy_step(task, '读取正文', 18 + int(20 * i / max(n, 1)), i, n),
        cancelled=task.is_cancelled)
    if fresh:
        _db_retry(task, conn, lambda: conn.executemany(
            'INSERT OR REPLACE INTO tidy_head_cache(book_id,size,label,handles) VALUES(?,?,?,?)', fresh))
    # 点了停止也不在这里退出：AI 解析已经排到最前面，问到的结果要走到最后的「写入」才进库。
    # 后面的 AI 步骤看到已停止会自己跳过，本地步骤很快。

    # 正文开头明写着「作者：X」的佚名书先填上（这个最可靠）
    for bid, w in W.items():
        if tp.is_anon(w['author']):
            label = heads.get(bid, ('', []))[0]
            if label:
                set_author(bid, sure.get(label, (label,))[0], '正文作者')
    # ── 本地找回作者：放在 AI 解析后面——AI 已经把乱的文件名理干净了，剩下的再用规则补 ──
    _tidy_step(task, '找回作者', 40)
    glued, anon_titles = [], []
    known_long = {a for a in known if len(a) >= 3 and counts[a] >= 3}
    for bid, w in W.items():
        if not tp.is_anon(w['author']):
            continue
        label = heads.get(bid, ('', []))[0]
        if label:
            set_author(bid, sure.get(label, (label,))[0], '正文作者')
            continue
        a, rule = tp.author_from_title(w['title'], known, counts)
        if not a:
            a, rule = tp.author_from_title(raw_of[bid], known, counts)
        if a:
            set_author(bid, sure.get(a, (a,))[0], rule)
            continue
        anon_titles.append((bid, w['title']))
        g = tp.glued_known_author(w['title'], known_long)
        if g:
            glued.append((bid, w['title'], g))
    # 库里还没有的作者：同一个词在多本佚名书的书名首尾反复出现
    cands = tp.infer_new_authors([t for _b, t in anon_titles], known)
    accepted = set()
    ai_accepted = set()                            # AI 认定的笔名（写库时记成「AI 作者名」）
    if cands:
        ask = []
        for c, info in cands.items():
            v = cache.get('newauth:' + c)
            if v == '1':
                accepted.add(c)
                ai_accepted.add(c)
            elif v is None:
                ask.append((c, info))
        if use_ai and ask:
            def on_new(batch, res):
                yes = {int(it['i']) for it in res if isinstance(it, dict) and it.get('author') is True and str(it.get('i', '')).isdigit()}
                for k, (c, _info) in enumerate(batch):
                    remember('newauth:' + c, '1' if k in yes else '0')
                    if k in yes:
                        accepted.add(c)
                        ai_accepted.add(c)
            n, f = _tidy_ai(task, ai_config, ask, 60, tp.prompt_new_authors, on_new, 'AI 作者名', 40, 42)
            ai_calls += n
            pending['作者名'] += f
        elif ask:
            # 没有 AI：只收最稳的——出现在结尾、≥6 本不同的书
            for c, info in ask:
                if info['pos'] == 'tail' and info['n'] >= 6:
                    accepted.add(c)
                else:
                    pending['作者名'] += 1
    if accepted:
        for bid, t in anon_titles:
            a, rule = tp.author_from_title(t, accepted, counts)
            if a:
                set_author(bid, a, 'AI 作者名' if a in ai_accepted else '书名分段')
    glued = [g for g in glued if tp.is_anon(W[g[0]]['author'])]
    if glued:
        ask = []
        for g in glued:
            v = cache.get('glued:' + g[1] + '\n' + g[2])
            if v == '1':
                set_author(g[0], g[2], 'AI 书名里的作者')
            elif v is None:
                ask.append(g)
        if use_ai and ask:
            def on_glued(batch, res):
                yes = {int(it['i']) for it in res if isinstance(it, dict) and it.get('yes') is True and str(it.get('i', '')).isdigit()}
                for k, (bid, t, a) in enumerate(batch):
                    remember('glued:' + t + '\n' + a, '1' if k in yes else '0')
                    if k in yes:
                        set_author(bid, a, 'AI 书名里的作者')
            n, f = _tidy_ai(task, ai_config, ask, 60, tp.prompt_glued, on_glued, 'AI 书名里的作者', 42, 43)
            ai_calls += n
            pending['书名里的作者'] += f
        else:
            pending['书名里的作者'] += len(ask)

    # ── ③ 笔名归一 ──
    _tidy_step(task, '笔名', 41)
    fills, merges, handle_groups, _sk = tp.handle_clusters(W, heads)
    for bid, (a, rule) in fills.items():
        if tp.is_anon(W[bid]['author']):
            set_author(bid, a, rule)
    apply_author_map(merges)
    # 新填进来的作者再过一遍规范
    sure2, unsure2 = tp.normalize_authors(author_counts())
    apply_author_map(sure2)
    # 正文写的作者和库里的不一样：可能是别名
    label_pairs = []
    for bid, (label, _h) in heads.items():
        a = W.get(bid, {}).get('author')
        if label and a and not tp.is_anon(a) and tp.name_key(label) != tp.name_key(a):
            label_pairs.append((a, label, '正文开头写的作者是另一个名字'))

    # ── 佚名：正文开头里找作者（v4.8.20）──
    _anon_from_text(task, root, W, rows, counts, set_author, cache, remember, use_ai, ai_config, ai_only)
    if task.is_cancelled():
        pass

    # ── ④ AI：作者别名 ──
    _tidy_step(task, '笔名', 44)
    extra_pairs = [(a, c, r) for a, c, r in (unsure_norm + unsure2)] + label_pairs
    groups, titles_of = tp.alias_candidates(W, extra_pairs=extra_pairs, extra_groups=handle_groups)
    # 候选核心名可能库里还没有（梦回古代 → 梦回）：也要能出现在组里
    grouped_with = defaultdict(set)
    for g in groups:
        for x in g['names']:
            grouped_with[x].update(g['names'])
    for a, c, r in unsure_norm + unsure2:
        if c not in grouped_with[a]:
            groups.insert(0, {'names': sorted((a, c)), 'hint': r})
            grouped_with[a].add(c)
    ai_merge = {}

    _tit = defaultdict(set)
    for _w in W.values():
        _t = re.sub(r'[\s\W_]+', '', str(_w['title'] or '')).lower()
        if _t:
            _tit[_w['author']].add(_t)
    shared_titles = lambda x, y: _tit[x] & _tit[y]

    def take_alias(names, verdict):
        same = [a for a in (verdict.get('same') or []) if a in names]
        can = verdict.get('canonical') if verdict.get('canonical') in same else ''
        if len(same) >= 2 and can and not tp.is_anon(can):
            for a in same:
                # v4.8.20 只认「同一个名字加了杂质」：水千丞→千风、春日负暄→春日、林啸也→林啸 这种，
                # 两个都是真实存在的作者，有共同的字也不能并。AI 说是同一人也不算数
                if a != can and _name_variant(a, can, bool(shared_titles(a, can))):
                    ai_merge[a] = (can, 'AI 别名')

    ask = []
    for g in groups:
        v = cache.get('alias:' + '\n'.join(g['names']))
        if v is None:
            ask.append(g)
        elif v:
            try:
                take_alias(g['names'], json.loads(v))
            except Exception:
                pass
    # v4.8.20 不再问 AI 别名：名字是不是同一个人，AI 只看名字和几个书名判断不了，错一个就是几百本书改错作者。
    # 只保留上面这种「同一个名字加了杂质」的规则合并（以前问过的回答也按这条规则重新过滤）
    ask = []
    if use_ai and ask:
        def on_alias(batch, res):
            got = {}
            for it in res:
                try:
                    got[int(it['row'])] = it
                except Exception:
                    continue
            for k, g in enumerate(batch):
                verdict = got.get(k) or {}
                remember('alias:' + '\n'.join(g['names']), json.dumps(
                    {'same': verdict.get('same'), 'canonical': verdict.get('canonical')}, ensure_ascii=False) if verdict else '')
                if verdict:
                    take_alias(g['names'], verdict)
        n, f = _tidy_ai(task, ai_config, ask, 25, lambda b: tp.prompt_alias(b, titles_of), on_alias, 'AI 别名', 45, 72)
        ai_calls += n
        pending['别名'] += f
    else:
        pending['别名'] += len(ask)
        _tidy_wait(task, 'AI 别名', len(ask))
    # 先逐条把关（每一条都是 AI 在同一组里直接判的），再压平：原来先压平，A→B、B→C 串成 A→C，
    # 把关看到的是压平后的结果，两个一步都没被 AI 直接判过的名字也会被并到一起
    # v4.8.21 不靠 AI 的「同一个名字的写法」合并：淮上Huaishang → 淮上、淮上（完结）→ 淮上
    for a, v in _variant_merges(W).items():
        ai_merge.setdefault(a, v)
    rejected0 = _guard_alias(ai_merge, W, heads)
    # A→B、B→C 压平；A→B 且 B→A 的互指丢掉
    for a in list(ai_merge):
        t, seen = ai_merge[a][0], {a}
        while t in ai_merge and t not in seen:
            seen.add(t)
            t = ai_merge[t][0]
        if t in seen:
            ai_merge.pop(a, None)
        else:
            ai_merge[a] = (t, ai_merge[a][1])
    rejected = rejected0 + _guard_alias(ai_merge, W, heads)
    if rejected:
        task.logs.append(f'[{datetime.now():%H:%M:%S}] AI 别名：{len(rejected)} 条看着不像同一个人，没合并'
                         f'（例：{"、".join(f"{x}→{y}" for x, y in rejected[:5])}）'[:300])
    apply_author_map(ai_merge)
    # 点了「停止」不直接退出：已经算出来、问出来的照样往下走到写库，下次从没做的地方接着来

    # ── ⑤ 书名清理 ──
    _tidy_step(task, '书名', 73)
    ask = []
    for bid, w in W.items():
        t, rule = tp.clean_title(w['title'], w['author'])
        if rule and t != w['title']:
            w['title'] = t
            rule_of[(bid, 'title')] = rule
        if bid not in parsed and tp.title_needs_ai(w['title']):
            v = cache.get('title:' + w['title'])
            if v is None:
                ask.append((bid, w['title']))
            elif v and v != w['title'] and tp.is_subseq(v, w['title']):
                w['title'] = v
                rule_of[(bid, 'title')] = 'AI 书名'
    if len(ask) > TIDY_MAX_AI_TITLES:
        pending['书名'] += len(ask) - TIDY_MAX_AI_TITLES
        ask = ask[:TIDY_MAX_AI_TITLES]
    if use_ai and ask:
        def on_titles(batch, res):
            got = {}
            for it in res:
                try:
                    got[int(it['i'])] = (it.get('t') or '').strip()
                except Exception:
                    continue
            for k, (bid, old) in enumerate(batch):
                t = got.get(k, old)
                # 防 AI 乱改：新书名必须是原书名删掉若干字得到的，而且至少剩两个字
                ok = bool(t) and t != old and len(t) >= 2 and tp.is_subseq(t, old)
                remember('title:' + old, t if ok else old)
                if ok:
                    W[bid]['title'] = t
                    rule_of[(bid, 'title')] = 'AI 书名'
        n, f = _tidy_ai(task, ai_config, ask, 80, tp.prompt_titles, on_titles, 'AI 书名', 74, 94)
        ai_calls += n
        pending['书名'] += f
    else:
        pending['书名'] += len(ask)
        _tidy_wait(task, 'AI 书名', len(ask))

    # ── 写库 + 流水 ──
    _tidy_step(task, '写入', 95)
    flush_cache()
    changes = []
    for r in rows:
        w = W[r['id']]
        if w['author'] != (r['author'] or '').strip() and w['author']:
            changes.append((r['id'], 'author', r['author'] or '', w['author'], rule_of.get((r['id'], 'author'), '')))
        if w['title'] != (r['title'] or '') and w['title']:
            changes.append((r['id'], 'title', r['title'] or '', w['title'], rule_of.get((r['id'], 'title'), '')))
    if ai_only:
        # AI 整理只写 AI 给出的改动；本地规则的改动留给「整理 · 本地」去写
        changes = [c for c in changes if (c[0], c[1]) in ai_touched]
    elif mode == 'local':
        changes = [c for c in changes if (c[0], c[1]) not in ai_touched]
    by_rule = Counter(c[4] for c in changes)
    n_auth = sum(1 for c in changes if c[1] == 'author')
    n_title = len(changes) - n_auth
    summary = {'authors': n_auth, 'titles': n_title, 'by_rule': dict(by_rule), 'ai_calls': ai_calls,
               'pending': {k: v for k, v in pending.items() if v}, 'ai': use_ai, 'repaired': repaired, 'old_plan': old_n,
               'books': len(rows)}
    nonlocal_run = [None]

    def write_all():
        nonlocal_run[0] = None
        conn.execute("INSERT OR REPLACE INTO tidy_ai_cache(k,v) VALUES('__last__',?)",
                     (json.dumps({'at': datetime.now().isoformat(timespec='seconds'), 'ai': use_ai,
                                  'pending': {k: v for k, v in pending.items() if v}}, ensure_ascii=False),))
        if changes:
            # 不再整库拷贝备份（原来五个任务各拷一次，13 万本的库每次几百 MB）：流水里有每一处的旧值，可以逐条撤销
            cur = conn.execute('INSERT INTO tidy_runs(at, summary) VALUES(?,?)',
                               (datetime.now().isoformat(timespec='seconds'), json.dumps(summary, ensure_ascii=False)))
            nonlocal_run[0] = cur.lastrowid
            conn.executemany('INSERT INTO tidy_journal(run_id,book_id,field,old,new,rule) VALUES(?,?,?,?,?,?)',
                             [(nonlocal_run[0],) + c for c in changes])
            conn.executemany('UPDATE books SET author=? WHERE id=?', [(c[3], c[0]) for c in changes if c[1] == 'author'])
            conn.executemany('UPDATE books SET title=? WHERE id=?', [(c[3], c[0]) for c in changes if c[1] == 'title'])
        try:
            conn.execute("UPDATE books SET proc_meta_at=?", (datetime.now().isoformat(timespec='seconds'),))
        except Exception:
            pass
    _db_retry(task, conn, write_all)
    run_id = nonlocal_run[0]
    flush_cache()
    conn.close()
    for st in task.detail.get('steps', []):
        if st['state'] in ('run', 'wait'):
            st['state'] = 'done'
    summary['steps'] = task.detail.get('steps', [])
    summary['run_id'] = run_id
    summary['ai_errors'] = (task.detail or {}).get('ai_errors') or {}
    task.detail = summary
    over = getattr(task, '_ai_over', 0)
    summary['usage'] = dict(_USAGE)
    summary['ai_left'] = over
    rnd = getattr(task, '_round', 0)
    task.set_progress(100 if not over else 99, (f'第 {rnd} 轮 · ' if rnd else '') + f'作者 {n_auth} · 书名 {n_title}' + _usage_text() +
                      (f' · 还有 {over} 条，自动接着下一轮' if over and mode == 'ai' else f' · 还有 {over} 条没问' if over else '') +
                      ''.join(f' · {k}已中止：{v}' for k, v in summary['ai_errors'].items()))
    if getattr(task, '_ai_fatal', None):
        # 余额不足 / key 无效：问到的已经写进库了，任务按「出错」收尾，界面上显示原因，进度条不再显示 100%
        task.progress = max(1, min(99, task.progress if task.progress < 100 else 99))
        raise RuntimeError(task._ai_fatal + (f'（这次已写入：作者 {n_auth} · 书名 {n_title}）' if changes else ''))


def tidy_undo(conn, run_id: int = None, field: str = None, old: str = None, new: str = None,
              rule: str = None, progress=None) -> int:
    """撤销一次整理（或其中一条：field + old + new；或者所有整理里某一种规则的改动：rule）。

    顺着这本书之后的改动记录往下找：之后的改动都是接着这一次改的（上一次的新值 = 下一次的旧值）、
    当前值就是这条链最后的新值，就整条链一起撤回；链断了（中间被手动改过）才不动。
    v4.8.18：一万多条时原来逐条查、没有索引，请求 30 秒超时（截图「撤销失败：超时」）。
    现在建了索引、一次把相关书的改动记录全读进来在内存里理链，改成后台任务跑。"""
    conn.execute('CREATE INDEX IF NOT EXISTS idx_tidy_journal_book ON tidy_journal(book_id, field, id)')
    q = 'SELECT id, book_id, field, old, new FROM tidy_journal WHERE undone=0'
    args = []
    if run_id:
        q += ' AND run_id=?'; args.append(run_id)
    if rule:
        q += ' AND rule=?'; args.append(rule)
    if field:
        q += ' AND field=?'; args.append(field)
        if old is not None or new is not None:
            q += ' AND old=? AND new=?'; args += [old or '', new or '']
    todo = conn.execute(q + ' ORDER BY id DESC', args).fetchall()     # 后改的先撤：同一本书被这几次接连改过时链才接得上
    if not todo:
        return 0
    later = defaultdict(list)            # (book, field) -> [(id, old, new)] 按 id 升序
    bids = sorted({r[1] for r in todo})
    for k in range(0, len(bids), 500):
        part = bids[k:k + 500]
        for x in conn.execute(f'SELECT id, book_id, field, old, new FROM tidy_journal WHERE undone=0 AND book_id IN ({",".join("?" * len(part))}) ORDER BY id',
                              part).fetchall():
            later[(x[1], x[2])].append((x[0], x[3], x[4]))
    cur_val = {}
    for k in range(0, len(bids), 500):
        part = bids[k:k + 500]
        for x in conn.execute(f'SELECT id, author, title FROM books WHERE id IN ({",".join("?" * len(part))})', part):
            cur_val[(x[0], 'author')] = x[1] or ''
            cur_val[(x[0], 'title')] = x[2] or ''
    done_ids = set()
    n = 0
    for k, r in enumerate(todo):
        if progress and k % 500 == 0:
            progress(k, len(todo))
        if r[0] in done_ids:
            continue
        key = (r[1], r[2])
        chain, last = [r[0]], r[4]
        for (xid, xold, xnew) in later.get(key, []):
            if xid <= r[0] or xid in done_ids:
                continue
            if xold != last:
                break
            chain.append(xid)
            last = xnew
        col = 'author' if r[2] == 'author' else 'title'
        if cur_val.get(key, None) == (last or ''):
            conn.execute(f'UPDATE books SET {col}=? WHERE id=?', (r[3], r[1]))
            cur_val[key] = r[3] or ''
            n += 1
            done_ids.update(chain)
            conn.executemany('UPDATE tidy_journal SET undone=1 WHERE id=?', [(i,) for i in chain])
        else:
            done_ids.add(r[0])
            conn.execute('UPDATE tidy_journal SET undone=1 WHERE id=?', (r[0],))
    conn.commit()
    return n


def task_tidy_undo(task: Task, root: Path, run_id=None, field=None, old=None, new=None, rule=None):
    conn = _lib_conn(root / 'library.db')
    try:
        n = _db_retry(task, conn, lambda: tidy_undo(
            conn, run_id, field, old, new, rule,
            progress=lambda i, t: task.set_progress(int(i * 100 / max(t, 1)), f'撤销 {i}/{t}')))
        task.detail = {'restored': n}
        task.set_progress(100, f'已撤回 {n} 处')
    finally:
        conn.close()


# ============================================================
# 清理来源（v4.8.3）：以前「复制」入库留在原处的那份
# ============================================================
def task_clean_sources(task: Task, root: Path, apply: bool = False, scan_dir: str = None):
    """让电脑里只留书库这一份。两种来源：
      · 入库记录 / 重复记录里记着的原路径（默认）
      · scan_dir：把这个目录（可以是整个盘）扫一遍，先按文件大小筛（和书库里某本一样大的才算哈希），所以整盘扫也不慢
    只有现算 SHA-256 和书库里某本**完全相同**、而且书库那份确实在的才删。书库目录自己、系统目录不碰。"""
    import hashlib
    conn = _lib_conn(root / 'library.db', row=True)
    rootr = str(Path(root).resolve()).lower()
    cands = []
    walk_dirs = [scan_dir] if scan_dir and scan_dir != 'auto' else []
    if scan_dir == 'auto':
        # 去重时用：不用填目录。入库记录里记着每本书是从哪来的——把这些来源目录各扫一遍
        # （微信 / QQ 接收目录、下载目录…），连记录里没有、但内容相同的副本也一起找出来。
        srcs = set()
        for sql in ("SELECT source_path AS p FROM import_log WHERE action='imported'", 'SELECT original_path AS p FROM duplicates'):
            try:
                for r in conn.execute(sql):
                    if r['p'] and Path(r['p']).is_absolute():
                        srcs.add(str(Path(r['p']).parent))
            except Exception:
                pass
        srcs = sorted(d for d in srcs if not d.lower().startswith(rootr) and len(Path(d).parts) > 1 and os.path.isdir(d))
        for d in srcs:                              # 去掉被别的目录包含的
            if not any(d.lower().startswith(w.lower().rstrip('\\/') + os.sep) for w in walk_dirs):
                walk_dirs.append(d)
    if walk_dirs:
        sizes = {r[0] for r in conn.execute('SELECT file_size FROM books')}
        SKIP = {'windows', 'program files', 'program files (x86)', 'programdata', '$recycle.bin', 'system volume information', 'node_modules', '.git'}
        EXT = {'.txt', '.epub', '.mobi', '.azw3', '.pdf'}
        seen = 0
        for dp, dns, fns in (x for wd in walk_dirs for x in os.walk(wd)):
            dns[:] = [d for d in dns if d.lower() not in SKIP and not os.path.join(dp, d).lower().startswith(rootr)]
            if dp.lower().startswith(rootr) or task.is_cancelled():
                dns[:] = []
                continue
            for fn in fns:
                if os.path.splitext(fn)[1].lower() in EXT:
                    fp = Path(dp) / fn
                    try:
                        if fp.stat().st_size in sizes:
                            cands.append(fp)
                    except OSError:
                        pass
            seen += 1
            if seen % 500 == 0:
                task.set_progress(1, f'扫描 {seen} 个目录 · 候选 {len(cands)}')
    else:
        paths = set()
        for sql in ("SELECT source_path AS p FROM import_log WHERE action='imported'", 'SELECT original_path AS p FROM duplicates'):
            try:
                paths.update(r['p'] for r in conn.execute(sql) if r['p'])
            except Exception:
                pass
        for p in paths:
            fp = Path(p)
            try:
                if fp.is_absolute() and not str(fp.resolve()).lower().startswith(rootr) and fp.is_file():
                    cands.append(fp)
            except Exception:
                pass
    have = {}
    for r in conn.execute('SELECT raw_hash, file_path FROM books'):
        have.setdefault(r['raw_hash'], r['file_path'])
    n = size = 0
    # v4.8.27 删不掉的（拒绝访问等）只记数，日志里列前几条，最后汇总一句。
    # 原来每个失败都 task.logs.append 一行、而且不带时间前缀，服务进程把它当成当前状态显示，
    # 进度条下面一直刷「拒绝访问。: 'F:\\xwechat_files\\…'」，看着像卡死在出错
    failed, fail_kind = 0, Counter()
    for i, fp in enumerate(cands, 1):
        if task.is_cancelled():
            break
        try:
            h = hashlib.sha256()
            with open(fp, 'rb') as f:
                for chunk in iter(lambda: f.read(1 << 20), b''):
                    h.update(chunk)
            rel = have.get(h.hexdigest())
            if rel and (root / rel).exists():
                sz = fp.stat().st_size
                if apply:
                    _unlink_source(fp)
                n += 1
                size += sz
        except Exception as e:
            failed += 1
            fail_kind[type(e).__name__] += 1
            if failed <= 5:
                task.log(f'删不掉，跳过 {fp}: {e}'[:300])
            elif failed == 6:
                task.log('删不掉的还有更多，不再逐条列出，最后汇总')
        if i % 50 == 0 or i == len(cands):
            task.set_progress(int(i / len(cands) * 99),
                              f'清理原处残留 {i}/{len(cands)}' + (f' · 删不掉 {failed} 个（已跳过）' if failed else ''))
    conn.close()
    task.detail = {'files': n, 'bytes': size, 'checked': len(cands), 'applied': apply, 'failed': failed}
    msg = f"{'已删' if apply else '可删'} {n} 个 · {size / 1048576:.0f} MB"
    if failed:
        kinds = '、'.join(f'{k} {v}' for k, v in fail_kind.most_common())
        msg += f' · {failed} 个删不掉已跳过（{kinds}）'
        if fail_kind.get('PermissionError'):
            msg += '：多半是该文件夹没有删除权限，或文件正被微信等程序占用，可关掉微信后重试'
    task.set_progress(100, msg)


def _unlink_source(fp: Path):
    """删来源目录里的副本（v4.8.27）。Windows 上带「只读」属性的文件直接 unlink 会报 PermissionError（拒绝访问），
    微信、QQ 接收的文件常带这个属性：去掉只读再删一次。其他原因（文件夹权限、文件被占用）照样抛出，由调用方跳过"""
    try:
        fp.unlink()
    except PermissionError:
        import stat as _st
        try:
            mode = fp.stat().st_mode
        except OSError:
            raise
        if mode & _st.S_IWRITE:
            raise                       # 不是只读导致的，去掉只读也没用
        os.chmod(fp, mode | _st.S_IWRITE)
        fp.unlink()
