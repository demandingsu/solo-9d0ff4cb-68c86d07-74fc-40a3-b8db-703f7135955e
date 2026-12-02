# 并发折叠 / 交错盖印修复核对报告

日期：2026-12-02　环境：Linux 容器，Python 3.11 + Flask 3.1.3 + gunicorn 23.0.0，
Node 22（jsdom 24）。本机**无 Docker 守护进程**，故用与 `Dockerfile` 的 `CMD`
完全相同的 gunicorn 命令（`--workers 1 --threads 8`）实测；`docker-compose.yml`
仅做 YAML/配置校验。

## 1. 缺陷复现（修复前）

旧代码的 `SessionStore` 只有一把保护字典的 RLock，**对单个 `PaperSession`
的折叠/盖印没有任何互斥**；`PaperSession.fold()` 先按当时的板尺寸校验缝位，
再分两步重建 `self.board`。多线程并发时同一板被并发改写，出现两类问题：

1. **HTTP 500**：请求 A 通过校验后，请求 B 已把板缩小并替换 `self.board`；
   A 仍按旧的行/列数索引新板，`_fold_horizontal`/`_fold_vertical` 抛
   `IndexError: list index out of range`，被 Flask 兜底成 500。
   实测（16×16、8 线程同发不同缝位的横折）40 轮中 **23 轮出现 500**，
   gunicorn 错误日志可见 `IndexError` 栈。
2. **历史两道、纸面一道（丢更新）**：两道折都从同一块旧板各自算出新板并先后
   回写 `self.board`，后写覆盖先写；但两条 `FoldRecord` 都已进 `history`。
   实测 100 轮同纸并发折叠中 **28～45 轮**出现 `fold_count=2` 而板尺寸只体现
   一道折（如两道竖折后板仍是 2×4 而非预期的再减半），历史与纸面永久不一致。

复现脚本（临时，未入库）对旧版（独立目录跑 gunicorn :8003）与修复版（:8001）
分别压测；修复版两类问题均为 0。

## 2. 修复内容

### 2.1 `paperproof/engine.py`

- `PaperSession` 新增**每纸一把可重入锁** `self.lock = threading.RLock()`
  与上下文管理器 `locked()`。
- 所有公开操作 `fold / undo / undo_all / stamp / clear_marks / mark_count /
  payload / assert_invariants / layer_identity_multiset / reset` 都在锁内执行；
  真正逻辑下沉为 `_fold_locked / _undo_locked / _stamp_locked / _payload_locked`，
  供服务层在**同一把锁内**把「校验 → 改动 → 自检 → 取完整状态」一次做完。
- 新增 `reset(rows, cols)`：在纸锁内整体重置叠放/印记/历史。
- RLock 可重入，因此 `payload()` 等在已持锁的服务层调用也不会自死锁。

### 2.2 `paperproof/server.py`

- `fold / stamp / undo / clear-marks` 四个写接口与 `GET /api/state`
  全部包在 `with session.locked()` 内；回包中的完整 `state` 在锁内构建，
  保证「该笔完成时的完整状态」内部自洽。
- `SessionStore.reset` 改为复用旧 sid 时调用该纸的 `reset()`（与在途操作互斥），
  不再新建对象替换；新增 `store.put()`，`/api/demo` 不再直接碰私有 `store._lock`。
- 锁的粒度是**每张纸**：不同 sid 各用各的锁，处理一张纸时其他纸张照常并发。
- 失效操作仍在改动前抛 `PaperError` → HTTP 400 中文原因，纸面/印记/历史零改动；
  原先能逃逸成 500 的 `IndexError` 因整段临界区互斥而不再可能发生。

### 2.3 测试与脚本（新增）

- `tests/test_concurrency.py`：11 个用例。引擎层用线程屏障真并发，再用
  **子集 DP** 枚举成功操作的全部合法串行化终态，断言并发终态必落在其中
  （线性化）；覆盖并发横竖折、混合折/盖/退/清、失效零副作用、退末道逐层回到
  上一道、展开后印记落点朝向、跨纸张不阻塞、重置并发、HTTP 层无 500、
  并发读一致性。
- `scripts/concurrency_check.py`：对运行中服务的标准库端到端验收（5 组检查），
  内置参考引擎重放做线性化判定。
- `scripts/selftest.sh`：纳入新测试与并发验收说明。

## 3. 实测结果（全部通过）

| 验证 | 命令 | 结果 |
| --- | --- | --- |
| 全部单测 | `python3 -m unittest discover -s tests` | **26/26 OK**（原 15 + 并发 11），见 `test_run.txt` |
| 并发验收（gunicorn 1w8t，同 Docker CMD） | `concurrency_check.py :8001` | **RESULT: PASS**，见 `concurrency_run_gunicorn.txt` |
| 并发验收（Flask 开发服务器 threaded） | `concurrency_check.py :8002` | **RESULT: PASS**，见 `concurrency_run_flask.txt` |
| 端到端演示/断言 | `demo_api.py :8001` | **RESULT: PASS**，见 `api_demo_run.txt` |
| 前端冒烟（真实 app.js + jsdom） | `frontend_smoke.js`（BASE :8001） | **26/26 通过**，见 `frontend_smoke_run.txt` |
| 旧版重度并发 16×16 | 修复前同脚本 | 40 轮中 23 轮 500（IndexError） |
| 旧版同纸并发折 | 修复前同脚本 | 100 轮中 28～45 轮历史/纸面不一致 |
| 修复版同样压测 | 修复后同脚本 | **500 = 0，不一致 = 0** |

并发验收五组：① 并发横竖折（含边缘缝位）无 500 且终态可串行化；
② 折叠/盖印交错并发、展开视图印记数 == `mark_count`；③ 两张纸并发互不阻塞，
A 板 4×2、B 板 3×5 各自正确；④ 越界缝位/格位/零向量一律 400 中文原因且状态不变；
⑤ 并发写期间每次 `GET /api/state` 层总数守恒、折痕计数一致。

另做端到端专项（真实 HTTP）：两道折成功 → 盖印 → 退末道，退折后板与
「只做第一道折」的参考引擎**逐层栈（身份/正反面/mx,my 符号）完全一致**；
再退一道完全展开，印记可在 `unfolded.back/front` 按 `(c,r,face)` 核对落点与
归正朝向；每个成功回包均含完整 `board/unfolded/history/fold_count/mark_count`。

## 4. 未完成项 / 如实说明

1. 本机无容器运行时（无 docker/podman/nerdctl、无 `/var/run/docker.sock`），
   **未实际执行 `docker compose up`**；已用与 Dockerfile 相同的 gunicorn
   1-worker-8-thread 命令完整实测，Compose 文件通过 YAML 解析
   （服务/端口 8000:8000/健康检查配置就位）。
2. 并发安全依赖单进程内的纸锁；多 worker/多副本下内存会话不共享，需先引入
   共享存储并把锁迁移到存储/数据库层。
3. 旧版 500 的触发有调度时序敏感性；在负载较轻的机器上偶发难以稳定复现，
   但「历史两道、纸面一道」的丢更新在旧版可稳定复现（28～45%），且服务端
   `IndexError` 栈已在首次重压时捕获，根因与修复点一致。
4. 几何能力边界不变：仅支持整行/整列格缝的 180° 翻面与八方向符号箭头，
   不支持斜折、局部折、任意角度/多色印章。
