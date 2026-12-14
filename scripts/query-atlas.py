#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""query-atlas.py — 知识图谱切片查询（辅导现场读图谱的唯一入口）。

为什么必须存在
--------------
`references/atlas-graph.snapshot.json` 是 k12-math-atlas 导出的离线快照
（400+ KB，216 节点 / 187 桥 / 205 术语 / 435 公式）。**不要把整份读进对话**：
它会吃掉大半上下文，还会把不相关的章节噪声混进推理。辅导只需要「当前这一篇
+ 前后站 + 本学段术语口径 + 深链」，几百字足够。

三条硬约定
----------
1. **切片 ≤ 700 字，永不因超长退出。** 内容多时按固定优先级裁剪（先砍术语条数，
   再砍前后站，再压本质），同一输入必得同一输出。辅导现场拿不到图谱比拿不到
   全文糟糕得多——所以宁可截断，也不能 exit 1 让模型去盲猜。
2. **术语按学段取档。** 走 `defnBy[学段]`，取不到回落 `defn`；这就回答了
   「初中讲抛物线」和「高中讲抛物线」口径不同的问题。
3. **只读快照，不联网。** 版本漂移由 `--check` 报（退出 1 并打印修法），
   不靠「定时 CI 比对」——没人看就会静默过期。

用法
----
    python scripts/query-atlas.py --node j:m2-02-05-pythagoras
    python scripts/query-atlas.py --node m2-02-05-pythagoras --stage s
    python scripts/query-atlas.py --term 对称性
    python scripts/query-atlas.py --search 一元二次
    python scripts/query-atlas.py --check              # 快照/映射版本是否对齐
    python scripts/query-atlas.py --sync <atlas/contract/atlas-graph.json>

退出码：0 成功 / 1 找不到或校验不过 / 2 快照缺失或损坏
"""
import argparse
import io
import json
import os
import sys

from _compat import setup_console

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SNAPSHOT = os.path.join(ROOT, 'references', 'atlas-graph.snapshot.json')
MAP = os.path.join(ROOT, 'references', 'atlas-map.json')

BUDGET = 700                      # 切片硬上限（字符数，中文按 1 字算）
BASE = 'https://ttbingo.github.io/k12-math-atlas/'
STAGE_PAGE = {'p': 'primary.html', 'j': 'junior.html', 's': 'senior.html'}
STAGE_CN = {'p': '小学', 'j': '初中', 's': '高中'}

# 裁剪档位：从「全量」到「只剩骨架」，逐级尝试，第一个塞得进预算的就用。
# 顺序即优先级：术语条数 → 前后站 → 本质长度 → 版本行。
LEVELS = (
    dict(ess=110, nb=2, tm=2, tlen=100, ver=True),
    dict(ess=110, nb=2, tm=1, tlen=100, ver=True),
    dict(ess=90, nb=1, tm=1, tlen=90, ver=False),
    dict(ess=70, nb=1, tm=1, tlen=70, ver=False),
    dict(ess=50, nb=0, tm=1, tlen=60, ver=False),
    dict(ess=40, nb=0, tm=0, tlen=0, ver=False),
    # 最后一级只留「节点行 + 深链」：再省也不能省掉回原文的入口
    dict(ess=0, nb=0, tm=0, tlen=0, ver=False),
)


def clip(s, n):
    s = (s or '').strip()
    if n <= 0 or len(s) <= n:
        return s
    return s[:n - 1].rstrip() + '…'


def clip_smart(s, n):
    """按句读收尾截断：宁可短一点，也别把一句话切在半截。

    「…斜边就被 a²+b² 锁死，没有第二种可能——所以梯子位置一摆，顶端高度就定…」
    这种以「就定」结尾的片段，模型读起来比缺一半还糟。
    """
    s = (s or '').strip()
    if n <= 0 or len(s) <= n:
        return s
    window = s[:n]
    for mark in ('。', '；', '！', '？'):
        cut = window.rfind(mark)
        if cut >= n * 0.55:
            return window[:cut + 1]
    cut = max(window.rfind('，'), window.rfind('、'))
    if cut >= n * 0.7:
        return window[:cut].rstrip('，、') + '…'
    return window[:n - 1].rstrip() + '…'


def assemble(lines, link, budget):
    """拼接并做最后一层兜底：**可以舍内容，不能舍深链**。

    深链是切片唯一能回到原文的出口。预算极小时若把整段硬截，
    被切掉的恰好是最后一行（深链），切片就变成一段无法追溯的转述。
    """
    out = '\n'.join([x for x in lines if x] + ([link] if link else []))
    if len(out) <= budget:
        return out
    if link and len(link) <= budget:
        room = budget - len(link) - 1
        head = next((x for x in lines if x), '')
        if room >= 8:
            return clip(head, room) + '\n' + link
        return link
    return clip(out, budget - 1)


def load_graph(path=None):
    path = path or SNAPSHOT          # 运行时取，别在 def 里绑定默认值
    if not os.path.exists(path):
        sys.stderr.write('!! 缺 %s\n   先跑：python scripts/query-atlas.py --sync '
                         '<atlas 仓库>/contract/atlas-graph.json\n' % path)
        raise SystemExit(2)
    try:
        g = json.load(io.open(path, encoding='utf-8'))
    except ValueError as e:
        sys.stderr.write('!! 快照不是合法 JSON：%s\n' % e)
        raise SystemExit(2)
    for k in ('nodes', 'bridges', 'terms', 'formulas', 'graph_version'):
        if k not in g:
            sys.stderr.write('!! 快照缺字段 %s，可能是旧版契约\n' % k)
            raise SystemExit(2)
    return g


def index(g):
    by_ref = {n['ref']: n for n in g['nodes']}
    by_id = {}
    for n in g['nodes']:
        by_id.setdefault(n['id'], n)
    terms_of = {}
    for t in g['terms']:
        for ref in t.get('nodes') or []:
            terms_of.setdefault(ref, []).append(t)
    axes = {th['id']: th['name'] for th in (g.get('threads') or [])}
    return by_ref, by_id, terms_of, axes


def neighbors(g, ref):
    """前站 = 指向它的桥；后站 = 从它出发的桥。按 ref 排序保证确定性。"""
    prev, nxt = [], []
    for b in g['bridges']:
        if b['to'] == ref and b['from'] not in prev:
            prev.append(b['from'])
        if b['from'] == ref and b['to'] not in nxt:
            nxt.append(b['to'])
    return sorted(prev), sorted(nxt)


def stage_of(n, override=None):
    st = (override or n.get('stage') or 'j')
    return st if st in STAGE_PAGE else (n.get('stage') or 'j')


def defn_in(t, stage):
    """本学段口径优先，取不到回落 defn —— 与前端 qr-step/qr-evo 同一规则。"""
    by = t.get('defnBy') or {}
    return by.get(stage) or t.get('defn') or ''


def pick_terms(terms_of, ref, stage, title=''):
    """取该篇挂的术语，排序规则按「这一篇到底在讲什么」排：

    标题里出现的术语 > 本学段适用 > 关联篇目多（core 高） > 词名。
    没有标题加权时，勾股定理那一篇会把「全等」排在「勾股定理」前面，
    因为它关联篇目更多——对辅导来说这是错的顺序。
    """
    ts = list(terms_of.get(ref) or [])
    ts.sort(key=lambda t: (0 if t['w'] in title else 1,
                           0 if stage in (t.get('stages') or []) else 1,
                           -int(t.get('core') or 0), t['w']))
    return ts


def deep_link(n, ref):
    """深链只带 #open，不带 &from=<自己>——自引用的 from 是噪声。

    术语暂无独立锚点（#term= 属 v2 协议，未上线），所以术语切片挂到首篇。
    """
    return '%s%s#open=%s' % (BASE, STAGE_PAGE[stage_of(n)], n['id'])


def render_node(g, n, stage, lv, idx):
    by_ref, _, terms_of, axes = idx
    ref = n['ref']
    head = '[节点] %s · %s（%s%s｜%s L%s%s）' % (
        ref, n['title'], STAGE_CN[stage],
        (' ' + n['grade']) if n.get('grade') else '',
        axes.get(n.get('axis'), n.get('axis') or '未分轴'),
        n.get('level') or '?',
        '｜实验台' if n.get('hasLab') else '')
    lines = [head]
    if n.get('essence'):
        lines.append('[本质] ' + clip_smart(n['essence'], lv['ess']))

    if lv['nb']:
        prev, nxt = neighbors(g, ref)
        for label, seq in (('前站', prev[:lv['nb']]), ('后站', nxt[:lv['nb']])):
            if not seq:
                continue
            items = []
            for r in seq:
                m = by_ref.get(r)
                items.append('%s %s' % (r, m['title']) if m else r)
            lines.append('[%s] %s' % (label, ' ／ '.join(items)))

    if lv['tm']:
        ts = pick_terms(terms_of, ref, stage, n['title'])[:lv['tm']]
        if ts:
            lines.append('[术语] ' + ' ｜ '.join(
                '%s：%s' % (t['w'], clip_smart(defn_in(t, stage), lv['tlen'])) for t in ts))

    lines.append('[深链] ' + deep_link(n, ref))
    if lv['ver']:
        lines.append('[版本] ' + g['graph_version'])
    return '\n'.join(lines)


def slice_node(g, n, stage=None, budget=None):
    budget = budget or BUDGET
    stage = stage_of(n, stage)
    idx = index(g)
    for lv in LEVELS:
        out = render_node(g, n, stage, lv, idx)
        if len(out) <= budget:
            return out
    # 兜底：LEVELS 最后一级只剩「节点行 + 深链」，正常情况到不了这里
    return assemble(['[节点] %s' % n['ref']],
                    '[深链] ' + deep_link(n, n['ref']), budget)


def slice_term(g, t, stage=None, budget=None):
    budget = budget or BUDGET
    by_ref = {n['ref']: n for n in g['nodes']}
    stages = t.get('stages') or ['s']
    stage = stage or (stages[0] if stages else 's')
    head = '[术语] %s（%s｜%s｜%s）' % (
        t['w'], '/'.join(STAGE_CN.get(s, s) for s in stages),
        t.get('domain') or '未分域', t.get('category') or '未分类')

    by = t.get('defnBy') or {}
    if by:
        defn = ['  %s：%s' % (STAGE_CN[s], clip_smart(by[s], 110))
                for s in ('p', 'j', 's') if by.get(s)]
        # 通句只在有学段缺档时才承重（如拐点缺初中档）；三档齐全再挂一行，
        # 只是把高中档换个说法重复一遍，白占预算。
        missing = [s for s in stages if not by.get(s)]
        if t.get('defn') and missing:
            defn.append('  其余学段（%s）：%s' % (
                '/'.join(STAGE_CN[m] for m in missing),
                clip_smart(t['defn'], 100)))
    else:
        defn = ['[是什么] ' + clip_smart(t.get('defn') or '', 150)]

    nodes = [r for r in (t.get('nodes') or []) if r in by_ref][:2]
    link = ('[深链] ' + deep_link(by_ref[nodes[0]], nodes[0])) if nodes else ''
    node_line = ('[篇目] ' + ' ／ '.join(
        '%s %s' % (r, by_ref[r]['title']) for r in nodes)) if nodes else ''

    # 必留：标题行与深链（深链没了，这条切片对辅导就没用了）
    must = [head] + defn
    opts = [(2, node_line), (3, '[怎么用] ' + clip_smart(t.get('use') or '', 110)
                             if t.get('use') else ''),
            (4, '[提示] ' + clip(t['tag'], 60) if t.get('tag') else '')]

    def size(parts):
        return len('\n'.join([x for x in parts if x] + ([link] if link else [])))

    keep = [x for _, x in opts]
    while keep and size(must + keep) > budget:
        # 优先级最差的那条先走；同级时删靠后的，保证确定性
        drop = max(range(len(keep)), key=lambda i: (opts[i][0], i))
        keep.pop(drop)
        opts.pop(drop)

    out = assemble([head] + defn + keep, link, budget)
    return out


def slice_search(g, kw, limit=5, budget=None):
    budget = budget or BUDGET
    kw = kw.strip()
    low = kw.lower()
    hits = []
    for n in g['nodes']:
        title, short, ess = n['title'], n.get('short') or '', n.get('essence') or ''
        score = 0
        if low in title.lower():
            score = 50
        elif low in short.lower():
            score = 30
        elif low in ess.lower():
            score = 10
        if score:
            hits.append((score, n['ref'], n))
    for t in g['terms']:
        if low in t['w'].lower():
            for ref in (t.get('nodes') or [])[:1]:
                hits.append((20, ref + '#' + t['w'], None))
    hits.sort(key=lambda x: (-x[0], x[1]))

    if not hits:
        return None
    lines = ['[检索] “%s” 命中 %d 项，显示前 %d' % (kw, len(hits), min(limit, len(hits)))]
    by_ref = {n['ref']: n for n in g['nodes']}
    shown = 0
    for score, key, n in hits:
        if shown >= limit:
            break
        if n is None:                       # 术语命中：给出它挂的第一篇
            ref, w = key.split('#', 1)
            n = by_ref.get(ref)
            if not n:
                continue
            lines.append('%d. %s 《%s》 — 术语「%s」出现于此' % (
                shown + 1, ref, n['title'], w))
        else:
            lines.append('%d. %s %s（%s%s）' % (
                shown + 1, n['ref'], n['title'], STAGE_CN.get(n['stage'], ''),
                (' ' + n['grade']) if n.get('grade') else ''))
        shown += 1
        if len('\n'.join(lines)) > budget - 120:
            break
    if shown < len(hits):
        lines.append('[余下 %d 项] 用 --node/--term 精确查' % (len(hits) - shown))
    else:
        lines.append('[提示] 用 --node <id> 取切片，如 --node %s' % hits[0][1])
    out = '\n'.join(lines)
    return clip(out, budget - 1) if len(out) > budget else out


def do_check(g):
    names = {'nodes': '节点', 'bridges': '桥', 'terms': '术语', 'formulas': '公式'}
    counts = ' / '.join('%d %s' % (len(g[k]), names[k]) for k in names)
    print('快照 %s：%s' % (g['graph_version'], counts))

    if not os.path.exists(MAP):
        print('映射表 references/atlas-map.json 尚未生成，跳过版本对齐检查')
        return 0
    m = json.load(io.open(MAP, encoding='utf-8'))
    pin = m.get('atlas_graph_version')
    if not pin:
        sys.stderr.write('!! atlas-map.json 缺 atlas_graph_version，无法判断版本对应\n')
        return 1
    if pin != g['graph_version']:
        sys.stderr.write(
            '!! 映射表 pin 的是 %s，快照是 %s。\n'
            '   要么更新快照与映射：python scripts/query-atlas.py --sync <atlas>/'
            'contract/atlas-graph.json，再改 atlas-map.json 的 atlas_graph_version；\n'
            '   要么换回旧快照。二者必须同版本。\n' % (pin, g['graph_version']))
        return 1

    refs = {n['ref'] for n in g['nodes']}
    dead, pending = [], 0
    for sk in m.get('skills') or []:
        if not sk.get('nodes'):
            pending += 1
        # candidate 也要查：候选是待人工确认的 ref，烂掉同样会误导
        for ref in (sk.get('nodes') or []) + (sk.get('candidate') or []):
            if ref not in refs:
                dead.append('%s→%s' % (sk.get('id'), ref))
    if dead:
        sys.stderr.write('!! 映射表有 %d 条断链（节点已不在图谱里）：%s\n'
                         % (len(dead), dead[:5]))
        return 1
    print('映射表一致：%d 条技能，断链 0；未绑定篇目 %d 条（含待确认候选）'
          % (len(m.get('skills') or []), pending))
    return 0


def do_sync(src):
    if not os.path.exists(src):
        sys.stderr.write('!! 找不到 %s\n' % src)
        return 2
    raw = io.open(src, 'rb').read()
    new = json.loads(raw.decode('utf-8'))
    ver = new.get('graph_version')
    if not ver:
        sys.stderr.write('!! 源文件没有 graph_version，可能不是导出的契约\n')
        return 2
    old = ''
    if os.path.exists(SNAPSHOT):
        old = (json.load(io.open(SNAPSHOT, encoding='utf-8')).get('graph_version') or '')
    if old == ver and io.open(SNAPSHOT, 'rb').read() == raw:
        print('快照已是最新：%s' % ver)
        return 0
    # 逐字节复制：快照与契约必须同一份字节，否则 graph_version 只是个装饰
    io.open(SNAPSHOT, 'wb').write(raw)
    print('快照已更新：%s → %s（%.1f KB）'
          % (old or '无', ver, len(raw) / 1024.0))
    if os.path.exists(MAP):
        m = json.load(io.open(MAP, encoding='utf-8'))
        if m.get('atlas_graph_version') != ver:
            print('  注意：atlas-map.json 仍 pin 在 %s，记得同步修改 '
                  'atlas_graph_version 后再跑 --check' % m.get('atlas_graph_version'))
    return 0


def main(argv=None):
    setup_console()
    ap = argparse.ArgumentParser(
        description='K12 知识图谱切片查询（≤%d 字，永不因超长失败）' % BUDGET)
    ap.add_argument('--node', metavar='ID',
                    help='节点 id 或 ref，如 j:m2-02-05-pythagoras')
    ap.add_argument('--term', metavar='词', help='术语，如 对称性')
    ap.add_argument('--search', metavar='关键词', help='按标题/短名/本质/术语检索')
    ap.add_argument('--stage', choices=('p', 'j', 's'),
                    help='按哪个学段取术语口径（默认取节点自身学段）')
    ap.add_argument('--budget', type=int, metavar='N',
                    help='字数上限（默认 %d，最小 120）' % BUDGET)
    ap.add_argument('--check', action='store_true', help='校验快照与映射版本')
    ap.add_argument('--sync', metavar='PATH', help='从 atlas 的 contract 同步快照')
    a = ap.parse_args(argv)

    budget = max(120, a.budget) if a.budget else BUDGET

    if a.sync:
        return do_sync(a.sync)

    g = load_graph()
    if a.check:
        return do_check(g)

    if a.node:
        _, by_id, _, _ = index(g)
        n = by_id.get(a.node) or next(
            (x for x in g['nodes'] if x['ref'] == a.node), None)
        if not n:
            sys.stderr.write('!! 没有节点 %s。用 --search 试关键词，'
                             '或核对 atlas 的 contract/ids.lock.json\n' % a.node)
            return 1
        print(slice_node(g, n, a.stage, budget))
        return 0

    if a.term:
        hit = next((t for t in g['terms'] if t['w'] == a.term), None)
        if not hit:
            cand = [t['w'] for t in g['terms'] if a.term in t['w']][:5]
            sys.stderr.write('!! 没有术语「%s」%s\n'
                             % (a.term, ('；相近：' + '、'.join(cand)) if cand else ''))
            return 1
        print(slice_term(g, hit, a.stage, budget))
        return 0

    if a.search:
        out = slice_search(g, a.search, budget=budget)
        if not out:
            sys.stderr.write('!! “%s” 无命中。换更短的关键词试试\n' % a.search)
            return 1
        print(out)
        return 0

    ap.print_help()
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
