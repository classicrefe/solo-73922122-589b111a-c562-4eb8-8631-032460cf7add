# 两把 MIDI 键盘 + 循环伴奏共用音源的移调演练 API

用 FastAPI 实现的内存态演练服务：两把键盘各有移调设置，与一个**循环伴奏**共用同一个本地模拟音源。
重点保证：

1. **按下时定高**：一个键从按下到松开始终使用按下瞬间映射出的音高；之后改移调不影响已按住的音。
2. **超界静音**：映射音高不在 MIDI `0..127` 时，该键静音且不产生音源起止音指令。
3. **同音高引用计数**：多个物理键（以及伴奏音）映射到同一音高时只发一次 `note_on`，最后一个占用者消失才发 `note_off`。
4. **指令暂扣与保序放行**：可武装“扣下下一条指令”，之后弹奏/伴奏产生的指令继续排队；连接未断时手动放行，模拟音源按原始序号收齐。
5. **断连/重连栅栏**：重连得到从静音开始的新音源，立即用快照补回重连瞬间仍应响的音高（**含现场键和伴奏**）；旧连接里暂扣的指令即使后来放行，也只会标记为 `rejected_stale`，不能作用于新连接。
6. **循环伴奏**：载入“一圈拍格数 + 各音 MIDI 音高与圈内起止格”的乐句后从第 0 格开练；按整格推进（单次最多一圈），可跳到任意非负绝对拍格，可停止/恢复/卸载。
7. **可审计**：可查询音源当前实际音高、所有已生效的起止音指令、当前绝对拍格，以及完整状态/事件。

## 循环伴奏语义

- 拍格从 0 开始计数；一个音在 `start_cell <= 当前格 < end_cell` 时响，因此**止格可填圈长**，表示响到圈内最后一格。
- 乐句**载入后从第 0 格开练**，第 0 格应响的音立即起音。载入请求任一字段非法都返回 `422`，且**保留原乐句和拍格位置**不变。
- 推进按**整格**进行，`steps` 为正整数且单次不超过一圈；沿途每个起止边界都会产出指令。
- 跳拍只比较跳转前后两个位置的应响音高集合，处理量是 O(音数)，**与跨过多少圈无关**。
- 伴奏与两把键盘共用同一模拟音源和同一套音高占用：合起来只在某个音高**出现或消失**时发指令。
- **同格交接 / 跨圈**时同音仍该响的，占用者身份切换但音高集合不变，不产生任何指令，声音持续。
- **停伴奏**只撤掉伴奏自己的占用；仍由现场键占用的音高保留。
- 伴奏的起止音与键盘指令走同一条通道：照常经过暂扣/放行、断连/重连栅栏，重连补音时也算上伴奏。

## 启动

### Docker Compose

```bash
docker compose up --build
```

服务地址：

- API：<http://localhost:8000>
- Swagger 文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/health>

运行容器内的关键操作断言演示：

```bash
docker compose --profile demo run --rm demo
```

### 本地 Uvicorn

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

如需运行仓库内的 TestClient 测试，请额外安装开发依赖：

```bash
pip install -r requirements-dev.txt
```

另一个终端运行标准库实现的端到端演示/自检（只需服务在运行，不依赖 httpx）：

```bash
python3 scripts/demo.py --base-url http://127.0.0.1:8000
```

也可以直接在 VS Code / JetBrains HTTP Client 中打开
[`demo/requests.http`](demo/requests.http) 逐条发送请求。

## 主要 API

| 操作 | 主端点 | 请求体示例 |
| --- | --- | --- |
| 按键 | `POST /api/keyboards/{keyboard_id}/press` | `{"note":60,"velocity":100}` |
| 松键 | `POST /api/keyboards/{keyboard_id}/release` | `{"note":60}` |
| 设置移调 | `PUT /api/keyboards/{keyboard_id}/transpose` | `{"transpose":2}` |
| 武装“扣下下一条” | `POST /api/gate/hold-next` | `{}` |
| 扣住后续全部指令 | `POST /api/gate/hold` | `{}` 或 `{"next":true}` |
| 手动放行 | `POST /api/gate/release` | `{}` / `{"connection_id":"conn-1"}` / `{"limit":1}` |
| 只放下一条 | `POST /api/gate/release-next` | — |
| 断开音源 | `POST /api/source/disconnect` | `{}` |
| 重连音源并快照恢复 | `POST /api/source/reconnect` | `{"restore":true}` |
| 查音源当前音高 | `GET /api/source/pitches` | — |
| 查已生效起止音指令 | `GET /api/source/commands` | — |
| 查全部指令（含暂扣/拒绝） | `GET /api/source/commands?all=true` | — |
| 查完整演练状态 | `GET /api/state` | — |
| 重置 | `POST /api/reset` | `{}` |

### 循环伴奏 API

| 操作 | 端点 | 请求体示例 |
| --- | --- | --- |
| 载入乐句（从第 0 格开练） | `POST /api/accompaniment/load` | `{"loop_length":4,"notes":[{"pitch":60,"start_cell":0,"end_cell":2}]}` |
| 按整格推进（≤ 一圈） | `POST /api/accompaniment/advance` | `{"steps":1}`（默认 1，也可 `?steps=3`） |
| 跳到非负绝对拍格 | `POST /api/accompaniment/jump` | `{"position":137}` |
| 停止伴奏（保留现场键） | `POST /api/accompaniment/stop` | `{}` |
| 恢复伴奏 | `POST /api/accompaniment/start` | `{}` |
| 卸载乐句 | `POST /api/accompaniment/unload` | `{}` |
| 查伴奏状态 | `GET /api/accompaniment` | — |
| 查当前绝对拍格 | `GET /api/accompaniment/position` | — |

载入字段同时接受别名：`loopLength`/`steps_per_loop`、`startCell`/`start`/`from`、
`endCell`/`end`/`to`；音高 `pitch` 支持 MIDI 整数或 `C4`、`F#3` 等音名。
别名端点（`/api/accomp/*`、`/accompaniment/*`、`step`/`next`/`seek`/`resume` 等）同样可用。

`keyboard_id` 支持 `1`/`2`、`kb1`/`kb2`、`left`/`right`、`a`/`b`。
`note` 支持 MIDI 数字（`60`）或音名（`C4`、`F#3`、`Db5`）。

为方便手工调用，还提供 `/api/press`、`/api/release`、`/api/transpose`、
`/hold-next`、`/hold`、`/release`、`/disconnect`、`/reconnect`、`/pitches`、
`/commands`、`/api/synth/*` 等兼容别名；查询参数和 JSON 请求体大多可互换。

## 可复制的 curl 演示

### 已按住的音不随换调改变

```bash
B=http://localhost:8000
curl -X POST "$B/api/reset"

curl -X PUT "$B/api/keyboards/1/transpose" \
  -H 'Content-Type: application/json' -d '{"transpose":2}'

# 60 + 2 = 62
curl -X POST "$B/api/keyboards/1/press" \
  -H 'Content-Type: application/json' -d '{"note":60}'

# 即使现在改成 +12，已按住的音仍保持 62
curl -X POST "$B/api/transpose" \
  -H 'Content-Type: application/json' -d '{"keyboard":1,"semitones":12}'

curl "$B/api/source/pitches"
curl -X POST "$B/api/keyboards/1/release" \
  -H 'Content-Type: application/json' -d '{"note":60}'
```

### 同音高只起音一次，最后松开才止音

```bash
curl -X POST "$B/api/reset"
curl -X POST "$B/api/keyboards/2/transpose" \
  -H 'Content-Type: application/json' -d '{"transpose":12}'

curl -X POST "$B/api/press" \
  -H 'Content-Type: application/json' -d '{"keyboard":1,"note":60}'
curl -X POST "$B/api/press" \
  -H 'Content-Type: application/json' -d '{"keyboard":2,"note":48}' # 48+12=60

curl -X POST "$B/api/release" \
  -H 'Content-Type: application/json' -d '{"keyboard":1,"note":60}'  # 仍响
curl -X POST "$B/api/keyboards/2/release" \
  -H 'Content-Type: application/json' -d '{"note":48}'               # 才止音
```

### 暂扣并按原顺序放行

```bash
curl -X POST "$B/api/reset"
curl -X POST "$B/api/gate/hold-next"

curl -X POST "$B/api/keyboards/1/press"   -H 'Content-Type: application/json' -d '{"note":60}'
curl -X POST "$B/api/keyboards/1/press"   -H 'Content-Type: application/json' -d '{"note":64}'
curl -X POST "$B/api/keyboards/1/release" -H 'Content-Type: application/json' -d '{"note":60}'
curl -X POST "$B/api/keyboards/1/release" -H 'Content-Type: application/json' -d '{"note":64}'

curl "$B/api/gate"
curl -X POST "$B/api/gate/release" -H 'Content-Type: application/json' -d '{}'
```

放行响应中的 `delivered_order_seqs` 和 `source_received_seq` 都是 `[1,2,3,4]`。

### 断连、重连快照和旧连接栅栏

```bash
curl -X POST "$B/api/reset"
curl -X POST "$B/api/gate/hold-next"
curl -X POST "$B/api/keyboards/1/press" \
  -H 'Content-Type: application/json' -d '{"note":60}'   # conn-1, held

curl -X POST "$B/api/source/disconnect"
curl -X POST "$B/api/source/reconnect"                    # conn-2; snapshot on 60
curl "$B/api/source/pitches"                             # [60]

# 重连后的新弹奏仍可排队
curl -X POST "$B/api/keyboards/1/press" \
  -H 'Content-Type: application/json' -d '{"note":64}'
curl -X POST "$B/api/keyboards/1/release" \
  -H 'Content-Type: application/json' -d '{"note":64}'

# 显式尝试放行旧 conn-1：rejected_stale，不影响 conn-2
curl -X POST "$B/api/gate/release" \
  -H 'Content-Type: application/json' -d '{"connection_id":"conn-1"}'

# 放行 conn-2 的新指令
curl -X POST "$B/api/gate/release" -H 'Content-Type: application/json' -d '{}'

curl "$B/api/source/commands"
curl "$B/api/source/commands?all=true"
```

### 循环伴奏：载入、推进、跨圈、跳拍、停伴奏

```bash
curl -X POST "$B/api/reset"

# 4 格一圈：60 响格 0-1，67 响格 1-2，64 响格 2-3（止格填圈长）
curl -X POST "$B/api/accompaniment/load" \
  -H 'Content-Type: application/json' \
  -d '{"loop_length":4,"notes":[
        {"pitch":60,"start_cell":0,"end_cell":2},
        {"pitch":67,"start_cell":1,"end_cell":3},
        {"pitch":64,"start_cell":2,"end_cell":4}]}'

curl "$B/api/accompaniment/position"          # 绝对拍格 0，圈内格 0，第 0 圈

curl -X POST "$B/api/accompaniment/advance" \
  -H 'Content-Type: application/json' -d '{"steps":1}'   # -> 格1：67 起音，60 保持
curl -X POST "$B/api/accompaniment/advance" \
  -H 'Content-Type: application/json' -d '{"steps":3}'   # 一次最多一圈，逐格给边界

# 跳到 137（第 34 圈圈内第 1 格）：只处理与当前位置的音高差异，与跨圈数无关
curl -X POST "$B/api/accompaniment/jump" \
  -H 'Content-Type: application/json' -d '{"position":137}'

# 非法载入返回 422，原乐句和拍格保持不变
curl -i -X POST "$B/api/accompaniment/load" \
  -H 'Content-Type: application/json' \
  -d '{"loop_length":4,"notes":[{"pitch":60,"start_cell":3,"end_cell":1}]}'

# 现场键与伴奏同音高只起一次音；停伴奏时现场键占用的音保留
curl -X POST "$B/api/keyboards/1/press" -H 'Content-Type: application/json' -d '{"note":60}'
curl -X POST "$B/api/accompaniment/stop"    # 伴奏独有音止音，60 因键盘占用继续响
curl "$B/api/source/pitches"                # 仅剩 [60]
curl -X POST "$B/api/accompaniment/start"   # 在当前格恢复伴奏
```

## 设计说明

- `held_keys` 保存每个物理键按下时的 `transpose_at_press` 和 `pitch`。
- `pitch_owners[pitch]` 是占用该音高的持有者集合：现场键的 id 形如 `kb1:60`，
  伴奏音的 id 形如 `accomp:g<代际>:<音id>`。集合从空变非空时生成 `note_on`，
  变空时生成 `note_off`，因此键盘与伴奏天然共用引用计数。
- 伴奏推进/跳转的核心是 `_reconcile_accomp(目标音高->音id集合, 绝对格)`：
  对比新旧两个集合，只对“消失的音高”发 `note_off`、对“新出现的音高”发 `note_on`；
  新旧都在的音高只替换伴奏占用者身份、不发指令——这正是同格交接与跨圈同音持续响的来源。
  键盘持有者从不被该函数改动，所以停伴奏不会停掉现场键。
- 跳转直接把绝对拍格设为目标值再做一次集合对账，复杂度只与乐句音数有关，
  与跨越的圈数/格数无关；推进则逐格对账，每格的起止变化放进响应的 `boundaries`。
- 每条指令有全局 `seq` 和所属 `connection_id`（初始为 `conn-1`，每次重连递增），
  并带 `owner`（`keyboard`/`accompaniment`/`snapshot`）以及伴奏指令的 `cell`、`loop`。
- 新音源实例的活动音高集合为空；重连时遍历当前 `pitch_owners`（已含伴奏），为每个仍应响的
  音高立即补一条 `reason="reconnect_snapshot"` 的生效 `note_on`。
- 伴奏指令与键盘指令都走 `_emit_performance_command`，因此暂扣/放行、断连/重连栅栏行为完全一致。
- 载入采用“先整体校验、后改状态”，任何非法字段都在改动前抛出 422，原乐句与拍格不受影响。
- 服务为内存态，`POST /api/reset` 可随时回到干净状态。

## 已做的核对与试跑

在交付前实际执行了：

```bash
python -m compileall -q app scripts tests
python -m unittest discover -s tests -v
uvicorn app.main:app --host 127.0.0.1 --port 8000
python scripts/demo.py --base-url http://127.0.0.1:8000
```

结果：

- Python 编译检查通过。
- **19 个单元/API 测试全部通过**：原 4 个键盘/闸门/重连测试无回归，新增 15 个伴奏测试，覆盖
  第 0 格开练、逐格推进与逐边界起止音、整圈推进与圈长上限、跨圈同音与同格交接零指令、
  跳拍 O(音数) 且与圈数无关、负拍格拒绝、非法载入保留原乐句、音名/字段别名、
  键盘与伴奏同音合并、停伴奏保留现场键、暂扣放行、重连快照含伴奏、卸载与重置。
- 端到端演示 **7 个场景、71 项断言全部通过**，其中伴奏部分实测了：
  - **跨圈**：4 格乐句推进过整圈，圈内格与圈号正确回绕，跨圈同音不重复起停；
  - **跳拍**：从第 0 格跳到 137（跨 34 圈）只发 1 条差异指令，再跳到 100002 仍只有 2 条，
    跳到等价格位零指令，负拍格返回 422；
  - **停伴奏**：伴奏独有音止音、现场键占用音保留，恢复时只补键盘未占用的音；
  - 伴奏指令被闸门暂扣后按序放行；断连重连快照同时恢复现场键与伴奏。
- 额外用 curl 验证了 query 参数载入/跳拍、音名输入、409/422 错误码、`/api/accomp/*` 别名和
  stop/start/unload 状态机；并核对 `/openapi.json` 中 8 个伴奏端点均带中文摘要，可在 `/docs` 直接演示合练。
- `docker-compose.yml` 沿用原服务与 demo profile，镜像构建会把更新后的 `app`、`scripts`、`demo` 一起打包。

## 限制 / 未完成项

- 按题目要求使用的是**本地模拟音源**，没有连接真实 MIDI 硬件，也没有输出真实音频。
- 状态保存在进程内存中，未接数据库或持久化卷；重启服务会重置（含伴奏乐句与拍格）。
- 没有加鉴权；定位是本地演练 API。
- 伴奏为单乐句循环模型（一圈固定拍格数、每音固定圈内起止格），暂不支持多轨道、变速、
  摇摆/弱起等更复杂的节拍表达。
- 当前沙箱环境没有 `docker`/`podman` 可执行程序或容器守护进程，因此没有在此环境实际执行
  `docker compose up --build`；已完成镜像/Compose 定义核对与本地等价 Uvicorn 试跑，
  安装 Docker Compose 的机器上可直接用文档中的命令启动。
