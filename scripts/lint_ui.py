#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""界面规范检查：python scripts/lint_ui.py [--list] [--update]
规则来自 docs/界面规范.md（和画廊 / 语言桥同一套口味），扫 frontend/ 下的 js / html / css：
  EXPLAIN 说明文字 · SMALL 内联样式里的说明 · BUTTON 动词句 / 过长的按钮 · GUIDE「请先…」式提示
  PLACEHOLDER 非名词占位 · EMPTY 空状态没写「暂无」· DASH 含义不明的「—」· STAR ☆★ 字符
  INLINE 内联 style 写死的字号 / 色值 / 间距 · CSS 样式里写死的 px 字号、十六进制色值（shared/ui.css 是 token 文件，不查）
老页面（书架、阅读器、主题编辑器）还有大量存量，所以用基线：scripts/lint_ui_baseline.json 记着每一类现在有多少处，
**只许减不许增**——哪一类比基线多就返回 1。改完一批存量后跑 --update 把基线降下来。
  --list    逐条列出
  --update  把当前数量写成新基线（只在数量下降时用）
"""
import json
import re
import sys
from collections import Counter
from pathlib import Path

VERB_BUTTON = re.compile(r"^(去|先|按清单|让|从|把|看|给|点一下|点击|再|只看|拉进|挂到|存成|打开这|加到|开聊|清空|合并|应用到|绑定|解除)")
PLUS_NAMED = re.compile(r"^[+＋]\s*\S")
GUIDE = re.compile(r"(请先|先在|先点|先填|先选|先写|先建|点一下|再点|记得|去【[^】]+】)")
EXPLAIN = re.compile(r'<(div|p|span)([^>]*)class="[^"]*\b(muted|desc|hint|help|tip|sub|note|small)\b[^"]*"([^>]*)>([^<$]{8,})</\1>')
# 说明文字的第二种写法：<small>，或者带内联 style 的 div/span/p/label。
# 1.15.1 那轮只清了 class="muted" 一类，这两种一条都没查到。
SMALL_TAG = re.compile(r"<small\b[^>]*>([^<$]{6,})</small>")
INLINE_TEXT = re.compile(r'<(div|span|p|label)\b[^>]*style="[^"]*"[^>]*>([^<${}]{12,})<')
BUTTON = re.compile(r"<button[^>]*>([^<${}]{1,40})</button>")
PH = re.compile(r'placeholder="([^"]*)"')
STAR = re.compile(r"[☆★]")
# 空状态：规范要求一律「暂无」
EMPTY = re.compile(r'["\'>]\s*(还没有[^"\'`<>]{0,20}|暂时没有[^"\'`<>]{0,20}|一个也没有[^"\'`<>]{0,10})\s*["\'<]')
DASH = re.compile(r'>\s*(—|--\s*[^<]{0,12}\s*--)\s*<')
# 内联 style 里的硬编码
INLINE_STYLE = re.compile(r'style="([^"]*)"')
HARD = re.compile(r"(font-size:\s*\d+(?:\.\d+)?px|#[0-9a-fA-F]{3,8}\b"
                  r"|border-radius:\s*\d+px|(?:padding|margin|gap)[a-z-]*:\s*[^;\"']*\d+px)")
CSS_FS = re.compile(r"font-size:\s*\d+(?:\.\d+)?px")
CSS_HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")
SKIP = ("vendor",)
SKIP_FILES = ()
# 用户自己会说的话（悬浮球快捷提问），不是界面提示
ALLOW = {"我该先点哪个"}
# 状态词，不是说明文字（规范允许「未安装接轨扩展」这类）
ALLOW_TEXT = {"非 git 安装"}
# 名词占位符白名单：规范允许的短名词，以及路径/端口这类示例
PH_OK = {"搜索", "名称", "名字", "题材", "风格", "界面", "内容", "标签", "章号", "密码",
         "用户名", "模式", "替换", "注释", "关键词", "标题", "素材", "角色描述", "文风要求",
         "补充设定", "关系细节", "新故事线", "图片地址", "仓库地址", "待办内容", "系统提示词",
         "文件夹名字", "简介", "备注", "描述", "地址", "端口"}
PH_BAD_TAIL = ("…", "...", "吧", "回车")
# 两字动作词，规范明确允许
BTN_OK = {"去重", "整理", "入库", "继续", "重扫", "停止", "移入", "核查", "找回", "复制", "保存", "删除", "导出", "导入", "测试", "清空", "取消", "确定", "完成", "刷新", "合并", "同步",
          "重试", "应用", "还原", "撤销", "关闭", "返回", "编辑", "重命名", "新建", "添加",
          "生成", "同步", "安装", "卸载", "更新", "检查", "扫描", "备份", "恢复", "预览"}


def scan(root: Path, quiet: bool = False) -> Counter:
    static = root / "frontend"
    total = Counter()
    for f in sorted(static.rglob("*")):
        if f.suffix not in (".js", ".html", ".css") or any(p in f.parts for p in SKIP) or f.name in SKIP_FILES:
            continue
        text = f.read_text(encoding="utf-8", errors="ignore")
        rel = f.relative_to(static)

        def rep(kind, pos, msg):
            total[kind] += 1
            if not quiet:
                line = text.count("\n", 0, pos) + 1
                print(f"{kind:12} {rel}:{line}  {msg.strip()[:80]}")

        def cn(s):
            return bool(re.search(r"[\u4e00-\u9fff]", s))

        if f.suffix in (".js", ".html"):
            for m in EXPLAIN.finditer(text):
                if "id=" in m.group(2) + m.group(4):
                    continue
                if m.group(5).strip() in ALLOW_TEXT:
                    continue
                rep("EXPLAIN", m.start(), m.group(5))
            for m in SMALL_TAG.finditer(text):
                if cn(m.group(1)):
                    rep("SMALL", m.start(), m.group(1))
            for m in INLINE_TEXT.finditer(text):
                if cn(m.group(2)):
                    rep("SMALL", m.start(), m.group(2))
            for m in BUTTON.finditer(text):
                lab = m.group(1).strip()
                # 「保存」「删除」「清空」这类两字动作词是允许的，只有带宾语才算动词句
                if lab in BTN_OK:
                    continue
                if VERB_BUTTON.search(lab) or PLUS_NAMED.search(lab) or len(lab) > 8 or "，" in lab:
                    rep("BUTTON", m.start(), lab)
            for m in re.finditer(r"[\"'`]([^\"'`\n]{2,60})[\"'`]", text):
                s = m.group(1)
                if s in ALLOW:
                    continue
                if cn(s) and GUIDE.search(s):
                    rep("GUIDE", m.start(), s)
            for m in PH.finditer(text):
                v = m.group(1).strip()
                if "${" in v or not cn(v):
                    continue        # 模板变量、纯 ASCII（路径、端口、网址示例）可以
                bad = (v not in PH_OK and len(v) > 4) or v.endswith(PH_BAD_TAIL) \
                    or v.startswith(("例", "如：", "如 ", "+", "＋")) \
                    or (v.startswith("搜") and v != "搜索") or "=" in v or "（" in v
                if bad:
                    rep("PLACEHOLDER", m.start(), v)
            for m in EMPTY.finditer(text):
                rep("EMPTY", m.start(), m.group(1))
            for m in DASH.finditer(text):
                rep("DASH", m.start(), m.group(0))
            for m in STAR.finditer(text):
                rep("STAR", m.start(), text[max(0, m.start() - 20):m.start() + 10].replace("\n", " "))
            for m in INLINE_STYLE.finditer(text):
                for h in HARD.finditer(m.group(1)):
                    rep("INLINE", m.start(), h.group(0))
        if f.name != "ui.css":
            for m in CSS_FS.finditer(text):
                rep("CSS", m.start(), m.group(0))
            for m in CSS_HEX.finditer(text):
                line_start = text.rfind("\n", 0, m.start()) + 1
                head = text[line_start:m.start()]
                # 变量定义（一行可以定义好几个：--wood:#..; --wood-dark:#..;）
                if re.search(r"--[\w-]+\s*:\s*[^;]*$", head):
                    continue
                # 规范：遮罩与文字阴影里的黑白除外。color-mix / 渐变 / shadow 里的
                # #fff #000 是不透明度写法，不是配色，不计数。
                if m.group(0).lower() in ("#fff", "#000", "#ffffff", "#000000") and \
                   any(k in head for k in ("color-mix(", "gradient(", "shadow:", "mask")):
                    continue
                rep("CSS", m.start(), m.group(0))
    return total




if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    base_file = root / "scripts" / "lint_ui_baseline.json"
    now = scan(root, quiet="--list" not in sys.argv)
    if "--update" in sys.argv:
        base_file.write_text(json.dumps(dict(sorted(now.items())), ensure_ascii=False, indent=1), encoding="utf-8")
        print("基线已更新：", dict(sorted(now.items())))
        sys.exit(0)
    base = json.loads(base_file.read_text(encoding="utf-8")) if base_file.exists() else {}
    worse = {k: (base.get(k, 0), v) for k, v in now.items() if v > base.get(k, 0)}
    for k in sorted(set(base) | set(now)):
        print(f"{k:12} {now.get(k, 0):5}  基线 {base.get(k, 0)}")
    if worse:
        print("比基线多了：" + "、".join(f"{k} {a}→{b}" for k, (a, b) in worse.items()) + "（加 --list 看明细）")
    sys.exit(1 if worse else 0)
