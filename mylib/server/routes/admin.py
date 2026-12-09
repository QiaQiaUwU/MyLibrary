# -*- coding: utf-8 -*-
"""自动拆分自 mylib_server_v2.py —— admin 路由。
所有路由注册在共享的 app 上（from _state import *）。逻辑与原文件逐字一致，仅做了物理分文件。"""
from _state import (app, get_lib, load_config, save_config, CONFIG, STATIC_DIR,
                     FastAPI, Query, HTTPException, Request, UploadFile, File,
                     HTMLResponse, JSONResponse, FileResponse, Path, json, os, re,
                     shutil, socket, subprocess, sys, datetime, Library)

_STATS_CACHE = {'at': 0, 'data': None}

@app.get('/api/admin/stats')
async def api_admin_stats(fresh: int = 0):
    """母库概览统计。带 60 秒缓存——独立窗口里反复点「管理」不会每次都全库重算。
    任务跑完会传 fresh=1 强制刷新。"""
    import time as _t
    if not fresh and _STATS_CACHE['data'] is not None and (_t.time() - _STATS_CACHE['at'] < 60):
        return _STATS_CACHE['data']
    lib = get_lib()
    c = lib.conn
    total = c.execute('SELECT COUNT(*) FROM books').fetchone()[0]
    authors = c.execute('SELECT COUNT(DISTINCT author) FROM books WHERE author IS NOT NULL AND author != ""').fetchone()[0]
    # 有体裁标签的
    tagged = c.execute('''SELECT COUNT(DISTINCT bt.book_id) FROM book_tags bt
                          JOIN tags t ON t.id=bt.tag_id WHERE t.kind='genre' ''').fetchone()[0]
    take = 0
    try:
        take = c.execute('SELECT COUNT(*) FROM books WHERE take_to_tablet=1').fetchone()[0]
    except Exception:
        pass
    dups = 0
    try:
        dups = c.execute('SELECT COUNT(*) FROM duplicates').fetchone()[0]
    except Exception:
        pass
    anon = c.execute("SELECT COUNT(*) FROM books WHERE author IS NULL OR TRIM(author) IN ('', '佚名', '匿名', '未知', '无名', '未知作者', '不详')").fetchone()[0]
    data = {'total': total, 'authors': authors, 'tagged': tagged, 'anon': anon,
            'untagged': total - tagged, 'take_to_tablet': take, 'duplicates_recorded': dups}
    _STATS_CACHE['at'] = _t.time()
    _STATS_CACHE['data'] = data
    return data

@app.get('/api/admin/processing')
async def api_admin_processing():
    """各维护任务的处理进度：已完成 N / 共 M + 上次时间。
    done 取自 books 上的 proc_*_at 标记列；上次时间取自 processing_batch。"""
    lib = get_lib(); c = lib.conn
    total = c.execute('SELECT COUNT(*) FROM books').fetchone()[0]
    def done_count(col):
        try:
            return c.execute(f'SELECT COUNT(*) FROM books WHERE {col} IS NOT NULL').fetchone()[0]
        except Exception:
            return None
    items = [
        {'kind': 'finish',   'name': '完结', 'done': done_count('proc_finish_at')},
        {'kind': 'meta',     'name': '整理', 'done': done_count('proc_meta_at')},
        {'kind': 'dedup',    'name': '去重', 'done': done_count('proc_dedup_at')},
        {'kind': 'classify', 'name': '标签', 'done': done_count('proc_classify_at')},
    ]
    # 标签：按真实有题材标签的书数算（proc_classify_at 从来没人写，原来这一行永远是 0）
    try:
        items[3]['done'] = c.execute('''SELECT COUNT(DISTINCT bt.book_id) FROM book_tags bt
                                        JOIN tags t ON t.id=bt.tag_id WHERE t.kind='genre' ''').fetchone()[0]
    except Exception:
        pass
    # 上次运行时间/备注
    last = {}
    try:
        for r in c.execute('''SELECT kind, status, total, done, note, finished_at, started_at
                              FROM processing_batch ORDER BY id DESC'''):
            k = r['kind'] if not isinstance(r, tuple) else r[0]
            if k not in last:
                last[k] = {'status': r['status'], 'total': r['total'], 'done': r['done'],
                           'note': r['note'], 'at': r['finished_at'] or r['started_at']}
    except Exception:
        pass
    for it in items:
        lk = last.get(it['kind']) or last.get(it['kind'] + '_scan')
        it['last'] = lk
        if it['done'] is None:
            it['done'] = (lk or {}).get('done')
    # v4.8.26 去重这一格显示正文核对进度（已核对 / 要核对的对数，分轮跑），不再是「去重跑完过一次」就满格
    try:
        from mylib_admin import dedup_progress, dedup_index_progress
        st = dedup_progress(lib.root)
        it = items[2]
        ip = dedup_index_progress(lib.root)
        if ip and not ip.get('scanned_at'):
            # v4.9.2 新版去重还没完整跑完过：显示取指纹进度（存在 _dedup_index.db 里，停了接着读）
            n_txt = c.execute("SELECT COUNT(*) FROM books WHERE lower(file_path) LIKE '%.txt'").fetchone()[0]
            it.update(done=min(ip['indexed'], n_txt), total=n_txt, unit='本',
                      note='取指纹 · 读过的都存着，停了接着读' if ip['indexed'] < n_txt else '指纹已取完 · 再点去重做比对')
        elif st and st.get('need'):
            it.update(done=st['done'], total=st['need'], unit='对',
                      note=(f"第 {st['round']} 轮 · 还剩 {st['left']:,} 对" if st['left'] else f"已全部核对 · {st['round']} 轮"))
        else:
            it.update(done=0, total=0, note='还没扫描过' if not st else '')
    except Exception:
        pass
    return {'total': total, 'items': items}

@app.get('/api/admin/duplicates')
async def api_admin_duplicates(limit: int = 200):
    """版本管理：列出去重时被判为副本的记录，按保留的主版本分组。"""
    lib = get_lib(); c = lib.conn
    groups = {}
    try:
        rows = c.execute('''SELECT d.id, d.primary_book_id, d.original_path, d.dup_path,
                                   d.dup_size, d.reason, d.quarantine_time,
                                   b.title, b.author, b.word_count
                            FROM duplicates d LEFT JOIN books b ON b.id=d.primary_book_id
                            ORDER BY d.id DESC LIMIT ?''', (limit,))
        for r in rows:
            pid = r['primary_book_id']
            g = groups.setdefault(pid, {'primary_id': pid, 'title': r['title'], 'author': r['author'],
                                        'word_count': r['word_count'], 'dups': []})
            g['dups'].append({'dup_id': r['id'], 'original_path': r['original_path'],
                              'dup_path': r['dup_path'], 'size': r['dup_size'],
                              'reason': r['reason'], 'time': r['quarantine_time']})
    except Exception as e:
        return {'groups': [], 'error': str(e)}
    return {'groups': list(groups.values()), 'count': len(groups)}

@app.post('/api/admin/duplicate/restore')
async def api_admin_duplicate_restore(request: Request):
    """把某个被隔离的副本文件找回：从隔离区拷回 books/_restored/ 并重新登记入库。"""
    from books import _insert_book
    body = await request.json()
    dup_id = body.get('dup_id')
    if not dup_id:
        raise HTTPException(400, 'missing dup_id')
    lib = get_lib(); c = lib.conn
    r = c.execute('SELECT dup_path, original_path FROM duplicates WHERE id=?', (dup_id,)).fetchone()
    if not r:
        return {'ok': False, 'error': '找不到该副本记录'}
    dup_path = r['dup_path'] or ''
    src = (Path(lib.root) / dup_path) if dup_path else None
    if not src or not src.exists():
        # v4.7.5 之前的记录把副本「原路径」写进了 dup_path，文件实际在 _quarantine/ 下：按文件名去隔离区找
        for cand_name in {Path(dup_path).name, Path(r['original_path'] or '').name} - {''}:
            hits = sorted((Path(lib.root) / '_quarantine').glob('**/' + cand_name))
            if hits:
                src = hits[-1]
                break
    if not src or not src.exists():
        return {'ok': False, 'error': '副本文件不在隔离区（可能未保留实体）'}
    dest = lib.books_dir / '_restored'
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / src.name
    i = 1
    while target.exists():
        target = dest / f'{src.stem}_{i}{src.suffix}'; i += 1
    try:
        shutil.copy2(str(src), str(target))
    except Exception as e:
        return {'ok': False, 'error': '拷回失败: ' + str(e)}
    rel = str(target.relative_to(lib.root)).replace('\\', '/')
    nid = _insert_book(lib, target, rel, target.stem, '', '副本找回')
    c.execute('DELETE FROM duplicates WHERE id=?', (dup_id,))
    lib.conn.commit()
    return {'ok': bool(nid), 'new_id': nid}

@app.get('/api/admin/metadata/export')
async def api_admin_metadata_export():
    """导出每本书的元数据（书名/作者/标签/评分/状态/笔记）为 JSON，做备份信息表。"""
    lib = get_lib(); c = lib.conn
    tags_by = {}
    try:
        for r in c.execute('''SELECT bt.book_id, t.name FROM book_tags bt
                              JOIN tags t ON t.id=bt.tag_id WHERE t.kind='genre' '''):
            tags_by.setdefault(r['book_id'], []).append(r['name'])
    except Exception:
        pass
    out = []
    for r in c.execute('''SELECT id, title, author, raw_title, rating, is_read, is_favorite,
                                 reading_status, is_finished, user_notes FROM books'''):
        out.append({'title': r['title'], 'author': r['author'], 'raw_title': r['raw_title'],
                    'rating': r['rating'], 'is_read': r['is_read'], 'is_favorite': r['is_favorite'],
                    'reading_status': r['reading_status'], 'is_finished': r['is_finished'],
                    'notes': r['user_notes'], 'genres': tags_by.get(r['id'], [])})
    return {'version': 1, 'count': len(out), 'books': out}

@app.post('/api/admin/metadata/import')
async def api_admin_metadata_import(request: Request = None, file: UploadFile = File(None)):
    """导入备份信息表：按(书名+作者)或原始文件名匹配现有书，回填评分/状态/收藏/笔记 + 题材标签。
    支持本工具导出的 JSON；也支持 Moon+ Reader 的 .mrpro（读取里面的 31.tag）。"""
    lib = get_lib(); c = lib.conn
    incoming = []
    # A) .mrpro 上传
    if file is not None and (file.filename or '').lower().endswith('.mrpro'):
        import zipfile, tempfile, sqlite3 as _sq
        data = await file.read()
        try:
            with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as tf:
                tf.write(data); zp = tf.name
            with zipfile.ZipFile(zp, 'r') as z:
                names = [n for n in z.namelist() if n.endswith('31.tag')]
                if not names:
                    return {'ok': False, 'error': '.mrpro 里没找到 31.tag 信息表'}
                db_bytes = z.read(names[0])
            with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as tf2:
                tf2.write(db_bytes); mdb = tf2.name
            mc = _sq.connect(mdb)
            for row in mc.execute('SELECT book, author, category FROM books'):
                book, author, category = row
                m = re.search(r'《([^》]+)》', book or '')
                title = (m.group(1).strip() if m else re.sub(r'^[\s\d\._\-\[【（(]+', '', book or '')[:60])
                cats = [x.strip() for x in (category or '').split('\n') if x.strip() and x.strip() != '(TXT)']
                incoming.append({'title': title, 'author': (author or '').strip(), 'genres': cats})
            mc.close()
        except Exception as e:
            return {'ok': False, 'error': '读取 .mrpro 失败: ' + str(e)}
    else:
        # B) JSON 体
        try:
            body = await request.json()
        except Exception:
            return {'ok': False, 'error': '需要 JSON 体或 .mrpro 文件'}
        incoming = body.get('books') or []

    # 建索引：raw_title / (title+author) / title
    idx_raw, idx_ta, idx_t = {}, {}, {}
    for r in c.execute('SELECT id, title, author, raw_title FROM books'):
        if r['raw_title']: idx_raw.setdefault(r['raw_title'].lower(), r['id'])
        idx_ta.setdefault(((r['title'] or '').lower(), (r['author'] or '').lower()), r['id'])
        idx_t.setdefault((r['title'] or '').lower(), r['id'])

    matched, tags_added, meta_set = 0, 0, 0
    for it in incoming:
        t = (it.get('title') or '').strip().lower()
        a = (it.get('author') or '').strip().lower()
        rawt = (it.get('raw_title') or '').strip().lower()
        bid = idx_raw.get(rawt) or idx_ta.get((t, a)) or idx_t.get(t)
        if not bid:
            continue
        matched += 1
        # 回填元数据（只覆盖给了的字段）
        sets, vals = [], []
        for k_in, k_db in [('rating', 'rating'), ('is_read', 'is_read'), ('is_favorite', 'is_favorite'),
                           ('reading_status', 'reading_status'), ('is_finished', 'is_finished'), ('notes', 'user_notes')]:
            if it.get(k_in) not in (None, ''):
                sets.append(f'{k_db}=?'); vals.append(it[k_in])
        if sets:
            try:
                vals.append(bid); c.execute(f'UPDATE books SET {",".join(sets)} WHERE id=?', vals); meta_set += 1
            except Exception:
                pass
        # 题材标签
        for g in (it.get('genres') or []):
            g = (g or '').strip()
            if not g:
                continue
            try:
                tid = lib.get_or_create_tag(g, kind='genre')
                cur = c.execute('INSERT OR IGNORE INTO book_tags(book_id,tag_id) VALUES(?,?)', (bid, tid))
                if cur.rowcount: tags_added += 1
            except Exception:
                pass
    lib.conn.commit()
    return {'ok': True, 'incoming': len(incoming), 'matched': matched, 'meta_updated': meta_set, 'tags_added': tags_added}

@app.post('/api/admin/dedup/not_duplicate')
async def api_dedup_not_duplicate(request: Request):
    """去重预览里点「不是重复」：这几本两两记下，以后扫描、去重都不再把它们当重复"""
    body = await request.json()
    ids = [int(x) for x in (body.get('ids') or []) if str(x).isdigit()]
    if len(ids) < 2:
        raise HTTPException(400, '至少两本')
    from mylib_admin import mark_not_duplicate
    mark_not_duplicate(get_lib().root, ids)
    return {'ok': True}


@app.post('/api/admin/task/{kind}')
async def api_admin_start_task(kind: str, request: Request):
    """启动后台任务"""
    from mylib_admin import (TASK_MANAGER, task_dedup_scan, task_dedup_apply,
                             task_classify, task_merge_authors, task_audit_coverage,
                             task_detect_finished, task_recover_authors, task_normalize_authors,
                             task_author_by_content, estimate_classify_cost,
                             task_recover_reviews,
                             task_import_folder, task_auto_collect)
    lib = get_lib()
    body = await request.json() if request.headers.get('content-type', '').startswith('application/json') else {}
    _release_main_conn()

    # v4.8.0：会改作者 / 书名 / 删书的任务互斥。原来能同时点「执行合并」和「执行去重」，
    # 去重按扫描时的作者分组，另一边同时在改作者，结果对不上。
    WRITERS = {'tidy', 'clean_sources', 'dedup_scan', 'dedup_apply', 'merge', 'recover_authors', 'normalize_authors',
               'author_by_content', 'ai_clean', 'import_folder', 'auto_collect', 'restore_suspects', 'purge_quarantine',
               'restore_unique', 'dedup_auto', 'empty_quarantine', 'dedup_versions'}
    if kind in WRITERS or kind == 'merge_authors':
        busy = [t for t in TASK_MANAGER.tasks.values() if t.status == 'running' and t.kind in WRITERS]
        if busy:
            raise HTTPException(409, TASK_NAMES.get(busy[0].kind, busy[0].kind) + '运行中')

    if kind == 'tidy':
        from mylib_admin import task_tidy
        task = TASK_MANAGER.create('tidy')
        # v4.8.8 两张卡片分开：ai=true 只做 AI 判断、只写 AI 的改动（不读文件、不顺带跑本地规则）；
        # ai=false 只跑本地规则、不调 AI。先跑哪个都行。没传 ai 时两样都做（旧行为）
        mode = 'ai' if body.get('ai') is True else 'local' if body.get('ai') is False else 'all'
        TASK_MANAGER.run_async(task, task_tidy, lib.root, load_config().get('ai', {}), mode)
        return {'task_id': task.id}

    if kind == 'clean_sources':
        from mylib_admin import task_clean_sources
        task = TASK_MANAGER.create('clean_sources')
        TASK_MANAGER.run_async(task, task_clean_sources, lib.root, bool(body.get('apply')), (body.get('dir') or '').strip() or None)
        return {'task_id': task.id}

    if kind == 'restore_suspects':
        # v4.8.29 复核列为可疑的，一次全部找回
        from mylib_admin import task_restore_suspects
        task = TASK_MANAGER.create('restore_suspects')
        TASK_MANAGER.run_async(task, task_restore_suspects, lib.root)
        return {'task_id': task.id}

    if kind == 'purge_quarantine':
        # v4.8.29 清理隔离区：只删书库里确定还有一份的；apply=false 只统计
        # v4.9.0 每个文件按正文核对（要读文件）：放子进程，页面不卡
        task = TASK_MANAGER.create('purge_quarantine')
        TASK_MANAGER.run_in_process(task, 'purge_quarantine', lib.root, bool(body.get('apply')))
        return {'task_id': task.id}

    if kind == 'dedup_versions':
        # v4.9.8 同书多版本：每组留最全的一本；apply=false 只列出来
        task = TASK_MANAGER.create('dedup_versions')
        TASK_MANAGER.run_in_process(task, 'dedup_versions', lib.root, bool(body.get('apply')))
        return {'task_id': task.id}

    if kind == 'empty_quarantine':
        # v4.9.7 手动清空隔离区：不核对，全部删；apply=false 只数一数
        task = TASK_MANAGER.create('empty_quarantine')
        TASK_MANAGER.run_in_process(task, 'empty_quarantine', lib.root, bool(body.get('apply')))
        return {'task_id': task.id}

    if kind == 'dedup_auto':
        # v4.9.1 一键去重：扫描 → 去重 → 清理隔离区 → 找回，全程不用人看
        # v4.9.5 刚点过「扫描」、之后书库没变：直接用那次的结果（连同预览里手动改的保留版），不再重扫一遍
        from mylib_admin import dedup_lib_sig
        scan_task = TASK_MANAGER.get(body.get('scan_task_id')) if body.get('scan_task_id') else None
        overrides = body.get('overrides') or {}
        reuse, why = None, ''
        if scan_task is not None:
            d = scan_task.detail or {}
            fin = scan_task.finished_at or ''
            # 用这次扫描结果、半路停下的去重不算「之后又改过书库」：再点接着清剩下的
            later = [t for t in TASK_MANAGER.tasks.values() if t is not scan_task and t.kind in WRITERS
                     and t.kind != 'dedup_scan' and getattr(t, '_scan_src', None) != scan_task.id
                     and (t.finished_at or '') > fin]
            if scan_task.status != 'done' or not hasattr(scan_task, '_dedup_groups'):
                why = '上次扫描没跑完'
            elif later:
                why = f'扫描之后跑过「{TASK_NAMES.get(later[0].kind, later[0].kind)}」'
            elif not d.get('lib_sig') or d.get('lib_sig') != dedup_lib_sig(lib.root):
                why = '扫描之后书库有变化'
            else:
                reuse = scan_task
        task = TASK_MANAGER.create('dedup_auto')
        if reuse is not None:
            slim = {k: reuse.detail.get(k) for k in ('total_books', 'total_removable', 'after_dedup', 'kept_why', 'scanned_at')}

            task._scan_src = reuse.id

            def _back_auto(extra):
                if '_dedup_groups' in extra:
                    reuse._dedup_groups = extra['_dedup_groups']
                # 停在半路：书库只少了刚清掉的那些（组里已标「处理过」），签名更新成现在的，再点直接接着清；
                # 做完了：这次扫描结果用过了，作废（找回的书要下次扫描再核对）
                reuse.detail['lib_sig'] = dedup_lib_sig(lib.root) if task.status == 'cancelled' else ''
            TASK_MANAGER.run_in_process(task, 'dedup_auto', lib.root, reuse._dedup_groups, slim, overrides,
                                        on_extra=_back_auto)
        else:
            if why:
                task.log(f'{why}：不用那次的结果，改按存下的核对结论排（没完整扫描过才会先扫描）')
            TASK_MANAGER.run_in_process(task, 'dedup_auto', lib.root)
        return {'task_id': task.id, 'reused_scan': reuse is not None}

    if kind == 'restore_unique':
        # v4.9.0 隔离区里书库没有的内容找回入库
        task = TASK_MANAGER.create('restore_unique')
        TASK_MANAGER.run_in_process(task, 'restore_unique', lib.root)
        return {'task_id': task.id}

    if kind == 'dedup_scan':
        # v4.8.24 查重放到子进程：在服务进程里跑会占住 GIL，页面上所有请求都超时（见 mylib_admin.run_in_process）
        task = TASK_MANAGER.create('dedup_scan')
        TASK_MANAGER.run_in_process(task, 'dedup_scan', lib.root)
        return {'task_id': task.id}

    elif kind == 'auto_collect':
        task = TASK_MANAGER.create('auto_collect')
        TASK_MANAGER.run_async(task, task_auto_collect, lib.root,
                               bool(body.get('move')), bool(body.get('dry_run', True)))
        return {'task_id': task.id}

    elif kind == 'import_folder':
        folder = (body.get('folder') or '').strip()
        if not folder:
            raise HTTPException(400, '请填要导入的文件夹路径')
        task = TASK_MANAGER.create('import_folder')
        TASK_MANAGER.run_async(task, task_import_folder, lib.root, folder, body.get('move') is not False)
        return {'task_id': task.id}

    elif kind == 'dedup_apply':
        scan_id = body.get('scan_task_id')
        scan_task = TASK_MANAGER.get(scan_id)
        if not scan_task:
            raise HTTPException(400, '请先扫描')
        if not hasattr(scan_task, '_dedup_groups'):
            raise HTTPException(400, '请先扫描')
        overrides = body.get('overrides') or {}
        task = TASK_MANAGER.create('dedup_apply')

        def _back(extra):
            # 子进程里标了「已处理」的组带回来：停了再点去重时跳过
            if '_dedup_groups' in extra:
                scan_task._dedup_groups = extra['_dedup_groups']
        # v4.8.24 去重（含清原处残留）也放子进程
        TASK_MANAGER.run_in_process(task, 'dedup_apply', lib.root, scan_task._dedup_groups, overrides, on_extra=_back)
        return {'task_id': task.id}

    elif kind == 'classify':
        cfg = load_config().get('ai', {})
        if not cfg.get('api_key'):
            raise HTTPException(400, 'API key 未配置')
        scope = body.get('scope', 'untagged')
        scope_value = body.get('scope_value')
        # v4.9.2 已经有一个在跑就接回它，不再开第二个（原来页面刷新后再点「开始」会两三个同时跑、同时读盘）
        running = [t for t in TASK_MANAGER.tasks.values() if t.kind == 'classify' and t.status == 'running']
        if running:
            return {'task_id': running[-1].id}
        task = TASK_MANAGER.create('classify')
        TASK_MANAGER.run_in_process(task, 'classify', lib.root, cfg, scope, scope_value, True)
        return {'task_id': task.id}

    elif kind == 'merge_authors':
        apply = body.get('apply', False)
        task = TASK_MANAGER.create('merge')
        TASK_MANAGER.run_async(task, task_merge_authors, lib.root, apply)
        return {'task_id': task.id}

    elif kind == 'audit':
        mrpro = body.get('mrpro_path') or load_config()['library'].get('mrpro_path', '')
        if not mrpro or not Path(mrpro).exists():
            raise HTTPException(400, 'mrpro 路径无效')
        task = TASK_MANAGER.create('audit')
        TASK_MANAGER.run_async(task, task_audit_coverage, lib.root, Path(mrpro))
        return {'task_id': task.id}

    elif kind == 'detect_finished':
        resume = body.get('resume', True)
        task = TASK_MANAGER.create('detect_finished')
        TASK_MANAGER.run_async(task, task_detect_finished, lib.root, resume)
        return {'task_id': task.id}

    elif kind == 'recover_authors':
        apply = body.get('apply', False)
        task = TASK_MANAGER.create('recover_authors')
        TASK_MANAGER.run_async(task, task_recover_authors, lib.root, apply)
        return {'task_id': task.id}

    elif kind == 'ai_clean':
        # 预览：问 AI；执行：只写回上一次预览给出的建议（前端把 plan 原样传回来）
        from mylib_admin import task_ai_clean
        apply = bool(body.get('apply'))
        cfg = load_config().get('ai', {})
        if not apply and not cfg.get('api_key'):
            raise HTTPException(400, 'API key 未配置')
        task = TASK_MANAGER.create('ai_clean')
        TASK_MANAGER.run_async(task, task_ai_clean, lib.root, cfg, apply, body.get('plan'))
        return {'task_id': task.id}

    elif kind == 'normalize_authors':
        apply = body.get('apply', False)
        task = TASK_MANAGER.create('normalize_authors')
        TASK_MANAGER.run_async(task, task_normalize_authors, lib.root, apply)
        return {'task_id': task.id}

    elif kind == 'author_by_content':
        apply = body.get('apply', False)
        task = TASK_MANAGER.create('author_by_content')
        TASK_MANAGER.run_async(task, task_author_by_content, lib.root, apply)
        return {'task_id': task.id}

    elif kind == 'recover_reviews':
        apply = body.get('apply', False)
        task = TASK_MANAGER.create('recover_reviews')
        TASK_MANAGER.run_async(task, task_recover_reviews, lib.root, apply)
        return {'task_id': task.id}

    elif kind == 'list_reviews':
        from mylib_admin import task_list_all_reviews
        task = TASK_MANAGER.create('list_reviews')
        TASK_MANAGER.run_async(task, task_list_all_reviews, lib.root)
        return {'task_id': task.id}

    elif kind == 'sync_same_title':
        from mylib_admin import task_sync_same_title
        apply = body.get('apply', False)
        task = TASK_MANAGER.create('sync_same_title')
        TASK_MANAGER.run_async(task, task_sync_same_title, lib.root, apply)
        return {'task_id': task.id}

    raise HTTPException(404, f'未知任务: {kind}')

@app.get('/api/admin/task/{task_id}')
async def api_admin_task_status(task_id: str):
    """查询任务状态"""
    from mylib_admin import TASK_MANAGER
    task = TASK_MANAGER.get(task_id)
    if not task:
        raise HTTPException(404, 'task not found')
    return task.to_dict()

# 任务条上显示的名字。键是 TASK_MANAGER.create() 用的 kind。
# 原来这张表缺了一半（ai_clean、author_by_content…），任务条上直接显示 ai_clean 这种内部名；
# 还有一个键写成了 merge_authors，而任务实际叫 merge，永远对不上。
TASK_NAMES = {'tidy': '整理', 'tidy_undo': '撤销', 'clean_sources': '清理来源', 'dedup_scan': '查重', 'dedup_apply': '去重', 'classify': '打标签',
              'merge': '作者合并', 'recover_authors': '找回作者', 'normalize_authors': '作者名',
              'author_by_content': '笔名归一', 'ai_clean': 'AI 整理', 'audit': '带走核查',
              'detect_finished': '完结识别', 'import_folder': '入库', 'auto_collect': '收拢',
              'recover_reviews': '找回简评', 'restore_suspects': '找回可疑', 'purge_quarantine': '清理隔离区', 'empty_quarantine': '清空隔离区', 'dedup_versions': '同书多版本', 'restore_unique': '隔离区找回', 'dedup_auto': '一键去重', 'list_reviews': '总评', 'sync_same_title': '笔记互通'}


def _release_main_conn():
    """主连接上有没提交的写入就提交掉。主连接是所有页面请求共用的，哪个老接口写了没提交，写锁就一直挂着，
    后台任务（另一条连接）等到超时报 database is locked。书房和管理页每两秒会来问一次任务状态，顺手在这里放锁。"""
    try:
        c = get_lib().conn
        if c.in_transaction:
            c.commit()
    except Exception:
        pass


@app.get('/api/admin/tidy/runs')
async def api_admin_tidy_runs():
    """历次整理的记录（最近 30 次）。"""
    c = get_lib().conn
    out = []
    try:
        for r in c.execute('SELECT id, at, summary FROM tidy_runs ORDER BY id DESC LIMIT 30'):
            sm = json.loads(r['summary'] or '{}')
            left = c.execute('SELECT COUNT(*) FROM tidy_journal WHERE run_id=? AND undone=0', (r['id'],)).fetchone()[0]
            out.append({'run_id': r['id'], 'at': r['at'], 'authors': sm.get('authors', 0), 'titles': sm.get('titles', 0),
                        'ai': sm.get('ai'), 'ai_calls': sm.get('ai_calls', 0), 'by_rule': sm.get('by_rule') or {}, 'left': left})
    except Exception:
        pass
    return {'runs': out}


@app.get('/api/admin/active')
async def api_admin_active():
    """正在运行的后台任务。顶层字段是最新的那个（任务条用）；tasks 是全部（管理页刷新后接回各自的进度）。"""
    from mylib_admin import TASK_MANAGER
    _release_main_conn()
    running = [t for t in TASK_MANAGER.tasks.values() if t.status == 'running']
    if not running:
        return {'active': False, 'tasks': []}
    tasks = [{'task_id': t.id, 'kind': t.kind, 'name': TASK_NAMES.get(t.kind, '任务'),
              'progress': t.progress, 'message': t.message} for t in running]
    return dict(tasks[-1], active=True, tasks=tasks)


@app.get('/api/admin/tidy/last')
async def api_admin_tidy_last():
    """最近一次整理的结果（管理页刷新后还能看到、还能撤销）。"""
    c = get_lib().conn
    try:
        r = c.execute('SELECT id, at, summary FROM tidy_runs ORDER BY id DESC LIMIT 1').fetchone()
    except Exception:
        r = None
    # AI 已经判断过多少、上次还剩多少在等
    ai = {'done': {}, 'pending': {}, 'at': None}
    try:
        for k, n in c.execute("SELECT substr(k,1,instr(k,':')-1), COUNT(*) FROM tidy_ai_cache WHERE k LIKE '%:%' GROUP BY 1"):
            ai['done'][{'parse': '解析', 'alias': '别名', 'title': '书名', 'newauth': '作者名', 'glued': '书名里的作者'}.get(k, k)] = n
        last = c.execute("SELECT v FROM tidy_ai_cache WHERE k='__last__'").fetchone()
        if last:
            lj = json.loads(last[0]); ai['pending'] = lj.get('pending') or {}; ai['at'] = lj.get('at'); ai['was_ai'] = lj.get('ai')
    except Exception:
        pass
    if not r:
        return {'run': None, 'ai': ai}
    s = json.loads(r['summary'] or '{}')
    left = c.execute('SELECT COUNT(*) FROM tidy_journal WHERE run_id=? AND undone=0', (r['id'],)).fetchone()[0]
    return {'run': dict(s, run_id=r['id'], at=r['at'], left=left), 'ai': ai}


@app.post('/api/admin/open-folder')
async def api_admin_open_folder(request: Request):
    """在资源管理器里打开书库下的某个目录（隔离区 / 书库）。只认固定的几个名字，不接受任意路径。"""
    body = await request.json()
    lib = get_lib()
    target = {'quarantine': Path(lib.root) / '_quarantine', 'library': Path(lib.root), 'books': lib.books_dir}.get(body.get('which'))
    if not target:
        raise HTTPException(400, 'unknown folder')
    target.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == 'win32':
            os.startfile(str(target))
        elif sys.platform == 'darwin':
            subprocess.Popen(['open', str(target)])
        else:
            subprocess.Popen(['xdg-open', str(target)])
    except Exception as e:
        return {'ok': False, 'error': str(e), 'path': str(target)}
    return {'ok': True, 'path': str(target)}


@app.get('/api/admin/tidy/changes')
async def api_admin_tidy_changes(run_id: int, field: str = 'author', offset: int = 0, limit: int = 50):
    """一次整理的改动，同样的「旧 → 新」合成一行。"""
    c = get_lib().conn
    field = 'title' if field == 'title' else 'author'
    total = c.execute('SELECT COUNT(*) FROM (SELECT 1 FROM tidy_journal WHERE run_id=? AND field=? GROUP BY old, new)',
                      (run_id, field)).fetchone()[0]
    rows = c.execute('''SELECT old, new, MAX(rule) AS rule, COUNT(*) AS n, SUM(undone) AS u
                        FROM tidy_journal WHERE run_id=? AND field=? GROUP BY old, new
                        ORDER BY n DESC, old LIMIT ? OFFSET ?''', (run_id, field, max(1, min(limit, 200)), max(0, offset))).fetchall()
    return {'total': total, 'rows': [{'old': r['old'], 'new': r['new'], 'rule': r['rule'], 'n': r['n'],
                                      'undone': r['u'] == r['n']} for r in rows]}


@app.post('/api/admin/tidy/undo')
async def api_admin_tidy_undo(request: Request):
    """撤销。改成后台任务（v4.8.18）：一万多条时原来在请求里做、30 秒超时。返回 task_id，前端轮询。
    body：run_id（某一次整理）；可选 field + old + new（其中一条）；或者 rule（所有整理里这一种规则的改动，如「AI 别名」）"""
    from mylib_admin import task_tidy_undo, TASK_MANAGER
    if any(t.status == 'running' and t.kind in ('tidy', 'tidy_undo') for t in TASK_MANAGER.tasks.values()):
        raise HTTPException(409, '整理或撤销正在运行')
    body = await request.json()
    run_id = body.get('run_id')
    rule = body.get('rule')
    if not run_id and not rule:
        raise HTTPException(400, 'missing run_id')
    task = TASK_MANAGER.create('tidy_undo')
    TASK_MANAGER.run_async(task, task_tidy_undo, get_lib().root, int(run_id) if run_id else None,
                           body.get('field'), body.get('old'), body.get('new'), rule)
    _STATS_CACHE['data'] = None
    return {'task_id': task.id}

@app.post('/api/admin/task/{task_id}/cancel')
async def api_admin_cancel_task(task_id: str):
    from mylib_admin import TASK_MANAGER
    task = TASK_MANAGER.get(task_id)
    if task:
        task.cancel()
    return {'ok': True}

@app.get('/api/admin/classify/estimate')
async def api_classify_estimate(scope: str = 'untagged', scope_value: str = None):
    """预估打标签成本"""
    from mylib_admin import estimate_classify_cost
    lib = get_lib()
    return estimate_classify_cost(lib.root, scope, scope_value)

@app.get('/api/admin/authors')
async def api_admin_authors(limit: int = 50):
    """作者列表（按书数排序，供打标签选范围）"""
    lib = get_lib()
    rows = lib.conn.execute(
        '''SELECT author, COUNT(*) AS n FROM books WHERE author IS NOT NULL AND author != ""
           GROUP BY author ORDER BY n DESC LIMIT ?''', (limit,)).fetchall()
    return {'authors': [{'name': r['author'], 'count': r['n']} for r in rows]}

# ── 拖放上传入库 ─────────────────────────────────────────────────────────────
