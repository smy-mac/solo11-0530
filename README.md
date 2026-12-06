# 坞衡 · 干船坞浮沉与落墩演练器

Python 3.11+，仅使用标准库和 SQLite。所有数据均为合成。模型用于离线教学演练，无设施控制或工程合规判定。固定一分钟一拍，只有显式 `tick` 才推进物理状态。

## 在干净目录运行

在仓库根目录执行：

```sh
work=$(mktemp -d)
python3 -B -m drydock init --db "$work/dock.sqlite"
python3 -B -m drydock demo --db "$work/dock.sqlite" > "$work/demo.json"
python3 -B -m drydock audit --db "$work/dock.sqlite" --scene landing
python3 -B -m drydock gate assess --db "$work/dock.sqlite" --scene rising
python3 -B -m drydock basin status --db "$work/dock.sqlite" --scene fault
python3 -B -m drydock hull certify --db "$work/dock.sqlite" --scene landing
python3 -B -m unittest discover -s tests -v
python3 -B -m unittest
```

`init` 只建空库和模式版本。`demo` 通过正常写服务装载所有夹具。同库再次演练会返回相同回执。`audit` 与各组只读命令可加 `--seq N`，取全库提交序号 N（含）时的场景。审计从原始请求重新执行，核对回执，当前审计另核对实体和拍账。`steps` 为实绩，`rejected` 保留拒绝及暂停候选。`water.exchange` 进坞为正、排出为负，`water.difference = current − initial − exchange`。同拍还保存各泵曲线、请求量、实量、连通双边记录、门证及船体反力。

## 从空库写入

每个写入口接收 `--request` JSON 文件。场景名、命令 ID 是字符串，`expected_version` 是从 0 开始的整数，`action` 与 CLI 操作一致。首次用 `basin configure` 或独立的 `hull register` 创建场景。比如建无泵坞室：

```sh
cat > "$work/request.json" <<'JSON'
{"scene":"practice","command_id":"practice/create","expected_version":0,"action":"basin configure","payload":{"outside":"3.5","K":"5","chambers":{"A":{"area":"10","capacity":"40","volume":"20"},"B":{"area":"10","capacity":"40","volume":"10"}},"pumps":[]}}
JSON
python3 -B -m drydock basin configure --db "$work/dock.sqlite" --request "$work/request.json"
cat > "$work/request.json" <<'JSON'
{"scene":"practice","command_id":"practice/arm","expected_version":1,"action":"basin arm","payload":{"job_id":"balance","direction":"drain","pumps":[],"steps":1}}
JSON
python3 -B -m drydock basin arm --db "$work/dock.sqlite" --request "$work/request.json"
cat > "$work/request.json" <<'JSON'
{"scene":"practice","command_id":"practice/tick","expected_version":2,"action":"basin tick","payload":{"job_id":"balance","step":1}}
JSON
python3 -B -m drydock basin tick --db "$work/dock.sqlite" --request "$work/request.json"
```

物理量用十进制或分数字符串。标高以坞底为零点。长度 m、面积 m²、容量和体积 m³、流量 m³/min、质量 t、力 kN。水密度为 1 t/m³，教学换算为 10 kN/t。泵组、门和船使用水位取样，坞室体积忽略排水体积。

| 写入口 | `payload` |
|---|---|
| `basin configure` | `outside` 固定外水位，`chambers` 含 A/B，每仓 `area,capacity,volume`，可选 `K,pumps`。泵含 `id,chamber,curve`，曲线点为 `[扬程,流量]`，每仓最多两台。 |
| `basin link` | `K`，单位 m³/(min·m)，0 关闭。待运行或完成且停泵时可调。 |
| `basin arm` | `job_id,direction,pumps,steps`，方向 `fill` 或 `drain`，`pumps` 为 ID 数组，可为空。 |
| `basin tick` | `job_id,step`，从 1 起。 |
| `basin pause`、`basin resume` | `{}`。 |
| `basin trial`（别名 `basin trial_open`、`basin open_trial`） | 为一台既有泵开换泵试验单：`trial_id,pump`，`candidates` 为 2–4 条候选曲线（每条 `{id,curve}` 或裸曲线，格式同 `pumps.curve`），`steps` 为不超过 6 的拍额，`directions` 为每拍允许方向（每拍 `'fill'`/`'drain'` 或其数组；也可给一个方向集合对所有拍生效），`min_volume,max_volume` 为该仓拍末水量上下限。开单不动水；回执带 `advice`（可解释建议、自适应认定树与全部固定方向串穷举）。 |
| `basin trial_report`（别名 `basin trial_tick`、`trial_step`、`trial_reading`、`trial_submit`） | 提交一拍合成实报：`trial_id,step,direction` 加读数。读数用 `volume`（该仓拍末水量，方），也接受 `reading` 标量/嵌套、`exchange`（有符号外水交换）或 `actual/amount`（泵送实量幅值）。按候选曲线逐一沿用普通水拍物理口径模拟并精确匹配；无候选相容则拒绝且台账原样。 |
| `basin trial_advise` | `{trial_id?}`，纯规划回执：当前候选下每方向的逐曲线预测、推荐首拍、备选路线与固定串穷举。 |
| `basin trial_status`（只读，别名 `basin trial_plan`） | 返回全部试验单、当前未完成单及其 `plan`。 |
| `gate configure` | `mass,area,sill,depth,clearance,tilt,open_head,seal_head,margin`，左右 `left,right` 各含 `capacity,volume`。`margin` 为就位裕度下限 t，其余门限为 m。 |
| `gate ballast` | `left,right` 两侧目标体积。 |
| `gate move` | `target`。当目标为 `seated` 时同时提交 `left,right` 两侧目标体积。 |
| `gate fault` | `generation` 当前整数代次，可附 `reason`。 |
| `gate restore` | `generation,seated,evidence_id`。`seated` 为独立就位确认布尔值，证据 ID 在场景内唯一。 |
| `hull register` | `weight,buoyancy,eccentricity,clearance,blocks`，`buoyancy` 与各墩 `stiffness` 单位 kN/m。每墩 `id,top,offset,x,stiffness,rating`，`x` 是有符号纵向位置，`offset` 是船底相对参考面偏移。 |
| `hull sample` | 独立标定使用 `A,B` 水位，联合场景由坞室提供。 |
| `hull rate` | `rating_version` 整数和 `ratings`（从墩 ID 到额定 kN 的对象）。 |

### 判定与恢复

- 坞门由 `seated → float_locked → removed → float_locked → seated` 转移。门吃水由分侧质量除半面积得出。起浮和移门重验吃水、倾差、水头、净空；移开还要求有船场景的离墩净空合格。回座按旧压载重验起浮，再按新压载重验就位。故障进入 `unknown` 并提高代次，独立证据恢复 `seated`。
- 作业由 `ready → running → completed` 推进，可进入 `paused`，保留已完成拍数与剩余拍数。泵状态单独记录。续作预演通过才返回 `ready`，下一拍才积分。泵按步初扬程线性插值、按 ID 分配库存或空容。连通按流量、至均衡点的体积、高仓库存、低仓空容四项取最小值。
- 船体用两仓较低水位，按水面和有效墩顶 `top−offset` 为断点求浮力与反力之和等于船重。承载、相切和净空分别记录。偏心为有符号支反力矩的绝对值除总支反力（零反力时不适用）。`hull certify` 判断全落墩交接资格，`hull release` 判断零反力且达到最小净空。
- 进程退出码 0 表示成功，2 表示拒绝，3 表示候选拍保水暂停，75 表示数据库忙可重试。相同命令 ID 和规范载荷返回历史回执。修复并续作时，使用新命令 ID 和当前版本重算尚未提交的拍。事故中断且事务未提交时可以沿用原命令 ID。

| 理由码 | 含义 |
|---|---|
| `VERSION_CONFLICT`、`COMMAND_ID_CONFLICT`、`DATABASE_BUSY` | 场景版本过期、命令身份异文、数据库写锁暂不可用 |
| `PUMPS_RUNNING`、`GATE_UNKNOWN`、`GATE_TRANSITION`、`GATE_NOT_SEATED` | 泵运行中、门态未知、门位跳步、排灌时门未确认就位 |
| `IMMERSION`、`GATE_TILT`、`OPEN_HEAD`、`FLOAT_CLEARANCE`、`SEAL_LIMIT` | 浸深、倾差、开门水头、起浮净空、就位裕度或密封水头不合格 |
| `GATE_FAULT`、`GATE_GENERATION`、`RESTORE_EVIDENCE`、`EVIDENCE_REUSED` | 故障保水、门证代次错误、证据不足、证据身份已使用 |
| `STEP_SEQUENCE`、`STEP_COMMITTED`、`NO_PROGRESS`、`JOB_NOT_RUNNABLE`、`LINK_JOB_STATE` | 拍序错误、拍已提交、非末拍无进展、作业不可执行、当前状态禁止改连通 |
| `STOCK_LIMIT`、`WAREHOUSE_FULL`、`ZERO_CURVE`、`MANUAL_PAUSE` | 泵量受库存或空容约束、曲线流量为零、人工保水 |
| `BLOCK_OVERLOAD`、`ECCENTRICITY`、`RATING_VERSION`、`HULL_NOT_CLEAR`、`NOT_LANDED`、`JOINT_WATER_ONLY` | 超额定、偏心超限、额定版本错误、离墩不足、未达全落墩、联合场景拒绝手工水位 |
| `INVALID_*`、`MISSING_*`、`DUPLICATE_*`、`NUMBER_RANGE` | 输入格式、缺失实体、身份重复或数值范围校验失败 |
| `TRIAL_CANDIDATES`、`TRIAL_STEPS`、`TRIAL_DIRECTION`、`TRIAL_DIRECTION_COUNT`、`TRIAL_LIMITS`、`TRIAL_QUOTA` | 候选数量/曲线格式、拍额（1–6）、逐拍方向或水量上下限不合试验单约束 |
| `TRIAL_ACTIVE`、`TRIAL_CLOSED`、`MISSING_TRIAL`、`DUPLICATE_CANDIDATE` | 试验进行中禁止另开排灌或改连通、试验已交接、试验单不存在、候选 ID 重复 |
| `TRIAL_READING_NO_MATCH`、`TRIAL_PLAN_UNRESOLVABLE` | 实报与所有未排除曲线的模拟实量都不相容（整拍拒绝、台账不变）；所排一拍对全部候选不安全或某读数分支在剩余额度内无法认准 |

### 换泵试单

班组更换某仓泵后，可对**一台既有泵**开试验单，给出 2–4 条符合泵曲线格式的候选出厂曲线、最多 6 拍额度、每拍允许方向和该仓拍末水量上下限。开单只登记订单与候选，不动水；此后该泵不能按旧曲线投入普通 `basin arm`，试验未完成时也不能另开排灌（`TRIAL_ACTIVE`）或用 `basin link` 改 `K`。没有试验单的场景仍走原 `configure/arm/tick` 入口。

每拍由现场合成读数驱动 `basin trial_report`：服务端对每条仍存活的候选，用与普通水拍完全相同的口径模拟——步初扬程（进水取仓水位减外水位、排水取外水位减仓水位并钳零）、线性插值流量、库存/空容截断、两仓连通四项取小、联合船体取两仓较低水位求解并保存船体帧。读数按分数精确匹配；请求量不同但被截成同一实量的候选全部保留。实报不匹配任何候选时整拍拒绝（命令仍留审计），已入账水量、船体帧、候选与剩余额度均不变，班组用新命令 ID 重报正确读数；额度只随实际入账的拍数减少。

班组只能排对所有存活候选都安全（拍末在上下限内、门/船体合格）且每种可能读数都能在剩余额度内认准的拍；`basin trial` 回执的 `advice` 与 `basin trial_status` 给出可解释推荐（逐候选扬程/请求/实量/拍末、自适应认定树、全部固定方向串穷举），同时列出仍能办完的备选路线，实际方向仍由每拍 `trial_report` 的 `direction` 决定。唯一曲线产生时试验完成并把该曲线写入泵实体完成交接：下一次普通排灌即按新曲线计算。试拍账同样写入 `water_steps`（`job` 为试验单 ID，证据含 `matches/reported`），`audit` 与带 `--seq` 的重放按提交顺序重建状态，换泵前的旧拍仍按当时泵曲线解释。验收脚本见 `tests/test_trial.py`：三拍四曲线的 34/35 自适应两支（含一次不相容实报回滚与 `154/5`、`158/5`、`37`、`38` 终量），以及有船场景进水一拍（A=36，`hull release` 放行）与连续外排三拍（20→10→4，离墩查询被扣）两条路线，认定快泵后普通作业下一拍实量均为 `12/5`。

### 演练预期

- `landing` 的高墩路线先到各 15 m³，左墩额定 40 kN 导致第三拍拒绝。调整至 50 kN 并续作，止于各 5 m³、偏心为 0、各墩 50 kN、累计外排 60 m³，允许交接。
- `rising` 从各 15 m³ 进水到各 35 m³，累计进水 40 m³，船底净空 0.5 m。偏压载使起浮拒绝，均衡压载使门起浮净空恰为 0.25 m，并可移开及回座。
- `fault` 在第一拍后保持各 25 m³，实绩外排 20 m³。拒绝旧代次证据，恢复门态后仍保水，续作完成时各 15 m³，累计外排 40 m³，与 `control` 的终值一致。
- `ordinary_landing` 第三拍用公式得到 z=1/6 m、浮力 50/3 kN、每墩 125/3 kN。需求资料中写的 z=0、浮力 25、每墩 37.5 与指定的刚度和反力公式冲突：z=0 时各墩反力应为 50 kN。高墩交接路线按原定数值执行。

门体转动惯量、多坞共享泵站、船体分段浮力、双自由度弹性墩架、沉泥、传感器不确定性、潮位时序和变步长积分属于后续范围。
