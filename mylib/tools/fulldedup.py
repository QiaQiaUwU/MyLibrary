# -*- coding: utf-8 -*-
r"""
fulldedup.py — 全库按正文互相比对的去重（v4.9.0）
================================================

为什么重写
----------
v4.8.31 的去重会把电脑拖死，原因有三个，叠在一起：
  1. 先按「作者 + 书名」分组再核对。书名规范化以后变成空串的（「【完结】某书」「全本某书」「VIP…」都会被
     _norm_title 削成 ''），同一作者名下这些书全被并成一个大组——几十上百本互不相干的书。
  2. 组内核对时，每本书的整本正文读进来以后一直留在内存里，直到这一组比完；而且组内两两比，
     比一次要在几 MB 的字符串里整串扫好几遍。大组 = 几 GB 内存 + 平方级的整串扫描。
  3. v4.8.31 把「一次最多读多少本」的上限去掉了（10**9），扫描开头还会把十几万条历史记录再复核一遍。
     一次扫描要连续读几十上百 GB，磁盘、内存、杀毒软件一起被占满。

新的做法
--------
不再按书名分组，而是**每本书和全库每本书按正文比**，同时内存有上限：
  ① 建索引（只做一次，之后只补新书 / 改过的书）：每本 txt 读一次、规范化（去空白、标点、章节标题行、
     广告行，全角半角统一），从正文里按「内容定位」取样一批 24 字片段的指纹（同样的一段话，不管在哪本书、
     在第几个字，取到的指纹都一样），存进书库目录下单独的 _dedup_index.db。读完一本就丢掉，同一时刻内存里
     只有一本书。
  ② 找候选：拿每本书的指纹去索引里查「谁也有这些片段」。只有真共享大段内容的书才会成为候选——
     书名、作者、文件名完全不一样也能找到（改名的、佚名的、合集里的）。
  ③ 核对：候选对先用指纹粗筛（短的那本 85% 以上的指纹在长的那本里、而且没有连续一大段对不上），
     再读两本正文逐段核对：短本每隔 100 字取一段，按顺序在长本里找；对不上的只允许零星几处
     （网站在段落里插的水印），连续两处对不上（≈ 短本有两百字以上长本没有）、结尾对不上，都算
     「短本有长本没有的内容」→ 两本都留。
     读过的正文放在一个有上限的缓存里（默认 4800 万字），核对结果按文件记住，书没变下次不再读。
  ④ 挑保留版：全库按「规范化后正文长短」从长到短排，依次看每一本：它整本在某本已经留下的书里 → 清；
     不在任何一本里 → 留下。所以留下来的都是「谁也不包含它」的版本，清掉的每一本都直接核对过。
  ⑤ 清理隔离区：隔离区里每个文件也按正文去索引里找，确认「整本内容在书库某本还在的书里」才删；
     库里找不到的列出来，可以一键找回入库。不再依赖历史记录对不对得上。

单独运行（建议先关掉书房软件）:
  python mylib/tools/fulldedup.py F:\MyLibrary scan             # 只扫描，出报告
  python mylib/tools/fulldedup.py F:\MyLibrary apply            # 扫描并去重（重复文件挪进隔离区）
  python mylib/tools/fulldedup.py F:\MyLibrary purge            # 统计隔离区里哪些能放心删
  python mylib/tools/fulldedup.py F:\MyLibrary purge --apply    # 真删
  python mylib/tools/fulldedup.py F:\MyLibrary restore          # 隔离区里库里没有的内容找回入库
"""
import os
import re
import sys
import time
import zlib
import sqlite3
import hashlib
from array import array
from pathlib import Path
from collections import OrderedDict, defaultdict
from datetime import datetime

SCHEME = 'fulldedup-v1'           # 取指纹的规则改了就换名字：旧索引作废重建
INDEX_NAME = '_dedup_index.db'

K = 24                            # 指纹片段长度（规范化后的字数）
KEEP_MASK = 31                    # 取样到的片段里只存 1/32
READ_CAP = 16 * 1024 * 1024       # 单本最多读 16MB（超过的只比前 16MB）
TEXT_CACHE_CHARS = 48_000_000     # 核对时正文缓存上限（字数），约 100~200MB 内存
READ_MB_PER_S = 60                # 读盘限速：给前台留出磁盘
MAX_DF = 80                       # 一个片段出现在超过这么多本书里：多半是网站声明，不拿来找候选
N_ANCHORS = 32                    # 每本书拿多少个指纹去找候选
SMALL_FP = 6                      # 指纹少于这么多（很短的书）：另外按同名同作者找候选
MIN_TEXT = 400                    # 规范化后不到这么多字：按「小文件」核对
SHELL = 40                        # 规范化后不到这么多字：没有正文（空壳）

_HERE = Path(__file__).resolve().parent
for _sub in ('core', 'server', 'tools', 'utils'):
    _p = str(_HERE.parent / _sub)
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 最常用的几百个字不拿来定位：它们太密，会让取样疏密不均（「的」一个字就占正文 4%）
_COMMON = set(
    '的一是不了人我在有他这中大来上个国到说们为子和你地出道也时年得就那要下以生会自着去之过家学对可她里后小么心多天'
    '而能好都然没日于起还发成事只作当想看文无开手十用主行方又如前所本见经头面公同三已老从动两长知民样现分将外但身些'
    '与高意进把法此实回二理美点月明其种声全工己话儿者向情部正名定女问力机给等几很业最间新什打便位因重被走电四第门相'
    '次东政海口使教西再平真听世气信北少关并内加化由却代军产入先山五太水万市眼体别处总才场师书比住员九笑性通目华报立'
    '马命张活难神数件安表原车白应路期叫死常提感金何更反合放做系计或司利受光王果亲界及今京务制解各任至清物台象记边共'
    '风战干接它许八特觉望直服毛林题建南度统色字请交爱让认算论百吃义科怎元社术结六功指思非流每青管夫连远资队跟带花快'
    '条院变联言权往展该领传近留红治决周保达办运武半候七必城父强步完革深区即求品士转量空甚众技轻程告江语英基派满式李'
    '息写呢识极令黄德收脸钱党倒未持取设始版双历越史商千片容研像找友孩站广改议形委早房音火际则首单据导影失拿网香似斯'
    '专石若兵弟谁校读志飞观争究包组造落视济喜离虽坏兴切团欢尔推医吗吧啊呀哦嗯哪您俺咱么着过给让被把从向往'
    '他她它们这那哪谁什怎么样里外上下左右前后东西南北中间旁边身边心里眼里手里脸上头上身上地上天上嘴里'
    '看着听着说着笑着走着站着坐着躺着想着望着拿着抱着拉着推着叫着喊着哭着'
)
_ANCHOR_CHARS = [c for c in map(chr, list(range(0x4E00, 0xA000)) + list(range(0x3400, 0x4DC0)))
                 if c not in _COMMON and zlib.crc32(c.encode('utf-8')) % 8 == 0] + list('jkqxzJKQXZ')
_ANCHOR_RE = re.compile('[' + ''.join(re.escape(c) for c in _ANCHOR_CHARS) + ']')


# ============================================================
# 读正文 / 取指纹 / 核对
# ============================================================
def _decode(raw: bytes) -> str:
    if raw.startswith(b'\xef\xbb\xbf'):
        raw = raw[3:]
    elif raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return raw.decode('utf-16', errors='ignore')
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as e:
        if e.start >= len(raw) - 4:              # 只是读到上限时截断在一个字中间
            return raw[:e.start].decode('utf-8', errors='ignore')
    for enc in ('gb18030', 'big5'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError as e:
            if e.start >= len(raw) - 2:
                return raw[:e.start].decode(enc, errors='ignore')
    return raw.decode('utf-8', errors='ignore')


def read_norm(path) -> str:
    """整本读进来、规范化（和旧版核对用的同一套规则：去章节标题行、广告行，NFKC，去空白和标点）"""
    from mylib_admin import _norm_text
    try:
        with open(path, 'rb') as f:
            raw = f.read(READ_CAP)
    except Exception:
        return None                  # 读不了（被占用、没权限）：和「没有正文」区分开
    if not raw:
        return ''
    try:
        return _norm_text(_decode(raw))
    except Exception:
        return None


def fingerprints(text: str) -> list:
    """按内容定位取样：在「定位字」出现的地方取后面 24 个字做指纹，再按哈希只留 1/32。
    同一段话在任何一本书、任何位置取到的指纹都一样。返回按出现顺序排、去重后的 64 位整数"""
    out, seen = [], set()
    crc, adler = zlib.crc32, zlib.adler32
    n = len(text)
    for m in _ANCHOR_RE.finditer(text):
        p = m.start()
        if p + K > n:
            break
        b = text[p:p + K].encode('utf-8')
        c = crc(b)
        if c & KEEP_MASK:
            continue
        fp = ((adler(b) & 0x7FFFFFFF) << 32) | c
        if fp not in seen:
            seen.add(fp)
            out.append(fp)
    return out


def pack(fps) -> bytes:
    return array('q', fps).tobytes()


def unpack(blob) -> list:
    a = array('q')
    if blob:
        a.frombytes(blob)
    return a.tolist()


GAP_MAX = 12          # 一处差异最多容忍几个字（错别字、屏蔽字、夹在段落里的短水印）
CHECK_VER = 'tile3'   # 核对算法版本：只有「清 / 不清」的判断规则改了才换，旧结论作废重算
# v4.9.5 判断规则相同、只是说明文字不同的旧版本：结论照样用，不重新读正文。
# v4.9.4 只给「对不上」的说明加了原文片段就把 tile2 → tile3，结果全库所有候选对的正文又整本重读一遍核对，
# 判断结果却一个都没变——升级一次就把电脑拖卡几个小时。以后只改说明文字时不要换 CHECK_VER，往这里加
CHECK_COMPAT = ('tile2',)


def _seq_find(b: str, s: str, pos: int) -> int:
    """在 b 里找 s：先顺着上次的位置往后找，找不到再从头找（章节挪过位置）"""
    k = b.find(s, pos)
    return k if k >= 0 else b.find(s)


def contains(a: str, b: str):
    """短的 a 是不是整本都在长的 b 里。返回 (结论, 说明)。

    v4.9.3 逐字全覆盖：a 从头到尾切成首尾相接的 24 字小段，每一段都要在 b 里找到，一个字都不跳过。
    （v4.9.1 是每隔 100 字抽 24 字，中间 76 字从没比过：短本多出一句二三十字的独有内容照样判「包含」）
    某段找不到时，往后挪着找下一处能对上的位置，再把这一处前后能对上的字扣掉，
    剩下的才是 a 有、b 没有的字：
      · 一处超过 12 个字（大约半句话）→ a 有 b 没有的内容，两本都留
      · 合计超过全书 0.05%（且超过 24 字）→ 零星差异太多，两本都留
      · 只允许零星几个字的差异（错别字、屏蔽字、段落里的短水印），并把这几处原文写进说明"""
    na, nb = len(a), len(b)
    if not na or not nb:
        return False, '读不了'
    if na > nb * 1.02:
        return False, '更长'
    if a == b:
        return True, '内容相同'
    if na < MIN_TEXT:
        pieces = [a[i:i + 40] for i in range(0, max(1, na - 39), 40)] + [a[-40:]]
        ok = all(p in b for p in pieces)
        return ok, '小文件' if ok else '内容不同'
    W = 24
    limit = max(W, int(na * 0.0005))
    i, pos, lost, diffs = 0, 0, 0, []
    while i < na:
        s = a[i:i + W] if i + W <= na else a[na - W:]
        k = _seq_find(b, s, pos)
        if k >= 0:
            pos = k + W
            i += W
            continue
        # 这一段对不上：往后挪，找下一处能对上的地方
        k, d = -1, 0
        for d in range(1, W + GAP_MAX + 1):
            if i + d + W > na:
                break
            k = _seq_find(b, a[i + d:i + d + W], pos)
            if k >= 0:
                break
        if k < 0:
            what = '结尾对不上' if na - i < W + GAP_MAX + W else '有一段对不上'
            return False, f'{what}：“{a[i:i + 18]}”'
        # a[i:i+d] 里，开头能接着 b[pos:] 的、结尾能接上 b[:k] 的，都不算差异
        seg = a[i:i + d]
        p = 0
        while p < len(seg) and pos + p < nb and seg[p] == b[pos + p]:
            p += 1
        q = 0
        while q < len(seg) - p and k - 1 - q >= 0 and seg[len(seg) - 1 - q] == b[k - 1 - q]:
            q += 1
        core = seg[p:len(seg) - q]
        if len(core) > GAP_MAX:
            return False, f'有一段对不上：“{core[:18]}”'
        lost += len(core)
        if lost > limit:
            return False, '对不上的太多'
        if core:
            diffs.append(core)
        pos = k + W
        i += d + W
    if not diffs:
        return True, '内容包含'
    show = '、'.join(f'“{x}”' for x in diffs[:2]) + ('…' if len(diffs) > 2 else '')
    return True, f'内容包含（{len(diffs)} 处差异 {lost} 字：{show}）'


# v4.9.9 同一部书的不同版本:两本各有一点对方没有的内容时,看「独有的」是不是只是作者的话、感谢名单、
# 打赏投喂、求收藏、网站水印这类。是的话就是同一本的两个版本,留正文更全的那本;
# 有真正的正文(哪怕是一章番外)就两本都留。只比内容,不看章节数(章节数常常分不出来,名单也会被当成章节)
VERSION_VER = 'V1'
_JUNK_RE = re.compile('感谢|谢谢|打赏|投喂|营养液|地雷|霸王票|火箭炮|手榴弹|浅水炸弹|深水鱼雷|灌溉|作者有话|作者的话|求收藏|求评论|求点赞|'
                      '求推荐|求月票|月票|推荐票|收藏|评论|点赞|关注|微博|公众号|首发|手打|下载|整理|本书来自|更多精彩|最新章节|'
                      '晋江|起点|番茄|长佩|废文|随缘|书香|附录|名单|小天使|宝贝们|读者|订阅|请假|更新|存稿|加更')
REAL_MAX = 120          # 独有的「正文」不超过这么多字(也不超过全书 0.1%)才算同一本的另一版本(错别字、改字)


def uniq_real(a: str, b: str, limit: int):
    """a 里 b 没有的内容:返回 (正文字数, 杂项字数, 正文样例)。正文超过 limit 就提前停(只需要知道「超了」)"""
    W = 24
    na = len(a)
    regions, i, pos, start = [], 0, 0, -1
    while i < na:
        s = a[i:i + W] if i + W <= na else a[na - W:]
        k = _seq_find(b, s, pos)
        if k >= 0:
            pos = k + W
            if start >= 0:
                regions.append((start, i)); start = -1
        elif start < 0:
            start = i
        i += W
        if start >= 0 and i - start > limit * 3 and not _JUNK_RE.search(a[max(0, start - 60):i]):
            regions.append((start, i))
            return limit + 1, 0, a[start:start + 18]
    if start >= 0:
        regions.append((start, na))
    real = junk = 0
    sample = ''
    for s0, s1 in regions:
        seg = a[max(0, s0 - 60):min(na, s1 + 60)]          # 前后多看一点:名单前面常有「感谢」两个字
        if _JUNK_RE.search(seg) or s1 - s0 <= GAP_MAX:
            junk += s1 - s0
        else:
            real += s1 - s0
            if not sample:
                sample = a[s0:s0 + 18]
            if real > limit:
                break
    return real, junk, sample


def fp_prefilter(fa: list, fb_set: set) -> bool:
    """指纹粗筛：a 的指纹 85% 以上在 b 里，而且没有连续 4 个以上对不上（≈ 一段几千字 b 里没有）"""
    if len(fa) < 8:
        return True
    hit, run, worst = 0, 0, 0
    for x in fa:
        if x in fb_set:
            hit += 1
            run = 0
        else:
            run += 1
            worst = max(worst, run)
    return hit >= 0.85 * len(fa) and worst <= 3


# ============================================================
# 索引库
# ============================================================
class Index:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / INDEX_NAME
        self.conn = sqlite3.connect(str(self.path), timeout=60)
        c = self.conn
        c.execute('PRAGMA journal_mode = WAL')
        c.execute('PRAGMA synchronous = NORMAL')
        c.execute('PRAGMA cache_size = -64000')
        c.execute('CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)')
        r = c.execute("SELECT v FROM meta WHERE k='scheme'").fetchone()
        if not r or r[0] != SCHEME:
            for t in ('doc', 'inv', 'verdict', 'qdoc'):
                c.execute(f'DROP TABLE IF EXISTS {t}')
            c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('scheme', ?)", (SCHEME,))
        c.execute('CREATE TABLE IF NOT EXISTS doc (book_id INTEGER PRIMARY KEY, ident TEXT, nchars INTEGER, fps BLOB)')
        c.execute('CREATE TABLE IF NOT EXISTS inv (fp INTEGER, book_id INTEGER, PRIMARY KEY (fp, book_id)) WITHOUT ROWID')
        c.execute('CREATE TABLE IF NOT EXISTS verdict (a TEXT, b TEXT, v TEXT, PRIMARY KEY (a, b)) WITHOUT ROWID')
        c.execute('CREATE TABLE IF NOT EXISTS qdoc (path TEXT PRIMARY KEY, sig TEXT, verdict TEXT, into_id INTEGER, '
                  'into_ident TEXT, size INTEGER)')
        # v4.9.5 隔离区的核对结论也记上核对算法版本。原来没记：v4.9.3 把核对从抽样改成逐字以后，
        # 隔离区里早先按抽样判「可以删」的文件，只要文件和书库那本没变，照样直接用旧结论删掉（不进回收站）。
        # 旧的行 ver 为空 → 判「可以删」的一律按新规则重核一遍
        if 'ver' not in {r[1] for r in c.execute('PRAGMA table_info(qdoc)')}:
            c.execute('ALTER TABLE qdoc ADD COLUMN ver TEXT')
        # v4.9.2 取指纹时先往这两张表末尾追加（顺序写，几乎不花磁盘），读完一轮再一次性按顺序并进 inv。
        # 原来每读 200 本就往 inv 这棵大 B 树里乱序插几十万行：B 树每一页都被改到，每次提交都要把整个 inv
        # 重写一遍（实测 inv 有多大，200 本书就写多少：写放大 40 倍还在涨）。十万本书读下来要写一两 TB，
        # 磁盘连着几天满负荷，越跑越慢——「跑好几天」「电脑跑死」主要是这个
        c.execute('CREATE TABLE IF NOT EXISTS inv_stage (fp INTEGER, book_id INTEGER)')
        c.execute('CREATE TABLE IF NOT EXISTS inv_drop (fp INTEGER, book_id INTEGER)')
        c.execute('PRAGMA journal_size_limit = 67108864')     # 大事务做完，-wal 文件缩回 64MB，不一直占着几个 GB
        try:
            # 并索引时排序的临时文件放书库所在的盘，不放 C 盘（C 盘快满时系统虚拟内存没地方涨，会卡到黑屏）
            c.execute("PRAGMA temp_store_directory = '%s'" % str(self.root).replace("'", "''"))
        except Exception:
            pass
        c.commit()

    def close(self):
        try:
            self.conn.commit()
            self.conn.close()
        except Exception:
            pass

    def fps_of(self, book_id) -> list:
        r = self.conn.execute('SELECT fps FROM doc WHERE book_id=?', (book_id,)).fetchone()
        return unpack(r[0]) if r else []

    def books_with(self, fp) -> list:
        return [r[0] for r in self.conn.execute('SELECT book_id FROM inv WHERE fp=? LIMIT ?', (fp, MAX_DF + 1))]

    def candidates(self, fps: list, exclude=None) -> dict:
        """拿这批指纹（均匀挑 N_ANCHORS 个）去查谁也有：{book_id: 命中几个}，以及实际用了几个"""
        if not fps:
            return {}, 0
        if len(fps) > N_ANCHORS:
            step = (len(fps) - 1) / (N_ANCHORS - 1)
            pick = [fps[round(i * step)] for i in range(N_ANCHORS)]
        else:
            pick = fps
        cnt, used = defaultdict(int), 0
        for fp in pick:
            ids = self.books_with(fp)
            if len(ids) > MAX_DF:
                continue
            used += 1
            for b in ids:
                if b != exclude:
                    cnt[b] += 1
        return cnt, used

    MERGE_CHUNK = 30_000_000          # 一次并进 inv 的行数（约 1.5 万本书）：排序临时文件几百 MB，断了只重做这一块

    def pending(self):
        c = self.conn
        return (c.execute('SELECT COUNT(*) FROM inv_drop').fetchone()[0],
                c.execute('SELECT COUNT(*) FROM inv_stage').fetchone()[0])

    def merge_pending(self, task=None, pct=None):
        """把暂存的指纹按顺序并进 inv：先删旧的（改过、不在了的书），再插新的。
        每块一个事务、和「从暂存表里删掉这一块」一起提交：断电、死机、点停止，下次从剩下的接着并，不会重复也不会漏。
        删和插都按 (fp, book_id) 排好序做，B 树从头到尾顺着走一遍，每页只改一次"""
        c = self.conn
        n_drop, n_stage = self.pending()
        if not n_drop and not n_stage:
            return True
        total, done = n_drop + n_stage, 0
        for table, sql in (('inv_drop', 'DELETE FROM inv WHERE fp=? AND book_id=?'),
                           ('inv_stage', 'INSERT OR IGNORE INTO inv(fp, book_id) VALUES(?, ?)')):
            # 删完旧的才插新的：一本书改过以后新旧指纹可能有重的，顺序反了会把新的删掉
            while True:
                if task is not None and task.is_cancelled():
                    return False
                lo = c.execute(f'SELECT MIN(rowid) FROM {table}').fetchone()[0]
                if lo is None:
                    break
                hi = lo + self.MERGE_CHUNK - 1
                if task is not None:
                    task.set_progress(pct if pct is not None else 0,
                                      f'整理指纹索引 {done:,}/{total:,} 行（按顺序一次写进去，比边读边写省几十倍磁盘）')
                cur = c.execute(f'SELECT fp, book_id FROM {table} WHERE rowid BETWEEN ? AND ? ORDER BY fp, book_id',
                                (lo, hi))
                while True:
                    rows = cur.fetchmany(200_000)
                    if not rows:
                        break
                    c.executemany(sql, rows)
                    done += len(rows)
                c.execute(f'DELETE FROM {table} WHERE rowid BETWEEN ? AND ?', (lo, hi))
                c.commit()
                try:
                    c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                except Exception:
                    pass
        return True

    def verdict(self, a, b):
        """上次的核对结论。只认当前算法版本算出来的（v4.9.3 起：旧的抽样核对结论一律作废重算）"""
        r = self.conn.execute('SELECT v FROM verdict WHERE a=? AND b=?', (a, b)).fetchone()
        if not r:
            return None
        ver, _, v = r[0].partition('#')
        if ver == CHECK_VER or ver in CHECK_COMPAT:
            return v
        return None

    def set_verdict(self, a, b, v):
        self.conn.execute('INSERT OR REPLACE INTO verdict(a, b, v) VALUES(?, ?, ?)', (a, b, f'{CHECK_VER}#{v}'))


class _Throttle:
    """读盘限速 + 定时让出：每读够一段就歇一下，前台程序照常用磁盘"""

    def __init__(self, mb_per_s=READ_MB_PER_S):
        self.rate = max(1, mb_per_s) * 1024 * 1024
        self.t0 = time.time()
        self.bytes = 0

    def read(self, n):
        self.bytes += n
        need = self.bytes / self.rate - (time.time() - self.t0)
        if need > 0.05:
            time.sleep(min(need, 2.0))
        if time.time() - self.t0 > 30:          # 每 30 秒重新计
            self.t0, self.bytes = time.time(), 0


class TextCache:
    """核对用的正文缓存：按字数封顶，最久没用的先丢"""

    def __init__(self, throttle, limit=TEXT_CACHE_CHARS):
        self.d = OrderedDict()
        self.size = 0
        self.limit = limit
        self.throttle = throttle
        self.reads = 0

    def get(self, key, path):
        t = self.d.get(key)
        if t is not None:
            self.d.move_to_end(key)
            return t
        try:
            self.throttle.read(os.path.getsize(path))
        except OSError:
            pass
        t = read_norm(path) or ''
        self.reads += 1
        self.d[key] = t
        self.size += len(t)
        while self.size > self.limit and len(self.d) > 1:
            _, old = self.d.popitem(last=False)
            self.size -= len(old)
        return t


def _ident(b, st) -> str:
    """认一本书的文件：大小 + 修改时间 + 内容哈希（或路径）。文件换了，指纹、核对结果都作废重算"""
    return f"{st.st_size}:{st.st_mtime_ns}:{b.get('raw_hash') or b.get('file_path')}"


_BOOK_COLS = ('id, title, author, file_path, file_size, file_ext, word_count, raw_hash, content_hash, '
              'quality_score, is_favorite, is_read, chapter_count, extra_count')


def _load_books(root):
    from mylib_admin import _lib_conn
    conn = _lib_conn(Path(root) / 'library.db', row=True)
    have = {r[1] for r in conn.execute('PRAGMA table_info(books)')}
    cols = ', '.join(c if c in have else f'NULL AS {c}' for c in [x.strip() for x in _BOOK_COLS.split(',')])
    rows = [dict(r) for r in conn.execute(f'SELECT {cols} FROM books')]
    conn.close()
    return rows


def _too_big(ident_or_size) -> bool:
    """文件大于 READ_CAP：只读了前一部分，不能判「整本都在另一本里」。ident 以「大小:」开头"""
    try:
        n = int(str(ident_or_size).split(':', 1)[0])
    except ValueError:
        return False
    return n > READ_CAP


def _is_txt(b):
    return str(b.get('file_path') or '').lower().endswith('.txt')


def _index_one(idx, root, b, ident):
    """读一本、取指纹，返回（规范化后字数，指纹）。正文用完就丢"""
    text = read_norm(Path(root) / b['file_path'])
    if text is None:
        return -1, []                # 读不了：不参与，下次再试
    n = len(text)
    fps = fingerprints(text) if text else []
    del text
    return n, fps


def build_index(task, root, idx: Index, books, throttle, p0=0, p1=60):
    """补索引：新书、改过的书读一遍取指纹；删掉的书从索引里拿掉。同一时刻内存里只有一本书。
    返回 {book_id: ident}（文件在的 txt）；中途停了返回 None（读过的都已存下）"""
    root = Path(root)
    old = {r[0]: r[1] for r in idx.conn.execute('SELECT book_id, ident FROM doc')}
    live, todo = {}, []
    for j, b in enumerate(books):
        if j % 2000 == 0:
            if task.is_cancelled():
                return None
            task.set_progress(p0, f'检查书库文件 {j:,}/{len(books):,}（看哪些是新书、改过的书）')
        if not _is_txt(b):
            continue
        try:
            st = (root / b['file_path']).stat()
        except Exception:
            continue
        ident = _ident(b, st)
        live[b['id']] = ident
        if old.get(b['id']) != ident:
            todo.append((b, ident, st.st_size))
    gone = [bid for bid in old if bid not in live]
    c = idx.conn
    for i, bid in enumerate(gone):
        # 不在 inv 里一条条删（乱序删和乱序插一样，整棵树都要重写）：记进 inv_drop，最后按顺序一次删
        c.executemany('INSERT INTO inv_drop(fp, book_id) VALUES(?, ?)', [(fp, bid) for fp in idx.fps_of(bid)])
        c.execute('DELETE FROM doc WHERE book_id=?', (bid,))
        if i % 500 == 499:
            c.commit()
    c.commit()
    n_live, n_have = len(live), len(live) - len(todo)
    total_mb = sum(x[2] for x in todo) / 1048576
    task.log(f'索引：书库 {n_live:,} 本 txt，已经取过指纹 {n_have:,} 本（上次读的都存着，不重读），'
             f'这次要新读 {len(todo):,} 本（约 {total_mb:,.0f} MB）' + (f'；{len(gone):,} 本已不在书库，从索引拿掉' if gone else ''))
    t0, done_mb = time.time(), 0.0
    pend_doc, pend_inv = [], []
    p_read = p0 + (p1 - p0) * 0.9           # 最后 10% 留给「整理指纹索引」

    def flush():
        # 书的记录和它的指纹在同一个事务里，断了也不会只写一半。指纹只追加到 inv_stage 末尾：顺序写，很快
        if pend_doc:
            c.executemany('INSERT INTO inv_stage(fp, book_id) VALUES(?, ?)', pend_inv)
            c.executemany('INSERT OR REPLACE INTO doc(book_id, ident, nchars, fps) VALUES(?, ?, ?, ?)', pend_doc)
            c.commit()
            pend_doc.clear()
            pend_inv.clear()
    for i, (b, ident, size) in enumerate(todo):
        if task.is_cancelled():
            flush()
            return None
        if i % 20 == 0:
            el = time.time() - t0
            eta = (total_mb - done_mb) / (done_mb / el) if done_mb > 1 and el > 5 else 0
            # 进度按全库算：重开接着读时从上次的位置往后走，不再从 0% 开始、看着像重跑
            task.set_progress(p0 + int((p_read - p0) * (n_have + i) / max(n_live, 1)),
                              f'读正文取指纹 {n_have + i:,}/{n_live:,}（这次 {i:,}/{len(todo):,}，'
                              f'{done_mb:,.0f}/{total_mb:,.0f} MB'
                              + (f'，约还要 {eta / 60:.0f} 分钟' if eta > 90 else '') + '）')
        throttle.read(size)
        done_mb += size / 1048576
        n, fps = _index_one(idx, root, b, ident)
        if b['id'] in old:
            pend_inv_old = [(fp, b['id']) for fp in idx.fps_of(b['id'])]
            if pend_inv_old:
                c.executemany('INSERT INTO inv_drop(fp, book_id) VALUES(?, ?)', pend_inv_old)
        pend_doc.append((b['id'], ident if n >= 0 else 'unreadable', n, pack(fps)))
        pend_inv.extend((fp, b['id']) for fp in fps)
        if len(pend_doc) >= 200 or len(pend_inv) >= 200_000:
            flush()               # 随时停、随时断电都只丢最后这一批，下次接着读
    flush()
    c.commit()
    # 读完了：暂存的指纹按顺序并进 inv（上次读完没来得及并的也在这里并）
    if not idx.merge_pending(task, int(p_read)):
        return None
    try:
        c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('indexed_at', ?)", (datetime.now().isoformat(timespec='seconds'),))
        c.commit()
    except Exception:
        pass
    return live


# ============================================================
# 扫描：找候选 → 核对 → 挑保留版
# ============================================================
_ANON = {'', '佚名', '匿名', '未知', '无名', '未知作者'}


def _anon(a):
    return str(a or '').strip() in _ANON


def _tkey(title) -> str:
    """同名比较用的书名。旧的 _norm_title 会把「全本」「【完结】某书」削成空串（v4.8 大组的根源），削空了就退回只去括号空白"""
    from dedup_library import _norm_title
    t = _norm_title(title or '')
    if len(t) < 2:
        t = re.sub(r'[《》「」\[\]【】()（）\s]', '', title or '').lower()
    return t


def _not_empty(b):
    return (b.get('word_count') or 0) >= 50 and (b.get('file_size') or 0) >= 200


def _pick_anchors(fps):
    """和 Index.candidates 同样的挑法：均匀挑 N_ANCHORS 个"""
    if len(fps) > N_ANCHORS:
        step = (len(fps) - 1) / (N_ANCHORS - 1)
        return [fps[round(i * step)] for i in range(N_ANCHORS)]
    return fps


def candidates_all(task, idx: Index, ids, p0=62, p1=72):
    """全库一起找候选，结果和逐本调 Index.candidates 完全一样：{book_id: ({另一本: 命中几个}, 用了几个指纹)}。

    v4.9.5 原来是一本一本查：十万本 × 32 个指纹 = 三百多万次查询，每次落在几个 GB 的 inv 表里随机一个位置，
    缓存只有 64MB，几乎每次都要真去读盘——机械盘上光这一段就要几个小时，磁盘灯常亮、电脑卡。每次扫描都要来一遍。
    现在先把全库要查的指纹记进临时表，按指纹排好序（排序用书库所在盘的临时文件，不占内存），
    再按顺序去 inv 里查：B 树从头到尾顺着走一遍，每页最多读一次。同一个指纹好几本书都要查的也只查一次"""
    c = idx.conn
    c.execute('CREATE TEMP TABLE IF NOT EXISTS _anc (fp INTEGER, a INTEGER)')
    c.execute('DELETE FROM temp._anc')
    out = {}
    n = len(ids)
    buf = []
    for i, a in enumerate(ids):
        if i % 2000 == 0:
            if task.is_cancelled():
                return None
            task.set_progress(p0 + int((p1 - p0) * 0.2 * i / max(n, 1)), f'找候选：取指纹 {i:,}/{n:,}')
        r = c.execute('SELECT fps FROM doc WHERE book_id=?', (a,)).fetchone()
        fps = unpack(r[0]) if r else []
        if not fps:
            continue
        buf.extend((fp, a) for fp in _pick_anchors(fps))
        if len(buf) >= 200_000:
            c.executemany('INSERT INTO temp._anc(fp, a) VALUES(?, ?)', buf)
            buf.clear()
    if buf:
        c.executemany('INSERT INTO temp._anc(fp, a) VALUES(?, ?)', buf)
        buf.clear()
    total = c.execute('SELECT COUNT(*) FROM temp._anc').fetchone()[0]
    cur = c.cursor()                       # 和查 inv 分开用两个游标
    rows = cur.execute('SELECT fp, a FROM temp._anc ORDER BY fp')
    done, cur_fp, group = 0, None, []

    def settle(fp, owners):
        ids_ = idx.books_with(fp)
        if len(ids_) > MAX_DF:
            return
        for a in owners:
            cnt, used = out.get(a) or ({}, 0)
            for b in ids_:
                if b != a:
                    cnt[b] = cnt.get(b, 0) + 1
            out[a] = (cnt, used + 1)
    for fp, a in rows:
        if fp != cur_fp:
            if group:
                settle(cur_fp, group)
            cur_fp, group = fp, []
        group.append(a)
        done += 1
        if done % 100_000 == 0:
            if task.is_cancelled():
                return None
            task.set_progress(p0 + int((p1 - p0) * (0.2 + 0.8 * done / max(total, 1))),
                              f'找候选：按顺序查索引 {done:,}/{total:,}')
    if group:
        settle(cur_fp, group)
    c.execute('DELETE FROM temp._anc')
    return out


def has_full_scan(root) -> bool:
    """完整扫描过一轮（新版引擎）没有：有就能直接按存下的核对结论去重，不用再扫"""
    f = Path(root) / INDEX_NAME
    if not f.exists():
        return False
    try:
        conn = sqlite3.connect(f'file:{f.as_posix()}?mode=ro', uri=True, timeout=5.0)
        try:
            r = conn.execute("SELECT v FROM meta WHERE k='scanned_at'").fetchone()
        finally:
            conn.close()
        return bool(r and r[0])
    except Exception:
        return False


def _cached_pairs(idx: Index):
    """存下的核对结论里「x 整本在 k 里」的那些：[(x 的 ident, k 的 ident, 是不是空壳)]。
    只要判「是」的：去重只看这些；判「不是」的只影响预览里的说明"""
    vers = (CHECK_VER,) + tuple(CHECK_COMPAT)
    where = ' OR '.join('v LIKE ?' for _ in vers)
    out = []
    for a, b, v in idx.conn.execute(f'SELECT a, b, v FROM verdict WHERE {where}', [f'{x}#1|%' for x in vers]):
        out.append((a, b, v.endswith('|空壳')))
    return out


def scan(task, root, books=None, idx=None, throttle=None, cached=False):
    """全库按正文互相比对。返回 groups（和旧版同样的结构，去重、预览、手动指定保留版都照旧能用）和统计。

    cached=True（v4.9.5，「去重」用）：不读正文、不取指纹、不找候选，只用上次扫描存下的核对结论排出这次要清哪些。
    只看存下的结论里涉及的那些书，每本确认文件还是扫描时那个（大小、修改时间都没变）才算数；
    扫描后新加的、改过的书这次不动，等下次「扫描」再核对。所以只会比完整扫描清得少，不会多清"""
    from mylib_admin import _dup_keyval, _ids_with_user_data, _lib_conn, _exempt_pairs
    from dedup_library import _norm_title
    root = Path(root)
    own_idx = idx is None
    idx = idx or Index(root)
    throttle = throttle or _Throttle()
    try:
        task.set_progress(0, '读书库记录…')
        books = books if books is not None else _load_books(root)
        by_id = {b['id']: b for b in books}
        # 内容完全相同的（原文件哈希 / 去空白后的哈希）：只看书库记录，不碰文件
        hkeys = defaultdict(set)         # 书 → 它的内容指纹：相同就是同一份内容
        hash_members = defaultdict(list)
        for key in ('raw_hash', 'content_hash'):
            for b in books:
                if b.get(key) and _not_empty(b):
                    hk = key[0] + ':' + str(b[key])
                    hkeys[b['id']].add(hk)
                    hash_members[hk].append(b['id'])
        hash_members = {k: v for k, v in hash_members.items() if len(v) > 1}
        sup = defaultdict(dict)          # A → {B: 来源}
        n_changed = n_new = 0
        if cached:
            task.set_progress(5, '读上次扫描存下的核对结论（不读正文、不重新扫描）…')
            drow = {r[0]: (r[1], r[2]) for r in idx.conn.execute('SELECT book_id, ident, nchars FROM doc')}
            doc = {k: v[1] for k, v in drow.items()}
            by_ident = defaultdict(list)
            for bid, (idt, _) in drow.items():
                if bid in by_id and idt != 'unreadable':
                    by_ident[idt].append(bid)
            pairs = []
            for ia, ib, shell in _cached_pairs(idx):
                for x in by_ident.get(ia, ()):
                    for k in by_ident.get(ib, ()):
                        if x != k:
                            pairs.append((x, k, shell))
            involved = {x for x, _, _ in pairs} | {k for _, k, _ in pairs}
            for ids in hash_members.values():
                involved.update(ids)
            # 只检查涉及到的这些书（不是全库十万本）：文件还在、还是扫描时那个，结论才算数
            live = {}
            inv_list = sorted(involved)
            for j, bid in enumerate(inv_list):
                if j % 2000 == 0:
                    if task.is_cancelled():
                        return None, None
                    task.set_progress(5 + int(50 * j / max(len(inv_list), 1)), f'确认文件没变 {j:,}/{len(inv_list):,}')
                b = by_id[bid]
                try:
                    stt = (root / (b.get('file_path') or '')).stat()
                    b['_gone'] = False
                except OSError:
                    b['_gone'] = True
                    continue
                if not _is_txt(b) or bid not in drow:
                    continue
                if _ident(b, stt) == drow[bid][0]:
                    live[bid] = drow[bid][0]
                else:
                    n_changed += 1
            for x, k, shell in pairs:
                if x in live and k in live:
                    sup[x].setdefault(k, 'title' if shell else 'fp')
            for b in books:
                b.setdefault('_gone', False)
                b['_n'] = doc.get(b['id'])
            n_new = sum(1 for b in books if _is_txt(b) and b['id'] not in drow)
            task.log(f'用上次扫描的核对结论：涉及 {len(involved):,} 本，'
                     f'{n_changed:,} 本扫描后改过、{n_new:,} 本是扫描后新加的——这些这次不动，下次「扫描」再核对')
        else:
            task.log(f'书库 {len(books):,} 本，开始检查文件')
            live = build_index(task, root, idx, books, throttle, 0, 60)
            if live is None:
                return None, None
            doc = {r[0]: r[1] for r in idx.conn.execute('SELECT book_id, nchars FROM doc')}
            # 文件在不在
            for b in books:
                b['_gone'] = not (root / (b.get('file_path') or '')).is_file()
                b['_n'] = doc.get(b['id'])          # 规范化后的字数（只有 txt 有）

        # 阅读痕迹、你标过的「不是重复」
        try:
            c = _lib_conn(root / 'library.db')
            ud = _ids_with_user_data(c)
            try:
                exempt = _exempt_pairs(c)
            except Exception:
                exempt = set()
            c.close()
        except Exception:
            ud, exempt = set(), set()
        for b in books:
            b['_ud'] = 1 if b['id'] in ud else 0

        # ── 候选边：A 可能整本在 B 里 ──
        n_small = 0
        ids_txt = [] if cached else [bid for bid in live if (doc.get(bid) if doc.get(bid) is not None else -1) >= 0]
        title_ix = defaultdict(list)
        if not cached:
            task.set_progress(62, '找候选：按正文片段查全库…')
            for b in books:
                t = _tkey(b.get('title'))
                if len(t) >= 2 and not b['_gone']:
                    title_ix[t].append(b['id'])
            hits = candidates_all(task, idx, ids_txt, 62, 72)
            if hits is None:
                return None, None
        for a in ids_txt:
            na = doc[a]
            cnt, used = hits.pop(a, ({}, 0))
            if used:
                need = 1 if used <= 2 else max(2, (used + 1) // 2)
                for bb, h in cnt.items():
                    if h >= need and (doc.get(bb) or 0) * 1.02 >= na:
                        sup[a].setdefault(bb, 'fp')
            if na > 0 and used >= SMALL_FP:
                continue
            fps = idx.fps_of(a) if na > 0 else []
            if len(fps) < SMALL_FP:      # 很短的书指纹太少：再按同名（同作者或有一边佚名）找
                n_small += 1
                ba = by_id[a]
                for bb in title_ix.get(_tkey(ba.get('title')), ()):
                    if bb == a or (doc.get(bb) or 0) * 1.02 < na or (doc.get(bb) or 0) < SHELL:
                        continue
                    o = by_id[bb]
                    if (ba.get('author') or '').strip() == (o.get('author') or '').strip() or _anon(ba.get('author')) or _anon(o.get('author')):
                        sup[a].setdefault(bb, 'title')

        # ── 连通分量：只有互相沾边的书才放在一起看 ──
        parent = {}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        for a, d in sup.items():
            for bb in d:
                ra, rb = find(a), find(bb)
                if ra != rb:
                    parent[rb] = ra
        for ids in hash_members.values():
            for bb in ids[1:]:
                ra, rb = find(ids[0]), find(bb)
                if ra != rb:
                    parent[rb] = ra

        def same_hash(x, k):
            return bool(hkeys.get(x['id']) and hkeys[x['id']] & hkeys.get(k['id'], set()))
        comps = defaultdict(list)
        for x in list(parent):
            comps[find(x)].append(x)
        comps = [v for v in comps.values() if len(v) > 1]
        task.log(f'有共享内容的书 {sum(len(v) for v in comps):,} 本，分成 {len(comps):,} 簇（其余的书和谁都没有大段相同内容）')

        # ── 核对 + 挑保留版 ──
        cache = TextCache(throttle)
        st = {'need': 0, 'fresh': 0, 'hits': 0, 'unread': 0, 'missing': 0}

        def ident(b):
            return live.get(b['id'])

        def inside(x, k):
            """x 整本在 k 里？返回 (True/False, 说明)"""
            if (min(x['id'], k['id']), max(x['id'], k['id'])) in exempt:
                return False, '你标了不是重复'
            if same_hash(x, k):
                return True, '内容完全相同'
            kind = sup[x['id']].get(k['id'])
            if kind is None or not ident(x) or not ident(k):
                return False, ''
            st['need'] += 1
            ia, ib = ident(x), ident(k)
            if _too_big(ia):
                # v4.9.2 超过 16MB 的书只读了前 16MB：后面有没有独有内容根本没比过。原来照样判「包含」清掉——
                # 两本大合集前 16MB 一样、结尾不同，短的那本就被清了。现在这种只认「内容完全相同」。
                # 放在查缓存前面：以前跑出来、存着的「包含」结论也不再用
                return False, '太大，只认内容完全相同'
            v = idx.verdict(ia, ib)
            if v is not None:
                st['hits'] += 1
                ok, why = v.split('|', 1)
                return ok == '1', why
            if cached:
                return False, '未核对'          # 只用存下的结论：没核对过的一律不清
            fa = idx.fps_of(x['id'])
            if len(fa) >= 8 and not fp_prefilter(fa, set(idx.fps_of(k['id']))):
                ok, why = False, '内容不同'
            else:
                ta = cache.get(ia, root / x['file_path'])
                tb = cache.get(ib, root / k['file_path'])
                if len(ta) < SHELL:
                    ok, why = (kind == 'title'), '空壳'       # 没有正文：只在同名同作者时清
                else:
                    ok, why = contains(ta, tb)
            st['fresh'] += 1
            idx.set_verdict(ia, ib, ('1|' if ok else '0|') + why)
            if st['fresh'] % 200 == 0:
                idx.conn.commit()
            return ok, why

        def order_key(b):
            n = b['_n'] if b.get('_n') is not None else int((b.get('word_count') or 0))
            return (0 if b['_gone'] else 1, n) + _dup_keyval(b)

        groups = {'hash': [], 'title': [], 'stub': []}
        info_groups, kept_why = [], defaultdict(int)
        n_c = len(comps)
        for ci, comp in enumerate(comps):
            if task.is_cancelled():
                idx.conn.commit()
                return None, None
            if ci % 100 == 0:
                task.set_progress(72 + int(26 * ci / max(n_c, 1)),
                                  f'核对正文 {ci:,}/{n_c:,} 簇（新核对 {st["fresh"]:,} 对，用上次结果 {st["hits"]:,} 对）')
            members = sorted((by_id[i] for i in comp), key=order_key, reverse=True)
            kept, removed, kept_pos, first_by_hash, home_by_hash, fate = [], [], {}, {}, {}, {}
            for x in members:
                xid = x['id']
                if x['_gone']:
                    # 文件早就不在了的记录：和某本还在的书内容指纹相同才清这条记录，不动任何文件
                    tw = next((home_by_hash[h] for h in hkeys.get(xid, ()) if h in home_by_hash), None)
                    if tw is not None:
                        x.update(_into=by_id[tw], _chk='文件不在·清记录', _verified=False)
                        removed.append(x)
                        st['missing'] += 1
                    continue
                if x.get('_n') is not None and 0 <= x['_n'] < SHELL:
                    # 空壳（去掉广告行后没有正文）：同名那本留下了就清进它；同名那本自己也清了，就清进它清进去的那本
                    tgt = None
                    for y, kind in sup[xid].items():
                        if kind == 'title':
                            tgt = y if y in kept_pos else fate.get(y)
                            if tgt is not None and (min(xid, tgt), max(xid, tgt)) not in exempt:
                                break
                            tgt = None
                    if tgt is not None:
                        x.update(_into=by_id[tgt], _verified=True, _chk='空壳')
                        fate[xid] = tgt
                        removed.append(x)
                        continue
                # 只看和它沾边、而且已经留下的那几本（按留下的先后：越长越先）
                cands = {kid for kid in sup[xid] if kid in kept_pos}
                cands.update(first_by_hash[h] for h in hkeys.get(xid, ()) if h in first_by_hash)
                into, why = None, ''
                for kid in sorted(cands, key=kept_pos.get):
                    k = by_id[kid]
                    ok, w = inside(x, k)
                    if ok:
                        into, why = k, w
                        break
                    if w and not why:
                        why = w
                if into is not None:
                    x['_into'], x['_verified'] = into, True
                    fate[xid] = into['id']
                    for h in hkeys.get(xid, ()):
                        home_by_hash.setdefault(h, into['id'])
                    if why in ('内容完全相同', '空壳') or not into.get('_n'):
                        x['_chk'] = why
                    else:
                        pct = round(100 * (x.get('_n') or 0) / into['_n'])
                        x['_chk'] = why if pct >= 98 else f'{why} · 约占保留版 {pct}%'
                    removed.append(x)
                else:
                    if kept:
                        # 说明里带上「短本有、长本没有」的那几个字,一眼看出是正文、作者的话还是广告
                        cat = why.split('：')[0]
                        if cat in ('', '内容不同', '更长', '有一段对不上', '结尾对不上', '对不上的太多'):
                            x['_chk'] = '另一版本' + (f' · {why}' if '：' in why else '')
                            kept_why['另一版本'] += 1
                        else:
                            x['_chk'] = why
                            kept_why[why] += 1
                    kept_pos[xid] = len(kept)
                    kept.append(x)
                    for h in hkeys.get(xid, ()):
                        first_by_hash.setdefault(h, xid)
                        home_by_hash.setdefault(h, xid)
            # v4.9.9 留下的几本里,同一部书的不同版本:独有的只是作者的话、名单这类的,并进正文更全的那本
            if not cached and len(kept) > 1:
                def vcheck(x, k):
                    ia, ib = ident(x), ident(k)
                    if not ia or not ib or _too_big(ia) or _too_big(ib):
                        return None
                    key = (f'{VERSION_VER}:{ia}', ib)
                    v = idx.verdict(*key)
                    if v is not None:
                        r, j, smp = v.split('|', 2)
                        return int(r), int(j), smp
                    ta = cache.get(ia, root / x['file_path']); tb = cache.get(ib, root / k['file_path'])
                    if not ta or not tb:
                        return None
                    lim = max(REAL_MAX, int(len(ta) * 0.001))
                    r, j, smp = uniq_real(ta, tb, lim)
                    idx.set_verdict(key[0], key[1], f'{r}|{j}|{smp}')
                    time.sleep(0.02)                    # 一对一对来,中间歇一下,不把电脑占满
                    return r, j, smp
                main = kept[0]
                for x in list(kept[1:]):
                    if task.is_cancelled():
                        break
                    if main['id'] not in sup[x['id']] and x['id'] not in sup[main['id']]:
                        continue                        # 不沾边的不比
                    a = vcheck(x, main)
                    if a is None:
                        continue
                    lim_x = max(REAL_MAX, int((x.get('_n') or 0) * 0.001))
                    if a[0] <= lim_x:
                        x['_into'], x['_verified'] = main, True
                        x['_chk'] = '另一版本 · 独有的只是作者的话 / 名单这类' + (f'({a[1]} 字)' if a[1] else '')
                        kept.remove(x); removed.append(x)
                        continue
                    bck = vcheck(main, x)
                    lim_m = max(REAL_MAX, int((main.get('_n') or 0) * 0.001))
                    if bck is not None and bck[0] <= lim_m:
                        # 长的那本多出来的只是名单这类,短的那本正文更全:留短的,长的并进去
                        main['_into'], main['_verified'] = x, True
                        main['_chk'] = '另一版本 · 多出来的只是作者的话 / 名单这类' + (f'({bck[1]} 字)' if bck[1] else '')
                        for y in removed:
                            if y.get('_into') is main:
                                y['_into'] = x
                        kept.remove(main); removed.append(main)
                        kept.remove(x); kept.insert(0, x)
                        main = x
                idx.conn.commit()
            byk = defaultdict(list)
            for x in removed:
                byk[id(x['_into'])].append(x)
            for k in kept:
                rm = byk.get(id(k))
                if not rm:
                    continue
                k.pop('_chk', None)
                if all(x['_chk'] in ('内容完全相同', '文件不在·清记录') for x in rm):
                    ly = 'hash'
                elif all(x['_chk'] == '空壳' for x in rm):
                    ly = 'stub'
                else:
                    ly = 'title'
                g = {'keep': k, 'keep_extra': [], 'remove': rm}
                if ly == 'title':
                    g['src'] = 'content'
                groups[ly].append(g)
            if len(kept) > 1:
                info_groups.append({'keep': kept[0], 'keep_extra': kept[1:], 'remove': [], 'src': 'content'})
        if not cached:
            idx.conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('scanned_at', ?)", (datetime.now().isoformat(timespec='seconds'),))
        idx.conn.commit()
        st['changed'], st['new'] = n_changed, n_new
        groups['title'].extend(info_groups[:1000])
        st['reads'] = cache.reads
        st['total'] = len(books)
        st['kept_why'] = dict(kept_why)
        st['small'] = n_small
        st['non_txt'] = sum(1 for b in books if not _is_txt(b))
        st['gone_left'] = sum(1 for b in books if b['_gone']) - st['missing']
        return groups, st
    finally:
        if own_idx:
            idx.close()


def build_preview(groups, limit=3000):
    """预览：和旧版同样的结构；不再为了数章节去读文件"""
    def info(b):
        return {'title': b.get('title'), 'author': b.get('author'), 'chk': b.get('_chk', ''),
                'wc': b.get('word_count') or 0, 'size': b.get('file_size') or 0, 'path': b.get('file_path'),
                'id': b['id'], 'chapters': b.get('chapter_count'), 'extras': b.get('extra_count')}
    out = []
    label = {'hash': '内容相同', 'title': '内容包含', 'stub': '空壳'}
    for ly in ('hash', 'title', 'stub'):
        for g in groups[ly]:
            out.append({'layer': ('多个版本' if not g['remove'] else label[ly]), 'anomaly': False, 'gid': g.get('gid'),
                        'keep': info(g['keep']), 'keep_extra': [info(b) for b in g.get('keep_extra', [])],
                        'remove': [info(b) for b in g['remove']]})
    # 「会清理」和「都保留」分开截:原来合在一起截 3000,会清理的组一多,都保留的组一个都显示不出来
    rm = [p for p in out if p['remove']]
    keep = [p for p in out if not p['remove']]
    return rm[:limit] + keep[:1000]


# ============================================================
# 隔离区：每个文件按正文去书库里找，确认库里还有一份才删
# ============================================================
def _walk_quarantine(root):
    qroot = Path(root) / '_quarantine'
    out = []
    if not qroot.exists():
        return out
    bad = (qroot / 'corrupted').resolve()
    for dp, ds, fs in os.walk(qroot):
        d = Path(dp).resolve()
        if d == bad or bad in d.parents:
            ds[:] = []
            continue                    # 入库时读不了的坏文件，跟去重无关，不碰
        try:
            parts = d.relative_to(qroot.resolve()).parts
        except ValueError:
            parts = ()
        if any(x.startswith('versions_') for x in parts):
            ds[:] = []
            continue                    # v4.9.8 同书多版本挪进来的：选过不要的版本，不自动找回、不自动删（要找回去「以前清掉的」）
        out += [Path(dp) / fn for fn in fs]
    return out


def _sha256(p) -> str:
    h = hashlib.sha256()
    try:
        with open(p, 'rb') as f:
            for chunk in iter(lambda: f.read(1 << 20), b''):
                h.update(chunk)
    except Exception:
        return ''
    return h.hexdigest()


class _LazyLive:
    """light 模式下的 live：不先把全库十万本 stat 一遍，用到哪本才确认哪本——文件在、还是取指纹时那个才算"""

    def __init__(self, root, idx, by_id):
        self.root, self.by_id = Path(root), by_id
        self.doc = {r[0]: r[1] for r in idx.conn.execute("SELECT book_id, ident FROM doc WHERE ident != 'unreadable'")}
        self.memo = {}

    def get(self, bid, default=None):
        if bid not in self.memo:
            v = None
            b, idt = self.by_id.get(bid), self.doc.get(bid)
            if b is not None and idt is not None and _is_txt(b):
                try:
                    if _ident(b, (self.root / b['file_path']).stat()) == idt:
                        v = idt
                except OSError:
                    pass
            self.memo[bid] = v
        v = self.memo[bid]
        return default if v is None else v

    def __contains__(self, bid):
        return self.get(bid) is not None

    def __getitem__(self, bid):
        v = self.get(bid)
        if v is None:
            raise KeyError(bid)
        return v

    def __iter__(self):                 # 只给建同名索引用：不确认文件
        return iter([bid for bid in self.doc if bid in self.by_id])


def classify_quarantine(task, root, p0=0, p1=95, light=False):
    """把隔离区里每个文件分成三类：
      ok     书库里确定还有一份（字节完全相同 / 整本内容在某本还在的书里 / 本来就没有正文）→ 可以删
      unique txt，但书库里找不到包含它全部内容的书 → 删了就没了
      unv    不是 txt、也没有字节完全相同的那份 → 核对不了
    结论按文件记住（文件、书库都没变就不再读）。返回 (rows, live, by_id)"""
    from dedup_library import _norm_title
    root = Path(root)
    idx = Index(root)
    throttle = _Throttle()
    try:
        books = _load_books(root)
        by_id = {b['id']: b for b in books}
        if light:
            # v4.9.5 一键去重里用：不先检查全库文件、不读新书（那就又是一遍扫描了），只用已有的指纹索引，
            # 用到哪本书才确认那本没变。扫描后新加的书不在索引里：隔离区里只在新书里有的内容会被当成「库里没有」
            # 留着 / 找回（不会误删），下次扫描再清
            live = _LazyLive(root, idx, by_id)
            from mylib_admin import dedup_lib_sig
            lib_sig = 'light:' + hashlib.md5((dedup_lib_sig(root) + ':' + str(len(live.doc))).encode()).hexdigest()
        else:
            live = build_index(task, root, idx, books, throttle, p0, p0 + (p1 - p0) * 0.4)
            if live is None:
                return None, None, None
            lib_sig = hashlib.md5(repr(sorted(live.items())).encode()).hexdigest()
        doc = {r[0]: r[1] for r in idx.conn.execute('SELECT book_id, nchars FROM doc')}
        lib_hash = {}
        for b in books:
            if b.get('raw_hash') and (light or (root / (b.get('file_path') or '')).is_file()):
                lib_hash.setdefault(b['raw_hash'], []).append(b['id'])
        title_ix = defaultdict(list)
        for bid in live:
            t = _tkey(by_id[bid].get('title'))
            if len(t) >= 2:
                title_ix[t].append(bid)
        prev = {r[0]: r[1:] for r in idx.conn.execute('SELECT path, sig, verdict, into_id, into_ident, ver FROM qdoc')}
        ok_vers = (CHECK_VER,) + tuple(CHECK_COMPAT)
        files = _walk_quarantine(root)
        cache = TextCache(throttle)
        rows, fresh = [], 0
        q0 = p0 + (p1 - p0) * 0.4
        for i, f in enumerate(files):
            if task.is_cancelled():
                idx.conn.commit()
                return None, None, None
            if i % 100 == 0:
                task.set_progress(int(q0 + (p1 - q0) * i / max(len(files), 1)), f'核对隔离区 {i:,}/{len(files):,}')
            try:
                stt = f.stat()
            except OSError:
                continue
            rel = f.relative_to(root).as_posix()
            sig = f'{stt.st_size}:{stt.st_mtime_ns}'
            pv = prev.get(rel)
            if pv and pv[0] == sig and not (pv[1] == 'ok' and _too_big(stt.st_size)):   # 大文件的旧结论不用，重核
                v, into, iid = pv[1], pv[2], pv[3]
                if v == 'ok' and (iid == 'empty' or (pv[4] in ok_vers and into in live and live[into] == iid)):
                    rows.append((f, rel, stt.st_size, 'ok', into))
                    continue
                if v in ('unique', 'unv') and iid == lib_sig:
                    rows.append((f, rel, stt.st_size, v, None))
                    continue
            v, into, iid = _classify_one(f, stt.st_size, root, idx, live, doc, lib_hash, title_ix, by_id, cache, throttle)
            if v != 'ok':
                iid = lib_sig
            idx.conn.execute('INSERT OR REPLACE INTO qdoc(path, sig, verdict, into_id, into_ident, size, ver) VALUES(?,?,?,?,?,?,?)',
                             (rel, sig, v, into, iid, stt.st_size, CHECK_VER))
            fresh += 1
            if fresh % 100 == 0:
                idx.conn.commit()
            rows.append((f, rel, stt.st_size, v, into))
        now = {r[1] for r in rows}
        idx.conn.executemany('DELETE FROM qdoc WHERE path=?', [(p_,) for p_ in prev if p_ not in now])   # 已经不在隔离区的
        idx.conn.commit()
        return rows, live, by_id
    finally:
        idx.close()


def _classify_one(f, size, root, idx, live, doc, lib_hash, title_ix, by_id, cache, throttle):
    from dedup_library import _norm_title
    if size == 0:
        return 'ok', None, 'empty'
    throttle.read(size)
    h = _sha256(f)
    for bid in (lib_hash.get(h, ()) if h else ()):
        if (Path(root) / (by_id[bid].get('file_path') or '')).is_file():
            return 'ok', bid, live.get(bid, 'bytes')
    if f.suffix.lower() != '.txt':
        return 'unv', None, None
    if _too_big(size):
        return 'unique', None, None           # 超过 16MB 只能读前一部分：除非字节完全相同，不认为库里有完整的一份
    throttle.read(size)
    t = read_norm(f)
    if t is None:
        return 'unv', None, None
    if len(t) < SHELL:
        return 'ok', None, 'empty'            # 没有正文（空文件、只有一行广告）
    fps = fingerprints(t)
    cnt, used = idx.candidates(fps)
    cands = [b for b, c in sorted(cnt.items(), key=lambda x: -x[1])
             if b in live and (doc.get(b) or 0) * 1.02 >= len(t) and c >= (1 if used <= 2 else max(2, (used + 1) // 2))]
    if len(fps) < SMALL_FP:
        stem = re.sub(r'_\d+$', '', f.stem)
        for b in title_ix.get(_tkey(stem), ()):
            if b not in cands and (doc.get(b) or 0) * 1.02 >= len(t):
                cands.append(b)
    for b in cands[:8]:
        ok, _ = contains(t, cache.get(live[b], Path(root) / by_id[b]['file_path']))
        if ok:
            return 'ok', b, live[b]
    return 'unique', None, None


def purge(task, root, apply=False, keep=None, light=False):
    """清理隔离区：只删书库里确定还有一份的。apply=False 只统计。
    keep：传一个 dict 进来，核对结果（留下的那些）放进 keep['cls']，紧接着「找回」直接用，不用再核对一遍"""
    rows, live, by_id = classify_quarantine(task, root, 0, 95 if not apply else 90, light=light)
    if rows is None:
        return None
    if keep is not None:
        keep['cls'] = ([r for r in rows if r[3] != 'ok'], live, by_id)
    root = Path(root)
    mb = lambda x: f'{x / 1048576:,.0f} MB' if x < 1 << 30 else f'{x / (1 << 30):,.1f} GB'
    can = [r for r in rows if r[3] == 'ok']
    uni = [r for r in rows if r[3] == 'unique']
    unv = [r for r in rows if r[3] == 'unv']
    sz = lambda rs: sum(r[2] for r in rs)
    detail = {'can': len(can), 'can_size': sz(can), 'keep': len(uni) + len(unv), 'keep_size': sz(uni) + sz(unv),
              'unique': len(uni), 'unverifiable': len(unv),
              'unique_list': [{'name': r[0].name, 'rel': r[1], 'size': r[2]} for r in uni[:500]],
              'unv_list': [{'name': r[0].name, 'rel': r[1], 'size': r[2]} for r in unv[:200]]}
    tail = (f'留着 {len(uni):,} 个书库里没有的内容（{mb(sz(uni))}）' if uni else '') + \
           (f'、{len(unv):,} 个不是 txt 核对不了（{mb(sz(unv))}）' if unv else '')
    if not apply:
        task.detail = detail
        task.set_progress(100, f'能放心删 {len(can):,} 个文件、腾出 {mb(sz(can))}（每个都核对过：书库里还有完整的一份）'
                               + ('；' + tail if tail else '；隔离区里没有书库缺的内容'))
        return detail
    gone, dead = 0, []
    for i, (f, rel, size, v, into) in enumerate(can):
        if task.is_cancelled():
            break
        if i % 200 == 0:
            task.set_progress(90 + int(10 * i / max(len(can), 1)), f'删除 {i:,}/{len(can):,}')
        if into is not None:          # 删之前再看一眼：库里那份还在
            b = by_id.get(into)
            if not b or not (root / b['file_path']).is_file():
                continue
        try:
            f.unlink()
            gone += 1
            dead.append(rel)
        except Exception:
            try:
                os.chmod(f, 0o666)
                f.unlink()
                gone += 1
                dead.append(rel)
            except Exception:
                pass
    qroot = root / '_quarantine'
    for dp, ds, fs in sorted(os.walk(qroot), key=lambda x: -len(x[0])):
        if Path(dp) not in (qroot, qroot / 'corrupted', qroot / 'duplicates') and not os.listdir(dp):
            try:
                os.rmdir(dp)
            except Exception:
                pass
    # v4.9.7 删掉的文件，记录一起删；已经不存在的书留下的核对结论也删
    try:
        _forget(root, dead)
        prune_dead(root)
        detail['pruned'] = prune_index(root)
    except Exception as e:
        task.log(f'删记录失败（不影响文件）：{e}')
    detail['deleted'] = gone
    task.detail = detail
    task.set_progress(100, f'删了 {gone:,} 个文件、腾出约 {mb(sz(can))}' + ('；' + tail + '，可以「找回」入库' if tail else '；隔离区清空了'))
    return detail


def _forget(root, rels):
    """v4.9.7 隔离区里删掉的文件：它们的记录一起删（隔离区核对结论 qdoc、library.db 的 duplicates 和对应的复核结论）。
    原来文件删了记录还在，一轮轮去重下来十几万条，复核、找回每次都要把这些死记录扫一遍"""
    rels = list(rels)
    if not rels:
        return 0
    root = Path(root)
    idx = Index(root)
    try:
        for i in range(0, len(rels), 500):
            idx.conn.executemany('DELETE FROM qdoc WHERE path=?', [(r,) for r in rels[i:i + 500]])
        idx.conn.commit()
    finally:
        idx.close()
    from mylib_admin import _lib_conn
    conn = _lib_conn(root / 'library.db')
    try:
        for i in range(0, len(rels), 500):
            part = rels[i:i + 500]
            q = ','.join('?' * len(part))
            try:
                conn.execute(f'DELETE FROM dedup_audit WHERE dup_id IN (SELECT id FROM duplicates WHERE dup_path IN ({q}))', part)
            except Exception:
                pass                                   # 老库没有 dedup_audit
            conn.execute(f'DELETE FROM duplicates WHERE dup_path IN ({q})', part)
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()
    return len(rels)


def prune_index(root):
    """v4.9.7 已经不存在的书留下的核对结论（verdict 两边的指纹身份有一边不在 doc 里了）删掉：
    书删了、改过（身份变了）以后旧结论永远用不上，只会越堆越多"""
    idx = Index(Path(root))
    try:
        c = idx.conn
        c.execute('CREATE TEMP TABLE IF NOT EXISTS _live_ident (i TEXT PRIMARY KEY) WITHOUT ROWID')
        c.execute('DELETE FROM temp._live_ident')
        c.execute('INSERT OR IGNORE INTO temp._live_ident SELECT ident FROM doc WHERE ident IS NOT NULL')
        n = c.execute("DELETE FROM verdict WHERE (CASE WHEN a LIKE 'V_:%' THEN substr(a, 4) ELSE a END) NOT IN (SELECT i FROM temp._live_ident) OR b NOT IN (SELECT i FROM temp._live_ident)").rowcount
        c.commit()
        return n or 0
    finally:
        idx.close()


def prune_dead(root):
    """v4.9.7 隔离区记录里文件已经不在的(以前手动删过、别的版本清掉的)一起删:duplicates、复核结论、qdoc。
    只看文件在不在(stat),不读内容"""
    root = Path(root)
    from mylib_admin import _lib_conn
    conn = _lib_conn(root / 'library.db')
    try:
        dead = [r[0] for r in conn.execute('SELECT DISTINCT dup_path FROM duplicates WHERE dup_path IS NOT NULL')
                if not (root / r[0]).exists()]
    except Exception:
        dead = []
    finally:
        conn.close()
    idx = Index(root)
    try:
        dead += [r[0] for r in idx.conn.execute('SELECT path FROM qdoc') if not (root / r[0]).exists()]
    finally:
        idx.close()
    return _forget(root, set(dead))


def empty_quarantine(task, root, apply=False):
    """v4.9.7 手动清空隔离区：不核对、不读文件，隔离区里的文件全部删掉（不进回收站），记录一起删。
    apply=False 只数一数有多少个、多大"""
    root = Path(root)
    qroot = root / '_quarantine'
    files = []
    if qroot.exists():
        for dp, ds, fs in os.walk(qroot):
            files += [Path(dp) / fn for fn in fs]
    size = 0
    for f in files:
        try:
            size += f.stat().st_size
        except OSError:
            pass
    mb = lambda x: f'{x / 1048576:,.0f} MB' if x < 1 << 30 else f'{x / (1 << 30):,.1f} GB'
    if not apply:
        task.detail = {'files': len(files), 'size': size}
        task.set_progress(100, f'隔离区 {len(files):,} 个文件、{mb(size)}')
        return task.detail
    gone, rels = 0, []
    for i, f in enumerate(files):
        if task.is_cancelled():
            break
        if i % 500 == 0:
            task.set_progress(int(90 * i / max(len(files), 1)), f'删除 {i:,}/{len(files):,}')
        rel = f.relative_to(root).as_posix()
        try:
            f.unlink()
        except Exception:
            try:
                os.chmod(f, 0o666)
                f.unlink()
            except Exception:
                continue
        gone += 1
        rels.append(rel)
    for dp, ds, fs in sorted(os.walk(qroot), key=lambda x: -len(x[0])):
        if Path(dp) != qroot and not os.listdir(dp):
            try:
                os.rmdir(dp)
            except Exception:
                pass
    task.set_progress(92, '删记录')
    _forget(root, rels)
    prune_dead(root)
    pruned = prune_index(root)
    task.detail = {'files': len(files), 'deleted': gone, 'size': size, 'pruned': pruned}
    task.set_progress(100, f'隔离区清空：删了 {gone:,} 个文件、腾出 {mb(size)}' + (f'；{len(files) - gone:,} 个删不掉（被占用）' if gone < len(files) else ''))
    return task.detail


# ============================================================
# v4.9.8 同书多版本：同名同作者、正文大半相同的几本，只留最全的一本
# ============================================================
VERSION_OVERLAP = 0.5      # 短的那本至少一半指纹在长的里：同一部作品（不是同名的两本书）
MIN_CH = 5                 # 章节数识别出这么多才算识别出来了；有一本没识别出来就按字数比


def _vkey(b):
    from mylib_admin import _is_anon
    a = '' if _is_anon(b.get('author')) else re.sub(r'\s+', '', str(b.get('author') or '')).lower()
    return (_tkey(b.get('title') or ''), a)


def versions(task, root, apply=False):
    """把同一部作品的不同版本归成一组，每组留最全的一本，其余挪进 _quarantine/versions_时间/（能找回）。
    · 分组：书名规范化（去掉 全本 / 番外 / 精校 / (1) / [星际] 这些）+ 作者相同（佚名的只和佚名比）
    · 确认是同一部：用扫描时存下的指纹，短的那本至少一半在长的里（不读正文）
    · 谁最全：每本都识别出章节（≥ 5 章）就比 章节数 → 番外数 → 字数；有一本没识别出章节就直接比字数
      章节数优先用库里存的（完结识别存过的），没有才数一遍并存回库里，下次不再数
    apply=False 只列出来"""
    root = Path(root)
    from mylib_admin import _lib_conn
    books = [b for b in _load_books(root) if _is_txt(b) and b.get('file_path')]
    idx = Index(root)
    try:
        nch = {r[0]: r[1] or 0 for r in idx.conn.execute('SELECT book_id, nchars FROM doc')}
        groups = {}
        for b in books:
            if b['id'] not in nch:
                continue                       # 没扫描过的不参与（先点「扫描」）
            k = _vkey(b)
            if len(k[0]) >= 2:
                groups.setdefault(k, []).append(b)
        cand = [g for g in groups.values() if 1 < len(g) <= 30]
        task.set_progress(5, f'{len(cand)} 组同名书，核对是不是同一部')
        out, counted = [], 0
        conn = _lib_conn(root / 'library.db')
        try:
            from chapter_counter import count_chapters
            for gi, g in enumerate(cand):
                if task.is_cancelled():
                    break
                if gi % 20 == 0:
                    task.set_progress(5 + int(80 * gi / max(len(cand), 1)), f'核对 {gi}/{len(cand)}')
                fps = {b['id']: set(idx.fps_of(b['id'])) for b in g}
                g = sorted(g, key=lambda b: -(nch.get(b['id']) or 0))
                # 按「最长的那本」聚：短的指纹一半以上在长的里，就是同一部
                used, clusters = set(), []
                for a in g:
                    if a['id'] in used:
                        continue
                    cl = [a]; used.add(a['id'])
                    for b in g:
                        if b['id'] in used:
                            continue
                        fb, fa = fps[b['id']], fps[a['id']]
                        if fb and len(fb & fa) >= VERSION_OVERLAP * len(fb):
                            cl.append(b); used.add(b['id'])
                    if len(cl) > 1:
                        clusters.append(cl)
                for cl in clusters:
                    for b in cl:
                        if b.get('chapter_count') is None:
                            try:
                                ch = count_chapters(root / b['file_path'])
                                b['chapter_count'], b['extra_count'] = ch.get('chapters') or 0, ch.get('extras') or 0
                                conn.execute('UPDATE books SET chapter_count=?, extra_count=? WHERE id=?', (b['chapter_count'], b['extra_count'], b['id']))
                                counted += 1
                            except Exception:
                                b['chapter_count'], b['extra_count'] = 0, 0
                    byc = all((b.get('chapter_count') or 0) >= MIN_CH for b in cl)
                    score = (lambda b: ((b.get('chapter_count') or 0), (b.get('extra_count') or 0), nch.get(b['id']) or 0)) if byc \
                        else (lambda b: (nch.get(b['id']) or 0, (b.get('chapter_count') or 0), (b.get('extra_count') or 0)))
                    cl = sorted(cl, key=score, reverse=True)
                    out.append({'keep': cl[0], 'remove': cl[1:], 'by': '章节' if byc else '字数'})
            conn.commit()
        finally:
            conn.close()
    finally:
        idx.close()
    info = lambda b: f"《{b.get('title')}》{b.get('chapter_count') or 0}章{('+' + str(b.get('extra_count')) + '番外') if b.get('extra_count') else ''} {(nch.get(b['id']) or 0) // 10000}万字"
    for g in out[:300]:
        task.log(f"留 {info(g['keep'])}（按{g['by']}）← 挪走 " + '、'.join(info(b) for b in g['remove']))
    nrm = sum(len(g['remove']) for g in out)
    task.detail = {'groups': len(out), 'remove': nrm, 'counted': counted}
    if not apply:
        task.set_progress(100, f'同书多版本：{len(out)} 组，每组留最全的一本，可以挪走 {nrm} 本（再点一次才挪）')
        return out
    return out


def restore_unique(task, root, include_unverifiable=True, cls=None):
    """隔离区里书库没有的内容（以及核对不了的非 txt）挪回 books/_restored/、重新入库。
    cls：刚清理完隔离区时的核对结果（一键去重里用），有就不再核对一遍（原来紧接着又把全库文件检查、隔离区核对重来一遍）"""
    import shutil
    from mylib_admin import _lib_conn, _register_file
    rows, live, by_id = cls if cls is not None else classify_quarantine(task, root, 0, 80)
    if rows is None:
        return None
    root = Path(root)
    pick = [r for r in rows if r[3] == 'unique' or (include_unverifiable and r[3] == 'unv')]
    dest = root / 'books' / '_restored'
    dest.mkdir(parents=True, exist_ok=True)
    conn = _lib_conn(root / 'library.db')
    idx = Index(root)
    done = 0
    try:
        for i, (f, rel, size, v, _) in enumerate(pick):
            if task.is_cancelled():
                break
            if i % 50 == 0:
                task.set_progress(80 + int(20 * i / max(len(pick), 1)), f'找回 {i:,}/{len(pick):,}')
            target = dest / f.name
            k = 1
            while target.exists():
                target = dest / f'{f.stem}_{k}{f.suffix}'
                k += 1
            if not f.exists():
                continue
            try:
                shutil.move(str(f), str(target))
            except Exception as e:
                task.log(f'挪不回来 {f.name}：{e}')
                continue
            nrel = target.relative_to(root).as_posix()
            try:
                _register_file(conn, target, nrel, re.sub(r'_\d+$', '', target.stem), '隔离区找回')
            except Exception as e:
                task.log(f'登记失败 {target.name}：{e}')
            try:
                conn.execute('DELETE FROM duplicates WHERE dup_path=?', (rel,))
            except Exception:
                pass
            conn.commit()
            idx.conn.execute('DELETE FROM qdoc WHERE path=?', (rel,))
            done += 1
        idx.conn.commit()
    finally:
        conn.close()
        idx.close()
    task.detail = {'restored': done}
    task.set_progress(100, f'找回 {done:,} 个文件，放在 books/_restored/。再点一次「扫描」：真重复的会按正文核对后清掉')
    return done


# ============================================================
# 命令行
# ============================================================
class ConsoleTask:
    def __init__(self):
        self._stop = False
        self.detail, self.status, self.error, self.message, self.logs = {}, 'running', None, '', []
        self._last = 0

    def log(self, msg):
        self.message = msg
        print(f'[{datetime.now():%H:%M:%S}] {msg}', flush=True)

    def set_progress(self, pct, msg=None):
        if msg and (time.time() - self._last > 2 or pct >= 100):
            self._last = time.time()
            self.log(f'{int(pct):3d}% {msg}')

    def is_cancelled(self):
        return self._stop

    def cancel(self):
        self._stop = True


def _write_report(root, groups, st):
    rp = Path(root) / '_logs' / f'fulldedup_{datetime.now():%Y%m%d_%H%M%S}.md'
    rp.parent.mkdir(exist_ok=True)
    with open(rp, 'w', encoding='utf-8') as f:
        f.write(f'# 全库去重报告\n\n{datetime.now():%Y-%m-%d %H:%M}\n\n')
        n = sum(len(g['remove']) for ly in groups for g in groups[ly])
        f.write(f'可清理 {n} 本；正文核对 {st["need"]} 对（新核对 {st["fresh"]}，沿用 {st["hits"]}）\n\n')
        for ly in ('hash', 'title', 'stub'):
            for g in groups[ly]:
                if not g['remove']:
                    continue
                k = g['keep']
                f.write(f"**保留** {k.get('title')} [{k.get('author') or ''}] `{k.get('file_path')}`\n")
                for b in g['remove']:
                    f.write(f"- 清 {b.get('title')} [{b.get('author') or ''}] {b.get('_chk', '')} `{b.get('file_path')}`\n")
                f.write('\n')
    return rp


def main(argv):
    if len(argv) < 3 or argv[2] not in ('scan', 'apply', 'purge', 'restore'):
        print(__doc__)
        return 1
    root = Path(argv[1])
    if not (root / 'library.db').exists():
        print(f'找不到 {root / "library.db"}')
        return 1
    import signal
    t = ConsoleTask()
    signal.signal(signal.SIGINT, lambda *a: (t.cancel(), print('\n收到 Ctrl+C：做完手上这一本就停（读过的都记着，下次接着）')))
    cmd = argv[2]
    if cmd in ('scan', 'apply'):
        groups, st = scan(t, root)
        if groups is None:
            print('已停止')
            return 2
        n = sum(len(g['remove']) for ly in groups for g in groups[ly])
        rp = _write_report(root, groups, st)
        print(f'\n可清理 {n} 本，报告：{rp}')
        if cmd == 'apply' and n:
            import types
            import mylib_admin as adm
            gid = 0
            for ly in ('hash', 'title', 'stub'):
                for g in groups[ly]:
                    g['gid'] = gid
                    gid += 1
            adm.task_dedup_apply(t, root, types.SimpleNamespace(_dedup_groups=groups), {})
    elif cmd == 'purge':
        purge(t, root, '--apply' in argv)
        for x in (t.detail.get('unique_list') or [])[:50]:
            print('  库里没有：', x['rel'])
    elif cmd == 'restore':
        restore_unique(t, root, '--txt-only' not in argv)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
