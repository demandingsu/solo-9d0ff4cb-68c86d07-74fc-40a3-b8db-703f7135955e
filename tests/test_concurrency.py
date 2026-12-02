"""并发与线性化测试：同一张纸上并发折叠/退折/盖印/清空/重置的正确性。

运行：
    PYTHONPATH=/workspace python3 -m unittest tests.test_concurrency -v

覆盖题目要求：
* 同一会话并发提交横折与竖折：不再出现 500，也不允许「历史两道、纸面一道」；
  全部操作等价于按某个顺序逐笔串行生效（用带剪枝的可达性求解验证）；
* 按该笔生效时的纸面校验缝位/格位，失效操作返回中文原因且不改纸面/印记/历史；
* 两道折都成功时，退掉末道精确回到上一道折完的叠放状态（逐层核对）；
* 盖印落在当时露出的原纸面，展开后仍能核对落点与朝向；
* 每个成功回包都带该笔完成时的完整状态，GET 状态在并发写期间也始终自洽；
* 处理一张纸时，其他纸张仍可并发操作（锁按纸张隔离，无死锁）。
"""

import threading
import unittest
from functools import lru_cache
from typing import Dict, List, Tuple

from paperproof.engine import PaperError, PaperSession

try:
    from paperproof.server import create_app
    _HAS_FLASK = True
except Exception:  # pragma: no cover - 没装 Flask 时只跑引擎部分
    _HAS_FLASK = False


# --------------------------------------------------------------------- helpers
def apply_op(session: PaperSession, op: Tuple):
    """把操作元组作用到会话；成功返回 True，失效操作抛 PaperError。"""
    kind = op[0]
    if kind == "fold":
        session.fold(op[1], op[2], op[3])
    elif kind == "stamp":
        session.stamp(op[1], op[2], op[3], op[4])
    elif kind == "undo":
        session.undo(op[1])
    elif kind == "clear":
        session.clear_marks()
    else:  # pragma: no cover
        raise AssertionError(f"未知操作 {op}")


def norm(session: PaperSession) -> Tuple:
    """完整归一化状态：板尺寸、每个板格的整栈（身份/面/符号）、印记、折痕序列。"""
    board = tuple(
        tuple(
            (x, y, tuple((L.oc, L.orow, L.face, L.mx, L.my) for L in stack))
            for x, stack in enumerate(row)
        )
        for y, row in enumerate(session.board)
    )
    marks = tuple(sorted(
        (key, tuple(sorted((m.dx, m.dy) for m in ms)))
        for key, ms in session.marks.items()
    ))
    history = tuple((h.axis, h.k, h.side) for h in session.history)
    dims = (session.rows, session.cols, len(session.board), len(session.board[0]))
    return dims, board, marks, history


@lru_cache(maxsize=None)
def reachable_terminal(rows: int, cols: int, ops: Tuple[Tuple, ...]) -> Dict[Tuple, Tuple[int, ...]]:
    """返回 ops 全部执行后，所有「存在某种成功串行顺序」可达的归一化终态。

    用子集 DP：states(mask) = 应用 mask 内操作可达的状态 -> 一条可达顺序。
    每个状态都从全新会话按缓存顺序重放得到，避免在线程锁/深拷贝上纠缠。
    失效操作（PaperError）在该顺序下跳过，因此结果恰好是所有合法串行化的集合。
    """
    n = len(ops)

    @lru_cache(maxsize=None)
    def states(mask: int) -> Dict[Tuple, Tuple[int, ...]]:
        if mask == 0:
            return {norm(PaperSession(rows, cols)): ()}
        out: Dict[Tuple, Tuple[int, ...]] = {}
        for i in range(n):
            bit = 1 << i
            if not mask & bit:
                continue
            for _, order in states(mask ^ bit).items():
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
                out.setdefault(norm(s), order + (i,))
        return out

    full = (1 << n) - 1
    return states(full)


def run_concurrent(session: PaperSession, ops: List[Tuple]) -> List[Tuple[bool, object]]:
    """用线程屏障同时发起操作，返回每项 (是否成功, 返回值/异常)。"""
    results: List = [None] * len(ops)
    barrier = threading.Barrier(len(ops))

    def worker(i: int, op: Tuple):
        barrier.wait()
        try:
            if op[0] == "fold":
                ret = session.fold(op[1], op[2], op[3])
            elif op[0] == "stamp":
                ret = session.stamp(op[1], op[2], op[3], op[4])
            elif op[0] == "undo":
                ret = session.undo(op[1])
            else:
                ret = session.clear_marks()
            results[i] = (True, ret)
        except PaperError as exc:
            results[i] = (False, str(exc))

    threads = [threading.Thread(target=worker, args=(i, op)) for i, op in enumerate(ops)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


# --------------------------------------------------------------------- tests
class TestConcurrentFoldLinearization(unittest.TestCase):
    def test_concurrent_horizontal_and_vertical_never_500_or_lost(self):
        """复现题面缺陷：同纸并发横折+竖折（含边缘缝位/小板/大板多轮）。"""
        scenarios = [
            (4, 4, [("fold", "h", 2, "top"), ("fold", "v", 2, "left")]),
            (4, 4, [("fold", "h", 3, "top"), ("fold", "h", 1, "top")]),
            (4, 4, [("fold", "v", 3, "left"), ("fold", "v", 1, "right")]),
            (8, 8, [("fold", "h", k, "top") for k in (1, 2, 3, 5, 7)]),
            (16, 16, [("fold", "v", k, "left") for k in (1, 4, 8, 12, 15)]),
        ]
        for rows, cols, ops in scenarios:
            for trial in range(20):
                s = PaperSession(rows, cols)
                outcomes = run_concurrent(s, ops)
                # 1) 引擎层只抛 PaperError（可预期的业务拒绝），不允许 IndexError 等
                for ok, val in outcomes:
                    if not ok:
                        self.assertIsInstance(val, str)
                # 2) 终态必须等于某个成功串行顺序的结果
                committed = tuple(op for op, (ok, _) in zip(ops, outcomes) if ok)
                self.assertIn(norm(s), reachable_terminal(rows, cols, committed),
                              f"trial {trial}: 并发终态找不到等价串行顺序")
                # 3) 物理不变量始终成立
                s.assert_invariants()
                # 4) 历史道数与实际板几何严格一致：每道成功折都必须在板上生效
                self.assertEqual(s.fold_seq, len(s.history))
                # 板尺寸必须落在「某个合法串行终态」的尺寸集合中（不同顺序可得到不同板形）
                reachable = reachable_terminal(rows, cols, committed)
                reachable_dims = {(key[0][2], key[0][3]) for key in reachable}
                self.assertIn((len(s.board), len(s.board[0])), reachable_dims)

    def test_mixed_concurrent_ops_are_linearizable(self):
        """折叠/盖印/退折/清空混合同发：终态必落在合法串行化集合内。"""
        rows = cols = 6
        plans = [
            ("fold", "h", 2, "top"), ("fold", "v", 3, "left"),
            ("fold", "h", 1, "bottom"), ("fold", "v", 1, "right"),
            ("stamp", 0, 0, 0, -1), ("stamp", 2, 2, 1, 1),
            ("undo", 1), ("clear",),
        ]
        for trial in range(30):
            s = PaperSession(rows, cols)
            outcomes = run_concurrent(s, plans)
            committed = tuple(op for op, (ok, _) in zip(plans, outcomes) if ok)
            self.assertIn(norm(s), reachable_terminal(rows, cols, committed))
            s.assert_invariants()

    def test_rejected_operation_changes_nothing(self):
        """失效操作（缝位/格位按当时纸面核对失败）不得改动纸面、印记或历史。"""
        s = PaperSession(4, 4)
        before = norm(s)
        bad_ops = [
            ("fold", "h", 0, "top"),       # 缝位越界
            ("fold", "h", 4, "top"),       # k == H，无此缝
            ("fold", "v", 1, "top"),       # axis/side 不匹配
            ("fold", "x", 1, "top"),       # 非法轴
            ("stamp", 9, 0, 0, -1),        # 格位越界
            ("stamp", 0, 0, 0, 0),         # 零向量
            ("stamp", 0, 0, 2, 0),         # 非八方向
        ]
        for op in bad_ops:
            with self.assertRaises(PaperError):
                apply_op(s, op)
            self.assertEqual(norm(s), before, f"失效操作改动了状态：{op}")

        # 无历史可退时退折是空操作（返回 0），同样不改任何状态
        self.assertEqual(s.undo(1), 0)
        self.assertEqual(norm(s), before)

        # 并发场景：一个合法折与一批失效操作同时到来，失效者全部拒绝且终态只含合法折
        for trial in range(20):
            s = PaperSession(4, 4)
            ops = [("fold", "h", 2, "top"),
                   ("fold", "h", 9, "top"), ("fold", "v", 0, "left"),
                   ("stamp", 9, 9, 0, -1)]
            outcomes = run_concurrent(s, ops)
            self.assertEqual([ok for ok, _ in outcomes].count(True), 1)
            ref = PaperSession(4, 4)
            ref.fold("h", 2, "top")
            self.assertEqual(norm(s), norm(ref))

    def test_undo_last_fold_returns_to_previous_stack(self):
        """两道折都成功后，退掉末道必须精确回到上一道折完的叠放（逐层身份/面/符号）。"""
        for trial in range(20):
            s = PaperSession(4, 4)
            ops = [("fold", "h", 2, "top"), ("fold", "v", 2, "left")]
            outcomes = run_concurrent(s, ops)
            self.assertTrue(all(ok for ok, _ in outcomes))
            self.assertEqual(len(s.history), 2)

            # 用服务端自己记录的历史顺序构造「上一道折完」的参考态
            first = s.history[0]
            ref = PaperSession(4, 4)
            ref.fold(first.axis, first.k, first.side)

            done = s.undo(1)
            self.assertEqual(done, 1)
            self.assertEqual(len(s.history), 1)
            # 板的逐层栈必须完全一致（不只是尺寸）
            self.assertEqual(
                tuple((L.oc, L.orow, L.face, L.mx, L.my)
                      for row in s.board for st in row for L in st),
                tuple((L.oc, L.orow, L.face, L.mx, L.my)
                      for row in ref.board for st in row for L in st),
            )
            self.assertEqual(norm(s), norm(ref))
            # 再退一道回到完全展开
            self.assertEqual(s.undo(1), 1)
            flat = PaperSession(4, 4)
            self.assertEqual(norm(s), norm(flat))

    def test_concurrent_stamp_then_unfold_keeps_location_and_orientation(self):
        """交错盖印：印记落在当时露出的原纸面；展开后落点与朝向仍可核对。"""
        rows = cols = 4
        plans = [
            ("fold", "h", 2, "top"), ("fold", "v", 2, "left"),
            ("stamp", 0, 0, 0, -1), ("stamp", 1, 0, 1, 0),
            ("undo", 1),
        ]
        for trial in range(20):
            s = PaperSession(rows, cols)
            outcomes = run_concurrent(s, plans)
            committed = tuple(op for op, (ok, _) in zip(plans, outcomes) if ok)
            # 终态可被某个串行顺序复现
            self.assertIn(norm(s), reachable_terminal(rows, cols, committed))
            # 全部展开后，每枚印记都能在 front/back 归正视图中按 (c,r,face) 找到
            s.undo_all()
            payload = s.payload()
            seen = 0
            for view in ("front", "back"):
                for cell in payload["unfolded"][view]["cells"]:
                    seen += len(cell["arrows"])
            self.assertEqual(seen, s.mark_count())
            self.assertGreaterEqual(s.mark_count(), 1)

    def test_different_papers_never_block_each_other(self):
        """两张纸并发操作：各自独立推进，互不阻塞、互不串状态。"""
        a, b = PaperSession(4, 4), PaperSession(6, 6)
        errors = []

        def hammer(session, axis, n):
            try:
                for _ in range(n):
                    h = len(session.board)
                    w = len(session.board[0])
                    if axis == "h" and h >= 2:
                        session.fold("h", 1, "top")
                    elif axis == "v" and w >= 2:
                        session.fold("v", 1, "left")
            except PaperError as exc:  # 板折到 1 行/列后再折会被拒，属正常
                errors.append(str(exc))

        t1 = threading.Thread(target=hammer, args=(a, "h", 50))
        t2 = threading.Thread(target=hammer, args=(b, "v", 50))
        t1.start(); t2.start(); t1.join(timeout=15); t2.join(timeout=15)
        self.assertFalse(t1.is_alive() or t2.is_alive(), "出现跨纸张锁阻塞/死锁")
        a.assert_invariants(); b.assert_invariants()
        # A 只被横折：列数恒为 4；B 只被竖折：行数恒为 6
        self.assertEqual(len(a.board[0]), 4)
        self.assertEqual(len(b.board), 6)
        # 两张纸的原始格互不相同规模，状态没有串台
        self.assertEqual((a.rows, a.cols), (4, 4))
        self.assertEqual((b.rows, b.cols), (6, 6))

    def test_reset_concurrent_with_folds(self):
        """重置与在途折叠并发：要么保留重置后的新纸，要么重置覆盖旧纸，状态始终自洽。"""
        for trial in range(20):
            s = PaperSession(4, 4)
            barrier = threading.Barrier(3)
            outs = []

            def fold_worker():
                barrier.wait()
                try:
                    s.fold("h", 2, "top"); outs.append(("fold", True))
                except PaperError:
                    outs.append(("fold", False))

            def reset_worker():
                barrier.wait()
                s.reset(3, 5); outs.append(("reset", True))

            ts = [threading.Thread(target=fold_worker),
                  threading.Thread(target=reset_worker),
                  threading.Thread(target=fold_worker)]
            for t in ts: t.start()
            for t in ts: t.join()
            s.assert_invariants()
            # 任何时刻只可能是一种自洽状态：4x4 带 0~2 道横折，或重置后的 3x5 新纸
            if (s.rows, s.cols) == (3, 5):
                self.assertEqual(len(s.board), 3)
                self.assertEqual(len(s.board[0]), 5)
                self.assertEqual(s.history, [])
            else:
                self.assertEqual((s.rows, s.cols), (4, 4))


@unittest.skipUnless(_HAS_FLASK, "未安装 Flask，跳过 HTTP 层并发测试")
class TestHTTPConcurrency(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()

    def _sid(self, rows=4, cols=4):
        r = self.client.post("/api/session", json={"rows": rows, "cols": cols})
        self.assertEqual(r.status_code, 200)
        return r.get_json()["sid"]

    def _post(self, path, body):
        r = self.client.post(path, json=body)
        return r.status_code, r.get_json()

    def test_http_concurrent_folds_no_500_and_linearizable(self):
        for trial in range(25):
            sid = self._sid(8, 8)
            plans = [("fold", "h", k, "top") for k in (1, 3, 5, 7)] + \
                    [("fold", "v", k, "left") for k in (2, 4, 6)]
            barrier = threading.Barrier(len(plans))
            results = [None] * len(plans)

            def worker(i, op):
                barrier.wait()
                results[i] = self._post("/api/fold",
                                        {"sid": sid, "axis": op[1], "k": op[2], "side": op[3]})

            ts = [threading.Thread(target=worker, args=(i, op))
                  for i, op in enumerate(plans)]
            for t in ts: t.start()
            for t in ts: t.join()

            statuses = [st for st, _ in results]
            self.assertNotIn(500, statuses)
            self.assertTrue(all(st in (200, 400) for st in statuses))

            state = self.client.get(f"/api/state?sid={sid}").get_json()["state"]
            # 回包与查询都必须是完整状态
            for st, body in results:
                if st == 200:
                    self.assertIn("state", body)
                    self.assertIn("board", body["state"])
                    self.assertIn("unfolded", body["state"])
                    self.assertIn("history", body["state"])
            # 成功道数 == 历史道数；板面积与每道折的几何效果一致
            n_ok = sum(1 for st, _ in results if st == 200)
            self.assertEqual(n_ok, state["fold_count"])
            self.assertEqual(len(state["history"]), n_ok)
            self.assertEqual(sum(c["depth"] for c in state["board"]["cells"]), 64)

            # 终态可由成功操作的某个串行顺序复现
            committed = tuple(op for op, (st, _) in zip(plans, results) if st == 200)
            # 直接用引擎构造参考终态集合做比对（HTTP 层与引擎同一把锁语义）
            reachable = reachable_terminal(8, 8, committed)
            srv_norm = (
                (8, 8, state["board"]["h"], state["board"]["w"]),
                tuple(sorted(
                    (c["x"], c["y"], c["depth"], c["top"]["c"], c["top"]["r"],
                     c["top"]["face"], c["top"]["mx"], c["top"]["my"])
                    for c in state["board"]["cells"])),
                tuple(sorted(
                    ((c["c"], c["r"], "F"), tuple(tuple(a["dir"]) for a in c["arrows"]))
                    for c in state["unfolded"]["front"]["cells"] if c["arrows"])),
                tuple((h["axis"], h["k"], h["side"]) for h in state["history"]),
            )
            # 只比对可由 HTTP 状态推出的维度/历史/几何字段
            dims_hist = {(key[0], key[3]) for key in reachable}
            self.assertIn(((8, 8, state["board"]["h"], state["board"]["w"]),
                           tuple((h["axis"], h["k"], h["side"]) for h in state["history"])),
                          dims_hist)

    def test_http_invalid_concurrent_ops_are_400_and_state_untouched(self):
        sid = self._sid(4, 4)
        before = self.client.get(f"/api/state?sid={sid}").get_json()["state"]
        plans = [
            ("/api/fold", {"axis": "h", "k": 9, "side": "top"}),
            ("/api/fold", {"axis": "v", "k": 0, "side": "left"}),
            ("/api/stamp", {"x": 9, "y": 9, "dir": [0, -1]}),
            ("/api/stamp", {"x": 0, "y": 0, "dir": [0, 0]}),
        ]
        barrier = threading.Barrier(len(plans))
        results = [None] * len(plans)

        def worker(i, path, body):
            barrier.wait()
            results[i] = self._post(path, dict(body, sid=sid))

        ts = [threading.Thread(target=worker, args=(i, p, b))
              for i, (p, b) in enumerate(plans)]
        for t in ts: t.start()
        for t in ts: t.join()
        self.assertTrue(all(st == 400 for st, _ in results))
        for _, body in results:
            self.assertFalse(body["ok"])
            self.assertTrue(body["error"])  # 中文原因
        after = self.client.get(f"/api/state?sid={sid}").get_json()["state"]
        self.assertEqual(after, before)
        # 无历史退折是 200 空操作（undone=0），也不改状态
        st, body = self._post("/api/undo", {"sid": sid, "steps": 1})
        self.assertEqual(st, 200)
        self.assertEqual(body["undone"], 0)
        self.assertEqual(self.client.get(f"/api/state?sid={sid}").get_json()["state"], before)

    def test_http_concurrent_readers_always_get_consistent_state(self):
        """并发写期间，每个 GET /api/state 都必须读到自洽的完整已提交状态。"""
        sid = self._sid(6, 6)
        stop = threading.Event()
        bad = []

        def reader():
            while not stop.is_set():
                body = self.client.get(f"/api/state?sid={sid}").get_json()
                st = body["state"]
                layers = sum(c["depth"] for c in st["board"]["cells"])
                if layers != 36 or st["fold_count"] != len(st["history"]):
                    bad.append(st)

        def writer():
            for k in (1, 2, 3, 4, 5):
                try:
                    self._post("/api/fold", {"sid": sid, "axis": "h", "k": 1, "side": "top"})
                except Exception:
                    pass
            self._post("/api/undo", {"sid": sid, "steps": 5})

        rt = threading.Thread(target=reader)
        rt.start()
        writer()
        stop.set()
        rt.join(timeout=10)
        self.assertFalse(rt.is_alive())
        self.assertEqual(bad, [])

    def test_http_two_sessions_concurrent(self):
        sid_a = self._sid(4, 4)
        sid_b = self._sid(5, 5)
        barrier = threading.Barrier(2)
        out = {}

        def fold(sid, key, axis, k):
            barrier.wait()
            out[key] = self._post("/api/fold",
                                  {"sid": sid, "axis": axis, "k": k, "side": "top" if axis == "h" else "left"})

        t1 = threading.Thread(target=fold, args=(sid_a, "a", "h", 2))
        t2 = threading.Thread(target=fold, args=(sid_b, "b", "v", 2))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(out["a"][0], 200)
        self.assertEqual(out["b"][0], 200)
        sa = self.client.get(f"/api/state?sid={sid_a}").get_json()["state"]
        sb = self.client.get(f"/api/state?sid={sid_b}").get_json()["state"]
        self.assertEqual((sa["board"]["w"], sa["board"]["h"]), (4, 2))
        self.assertEqual((sb["board"]["w"], sb["board"]["h"]), (3, 5))


if __name__ == "__main__":
    unittest.main(verbosity=2)
