# -*- coding: utf-8 -*-
"""query-atlas.py 测试：切片预算 + 确定性 + 深链永存 + 版本对齐。

重点不是「能跑」，而是三件在辅导现场会真出事的事：
1. 任何节点/术语的切片都 ≤ 预算（模型上下文不能被某一篇吃穿）；
2. 预算压到极小时舍内容不舍深链（切片得能回到原文）；
3. 快照与映射表版本必须同一份（否则引用的是另一版图谱的 id）。
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
ROOT = SCRIPTS.parent
SCRIPT = SCRIPTS / "query-atlas.py"
SNAPSHOT = ROOT / "references" / "atlas-graph.snapshot.json"


def load_mod():
    spec = importlib.util.spec_from_file_location("query_atlas", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture(scope="module")
def qa():
    return load_mod()


@pytest.fixture(scope="module")
def graph(qa):
    return qa.load_graph()


def run(*args):
    """子进程跑 CLI。stdout/stderr 都按 UTF-8 解（脚本内已 reconfigure）。"""
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


# ── 快照本身 ────────────────────────────────────────────
def test_snapshot_exists_and_self_consistent(graph):
    assert graph["graph_version"]
    assert len(graph["nodes"]) >= 200
    assert graph["counts"]["nodes"] == len(graph["nodes"])
    assert graph["counts"]["terms"] == len(graph["terms"])


def test_snapshot_ids_are_unique(graph):
    refs = [n["ref"] for n in graph["nodes"]]
    assert len(refs) == len(set(refs))
    assert all(":" in r for r in refs)


# ── 全量预算（216 节点 / 205 术语，一篇都不能超） ──────────
def test_every_node_slice_within_budget(qa, graph):
    over = []
    for n in graph["nodes"]:
        out = qa.slice_node(graph, n)
        if len(out) > qa.BUDGET or n["ref"] not in out or "[深链]" not in out:
            over.append((n["ref"], len(out)))
    assert not over, "超预算或缺深链：%s" % over[:5]


def test_every_term_slice_within_budget(qa, graph):
    over = []
    for t in graph["terms"]:
        out = qa.slice_term(graph, t)
        if len(out) > qa.BUDGET or t["w"] not in out:
            over.append((t["w"], len(out)))
    assert not over, "超预算：%s" % over[:5]


def test_tight_budget_keeps_deep_link(qa, graph):
    """预算压到 150 时仍必须带深链——否则切片变成无法追溯的转述。"""
    nodes = sorted(graph["nodes"], key=lambda n: -len(n.get("essence") or ""))[:40]
    for n in nodes:
        out = qa.slice_node(graph, n, budget=150)
        assert len(out) <= 150, (n["ref"], len(out))
        assert "[深链]" in out and n["id"] in out, n["ref"]
    for t in graph["terms"][:40]:
        out = qa.slice_term(graph, t, budget=150)
        assert len(out) <= 150 and "[深链]" in out, t["w"]


def test_budget_floor_is_respected():
    r = run("--node", "j:m1-00-05-rational-addition-subtraction", "--budget", "10")
    assert len(r.stdout.strip()) <= 120          # 最小预算兜底为 120


# ── 学段口径 ────────────────────────────────────────────
def test_term_slice_shows_each_stage_verbatim(graph, qa):
    t = next(x for x in graph["terms"] if len(x.get("defnBy") or {}) >= 3)
    out = qa.slice_term(graph, t)
    for st, text in t["defnBy"].items():
        assert text[:12] in out, "缺 %s 档" % st


def test_stage_override_picks_that_stage(qa, graph):
    t = next(x for x in graph["terms"] if "p" in (x.get("defnBy") or {}))
    out = qa.slice_term(graph, t, stage="p")
    assert "小学：" in out


def test_fallback_defn_only_when_stage_missing(qa, graph):
    """三档齐全时不再重复挂通句；有缺档才挂。"""
    full = [t for t in graph["terms"]
            if all((t.get("defnBy") or {}).get(s) for s in t.get("stages") or [])
            and len(t.get("stages") or []) >= 2]
    assert full
    out = qa.slice_term(graph, full[0])
    assert "其余学段" not in out

    part = [t for t in graph["terms"]
            if any(not (t.get("defnBy") or {}).get(s) for s in t.get("stages") or [])
            and t.get("defnBy")]
    if part:
        assert "其余学段" in qa.slice_term(graph, part[0])


# ── 确定性 ──────────────────────────────────────────────
def test_same_input_same_output(qa, graph):
    n = graph["nodes"][7]
    assert qa.slice_node(graph, n) == qa.slice_node(graph, n)
    assert run("--node", n["ref"]).stdout == run("--node", n["ref"]).stdout


# ── CLI 契约 ────────────────────────────────────────────
def test_cli_node_ok(graph):
    ref = graph["nodes"][0]["ref"]
    r = run("--node", ref)
    assert r.returncode == 0
    assert ref in r.stdout and r.stderr == ""


def test_cli_accepts_bare_id(graph):
    n = next(x for x in graph["nodes"] if x["stage"] == "j")
    r = run("--node", n["id"])
    assert r.returncode == 0 and n["ref"] in r.stdout


def test_cli_unknown_node_exits_1():
    r = run("--node", "j:no-such-node")
    assert r.returncode == 1
    assert "没有节点" in r.stderr


def test_cli_unknown_term_suggests_close_match():
    r = run("--term", "完全不存在术语")
    assert r.returncode == 1
    assert "没有术语" in r.stderr


def test_cli_search_hits(graph):
    r = run("--search", "一元二次")
    assert r.returncode == 0
    assert "j:m1-02-03-quadratic-equation" in r.stdout
    assert len(r.stdout.strip()) <= 700


def test_cli_search_no_hit_exits_1():
    r = run("--search", "zzzz不存在的关键词")
    assert r.returncode == 1


def test_cli_no_args_prints_help():
    r = run()
    assert r.returncode == 1 and "--node" in r.stdout


# ── 版本对齐 ────────────────────────────────────────────
def test_check_passes_without_map(qa):
    assert qa.main(["--check"]) == 0


def test_check_flags_version_mismatch(qa, tmp_path, monkeypatch):
    m = tmp_path / "atlas-map.json"
    m.write_text(json.dumps({"atlas_graph_version": "deadbeefdeadbeef",
                             "skills": []}), encoding="utf-8")
    monkeypatch.setattr(qa, "MAP", str(m))
    assert qa.main(["--check"]) == 1


def test_check_flags_dead_map_link(qa, tmp_path, monkeypatch, graph):
    m = tmp_path / "atlas-map.json"
    m.write_text(json.dumps({
        "atlas_graph_version": graph["graph_version"],
        "skills": [{"id": "J-NUM-001", "nodes": ["j:ghost-node"]}],
    }), encoding="utf-8")
    monkeypatch.setattr(qa, "MAP", str(m))
    assert qa.main(["--check"]) == 1


def test_check_accepts_good_map(qa, tmp_path, monkeypatch, graph):
    m = tmp_path / "atlas-map.json"
    m.write_text(json.dumps({
        "atlas_graph_version": graph["graph_version"],
        "skills": [{"id": "J-NUM-001", "nodes": [graph["nodes"][0]["ref"]]}],
    }), encoding="utf-8")
    monkeypatch.setattr(qa, "MAP", str(m))
    assert qa.main(["--check"]) == 0


# ── 快照同步 ────────────────────────────────────────────
def test_sync_copies_contract_bytes(qa, tmp_path, monkeypatch):
    src = tmp_path / "atlas-graph.json"
    raw = SNAPSHOT.read_bytes()
    src.write_bytes(raw)
    dst = tmp_path / "snap.json"
    dst.write_bytes(b'{"graph_version":"old","nodes":[],"bridges":[],'
                    b'"terms":[],"formulas":[]}')
    monkeypatch.setattr(qa, "SNAPSHOT", str(dst))
    monkeypatch.setattr(qa, "MAP", str(tmp_path / "absent.json"))
    assert qa.do_sync(str(src)) == 0
    assert dst.read_bytes() == raw              # 逐字节一致，不是「等值」

    assert qa.do_sync(str(src)) == 0            # 重复同步应幂等


def test_sync_rejects_non_contract(qa, tmp_path, monkeypatch):
    src = tmp_path / "x.json"
    src.write_text('{"nodes": []}', encoding="utf-8")
    monkeypatch.setattr(qa, "SNAPSHOT", str(tmp_path / "snap.json"))
    assert qa.do_sync(str(src)) == 2


def test_missing_snapshot_exits_2(qa, tmp_path, monkeypatch):
    monkeypatch.setattr(qa, "SNAPSHOT", str(tmp_path / "nope.json"))
    with pytest.raises(SystemExit) as e:
        qa.load_graph()
    assert e.value.code == 2
