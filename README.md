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
| `gate configure` | `mass,area,sill,depth,clearance,tilt,open_head,seal_head,margin`，左右 `left,right` 各含 `capacity,volume`。`margin` 为就位裕度下限 t，其余门限为 m。 |
| `gate ballast` | `left,right` 两侧目标体积。 |
| `gate move` | `target`。当目标为 `seated` 时同时提交 `left,right` 两侧目标体积。 |
| `gate fault` | `generation` 当前整数代次，可附 `reason`。 |
| `gate restore` | `generation,seated,evidence_id`。`seated` 为独立就位确认布尔值，证据 ID 在场景内唯一。 |
| `plate configure` | `gate_head,link_head` 两个槽位允许水头（分数字符串，默认演示值 `3`/`2`）；装板后不可改。 |
| `plate install` | `slot` 为 `gate`（主门内侧备用槽，核 A—外水）或 `link`（A、B 连通口，核 A—B）；同义动作 `basin plate_install`、`basin install_plate`。 |
| `plate remove` | `{}`；主门未知拒绝（`GATE_UNKNOWN`），恢复就位且停泵后才可拆；同义动作 `basin plate_remove`、`basin remove_plate`。 |
| `hull register` | `weight,buoyancy,eccentricity,clearance,blocks`，`buoyancy` 与各墩 `stiffness` 单位 kN/m。每墩 `id,top,offset,x,stiffness,rating`，`x` 是有符号纵向位置，`offset` 是船底相对参考面偏移。 |
| `hull sample` | 独立标定使用 `A,B` 水位，联合场景由坞室提供。 |
| `hull rate` | `rating_version` 整数和 `ratings`（从墩 ID 到额定 kN 的对象）。 |

只读查询另有 `plate plan`（可带 `--request` 载荷 `{pumps,B_max,steps}`，默认按 B 泵一拍排水预核两个槽位并给默认建议；纯计算不占槽）与 `plate assess`（已装板、槽限、当前两槽水头、门态），以及同义的 `basin plate_plan` / `basin plate_assess` / `plate precheck`。

### 判定与恢复

- 坞门由 `seated → float_locked → removed → float_locked → seated` 转移。门吃水由分侧质量除半面积得出。起浮和移门重验吃水、倾差、水头、净空；移开还要求有船场景的离墩净空合格。回座按旧压载重验起浮，再按新压载重验就位。故障进入 `unknown` 并提高代次，独立证据恢复 `seated`。
- 作业由 `ready → running → completed` 推进，可进入 `paused`，保留已完成拍数与剩余拍数。泵状态单独记录。续作预演通过才返回 `ready`，下一拍才积分。泵按步初扬程线性插值、按 ID 分配库存或空容。连通按流量、至均衡点的体积、高仓库存、低仓空容四项取最小值。
- 临时止水板只有一块、两个槽位：`plate install` 要求空坞（无船）、主门 `seated` 且密封、泵已停、无未完成作业，且报送瞬间板两侧水头不超过该槽允许水头；超限或前置不满足时不留已装板记录。`gate` 槽用 A—外水水位差核板，A/B 连通仍按原 `K` 计算，板替主门承担外水挡护；`link` 槽用 A—B 水位差核板，预演中实际连通量强制为 0（原 `K` 与自然调水量留在 `link.natural`，拆板后照旧恢复）。装板不搬水。门位 `unknown` 后，有板也只放行 B 仓排水（泵必须属 B、方向 `drain`，否则 `PLATE_B_ONLY`）；每拍预演依次核步初、泵后、连通后三个板上水头，任一超限即按保水口径暂停，候选里保留触限阶段与候选水头，已提交拍账与实绩不动。装板期间 `basin link` 与 `gate move` 一律 `PLATE_LOCKED`；门仍未知时 `plate remove`/换槽拒绝（`GATE_UNKNOWN`/`PLATE_INSTALLED`）。凭本代证据 `gate restore` 恢复 `seated` 且停泵后才可 `plate remove`，此后预演重新按主门门封与原连通参数办理。`plate plan` 从当前初态同时推演两槽的下一拍与再下一拍，给出可放行性和取舍建议，但不占用槽位。
- 船体用两仓较低水位，按水面和有效墩顶 `top−offset` 为断点求浮力与反力之和等于船重。承载、相切和净空分别记录。偏心为有符号支反力矩的绝对值除总支反力（零反力时不适用）。`hull certify` 判断全落墩交接资格，`hull release` 判断零反力且达到最小净空。
- 进程退出码 0 表示成功，2 表示拒绝，3 表示候选拍保水暂停，75 表示数据库忙可重试。相同命令 ID 和规范载荷返回历史回执。修复并续作时，使用新命令 ID 和当前版本重算尚未提交的拍。事故中断且事务未提交时可以沿用原命令 ID。

| 理由码 | 含义 |
|---|---|
| `VERSION_CONFLICT`、`COMMAND_ID_CONFLICT`、`DATABASE_BUSY` | 场景版本过期、命令身份异文、数据库写锁暂不可用 |
| `PUMPS_RUNNING`、`GATE_UNKNOWN`、`GATE_TRANSITION`、`GATE_NOT_SEATED` | 泵运行中、门态未知、门位跳步、排灌时门未确认就位 |
| `IMMERSION`、`GATE_TILT`、`OPEN_HEAD`、`FLOAT_CLEARANCE`、`SEAL_LIMIT` | 浸深、倾差、开门水头、起浮净空、就位裕度或密封水头不合格 |
| `GATE_FAULT`、`GATE_GENERATION`、`RESTORE_EVIDENCE`、`EVIDENCE_REUSED` | 故障保水、门证代次错误、证据不足、证据身份已使用 |
| `STEP_SEQUENCE`、`STEP_COMMITTED`、`NO_PROGRESS`、`JOB_NOT_RUNNABLE`、`LINK_JOB_STATE` | 拍序错误、拍已提交、非末拍无进展、作业不可执行、当前状态禁止改连通 |
| `PLATE_INSTALLED`、`PLATE_HEAD`、`PLATE_B_ONLY`、`PLATE_LOCKED`、`INVALID_SLOT`、`DOCK_NOT_EMPTY`、`MISSING_PLATE` | 板已占槽（同板不能占两槽/需先拆）、板上水头超槽限（候选留触限阶段）、门未知有板时只放行 B 排水、装板期间禁改连通或移门、槽位标识非法、坞内有船不属空坞、未装板却拆板 |
| `STOCK_LIMIT`、`WAREHOUSE_FULL`、`ZERO_CURVE`、`MANUAL_PAUSE` | 泵量受库存或空容约束、曲线流量为零、人工保水 |
| `BLOCK_OVERLOAD`、`ECCENTRICITY`、`RATING_VERSION`、`HULL_NOT_CLEAR`、`NOT_LANDED`、`JOINT_WATER_ONLY` | 超额定、偏心超限、额定版本错误、离墩不足、未达全落墩、联合场景拒绝手工水位 |
| `INVALID_*`、`MISSING_*`、`DUPLICATE_*`、`NUMBER_RANGE` | 输入格式、缺失实体、身份重复或数值范围校验失败 |

### 演练预期

- `landing` 的高墩路线先到各 15 m³，左墩额定 40 kN 导致第三拍拒绝。调整至 50 kN 并续作，止于各 5 m³、偏心为 0、各墩 50 kN、累计外排 60 m³，允许交接。
- `rising` 从各 15 m³ 进水到各 35 m³，累计进水 40 m³，船底净空 0.5 m。偏压载使起浮拒绝，均衡压载使门起浮净空恰为 0.25 m，并可移开及回座。
- `fault` 在第一拍后保持各 25 m³，实绩外排 20 m³。拒绝旧代次证据，恢复门态后仍保水，续作完成时各 15 m³，累计外排 40 m³，与 `control` 的终值一致。
- `plate_gate` 用班前水情 A=25、B=15、外水 7/2、K=5 与演示门/泵参数：门侧槽（允许水头 3）预核与实办两拍均合格。首拍 B 泵外排 10、A→B 连通 10，两仓各 15（板头 1/1/2）；第二拍再外排 10、连通 5，两仓各 10（板头 2/2/5/2），累计外排 20、水账差 0。故障后拆板被拒、改连通与移门被锁。
- `plate_link` 同初态插连通口槽（允许水头 2）：首拍外排 10、实际连通 0，A=25、B=5（板头 1/2/2，泵后恰好到限）。第二拍继续排到 B 见底时候选板头 5/2，`PLATE_HEAD` 挡住，实绩停在 A=25、B=5、累计外排 10，保水候选保留 `post_pump/5/2`。凭代次 1 证据恢复主门并拆板后显式续办，B 泵实排 5，原 K=5 恢复 A→B 调水 25/2，终态两仓各 25/2，累计外排 15，水账平衡差为 0；`audit.steps` 同时保留首拍隔离账（`plate.slot=link`）与拆板后账（无 `plate`）。`plate plan` 的默认建议为门侧槽（优先保住未恢复时续排能力），并给出连通口槽“首拍 B 降到 5 但次拍被挡”的取舍。
- `ordinary_landing` 第三拍用公式得到 z=1/6 m、浮力 50/3 kN、每墩 125/3 kN。需求资料中写的 z=0、浮力 25、每墩 37.5 与指定的刚度和反力公式冲突：z=0 时各墩反力应为 50 kN。高墩交接路线按原定数值执行。

门体转动惯量、多坞共享泵站、船体分段浮力、双自由度弹性墩架、沉泥、传感器不确定性、潮位时序和变步长积分属于后续范围。
