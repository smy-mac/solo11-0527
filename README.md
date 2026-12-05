# 可动桥桥叶平衡、通航启闭与路面交接簿

单桥单叶的离线合成台账。SQLite 模式版本为 **1**，运行环境为 Python 3.11+。所有判据和见证均为虚构。本库只裁定台账并登记合成实绩。

## 从空库运行

```sh
python3 -B -m basculebook --help
scratch=$(mktemp -d /tmp/basculebook.XXXXXX)
python3 -B -m basculebook --db "$scratch/road.sqlite" init
python3 -B -m basculebook --db "$scratch/road.sqlite" road register fixtures/road-opening.json
python3 -B -m basculebook --db "$scratch/road.sqlite" road register fixtures/road-config.json
python3 -B -m basculebook --db "$scratch/road.sqlite" road execute fixtures/vehicle-entry.json
python3 -B -m basculebook --db "$scratch/road.sqlite" road query --entity vehicle_occupancies/car-1
python3 -B -m basculebook --db "$scratch/road.sqlite" audit
python3 -B -m basculebook --db "$scratch/demo.sqlite" demo
python3 -B -m basculebook --db "$scratch/demo.sqlite" audit
python3 -B -m unittest
rm -r "$scratch"
```

`demo` 使用生产写入口。指定库保留第一条链，其余场景隔离在临时目录。演示分别重跑各链并核对提交序号及投影。`basculebook/demo.py` 也包含船舶、水位、配重、运动回执和完整交班的可执行输入。

## 请求和结果

登记和执行都接收一份 JSON 文件。顶层需要 `request_id`、`op`、`at`、`expected_versions` 和 `data`。下表中的事实另需顶层 `source_id` 和 `receipt_id`。`expected_versions` 形如 `{"bridge_leaves/bridge":1}`，其中 `0` 预期实体尚不存在。可用 `{}` 依赖事务内业务复核。请求号重复且 JSON 内容一致时返回原结果。事实换请求号重传时，时点、载荷、来源和回执须一致，预期版本可不同。已经拒绝的请求可在条件变化后更换请求号重办。每次重复校准或测量用新的正整数 `data.action_no`，初次默认为 1。船、车和分段实作使用各自的业务身份。

时间以 UTC 2026-01-01 00:00:00 为零点，使用非负整数秒和半开区间。同秒按提交序号判先后。物理数量用整数或最多六位小数的十进制字符串，绝对值至多 10⁹。数值输出采用 `numerator` 和 `denominator`。角度、时点、序号等离散值必须为整数。角度为 mdeg，尺寸和水位为 mm，力矩为 N·m，质量为 kg，功率为 W，能量为 J。

`query` 无选项时返回全桥，包括历史拒绝。`--entity` 接受表名或 `表名/实体号`，`--seq N` 读历史投影，`--at T` 在所选投影上计算窗口到期和在下船时点余量。请求结论包括 `code`、`seq`、`objects`、`affected`、`evidence`、`missing`，领域失败附 `details`。退出码为 0 成功、1 领域拒绝或审计差异、2 请求参数错误、3 SQLite 存储错误。`audit` 重新应用接受的操作以核对各表及元数据，能定位 `AUDIT_DIFFERENCE` 的表和实体。

### 三本账共用

| 入口 | 操作 | `data` 与结果 |
|---|---|---|
| register | `opening`（事实） | `observations` 对象。可登记 `angle`, `stationary`, `held`, `sealed`, `road_empty`, `channel_empty`, `pins`, `barriers`, `gaps`, `gap_limit`。两侧字典以 `left`、`right` 为键。销用 `in/out`，栏杆用 `up/down`，桥缝用有符号高差。空场标志需要明确见证，省略字段表示未知。同桥第二份不同期初为 `OPENING_EXISTS`。 |
| execute | `dispute`（事实） | `entity`, `observed_at`, `reason`, `observation`。迟到见证留存为异议，`usable=false`，实位继续由当前可信证据决定。 |

### 机务 `mechanical`

| 入口 | 操作 | `data` 与状态 |
|---|---|---|
| register | `configure`（事实） | `low`（0）、`high`、`nodes`（`[角度,残余矩]` 列表）、`leaf_mass`、`counterweight`、`friction`、`brake`、`motors`（`up/down` 各含 `torque/power`）。 |
| execute | `order` | `id`, `target`。单一未完业务单。 |
| execute | `plan`, `resume` | `id`, `segment`, `direction`（`up/down`）、`from`, `to`, `start`, `end`。核定依赖当前能力版本、跨账门槛、覆盖表节点上的最大驱动力和通航证据。 |
| execute | `segment`（事实） | 上述分段键加 `energy`，`at` 等于 `end`。实际分录及平均功率入账，当前停驻及制动待见证。 |
| execute | `interrupt`（事实） | 分段及能耗字段加 `reason`。报已发生的故障或作废动作后的推进，保存实段、已耗能与最后观测，锁存新故障代次。 |
| execute | `stop`, `brake`（事实） | `generation`, `angle`，可带当前单 `id`。`stop` 见证停驻，`brake` 另记实抱及能力核对。保持力不足时实抱回执保留，结果提示 `BRAKE_CAPACITY`。到目标且有合格保持可结单。 |
| execute | `repair`（事实） | `generation`, `brake`，可选 `motors`。更新能力，清除旧实抱效力。 |
| execute | `locate`（事实） | `generation`, `angle`。当前故障本代定位，待维修和本代实抱后恢复。 |
| execute | `conflict`（事实） | `generation`, `reason`。当前角转未知，保留最后角和异议。 |
| execute | `maintenance` | `generation`。依据静止可信保持或闭合双销开启维护，限制新进。 |
| execute | `install`（事实） | `generation`, `nodes`, `leaf_mass`, `counterweight`。发布新表为候选（`balance_tables` 记 `status=candidate`，活动表保持 `active`），保留旧表与全部已入账分段，并按新表给出当前停驻角的保持预览。候选未核定前 `bridge_leaves.candidate` 指向新表、`takeover.status=pending`，旧计划的能力版本过期。 |
| execute | `plan`, `resume` | `id`, `segment`, `direction`（`up/down`）、`from`, `to`, `start`, `end`。存在候选表时先就本单下一段的实际起止角与方向做接管核定：内部校准节点上的驱动峰值（对应方向电机力矩）与当前停驻角的制动保持必须同时通过；通过后候选转 `active`、旧表转 `superseded`，计划显式引用 `table` 与 `table_version`。驱动越限为 `TAKEOVER_DRIVE_TORQUE`，保持不足为 `TAKEOVER_HOLDING`，需求值与能力值随拒绝结果留存，运动单不推进。 |
| execute | `revise` | `id`, `target`。改未完余段目标并保存旧目标。 |

残余矩按相邻节点精确插值。驱动需求为 `abs(R)+friction`，制动保持仅用 `abs(R)`。接管只从下一段开始，已入账分段及其 `table`/`table_version` 永不重算；分段实绩按签发计划的表版本复算扭矩与平均功率，运动单累计能耗跨换表连续。常见拒绝为 `DRIVE_TORQUE`、`MOTION_POWER`、`STALE_MOTION_PLAN`、`TAKEOVER_DRIVE_TORQUE`、`TAKEOVER_HOLDING`、`SEGMENT_DIRECTION`、`SEGMENT_OVERLAP`、`ANGLE_UNKNOWN`、`STALE_GENERATION` 和 `BRAKE_UNPROVEN`。

### 通航 `navigation`

| 入口 | 操作 | `data` 与状态 |
|---|---|---|
| register | `configure`（事实） | `nodes`（`[角度,净空]` 严格递增）、`min_width`, `max_width`, `margin`。 |
| register | `vessel`（事实） | `id`, `height`, `width`, `direction`（船的进入侧 `left/right`）。 |
| register | `water`（事实） | `id`, `start`, `end`, `offset`。更正带 `replaces` 和 `replaces_version`，引用区间的其余部分保留。 |
| execute | `apply` | `id`（申请号）、`vessel`, `priority`。查询队列按优先级降序、申请顺序、申请号排序。 |
| execute | `window` | `id`（申请号）、候选 `angle`、`start`, `end`。逐水位证据片段核定。 |
| execute | `enter`, `clear`（事实） | `id`（通行号）、`side`。按实际证据核验入侧，离开须从相对侧。 |
| execute | `cancel`, `expire` | `id`（申请或通行号）。仅处理未入请求，`expire` 须到期。 |
| execute | `exceptional_enter`（事实） | 新 `id`, `vessel`, `side`, `reason`。登记单船越界实占及隔离。 |
| execute | `conflict`（事实） | 在下船 `id`, `reason`。保留占用并隔离。 |
| execute | `inventory`（事实） | `inside`（观察到的在下通行号，确认空场时为 `null`）。盘点清除位置矛盾。 |

状态 `window` 表示已核未入，`inside` 表示实占，`clear` 表示实际清空，`cancelled/expired` 表示未入终止。在下船可附 `restricted`。常见拒绝为 `WATER_GAP`、`WATER_CONFLICT`、`CLEARANCE_LOW`、`CLEARANCE_WORSENS`、`WIDTH_OUTSIDE`、`WINDOW_INACTIVE`、`CHANNEL_OCCUPIED`、`WRONG_SIDE` 或 `CANNOT_CANCEL_PASS`。

### 道路 `road`

| 入口 | 操作 | `data` 与状态 |
|---|---|---|
| register | `configure`（事实） | `sections`（至少三个不重名的有序段）、`gap_limit`。 |
| execute | `vehicle`（事实） | `id`, `trip`（从 1 起）、`section`, `direction`（`forward/reverse`）、`action`（`enter/clear`）。状态 `section`、`transition`、`clear` 分别对应段内、过渡、整车离桥。 |
| execute | `pedestrian`（事实） | `id`, `visit`（从 1 起）、`action`（`enter/clear`）。 |
| execute | `exceptional_vehicle`（事实） | 车辆实作字段加 `reason`，`action=enter`。登记越界进入并封控。 |
| execute | `seal` | 空对象。立即封控，产生未落位侧的待办和新栏杆周期。 |
| execute | `barrier`, `exceptional_barrier`（事实） | `side`, `position`（`up/down`）、桥面 `generation`、栏杆 `cycle`。异常实绩加 `reason` 并重新封控。 |
| execute | `unlock` | 空对象。核验清桥后产生新桥面代次。 |
| execute | `pin`（事实） | `side`, `position`（`in/out`）、`generation`。双销分开登记。 |
| execute | `gap`（事实） | `side`, `gap`, `generation`。同代同侧复测用新 `action_no`。 |
| execute | `authorize` | 空对象。分别检验左右桥缝与销位，并核验机务、通航及清桥。 |
| execute | `raise` | 空对象。派发双侧抬栏待办。双侧本期合法实到位才开放。 |
| execute | `conflict`（事实） | 车辆 `id`, `reason`。锁存位置未知并封控。 |
| execute | `inventory`（事实） | `vehicles`, `pedestrians`（完整在桥清单），有矛盾时用 `positions` 对象见证相关车辆最后实段。 |

道路代次和栏杆周期见 `road_control/bridge`。常见拒绝为 `VEHICLE_SEQUENCE`、`SECTION_OCCUPIED`、`ROAD_CLOSED`、`ROAD_OCCUPIED_OR_UNKNOWN`、`PINS_NOT_IN`、`PINS_NOT_OUT`、`GAP_UNPROVEN`、`ROAD_TASK_PENDING` 和 `STALE_BARRIER_CYCLE`。`VERSION_CONFLICT`、`TIME_REGRESSION`、`REQUEST_CONFLICT`、`FACT_CONFLICT`、`RECEIPT_REUSED` 为共用并发、时序和去重结果。
