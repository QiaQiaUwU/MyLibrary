#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tidy_pipeline.py — 「整理」一条龙的全部规则（v4.8.0）
====================================================
原来作者/书名整理拆成五张卡片、五个任务（从书名找回、按正文合并、整理作者名、别名合并、AI 整理），
各算各的、互相不知道对方改过什么，而且顺序排反了（脏作者名还没洗干净就拿去当「已知作者」匹配）。
这里把它们并成一条流水线，按依赖顺序跑一遍：

    ① 作者名规范   去掉粘在作者名上的杂质（-补车番 / 完结番外 / by / _1），大小写标点不同的并成一个
    ② 找回作者     佚名书：正文开头的「作者：」> 书名里的 作者/by 标记 > 书名里夹着的已知作者
    ③ 笔名归一     正文开头的微博 / lofter 等标记相同、作者名不同
    ④ AI 判断      只把本地拿不准的发给 AI（只发作者名和书名）
    ⑤ 书名清理     [更92]【完结】txt、粘在书名上的作者；拿不准的括号备注交给 AI

每条规则只给两种结论：sure（直接写）和 unsure（交给 AI；没配 AI 就跳过并计数）。
本文件不碰数据库写入，只产出「改动清单」；写库、记流水、撤销在 mylib_admin.task_tidy。

和旧实现相比修掉的问题见 CHANGELOG v4.8.0「算法」一节，回归用例在 scripts/test_tidy.py。
"""
import os
import re
import unicodedata
import concurrent.futures as _cf
from collections import defaultdict, Counter
from pathlib import Path

ANON = {'佚名', '匿名', '未知', '无名', '未知作者', '不详', '作者不详', '作者未知', '_未知作者_', 'unknown', ''}

CJK = r'\u4e00-\u9fa5'
NAME_CH = CJK + r'A-Za-z0-9_'


def is_anon(a) -> bool:
    return (a or '').strip().lower() in ANON


def has_cjk(s) -> bool:
    return bool(re.search('[' + CJK + ']', s or ''))


# ════════════════════════════════════════════════════════════════════════════
# ① 作者名规范
# ════════════════════════════════════════════════════════════════════════════
# 粘在作者名后面的描述词。长的排前面，贪心匹配。
_JUNK = ['完结番外三篇', '补全番外强推', '完结+番外', '番外三篇', '近代架空', '全EO文', '番外强推',
         '番外篇', '完结篇', '特别篇', '连载中', '重制版', '修订版', '修改版', '出书版', '无删减', '未删减',
         '补车番', '每日更', '完结', '番外', '番全', '外番', '补车', '补番', '补全', '肉章', '架空', '全本',
         '未删', '原版', '更新', '强推', '换攻', '正文', '全文', '合集', '文包', '日更', 'EO文', '特典',
         '连载', '存稿', '现代', '古代', '现言', '古言', '重制', '修订', '出书', '精校', '校对', '大哥']
_JUNK.sort(key=len, reverse=True)
_SEPS = r'\s\-_+·、,，.。~～!！:：|/'
_JUNK_ALT = '|'.join(re.escape(t) for t in _JUNK)
# 整段都是杂质：描述词 / 分隔符 / 数字 / 3p / 括注 / txt
_JUNK_FULL = re.compile(r'(?:' + _JUNK_ALT + r'|[' + _SEPS + r']+|\d+[pP]?|txt|TXT|[（(\[【][^）)\]】]*[）)\]】])+')
_JUNK_HAS_TOKEN = re.compile(_JUNK_ALT + r'|[（(\[【]|\d[pP]')
_BY = r'[bB][yY](?:[\s:：_\-]+|(?=[' + CJK + r'A-Z]))'      # 不加 re.I：否则前瞻里的 A-Z 连小写也认，byakuya → akuya
_BY_PREFIX = re.compile(r'^(?:作者\s*[:：]?\s*|' + _BY + r')')
# 「书名by作者」被整个塞进作者栏。by 前面不能是字母：babylon / Rubywoo 不是 by + 名字
_BY_INNER = re.compile(r'(?<![A-Za-z])' + _BY + r'([' + NAME_CH + r']{2,16})\s*$')
_DATE = re.compile(r'\d{2,4}[.\-/年]\d{1,2}[.\-/月]?\d{0,2}日?')
_EDGE = ' \t_-—、，,。.·:：|/*~!！"\'’'


def core_author(name, counts=None):
    """把「淮上-补车番 / 淮上肉章 / priest完结番外三篇 / 火风L3p / : 诗无茶」清成核心作者名。
    返回 (core, conf)：conf 是 'same'（没变）/ 'sure' / 'unsure'。
    counts：{作者名: 本数}，用来判断核心名是不是库里本来就有的作者。

    旧实现的问题（都有回归用例）：
      · by 不看前一个字符：babylon → lon、Rubywoo → woo
      · 描述词在名字中间也砍：不更新就咕咕 → 不；砍完不查长度，会出单字作者
      · 遇到空格就截断：Agatha Christie → Agatha、村上 春树 → 村上
    """
    counts = counts or {}
    raw = str(name or '').strip()
    if not raw:
        return raw, 'same'
    s = raw
    conf_hint = None
    m = _BY_INNER.search(s)
    if m and m.start() > 0:
        s = m.group(1)
        conf_hint = 'sure'
    else:
        s2 = _BY_PREFIX.sub('', s)
        if s2 != s and len(s2) >= 2:
            s, conf_hint = s2, 'sure'
    s = _DATE.sub('', s)
    s = re.split(r'[※★☆]', s)[0]
    s = s.strip(_EDGE)
    # 句读后面的都不是名字（作者名不含句读）
    parts = re.split(r'[，。！？；;！]', s, maxsplit=1)
    if len(parts) > 1 and len(parts[0].strip(_EDGE)) >= 2:
        s, conf_hint = parts[0].strip(_EDGE), 'sure'
    # 空格：只有中文名才考虑截断，而且后半段得是杂质或者一整句话（村上 春树 不截）
    if has_cjk(s) and re.search(r'\s', s):
        head, tail = re.split(r'\s+', s, maxsplit=1)
        if len(head) >= 2 and (_JUNK_FULL.fullmatch(tail) or len(tail) >= 6):
            s, conf_hint = head, 'sure'
    # 从左往右找最早的切点：切点之后整段都是杂质
    core, tail = s, ''
    for i in range(1, len(s)):
        if _JUNK_FULL.fullmatch(s[i:]):
            c = s[:i].strip(_EDGE)
            if len(c) >= 2 or (c and c in counts):
                core, tail = c, s[i:]
                break
    if tail:
        separated = tail[0] in _SEPS + '（([【'
        has_token = bool(_JUNK_HAS_TOKEN.search(tail))
        if core not in counts and has_cjk(core):
            m2 = re.fullmatch(r'(.{2,}?)[A-Za-z0-9_\-]{1,4}', core)     # 火风L换攻 → 火风L → 火风
            if m2 and m2.group(1) in counts:
                core = m2.group(1)
        if not has_token and not (separated and core in counts):
            return raw, 'same'                 # 用户1234、abc123：没有任何证据说后面是杂质
        if separated and (has_token or core in counts):
            conf = 'sure'                      # 淮上-补车番、黑猫白袜子_1（库里有 黑猫白袜子）
        elif has_token and core in counts and counts.get(core, 0) >= counts.get(raw, 0):
            conf = 'sure'                      # 淮上肉章（库里有 淮上，而且淮上的书更多）
        else:
            conf = 'unsure'                    # 梦回古代、用户1234：可能本来就叫这个
    else:
        conf = conf_hint or 'same'
    core = core.strip(_EDGE)
    if len(core) < 2 and core not in counts:
        return raw, 'same'
    if core == raw:
        return raw, 'same'
    if conf == 'same':
        conf = 'sure'                          # 只去了首尾标点（: 诗无茶 / 诗无茶--）
    return core, conf


def name_key(name) -> str:
    """大小写、全半角、空白、标点不同算同一个名字。数字保留：2B铅笔 和 4B铅笔 不是一个人
    （旧实现把数字全删了，7号同学 / 8号同学 会并成一个）。"""
    s = unicodedata.normalize('NFKC', str(name or '')).lower()
    return re.sub(r'[\s:：\-_.,，、·|/()（）\[\]【】《》"\'’*~!！]', '', s)


# 手写别名表（用户确认过的）
AUTHOR_ALIAS = {
    '江洋大刀': '狄醉山', '烂风': '狄醉山',
    'w从菁': '送泥一条鱼', '泥鱼': '送泥一条鱼',
    'shinning': 'shilling',
    '白袜子': '黑猫白袜子',
}


def normalize_authors(counts: dict):
    """counts: {作者名: 本数}。返回 (sure_map, unsure_pairs)。
    sure_map: {旧名: (新名, 规则)}；unsure_pairs: [(旧名, 候选核心名, 规则)] 交给 AI。"""
    sure, unsure = {}, []
    real = {a: n for a, n in counts.items() if not is_anon(a)}
    for a in real:
        if a in AUTHOR_ALIAS:
            sure[a] = (AUTHOR_ALIAS[a], '别名表')
            continue
        core, conf = core_author(a, counts)
        if conf == 'sure':
            sure[a] = (core, '去杂质')
        elif conf == 'unsure':
            unsure.append((a, core, '疑似带杂质'))

    def cur(a):
        seen = set()
        while a in sure and a not in seen:
            seen.add(a)
            a = sure[a][0]
        return a

    # 清完之后的名字和本数
    after = Counter()
    for a, n in real.items():
        if not is_anon(cur(a)):
            after[cur(a)] += n
    # 核心名 + 英文数字尾巴（火风L → 火风）。旧实现对纯英文名也这么并：Li / Lin / Liu、Ann / Anna 全并了。
    names = set(after)
    for b in sorted(names, key=len):
        for k in range(len(b) - 1, 1, -1):
            a, rest = b[:k], b[k:]
            if a not in names or a == b:
                continue
            if has_cjk(a) and re.fullmatch(r'[A-Za-z0-9_\-]{1,4}', rest):
                if after[a] >= after[b]:
                    sure[b] = (a, '英文尾巴')
                else:
                    unsure.append((b, a, '英文尾巴'))
                break
            if not has_cjk(a) and re.fullmatch(r'[_\-]\d{1,3}', rest):
                sure[b] = (a, '编号')
                break
    after = Counter()
    for a, n in real.items():
        if not is_anon(cur(a)):
            after[cur(a)] += n
    # 只差大小写 / 标点 / 空白
    groups = defaultdict(list)
    for a in after:
        k = name_key(a)
        if len(k) >= 2:
            groups[k].append(a)
    for k, g in groups.items():
        if len(g) < 2:
            continue
        canon = sorted(g, key=lambda a: (-after[a], len(a), a))[0]
        for a in g:
            if a != canon:
                sure[a] = (canon, '大小写标点')
    # 把链压平
    flat = {}
    for a in list(sure):
        t = cur(a)
        if t != a:
            flat[a] = (t, sure[a][1])
    done = set(flat)
    unsure = [(a, c, r) for a, c, r in unsure if a not in done and cur(c) != a]
    return flat, unsure


# ════════════════════════════════════════════════════════════════════════════
# ② 找回作者（佚名书）
# ════════════════════════════════════════════════════════════════════════════
NOT_AUTHOR = {
    'np', 'nph', 'abo', 'omegaverse', 'bg', 'bl', 'gb', 'gl', 'sm', 'bdsm', 'sp', 'dom', 'sub',
    'he', 'be', 'oe', 'sc', 'vip', 'end', 'txt', 'doc', 'docx', 'pdf', 'epub', 'mobi', 'azw3', 'azw', 'html',
    'zip', 'rar', '正文', '全文', '番外', '完结', '全本', '合集', '文包', '无删减', '删减', '未删', '原版',
    '选集', '类型', '题材', '作者', '著', '无', '全', '上', '中', '下', '卷', '网络', '网友', '本人',
    '精校', '精校版', '校对版', '修订版', '完整版', '全集', '系列', '同人', '原创', '耽美', '言情',
    '现代', '古代', '短篇', '中篇', '长篇', '完本', '连载', '全文完', '全套', '全册',
} | {a for a in ANON if a}
# 像卷册 / 版本 / 状态的词，不是作者
_STATUS_LIKE = re.compile(r'(^第.+[部卷册季篇章集]$|版$|^卷|^番外|^[\d一二三四五六七八九十]+$|系列$|合集$|全集$)')


def bad_author(s) -> bool:
    t = (s or '').strip().strip('_').strip()
    if not t or is_anon(t) or t.lower() in NOT_AUTHOR:
        return True
    if re.fullmatch(r'[\d._\-\s]+', t) or re.fullmatch(r'[A-Za-z]', t) or re.fullmatch(r'\d{1,2}[pP]', t):
        return True
    return not (2 <= len(t) <= 16)


_TITLE_SPLIT = re.compile(r'[_\s\u3000、，,·\-—@＠（）()\[\]【】「」《》/|~～+]+')
# 书名里的显式标记。旧正则把「—」「@」「作者」都当标记且不看位置：
#   三体—黑暗森林 → 作者=黑暗森林；我和作者谈恋爱 → 作者=谈恋爱；Stand by me → 作者=me
_T_AUTHOR_COLON = re.compile(r'(?<!原)(?:作者|著者)\s*[:：]\s*([' + NAME_CH + r']{2,12})')
_T_AUTHOR_SEP = re.compile(r'[_\s\u3000·\-—（(\[【]作者\s*([' + NAME_CH + r']{2,12})\s*(?:$|[）)\]】_\s])')
_T_BY = re.compile(r'(?<![A-Za-z])' + _BY + r'([' + NAME_CH + r']{2,16})')
_T_AT = re.compile(r'[@＠]([' + NAME_CH + r']{2,12})\s*(?:$|[）)\]】.])')
_T_ZHU = re.compile(r'[_\s\u3000·\-—]([' + CJK + r']{2,8})\s*著\s*$')


def _clean_cand(s, counts=None):
    s = (s or '').strip().strip('_').strip()
    s = re.sub(r'(?:\.?txt|\.epub)$', '', s, flags=re.I)
    c, _ = core_author(s, counts or {})
    return c


def author_from_title(title, known: set, counts=None):
    """从书名（或原文件名）里认作者。返回 (作者, 规则) 或 (None, None)。只给有把握的。"""
    t = (title or '').strip()
    if not t:
        return None, None
    t = re.sub(r'\.(txt|epub|mobi|azw3|pdf|docx?)$', '', t, flags=re.I)
    for pat in (_T_AUTHOR_COLON, _T_AUTHOR_SEP):
        m = pat.search(t)
        if m:
            c = _clean_cand(m.group(1), counts)
            if not bad_author(c):
                return c, '书名标记'
    m = _T_BY.search(t)
    if m and m.start() > 0 and (has_cjk(t[:m.start()]) or _clean_cand(m.group(1), counts) in known):
        c = _clean_cand(m.group(1), counts)
        if not bad_author(c) and (has_cjk(c) or len(c) >= 3):
            return c, '书名标记'
    for pat in (_T_AT, _T_ZHU):
        m = pat.search(t)
        if m and m.start() > 0:
            c = _clean_cand(m.group(1), counts)
            if not bad_author(c):
                return c, '书名标记'
    # 已知作者正好是书名里被分隔符隔开的一整段（书名_作者 / 【作者】书名）。
    # 旧实现：对每本书把全部已知作者 rfind 一遍（6 万本 × 2 万作者），而且「出现在结尾附近」不要分隔符，
    # 天上的月亮 会被认成作者=月亮。
    segs = [s for s in _TITLE_SPLIT.split(t) if s]
    if len(segs) >= 2:
        order = list(range(len(segs) - 1, 0, -1)) + [0]
        tail_done = False
        for i in order:
            seg = segs[i]
            if _JUNK_FULL.fullmatch(seg) or seg.lower() in NOT_AUTHOR:
                continue                       # 书名_作者_完结：跳过 完结 看前一段
            if i != 0 and tail_done:
                continue
            c = seg if seg in known else _clean_cand(seg, counts)
            if c in known and not bad_author(c):
                rest = [x for j, x in enumerate(segs) if j != i and not _JUNK_FULL.fullmatch(x) and x.lower() not in NOT_AUTHOR]
                if rest:                       # 月亮_完结：去掉「月亮」就没有书名了，那它是书名不是作者
                    return c, '书名分段'
            if i != 0:
                tail_done = True               # 只看最后一个非杂质段和第一段，不扫中间
    return None, None


def glued_known_author(title, known_long: set):
    """书名结尾直接粘着已知作者、中间没有分隔符（XX书名诗无茶）。拿不准，交给 AI。
    known_long：≥3 字且 ≥3 本的作者。"""
    t = re.sub(r'\.(txt|epub)$', '', (title or '').strip(), flags=re.I)
    for k in range(min(8, len(t) - 2), 2, -1):
        if t[-k:] in known_long:
            return t[-k:]
    return None


def infer_new_authors(anon_titles, known: set, min_count=4):
    """同一个词作为尾段 / 首段出现在 ≥min_count 本不同的书名里 → 疑似作者（库里还没有的）。
    返回 {候选: {'n': 本数, 'pos': 'tail'|'head', 'samples': [...]}}。
    首段很可能是系列名（全职高手 第一卷 / 第二卷…），旧实现直接当作者；这里全部标出位置，由调用方决定要不要 AI 复核。"""
    tail, head, samples = defaultdict(set), defaultdict(set), defaultdict(list)
    for t in anon_titles:
        segs = [s for s in _TITLE_SPLIT.split(re.sub(r'\.(txt|epub)$', '', t or '', flags=re.I)) if s]
        while len(segs) > 1 and (_JUNK_FULL.fullmatch(segs[-1]) or segs[-1].lower() in NOT_AUTHOR):
            segs.pop()
        if len(segs) < 2:
            continue
        for seg, store, rest in ((segs[-1], tail, ''.join(segs[:-1])), (segs[0], head, ''.join(segs[1:]))):
            if bad_author(seg) or _STATUS_LIKE.search(seg) or len(seg) > 12:
                continue
            store[seg].add(rest)
            if len(samples[seg]) < 3:
                samples[seg].append(t)
    out = {}
    for pos, store in (('tail', tail), ('head', head)):
        for seg, rests in store.items():
            if len(rests) >= min_count and seg not in known and seg not in out:
                out[seg] = {'n': len(rests), 'pos': pos, 'samples': samples[seg]}
    return out


# ── 正文开头 ────────────────────────────────────────────────────────────────
HEAD_BYTES = 12_000      # 只用得到前 4000 字。旧实现每本读 200KB，13 万本就是 26GB 的磁盘读
_LABEL = re.compile(r'(?:^|[\s》】\]）)|｜])(?:本文|本书|小说)?(?:作者|著者|笔名)\s*[:：]\s*([' + NAME_CH + r'·]{2,16})', re.M)
_HANDLE_PATTERNS = [
    re.compile(r'微博[：:\s]+[@＠]?\s*([' + NAME_CH + r']{2,16})'),
    re.compile(r'(?:lofter|老福特)[：:\s@＠]+([' + NAME_CH + r']{2,16})', re.I),
    re.compile(r'(?:晋江ID|晋江|AO3|豆瓣|知乎|半次元|废文ID|长佩ID)[：:]\s*[@＠]?\s*([' + NAME_CH + r']{2,16})', re.I),
]
_HANDLE_BARE_AT = re.compile(r'[@＠]\s*([' + NAME_CH + r']{2,16})')
_HANDLE_BAD = {'作者', '著者', '晋江', 'lofter', '微博', '老福特', '正文', '简介', '文案', '番外', '完结', '连载',
               'cp', '论坛', '首发', '次发', '废文', 'by', '原创', '同人', '现代', '古代', '主页', '更新', '存稿',
               '专栏', '原作者', '笔名', '晋江id', 'ao3', '豆瓣', '知乎', '半次元', '超话', 'id'}
# 打包 / 推文 / 资源号的水印，不是作者身份
_HANDLE_WATERMARK = re.compile(r'(推文|整理|资源|扫文|推书|搬运|分享|小说|书屋|文库|txt|论坛|公众号|福利|下载|打包|扫书|书单|bot|姬$|君$)', re.I)


def _decode_head(raw: bytes) -> str:
    for enc in ('utf-8', 'gb18030', 'big5', 'utf-16'):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode('utf-8', errors='ignore')


def parse_head(text: str):
    """返回 (正文里写的作者 或 '', [身份标记…])。
    · 「作者：X」只认开头 1500 字里的；原作者（同人文的原著作者）不算——旧实现把它当成本文作者的标记
    · 微博 / lofter / 平台 ID：前 4000 字
    · 光秃秃的 @X：只认前 400 字（正文里 @ 读者、@ 推文号太常见）"""
    head = (text or '')[:4000]
    label = ''
    m = _LABEL.search(head[:1500])
    if m:
        c, _ = core_author(m.group(1).strip('·_'))
        if not bad_author(c) and not _HANDLE_WATERMARK.search(c):
            label = c
    handles = set()
    for pat in _HANDLE_PATTERNS:
        for h in pat.findall(head):
            handles.add(h)
    for h in _HANDLE_BARE_AT.findall(head[:400]):
        handles.add(h)
    good = []
    for h in handles:
        h = h.strip('_-—·')
        if 2 <= len(h) <= 16 and h.lower() not in _HANDLE_BAD and not _HANDLE_WATERMARK.search(h):
            good.append(h)
    return label, sorted(set(good))


def scan_heads(rows, root, cache: dict, on_progress=None, cancelled=None):
    """读每本书开头，抽「作者：」和身份标记。
    rows: [{'id','file_path','file_size','file_ext'}]；cache: {id: (size, label, handles_str)}（上次的结果，文件大小没变就不重读）。
    返回 ({id: (label, [handles])}, [(id, size, label, handles_str)] 需要写回缓存的)。"""
    out, fresh, todo = {}, [], []
    for r in rows:
        c = cache.get(r['id'])
        if c and c[0] == (r['file_size'] or 0):
            out[r['id']] = (c[1] or '', [h for h in (c[2] or '').split('\n') if h])
        else:
            todo.append(r)

    def one(r):
        ext = (r['file_ext'] or '').lower().lstrip('.')
        if ext not in ('txt', 'md', 'text', ''):
            return r, '', []
        try:
            with open(Path(root) / r['file_path'], 'rb') as f:
                raw = f.read(HEAD_BYTES)
        except Exception:
            return r, '', []
        label, handles = parse_head(_decode_head(raw))
        return r, label, handles

    total, done = len(todo), 0
    if todo:
        with _cf.ThreadPoolExecutor(max_workers=min(32, (os.cpu_count() or 4) * 4)) as ex:
            for r, label, handles in ex.map(one, todo):
                done += 1
                out[r['id']] = (label, handles)
                fresh.append((r['id'], r['file_size'] or 0, label, '\n'.join(handles)))
                if on_progress and (done % 500 == 0 or done == total):
                    on_progress(done, total)
                if cancelled and done % 500 == 0 and cancelled():
                    break
    return out, fresh


# ════════════════════════════════════════════════════════════════════════════
# ③ 笔名归一（正文身份标记）
# ════════════════════════════════════════════════════════════════════════════
MAX_AUTHORS_PER_HANDLE = 8
MAX_ANON_CLUSTER = 30


def handle_clusters(books, heads):
    """books: {id: {'author','title'}}（author 是前面几步之后的值）；heads: {id: (label, handles)}。
    返回 (fills, merges, ai_groups, skipped)：
      fills  {book_id: (作者, 规则)}      佚名书补作者
      merges {旧作者: (新作者, 规则)}     有把握的笔名合并
      ai_groups [{'names': [...], 'hint': str}]   拿不准，交给 AI
    旧实现：同一标记下 ≤8 个作者就全部并成出现最多的那个。一个打包号的水印出现在 5 个作者的 5 本书里，
    这 5 个作者就被并成一个人。现在只有「标记就是其中一个作者名」才直接并，其余交给 AI。"""
    by_handle = defaultdict(list)
    for bid, (label, handles) in heads.items():
        if bid not in books:
            continue
        for h in handles:
            by_handle[name_key(h)].append((bid, h))
    fills, merges, ai_groups, skipped = {}, {}, [], 0
    for key, items in by_handle.items():
        if len(items) < 2 or len(key) < 2:
            continue
        disp = items[0][1]
        real = Counter()
        anon_ids = []
        for bid, _h in items:
            a = books[bid]['author']
            if is_anon(a):
                anon_ids.append(bid)
            else:
                real[a] += 1
        if len(real) > MAX_AUTHORS_PER_HANDLE:
            skipped += 1
            continue
        named = next((a for a in real if name_key(a) == key), None)
        if named and len(real) <= 3:
            for a in real:
                if a != named:
                    merges[a] = (named, '正文标记')
            for bid in anon_ids:
                fills[bid] = (named, '正文标记')
            continue
        if len(real) == 1:
            a, n = next(iter(real.items()))
            if n >= 2:
                for bid in anon_ids:
                    fills[bid] = (a, '正文标记')
            continue
        if not real:
            # 全是佚名：没有真实姓名可对照，标记本身就是眼下最好的线索
            if 2 <= len(anon_ids) <= MAX_ANON_CLUSTER and not bad_author(disp):
                for bid in anon_ids:
                    fills.setdefault(bid, (disp, '正文标记'))
            else:
                skipped += 1
            continue
        ai_groups.append({'names': sorted(real), 'hint': '正文里出现同一个标记「%s」' % disp})
    return fills, merges, ai_groups, skipped


# ════════════════════════════════════════════════════════════════════════════
# ④ AI 候选组（作者别名）
# ════════════════════════════════════════════════════════════════════════════
def _norm_title_for_match(t):
    t = clean_title(t or '', '')[0]
    t = re.sub(r'[《》「」\[\]【】()（）\s_\-·,，.。!！?？~～]', '', t)
    return t.lower()


def alias_candidates(books, extra_pairs=(), extra_groups=(), max_group=8):
    """books: {id: {'author','title'}}。返回 [{'names': [...], 'hint': str}]。
    候选来源：同一本书（清理后的书名相同）挂在不同作者名下；一个名字是另一个的开头。
    旧实现的两个问题：
      · 找「一个名字是另一个的开头」时把名字按长度排序、只往后看 400 个——同长度的名字就有几千个，
        长一点的变体根本轮不到，这条规则等于没生效
      · 并查集连成的大组超过 8 个名字整组丢掉，而且只取前 1500 组，没处理的不提示"""
    titles_of = defaultdict(list)
    by_title = defaultdict(set)
    for b in books.values():
        a = b['author']
        if is_anon(a):
            continue
        nt = _norm_title_for_match(b['title'])
        if len(nt) >= 2:
            by_title[nt].add(a)
        if len(titles_of[a]) < 3:
            titles_of[a].append(b['title'] or '')
    pair_ev = defaultdict(lambda: [0, ''])     # (a,b) -> [强度, 说明]
    # v4.8.19 「名下有同名的书」只用来连名字像的（有共同的字）：一本书挂在两个毫不相干的名字下，
    # 多半是同一本书被不同人上传、或者同名的不同书，不是同一个作者。原来照样连成一组交给 AI，
    # 再经过 A→B、B→C 压平，就出现了「稚楚 → 云上浅酌」「淮上 → 三团」这种大作者之间互相串的结果
    _sq = lambda x: set(re.sub(r'[\s\W_]+', '', x.lower()))
    for nt, authors in by_title.items():
        if 1 < len(authors) <= 6:
            al = sorted(authors)
            for i in range(len(al)):
                for j in range(i + 1, len(al)):
                    if not (_sq(al[i]) & _sq(al[j])):
                        continue
                    ev = pair_ev[(al[i], al[j])]
                    ev[0] += 2
                    ev[1] = '名下有同名的书'
    names = set(titles_of)
    for b in names:
        if len(b) < 3:
            continue
        for k in range(2, len(b)):
            a = b[:k]
            if a in names and (len(b) - len(a) <= 6 or re.fullmatch(r'[A-Za-z0-9_\-. ]{1,16}', b[k:])):
                p = (a, b) if a < b else (b, a)
                ev = pair_ev[p]
                ev[0] += 1
                ev[1] = ev[1] or '名字开头相同'
    for a, b, hint in extra_pairs:
        if a != b and a in names and b in names:
            p = (a, b) if a < b else (b, a)
            ev = pair_ev[p]
            ev[0] += 3
            ev[1] = hint
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for (a, b) in pair_ev:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
    comp = defaultdict(set)
    comp_pairs = defaultdict(list)
    for (a, b), ev in pair_ev.items():
        r = find(a)
        comp[r].update((a, b))
        comp_pairs[r].append((a, b, ev))
    groups = []
    for root_, members in comp.items():
        if len(members) <= max_group:
            hints = sorted({ev[1] for _a, _b, ev in comp_pairs[root_] if ev[1]})
            strength = sum(ev[0] for _a, _b, ev in comp_pairs[root_])
            groups.append({'names': sorted(members), 'hint': '；'.join(hints), 's': strength})
        else:
            # 大组不丢：拆成一对一对问
            for a, b, ev in comp_pairs[root_]:
                groups.append({'names': [a, b], 'hint': ev[1], 's': ev[0]})
    for g in extra_groups:
        ns = [n for n in g['names'] if n in names]
        if len(ns) >= 2:
            groups.append({'names': sorted(ns)[:max_group], 'hint': g.get('hint', ''), 's': 3})
    seen, out = set(), []
    for g in sorted(groups, key=lambda g: -g['s']):
        k = '\n'.join(g['names'])
        if k not in seen:
            seen.add(k)
            out.append({'names': g['names'], 'hint': g['hint']})
    return out, titles_of


# ════════════════════════════════════════════════════════════════════════════
# ⑤ 书名清理
# ════════════════════════════════════════════════════════════════════════════
_STATUS = (r'(?:更新?至?\s*\d+\s*章?|更\s*\d+|已?完结(?:\+番外|加番外)?|完本|连载中?|全本|全文|精校版?|精修版?|校对版?|'
           r'无删减版?|未删减版?|未删版?|完整版|修订版|番外全|全文完|完|txt|TXT下载|\d{1,2}[.\-]\d{1,2}(?:[.\-]\d{1,2})?)')
_LEAD_TAG = re.compile(r'^\s*[\[【（(]\s*' + _STATUS + r'(?:\s*[+＋、,，/]\s*' + _STATUS + r')*\s*[\]】）)]\s*', re.I)
_TRAIL_TAG = re.compile(r'\s*[\[【（(]\s*' + _STATUS + r'(?:\s*[+＋、,，/]\s*' + _STATUS + r')*\s*[\]】）)]\s*$', re.I)
# 粘着也能删的（不会是书名的一部分）
_TRAIL_WORD = re.compile(r'[\s_\-—·.+]*(?:\.?txt|TXT下载|精校版|校对版|无删减版?|未删减版?|完结\s*[+＋加]\s*番外|番外全|完整版)\s*$', re.I)
# 必须有分隔符才删的：未完结 / 永不完结 这种书名不能砍
_TRAIL_WORD_SEP = re.compile(r'[\s_\-—·.+]+(?:已完结|完结版?|全本|全文完|精校|完本)\s*$')
_TRAIL_RANGE = re.compile(r'[\s_\-—]+\d{1,4}\s*[-~～]\s*\d{1,4}\s*章?$')
_OPEN = r'\s_\-—·（(\[【'
_NAME_END = r'([' + NAME_CH + r']{2,16})\s*[）)\]】]?\s*$'
# 我的作者大人：没有冒号也没有分隔符的「作者」不是标记
_TRAIL_AUTHOR_COLON = re.compile(r'[' + _OPEN + r']*(?<!原)(?:作者|著者)\s*[:：]\s*' + _NAME_END)
_TRAIL_AUTHOR_SEP = re.compile(r'[' + _OPEN + r']+(?:作者|著者)\s*' + _NAME_END)
_TRAIL_BY = re.compile(r'[' + _OPEN + r']*(?<![A-Za-z])' + _BY + _NAME_END)


def _strip_author_mark(t, author):
    for pat in (_TRAIL_AUTHOR_COLON, _TRAIL_AUTHOR_SEP):
        m = pat.search(t)
        if m and m.start() > 0:
            return t[:m.start()]
    m = _TRAIL_BY.search(t)
    # Stand by me：by 前面得有中文，或者 by 后面正好是这本书的作者
    if m and m.start() > 0 and (has_cjk(t[:m.start()]) or (author and name_key(m.group(1)) == name_key(author))):
        return t[:m.start()]
    return t
# 固定的标签词：括号里只有这些（可以用 + / 、空格连着好几个）就是备注，本地直接删，不用问 AI
_TAG_WORDS = (r'(?:1v1|1vn|nv1|n?p|nph|[2-9]p|h|高h|bl|bg|gl|gb|abo|he|be|oe|sc|总攻|总受|主攻|主受|互攻|双性|双洁|生子|产乳|年上|年下|'
              r'强制|骨科|伪骨科|父子|兄弟|师徒|养成|快穿|穿书|重生|古代|现代|古风|现言|古言|纯爱|耽美|言情|百合|同人|短篇|中篇|长篇|'
              r'甜文|虐文|爽文|肉文|清水|微h|完结|已完结|连载|全本|精校|精修|未删减|无删减)')
_TRAIL_TAGWORDS = re.compile(r'\s*[\[【（(]\s*' + _TAG_WORDS + r'(?:[\s+＋、,，/·]+' + _TAG_WORDS + r')*\s*[\]】）)]\s*$', re.I)
_LEAD_TAGWORDS = re.compile(r'^\s*[\[【（(]\s*' + _TAG_WORDS + r'(?:[\s+＋、,，/·]+' + _TAG_WORDS + r')*\s*[\]】）)]\s*', re.I)
_BOOKMARK = re.compile(r'^\s*《([^《》]{1,60})》')
# 交给 AI 的：开头 / 结尾还有短括号备注（（总攻）[废文]【耽美】），本地分不清是杂质还是书名的一部分
_AI_TITLE = re.compile(r'(^\s*[\[【（(][^\]】）)]{1,12}[\]】）)])|([\[【（(][^\]】）)]{1,12}[\]】）)]\s*$)')
# 书名本来就带的：（上）（2）（第二部）【番外】
_KEEP_BRACKET = re.compile(r'^[\[【（(]\s*(?:[上中下终前后续]|\d{1,3}|[一二三四五六七八九十]+|第.{1,4}[部卷册季篇章]|番外.{0,6}|外传|前传|后传)\s*[\]】）)]$')


_SEG_SEP = ' \t\u3000_-—·@＠'
_BR_OPEN, _BR_CLOSE = '（([【', '）)]】'


def _strip_author_seg(t, a):
    """书名_作者 / 书名（作者）/ 【作者】书名 / 作者_书名：作者必须被分隔符或括号隔开。
    用字符串操作而不是按作者拼正则：13 万本各拼各的正则，光编译就要一分多钟。"""
    t = t.strip()
    if t.endswith(a) and len(t) > len(a) and t[-len(a) - 1] in _SEG_SEP:
        t = t[:-len(a)].rstrip(_SEG_SEP)
    if t and t[-1] in _BR_CLOSE:
        inner_end = len(t) - 1
        i = max(t.rfind(o, 0, inner_end) for o in _BR_OPEN)
        if i >= 0 and t[i + 1:inner_end].strip() == a:
            t = t[:i].rstrip()
    if t and t[0] in _BR_OPEN:
        j = min((k for k in (t.find(c, 1) for c in _BR_CLOSE) if k > 0), default=-1)
        if j > 0 and t[1:j].strip() == a:
            t = t[j + 1:].lstrip()
    if t.startswith(a) and len(t) > len(a) and t[len(a)] in ' \t\u3000_-—·':
        t = t[len(a):].lstrip(' \t\u3000_-—·')
    return t


def clean_title(title, author=''):
    """本地能确定的书名杂质。返回 (新书名, 规则 或 '')。只删不改。"""
    raw = title or ''
    t = raw.strip()
    if not t:
        return raw, ''
    rule = ''
    m = _BOOKMARK.match(t)
    if m:
        rest = t[len(m.group(0)):]
        # 《书名》后面只剩作者 / 状态才整体取书名号里的
        if not rest.strip() or _strip_author_mark('x' + rest, author) == 'x' or _JUNK_FULL.fullmatch(rest.strip()) \
                or (author and name_key(rest) in (name_key(author), name_key('作者' + author), name_key('by' + author))):
            t, rule = m.group(1).strip(), '书名号'
    a = (author or '').strip()
    for _ in range(6):
        before = t
        t = _LEAD_TAG.sub('', t)
        t = _TRAIL_TAG.sub('', t)
        t2 = _LEAD_TAGWORDS.sub('', _TRAIL_TAGWORDS.sub('', t))
        if t2.strip():                         # 整个书名就是一个括号的不动
            t = t2
        t = _TRAIL_WORD.sub('', t)
        t = _TRAIL_WORD_SEP.sub('', t)
        t = _TRAIL_RANGE.sub('', t)
        t = _strip_author_mark(t, a)
        if a and len(a) >= 2 and not is_anon(a):
            t2 = _strip_author_seg(t, a)
            if t2.strip():
                t = t2
        t = t.strip(' \t_-—·')
        if t == before:
            break
    if not t:
        return raw, ''
    if t != raw.strip():
        return t, rule or '去标记'
    return raw, ''


def title_needs_ai(title) -> bool:
    m = _AI_TITLE.search(title or '')
    if not m:
        return False
    return not _KEEP_BRACKET.fullmatch((m.group(1) or m.group(2)).strip())


def is_subseq(short: str, long_: str) -> bool:
    it = iter(long_)
    return all(ch in it for ch in short)


# ════════════════════════════════════════════════════════════════════════════
# AI 提示词
# ════════════════════════════════════════════════════════════════════════════
def prompt_alias(batch, titles_of):
    lines = []
    for k, g in enumerate(batch):
        names = ' | '.join('%s（%s）' % (a, '；'.join(titles_of.get(a, [])[:3])) for a in g['names'])
        lines.append('%d. %s%s' % (k, names, ('　〔%s〕' % g['hint']) if g.get('hint') else ''))
    return ('下面每行是一组中文网络小说的作者名，括号里是他名下的几本书，〔〕里是把他们放在一起的原因。'
            '判断每组里哪些名字是同一个作者（繁简体、大小写、拼音、多了后缀或网站标记、作者名后面粘了「完结」「番外」之类的描述、明显的笔名变体）。'
            '「网络」「合集」「整理」这类不是具体某个人的名字不要和任何人合并。只是名字相似、作品完全不同的不要合并。拿不准就不合并。\n'
            '只输出 JSON 数组，每个元素 {"row":行号,"same":[同一人的名字...],"canonical":"最规范的那个名字"}；'
            '一组里没有同一人就不输出这一行。\n\n' + '\n'.join(lines))


def prompt_new_authors(batch):
    lines = ['%d. %s（%s）' % (k, c, '；'.join(info['samples'][:3])) for k, (c, info) in enumerate(batch)]
    return ('下面每行是从一批网络小说文件名里切出来的一个词，括号里是它所在的几个文件名。'
            '判断这个词是不是作者的笔名。系列名、书名、卷册名、题材、状态词都不是。拿不准算不是。\n'
            '只输出 JSON 数组，每个元素 {"i":序号,"author":true 或 false}。\n\n' + '\n'.join(lines))


def prompt_glued(batch):
    lines = ['%d. %s　疑似作者：%s' % (k, t, a) for k, (bid, t, a) in enumerate(batch)]
    return ('下面每行是一个网络小说文件名，和库里一位已有的作者名。判断文件名是不是「书名 + 作者名」直接拼在一起'
            '（而不是书名本身恰好以这几个字结尾）。拿不准算不是。\n'
            '只输出 JSON 数组，每个元素 {"i":序号,"yes":true 或 false}。\n\n' + '\n'.join(lines))


def prompt_titles(batch):
    return ('下面是网络小说的书名，开头或结尾带着括号备注。删掉不属于书名的备注：网站名、题材标签、攻受属性、更新进度、版本说明'
            '（如「[废文]」「【耽美】」「（总攻）」「（精修）」）。只删不改：不改写、不翻译、不补字；'
            '书名本身的副标题、续作序号（第二部、2、下）、「（上）（下）」要保留；看不出是备注就原样返回。\n'
            '只输出 JSON 数组，每个元素 {"i":序号,"t":"干净书名"}。\n\n'
            + '\n'.join('%d. %s' % (k, t) for k, (bid, t) in enumerate(batch)))


# ════════════════════════════════════════════════════════════════════════════
# v4.8.2：乱码还原；AI 解析（从乱七八糟的文件名里把书名和作者挑出来）
# ════════════════════════════════════════════════════════════════════════════
_MOJI_PAIRS = (('cp1252', 'utf-8'), ('latin1', 'utf-8'), ('cp1252', 'gbk'), ('latin1', 'gbk'), ('gbk', 'utf-8'), ('big5', 'utf-8'), ('cp437', 'gbk'))
_MOJI_HINT = re.compile(r'[\u00c0-\u00ff\u2500-\u257f\ufffd]|锟斤拷')


def _cjk_ratio(s):
    return sum(1 for ch in s if '\u4e00' <= ch <= '\u9fa5') / max(len(s), 1)


def fix_mojibake(s):
    """编码错了的名字（å°è¯´ / 鎴戠殑灏忚 / ╨í╦╡ 这类）试着还原。还原不了返回原样。
    · 带拉丁重音字母 / 制表符的：几种常见的错配挨个试，还原后中文占比要明显更高
    · 全是汉字但其实是 UTF-8 被当成 GBK 读的：按 GBK 编回去再按 UTF-8 解，正常中文这样做几乎必然报错，所以能解开的就是乱码"""
    s = s or ''
    if not s:
        return s
    if not _MOJI_HINT.search(s):
        if has_cjk(s) and len(s) >= 4:
            for tail in ('', '?'):             # 末尾半个字被吃掉时常剩一个 ?
                try:
                    t = (s[:-1] if tail and s.endswith('?') else s).encode('gbk').decode('utf-8')
                except Exception:
                    continue
                if t and _cjk_ratio(t) >= 0.5 and len(t) < len(s):
                    return t
        return s
    best = s
    for a, b in _MOJI_PAIRS:
        try:
            t = s.encode(a).decode(b)
        except Exception:
            continue
        if '\ufffd' in t or _MOJI_HINT.search(t):
            continue
        if _cjk_ratio(t) > max(0.5, _cjk_ratio(best) + 0.2):
            best = t
    return best


def looks_garbled(s) -> bool:
    return bool(_MOJI_HINT.search(s or ''))


_STEM_EXT = re.compile(r'\.(txt|epub|mobi|azw3|pdf|docx?|md|html?)$', re.I)
# 书名里出现这些，说明里面还混着别的东西
_DIRTY = re.compile(r'[_\[\]【】（）()《》「」『』@＠#＃|｜~～※★☆=＝]|\s[-—]\s|—|--|\d{4,}|www\.|\.com|\.net|txt|作者|著$|(?<![A-Za-z])[bB][yY](?![a-z])|'
                    r'完结|番外|全本|精校|未删|无删|连载|更新|整理|校对|首发|文包|合集|下载')


def stem(raw):
    return _STEM_EXT.sub('', (raw or '').strip())


def needs_parse(title, author, raw_title):
    """本地规则洗过之后还不放心的，交给 AI 解析。干净的书名（没有符号、没有状态词）+ 已有作者 → 不发。"""
    t = title or ''
    if looks_garbled(t):
        return False                       # 乱码 AI 也认不出原字，不花这个钱
    tt = t
    for m in list(re.finditer(r'[\[【（(][^\]】）)]*[\]】）)]', t)):
        if _KEEP_BRACKET.fullmatch(m.group(0)):
            tt = tt.replace(m.group(0), '')        # （上）（第二部）是书名本身的
    if _DIRTY.search(tt) or len(t) > 28:
        return True
    if is_anon(author):
        segs = [x for x in _TITLE_SPLIT.split(stem(raw_title)) if x]
        return len(segs) >= 2 or len([x for x in _TITLE_SPLIT.split(t) if x]) >= 2
    return False


def prompt_parse(batch):
    """v4.8.10 省钱：原来每行都发「文件名｜现书名｜现作者」三份，大多数时候书名就是文件名去掉扩展名，等于同一串字发了两遍。
    现在只发文件名；现书名和文件名对不上（乱码还原过、手动改过）时才附上，有作者时才附上作者。说明文字也压短了。"""
    lines = []
    for k, (bid, raw, title, author) in enumerate(batch):
        st = stem(raw)
        line = '%d. %s' % (k, st or title)
        if title and st and not is_subseq(_squash(title), _squash(st)):
            line += '｜现书名：' + title
        if author and not is_anon(author):
            line += '｜作者：' + author
        lines.append(line)
    return ('下面每行是一本中文网络小说的原始文件名（可能附现书名、作者）。文件名里混着作者、网站、进度、完结、标签、版本、日期、编号等杂质。'
            '认出书名和作者：书名只删杂质，不改写不补字，续作序号、副标题、（上）（下）保留；作者必须是行里出现的字，没有就给空字符串；'
            '已附作者的原样返回；看不出就原样返回书名。\n'
            '只输出 JSON 数组，元素 {"i":序号,"t":"书名","a":"作者"}。\n\n' + '\n'.join(lines))


def _squash(s):
    return re.sub(r'\s+', '', s or '')


def accept_parse(raw, title, author, t2, a2, counts=None):
    """AI 解析结果的护栏。返回 (书名 或 None, 作者 或 None)：None 表示这一项不采纳。"""
    src = (_squash(stem(raw)), _squash(title))
    t2 = (t2 or '').strip()
    out_t = None
    if t2 and t2 != title and any(is_subseq(_squash(t2), x) for x in src) and (len(t2) >= 2 or t2 == title):
        out_t = t2
    out_a = None
    if is_anon(author):
        a2 = (a2 or '').strip()
        if a2 and any(_squash(a2) in x for x in src):
            c, _ = core_author(a2, counts or {})
            if not bad_author(c) and _squash(c) != _squash(out_t or title):
                out_a = c
    return out_t, out_a
