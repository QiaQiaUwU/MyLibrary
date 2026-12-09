# -*- coding: utf-8 -*-
"""按正文找重复候选：书名、作者完全不一样，内容却是同一本（改了名的、文件名乱的、作者填错的）。

做法参考 datasketch 的 MinHash + LSH（https://github.com/ekzhu/datasketch），纯 Python 实现、不加依赖：
  · 每本书取正文开头 2 万字（去掉空白和标点），切成 8 字一段的「片段」；
  · 用「单次哈希分桶」的 MinHash（one-permutation hashing）：每段算一次 crc32，按值分进 64 个桶，每桶留最小值，
    64 个数就是这本书的签名。两本书签名里相同的比例 ≈ 两本开头内容的重合度（Jaccard）；
  · LSH 分段：64 个数切成 16 段、每段 4 个，任意一段完全相同就互为候选——
    重合度 0.5 的两本大约 64% 的概率被找到，0.8 的几乎必中（1-(1-s^4)^16）。然后用签名估一次重合度，低于 0.6 的扔掉；
  · 签名按文件的原始哈希缓存在库里，书没变就不重算。

这里只**找候选**，不判断删谁：候选组交给去重原有的正文核对（短本全部内容在长本里才清，对不上都留）。
"""
import re
import zlib
import struct
from collections import defaultdict

HEAD_CHARS = 20000
SHINGLE = 8
NBINS = 64
BANDS, ROWS = 16, 4
MIN_SIM = 0.6
MAX_BUCKET = 40        # 一个桶里挤了太多本：多半是网站声明、通用序言，不当候选
_EMPTY = 0xFFFFFFFF
_NOISE = re.compile(r'[\s\u3000\W_]+', re.UNICODE)


def read_head(path, nchars=HEAD_CHARS):
    try:
        with open(path, 'rb') as f:
            raw = f.read(nchars * 4 + 4096)
    except Exception:
        return ''
    for enc in ('utf-8', 'gb18030', 'big5', 'utf-16'):
        try:
            t = raw.decode(enc)
            break
        except UnicodeDecodeError:
            # 截断在多字节字符中间：去掉末尾几字节再试
            try:
                t = raw[:-3].decode(enc)
                break
            except Exception:
                continue
    else:
        t = raw.decode('utf-8', errors='ignore')
    t = _NOISE.sub('', t)
    # 跳过开头 300 字（网站声明、简介最容易雷同），够长才跳
    if len(t) > 3000:
        t = t[300:]
    return t[:nchars]


def signature(text):
    """one-permutation MinHash：64 个桶各自的最小哈希；空桶向后借（densification），保证可比"""
    if len(text) < SHINGLE * 50:
        return None
    bins = [_EMPTY] * NBINS
    crc = zlib.crc32
    for i in range(0, len(text) - SHINGLE + 1):
        h = crc(text[i:i + SHINGLE].encode('utf-8'))
        b = h & (NBINS - 1)
        v = h >> 6
        if v < bins[b]:
            bins[b] = v
    # 内容太单调（一整页同一个字、反复粘贴的一句话）：64 个桶填不满一半，签名没有区分度，不参与
    if sum(1 for v in bins if v != _EMPTY) < NBINS // 2:
        return None
    for k in range(NBINS):
        if bins[k] == _EMPTY:
            j = (k + 1) % NBINS
            while bins[j] == _EMPTY:
                j = (j + 1) % NBINS
            bins[k] = bins[j]
    return tuple(bins)


def pack(sig):
    return struct.pack(f'<{NBINS}I', *sig)


def unpack(blob):
    return struct.unpack(f'<{NBINS}I', blob)


def similarity(a, b):
    return sum(1 for x, y in zip(a, b) if x == y) / NBINS


def candidate_pairs(sigs):
    """sigs: {book_id: signature} → [(id1, id2, 估计的重合度)]"""
    buckets = defaultdict(list)
    for bid, sig in sigs.items():
        for band in range(BANDS):
            buckets[(band, sig[band * ROWS:(band + 1) * ROWS])].append(bid)
    seen = set()
    out = []
    for ids in buckets.values():
        if len(ids) < 2 or len(ids) > MAX_BUCKET:
            continue
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                a, b = ids[i], ids[j]
                key = (a, b) if a < b else (b, a)
                if key in seen:
                    continue
                seen.add(key)
                s = similarity(sigs[a], sigs[b])
                if s >= MIN_SIM:
                    out.append((key[0], key[1], s))
    return out
