# -*- coding: utf-8 -*-
"""界面一致性检查：python scripts/check_ui.py
1. 关闭按钮：凡是内容为 × / ✕ / 关闭 / 收起、点击调用 close*/toggle* 的元素，必须带 class="xbtn"
2. .xbtn 样式块在书房页和阅读器里必须逐字相同
3. 不许再给 .xbtn 以外的选择器单写「关闭按钮」样式（.close / -close / -x 且带 font-size）
有问题返回码 1。"""
import re, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent / 'frontend'
bad = []
blocks = {}
for f in sorted(ROOT.rglob('*')):
    if f.suffix not in ('.html', '.js'): continue
    s = f.read_text('utf-8'); rel = f.relative_to(ROOT)
    for m in re.finditer(r'<(\w+)\b([^<>]*)>\s*(?:收起\s*)?(×|✕|✖|&times;|关闭|收起)\s*(?:✕|×)?\s*</\1>', s):
        attrs = m.group(2)
        oc = re.search(r'onclick=\\?["\']([^"\']*)', attrs)
        if not oc or not re.match(r'\s*(?:\w+\.)?(?:\w*[cC]lose\w*|toggle(?:Ambient|QuillSettings|QuillApi)\w*)\(', oc.group(1)): continue
        if not re.search(r'class=\\?["\'][^"\']*\bxbtn\b', attrs):
            bad.append(f'{rel}:{s.count(chr(10), 0, m.start()) + 1} 关闭按钮没用 .xbtn → {m.group(0)[:90]}')
    b = re.search(r'/\* xbtn:begin.*?xbtn:end \*/', s, re.S)
    if b: blocks[str(rel)] = b.group(0)
    for m in re.finditer(r'(^|\})\s*([^{}]*(?:\.close|-close|\.qs-top-x|\.tt-x|\.qt-x|\.qcal-x)\b[^{}]*)\{([^}]*)\}', s, re.M):
        if 'font-size' in m.group(3) and 'xbtn' not in m.group(2) and '.cv-close' not in m.group(2):   # .cv-close 是整页视图左上角的「← 返回」，不是关闭 ×
            bad.append(f'{rel}:{s.count(chr(10), 0, m.start(2)) + 1} 单独给关闭按钮写了样式 → {m.group(2).strip()[:60]}')
for need in ('home/index.html', 'reader/index.html'):
    if need not in blocks: bad.append(f'{need} 缺 .xbtn 样式块')
if len(set(blocks.values())) > 1: bad.append('.xbtn 样式块在各页不一致：' + '、'.join(blocks))
print('\n'.join(bad) if bad else '界面一致性检查通过（关闭按钮 %d 页同一套样式）' % len(blocks))
sys.exit(1 if bad else 0)
