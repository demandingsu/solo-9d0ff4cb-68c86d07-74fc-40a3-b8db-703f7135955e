#!/usr/bin/env python3
"""并发折叠 / 交错盖印的端到端验收脚本（标准库，无第三方依赖）。

用法（先启动服务）：
    docker compose up --build            # 或 gunicorn paperproof.server:app
    python3 scripts/concurrency_check.py http://127.0.0.1:8000

验收项（全部通过才退出 0）：
1. 同一张纸并发横折/竖折：无 500；成功道数 == 历史道数；终态必能由成功操作的
   某个串行顺序复现（子集 DP 求全部合法串行化终态，逐字段比对）。
2. 折叠与盖印交错并发：无 500；印记总数与展开视图一致；终态可串行化复现。
3. 处理一张纸时另一张纸照常操作（锁按纸张隔离）。
4. 失效操作（越界缝位/格位/零向量）一律 400 且中文原因，纸面/印记/历史不变。
5. 并发写期间 GET /api/state 读到的每个状态都自洽（层总数守恒、折痕计数一致）。
"""

import json
import sys
import threading
import urllib.error
import urllib.request
from functools import lru_cache
from typing import Dict, List, Tuple

sys.path.insert(0, ".")  # 允许直接 import 引擎做参考重放
from paperproof.engine import PaperError, PaperSession  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


# ----------------------------------------------------------------------- HTTP
def call(method: str, path: str, payload=None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def new_session(rows=4, cols=4) -> str:
    st, resp = call("POST", "/api/session", {"rows": rows, "cols": cols})
    assert st == 200, resp
    return resp["sid"]


def state(sid: str) -> Dict:
    st, resp = call("GET", f"/api/state?sid={sid}")
    assert st == 200, resp
    return resp["state"]


def parallel(sid: str, plans: List[Tuple]) -> List[Tuple[int, Dict, Tuple]]:
    """plans: (path, body_without_sid, op_tuple_for_replay)。"""
    results = [None] * len(plans)
    barrier = threading.Barrier(len(plans))

    def worker(i: int, path: str, body: Dict, op: Tuple):
        barrier.wait()
        st, resp = call("POST", path, dict(body, sid=sid))
        results[i] = (st, resp, op)

    ts = [threading.Thread(target=worker, args=(i, p, b, op))
          for i, (p, b, op) in enumerate(plans)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return results


# ------------------------------------------------------------- 参考引擎重放
def apply_op(session: PaperSession, op: Tuple):
    kind = op[0]
    if kind == "fold":
        session.fold(op[1], op[2], op[3])
    elif kind == "stamp":
        session.stamp(op[1], op[2], op[3], op[4])
    elif kind == "undo":
        session.undo(op[1])
    elif kind == "clear":
        session.clear_marks()


def norm_dims_history(session: PaperSession):
    """HTTP 状态可核对的字段：尺寸、板格（位置/深度/顶层身份/面/符号）、折痕序列。"""
    p = session.payload()
    board = tuple(sorted(
        (c["x"], c["y"], c["depth"], c["top"]["c"], c["top"]["r"],
         c["top"]["face"], c["top"]["mx"], c["top"]["my"])
        for c in p["board"]["cells"]
    ))
    hist = tuple((h["axis"], h["k"], h["side"]) for h in p["history"])
    return (p["board"]["w"], p["board"]["h"], p["fold_count"], p["mark_count"],
            board, hist)


@lru_cache(maxsize=None)
def reachable(rows: int, cols: int, ops: Tuple[Tuple, ...]) -> set:
    """子集 DP：states(mask) = 应用 mask 内全部操作后所有合法串行化可达的终态集合。

    每个可达状态同时缓存一条真实产生它的操作顺序，扩展子问题时按该顺序重放，
    再追加下一笔；失效操作（PaperError）在对应顺序下跳过。
    """
    n = len(ops)

    @lru_cache(maxsize=None)
    def states(mask: int):
        if mask == 0:
            return {norm_dims_history(PaperSession(rows, cols)): ()}
        out: Dict[Tuple, Tuple[int, ...]] = {}
        for i in range(n):
            bit = 1 << i
            if not mask & bit:
                continue
            for _state, order in states(mask ^ bit).items():
                s = PaperSession(rows, cols)
                bad = False
                for j in order:
                    try:
                        apply_op(s, ops[j])
                    except PaperError:
                        bad = True
                        break
                if bad:
                    continue
                try:
                    apply_op(s, ops[i])
                except PaperError:
                    continue
                out.setdefault(norm_dims_history(s), order + (i,))
        return out

    return set(states((1 << n) - 1).keys())


def srv_norm(st: Dict):
    return (
        st["board"]["w"], st["board"]["h"], st["fold_count"], st["mark_count"],
        tuple(sorted(
            (c["x"], c["y"], c["depth"], c["top"]["c"], c["top"]["r"],
             c["top"]["face"], c["top"]["mx"], c["top"]["my"])
            for c in st["board"]["cells"])),
        tuple((h["axis"], h["k"], h["side"]) for h in st["history"]),
    )


# ------------------------------------------------------------------ 验收项
def check_concurrent_folds() -> int:
    print("== 1. 并发横折/竖折（含边缘缝位，多轮） ==")
    bad = 0
    for trial in range(15):
        rows = cols = 8 if trial % 2 else 4
        sid = new_session(rows, cols)
        plans = [
            ("/api/fold", {"axis": "h", "k": 2, "side": "top"}, ("fold", "h", 2, "top")),
            ("/api/fold", {"axis": "v", "k": 2, "side": "left"}, ("fold", "v", 2, "left")),
            ("/api/fold", {"axis": "h", "k": 1, "side": "bottom"}, ("fold", "h", 1, "bottom")),
            ("/api/fold", {"axis": "v", "k": 1, "side": "right"}, ("fold", "v", 1, "right")),
            ("/api/fold", {"axis": "h", "k": rows - 1, "side": "top"},
             ("fold", "h", rows - 1, "top")),
        ]
        results = parallel(sid, plans)
        statuses = [r[0] for r in results]
        if 500 in statuses:
            bad += 1
            print(f"  trial {trial}: 出现 500 {statuses}")
            continue
        committed = tuple(op for st, _, op in results if st == 200)
        st = state(sid)
        if sum(c["depth"] for c in st["board"]["cells"]) != rows * cols:
            bad += 1
            print(f"  trial {trial}: 层总数不守恒")
        if srv_norm(st) not in reachable(rows, cols, committed):
            bad += 1
            print(f"  trial {trial}: 终态找不到等价串行顺序")
    print(f"  -> {'PASS' if bad == 0 else f'FAIL（{bad} 轮）'}")
    return bad


def check_interleaved_stamps() -> int:
    print("== 2. 折叠/盖印交错并发，展开后核对落点 ==")
    bad = 0
    for trial in range(12):
        rows = cols = 6
        sid = new_session(rows, cols)
        plans = [
            ("/api/fold", {"axis": "h", "k": 2, "side": "top"}, ("fold", "h", 2, "top")),
            ("/api/fold", {"axis": "v", "k": 3, "side": "left"}, ("fold", "v", 3, "left")),
            ("/api/stamp", {"x": 0, "y": 0, "dir": [0, -1]}, ("stamp", 0, 0, 0, -1)),
            ("/api/stamp", {"x": 1, "y": 1, "dir": [1, 0]}, ("stamp", 1, 1, 1, 0)),
            ("/api/undo", {"steps": 1}, ("undo", 1)),
            ("/api/clear-marks", {}, ("clear",)),
        ]
        results = parallel(sid, plans)
        if any(r[0] == 500 for r in results):
            bad += 1
            print(f"  trial {trial}: 出现 500")
            continue
        committed = tuple(op for st, _, op in results if st == 200)
        st = state(sid)
        if srv_norm(st) not in reachable(rows, cols, committed):
            bad += 1
            print(f"  trial {trial}: 终态找不到等价串行顺序")
        # 展开视图里能数到的印记必须等于 mark_count
        shown = sum(
            len(c["arrows"])
            for view in ("front", "back")
            for c in st["unfolded"][view]["cells"]
        )
        if shown != st["mark_count"]:
            bad += 1
            print(f"  trial {trial}: 展开视图印记 {shown} != mark_count {st['mark_count']}")
    print(f"  -> {'PASS' if bad == 0 else f'FAIL（{bad} 轮）'}")
    return bad


def check_other_paper_unaffected() -> int:
    print("== 3. 处理一张纸时，另一张纸照常可操作 ==")
    sid_a, sid_b = new_session(4, 4), new_session(5, 5)
    barrier = threading.Barrier(2)
    out = {}

    def op_a():
        barrier.wait()
        out["a"] = call("POST", "/api/fold",
                        {"sid": sid_a, "axis": "h", "k": 2, "side": "top"})

    def op_b():
        barrier.wait()
        out["b"] = call("POST", "/api/fold",
                        {"sid": sid_b, "axis": "v", "k": 2, "side": "left"})

    t1, t2 = threading.Thread(target=op_a), threading.Thread(target=op_b)
    t1.start(); t2.start(); t1.join(); t2.join()
    bad = 0
    if out["a"][0] != 200 or out["b"][0] != 200:
        bad += 1
    sa, sb = state(sid_a), state(sid_b)
    if (sa["board"]["w"], sa["board"]["h"]) != (4, 2):
        bad += 1
    if (sb["board"]["w"], sb["board"]["h"]) != (3, 5):
        bad += 1
    print(f"  -> {'PASS' if bad == 0 else 'FAIL'}：A 板 {sa['board']['w']}x{sa['board']['h']}，"
          f"B 板 {sb['board']['w']}x{sb['board']['h']}")
    return bad


def check_rejected_ops_untouched() -> int:
    print("== 4. 失效操作 400 + 中文原因，且不改纸面/印记/历史 ==")
    sid = new_session(4, 4)
    before = state(sid)
    bad_plans = [
        ("/api/fold", {"axis": "h", "k": 9, "side": "top"}),
        ("/api/fold", {"axis": "v", "k": 0, "side": "left"}),
        ("/api/stamp", {"x": 9, "y": 0, "dir": [0, -1]}),
        ("/api/stamp", {"x": 0, "y": 0, "dir": [0, 0]}),
    ]
    barrier = threading.Barrier(len(bad_plans))
    results = [None] * len(bad_plans)

    def worker(i, path, body):
        barrier.wait()
        results[i] = call("POST", path, dict(body, sid=sid))

    ts = [threading.Thread(target=worker, args=(i, p, b))
          for i, (p, b) in enumerate(bad_plans)]
    for t in ts: t.start()
    for t in ts: t.join()
    bad = 0
    for st, resp in results:
        if st != 400 or resp.get("ok") is not False or not resp.get("error"):
            bad += 1
    if state(sid) != before:
        bad += 1
        print("  状态被失效操作改动！")
    print(f"  -> {'PASS' if bad == 0 else 'FAIL'}：{len(results)} 笔全部 400，原因示例「{results[0][1]['error']}」")
    return bad


def check_readers_see_consistent_state() -> int:
    print("== 5. 并发写期间 GET /api/state 始终自洽 ==")
    sid = new_session(6, 6)
    stop = threading.Event()
    bad = []

    def reader():
        while not stop.is_set():
            st = state(sid)
            if (sum(c["depth"] for c in st["board"]["cells"]) != 36
                    or st["fold_count"] != len(st["history"])):
                bad.append(st)

    def writer():
        for _ in range(5):
            call("POST", "/api/fold", {"sid": sid, "axis": "h", "k": 1, "side": "top"})
        call("POST", "/api/undo", {"sid": sid, "steps": 5})

    rt = threading.Thread(target=reader)
    rt.start()
    writer()
    stop.set()
    rt.join(timeout=10)
    bad += ["reader 未退出"] if rt.is_alive() else []
    print(f"  -> {'PASS' if not bad else f'FAIL（{len(bad)} 次异常读取）'}")
    return len(bad)


def main() -> int:
    st, health = call("GET", "/api/health")
    if st != 200:
        print("服务不可用：", health)
        return 2
    print(f"目标服务 {BASE} 健康检查 OK\n")
    total = (check_concurrent_folds() + check_interleaved_stamps()
             + check_other_paper_unaffected() + check_rejected_ops_untouched()
             + check_readers_see_consistent_state())
    print()
    if total:
        print(f"RESULT: FAIL（{total} 项不符）")
        return 1
    print("RESULT: PASS —— 并发折叠与交错盖印全部线性化、无 500、拒绝操作零副作用、跨纸张互不阻塞")
    return 0


if __name__ == "__main__":
    sys.exit(main())
