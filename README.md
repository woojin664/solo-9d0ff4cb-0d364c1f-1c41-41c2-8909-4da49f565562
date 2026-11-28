# Kubernetes 索引作业 · 切片交付演练页

地图切片批量渲染还在进行时，值班员需要先把本批交付范围缩小，之后再扩回。
这个 Flask 页面把对应的 Indexed Job 调度规则做成可以手动操作的本地演练：
切片从 0 连续编号，随时改切片总数，模拟 Pod 交件和退出，核对成果清单与名额占用。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:5000
```

改端口或初始切片数：

```bash
DRILL_TOTAL=8 docker compose up --build   # 初始 8 片（0-7）
```

不装 Docker 也可以直接跑：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/gunicorn --bind 127.0.0.1:5000 --workers 1 --threads 4 app:app
```

注意：状态保存在进程内存里，必须单 worker 运行（`docker-compose.yml` 已经是
`--workers 1 --threads 4`）。用 `--reload` 或多 worker 会让页面看到不一致的状态。

## 页面上能做什么

| 操作 | 位置 | 效果 |
| --- | --- | --- |
| 改切片总数 | 顶部「切片总数」+「调整范围」 | 缩小：范围外任务变越界、成果撤下、Pod 开始退出；扩大：范围恢复，重新排队 |
| 交件 | Pod 卡片上的「交件」 | 成果进入成果清单；Pod 仍占名额 |
| 请求退出 | Pod 卡片上的「请求退出」 | Pod 进入「退出中」，**仍然占名额** |
| 完成退出 | 退出中 Pod 的「完成退出」 | 释放名额，立刻按空位补派 |
| 重置演练 | 「重置演练」 | 清空成果、Pod 和日志，按输入总数重开 |

顶部名额条实时显示 `占用 / 2`：蓝色是运行中的 Pod，橙色是退出中的 Pod。

## 规则（实现约定）

- 切片编号 `0..N-1`，连续，没有空洞。
- **名额上限 2**。运行中和退出中的 Pod 都算占用，`occupied = 运行 + 退出中`。
- 有空位就派发：每次派发都在范围内挑编号最小的、未完成且没有存活 Pod 的切片。
- **交件不释放名额**，Pod 退出才释放。
- 缩小范围时：
  - 范围内（`0..N-1`）的任务与成果完全不动；
  - 范围外已交付的成果从清单撤下，记入「撤下记录」；
  - 范围外还在运行的 Pod 转为「退出中」，名额继续被占用。
- 扩大范围时：
  - 被撤出的切片重新排队，`epoch + 1`（第 2 轮），之前的完成状态作废；
  - 首次纳入的切片 `epoch = 1`；
  - 如果同号旧 Pod 还没退出完，**不补派**，等它退出后才派新的；
  - 派发照旧受 2 个名额限制。
- **旧 Pod 迟到的成果一律不入清单**：交件时校验 `pod.epoch == tile.epoch` 且在范围内、
  Pod 不在退出中、切片没有已完成成果。任一不满足返回 409，清单不变。
- Pod 退出后不会再交件（返回 409）。
- 尺寸限制：总数 0-100，成果名截断到 80 字符。

## API

所有写操作返回 `{ok, kind, message, state}`；`state` 默认仍是整页快照。
拒绝类操作返回 HTTP 409，参数错误 400，Pod 不存在 404。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 当前快照；带 `?since=` 时只返回该版本之后的变化 |
| POST | `/api/reset` | `{"total": 6}`，可省略 |
| POST | `/api/total` | `{"total": 3}` |
| POST | `/api/pods/<id>/deliver` | `{"name": "可选文件名"}` |
| POST | `/api/pods/<id>/exit` | 请求退出 |
| POST | `/api/pods/<id>/finish-exit` | 完成退出 |
| GET | `/healthz` | 容器健康检查 |

### 增量同步

页面首次打开用不带 `since` 的 `GET /api/state` 取完整清单。之后每次操作
（以及需要时的轮询）都在请求里带上本页最后看到的版本：
`?since=<rev>&run_id=<run_id>`，也接受 `X-Drill-Rev` / `X-Drill-Run`
请求头或 JSON 里的 `since` / `run_id` 字段。

返回的 `state` 里：

- `full: true` 表示这是整页快照，页面用它整体替换本地清单
  （首次加载、重置、服务器重启、或版本落后到日志已覆盖不了）。
- `full: false` 表示增量：`pods` 只含自 `since` 以来
  **实际发生变化**的 Pod（包括其它标签页造成的变化），`rev` 是本页应记住的
  新版本；`tiles` / `out_of_scope_tiles` / `stats` / `artifacts` / `revoked`
  是同一时点的完整小结构，`events` 只含新事件。
- 服务端生成增量时只读取发生变化的 Pod，不会遍历历史退出记录；
  未变化的退出 Pod 不随操作回包重传，回包大小不随历史增长。
- 缩小/扩回会标记受影响编号的**所有**历史 Pod（包括已退出 Pod 的
  `tile_in_scope` 和 `stale` 旧轮次标记），因此这类操作会带上这些标记变化的
  Pod；这是让其它标签页的卡片跟上同一时点快照所必需的。
- 卡片顺序按 Pod 创建序号倒序，与 `pods` 数组顺序及完整快照一致；
  名额占用等统计来自同一时点的服务端快照，不依赖本页手里的部分 Pod 列表。
- 重置会生成新的 `scene_id`（服务重启会换 `run_id`）；即使 Pod 编号相同，
  页面也会丢弃旧卡片、用新场清单整体替换。

## 代码结构

```
app.py              Flask 路由 / 错误映射 / 单进程内存状态
simulator.py        纯状态机（线程安全、可单测）+ 版本日志与增量快照
templates/index.html
static/app.js       前端渲染（按 key 复用卡片）与增量合并
static/app.css
tests/              pytest：状态机 + HTTP + 增量/双标签页
tools/drill_check.py 对运行中的服务做端到端演练核对（纯标准库）
tools/two_tab_check.py 长历史下的双标签页交错 / 重置核对（纯标准库）
Dockerfile, docker-compose.yml
```

## 验证

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q                 # 39 passed

# 对运行中的服务跑完整演练：缩小 -> 扩回 -> 旧 Pod 迟到
.venv/bin/python tools/drill_check.py http://127.0.0.1:5000

# 长历史 + 双标签页交错操作，每次操作后与同一时点完整快照比对
.venv/bin/python tools/two_tab_check.py http://127.0.0.1:5000 --history 300 --steps 80
```

## 已知余项

- 状态只存在单进程内存里，重启即清空；没有持久化，也没有多副本方案。
  若要多副本，需要把状态机搬到共享存储（Redis 等）并加分布式锁。
- 页面没有安装真正的 Kubernetes 集群，也没有产生真实 Pod；这是按需求做的本地演练。
  「退出中 / 已退出」是操作员手动推进的两步，没有接真实的 grace period。
- 页面没有轮询；其它标签页的改动会在本页下一次操作时随操作回包补齐。
  想在不操作时也跟上，需要额外定时调用 `GET /api/state?since=<rev>&run_id=<run_id>`。
  标签页若长时间挂起、版本超出服务端日志范围，下一次请求会自动退回整页快照。
- 名额上限 2、切片上限 100 是 `simulator.py` 里的常量，页面不可配置。
- 本次环境没有 Docker，`docker compose up --build` 未能实际执行；已用同一份
  `gunicorn` 启动命令、相同环境变量和 `/healthz` 检查在本机验证。
