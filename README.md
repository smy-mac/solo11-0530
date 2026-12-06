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
| `gate order` | 开立倒水单：`order_id`、`left,right` 目标量、`amount` 每笔固定倒水量（正数分数字符串）、`max_steps` 操作笔数上限（1–8）、`outside_quota` 外水端收付总额度（收、付毛额共用、不相抵）、`routes` 有向管路列表，每条形如 `{side:'left'/'right', node:'A'/'outside', direction:'in'/'out'}`（`in` 为节点→压载仓，`out` 为压载仓→节点；也接受 `{side:[node,...]}` 紧凑写法，方向按目标差推断）。可选 `policy` 为 `minimize_outside`（默认，少动用外水）或 `preserve_A_stock`（先保住 A 仓现有库存）。受理要求停泵、门 seated 且密封，并核定存在可结单走法；返回默认推荐顺序、另一取舍方案与全部可行走法，**不动水**。 |
| `gate pour` | 分笔实报：`order_id`（可省略以取本场景唯一未结单）、`side`、`node`、`direction`（可省略，按朝目标方向推断），可选 `leg_id`。每笔只走一条已申报管路、固定 `amount`、只朝该侧目标前进；过账前模拟本笔及剩余全程，库存/空容/就位密封与额度、笔数全部合格且过账后仍存在合法结单走法才落账；末笔达成左右目标时工单自动 `completed`。重复命令 ID 返回原回执。 |
| `gate orders`（只读） | 返回场景内全部倒水单（含推荐方案、逐笔实绩与剩余续作）；`basin status` 也附带 `transfer_orders`，`audit` 的 `state.transfer_order` 为完整账册。 |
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
| `ORDER_ACTIVE`、`DUPLICATE_ORDER`、`ORDER_NOT_OPEN`、`ORDER_CLOSED` | 场景已有未结倒水单、工单 ID 重复、无未结单、工单已结 |
| `ORDER_TARGET_REQUIRED`、`ORDER_ROUTE_INVALID`、`ORDER_POLICY_INVALID`、`ORDER_AMOUNT_MISMATCH` | 目标缺失、有向管路申报非法、推荐策略未知、实报笔量与单定固定量不符 |
| `ORDER_STEP_DIVISIBILITY`、`ORDER_STEP_LIMIT`、`ORDER_TARGET_STEP` | 目标差额不是单笔量整数倍、笔数超过 8 或单定额度、该笔会越过目标 |
| `OUTSIDE_QUOTA_EXCEEDED`、`ORDER_UNREACHABLE` | 外水端毛额额度不足（收付共额）、过账/水拍后已无合法结单走法（水拍据此保水暂停） |
| `STEP_SEQUENCE`、`STEP_COMMITTED`、`NO_PROGRESS`、`JOB_NOT_RUNNABLE`、`LINK_JOB_STATE` | 拍序错误、拍已提交、非末拍无进展、作业不可执行、当前状态禁止改连通 |
| `STOCK_LIMIT`、`WAREHOUSE_FULL`、`ZERO_CURVE`、`MANUAL_PAUSE` | 泵量受库存或空容约束、曲线流量为零、人工保水 |
| `BLOCK_OVERLOAD`、`ECCENTRICITY`、`RATING_VERSION`、`HULL_NOT_CLEAR`、`NOT_LANDED`、`JOINT_WATER_ONLY` | 超额定、偏心超限、额定版本错误、离墩不足、未达全落墩、联合场景拒绝手工水位 |
| `INVALID_*`、`MISSING_*`、`DUPLICATE_*`、`NUMBER_RANGE` | 输入格式、缺失实体、身份重复或数值范围校验失败 |

### 倒水单（定向压载转注）

软管只能把左/右压载仓分别接到 A 仓或外水，左右仓之间不连通。`gate order` 受理时停泵且门 seated、密封；开单只核定走法并给出带取舍的默认推荐（默认 `minimize_outside`：在可结单走法中外水端毛用量最小，平局再尽量抬高 A 仓最低库存；`preserve_A_stock` 反过来优先保住 A 仓开单时现有库存），推荐顺序与 `alternative`、`plans` 一起随单返回，值班员可从首笔方向直接看出取舍。`gate pour` 每笔只走一条已申报有向管、固定单笔量、只让该侧朝目标前进；A 仓与压载仓按实量同步增减，外水位始终取 `basin configure` 的定值且不建库存账。每笔结束都重核库存、空容与就位密封（演示门参数下先卸右仓会使就位裕度 1 t→0 t，故右仓不能先动），并要求过账后仍存在一条合法走法可结单，否则整笔回滚、不动库存。已记实绩只追加，不能撤回重排；末笔达成左右目标时工单自动结单。工单未结期间 `gate ballast` 与 `gate move` 一律以 `ORDER_ACTIVE` 拒绝，`gate fault`/`gate restore` 照常；门位 `unknown` 时 `gate pour` 以 `GATE_UNKNOWN` 拒绝。

工单开着时，`basin tick`/`basin resume` 的 `preview` 在泵量与连通量算完、常规物理检查（含门封）合格后，用候选 A 仓库存连同已办笔数与外水已用额度重做一次全程可达性搜索：存在任意合法续程就放行（不依赖开单时推荐的余程）；一条也没有时与其他候选拍一样保水暂停，原因 `ORDER_UNREACHABLE`，不写 `water_steps`、不推进 `done/remaining`，候选库存挂在作业 `candidate` 上。

审计水量平衡仍把压载仓视为账外：`water.exchange` 在泵/连通交换之外，把 A 仓与压载仓的互转按方向计入坞室交换（A→压载为负、压载→A 为正，见 `water.order_exchange`）；外水与压载仓直连不触碰 A/B，只累计在工单 `outside_used` 与 `water.order_outside`。各账终态 `water.difference` 均为 0，`audit` 的命令回放核对逐笔回执与实报顺序。`demo` 增加 `transfer_order`（A 借水→A 仓进水一拍→还 A，全程零外水）与 `transfer_hold`（外水先取、进水拍因无路可续保水、随后右仓卸 A 结单）两条场景；`tests/test_transfer_order.py` 覆盖题述三份账、拒绝不动库存、同笔重复回执、故障/恢复守卫与续作预演。

### 演练预期

- `landing` 的高墩路线先到各 15 m³，左墩额定 40 kN 导致第三拍拒绝。调整至 50 kN 并续作，止于各 5 m³、偏心为 0、各墩 50 kN、累计外排 60 m³，允许交接。
- `rising` 从各 15 m³ 进水到各 35 m³，累计进水 40 m³，船底净空 0.5 m。偏压载使起浮拒绝，均衡压载使门起浮净空恰为 0.25 m，并可移开及回座。
- `fault` 在第一拍后保持各 25 m³，实绩外排 20 m³。拒绝旧代次证据，恢复门态后仍保水，续作完成时各 15 m³，累计外排 40 m³，与 `control` 的终值一致。
- `ordinary_landing` 第三拍用公式得到 z=1/6 m、浮力 50/3 kN、每墩 125/3 kN。需求资料中写的 z=0、浮力 25、每墩 37.5 与指定的刚度和反力公式冲突：z=0 时各墩反力应为 50 kN。高墩交接路线按原定数值执行。

门体转动惯量、多坞共享泵站、船体分段浮力、双自由度弹性墩架、沉泥、传感器不确定性、潮位时序和变步长积分属于后续范围。
