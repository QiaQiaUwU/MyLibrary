#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
author_from_content.py — 按正文找回/合并作者
=============================================
很多同一作者的书用了不同笔名入库，单看书名/作者名看不出是同一个人，
但正文开头往往带着作者的"身份标记"：微博@、lofter、by XX、作者：XX、首发平台 ID。
本工具扫每本书正文开头，抽取这些标记，把"标记相同但作者名不一致"的书聚成一类，
建议归一到同一个作者（最稳的"按正文判断同一作者再合并"）。

预览优先：只给建议，执行合并由调用方在备份后进行。
"""
import re
import os
import concurrent.futures as _cf
from pathlib import Path

# 正文开头里常见的作者身份标记（按可靠性从高到低）
# v4.7.1：加了"笔名/原作者"和几个同人圈常见平台 ID 前缀（晋江/AO3/豆瓣/知乎/半次元）——
# 这些同样是"标签+冒号+名字"的显式结构，跟原有几条同一个可靠性级别，不是放宽成模糊猜测。
# 只放宽"能不能提取到标记"这一步，不动下面"标记相同但作者名不一致才算一簇"的判定逻辑，
# 也不动合并逻辑；提取多了顶多是预览里多几条建议，仍然要走 admin 面板"预览→确认→执行"
# 那一步用户自己看过才会真的改库，不会因为提取更宽就变得更容易合并错。
HANDLE_PATTERNS = [
    # v4.7.1 修复：下面这两条以前分隔符组用的是 `*`（允许零个字符），导致"微博超话""lofter平台
    # 兴起的故事"这类跟身份标记毫无关系的正常提及也被当成标记误抓（"微博超话"会抓出"超话"）。
    # 改成 `+`（至少要有一个冒号/空格/@ 分隔符），"微博：@晚风入林""微博 晚风入林"这些真实
    # 写法照样能命中，只是不再允许关键字后面直接不带任何分隔符就贴着抓词。
    re.compile(r'微博[：:\s]+[@＠]?\s*([\u4e00-\u9fa5A-Za-z0-9_]{2,16})'),
    re.compile(r'(?:lofter|LOFTER|Lofter|老福特)[：:\s@＠]+([\u4e00-\u9fa5A-Za-z0-9_]{2,16})'),
    re.compile(r'(?:作者|著者|原作者|笔名|文by|文By)[：:\s]+([\u4e00-\u9fa5A-Za-z0-9_]{2,12})'),
    re.compile(r'\bby[\s:：]+([\u4e00-\u9fa5A-Za-z0-9_]{2,16})', re.I),
    re.compile(r'(?:晋江|晋江ID|AO3|ao3|豆瓣|知乎|半次元)[：:]\s*[@＠]?\s*([\u4e00-\u9fa5A-Za-z0-9_]{2,16})'),
    re.compile(r'[@＠]\s*([\u4e00-\u9fa5A-Za-z0-9_]{2,16})'),
]

# 这些不是作者标记，提取到一律丢弃
BAD = {'作者', '著者', '晋江', 'lofter', '微博', '老福特', '正文', '简介', '文案', '番外',
       '完结', '连载', 'cp', 'CP', '论坛', '首发', '次发', '废文', 'by', 'BY',
       '原创', '同人', '现代', '古代', '主页', '更新', '存稿', '专栏',
       '原作者', '笔名', '晋江id', 'ao3', '豆瓣', '知乎', '半次元'}


def extract_handles(text, limit=4000):
    """从正文开头 limit 字里抽取作者身份标记，返回去重集合（保留原大小写）。"""
    head = (text or '')[:limit]
    found = set()
    for pat in HANDLE_PATTERNS:
        for m in pat.findall(head):
            h = m.strip().strip('_-—·')
            if 2 <= len(h) <= 16 and h not in BAD and h.lower() not in BAD:
                found.add(h)
    return found


def _read_head(filepath: Path, max_bytes=200_000):
    """多编码读取正文开头一段（只为找作者标记，读前 max_bytes 即可）。"""
    try:
        with open(filepath, 'rb') as f:
            raw = f.read(max_bytes)
    except Exception:
        return ''
    for enc in ('utf-8', 'gbk', 'gb18030', 'big5', 'utf-16'):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode('utf-8', errors='ignore')


_ANON = {'佚名', '匿名', '未知', '无名', '未知作者', '', None}

# v4.7.4：同一身份标记下，关联的"已有作者名"数量超过这个数就当作疑似假标记（盗版站
# 广告/水印文字撞上提取正则），整组丢弃、不建议合并。见 find_clusters 里的说明。
MAX_DISTINCT_AUTHORS_PER_HANDLE = 8


def _scan_one_book(args):
    """单本书的读取+抽取，跑在线程池里；纯函数、不碰共享状态，方便并发调用。"""
    r, root, max_bytes = args
    rel = r['file_path'] if not isinstance(r, tuple) else r[3]
    author = (r['author'] or '佚名')
    title = r['title'] or ''
    fp = Path(root) / rel
    if not fp.exists():
        return (r['id'], title, author, frozenset())
    text = _read_head(fp, max_bytes)
    if not text:
        return (r['id'], title, author, frozenset())
    return (r['id'], title, author, frozenset(extract_handles(text)))


def find_clusters(conn, root, max_bytes=200_000, on_progress=None, max_workers=None):
    """
    扫全库正文开头，按身份标记聚类。
    v4.6：13 万本顺序扫一遍要跑几分钟——这一步本质是"打开文件、读几百 KB"，
    瓶颈在磁盘/文件系统等待而不是 CPU，用线程池并发读（Python 的文件 I/O 会释放 GIL），
    等待时间互相重叠，墙钟时间明显缩短；聚类逻辑仍在主线程单线程做，天然无需加锁。
    返回 [{handle, suggested, books:[{id,title,author}]}]，保留两类簇：
    ①同一标记下作者名不止一种（疑似笔名分裂，归一到其中的真实姓名）；
    ②同一标记下全部都是佚名/空作者（v4.7.2 新增，归一到标记本身——没有更好的信号可用）。
    """
    from collections import Counter
    rows = conn.execute("SELECT id, title, author, file_path FROM books").fetchall()
    total = len(rows)
    handle_books = {}
    workers = max_workers or min(32, (os.cpu_count() or 4) * 4)
    done = 0
    with _cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for bid, title, author, handles in ex.map(_scan_one_book, ((r, root, max_bytes) for r in rows)):
            done += 1
            if on_progress and (done % 200 == 0 or done == total):
                on_progress(done, total)
            for h in handles:
                handle_books.setdefault(h.lower(), {'disp': h, 'books': []})['books'].append(
                    {'id': bid, 'title': title, 'author': author})

    clusters = []
    for key, v in handle_books.items():
        books = v['books']
        if len(books) < 2:
            continue
        authors = {b['author'] for b in books}
        # v4.7.4：新增污染防护。真实身份标记（微博/lofter/晋江/AO3 这些 ID）正常只会
        # 对应一个人的几个笔名变体，撑死几个；如果一个"标记"下面挂着几十个互不相关的
        # 已有作者名，大概率是盗版站到处重复的广告/水印文字（比如"关注公众号XX领资源"
        # 这类每本书都会被塞一份的内容）凑巧撞上了提取正则，不是真的身份标记——这种
        # 假标记如果被拿去"归一"，会把几十个不相关作者的书全部错误合并成一个人，是这个
        # 工具目前最大的安全隐患。这里加一道硬顶：同一标记下不同作者名超过这个数就整组
        # 丢弃，不放进建议列表（宁可漏掉一些真实的多笔名归并，也不能把不相关的书合并错）。
        if len(authors) > MAX_DISTINCT_AUTHORS_PER_HANDLE:
            continue
        # v4.7.2：以前"作者取值只有一种就整组跳过"，对"作者名已经一致、没什么好改"的情况是对的，
        # 但顺带把"这些书全部都是佚名/空作者，只是彼此还没被归一"的情况也一起跳过了——这类书
        # 全库有六万多本，是"元作者分不出来"的大头。这里把这两种"只有一种取值"的情况拆开：
        # 唯一取值是真实姓名（不在 _ANON 里）才真的跳过；唯一取值是佚名/空，则继续往下走当
        # "全部待归一"处理——这时候没有任何"已确认的真实姓名"可以对照，标记本身（微博/lofter/
        # 晋江/AO3 这些 ID）就是眼下能找到的最好线索，下面的归一名选择逻辑本来就会在找不到
        # 真实姓名时退回标记本身，不用额外改。
        if len(authors) < 2:
            only = next(iter(authors))
            if only not in _ANON:
                continue  # 作者名已经一致，不用动
        # 选归一名：①作者名里有正好等于这个标记的（标记常就是主笔名）→ 用它；
        #          ②否则用出现最多的非佚名作者名；③都没有就用标记本身
        match = next((b['author'] for b in books if b['author'].lower() == key), None)
        if match:
            suggested = match
        else:
            cnt = Counter(b['author'] for b in books if b['author'] not in _ANON)
            suggested = cnt.most_common(1)[0][0] if cnt else v['disp']
        clusters.append({'handle': v['disp'], 'suggested': suggested, 'books': books})
    # 簇大的排前面
    clusters.sort(key=lambda c: -len(c['books']))
    return clusters


def apply_clusters(conn, clusters):
    """把每个簇里的书的作者改成该簇的 suggested。返回改动条数。"""
    n = 0
    for c in clusters:
        target = c['suggested']
        for b in c['books']:
            if b['author'] != target:
                conn.execute('UPDATE books SET author=? WHERE id=?', (target, b['id']))
                n += 1
    conn.commit()
    return n


if __name__ == '__main__':
    import sys, sqlite3
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path('.')
    conn = sqlite3.connect(str(root / 'library.db'))
    conn.row_factory = sqlite3.Row
    cl = find_clusters(conn, root)
    print(f'发现 {len(cl)} 个疑似同一作者(不同笔名)的簇：')
    for c in cl[:20]:
        print(f"  [{c['handle']}] → {c['suggested']}：" +
              '、'.join(f"{b['author']}《{b['title'][:12]}》" for b in c['books'][:4]))
