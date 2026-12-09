# -*- coding: utf-8 -*-
"""整理 / 查重的回归用例：python scripts/test_tidy.py
不需要启动服务、不需要联网：建一个临时书库，AI 用假的。
每条用例对应一个真实出过的错（或者差点出的错），既有「不该动」的也有「仍然该动」的。
改 tools/tidy_pipeline.py、tools/dedup_library.py、mylib_admin 里的 task_tidy / task_dedup_scan 之后都要跑。"""
import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for sub in ('core', 'server', 'agents', 'tools', 'utils'):
    sys.path.insert(0, str(ROOT / 'mylib' / sub))

import tidy_pipeline as tp          # noqa: E402
import dedup_library as dd          # noqa: E402

FAILS = []


def check(name, got, want):
    if got != want:
        FAILS.append(f'✗ {name}\n    得到 {got!r}\n    应为 {want!r}')


# ── ① 作者名 ────────────────────────────────────────────────────────────────
C = {'淮上': 30, '淮上-补车番': 2, '淮上肉章': 1, '淮上近代架空': 1, 'priest': 40, 'priest完结番外三篇': 1, 'Priest': 2,
     '火风': 9, '火风L': 3, '火风L3p': 1, '火风L换攻': 1, ': 诗无茶': 1, '诗无茶': 50, '诗无茶--': 1, '诗无茶古代': 2,
     '黑猫白袜子_1': 3, '黑猫白袜子': 10, 'by淮上': 1, '某书by淮上': 1, '淮上，强推': 1, '佚名_1': 4, '佚名': 100,
     '缘何故-补番': 2, '缘何故': 5, '关山越NP': 1, '关山越': 4, '江洋大刀': 3, '狄醉山': 8,
     # 下面这些一个都不该动
     'babylon': 3, 'Rubywoo': 2, 'byakuya': 1, '不更新就咕咕': 5, 'Agatha Christie': 4, '村上 春树': 3,
     '用户1234': 2, '7号同学': 1, '8号同学': 1, '2B铅笔': 1, '4B铅笔': 1, 'Li': 2, 'Lin': 3, 'Liu': 1, 'Ann': 1, 'Anna': 2,
     '梦回古代': 20, '梦回': 1}
sure, unsure = tp.normalize_authors(C)
for a, to in {'淮上-补车番': '淮上', '淮上肉章': '淮上', '淮上近代架空': '淮上', 'priest完结番外三篇': 'priest', 'Priest': 'priest',
              '火风L': '火风', '火风L3p': '火风', '火风L换攻': '火风', ': 诗无茶': '诗无茶', '诗无茶--': '诗无茶',
              '诗无茶古代': '诗无茶', '黑猫白袜子_1': '黑猫白袜子', 'by淮上': '淮上', '某书by淮上': '淮上', '淮上，强推': '淮上',
              '佚名_1': '佚名', '缘何故-补番': '缘何故', '关山越NP': '关山越', '江洋大刀': '狄醉山'}.items():
    check('作者名 ' + a, sure.get(a, (None,))[0], to)
for a in ('babylon', 'Rubywoo', 'byakuya', '不更新就咕咕', 'Agatha Christie', '村上 春树', '用户1234', '7号同学', '8号同学',
          '2B铅笔', '4B铅笔', 'Li', 'Lin', 'Liu', 'Ann', 'Anna', '梦回古代', '梦回', '淮上', 'priest'):
    check('作者名不动 ' + a, a in sure, False)
check('梦回古代 交给 AI', ('梦回古代', '梦回', '疑似带杂质') in unsure, True)

# ── ② 书名里的作者 ──────────────────────────────────────────────────────────
K = {'诗无茶', '月亮', '淮上', 'priest', '木苏里'}
for t, want in {'某某书_诗无茶': '诗无茶', '【诗无茶】某某书': '诗无茶', '某某书 作者：诗无茶': '诗无茶', '某某书 作者诗无茶': '诗无茶',
                '某某书by诗无茶': '诗无茶', '某某书 by priest': 'priest', '某某书@木苏里': '木苏里', '某某书_淮上_完结': '淮上',
                '某某书_诗无茶.txt': '诗无茶', '《某某书》作者：新人甲': '新人甲',
                # 不该认的
                '三体—黑暗森林': None, '我和作者谈恋爱': None, 'Stand by me': None, '天上的月亮': None,
                '月亮_完结': None, '作者大大求放过': None, '某某书': None}.items():
    check('书名找作者 ' + t, tp.author_from_title(t, K)[0], want)
check('粘连 交给 AI', tp.glued_known_author('某某书诗无茶', {'诗无茶'}), '诗无茶')
inf = tp.infer_new_authors(['书甲_新人乙', '书乙_新人乙', '书丙_新人乙', '书丁_新人乙',
                            '全职高手 第一卷', '全职高手 第二卷', '全职高手 第三卷', '全职高手 第四卷'], set())
check('词频 尾段', inf.get('新人乙', {}).get('pos'), 'tail')
check('词频 系列名标成首段（要 AI 复核）', inf.get('全职高手', {}).get('pos'), 'head')

# ── 正文开头 ────────────────────────────────────────────────────────────────
check('正文作者', tp.parse_head('《某某书》\n作者：晚风入林\n\n第一章')[0], '晚风入林')
check('原作者不算', tp.parse_head('原作者：priest\n同人文\n第一章')[0], '')
check('作者有话说不算', tp.parse_head('第一章\n作者有话说：今天也要加油')[0], '')
check('作者未知不算', tp.parse_head('作者：未知\n第一章')[0], '')
check('微博标记', tp.parse_head('文案\n微博：@晚风入林\n')[1], ['晚风入林'])
check('微博超话不算', tp.parse_head('去微博超话聊天吧')[1], [])
check('推文号水印不算', tp.parse_head('微博：@每日推文bot\n第一章')[1], [])
check('正文深处的 @ 不算', tp.parse_head('x' * 500 + '感谢 @热心读者 的长评')[1], [])

# ── ③ 笔名归一 ──────────────────────────────────────────────────────────────
B = {1: {'author': '送泥一条鱼', 'title': 'a'}, 2: {'author': '抗病毒口服液', 'title': 'b'}, 3: {'author': '', 'title': 'c'},
     # 打包号水印：5 个作者 5 本书，旧实现会把他们并成一个人
     10: {'author': '甲', 'title': 'x'}, 11: {'author': '乙', 'title': 'y'}, 12: {'author': '丙', 'title': 'z'},
     13: {'author': '丁', 'title': 'w'}, 14: {'author': '戊', 'title': 'v'}}
H = {1: ('', ['送泥一条鱼']), 2: ('', ['送泥一条鱼']), 3: ('', ['送泥一条鱼']),
     10: ('', ['某站ID']), 11: ('', ['某站ID']), 12: ('', ['某站ID']), 13: ('', ['某站ID']), 14: ('', ['某站ID'])}
fills, merges, ai_groups, _ = tp.handle_clusters(B, H)
check('笔名 标记=作者名 → 合并', merges.get('抗病毒口服液', (None,))[0], '送泥一条鱼')
check('笔名 佚名补上', fills.get(3, (None,))[0], '送泥一条鱼')
check('笔名 没有名字联系的不直接并', any(a in merges for a in '甲乙丙丁戊'), False)
check('笔名 没有名字联系的交给 AI', len(ai_groups), 1)

# ── ④ 别名候选 ──────────────────────────────────────────────────────────────
books = {i: {'author': a, 'title': t} for i, (a, t) in enumerate(
    [('淮上', '提灯映桃花'), ('淮上Huaishang', '提灯映桃花'), ('淮上Huaishang', '破云')] +
    [('作者%04d' % k, '书%04d' % k) for k in range(3000)] +        # 几千个同长度的名字
    [('木苏里', '全球高考'), ('木苏里musuli', '判官')])}
groups, _titles = tp.alias_candidates(books)
flat = {tuple(g['names']) for g in groups}
check('候选 同名书', ('淮上', '淮上Huaishang') in flat, True)
check('候选 名字开头相同（旧实现只往后看 400 个同长度的名字，找不到）', ('木苏里', '木苏里musuli') in flat, True)

# ── ⑤ 书名 ──────────────────────────────────────────────────────────────────
for (t, a), want in {('[更92] 我在虫族直播', ''): '我在虫族直播', ('【完结】某某书', ''): '某某书', ('某某书.txt', ''): '某某书',
                     ('某某书 完结+番外', ''): '某某书', ('某某书（完结）', ''): '某某书', ('某某书_诗无茶', '诗无茶'): '某某书',
                     ('【诗无茶】某某书', '诗无茶'): '某某书', ('某某书 作者：诗无茶', '诗无茶'): '某某书',
                     ('《某某书》作者：诗无茶', '诗无茶'): '某某书', ('某某书by诗无茶', '诗无茶'): '某某书',
                     ('某某书 1-67', ''): '某某书', ('某某书 精校版', ''): '某某书',
                     # 不该动
                     ('未完结', ''): '未完结', ('我的作者大人', ''): '我的作者大人', ('Stand by me', ''): 'Stand by me',
                     ('某某书2', ''): '某某书2', ('某某书（上）', ''): '某某书（上）', ('某某书 第二部', ''): '某某书 第二部',
                     ('诗无茶', '诗无茶'): '诗无茶', ('某某书（精神病院）', ''): '某某书（精神病院）',
                     # 固定标签本地删（v4.7.6 是花钱让 AI 删的）
                     ('娇气A他年老色衰（1v1）', ''): '娇气A他年老色衰', ('帽子屋（np）', ''): '帽子屋', ('某某书（总攻）', ''): '某某书',
                     ('【耽美】某某书（1v1+年上）', ''): '某某书', ('某某书(ABO、生子)', ''): '某某书', ('（重生）', ''): '（重生）'}.items():
    check('书名 ' + t, tp.clean_title(t, a)[0], want)
check('书名（精神病院）交给 AI', tp.title_needs_ai('某某书（精神病院）'), True)
check('书名（上）不交给 AI', tp.title_needs_ai('某某书（上）'), False)

# ── 乱码、AI 解析的护栏 ──────────────────────────────────────────────────────
check('乱码 utf8 当 latin1', tp.fix_mojibake('小说'.encode('utf-8').decode('latin1')), '小说')
def _as_gbk(x):
    try:
        return x.encode('utf-8').decode('gbk')
    except Exception:
        return None
_src = next(x for x in ('全球高考', '我的小说', '判官判官', '某某某某', '提灯映桃花呀') if _as_gbk(x))
check('乱码 utf8 当 gbk', tp.fix_mojibake(_as_gbk(_src)), _src)
check('乱码 gbk 当 latin1', tp.fix_mojibake('提灯映桃花'.encode('gbk').decode('latin1')), '提灯映桃花')
check('正常书名不动', tp.fix_mojibake('提灯映桃花'), '提灯映桃花')
check('解析 干净的不发', tp.needs_parse('提灯映桃花', '淮上', '提灯映桃花.txt'), False)
check('解析 书名第二部不发', tp.needs_parse('某某书 第二部', '淮上', 'x.txt'), False)
check('解析 带符号的发', tp.needs_parse('2024.7.19_某某书#整理版', '淮上', 'x.txt'), True)
check('解析 佚名且文件名分段的发', tp.needs_parse('某某书', '', '某某书-新人丙.txt'), True)
R = '[废文]2024-07 某某书（1v1 he）by 新人丙【完结+番外】整理：某某姬.txt'
check('护栏 正常结果采纳', tp.accept_parse(R, R[:-4], '', '某某书', '新人丙'), ('某某书', '新人丙'))
check('护栏 AI 编的作者不要', tp.accept_parse(R, R[:-4], '', '某某书', '鲁迅'), ('某某书', None))
check('护栏 AI 改写的书名不要', tp.accept_parse(R, R[:-4], '', '某某之书', '新人丙'), (None, '新人丙'))
check('护栏 已有作者不换', tp.accept_parse(R, R[:-4], '淮上', '某某书', '新人丙'), ('某某书', None))
check('护栏 把书名当作者不要', tp.accept_parse('某某书.txt', '某某书', '', '某某书', '某某书'), (None, None))

# ── 查重：包含关系 ──────────────────────────────────────────────────────────
mk = lambda t, wc, a='甲某': {'title': t, 'word_count': wc, 'author': a}
check('查重 春天 / 春天的故事 不是一本', len(dd._cluster_by_title([mk('春天', 800000), mk('春天的故事', 850000)])), 0)
check('查重 某书 / 某书精修版 是一本', len(dd._cluster_by_title([mk('某书', 800000), mk('某书新版', 850000)])), 1)
check('查重 某书 / 某书by甲某 是一本', len(dd._cluster_by_title([mk('某书', 800000), mk('某书by甲某', 850000)])), 1)
check('查重 某书 / 某书2 是续作', len(dd._cluster_by_title([mk('某书', 800000), mk('某书2', 850000)])), 0)
check('查重 改过名、字数几乎一样', len(dd._cluster_by_title([mk('春天', 800000), mk('春天的故事', 801000)])), 1)


# ── 整条流水线：临时书库 + 假 AI ────────────────────────────────────────────
def e2e():
    import mylib_admin as adm
    from mylib_core import Library
    import migrate_db
    tmp = Path(tempfile.mkdtemp(prefix='mylib_test_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        n = [0]

        def add(title, author, body='第一章\n正文正文正文\n', raw=None, wc=None, size_pad=0):
            n[0] += 1
            rel = f'books/x/{n[0]}.txt'
            text = body + ('字' * size_pad)
            (tmp / rel).write_text(text, encoding='utf-8')
            sz = (tmp / rel).stat().st_size
            cur = lib.conn.execute(
                '''INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time)
                   VALUES(?,?,?,?,?,?,?,?,?,?)''',
                (title, author, raw or title + '.txt', rel, sz, 'txt', f'h{n[0]}', f'r{n[0]}', len(text) if wc is None else wc, '2026-01-01'))
            return cur.lastrowid

        ids = {}
        for k in range(6):
            add(f'淮上的书{k}', '淮上')
        ids['junk'] = add('提灯', '淮上-补车番')
        ids['mark'] = add('某书 作者：淮上', '佚名')
        ids['seg'] = add('另一本_淮上', '')
        ids['label'] = add('第三本', '', body='《第三本》\n作者：晚风入林\n第一章\n')
        ids['amb'] = add('天上的月亮', '佚名')
        add('月亮的书', '月亮'); add('月亮的书2', '月亮')
        ids['alias_a'] = add('破云', '淮上Huaishang'); add('破云', '淮上', body='别的内容')
        ids['no_merge'] = add('重生', '网络')
        add('重生', '甲某某')
        ids['t_ai'] = add('某某书（废文首发）', '乙某某')
        ids['t_keep'] = add('某某书（上）', '乙某某')
        ids['t_local'] = add('[更92] 直播', '丙某某')
        ids['mess'] = add('[某站]0719 乱七八糟的书 he 新人丙 整理版', '', raw='[某站]0719 乱七八糟的书 he 新人丙 整理版.txt')
        ids['moji'] = add('提灯映桃花'.encode('utf-8').decode('latin1'), '淮上')
        ids['old'] = add('旧版预览过的书（某某备注很长很长）', '辛某某')
        (tmp / '_task_state.json').write_text(json.dumps({'ai_clean_1': {'kind': 'ai_clean', 'status': 'done', 'detail': {'plan': {
            'authors': [], 'titles': [{'id': ids['old'], 'from': '旧版预览过的书（某某备注很长很长）', 'to': '旧版预览过的书'}]}}}}, ensure_ascii=False), encoding='utf-8')
        ids['wan'] = add('拖进来的书', '丁某某', wc=3, size_pad=20000)        # 字数按「万字」存的
        ids['read_small'] = add('有划线的书', '戊某某', size_pad=12000)       # 小一点，但有阅读痕迹
        ids['read_big'] = add('有划线的书', '戊某某', size_pad=13000)
        ids['anon_short'] = add('归来', '', size_pad=15000)                   # 佚名短篇
        ids['real_long'] = add('归来', '己某某', size_pad=200000)             # 同名长篇，不是一本
        lib.conn.execute('INSERT INTO reading_progress(book_id, position, percentage) VALUES(?,?,?)', (ids['read_small'], 300, 12.0))
        lib.conn.commit()

        calls = []

        real_ai_json = adm._ai_json

        def fake_ai(cfg, prompt, max_tokens=3000):
            calls.append(prompt[:20])
            if '同一个作者' in prompt:
                out = []
                for line in prompt.split('\n\n', 1)[1].split('\n'):
                    row = int(line.split('.', 1)[0])
                    if '淮上Huaishang' in line and '淮上（' in line:
                        out.append({'row': row, 'same': ['淮上', '淮上Huaishang'], 'canonical': '淮上'})
                    if '网络（' in line:      # 故意乱答：把「网络」和真人并一起，canonical 给一个组里没有的名字
                        out.append({'row': row, 'same': ['网络', '甲某某'], 'canonical': '不存在的名字'})
                return out
            if '原始文件名' in prompt:
                out = []
                for line in prompt.split('\n\n', 1)[1].split('\n'):
                    i = int(line.split('.', 1)[0])
                    if '乱七八糟' in line:
                        out.append({'i': i, 't': '乱七八糟的书', 'a': '新人丙'})
                    elif '废文首发' in line:
                        out.append({'i': i, 't': '某某书', 'a': ''})
                    else:
                        out.append({'i': i, 't': '被AI改写的书名', 'a': '鲁迅'})
                return out
            if '括号备注' in prompt:
                out = []
                for line in prompt.split('\n\n', 1)[1].split('\n'):
                    i, t = line.split('. ', 1)
                    out.append({'i': int(i), 't': t.replace('（废文首发）', '') if '废文首发' in t else '被AI改写的书名'})
                return out
            return []

        adm._ai_json = fake_ai
        t = adm.Task('t1', 'tidy')
        adm.task_tidy(t, tmp, {'api_key': 'x'})
        c = lib.conn
        g = lambda bid, col: c.execute(f'SELECT {col} FROM books WHERE id=?', (bid,)).fetchone()[0]
        check('流水线 去杂质', g(ids['junk'], 'author'), '淮上')
        check('流水线 书名标记', (g(ids['mark'], 'author'), g(ids['mark'], 'title')), ('淮上', '某书'))
        check('流水线 书名分段', (g(ids['seg'], 'author'), g(ids['seg'], 'title')), ('淮上', '另一本'))
        check('流水线 正文作者', g(ids['label'], 'author'), '晚风入林')
        check('流水线 天上的月亮 不认成 月亮', g(ids['amb'], 'author'), '佚名')
        # v4.8.21 名字后面加了一段拼音 / 英文（≥4 个字母，或者两边有同一本书）：同一个人
        check('流水线 名字写法合并', g(ids['alias_a'], 'author'), '淮上')
        check('流水线 AI 乱答不采纳', g(ids['no_merge'], 'author'), '网络')
        check('流水线 AI 书名', g(ids['t_ai'], 'title'), '某某书')
        check('流水线 AI 解析 书名 + 作者', (g(ids['mess'], 'title'), g(ids['mess'], 'author')), ('乱七八糟的书', '新人丙'))
        check('流水线 乱码还原', g(ids['moji'], 'title'), '提灯映桃花')
        check('流水线 旧版预览结果捞回来', g(ids['old'], 'title'), '旧版预览过的书')
        check('流水线 AI 改写被拦', g(ids['t_keep'], 'title'), '某某书（上）')
        check('流水线 本地书名', g(ids['t_local'], 'title'), '直播')
        check('流水线 修正字数', g(ids['wan'], 'word_count') > 10000, True)
        run_id = t.detail.get('run_id')
        check('流水线 有流水', bool(run_id), True)
        # 再跑一次：问过的不再问，没有新改动
        n_calls = len(calls)
        t2 = adm.Task('t2', 'tidy')
        adm.task_tidy(t2, tmp, {'api_key': 'x'})
        check('再跑一次 不重复问 AI', len(calls), n_calls)
        check('再跑一次 没有新改动', (t2.detail['authors'], t2.detail['titles']), (0, 0))
        # 单条撤销、整次撤销
        adm.tidy_undo(c, run_id, 'author', '淮上Huaishang', '淮上')
        check('撤销一条', g(ids['alias_a'], 'author'), '淮上Huaishang')
        check('撤销一条不影响别的', g(ids['junk'], 'author'), '淮上')
        adm.tidy_undo(c, run_id)
        check('整次撤销', (g(ids['junk'], 'author'), g(ids['mark'], 'title'), g(ids['t_local'], 'title')),
              ('淮上-补车番', '某书 作者：淮上', '[更92] 直播'))
        # 没配 AI：本地规则照跑，拿不准的计数
        # 数据库里的 AI 记录没了（写不进去 / 出错），书库目录下的 tidy_ai.jsonl 里还有：不接 AI 也能把问过的补回来
        c.execute('DELETE FROM tidy_ai_cache'); c.commit()
        check('AI 记录文件在', (tmp / '_logs' / 'tidy_ai.jsonl').exists(), True)
        tf = adm.Task('tf', 'tidy'); adm.task_tidy(tf, tmp, {})
        check('AI 记录从文件补回来（没接 AI、没再花钱）', len(calls), n_calls)
        adm.tidy_undo(c, tf.detail.get('run_id') or 0)
        # 别的连接占着写锁：等它放开再继续，不报 database is locked
        import sqlite3 as _sq, threading as _th, time as _tm
        other = _sq.connect(str(tmp / 'library.db'), check_same_thread=False)
        other.execute('BEGIN IMMEDIATE')
        _th.Thread(target=lambda: (_tm.sleep(3), other.rollback(), other.close()), daemon=True).start()
        tl = adm.Task('tl', 'tidy'); adm.task_tidy(tl, tmp, {})
        check('数据库被占用时等待后完成', tl.detail.get('books', 0) > 0, True)
        adm.tidy_undo(c, tl.detail.get('run_id') or 0)
        t3 = adm.Task('t3', 'tidy')
        c.execute('DELETE FROM tidy_ai_cache'); c.commit(); (tmp / '_logs' / 'tidy_ai.jsonl').unlink()
        adm.task_tidy(t3, tmp, {})
        check('没配 AI 本地照跑', g(ids['junk'], 'author'), '淮上')
        check('没配 AI 也能并名字写法（不靠 AI）', g(ids['alias_a'], 'author'), '淮上')

        # AI 一直失败（比如回复被截断）：连续 3 批就停，不把整库都发一遍
        for k in range(400):
            add(f'书{k}（某站首发{k}）', '庚某某')
        lib.conn.commit()
        sent = []

        def broken_ai(cfg, prompt, max_tokens=3000):
            sent.append(1)
            raise RuntimeError('回复被截断')
        adm._ai_json = broken_ai
        t5 = adm.Task('t5', 'tidy')
        adm.task_tidy(t5, tmp, {'api_key': 'x'})
        check('熔断 400 本本来要发 8 批以上，失败 3 批后停（已经在路上的最多再多 4 批），后面几步也不发', len(sent) <= 7, True)
        check('熔断 原因显示出来', '回复被截断' in t5.message, True)
        check('熔断 失败的不记成已判断', c.execute("SELECT COUNT(*) FROM tidy_ai_cache WHERE k LIKE 'parse%书%'").fetchone()[0], 0)
        adm._ai_json = fake_ai

        # 步骤清单、修正字数不重复读
        check('步骤清单 都收尾了', {x['state'] for x in t.detail['steps']} <= {'done', 'off'}, True)
        check('修正字数 读过的打了标记', c.execute("SELECT COUNT(*) FROM tidy_mark WHERE k='wc'").fetchone()[0] >= 1, True)
        # 点了停止：已经问出来的照样写库
        c.execute('DELETE FROM tidy_ai_cache'); c.commit()
        bid_stop = add('[某站]0720 停止前问到的书 he 新人丙 整理版', '', raw='[某站]0720 停止前问到的书 he 新人丙 整理版.txt'); lib.conn.commit()
        t6 = adm.Task('t6', 'tidy')

        def ai_then_stop(cfg, prompt, max_tokens=3000):
            out = fake_ai(cfg, prompt.replace('停止前问到的书', '乱七八糟的书'), max_tokens)
            for it in out:
                if it.get('t') == '乱七八糟的书':
                    it['t'] = '停止前问到的书'
            if '停止前问到的书' in prompt:
                t6.cancel()
            return out
        adm._ai_json = ai_then_stop
        adm.task_tidy(t6, tmp, {'api_key': 'x'})
        check('停止 已问到的写进库了', (g(bid_stop, 'title'), g(bid_stop, 'author')), ('停止前问到的书', '新人丙'))

        # v4.8.7 截断：一批太大被截断时拆小重发，不整批作废、不触发熔断
        c.execute('DELETE FROM tidy_ai_cache'); c.commit()
        bid_cut = add('[某站]0801 截断也要问到的书 he 新人丁 整理版', '', raw='[某站]0801 截断也要问到的书 he 新人丁 整理版.txt')
        for k in range(8):
            add(f'[某站]08{k:02d} 凑数的书{k} he 某人 整理版', '', raw=f'[某站]08{k:02d} 凑数的书{k} he 某人 整理版.txt')
        lib.conn.commit()
        cut_sizes = []

        def ai_truncates_big(cfg, prompt, max_tokens=3000):
            n_lines = prompt.rsplit('\n\n', 1)[-1].count('\n') + 1
            cut_sizes.append(n_lines)
            if n_lines > 4:
                raise adm.AiTruncated('回复被截断', True)
            out = fake_ai(cfg, prompt.replace('截断也要问到的书', '乱七八糟的书'), max_tokens)
            for it in out:
                if it.get('t') == '乱七八糟的书':
                    it['t'] = '截断也要问到的书'
                    it['a'] = '新人丁'
            return out
        adm._ai_json = ai_truncates_big
        t7 = adm.Task('t7', 'tidy')
        adm.task_tidy(t7, tmp, {'api_key': 'x'})
        check('截断 拆小重发后问到了', (g(bid_cut, 'title'), g(bid_cut, 'author')), ('截断也要问到的书', '新人丁'))
        check('截断 拆小重发过', min(cut_sizes) <= 4 < max(cut_sizes), True)
        check('截断 没有熔断', getattr(t7, '_ai_dead', False), False)
        adm._ai_json = fake_ai

        # v4.8.8 两张卡片分开：AI 整理只写 AI 的改动、不调本地读文件；本地整理不调 AI
        c.execute('DELETE FROM tidy_ai_cache'); c.commit()
        bid_ai = add('[某站]0901 只给AI的书 he 新人戊 整理版', '', raw='[某站]0901 只给AI的书 he 新人戊 整理版.txt')
        bid_loc = add('只给本地的书', '淮上-补车番')
        lib.conn.commit()

        def ai_named(cfg, prompt, max_tokens=3000):
            out = fake_ai(cfg, prompt.replace('只给AI的书', '乱七八糟的书'), max_tokens)
            for it in out:
                if it.get('t') == '乱七八糟的书':
                    it['t'], it['a'] = '只给AI的书', '新人戊'
            return out
        adm._ai_json = ai_named
        ta = adm.Task('ta', 'tidy')
        adm.task_tidy(ta, tmp, {'api_key': 'x'}, 'ai')
        check('分开 AI 整理写了 AI 的结果', (g(bid_ai, 'title'), g(bid_ai, 'author')), ('只给AI的书', '新人戊'))
        check('分开 AI 整理不写本地规则的改动', g(bid_loc, 'author'), '淮上-补车番')
        sent_local = []
        adm._ai_json = lambda *a, **k: sent_local.append(1) or []
        tl2 = adm.Task('tl2', 'tidy')
        adm.task_tidy(tl2, tmp, {'api_key': 'x'}, 'local')
        check('分开 本地整理不调 AI', len(sent_local), 0)
        check('分开 本地整理写了本地规则的改动', g(bid_loc, 'author'), '淮上')
        adm._ai_json = fake_ai

        # v4.8.8 请求里关掉思考；接口不认这个参数就去掉重发
        import urllib.request, urllib.error
        real_open = urllib.request.urlopen
        seen = []

        class _Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_open(req, timeout=0):
            body = json.loads(req.data.decode('utf-8'))
            seen.append('thinking' in body)
            if 'thinking' in body and len(seen) == 1:
                raise urllib.error.HTTPError(req.full_url, 400, 'Bad Request', {}, io.BytesIO(b'{"error":"unknown field thinking"}'))
            return _Resp(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': '[{"i":0}]'}}]}).encode())
        urllib.request.urlopen = fake_open
        try:
            adm._NO_THINK_UNSUPPORTED.clear()
            res = real_ai_json({'api_key': 'x', 'base_url': 'http://t'}, 'p', 8000)
        finally:
            urllib.request.urlopen = real_open
        check('思考 先带 thinking=disabled，接口不认就去掉重发', (seen, res), ([True, False], [{'i': 0}]))

        # v4.8.9 余额不足（402）：一次就停，任务按出错收尾，不再一批批白发
        c.execute('DELETE FROM tidy_ai_cache'); c.commit()
        for k in range(6):
            add(f'[某站]10{k:02d} 没钱的书{k} he 某人 整理版', '', raw=f'[某站]10{k:02d} 没钱的书{k} he 某人 整理版.txt')
        lib.conn.commit()
        poor = []

        def ai_poor(cfg, prompt, max_tokens=3000):
            poor.append(1)
            raise adm.AiFatal(adm._FATAL_HTTP[402])
        adm._ai_json = ai_poor
        tp_ = adm.Task('tp', 'tidy')
        try:
            adm.task_tidy(tp_, tmp, {'api_key': 'x'}, 'ai')
            raised = ''
        except RuntimeError as e:
            raised = str(e)
        check('余额不足 任务报错并写明原因', '余额不足' in raised, True)
        check('余额不足 最多就并发的那几批', len(poor) <= adm.TIDY_AI_WORKERS, True)
        adm._ai_json = fake_ai

        # v4.8.10 模型还在思考：第一次看到就停（不再截断→拆小→重发→又思考）
        def think_open(req, timeout=0):
            return _Resp(json.dumps({'usage': {'prompt_tokens': 100, 'completion_tokens': 900, 'completion_tokens_details': {'reasoning_tokens': 850}},
                                     'choices': [{'finish_reason': 'stop', 'message': {'content': '[]', 'reasoning_content': '嗯……'}}]}).encode())
        urllib.request.urlopen = think_open
        try:
            try:
                real_ai_json({'api_key': 'x', 'base_url': 'http://t2'}, 'p', 500)
                th = ''
            except adm.AiFatal as e:
                th = str(e)
        finally:
            urllib.request.urlopen = real_open
        check('思考 一看到就停', '思考' in th, True)
        check('用量 记下了思考的 token', adm._USAGE['think'] >= 850, True)

        # v4.8.10 一次最多问这么多条，剩下的下次接着问
        c.execute('DELETE FROM tidy_ai_cache'); c.commit()
        asked = []

        def ai_count(cfg, prompt, max_tokens=3000):
            asked.append(prompt.rsplit('\n\n', 1)[-1].count('\n') + 1)
            return fake_ai(cfg, prompt, max_tokens)
        adm._ai_json = ai_count
        tb = adm.Task('tb', 'tidy')
        adm.task_tidy(tb, tmp, {'api_key': 'x', 'tidy_max_items': 5}, 'ai')
        check('分轮 每轮最多问 5 条、自动接着下一轮', (max(asked) <= 5, getattr(tb, '_round', 0) >= 2), (True, True))
        check('分轮 问完了才停', '还有' in tb.message, False)

        # v4.8.14 一轮里接口出错熔断了：歇一会儿重试，接着问完（余额不足、停止才真停）
        c.execute('DELETE FROM tidy_ai_cache'); c.commit()
        flaky = {'n': 0}
        for k in range(12):
            add(f'[某站]11{k:02d} 重试的书{k} he 某人 整理版', '', raw=f'[某站]11{k:02d} 重试的书{k} he 某人 整理版.txt')
        lib.conn.commit()

        def ai_flaky(cfg, prompt, max_tokens=3000):
            flaky['n'] += 1
            if flaky['n'] <= 3:
                raise RuntimeError('HTTP 503 Service Unavailable')
            return fake_ai(cfg, prompt, max_tokens)
        adm._ai_json = ai_flaky
        tr = adm.Task('tr', 'tidy'); tr._test_fast = True
        adm.task_tidy(tr, tmp, {'api_key': 'x', 'tidy_max_items': 5}, 'ai')
        check('重试 接口出错后自动重试并问完', ('秒后重试' in ' '.join(tr.logs), '还有' in tr.message), (True, False))
        adm._ai_json = fake_ai
        adm._ai_json = fake_ai
        adm._ai_json = fake_ai
        # 原处残留：内容和书库里完全相同才删
        outside = Path(tempfile.mkdtemp(prefix='mylib_src_'))
        same, diff = outside / 'same.txt', outside / 'diff.txt'
        rel = c.execute('SELECT file_path FROM books WHERE id=?', (ids['junk'],)).fetchone()[0]
        same.write_bytes((tmp / rel).read_bytes()); diff.write_text('别的内容', encoding='utf-8')
        import hashlib
        c.execute('UPDATE books SET raw_hash=? WHERE id=?', (hashlib.sha256(same.read_bytes()).hexdigest(), ids['junk']))
        for fp in (same, diff):
            c.execute("INSERT INTO import_log(timestamp, source_path, action, file_name) VALUES('x', ?, 'imported', ?)", (str(fp), fp.name))
        c.commit()
        t7 = adm.Task('t7', 'clean_sources'); adm.task_clean_sources(t7, tmp, False)
        check('原处残留 预览不删', (t7.detail['files'], same.exists()), (1, True))
        # 扫整个目录：记录里没有的副本也能找到
        deep = outside / 'a' / 'b'; deep.mkdir(parents=True)
        (deep / '随便什么名字.txt').write_bytes(same.read_bytes()); (deep / '不相干.txt').write_text('x' * 999, encoding='utf-8')
        c.execute('UPDATE books SET file_size=? WHERE id=?', (same.stat().st_size, ids['junk'])); c.commit()
        t9 = adm.Task('t9', 'clean_sources'); adm.task_clean_sources(t9, tmp, True, str(deep))
        check('扫目录 改了名的副本也删、不相干的留', ((deep / '随便什么名字.txt').exists(), (deep / '不相干.txt').exists()), (False, True))
        # 去重时的自动模式：不填目录，扫入库记录里的来源目录——同目录下记录里没有的副本也删
        (outside / '没记录的副本.txt').write_bytes(same.read_bytes())
        t8 = adm.Task('t8', 'clean_sources'); adm.task_clean_sources(t8, tmp, True, 'auto')
        check('自动模式 来源目录里没记录的副本也删', (outside / '没记录的副本.txt').exists(), False)
        check('原处残留 相同的删、不同的留、书库里的不动', (same.exists(), diff.exists(), (tmp / rel).exists()), (False, True, True))
        shutil.rmtree(outside, ignore_errors=True)

        # 查重：核对正文
        story = ''.join('第%d段，这是正文里各不相同的一句话，编号%d。\n' % (k, k * 7919) for k in range(3000))
        def addtxt(title, author, text, enc='utf-8'):
            n[0] += 1
            rel = f'books/x/{n[0]}.txt'
            (tmp / rel).write_bytes(text.encode(enc))
            return lib.conn.execute('''INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time)
                VALUES(?,?,?,?,?,?,?,?,?,?)''', (title, author, title, rel, (tmp / rel).stat().st_size, 'txt', f'h{n[0]}', f'r{n[0]}',
                                                 len(text.replace('\n', '')), 'x')).lastrowid
        ids['full_gbk'] = addtxt('编码不同的书', '壬某某', story, 'gb18030')                    # 全本，GBK：字节少
        ids['part_utf8'] = addtxt('编码不同的书', '壬某某', story[:int(len(story) * 0.85)])      # 残本，UTF-8：字节反而多
        other = ''.join('另一本书的第%d句，内容完全不一样%d。\n' % (k, k * 104729) for k in range(2700))
        ids['same_a'] = addtxt('撞名的书', '癸某某', story)
        ids['same_b'] = addtxt('撞名的书', '癸某某', other)                                      # 同作者同名、字数接近，其实是另一本
        # v4.8.11 几本不相干的空书：内容指纹一样，但不是重复
        for k, tt in enumerate(['空书甲', '空书乙', '空书丙']):
            n[0] += 1
            rel = f'books/x/{n[0]}.txt'
            (tmp / rel).write_bytes(b'')
            ids['empty%d' % k] = lib.conn.execute('''INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time)
                VALUES(?,?,?,?,?,?,?,?,?,?)''', (tt, '某', tt, rel, 0, 'txt', 'EMPTYHASH', f'e{k}', 0, 'x')).lastrowid
        # v4.8.11 同名、一本不是 txt（核对不了正文）：不再按字数猜，两本都留
        n[0] += 1
        rel = f'books/x/{n[0]}.epub'
        (tmp / rel).write_bytes(b'PK' + b'x' * 200000)
        ids['epub_big'] = lib.conn.execute('''INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time)
            VALUES(?,?,?,?,?,?,?,?,?,?)''', ('核对不了的书', '子某', '核对不了的书', rel, 200002, 'epub', 'ep1', 'ep1', 60000, 'x')).lastrowid
        ids['txt_small'] = addtxt('核对不了的书', '子某', story[:20000])
        # v4.8.12 短的那本结尾多了番外：不能当成「被包含」清掉
        tail = ''.join('番外第%d句，只有这一版才有的结尾%d。\n' % (k, k * 31337) for k in range(150))
        ids['long_noextra'] = addtxt('结尾不同的书', '丑某', story)
        ids['short_extra'] = addtxt('结尾不同的书', '丑某', story[:int(len(story) * 0.9)] + tail)
        lib.conn.commit()
        # 查重
        t4 = adm.Task('t4', 'dedup_scan')
        adm.task_dedup_scan_legacy(t4, tmp)
        pv = t4.detail['preview']
        grp = next((p for p in pv if p['keep']['title'] == '有划线的书'), None)
        check('查重 有划线的两本进了一组', bool(grp), True)
        if grp:
            # v4.8.13 留最全的那本；阅读痕迹在去重时搬过去（见下面「迁移」用例）
            check('查重 留最全的（阅读痕迹会搬过去，不再为它留残本）', grp['keep']['id'], ids['read_big'])
        removed = {b['id'] for p in pv for b in p['remove']}
        kept = {p['keep']['id'] for p in pv}
        check('查重 GBK 全本保留、UTF-8 残本清理（原来按文件大小会选反）', (ids['full_gbk'] in kept, ids['part_utf8'] in removed), (True, True))
        check('查重 同名但内容对不上的两本都留', ids['same_a'] in removed or ids['same_b'] in removed, False)
        check('查重 佚名短篇《归来》不被同名长篇清掉', ids['anon_short'] in removed, False)
        check('查重 结尾多了番外的短本不清', ids['short_extra'] in removed, False)
        # v4.8.13 去重时划线 / 书签 / 进度搬到保留版，位置按原文重新对上
        if True:
            for tb in ('highlights', 'bookmarks', 'reading_progress', 'reading_notes'):
                lib.conn.execute(f'DELETE FROM {tb}')
            preface = ''.join('新版前言第%d句，旧版没有这一段%d。\n' % (k, k * 7) for k in range(400))
            ids['mv_old'] = addtxt('迁移测试书', '寅某', story[:int(len(story) * 0.7)])
            ids['mv_new'] = addtxt('迁移测试书', '寅某', preface + story)
            sent = '第1500段，这是正文里各不相同的一句话，编号%d。' % (1500 * 7919)
            old_txt = adm._reader_text(tmp / lib.conn.execute('SELECT file_path FROM books WHERE id=?', (ids['mv_old'],)).fetchone()[0])
            new_txt = adm._reader_text(tmp / lib.conn.execute('SELECT file_path FROM books WHERE id=?', (ids['mv_new'],)).fetchone()[0])
            op = old_txt.find(sent)
            lib.conn.execute('INSERT INTO highlights(book_id, position, text) VALUES(?,?,?)', (ids['mv_old'], op, sent))
            lib.conn.execute('INSERT INTO bookmarks(book_id, position, percentage, label) VALUES(?,?,?,?)', (ids['mv_old'], op, 0.5, '书签'))
            lib.conn.execute('INSERT INTO reading_progress(book_id, position, percentage) VALUES(?,?,?)', (ids['mv_old'], op, 50))
            lib.conn.execute('UPDATE books SET is_favorite=1, rating=5 WHERE id=?', (ids['mv_old'],))
            lib.conn.commit()
            ts = adm.Task('ts', 'dedup_scan'); adm.task_dedup_scan_legacy(ts, tmp)
            grp2 = next((p for p in ts.detail['preview'] if p['keep']['title'] == '迁移测试书'), None)
            check('迁移 保留新版（更全）', grp2 and grp2['keep']['id'], ids['mv_new'])
            ta2 = adm.Task('ta2', 'dedup_apply'); adm.task_dedup_apply(ta2, tmp, ts)
            c2 = adm._lib_conn(tmp / 'library.db', row=True)
            hl = c2.execute('SELECT book_id, position FROM highlights WHERE text=?', (sent,)).fetchone()
            bm = c2.execute('SELECT book_id, position FROM bookmarks').fetchone()
            pr = c2.execute('SELECT book_id, position FROM reading_progress').fetchone()
            fv = c2.execute('SELECT is_favorite, rating FROM books WHERE id=?', (ids['mv_new'],)).fetchone()
            exp = new_txt.find(sent)
            check('迁移 划线搬到新版、位置对上原句', (hl and hl[0], hl and hl[1]), (ids['mv_new'], exp))
            check('迁移 书签、进度搬到新版、位置对上', (bm and bm[0], bm and bm[1], pr and pr[0], pr and pr[1]), (ids['mv_new'], exp, ids['mv_new'], exp))
            check('迁移 收藏、评分带过去', (fv['is_favorite'], fv['rating']), (1, 5))
            # v4.8.17 佚名的残本 + 有作者的全本（书名也不一样）：去重后保留的那本作者、书名带过来
            other_story = ''.join('另一个故事第%d段，跟前面的都不一样，编号%d。\n' % (k, k * 6007) for k in range(3000))
            ids['an_full'] = addtxt('乱七八糟的文件名', '佚名', other_story)
            ids['an_part'] = addtxt('真名书', '辰某', other_story[:int(len(other_story) * 0.75)])
            c2.close()
            lib.conn.commit()
            ts3 = adm.Task('ts3', 'dedup_scan'); adm.task_dedup_scan_legacy(ts3, tmp)
            ta3 = adm.Task('ta3', 'dedup_apply'); adm.task_dedup_apply(ta3, tmp, ts3)
            c2 = adm._lib_conn(tmp / 'library.db', row=True)
            kept = c2.execute('SELECT author, title FROM books WHERE id=?', (ids['an_full'],)).fetchone()
            check('佚名 保留版从同内容的书上拿到作者书名', kept and (kept['author'], kept['title']), ('辰某', '真名书'))
            c2.close()
        # v4.8.14 第五层：书名、作者都不一样，内容是同一本 → 按正文找到；标了「不是重复」以后就不再清
        if True:
            ids['cs_full'] = addtxt('换了名字的书', '卯某', story)
            ids['cs_part'] = addtxt('乱码文件名xx', '佚名', story[:int(len(story) * 0.8)])
            lib.conn.commit()
            t9 = adm.Task('t9', 'dedup_scan'); adm.task_dedup_scan_legacy(t9, tmp)
            g9 = next((p for p in t9.detail['preview'] if p['layer'] == '内容相似' and
                       {p['keep']['id']} | {b['id'] for b in p['remove']} >= {ids['cs_full'], ids['cs_part']}), None)
            # 同一份 story 在库里还有 GBK 版（《编码不同的书》），内容完全一样，也会进这一组——那是对的
            check('第五层 书名作者都不同、内容相同的找到了，残本清理、全本保留',
                  (bool(g9), g9 and ids['cs_part'] in [b['id'] for b in g9['remove']], g9 and g9['keep']['wc'] >= 93000), (True, True, True))
            adm.mark_not_duplicate(tmp, [ids['cs_full'], ids['cs_part']])
            t10 = adm.Task('t10', 'dedup_scan'); adm.task_dedup_scan_legacy(t10, tmp)
            rm10 = {b['id'] for p in t10.detail['preview'] for b in p['remove']}
            check('不是重复 标过之后不再清', ids['cs_part'] in rm10, False)
        # v4.8.20 佚名：正文开头里找作者。本地认库里已有的作者；AI 给的必须是原文里有的字
        for k in range(3):
            add(f'别的书{k}', '冬某某')
        b_loc = addtxt('佚名甲', '佚名', '书名：佚名甲\n作者：冬某某\n' + story[:3000])
        b_ai = addtxt('佚名乙', '佚名', '佚名乙\n文/新来的人\n' + story[:3000])
        b_fake = addtxt('佚名丙', '佚名', '佚名丙\n第一章 开始\n' + story[:3000])
        lib.conn.commit()

        def ai_head(cfg, prompt, max_tokens=3000):
            if '正文开头的几行' not in prompt:
                return fake_ai(cfg, prompt, max_tokens)
            out = []
            for line in prompt.split('\n'):
                m = re.match(r'(\d+)\. 《(.*?)》', line)
                if m:
                    out.append({'i': int(m.group(1)), 'a': '新来的人' if m.group(2) == '佚名乙' else '编出来的作者'})
            return out
        adm._ai_json = ai_head
        tz = adm.Task('tz', 'tidy')
        adm.task_tidy(tz, tmp, {'api_key': 'x'}, 'local')
        check('正文找作者 本地：库里已有的作者', g(b_loc, 'author'), '冬某某')
        tz2 = adm.Task('tz2', 'tidy')
        adm.task_tidy(tz2, tmp, {'api_key': 'x'}, 'ai')
        check('正文找作者 AI：原文里有的才认', (g(b_ai, 'author'), g(b_fake, 'author')), ('新来的人', '佚名'))
        adm._ai_json = fake_ai
        check('查重 空书不互相当重复', any(ids['empty%d' % k] in removed for k in range(3)), False)
        check('查重 核对不了正文的同名书两本都留', ids['epub_big'] in removed or ids['txt_small'] in removed, False)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def undo_chain_case():
    import sqlite3, mylib_admin as adm
    c = sqlite3.connect(':memory:')
    c.execute('CREATE TABLE books(id INTEGER PRIMARY KEY, title TEXT, author TEXT)')
    c.execute('CREATE TABLE tidy_journal(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, book_id INTEGER, field TEXT, old TEXT, new TEXT, rule TEXT, undone INTEGER DEFAULT 0)')
    c.execute("INSERT INTO books VALUES(1, '书', '两条腿的猪猪2')")
    c.execute("INSERT INTO tidy_journal(run_id, book_id, field, old, new, rule) VALUES(1, 1, 'author', '三团', '两条腿的猪猪', 'AI 别名')")
    c.execute("INSERT INTO tidy_journal(run_id, book_id, field, old, new, rule) VALUES(2, 1, 'author', '两条腿的猪猪', '两条腿的猪猪2', '规范')")
    n = adm.tidy_undo(c, 1)
    check('撤销 之后又被整理过：整条链一起撤回', (n, c.execute('SELECT author FROM books').fetchone()[0]), (1, '三团'))


def variant_cases():
    import mylib_admin as adm
    for a, b, sh, exp in [('淮上Huaishang', '淮上', False, True), ('淮上（番外）', '淮上', False, True), ('淮上完结', '淮上', False, True),
                          ('水千丞', '千风', True, False), ('春日负暄', '春日', True, False), ('林啸也', '林啸', False, False),
                          ('雪碧oo', '雪碧', False, False), ('雪碧oo', '雪碧', True, True), ('Priest', 'priest', False, True)]:
        check(f'名字写法 {a} / {b}', adm._name_variant(a, b, sh), exp)
    W = {1: {'author': '淮上Huaishang', 'title': '破云'}, 2: {'author': '淮上', 'title': '提灯映桃花'},
         3: {'author': '春日负暄', 'title': '甲'}, 4: {'author': '春日', 'title': '乙'}}
    check('名字写法 不靠 AI 自动找出来', adm._variant_merges(W), {'淮上Huaishang': ('淮上', '名字写法')})


def guard_cases():
    import mylib_admin as adm
    W = {1: {'author': '东边月亮圆'}, 2: {'author': '4円'}, 3: {'author': '冷山就木'}, 4: {'author': '三团'},
         5: {'author': '三团'}, 6: {'author': '淮上大大'}, 7: {'author': '小A'}, 8: {'author': '小A'}}
    heads = {7: ('大B',), 8: ('大B',)}
    m = {'东边月亮圆': ('5t5mine', 'AI 别名'), '4円': ('5t5mine', 'AI 别名'), '冷山就木': ('5t5mine', 'AI 别名'),
         '三团': ('两条腿的猪猪', 'AI 别名'), '淮上大大': ('淮上', 'AI 别名'), '小A': ('大B', 'AI 别名')}
    rej = adm._guard_alias(m, W, heads)
    check('别名把关 三个名字并进同一个（搬运者）：不合', {'东边月亮圆', '4円', '冷山就木'} <= {a for a, _ in rej}, True)
    check('别名把关 一个字不沾、正文也没写：不合', '三团' in m, False)
    check('别名把关 名字变体照合', m.get('淮上大大', ('',))[0], '淮上')
    check('别名把关 一个字不沾但正文开头写的就是它：合', m.get('小A', ('',))[0], '大B')


def batch_cases():
    """v4.8.22 去重分批：限量、记住结果、能停。原来一次把所有候选组的正文整本读一遍，书多的时候把电脑拖死。"""
    import mylib_admin as adm
    from mylib_core import Library
    import migrate_db
    import dedup_library as ddl
    tmp = Path(tempfile.mkdtemp(prefix='mylib_batch_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        n = [0]

        def addtxt(title, author, text):
            n[0] += 1
            rel = f'books/x/{n[0]}.txt'
            (tmp / rel).write_text(text, encoding='utf-8')
            return lib.conn.execute('''INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time)
                VALUES(?,?,?,?,?,?,?,?,?,?)''', (title, author, title, rel, (tmp / rel).stat().st_size, 'txt', f'h{n[0]}', f'r{n[0]}',
                                                 len(text.replace('\n', '')), 'x')).lastrowid
        full, part, diff = {}, {}, {}
        for k in range(30):                          # 30 组：短本整个在长本里，核对完该清
            body = ''.join(f'第{k}本第{j}段，各不相同的正文{j * 7919 + k}。\n' for j in range(800))
            full[k] = addtxt(f'分批书{k}', f'作者{k}', body)
            part[k] = addtxt(f'分批书{k}', f'作者{k}', body[:int(len(body) * 0.8)])
        for k in range(5):                           # 5 组：同名、字数接近，内容不同，永远不能清
            a = ''.join(f'甲{k}版第{j}句{j * 31}。\n' for j in range(900))
            b = ''.join(f'乙{k}版第{j}句{j * 37}。\n' for j in range(880))
            diff[k] = (addtxt(f'撞名{k}', f'某{k}', a), addtxt(f'撞名{k}', f'某{k}', b))
        lib.conn.commit()

        old_max, old_pause = adm.VERIFY_MAX_READS, adm.VERIFY_PAUSE
        adm.VERIFY_MAX_READS, adm.VERIFY_PAUSE = 20, 0       # 一次只读 20 本：35 组要读 70 本，至少分 4 次
        try:
            removed_all = set()
            rounds, round_msgs = [], []
            for r in range(8):
                t = adm.Task(f'b{r}', 'dedup_scan')
                adm.task_dedup_scan_legacy(t, tmp)
                pv = t.detail['preview']
                removed = {b['id'] for p in pv for b in p['remove']}
                removed_all |= removed
                rounds.append((len(removed), t.detail.get('unverified', 0)))
                round_msgs.append(t.message)
                if not t.detail.get('unverified'):
                    break
            check('分批 第一次扫描只核对了一部分，剩下的标未核对', rounds[0][1] > 0, True)
            st = adm.dedup_progress(tmp)
            check('分轮 进度记下来：最后一轮编号 = 扫描次数、全部核对完', (st['round'], st['left'], st['done'] == st['need'] > 0), (len(rounds), 0, True))
            check('分轮 每一轮的提示写着第几轮、还剩多少', all(('还剩' in m) for m in round_msgs[:-1]) and '已全部核对' in round_msgs[-1], True)
            check('分批 未核对的不清（第一次清的少于 30 本）', rounds[0][0] < 30, True)
            check('分批 每次往下推进、最后全部核对完', rounds[-1][1], 0)
            check('分批 核对完 30 本残本都清', {part[k] for k in range(30)} <= {b for b in removed_all}, True)
            check('分批 全本一本都不清', any(full[k] in removed_all for k in range(30)), False)
            check('分批 内容不同的同名书一本都不清', any(i in removed_all for pr in diff.values() for i in pr), False)
            # 记住结果：书没变，再扫一次一本正文都不用读
            adm.VERIFY_MAX_READS = 10 ** 9
            reads = []
            orig = adm._Verifier.body
            def counting(self, rel):
                reads.append(rel)
                return orig(self, rel)
            adm._Verifier.body = counting
            try:
                t = adm.Task('again', 'dedup_scan'); adm.task_dedup_scan_legacy(t, tmp)
            finally:
                adm._Verifier.body = orig
            check('分批 核对过的再扫描不再读正文', len(reads), 0)
            check('分批 用缓存的结果和读正文时一样', {b['id'] for p in t.detail['preview'] for b in p['remove']} >= {part[k] for k in range(30)}, True)
            # 能停：核对正文时点停止，立刻退出、不给出结果
            lib.conn.execute(f'DELETE FROM {adm.VERDICT_TABLE}'); lib.conn.commit()
            tc = adm.Task('stop', 'dedup_scan')
            orig_set = tc.set_progress
            def stop_on_verify(pct, msg=None):
                orig_set(pct, msg)
                if msg and msg.startswith('核对正文'):
                    tc.cancel()
            tc.set_progress = stop_on_verify
            many = {'hash': [], 'stub': [], 'title': [{'keep': {'id': i, 'file_path': 'none.txt', 'raw_hash': ''}, 'remove': []} for i in range(120)]}
            check('分批 核对正文时能停', adm._refine_keep_by_chapters(many, tmp, task=tc), None)
        finally:
            adm.VERIFY_MAX_READS, adm.VERIFY_PAUSE = old_max, old_pause
        # 书名聚类：同一作者上万本也不卡（原来两两比，4000 本要 18 秒）
        import random, time as _t
        random.seed(3)
        pool = '春夏秋冬山河日月星辰风雨雪霜花草树木天地人和'
        books = [{'title': ''.join(random.choice(pool) for _ in range(random.randint(3, 7))), 'author': '佚名', 'word_count': random.randint(1, 10 ** 6)} for _ in range(20000)]
        t0 = _t.time(); ddl._cluster_by_title(books)
        check('书名聚类 同一作者两万本 5 秒内', _t.time() - t0 < 5, True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def accuracy_audit_cases():
    """v4.8.23：标点 / 水印不同照样认出、佚名不按书名比、复核以前的去重、去重能停能续、备份分段"""
    import mylib_admin as adm
    from mylib_core import Library
    import migrate_db
    tmp = Path(tempfile.mkdtemp(prefix='mylib_acc_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        n = [0]

        def addtxt(title, author, text, h=None):
            n[0] += 1
            rel = f'books/x/{n[0]}.txt'
            (tmp / rel).write_text(text, encoding='utf-8')
            return lib.conn.execute('''INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time)
                VALUES(?,?,?,?,?,?,?,?,?,?)''', (title, author, title, rel, (tmp / rel).stat().st_size, 'txt', h or f'h{n[0]}', f'r{n[0]}',
                                                 len(text.replace('\n', '')), 'x')).lastrowid
        sents = [f'第{j}句，主角走进了第{j * 7}号房间，看见“{j * 13}”个箱子。' for j in range(1500)]
        full = '\n'.join(sents)
        # 同一本：半角标点、引号换了写法、每 40 句插一行网站水印、少了最后两成
        half = []
        for j, x in enumerate(sents[:1200]):
            half.append(x.replace('，', ',').replace('。', '.').replace('“', '"').replace('”', '"'))
            if j % 40 == 39:
                half.append('本书由某某小说网整理www.xxx.com')
        ids = {}
        ids['punct_full'] = addtxt('标点不同的书', '寅某', full)
        ids['punct_part'] = addtxt('标点不同的书', '寅某', '\n'.join(half))
        # 两本佚名同名、内容几乎一样：不按书名比（不读它们）
        ids['anon_a'] = addtxt('佚名同名', '佚名', full)
        ids['anon_b'] = addtxt('佚名同名', '', full[:-50])
        # 佚名 vs 有作者的同名书：仍然在第四层比
        other = '\n'.join(f'另一个故事的第{j}句，完全不一样的内容{j * 31}。' for j in range(1400))
        ids['real_c'] = addtxt('有主的书', '卯某', other)
        ids['anon_c'] = addtxt('有主的书', '佚名', other[:int(len(other) * 0.9)])
        lib.conn.commit()

        old_pause = adm.VERIFY_PAUSE
        adm.VERIFY_PAUSE = 0
        try:
            opened = []
            orig_body = adm._Verifier.body
            def spy(self, rel):
                opened.append(rel)
                return orig_body(self, rel)
            adm._Verifier.body = spy
            try:
                t = adm.Task('acc', 'dedup_scan'); adm.task_dedup_scan_legacy(t, tmp)
            finally:
                adm._Verifier.body = orig_body
            pv = t.detail['preview']
            removed = {b['id'] for p in pv for b in p['remove']}
            grouped = {b['id'] for p in pv for b in [p['keep']] + p.get('keep_extra', []) + p['remove']}
            check('核对 标点、引号、水印不同的同一本：认出来、清残本', (ids['punct_part'] in removed, ids['punct_full'] in removed), (True, False))
            path_of = lambda i: lib.conn.execute('SELECT file_path FROM books WHERE id=?', (i,)).fetchone()[0]
            check('佚名 两本佚名同名不按书名比、不读正文',
                  (ids['anon_a'] in grouped or ids['anon_b'] in grouped, path_of(ids['anon_a']) in opened or path_of(ids['anon_b']) in opened), (False, False))
            check('佚名 和有作者的同名书照样比', ids['anon_c'] in removed, True)

            # 去重：中途停下、再点一次接着做，不重复记录
            ta = adm.Task('ap1', 'dedup_apply')
            orig_sp = ta.set_progress
            calls = [0]
            def stop_later(pct, msg=None):
                orig_sp(pct, msg)
                if msg and msg.startswith('进度'):
                    calls[0] += 1
                    if calls[0] == 1:
                        ta.cancel()
            ta.set_progress = stop_later
            adm.task_dedup_apply(ta, tmp, t)
            check('去重 备份是完整可用的库', bool(sqlite3_ok(tmp / 'library.db.bak_before_dedup')), True)
            tb = adm.Task('ap2', 'dedup_apply'); adm.task_dedup_apply(tb, tmp, t)
            nd = lib.conn.execute('SELECT COUNT(*) FROM duplicates').fetchone()[0]
            check('去重 停了再续：每本只处理一次', nd, len(removed))

            # 复核：好的认无误；保留版内容被换掉 → 可疑；保留版删了 → 可疑；第二次复核不再读没问题的
            ta1 = adm.Task('au1', 'dedup_audit'); adm.task_dedup_audit(ta1, tmp)
            check('复核 刚去重的都无误', (ta1.detail['ok'], ta1.detail['suspect']), (len(removed), 0))
            keep_punct = lib.conn.execute('SELECT file_path FROM books WHERE id=?', (ids['punct_full'],)).fetchone()[0]
            (tmp / keep_punct).write_text(other, encoding='utf-8')
            # 保留版的文件在磁盘上没了（删书记录会连带删去重记录，那种情况不算）
            (tmp / lib.conn.execute('SELECT file_path FROM books WHERE id=?', (ids['real_c'],)).fetchone()[0]).unlink()
            lib.conn.execute('DELETE FROM dedup_audit'); lib.conn.commit()
            ta2 = adm.Task('au2', 'dedup_audit'); adm.task_dedup_audit(ta2, tmp)
            reasons = sorted(x['reason'] for x in ta2.detail['suspects'])
            check('复核 内容被换掉、保留版不在 都列为可疑', reasons, sorted(['内容不同', '保留版不在']))
            # 再复核一次：没问题的不再读；可疑的重新核对（可能已经找回、或者手动修好了）
            (tmp / keep_punct).write_text(full, encoding='utf-8')          # 用户把保留版换回了正确的
            nread = [0]
            orig_nb = adm._norm_body
            def cnt(fp, *a, **k):
                nread[0] += 1
                return orig_nb(fp, *a, **k)
            adm._norm_body = cnt
            try:
                ta3 = adm.Task('au3', 'dedup_audit'); adm.task_dedup_audit(ta3, tmp)
            finally:
                adm._norm_body = orig_nb
            check('复核 第二次只读可疑的那条（2 个文件）', nread[0], 2)
            check('复核 修好的那条变成无误、文件没了的仍可疑', (ta3.detail['suspect'], [x['reason'] for x in ta3.detail['suspects']]), (1, ['保留版不在']))
        finally:
            adm.VERIFY_PAUSE = old_pause
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def sqlite3_ok(path):
    import sqlite3
    try:
        c = sqlite3.connect(str(path))
        ok = c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok' and c.execute('SELECT COUNT(*) FROM books').fetchone()[0] > 0
        c.close()
        return ok
    except Exception:
        return False


def process_cases():
    """v4.8.24 查重、去重在子进程里跑：结果传回来、去重能接着用、能停；服务进程这边一直能响应"""
    import mylib_admin as adm
    from mylib_core import Library
    import migrate_db
    import time as _t
    tmp = Path(tempfile.mkdtemp(prefix='mylib_proc_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        for k in range(40):
            body = ''.join(f'进程书{k}第{j}段正文{j * 7 + k}。\n' for j in range(600))
            for v, txt in enumerate((body, body[:int(len(body) * 0.8)])):
                rel = f'books/x/{k}_{v}.txt'
                (tmp / rel).write_text(txt, encoding='utf-8')
                lib.conn.execute('''INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time)
                    VALUES(?,?,?,?,?,?,?,?,?,?)''', (f'进程书{k}', f'作者{k}', f'进程书{k}', rel, len(txt.encode()), 'txt', f'h{k}_{v}', f'r{k}_{v}', len(txt), 'x'))
        lib.conn.commit()
        tm = adm.TaskManager()

        def wait(t, limit=180):
            t0 = _t.time()
            while t.status in ('pending', 'running') and _t.time() - t0 < limit:
                _t.sleep(0.2)
        # 扫描在子进程里跑：主进程这边的线程照常运行（模拟页面请求：每 50ms 要一次 GIL）
        ticks, stop = [], [False]
        import threading as _th
        def ticker():
            while not stop[0]:
                t0 = _t.time(); _t.sleep(0.05); ticks.append(_t.time() - t0)
        th = _th.Thread(target=ticker, daemon=True); th.start()
        ts = tm.create('dedup_scan'); tm.run_in_process(ts, 'dedup_scan', tmp); wait(ts)
        stop[0] = True; th.join()
        check('子进程 扫描跑完', (ts.status, ts.error), ('done', None))
        check('子进程 结果传回来', len(ts.detail.get('preview') or []) > 0 and hasattr(ts, '_dedup_groups'), True)
        check('子进程 有进度和日志', bool(ts.logs) and ts.progress == 100, True)
        check('子进程 扫描时主进程一直能响应（最慢一次 < 1 秒）', max(ticks or [0]) < 1.0, True)
        check('存盘 不写预览大列表', 'preview' in (adm._slim_detail(ts.detail) or {}), False)
        # 去重：停了再续，每本只处理一次
        ta = tm.create('dedup_apply')
        def back(extra):
            ts._dedup_groups = extra['_dedup_groups']
        tm.run_in_process(ta, 'dedup_apply', tmp, ts._dedup_groups, {}, on_extra=back)
        wait(ta)
        check('子进程 去重跑完', (ta.status, ta.error), ('done', None))
        nd = lib.conn.execute('SELECT COUNT(*) FROM duplicates').fetchone()[0]
        check('子进程 去重清了 40 本残本', nd, 40)
        check('子进程 已处理的标记传回来了', all(b.get('_done') for g in ts._dedup_groups['title'] for b in g['remove']), True)
        tb = tm.create('dedup_apply'); tm.run_in_process(tb, 'dedup_apply', tmp, ts._dedup_groups, {}, on_extra=back); wait(tb)
        check('子进程 再点一次去重不重复处理', lib.conn.execute('SELECT COUNT(*) FROM duplicates').fetchone()[0], 40)
        # 能停
        tc = tm.create('dedup_scan'); tm.run_in_process(tc, 'dedup_scan', tmp); _t.sleep(1.0); tc.cancel(); wait(tc, 60)
        check('子进程 点停止能停', tc.status in ('cancelled', 'done'), True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def heading_cases():
    """v4.8.25 章节标题写法、广告行不同的同一本照样认出；task.logs.append 在子进程里也能用"""
    import mylib_admin as adm
    import multiprocessing as mp
    body = [f'主角在第{j}天走进了一间奇怪的屋子，屋里有{j * 3}盏灯和一只叫{j}号的猫。' for j in range(1, 1201)]
    a, b = [], []
    for j, line in enumerate(body):
        if j % 30 == 0:
            n = j // 30 + 1
            a.append(f'第{"一二三四五六七八九十"[(n - 1) % 10]}章　风起')
            b.append(f'第{n}章 风起')
        a.append(line)
        if j < 1000:
            b.append(line)
            if j % 97 == 50:
                b.append('手机阅读请访问 m.xxxx.com 求收藏求月票')
    na, nb = adm._norm_text('\n'.join(a)), adm._norm_text('\n'.join(b))
    check('核对 章节标题写法不同、插了广告行：短本整个在长本里', adm._contained(nb, na), True)
    other = adm._norm_text('\n'.join(f'另一本书第{j}段，讲的是完全不同的{j * 7}件事。' for j in range(1200)))
    check('核对 标题行去掉后，不同的书照样对不上', adm._contained(nb, other), False)
    q = mp.get_context('spawn').Queue()
    t = adm._ProcTask('x', 'dedup_apply', q, mp.get_context('spawn').Event())
    t.logs.append('某个文件读不了')
    import time as _t
    _t.sleep(0.2)
    check('子进程 task.logs.append 发回服务进程', q.get(timeout=2), ('log', '某个文件读不了'))


def rerun_cases():
    """v4.8.28 进度条满不了、每次扫描从头复核：文件不在 / 读不了的不再拖着进度、不再重读；清掉的保留版改指向；复核结论全记住"""
    import mylib_admin as adm
    from mylib_core import Library
    import migrate_db
    tmp = Path(tempfile.mkdtemp(prefix='mylib_rerun_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        n = [0]

        def addtxt(title, author, text, raw=True, wc=None):
            n[0] += 1
            rel = f'books/x/{n[0]}.txt'
            (tmp / rel).write_text(text, encoding='utf-8')
            sql = ('INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?)')
            return lib.conn.execute(sql, (title, author, title, rel, (tmp / rel).stat().st_size, 'txt', f'h{n[0]}',
                                          f'r{n[0]}' if raw else '', wc or len(text.replace('\n', '')), 'x')).lastrowid

        def path_of(i):
            return lib.conn.execute('SELECT file_path FROM books WHERE id=?', (i,)).fetchone()[0]

        def body(k, m=900):
            return ''.join(f'重跑书{k}第{j}段，正文{j * 13 + k}。\n' for j in range(m))
        ids = {}
        ids['ok_full'] = addtxt('正常书', '甲', body(1))
        ids['ok_part'] = addtxt('正常书', '甲', body(1)[:int(len(body(1)) * 0.8)])
        ids['gone_full'] = addtxt('删掉的书', '乙', body(2))          # 下面把它的文件删掉，记录留着
        ids['gone_part'] = addtxt('删掉的书', '乙', body(2)[:int(len(body(2)) * 0.8)])
        ids['bad_a'] = addtxt('读不了的书', '丙', '。' * 3000, wc=3000)   # 规范化后什么都不剩
        ids['bad_b'] = addtxt('读不了的书', '丙', '，' * 2900, wc=2900)
        ids['nh_full'] = addtxt('没指纹的书', '丁', body(4), raw=False)
        ids['nh_part'] = addtxt('没指纹的书', '丁', body(4)[:int(len(body(4)) * 0.8)], raw=False)
        lib.conn.commit()
        (tmp / path_of(ids['gone_full'])).unlink()

        old_pause = adm.VERIFY_PAUSE
        adm.VERIFY_PAUSE = 0
        try:
            t = adm.Task('r1', 'dedup_scan'); adm.task_dedup_scan_legacy(t, tmp)
            pv = t.detail['preview']
            chk = {b['id']: b['chk'] for p in pv for b in p.get('keep_extra', []) + p['remove']}
            removed = {b['id'] for p in pv for b in p['remove']}
            st = adm.dedup_progress(tmp)
            check('重跑 文件不在的：清那条空记录、有文件的那本留着', (ids['gone_part'] in removed, ids['gone_full'] in removed, chk.get(ids['gone_full'])), (False, True, '文件不在·清记录'))
            check('重跑 文件不在的不当保留版', any(p['keep']['id'] == ids['gone_full'] for p in pv), False)
            check('重跑 读不了的：两本都留、标「读不了」', (ids['bad_a'] in removed or ids['bad_b'] in removed, '读不了' in chk.values()), (False, True))
            check('重跑 进度条能跑满（读不了的算核对过，文件不在的不算要核对）', (st['done'] == st['need'] > 0, st['left'], st['missing']), (True, 0, 1))
            check('重跑 正常的和没指纹的残本照样清', {ids['ok_part'], ids['nh_part']} <= removed, True)
            reads = []
            ob, on = adm._Verifier.body, adm._norm_body

            def spy(self, rel):
                reads.append(rel)
                return ob(self, rel)
            adm._Verifier.body = spy
            try:
                t2 = adm.Task('r2', 'dedup_scan'); adm.task_dedup_scan_legacy(t2, tmp)
            finally:
                adm._Verifier.body = ob
            check('重跑 什么都没变再扫一次：一本正文都不读（含读不了的、没指纹的）', reads, [])

            # 去重：ok_part 清掉、保留 ok_full；之后来了一本更全的，ok_full 自己也成了副本
            adm.task_dedup_apply(adm.Task('a1', 'dedup_apply'), tmp, t2)
            ids['ok_more'] = addtxt('正常书', '甲', body(1) + body(9, 200))
            lib.conn.commit()
            t3 = adm.Task('r3', 'dedup_scan'); adm.task_dedup_scan_legacy(t3, tmp)
            adm.task_dedup_apply(adm.Task('a3', 'dedup_apply'), tmp, t3)
            gone = lib.conn.execute('SELECT COUNT(*) FROM books WHERE id=?', (ids['ok_full'],)).fetchone()[0]
            pids = [r[0] for r in lib.conn.execute('SELECT primary_book_id FROM duplicates')]
            check('改指向 保留版自己被清了：以前的记录改指向新的保留版', (gone, ids['ok_full'] in pids, ids['ok_more'] in pids), (0, False, True))

            # 老版本留下的孤儿：把指向改回已经不在库里的 ok_full（老版本就是这样留下的），备份库里还有 ok_full 当时的路径
            import sqlite3
            raw = sqlite3.connect(str(tmp / 'library.db'))        # 不开外键约束：老版本的管理任务就是这样连库的
            first = raw.execute("SELECT id FROM duplicates WHERE reason LIKE 'dedup_%' ORDER BY id LIMIT 1").fetchone()[0]
            raw.execute('UPDATE duplicates SET primary_book_id=? WHERE id=?', (ids['ok_full'], first))
            raw.execute('DELETE FROM dedup_audit')
            raw.commit(); raw.close()
            ta4 = adm.Task('au', 'dedup_audit'); adm.task_dedup_audit(ta4, tmp)
            pids = [r[0] for r in lib.conn.execute('SELECT primary_book_id FROM duplicates')]
            check('孤儿记录 顺着备份库找回现在的保留版', ids['ok_full'] in pids, False)
            check('孤儿记录 修好后复核：没有「保留版不在」', [x['reason'] for x in ta4.detail['suspects']], [])
            nread = [0]

            def cnt(fp, *a, **k):
                nread[0] += 1
                return on(fp, *a, **k)
            adm._norm_body = cnt
            try:
                ta5 = adm.Task('au2', 'dedup_audit'); adm.task_dedup_audit(ta5, tmp)
            finally:
                adm._norm_body = on
            check('复核 什么都没变再复核一次：一本都不读', nread[0], 0)
        finally:
            adm.VERIFY_PAUSE = old_pause
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def quarantine_cases():
    """v4.8.29 可疑的全部找回；清理隔离区只删书库里确定还有一份的"""
    import mylib_admin as adm
    from mylib_core import Library
    import migrate_db
    import sqlite3
    tmp = Path(tempfile.mkdtemp(prefix='mylib_quar_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        n = [0]

        def addtxt(title, author, text):
            n[0] += 1
            rel = f'books/x/{n[0]}.txt'
            (tmp / rel).write_text(text, encoding='utf-8')
            import hashlib
            sql = ('INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?)')
            return lib.conn.execute(sql, (title, author, title, rel, (tmp / rel).stat().st_size, 'txt', f'h{n[0]}',
                                          hashlib.sha256((tmp / rel).read_bytes()).hexdigest(), len(text), 'x')).lastrowid

        def body(k, m=900):
            return ''.join(f'隔离书{k}第{j}段，正文{j * 17 + k}。\n' for j in range(m))
        a_full = addtxt('甲书', '甲', body(1))
        addtxt('甲书', '甲', body(1)[:int(len(body(1)) * 0.8)])
        b_full = addtxt('乙书', '乙', body(2))
        addtxt('乙书', '乙', body(2)[:int(len(body(2)) * 0.8)])
        lib.conn.commit()
        old_pause = adm.VERIFY_PAUSE
        adm.VERIFY_PAUSE = 0
        try:
            t = adm.Task('s', 'dedup_scan'); adm.task_dedup_scan_legacy(t, tmp)
            adm.task_dedup_apply(adm.Task('a', 'dedup_apply'), tmp, t)
            adm.task_dedup_audit(adm.Task('au', 'dedup_audit'), tmp)
            # 乙的保留版被换成了别的内容：乙的副本变可疑
            (tmp / lib.conn.execute('SELECT file_path FROM books WHERE id=?', (b_full,)).fetchone()[0]).write_text(body(7), encoding='utf-8')
            # 隔离区里另有一个跟书库某本字节相同、没有记录的文件；一个没记录、库里也没有的文件
            q = tmp / '_quarantine' / 'old'
            q.mkdir(parents=True)
            (q / 'twin.txt').write_bytes((tmp / lib.conn.execute('SELECT file_path FROM books WHERE id=?', (a_full,)).fetchone()[0]).read_bytes())
            (q / 'stranger.txt').write_text(body(9), encoding='utf-8')
            (tmp / '_quarantine' / 'corrupted').mkdir(exist_ok=True)
            (tmp / '_quarantine' / 'corrupted' / 'bad.txt').write_text(body(1), encoding='utf-8')
            raw = sqlite3.connect(str(tmp / 'library.db')); raw.execute('DELETE FROM dedup_audit'); raw.commit(); raw.close()
            ta = adm.Task('au2', 'dedup_audit'); adm.task_dedup_audit(ta, tmp)
            check('隔离区 乙的副本复核为可疑', ta.detail['suspect'], 1)
            tp = adm.Task('p0', 'purge_quarantine'); adm.task_purge_quarantine_legacy(tp, tmp, False)
            check('清理 先统计：甲的副本 + 字节相同的那个能删，可疑的、陌生的留着', (tp.detail['can'], tp.detail['keep']), (2, 2))
            check('清理 只统计时一个都不删', (q / 'twin.txt').exists(), True)
            adm.task_purge_quarantine_legacy(adm.Task('p1', 'purge_quarantine'), tmp, True)
            left = sorted(f.name for f in (tmp / '_quarantine').rglob('*') if f.is_file())
            check('清理 删完：留下可疑的、陌生的、corrupted 里的', (len(left), 'stranger.txt' in left, 'bad.txt' in left, 'twin.txt' in left), (3, True, True, False))
            tr = adm.Task('r', 'restore_suspects'); adm.task_restore_suspects(tr, tmp)
            check('找回 可疑的挪回 books/_restored 并入库', (tr.detail['restored'], lib.conn.execute("SELECT COUNT(*) FROM books WHERE file_path LIKE 'books/_restored/%'").fetchone()[0]), (1, 1))
            check('找回 记录删掉、再复核没有可疑', adm._audit_history(adm.Task('h', 'x'), tmp)['suspect'], 0)
        finally:
            adm.VERIFY_PAUSE = old_pause
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def version_cases():
    """v4.8.29 一组里只跟保留版比：同一版本的几份拷贝互相不比、全成「并存」；比保留版全的反倒并存；同一本书分进两个组"""
    import mylib_admin as adm
    from mylib_core import Library
    import migrate_db
    tmp = Path(tempfile.mkdtemp(prefix='mylib_ver_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        n = [0]

        def addtxt(title, author, text, h=None):
            n[0] += 1
            rel = f'books/x/{n[0]}.txt'
            (tmp / rel).write_text(text, encoding='utf-8')
            sql = ('INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?)')
            return lib.conn.execute(sql, (title, author, title, rel, (tmp / rel).stat().st_size, 'txt', h or f'h{n[0]}',
                                          f'r{n[0]}', len(text.replace('\n', '')), 'x')).lastrowid
        a = ''.join(f'甲版第{j}段，正文内容{j * 19}。\n' for j in range(1200))          # 一个版本（字数最多，当保留版）
        b = ''.join(f'乙版第{j}段，另一种写法{j * 23}。\n' for j in range(1000))        # 另一个版本，跟甲对不上
        main = addtxt('同一本', '某甲', a)
        b_full = addtxt('同一本', '某甲', b)
        b_copies = [addtxt('同一本', '某甲', b[:int(len(b) * f)]) for f in (0.97, 0.95, 0.9)]
        # 比保留版全：残一点的那本字数估得更大（灌了空白），全的那本内容整个包含它
        c_full_txt = ''.join(f'丙书第{j}段，内容{j * 29}。\n' for j in range(1500))
        c_part = addtxt('丙书', '某丙', c_full_txt[:int(len(c_full_txt) * 0.9)])
        c_full = addtxt('丙书', '某丙', c_full_txt)
        lib.conn.execute('UPDATE books SET word_count=? WHERE id=?', (10 ** 6, c_part))
        # 同一本书进两个组：内容指纹相同的一对（第一层）+ 同作者同名的第三本（第二层）
        d = ''.join(f'丁书第{j}段，内容{j * 31}。\n' for j in range(1300))
        d1 = addtxt('丁书', '某丁', d, h='same')
        d2 = addtxt('丁书', '某丁', d, h='same')
        d3 = addtxt('丁书', '某丁', d[:int(len(d) * 0.8)])
        lib.conn.commit()
        old_pause = adm.VERIFY_PAUSE
        adm.VERIFY_PAUSE = 0
        try:
            t = adm.Task('v', 'dedup_scan'); adm.task_dedup_scan_legacy(t, tmp)
            pv = t.detail['preview']
            rm = {x['id'] for p in pv for x in p['remove']}
            check('多版本 同一版本的几份拷贝互相比：只留一份', (b_full in rm, all(i in rm for i in b_copies)), (False, True))
            check('多版本 另一个版本整本留着、保留版不清', main in rm, False)
            check('比保留版全 换全的当保留版、残的清', (c_full in rm, c_part in rm), (False, True))
            ids_seen = [x['id'] for p in pv for x in [p['keep']] + p.get('keep_extra', []) + p['remove']]
            check('同一本书只出现在一个组里', len(ids_seen), len(set(ids_seen)))
            check('丁书三本只留一本', sum(i in rm for i in (d1, d2, d3)), 2)
            adm.task_dedup_apply(adm.Task('a', 'dedup_apply'), tmp, t)
            left = {r[0] for r in lib.conn.execute('SELECT id FROM books')}
            check('去重后 每本书至少留一份', (main in left, b_full in left, c_full in left, bool({d1, d2, d3} & left)), (True, True, True, True))
            into = lib.conn.execute('SELECT primary_book_id FROM duplicates WHERE original_path=?',
                                    (f'books/x/{b_copies[0] - main + 1}.txt',)).fetchone()
            check('清进另一版的：记录指向那一版', into and into[0], b_full)
        finally:
            adm.VERIFY_PAUSE = old_pause
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def pairwise_cases():
    """v4.8.31 组内两两比：结果跟先挑哪本当保留版无关；去重完直接能清理隔离区；一次跑完、停了接着跑"""
    import mylib_admin as adm
    from mylib_core import Library
    import migrate_db
    import random
    tmp = Path(tempfile.mkdtemp(prefix='mylib_pair_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        n = [0]

        def addtxt(title, author, text, wc=None):
            n[0] += 1
            rel = f'books/x/{n[0]}.txt'
            (tmp / rel).write_text(text, encoding='utf-8')
            import hashlib
            sql = ('INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?)')
            return lib.conn.execute(sql, (title, author, title, rel, (tmp / rel).stat().st_size, 'txt', f'h{n[0]}',
                                          hashlib.sha256((tmp / rel).read_bytes()).hexdigest(), wc or len(text.replace('\n', '')), 'x')).lastrowid
        A = ''.join(f'甲版第{j}段，正文{j * 19}。\n' for j in range(1000))
        B = ''.join(f'乙版第{j}段，写法{j * 23}。\n' for j in range(1100))
        # 七本：甲版 3 份（全本 + 两份残本）、乙版 4 份（全本 + 三份残本）。故意把甲版一份残本的字数报得最大，让它先被挑成保留版
        specs = [('A', 1.0), ('A', 0.9), ('A', 0.8), ('B', 1.0), ('B', 0.97), ('B', 0.92), ('B', 0.85)]
        random.seed(5)
        random.shuffle(specs)
        ids = {}
        for ver, f in specs:
            t = (A if ver == 'A' else B)
            ids[(ver, f)] = addtxt('多版本书', '某人', t[:int(len(t) * f)], wc=(10 ** 7 if (ver, f) == ('A', 0.8) else None))
        lib.conn.commit()
        old_pause = adm.VERIFY_PAUSE
        adm.VERIFY_PAUSE = 0
        try:
            t = adm.Task('p', 'dedup_scan'); adm.task_dedup_scan_legacy(t, tmp)
            pv = t.detail['preview']
            stay = {x['id'] for p in pv for x in [p['keep']] + p.get('keep_extra', [])}
            rm = {x['id'] for p in pv for x in p['remove']}
            check('两两比 每个版本只留最全的一份', stay & set(ids.values()), {ids[('A', 1.0)], ids[('B', 1.0)]})
            check('两两比 残本全清', rm >= {v for k, v in ids.items() if k[1] < 1.0}, True)
            check('两两比 一次跑完、不用点继续', '已全部核对' in t.message, True)
            # 手动把一本残本指定为保留：它留下，原来的保留版也留下，不多清一本
            g = next(p for p in pv if ids[('A', 0.9)] in {x['id'] for x in p['remove']})
            adm.task_dedup_apply(adm.Task('a', 'dedup_apply'), tmp, t, {str(g['gid']): ids[('A', 0.9)]})
            left = {r[0] for r in lib.conn.execute('SELECT id FROM books')}
            check('手动指定保留 指定的和原保留版都在', {ids[('A', 0.9)], ids[('A', 1.0)], ids[('B', 1.0)]} <= left, True)
            check('手动指定保留 只清核对过的', left & {ids[('B', 0.97)], ids[('B', 0.92)], ids[('B', 0.85)], ids[('A', 0.8)]}, set())
            # 去重完不用再扫，清理隔离区就能删刚清掉的
            tp = adm.Task('pg', 'purge_quarantine'); adm.task_purge_quarantine_legacy(tp, tmp, False)
            check('去重完直接能清理：刚清掉的都确认过', (tp.detail['can'], tp.detail['keep']), (4, 0))

            # 停了接着跑：核对正文时停下，再扫一次只读剩下的
            C = ''.join(f'丙书第{j}段，内容{j * 7}。\n' for j in range(900))
            for k in range(30):
                body = C.replace('丙书', f'丙{k}书')
                addtxt(f'续跑{k}', '某丙', body)
                addtxt(f'续跑{k}', '某丙', body[:int(len(body) * 0.8)])
            lib.conn.commit()
            reads = []
            ob = adm._Verifier.body

            tc = adm.Task('c', 'dedup_scan')

            def spy(self, rel):
                reads.append(rel)
                if len(reads) >= 20:
                    tc.cancel()
                return ob(self, rel)
            adm._Verifier.body = spy
            try:
                adm.task_dedup_scan_legacy(tc, tmp)
                first = len(reads)
                reads.clear()
                t2 = adm.Task('c2', 'dedup_scan'); adm.task_dedup_scan_legacy(t2, tmp)
            finally:
                adm._Verifier.body = ob
            check('续跑 停下时已经读了一部分', 0 < first < 60, True)
            check('续跑 再扫一次只读没读过的', len(reads) <= 60 - first + 4, True)
            rm2 = {x['title'] for p in t2.detail['preview'] for x in p['remove'] if x['title'].startswith('续跑')}
            check('续跑 全部核对完、30 本残本都清', (len(rm2), '已全部核对' in t2.message), (30, True))
        finally:
            adm.VERIFY_PAUSE = old_pause
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def fulldedup_cases():
    """v4.9.0 全库按正文互相比对：不按书名分大组、内存有上限、读过的记住；隔离区按正文核对后才删"""
    import random
    import hashlib
    import sqlite3
    import mylib_admin as adm
    import fulldedup as fd
    from mylib_core import Library
    import migrate_db
    fd.READ_MB_PER_S = 100000
    pool = [chr(c) for c in range(0x4E00, 0x4E00 + 3500)]
    wts = [1.0 / (i + 1) ** 0.9 for i in range(len(pool))]

    def gen(seed, n):
        r, out, k = random.Random(seed), [], 0
        while k < n:
            ln = r.randint(20, 120)
            out.append(''.join(r.choices(pool, wts, k=ln)) + '。\n')
            k += ln + 2
        return ''.join(out)
    tmp = Path(tempfile.mkdtemp(prefix='mylib_full_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        n = [0]

        def add(title, author, text, enc='utf-8', ext='txt'):
            n[0] += 1
            rel = f'books/x/{n[0]}.{ext}'
            data = text.encode(enc) if isinstance(text, str) else text
            (tmp / rel).write_bytes(data)
            sql = ('INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?)')
            return lib.conn.execute(sql, (title, author, title, rel, len(data), ext,
                                          hashlib.md5(data).hexdigest() if ext != 'txt' else f'c{n[0]}',
                                          hashlib.sha256(data).hexdigest(), len(data) // 2, 'x')).lastrowid
        full = gen(1, 200_000)
        mid = len(full) // 2
        ids = {
            'full': add('全本', '甲', full),
            'gbk': add('全本 精校', '甲', '\n'.join(f'第{i}章 标题\n' + p if i % 30 == 0 else p for i, p in enumerate(full.split('\n'))), 'gb18030'),
            'part': add('文件名乱的', '佚名', full[:120_000]),
            'midx': add('中间多一章', '甲', full[:mid] + gen(9, 3000) + full[mid:]),
            'para': add('短本多一段', '甲', full[:60_000] + gen(8, 400) + full[60_000:150_000]),
            'tail': add('结尾不同', '甲', full[:150_000] + gen(7, 2000)),
            'o1': add('【完结】别的书', '甲', gen(21, 150_000)),
            'o2': add('【完结】又一本', '甲', gen(22, 150_000)),
            'shell': add('全本', '甲', '本书来自 www.xx.com\n'),
            'same': add('全本', '甲', full),
            'e1': add('e', '乙', b'PK' + b'z' * 5000, ext='epub'),
            'e2': add('e', '乙', b'PK' + b'z' * 5000, ext='epub'),
        }
        lib.conn.commit()
        t = adm.Task('f', 'dedup_scan')
        adm.task_dedup_scan(t, tmp)
        fate = {}
        for ly in ('hash', 'title', 'stub'):
            for g in t._dedup_groups[ly]:
                for b in g['remove']:
                    fate[b['id']] = g['keep']['id']
        keep = ids['midx']
        check('全库比对 同内容 GBK + 章节标题 → 清进最全那本', fate.get(ids['gbk']), keep)
        check('全库比对 书名作者都对不上的残本也找得到', fate.get(ids['part']), keep)
        check('全库比对 原来的「全本」整本在「中间多一章」里 → 清', fate.get(ids['full']), keep)
        check('全库比对 字节相同的副本', fate.get(ids['same']), keep)
        check('全库比对 去掉广告行后没有正文的同名空壳', fate.get(ids['shell']), keep)
        check('全库比对 中间多一章的那本是保留版', keep in fate, False)
        check('全库比对 短本里有一段（400 字）长本没有 → 不清', ids['para'] in fate, False)
        check('全库比对 结尾不同 → 不清', ids['tail'] in fate, False)
        check('全库比对 书名削成空串的不相干的书不并组', (ids['o1'] in fate, ids['o2'] in fate), (False, False))
        check('全库比对 非 txt 字节相同 → 清一份', len({ids['e1'], ids['e2']} & set(fate)), 1)
        check('全库比对 每个保留版本身都不被清', all(k not in fate for k in set(fate.values())), True)
        t2 = adm.Task('f2', 'dedup_scan')
        adm.task_dedup_scan(t2, tmp)
        check('全库比对 第二次扫描不再读任何正文', '这次新读 0 本' in t2.message, True)
        # 中途停：读过的指纹都记着，再扫接着读
        Path(tmp / fd.INDEX_NAME).unlink()
        for x in ('-wal', '-shm'):
            p = Path(str(tmp / fd.INDEX_NAME) + x)
            if p.exists():
                p.unlink()
        tc = adm.Task('c', 'dedup_scan')
        real = fd._index_one
        cnt = [0]

        def stop_after_3(*a):
            cnt[0] += 1
            if cnt[0] == 3:
                tc.cancel()
            return real(*a)
        fd._index_one = stop_after_3
        try:
            adm.task_dedup_scan(tc, tmp)
        finally:
            fd._index_one = real
        check('全库比对 停了不出结果', hasattr(tc, '_dedup_groups'), False)
        t3 = adm.Task('f3', 'dedup_scan')
        adm.task_dedup_scan(t3, tmp)
        m = re.search(r'要新读 (\d+) 本', '\n'.join(t3.logs))
        check('全库比对 停了再扫：读过的不重读', m and int(m.group(1)), 10 - 3)
        check('全库比对 停了再扫结果一样', t3.detail['total_removable'], t.detail['total_removable'])
        # 去重 → 清理隔离区：每个文件都按正文核对过才删；库里没有的留着、能找回
        adm.VERIFY_PAUSE = 0
        adm.task_dedup_apply(adm.Task('a', 'dedup_apply'), tmp, t3)
        (tmp / '_quarantine' / 'old').mkdir(parents=True, exist_ok=True)
        (tmp / '_quarantine' / 'old' / '孤本.txt').write_text(gen(55, 30_000), encoding='utf-8')
        (tmp / '_quarantine' / 'old' / '残本.txt').write_text(full[10_000:50_000], encoding='utf-8')
        (tmp / '_quarantine' / 'corrupted' / 'bad.txt').write_text(full[:5000], encoding='utf-8')
        tp = adm.Task('p', 'purge_quarantine')
        adm.task_purge_quarantine(tp, tmp, False)
        check('清理隔离区 去重刚清的 + 内容在库里的残本都能删', tp.detail['can'], t3.detail['total_removable'] - 0 + 1)
        check('清理隔离区 库里没有的孤本留着', [x['name'] for x in tp.detail['unique_list']], ['孤本.txt'])
        # 保留版被换了内容：它名下的副本不再能删
        kp = lib.conn.execute('SELECT file_path FROM books WHERE id=?', (keep,)).fetchone()[0]
        bak = (tmp / kp).read_bytes()
        (tmp / kp).write_text(gen(77, 50_000), encoding='utf-8')
        tq = adm.Task('q', 'purge_quarantine')
        adm.task_purge_quarantine(tq, tmp, False)
        check('清理隔离区 保留版内容变了 → 原来清进它的不能删', tq.detail['can'] < tp.detail['can'], True)
        (tmp / kp).write_bytes(bak)
        adm.task_purge_quarantine(adm.Task('p2', 'purge_quarantine'), tmp, True)
        left = sorted(p.name for p in (tmp / '_quarantine').rglob('*') if p.is_file())
        check('清理隔离区 删完只剩库里没有的 + corrupted', left, ['bad.txt', '孤本.txt'])
        tr = adm.Task('r', 'restore_unique')
        adm.task_restore_unique(tr, tmp)
        check('隔离区找回 库里没有的挪回书库并登记', (tr.detail['restored'],
              lib.conn.execute("SELECT COUNT(*) FROM books WHERE file_path LIKE 'books/_restored/%'").fetchone()[0]), (1, 1))
        lib.conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def auto_cases():
    """v4.9.1 一键去重：扫描 → 去重 → 清理隔离区 → 找回，一次做完；走子进程；再点一次什么都不动"""
    import random
    import hashlib
    import time as _t
    import mylib_admin as adm
    import fulldedup as fd
    from mylib_core import Library
    import migrate_db
    fd.READ_MB_PER_S = 100000
    adm.VERIFY_PAUSE = 0
    pool = [chr(c) for c in range(0x4E00, 0x4E00 + 3500)]

    def gen(seed, n):
        r = random.Random(seed)
        return ''.join(''.join(r.choices(pool, k=r.randint(20, 120))) + '。\n' for _ in range(n // 70))
    tmp = Path(tempfile.mkdtemp(prefix='mylib_auto_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        k = [0]

        def add(title, text):
            k[0] += 1
            rel = f'books/x/{k[0]}.txt'
            (tmp / rel).write_text(text, encoding='utf-8')
            data = (tmp / rel).read_bytes()
            return lib.conn.execute('INSERT INTO books(title,author,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time) '
                                    'VALUES(?,?,?,?,?,?,?,?,?)', (title, '甲', rel, len(data), 'txt', f'c{k[0]}',
                                                                  hashlib.sha256(data).hexdigest(), len(text), 'x')).lastrowid
        keep_ids = []
        for i in range(6):
            t = gen(100 + i, 60_000)
            keep_ids.append(add(f'书{i}', t))
            add(f'书{i} 残本', t[:40_000])
            add(f'别名{i}', t)
        lib.conn.commit()
        (tmp / '_quarantine' / 'old').mkdir(parents=True, exist_ok=True)
        (tmp / '_quarantine' / 'old' / '孤本.txt').write_text(gen(999, 20_000), encoding='utf-8')
        tm = adm.TaskManager()
        task = tm.create('dedup_auto')
        tm.run_in_process(task, 'dedup_auto', tmp)
        for _ in range(600):
            if task.status in ('done', 'error', 'cancelled'):
                break
            _t.sleep(0.2)
        check('一键去重 子进程跑完', (task.status, task.error), ('done', None))
        left = {r[0] for r in lib.conn.execute("SELECT id FROM books WHERE file_path NOT LIKE 'books/_restored/%'")}
        check('一键去重 每本只留一份最全的', left, set(keep_ids))
        check('一键去重 隔离区里库里没有的找回入库', lib.conn.execute("SELECT COUNT(*) FROM books WHERE file_path LIKE 'books/_restored/%'").fetchone()[0], 1)
        files = [p.name for p in (tmp / '_quarantine').rglob('*') if p.is_file()]
        check('一键去重 隔离区清空', files, [])
        t2 = adm.Task('again', 'dedup_auto')
        adm.task_dedup_auto(t2, tmp)
        check('一键去重 再点一次什么都不清', (t2.detail.get('removed'), t2.detail.get('purged')), (0, 0))
        lib.conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def reuse_cases():
    """v4.9.5 扫描完再点去重不重扫；旧版本（只差说明文字）的核对结论照样用；全库一起找候选和逐本找结果一样"""
    import random
    import hashlib
    import mylib_admin as adm
    import fulldedup as fd
    from mylib_core import Library
    import migrate_db
    fd.READ_MB_PER_S = 100000
    adm.VERIFY_PAUSE = 0
    pool = [chr(c) for c in range(0x4E00, 0x4E00 + 3500)]

    def gen(seed, n):
        r = random.Random(seed)
        return ''.join(''.join(r.choices(pool, k=r.randint(20, 120))) + '。\n' for _ in range(n // 70))
    tmp = Path(tempfile.mkdtemp(prefix='mylib_reuse_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        k = [0]

        def add(title, text):
            k[0] += 1
            rel = f'books/x/{k[0]}.txt'
            (tmp / rel).write_text(text, encoding='utf-8')
            data = (tmp / rel).read_bytes()
            return lib.conn.execute('INSERT INTO books(title,author,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time) '
                                    'VALUES(?,?,?,?,?,?,?,?,?)', (title, '甲', rel, len(data), 'txt', f'c{k[0]}',
                                                                  hashlib.sha256(data).hexdigest(), len(text), 'x')).lastrowid
        keep_ids = []
        for i in range(5):
            t = gen(300 + i, 50_000)
            keep_ids.append(add(f'书{i}', t))
            add(f'书{i} 残本', t[:30_000])
            add(f'书{i} 中段', t[10_000:35_000])
        lone = add('孤本', gen(777, 8_000))
        keep_ids.append(lone)
        lib.conn.commit()

        # ① 全库一起找候选 == 逐本找
        st = adm.Task('s0', 'dedup_scan')
        adm.task_dedup_scan(st, tmp)
        idx = fd.Index(tmp)
        ids = [r[0] for r in idx.conn.execute('SELECT book_id FROM doc')]
        allc = fd.candidates_all(st, idx, ids)
        one = {}
        for a in ids:
            cnt, used = idx.candidates(idx.fps_of(a), exclude=a)
            if used:
                one[a] = (dict(cnt), used)
        check('全库一起找候选 和逐本找一样', {a: (dict(c), u) for a, (c, u) in allc.items()}, one)

        # ② 结论版本号换成旧的 tile2（判断规则相同）：再扫描一本正文都不用读
        n = idx.conn.execute("UPDATE verdict SET v = 'tile2#' || substr(v, instr(v, '#') + 1)").rowcount
        idx.conn.commit()
        idx.close()
        check('有核对结论可改', n > 0, True)
        st2 = adm.Task('s1', 'dedup_scan')
        adm.task_dedup_scan(st2, tmp)
        check('旧版本 tile2 的结论照样用、不重读正文', '这次新读 0 本' in st2.message, True)
        check('扫描结果记下书库签名', bool(st2.detail.get('lib_sig')), True)
        check('签名和现在一样', st2.detail['lib_sig'], adm.dedup_lib_sig(tmp))

        # ③ 用扫描结果直接去重：不再跑第 1 步
        slim = {k_: st2.detail.get(k_) for k_ in ('total_books', 'total_removable', 'after_dedup', 'kept_why', 'scanned_at')}
        t3 = adm.Task('a1', 'dedup_auto')
        adm.task_dedup_auto(t3, tmp, st2._dedup_groups, slim, {})
        logs = '\n'.join(t3.logs)
        check('去重直接用扫描结果', '直接用刚才扫描的结果' in logs, True)
        check('没有重新找候选、核对', ('找候选' in logs) or ('核对正文' in logs), False)
        left = {r[0] for r in lib.conn.execute("SELECT id FROM books WHERE file_path NOT LIKE 'books/_restored/%'")}
        check('用扫描结果去重 每本只留一份最全的', left, set(keep_ids))
        check('用扫描结果去重 隔离区清空', [p_.name for p_ in (tmp / '_quarantine').rglob('*') if p_.is_file()], [])
        check('扫描后书库变了 签名不一样', st2.detail['lib_sig'] != adm.dedup_lib_sig(tmp), True)
        lib.conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cached_plan_cases():
    """v4.9.5 扫描过一轮后点「去重」：不重扫，只按存下的核对结论清；扫描后改过 / 新加的书不动；没扫描过才先扫描"""
    import random
    import hashlib
    import os
    import mylib_admin as adm
    import fulldedup as fd
    from mylib_core import Library
    import migrate_db
    fd.READ_MB_PER_S = 100000
    adm.VERIFY_PAUSE = 0
    pool = [chr(c) for c in range(0x4E00, 0x4E00 + 3500)]

    def gen(seed, n):
        r = random.Random(seed)
        return ''.join(''.join(r.choices(pool, k=r.randint(20, 120))) + '。\n' for _ in range(n // 70))
    tmp = Path(tempfile.mkdtemp(prefix='mylib_cached_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        k = [0]

        def add(title, text):
            k[0] += 1
            rel = f'books/x/{k[0]}.txt'
            (tmp / rel).write_text(text, encoding='utf-8')
            data = (tmp / rel).read_bytes()
            return lib.conn.execute('INSERT INTO books(title,author,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time) '
                                    'VALUES(?,?,?,?,?,?,?,?,?)', (title, '甲', rel, len(data), 'txt', f'c{k[0]}',
                                                                  hashlib.sha256(data).hexdigest(), len(text), 'x')).lastrowid
        texts, keep_ids, part = {}, [], {}
        for i in range(5):
            t = gen(500 + i, 50_000)
            texts[i] = t
            keep_ids.append(add(f'书{i}', t))
            part[i] = add(f'书{i} 残本', t[:30_000])
        lib.conn.commit()

        # 没扫描过：点去重要先扫描
        check('没扫描过 has_full_scan=False', fd.has_full_scan(tmp), False)
        s0 = adm.Task('s0', 'dedup_scan')
        adm.task_dedup_scan(s0, tmp)
        check('扫描完 has_full_scan=True', fd.has_full_scan(tmp), True)
        full_rm = sorted(b['id'] for ly in ('hash', 'title', 'stub') for g in s0._dedup_groups[ly] for b in g['remove'])

        # 按存下结论排出来的 == 完整扫描排出来的
        s1 = adm.Task('s1', 'dedup_scan')
        adm.task_dedup_scan(s1, tmp, cached=True)
        c_rm = sorted(b['id'] for ly in ('hash', 'title', 'stub') for g in s1._dedup_groups[ly] for b in g['remove'])
        check('按存下结论 和完整扫描清的一样', c_rm, full_rm)

        # 扫描后：书0 残本改了（多了独有内容）、加了一本书1 的新副本 → 这次都不动
        f0 = tmp / lib.conn.execute('SELECT file_path FROM books WHERE id=?', (part[0],)).fetchone()[0]
        f0.write_text(texts[0][:30_000] + gen(9999, 3000), encoding='utf-8')
        os.utime(f0, None)
        newdup = add('书1 新副本', texts[1][:20_000])
        lib.conn.commit()
        t2 = adm.Task('a', 'dedup_auto')
        adm.task_dedup_auto(t2, tmp)
        logs = '\n'.join(t2.logs)
        check('去重不重扫（没有检查全库文件 / 找候选 / 读正文取指纹）', any(w in logs for w in ('检查书库文件', '找候选', '读正文取指纹')), False)
        check('去重用了存下的结论', '用上次扫描的核对结论' in logs, True)
        left = {r[0] for r in lib.conn.execute("SELECT id FROM books WHERE file_path NOT LIKE 'books/_restored/%'")}
        check('扫描后改过的书不清', part[0] in left, True)
        check('扫描后新加的书不清（等下次扫描）', newdup in left, True)
        check('其余核对过的照样清', left, set(keep_ids) | {part[0], newdup})

        # 隔离区里旧版本（没记算法版本）判「可以删」的：要按新规则重核，有独有内容的不能删
        qf = tmp / '_quarantine' / 'old' / '旧判可删.txt'
        qf.parent.mkdir(parents=True, exist_ok=True)
        qf.write_text(texts[2][:20_000] + gen(4242, 3000), encoding='utf-8')
        stq = qf.stat()
        idx = fd.Index(tmp)
        kid = keep_ids[2]
        kident = idx.conn.execute('SELECT ident FROM doc WHERE book_id=?', (kid,)).fetchone()[0]
        idx.conn.execute('INSERT OR REPLACE INTO qdoc(path, sig, verdict, into_id, into_ident, size, ver) VALUES(?,?,?,?,?,?,NULL)',
                         (qf.relative_to(tmp).as_posix(), f'{stq.st_size}:{stq.st_mtime_ns}', 'ok', kid, kident, stq.st_size))
        idx.conn.commit()
        idx.close()
        pt = adm.Task('p', 'purge_quarantine')
        fd.purge(pt, tmp, True)
        check('隔离区旧版本判可删的 按新规则重核 有独有内容不删', qf.exists(), True)
        if qf.exists():
            qf.unlink()

        # 再点扫描：新加的这次能核对出来
        s3 = adm.Task('s3', 'dedup_scan')
        adm.task_dedup_scan(s3, tmp)
        rm3 = {b['id'] for ly in ('hash', 'title', 'stub') for g in s3._dedup_groups[ly] for b in g['remove']}
        check('再扫描 新副本被核对出来', newdup in rm3, True)
        check('再扫描 改过的残本有独有内容 不清', part[0] in rm3, False)
        lib.conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



def versions_cases():
    """v4.9.9 同一部书的不同版本(扫描里比内容):独有的只是感谢名单 / 作者的话 → 并进正文更全的那本;
    各有真正的正文(番外)→ 都留;长的那本多出来的只是名单 → 留短的"""
    import random
    import hashlib
    import mylib_admin as adm
    import fulldedup as fd
    from mylib_core import Library
    import migrate_db
    fd.READ_MB_PER_S = 100000
    pool = [chr(c) for c in range(0x4E00, 0x4E00 + 3500)]

    def gen(seed, n):
        r, out, k = random.Random(seed), [], 0
        while k < n:
            ln = r.randint(20, 120)
            out.append(''.join(r.choices(pool, k=ln)) + '。\n')
            k += ln + 2
        return ''.join(out)
    names = '、'.join(gen(300 + i, 8).strip('。\n') for i in range(400))
    thanks = '\n感谢在投喂霸王票和灌溉营养液的小天使:' + names + '\n'
    tmp = Path(tempfile.mkdtemp(prefix='mylib_ver_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        n = [0]

        def add(title, author, text):
            n[0] += 1
            rel = f'books/x/{n[0]}.txt'
            data = text.encode('utf-8')
            (tmp / rel).write_bytes(data)
            sql = ('INSERT INTO books(title,author,raw_title,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?)')
            return lib.conn.execute(sql, (title, author, title, rel, len(data), 'txt', f'c{n[0]}', hashlib.sha256(data).hexdigest(), len(data) // 2, 'x')).lastrowid
        body = gen(1, 80_000)
        body2 = gen(2, 80_000)
        ids = {
            # 一:带感谢名单的版本(更长)vs 带一章番外的版本 → 名单那本并进番外那本
            'thanks': add('甲书', '甲', body[:40_000] + thanks + body[40_000:] + thanks),
            'extra': add('甲书 全本', '甲', body + '番外\n' + gen(9, 3000)),
            # 二:各有一章不同的番外 → 都留
            'e1': add('乙书', '乙', body2 + gen(11, 3000)),
            'e2': add('乙书 番外版', '乙', body2 + gen(12, 3000)),
        }
        lib.conn.commit()
        t = adm.Task('v', 'dedup_scan')
        with contextlib.redirect_stdout(io.StringIO()):
            adm.task_dedup_scan(t, tmp)
        fate = {}
        for ly in ('hash', 'title', 'stub'):
            for g in t._dedup_groups[ly]:
                for x in g['remove']:
                    fate[x['id']] = g['keep']['id']
        check('版本 独有的只是感谢名单 → 并进正文更全的(带番外)那本', fate.get(ids['thanks']), ids['extra'])
        check('版本 正文更全的那本留下', ids['extra'] in fate, False)
        check('版本 各有一章不同的番外 → 都留', (ids['e1'] in fate, ids['e2'] in fate), (False, False))
        # 第二次扫描:结论记住了,不重读
        t2 = adm.Task('v2', 'dedup_scan')
        with contextlib.redirect_stdout(io.StringIO()):
            adm.task_dedup_scan(t2, tmp)
        fate2 = {x['id'] for ly in ('hash', 'title', 'stub') for g in t2._dedup_groups[ly] for x in g['remove']}
        check('版本 第二次扫描结论一样', ids['thanks'] in fate2, True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def fast_purge_cases():
    """v4.9.6 一键去重第 3 步「清理隔离区」：第 2 步刚挪进去、核对过的副本直接删，不再一本本重读核对"""
    import random
    import hashlib
    import mylib_admin as adm
    import fulldedup as fd
    from mylib_core import Library
    import migrate_db
    fd.READ_MB_PER_S = 100000
    adm.VERIFY_PAUSE = 0
    pool = [chr(c) for c in range(0x4E00, 0x4E00 + 3500)]

    def gen(seed, n):
        r = random.Random(seed)
        return ''.join(''.join(r.choices(pool, k=r.randint(20, 120))) + '。\n' for _ in range(n // 70))
    tmp = Path(tempfile.mkdtemp(prefix='mylib_fastpurge_'))
    try:
        lib = Library(tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            migrate_db.migrate(tmp / 'library.db')
        (tmp / 'books' / 'x').mkdir(parents=True, exist_ok=True)
        k = [0]

        def add(title, text):
            k[0] += 1
            rel = f'books/x/{k[0]}.txt'
            (tmp / rel).write_text(text, encoding='utf-8')
            data = (tmp / rel).read_bytes()
            return lib.conn.execute('INSERT INTO books(title,author,file_path,file_size,file_ext,content_hash,raw_hash,word_count,import_time) '
                                    'VALUES(?,?,?,?,?,?,?,?,?)', (title, '甲', rel, len(data), 'txt', f'c{k[0]}',
                                                                  hashlib.sha256(data).hexdigest(), len(text), 'x')).lastrowid
        keep_ids, dup_ids, uniq = [], [], None
        for i in range(4):
            t = gen(700 + i, 50_000)
            keep_ids.append(add(f'书{i}', t))
            dup_ids.append(add(f'书{i} 残本', t[:30_000]))
        lib.conn.commit()
        # 隔离区里还有一个老文件：带独有内容（书库里没有）→ 要核对、要找回
        old = tmp / '_quarantine' / 'old' / '老文件.txt'
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text(gen(4242, 20_000), encoding='utf-8')

        s0 = adm.Task('s0', 'dedup_scan')
        adm.task_dedup_scan(s0, tmp)
        seen = []
        orig = fd._classify_one

        def spy(f, *a, **kw):
            seen.append(Path(f).name)
            return orig(f, *a, **kw)
        fd._classify_one = spy
        try:
            t = adm.Task('a', 'dedup_auto')
            adm.task_dedup_auto(t, tmp)
        finally:
            fd._classify_one = orig
        logs = '\n'.join(t.logs)
        check('一键去重 刚挪进隔离区的副本 清理时不再重读', [x for x in seen if x != '老文件.txt'], [])
        check('一键去重 老文件照样核对', '老文件.txt' in seen, True)
        left = {r[0] for r in lib.conn.execute("SELECT id FROM books WHERE file_path NOT LIKE 'books/_restored/%'")}
        check('一键去重 副本清掉、保留版都在', left, set(keep_ids))
        qleft = [p.name for p in (tmp / '_quarantine').rglob('*.txt')]
        check('一键去重 核对过的副本已从隔离区删掉', qleft, [])
        check('一键去重 老文件（书库没有）找回入库', (tmp / 'books' / '_restored' / '老文件.txt').exists(), True)
        check('日志写明直接删', '清理隔离区时直接删' in logs, True)
        lib.conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

if __name__ == '__main__':      # 子进程（spawn）会重新导入这个文件：用例只在主进程里跑
    e2e()
    guard_cases()
    variant_cases()
    undo_chain_case()
    batch_cases()
    accuracy_audit_cases()
    process_cases()
    heading_cases()
    rerun_cases()
    quarantine_cases()
    fulldedup_cases()
    auto_cases()
    reuse_cases()
    cached_plan_cases()
    fast_purge_cases()
    versions_cases()
    version_cases()
    pairwise_cases()
    print('\n'.join(FAILS) if FAILS else '整理 / 查重回归用例全部通过')
    sys.exit(1 if FAILS else 0)
