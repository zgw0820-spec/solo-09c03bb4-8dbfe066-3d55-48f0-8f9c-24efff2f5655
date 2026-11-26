# Local Git Merge Queue（容量 2 的合并队列）

给**本地 Git 仓库**使用的两席位合并队列。FastAPI 接收待合入的提交 SHA，
按入队顺序生成**真实的双父合并提交**：

- 队首候选 `C1 = merge(main, SHA1)`，基线是当前 `main`；
- 次项候选 `C2 = merge(C1, SHA2)`，叠在队首候选上，因此可以**提前送测**；
- CI 通过 `GET /ci/tasks` 取「送测编号 `test_id` + 候选 SHA」，回报时两者必须配对；
- 次项的成败先存着，**等队首有结果后才采用**；队首通过并落 main 后，
  若次项此前已报绿，直接把 `main` 推进到**当初测过的那个候选提交**，不再重测；
- 队首测不过 / 合并冲突 → 退回；剩余项从**现行 main** 重新合并、领取新编号并重新送测；
- 次项若与队首候选冲突 → 状态 `waiting_head`，先等队首结果，不立即判死；
- 合入使用 `git update-ref refs/heads/main <candidate> <base_sha>` 的
  **旧值比较交换（CAS）**：只有 main 仍指向该候选基线时才推进，且只推进到
  测试通过的候选 SHA 本身；
- 一旦发现 main 被外部推进，所有在队候选立即作废、按新基线重建并发放新
  `test_id`；任何针对作废候选（旧编号 / 旧 SHA）的回报一律 `409 stale_candidate`，
  不会再生效；
- 队列状态持久化到 JSON，重启后自动恢复；停机期间 main 若被外部推进，
  重启时同样会检测并重建。
- **release 回退 API**：传入值班员看到的完整 release SHA 和队项编号，只接受
  `merged` 且 `landed_sha` 位于该版本第一父链上的条目；按落地逆序做纯
  plumbing 三方逆合并，整批生成一个父提交为所见 SHA 的回退提交，并用
  `update-ref refs/heads/release <new> <seen>` CAS 推进。冲突时返回冲突文件、
  不推进 release；release 已变化时返回新 SHA 并要求按新版重试，不自动重算。
  计算过程不碰 `main`、原工作区或 `.git/index`。

服务**单容器、单 uvicorn worker 进程**；另有一个守护线程轮询外部 main 移动
（与所有 API 共用同一把锁，API 调用本身也会惰性同步）。

---

## 目录

```
app/
  config.py    # 环境变量配置
  models.py    # pydantic 状态/API 模型与状态枚举
  gitrepo.py   # git plumbing 封装：merge-tree/commit-tree/update-ref CAS
  queue.py     # 队列状态机、持久化、作废/重建/采用逻辑
  main.py      # FastAPI 路由、错误码、watcher lifespan
scripts/
  create_sample_repo.sh   # 生成样例仓库（干净特性/冲突对/release 回退链）
  demo_ci.py               # 纯标准库：模拟 CI 回报的合并队列演示
  demo_rollback.py         # 纯标准库：只撤一项 + 冲突不推进 + 旧 SHA 重试
  run_selftest.sh          # 一键自测（缺依赖时自建 .venv）
requests/
  merge-queue.http         # 合并队列 / CI 可调用请求
  rollback.http            # release 回退可调用请求
tests/
  selftest.py              # 16 个关键流程 / 165 个断言（TestClient + 真实 git）
Dockerfile
docker-compose.yml
entrypoint.sh              # 空目录自动播种样例仓库，然后单进程启动 uvicorn
requirements.txt
```

样例仓库已生成在 `./sample-repo/`（内含 `QUEUE_SHAS.txt` 与各演示分支）。
重建：

```bash
scripts/create_sample_repo.sh ./sample-repo
```

---

## 用 Docker Compose 启动（推荐）

```bash
# 可选：重建样例仓库（entrypoint 发现 /data/repo 没有 .git 时也会自动播种）
scripts/create_sample_repo.sh ./sample-repo

docker compose up --build -d
# API:  http://127.0.0.1:8000
# 文档: http://127.0.0.1:8000/docs

# 跑合并队列 CI 演示
docker compose exec merge-queue python /app/scripts/demo_ci.py \
  --base-url http://127.0.0.1:8000 --repo /data/repo

# 跑 release 回退演示：只撤一项、冲突不推进、旧 SHA 提示按新版重试
docker compose exec merge-queue python /app/scripts/demo_rollback.py \
  --base-url http://127.0.0.1:8000 --repo /data/repo
```

也可以前台 `docker compose up --build`，然后另开终端执行上面的 `docker compose
exec ...`。回退请求样例见 `requests/rollback.http`。

Compose 只有一个 `merge-queue` 服务，显式 `--workers 1`；
`./sample-repo` 挂载为 `/data/repo`，队列状态放在命名卷 `mq-state`。
容器内开启了 `MQ_SYNC_WORKTREE=1`：因为 `/data/repo` 是一次性样例检出，
每次落 main 后会 `git reset --hard` 同步工作区，方便直接 `git log` 查看。
**默认（非 Docker）该选项关闭**，以免在真实仓库上清掉未提交的跟踪文件改动。

模拟 CI 回报（另开终端，纯标准库脚本）：

```bash
python3 scripts/demo_ci.py
```

或按 `requests/merge-queue.http` 逐个发请求。

---

## 不用 Docker 的本地运行 / 自测

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

# 启动真实服务（指向样例仓库，状态写到 .mq-data/）
MQ_REPO_PATH=./sample-repo \
MQ_STATE_PATH=./.mq-data/demo.json \
MQ_SYNC_WORKTREE=1 \
.venv/bin/uvicorn app.main:app --port 8000 --workers 1

# 另一个终端
python3 scripts/demo_ci.py --base-url http://127.0.0.1:8000
python3 scripts/demo_rollback.py --base-url http://127.0.0.1:8000 \
  --repo ./sample-repo
```

一键关键流程自测（全部使用 `/tmp` 下新建的一次性真实 git 仓库，不碰当前仓库）：

```bash
scripts/run_selftest.sh
# 或：python3 tests/selftest.py
```

---

## HTTP / CI 协议

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/enqueue` | body `{"sha": "<commit-ish>"}`；容量 2，满了 `409 queue_full` |
| `GET` | `/queue` | 队列 + 最近历史；调用时惰性检测外部 main 移动并自愈 |
| `POST` | `/sync` | 显式触发外部 main 检测 / 候选重建 |
| `GET` | `/ci/tasks?pending=true` | CI 查询当前送测对：`test_id` + `candidate_sha`（含基线、位置） |
| `GET` | `/ci/tasks/{test_id}` | 查询单个送测 |
| `POST` | `/ci/report` | body `{"test_id","candidate_sha","result":"success|failure","note?"}` |
| `POST` | `/rollback` | body `{"release_sha":"<完整 SHA>","entry_ids":["E0001",2]}`；详见下节 |
| `GET` | `/entries/{id}` | 单条目（含全部候选尝试与作废原因） |
| `GET` | `/health` | 仓库 / main / release 是否就绪 |

错误码（HTTP 状态 + `detail.code`）：

- `404 unknown_test_id`
- `409 sha_mismatch`：编号存在但候选 SHA 不配对
- `409 stale_candidate`：候选已作废（基线外部移动 / 队首被退回后的连锁重建）
- `409 result_already_recorded`：同一编号先报了相反结果
- `409 queue_full` / `duplicate_entry` / `already_merged` / `repo_not_ready`
- `404 unknown_entry`：回退编号无法匹配队列条目
- `409 entry_not_merged` / `entry_not_in_release`：条目未合入，或落地 SHA 不在所见版本第一父链
- `409 rollback_conflict`：回退冲突；`detail.conflict_files` 给出冲突文件，release 不推进
- `409 release_changed`：所见 SHA 已过期；`detail.current_release_sha` 是应重试的新版 SHA
- `422 invalid_commit`：SHA 在仓库中无法解析
- `422 invalid_release_sha`：release SHA 不是完整 40/64 位 SHA 或不存在

相同结果的重复回报按**幂等**处理（`duplicate: true`），不会触发第二次状态迁移。

### 一次完整的提前送测时序

```text
main=M0
POST /enqueue SHA1        -> C1=merge-tree(M0,SHA1)  T1
POST /enqueue SHA2        -> C2=merge-tree(C1,SHA2)  T2
CI GET /ci/tasks          -> (T1,C1), (T2,C2)
POST /ci/report T2 C2 ok  -> E2=passed_waiting（main 仍 M0）
POST /ci/report T1 C1 ok  -> CAS main: M0 -> C1 成功
                             CAS main: C1 -> C2 成功（采用已测候选，无新提交/无重测）
```

### Release 回退协议

线上从 `refs/heads/release` 部署。典型请求：

```http
POST /rollback
Content-Type: application/json

{
  "release_sha": "d4f3...完整40/64位SHA...",
  "entry_ids": ["E0001", "E0002"]
}
```

`entry_ids` 可混写 `"E0001"`、`"E1"`、数字 `1`；也接受 `entry_seqs`、`seqs`、
`ids`、`entries` 等同义字段。兼容路径包括 `/rollbacks`、`/releases/rollback`、
`/releases/{branch}/rollback`、`/api/rollback`。

成功响应包含 `new_release_sha`（同时给 `new_sha` / `rollback_sha` /
`release.new_sha` 等别名）、按实际逆序排列的 `entry_ids` / `steps` 和
`changed_files`。

实现不 checkout、不 reset、不使用原 `.git/index`。对于落地合并 `M`（第一父
`P`），构造两个临时提交，二者均以 `M` 为父：

- ours：当前累积回退树；
- theirs：`P^{tree}`。

因此 `git merge-tree --write-tree ours theirs` 的三方合并基恰好是 `M`，等价于
反向应用 `P..M` 相对第一父引入的改动。所选 `M` 按 release 第一父链从新到旧
依次处理；全部干净后才执行一次 `commit-tree <tree> -p <seen_release_sha>`，
再用 release ref 的旧值 CAS 推进。任一步冲突立即返回，不创建分支引用、不推进
release。

---

## 实现要点：为什么「无须重测」是安全的

落 main 不是重新跑一遍 `git merge`，而是 `update-ref main C2 C1`：
当队首候选 `C1` 通过并以 CAS 落 main 后，`main == C1`，恰好就是 `C2` 的第一父基线；
于是直接把 main 推进到 `C2`——它就是 CI 已经测过的那棵树 / 那个提交。
如果这期间 main 被任何外部进程移动，CAS 旧值校验失败，整个候选链作废并按新基线重建。

所有合并都走 plumbing（`merge-tree --write-tree` + `commit-tree`），
不 checkout、不碰索引和工作区，因此可以安全地管理正在使用的本地仓库。

---

## 已做成什么

- FastAPI 服务 + 上述全部接口，pydantic 校验，统一错误码。
- 两席位状态机：`queued / testing / passed_waiting / failed_waiting /
  waiting_head / merged / rejected_ci / rejected_conflict`，候选带
  `testing/success/failure/invalidated` 状态与完整审计列表。
- 真实双父合并提交（自测用 `rev-list --parents` 校验父提交顺序）。
- 测试编号自增且**每次重建都换新号**，状态原子写 JSON，重启恢复。
- 外部 main 推进的三重检测：每次 API 调用惰性同步、`POST /sync`、
  进程内 2s 守护轮询（间隔可用 `MQ_WATCH_INTERVAL` 调整/置 0 关闭）。
- Dockerfile + docker-compose（单进程单 worker、healthcheck、状态命名卷、
  空目录自动播种样例仓库、safe.directory 处理绑定挂载 UID 差异）。
- release 回退 API 与配套样例分支、`requests/rollback.http`、
  `scripts/demo_rollback.py`；回退全程 plumbing，不使用原工作区/索引。
- 样例仓库生成脚本、`.http` 请求集、纯标准库可运行的 CI / rollback 模拟脚本。

## 验过什么

本次交付前在 Linux + git 2.39.5 环境实际执行（系统 Python 缺少依赖/venv，
故把 fastapi、httpx 等安装到临时目录 `/tmp/mq-deps`，通过
`PYTHONPATH=/tmp/mq-deps` 运行；未改动系统 Python）：

1. `tests/selftest.py`：**16 个场景、165 个断言全部通过**。原有 11 个场景 /
   110 个断言继续通过；新增 T12–T16 覆盖：
   - 只回退 E0001：release 新提交的父恰为所见 SHA，A 消失、B 保留，
     `main` ref/树、`.git/index` 字节和 `git status` 均不变；回退后仍可入队、
     报 CI、落 main；
   - 批量 `[1,2]` 按 `E0002 -> E0001` 的落地逆序处理，整批只有一个父为所见
     SHA 的提交，两个独立改动均移除，最终树等于基线树；
   - 故意构造的 BAD + follow-up 链：只撤 BAD 返回 `409 rollback_conflict` 和
     `src/rollback_conflict.txt`，release/main/index 不变；改撤两项时逆序干净
     成功并只生成一个提交；
   - release 指向旧版本 / 已移动 / 短 SHA / 未知编号 / 未合入在队项的拒绝路径，
     以及 `release_changed.current_release_sha` 新版 SHA；
   - 用线程门控卡住 rollback 的 plumbing 计算，验证它不长期持有队列锁：
     期间仍可入队、CI 报绿并推进 main；随后 release CAS 仍按原所见 SHA 成功，
     且不会覆盖并发的 main 落地。
2. 重新生成真实 `sample-repo`，用真实 `uvicorn`（非 TestClient）启动服务，
   成功跑通：
   - `scripts/demo_rollback.py`：选择性回退、冲突不推进、双项逆序成功、
     旧 SHA 返回 `release_changed`；
   - `scripts/demo_ci.py`：原有 happy + rebuild 流程无回归。
   并用 `git log --first-parent --graph`、`git cat-file -e <sha>:<path>`
   核对了真实提交拓扑和文件去留。
3. `python3 -m py_compile app/*.py scripts/demo_rollback.py tests/selftest.py`、
   `bash -n` 校验 shell 脚本、PyYAML 解析 `docker-compose.yml` 均通过。
4. 基线 README 记录的后台 watcher 手工实测未在本次回退改动中重复；watcher
   代码未修改，原有自测全部通过。

## 还缺什么 / 已知限制

- **Docker 镜像构建与 `docker compose up` 未在当前交付环境实跑**：该环境没有
  `docker` CLI / daemon（也没有 podman）。已验证 Compose YAML 可解析、
  Dockerfile/compose 配置包含 `MQ_RELEASE_BRANCH=release`，并用同一镜像内的
  Python 3.11 + uvicorn 依赖路径在宿主机等价跑通；首次在有 Docker 的机器上
  仍建议按上面的 Compose 命令实测一次。
- release 回退记录不额外写入队列 JSON；审计信息保存在 release 回退提交消息
  （`Seen-Release-SHA` / `Rollback-Entries` / `Rollback-Landed-SHAs`）和 Git
  历史中。API 没有单独的回退历史查询接口。
- 没有鉴权 / 多租户 / HTTPS；默认信任能访问端口的调用方（CI 回报也不验签），
  面向本机或内网演示。生产化需要加 token 或 mTLS。
- 队列合入跟踪 `MQ_BASE_BRANCH`（默认 main），回退推进
  `MQ_RELEASE_BRANCH`（默认 release）；没有远程 push / PR 集成，
  「合入 / 回退」即更新本地 ref。需要推远端时应在 CAS 成功后自行 `git push`
  （注意 push 也可能被远端拒绝，需要类似的失败重建处理）。
- 状态持久化是单文件 JSON + 进程内锁，设计前提就是需求要求的**单进程**；
  不能多 worker / 多副本共享。
- 冲突文件解析依赖当前 git（开发机为 2.39）`merge-tree --write-tree` 的输出格式；
  更老的 git（< 2.38）不支持该模式。
- 没有做 CI 超时回收 / 自动重测调度；当前模型里 CI 何时回报完全由外部驱动，
  服务只负责状态与候选。
