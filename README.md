# 报价工作表后端（Quotation Sheet Service）

采购团队共用的报价工作表后端。只提供 HTTP/JSON 接口，没有页面，也不做
Excel 导入导出。Python + FastAPI + SQLite，单文件数据库，重启后数据与
全部引用语义都保留。

## 核心语义

### 行身份与位置分离

- 每行在数据库里有一个自增的永久 `row_id`（身份），位置 `position` 只是它
  当前在存活行中的 1 基序号。
- 公式引用存的是 **`row_id`，不是行号**。所以移动行时不需要改写任何公式，
  引用自动跟随原来选中的那一行；读取接口会返回引用当前指向的行号。

### 求和范围的成员快照

- 创建求和项时，把当时选中的现存行身份合并成若干紧凑的行 ID 区间
  （`formula_sum_ranges`）。这是**精确**而非近似的成员表示：
  - 每个区间都由创建时选中的连续行身份合并而来，区间 `[lo, hi]` 内的每个
    ID 都是被选中的成员；
  - 行 ID 来自 `AUTOINCREMENT` 且永不复用，之后新插入的行 ID 必然大于所有
    已捕获区间的上界，因此新行即使插在范围中间的位置，也不可能落进旧区间。
- **之后新插入的行永远不属于旧范围**，即使它出现在范围中间的行号上。
- 移动成员行会让一个范围在当前布局上分裂成多段，读取接口逐段返回
  `from_row` / `to_row`，打开工作表的人能直接看到公式现在引用哪里。
- 删除成员行：行的墓碑标记保留、ID 仍在区间内，但它的单元格已不存在。
  求和**只去掉该行**（聚合只 JOIN 实际存在的单元格，删光时求和为 0），
  本身不产生 `#REF`。

### 单元格引用与删除

- 单元格引用指向被删除的行 → 永久 `#REF`。之后即使新行占用了同样的行号，
  引用也不会恢复（因为引用绑定的是旧 `row_id`）。
- 仍然存在但为空的单元格按 0 计算；之后填入整数或公式会立即参与计算。

### 错误与循环

- 公式可以形成循环。循环上的公式以及依赖它们的公式显示 `#CYCLE`，
  且 `#CYCLE` 优先于同一公式自身的 `#REF`。
- 其余公式沿依赖图传播所依赖的 `#REF`（例如求和范围内某个**存活**的成员
  公式自己是 `#REF`，求和结果也是 `#REF`）。
- 破除循环后按拓扑序照常求值。循环检测用迭代版 Tarjan 求强连通分量，
  长依赖链不会触发 Python 递归上限。

### 事务与并发

- 一次批处理（`/batch`）里的多个编辑在单个 `BEGIN IMMEDIATE` 事务内完成，
  后续步骤按前面步骤完成后的坐标解释。
- 任一步坐标或输入非法 → 整批回滚，修订号不变。
- `base_revision` 过期 → 返回 `409`，不写入。
- WAL 模式下，并发读取只能看到某一整批提交之前或之后的完整快照。

### 大规模 / 稀疏性能

- 单元格表只存非空单元格，十万行里绝大多数为空时存储与计算都不按行数膨胀。
- 范围依赖**不逐格展开记录**：一个跨十万行的求和只存几行紧凑区间，
  无论覆盖多少行。
- 整数范围聚合是一条带索引的 SQLite 区间 JOIN，只触碰实际存在的单元格，
  长段空白不会被逐行探查；公式成员通过稀疏索引二分定位。
- 自动化验证里有十万行、稀疏写入、两个近全列汇总的性能用例与并发用例。

## 报价草稿（可预览、可合并）

采购员可以从一张正式报价表建立**草稿**，在独立视图里填写、清空、改公式、
插入空行，提交审核时由服务与正式表三方合并。草稿是完整的私有工作表，
正式表接口与采购计划都看不到它；只有发布成功后，改动才进入正式表。

### 核心语义

- **创建**：草稿从正式表某一修订复制。复制集合包含全部可见行，以及被
  任意公式单元格引用或求和区间捕获的行身份；这样草稿里的每条公式引用都
  仍指向同一条原行，之后在草稿里移动、删除、插入都不会改变引用目标。
- **独立编辑**：草稿有自己的 `draft_sheet_id`，编辑复用与正式表完全相同的
  批处理语义（`insert_rows` / `delete_rows` / `move_rows` / `set_integer` /
  `clear_cell` / `set_formula`），读取接口返回布局、公式引用与计算结果。
  正式表读写接口、采购计划接口都拒绝草稿表 id（视作 `404`）。
- **行身份对照**：正式表未删除的原行按永久 `row_id` 对照，即使正式表后来
  移动了位置也仍是同一行。
- **三方比较**：起点快照（建草稿时的内容，按草稿身份空间保存）、草稿当前
  内容、正式表当前内容。一个单元格的“内容”按空白 / 整数 / 公式原意比较：
  公式的项顺序、项类型、常量、引用列、实际选中的行身份（单元格引用与求和
  区间）都参与比较。
  - 草稿改回起点的内容，视为本次没改；
  - 只有草稿改了（正式表仍等于起点）→ 采用草稿；
  - 两边改成相同内容 → 无冲突；
  - 两边改成不同内容 → 单元格冲突，发布时逐项选择保留哪边。
- **行删除**：草稿有净修改的原行若已从正式表删除，报行冲突；草稿删除了
  正式表仍存在的原行，同样报行冲突。两者都不能强制发布。
- **插入位置**：草稿新增行必须落在其草稿起点里夹住它的两条原行之间。
  按草稿中的相对顺序成组插入；若这两条原行在正式表已不再相邻、或首/尾
  边界已变化、或起点为空表而正式表已非空，报插入冲突，不能强制发布。
  同一起点空档若在草稿中被拆成多组，按其草稿顺序依次插入。
- **发布**：在同一个 `BEGIN IMMEDIATE` 事务里写入正式表、逐行重算并根据
  本次发布带出的公式重建引用；草稿新增行获得新的永久行身份，草稿公式中
  对“本次一起发布的新行”的引用指向这些新身份。正式表原有公式的求和区间
  是创建时捕获的行身份，不会因为插入新行而扩大。
- **发布后**：正式表布局与重算结果在响应中同时返回（`layout` /
  `recalculated`）；报价行身份不变，已有采购计划继续按原 `row_id` 使用。
  已发布草稿只读，重复发布会因草稿状态返回冲突；草稿与发布快照重启后可查。

### 一致性

发布请求必须与刚审核过的两个修订一致：`base_revision`（正式表）与
`draft_revision`（草稿）。任一变动、存在未解决的结构性冲突、或选择与本次
冲突不匹配，都返回 `409` 且不改正式表。请求内每个冲突单元格都必须给出
明确的 `official` / `draft` 选择；多给、漏给或指向非冲突单元格都返回 `409`。

## 验收核准与付款（仓库 / 财务）

已确认采购单是验收与发票核准的唯一依据。金额仍全部是**整数分**，只登记与
核对，不接银行。仓库与财务共用同一写锁和 `BEGIN IMMEDIATE` 事务，因此并发
操作等价于某个串行顺序，重启后从同一 SQLite 文件继续。

### 核心概念

- **订单明细标识**：每次确认下单的每条明细（`purchase_order_items` 行）都
  有永久 `item_id`（该表自增主键）。后续验收、退货、发票、付款都引用它。
  旧订单的明细行本来就带这个 id，**无需回填**即可被新接口引用。
  `GET /purchase-orders/{id}`、计划查询的 `orders[].items[].item_id` 都会返回。
- **确认金额不变**：验收/发票以上述表里记录的确认金额为准，从不读取工作表。
  因此计划后来取消、科目变更、报价行删除，都不影响已确认明细的资格与
  原有预算记账。
- **验收单**：一次请求为**一条订单明细**登记一张验收单，金额为正。同一明细
  的验收净额（验收合计 − 退货合计）不得超过确认金额。
- **退货**：对**指定验收单**分次登记正金额退货。该验收单净额（原额 − 累计
  退货）不得为负。退货释放的订单额度可以重新验收，但新验收单不会自动成为
  旧发票的凭据（见下）。
- **发票核准**：按订单和唯一票号整张提交；每条发票明细给出**不同的**订单
  明细、正金额和可为它作凭据的验收单清单。清单内每张验收单必须属于该明细，
  金额可由多张验收单分摊。清单在该发票明细核准后固定，新验收单不会补入。
- **共享覆盖**：同一订单所有“已核准未付款”的发票明细必须能同时足额分摊。
  核准新发票或登记退货后，只要仍能同时足额覆盖就允许操作，原先未付款的分摊
  可以整体改派；若不足，**整次拒绝**、不留部分变更。
- **撤销**：可撤销未付款的发票以释放覆盖额度；已付款发票不能撤销。
- **付款**：整张发票一次付清。服务记录每条明细实际使用的验收单与金额，
  并把它们固定为不可释放。已付款的归属固定：退货不能动用任何一张验收单上
  **已经用于付款**的金额，即使同一明细还有其他空闲验收单。
  同一发票重复登记付款直接返回原付款结果（不重复占用额度）。
- **查询**：可查各验收单原额 / 累计退货 / 净额 / 已付款 / 可用，
  可查订单的发票状态（`approved` / `paid` / `voided`）与已付款分摊凭据。
- **拒绝**：跨订单或跨明细的引用、未知标识、无效金额均拒绝；一张发票只要
  有一条明细无法核准或付款，其他明细也不生效（整单原子）。

### HTTP 接口

以下接口中的 `{order_id}` 均为**确认下单**（`POST /purchase-plans/{id}/orders`）
返回的 `id`。

#### 查询订单明细标识

```http
GET /purchase-orders/{order_id}
GET /purchase-orders/{order_id}/audit?after_id=&limit=
```

返回订单的 `items[]`，每项含 `item_id`、`confirmed_cents`、`accepted_cents`、
`returned_cents`、`net_cents`、`remaining_to_receive_cents`。旧订单同样适用。

#### 登记验收单

```http
POST /purchase-orders/{order_id}/receipts
{"item_id": 3, "amount_cents": 6000, "receipt_no": "RCV-001"}
```

`receipt_no` 可省略（按 `RCV-00001` 依次分配），同一订单内唯一，重复返回
`409`。超出该明细确认净额 → `409`。

返回该验收单：`id`、`receipt_no`、`item_id`、`original_cents`、
`returned_cents`、`net_cents`、`paid_cents`、`available_cents`。

```http
GET /purchase-orders/{order_id}/receipts
GET /purchase-orders/{order_id}/receipts/{receipt_id}
```

返回 `receipts[]`（每张验收单的原额、累计退货、净额、已付款、可用）
与 `items[]`（每条明细的确认 / 验收 / 退货 / 净额 / 待验收）。

#### 登记退货

```http
POST /purchase-orders/{order_id}/receipts/{receipt_id}/returns
{"amount_cents": 2000, "return_no": "RTN-001"}
```

金额为正，只登记到指定验收单。该验收单净额不得为负，且不得动用已用于付款
的金额 → 否则 `409`。若退货会使任一未付款发票不再足额覆盖，整次 `409`
回滚。

#### 核准整张发票

```http
POST /purchase-orders/{order_id}/invoices
{
  "invoice_no": "INV-2026-12-01",
  "lines": [
    {"item_id": 3, "amount_cents": 6000, "receipt_ids": [1, 2]},
    {"item_id": 4, "amount_cents": 4000, "receipt_ids": [3]}
  ]
}
```

- `invoice_no` 在同一订单内不得重复（`409`）。
- 每条明细必须是本订单的不同明细；`receipt_ids` 内每张验收单必须属于该明细
  且为验收单（退货单不可作凭据），跨订单 / 跨明细 → `422`。
- 整张发票要么全部核准、要么全部不生效。

返回 `status`、`total_cents`、`lines[]`（含 `receipt_ids` 与当前
`allocations`）。

```http
GET /purchase-orders/{order_id}/invoices
GET /purchase-orders/{order_id}/invoices/{invoice_id}
```

`invoices` 列表附带 `summary`（已核准未付、已付、已撤销金额汇总）。

#### 撤销未付款发票

```http
POST /purchase-orders/{order_id}/invoices/{invoice_id}/void
```

释放其覆盖额度；已付款 → `409`，已撤销再次撤销 → `409`。

#### 登记付款（整张发票一次付清）

```http
POST /purchase-orders/{order_id}/invoices/{invoice_id}/payments
{"request_id": "PAY-2026-12-01-1"}
```

付款前会整体求解同一订单所有未付款发票的覆盖，确保付完这张后其余仍足额
覆盖。返回每条明细实际使用的验收单 `allocations[]`。已付款发票再次登记
付款返回原结果；`request_id` 在同订单内不得被另一张发票占用。

### 错误码

| 场景 | 状态码 |
| --- | --- |
| 未知订单 / 明细 / 验收单 / 发票 | `404` |
| 跨订单 / 跨明细引用、退货单当验收单、金额非正或结构非法 | `422` |
| 验收净额超确认金额、验收单净额将为负、动用了已付款金额 | `409` |
| 票号重复、覆盖不足 / 会让未付款发票失去覆盖、重复撤销或撤销已付款 | `409` |
| 付款请求号被其他发票占用、付款已撤销发票 | `409` |

### 数据表

| 表 | 作用 |
| --- | --- |
| `purchase_order_items` | 确认明细；其 `id` 即永久 `item_id`，也是确认金额基准 |
| `receipt_documents` / `receipt_entries` | 验收与退货单据；退货记录其来源验收单 |
| `invoice_documents` / `invoice_lines` | 按订单 + 票号的整张发票与明细 |
| `invoice_line_receipts` | 每条发票明细固定的可用验收单清单 |
| `invoice_line_allocations` | 分摊：`approved`（未付款，可改派）与 `paid`（已固定） |
| `settlement_audit` | 追加式验收 / 退货 / 核准 / 撤销 / 付款日志 |

## 本地运行

需要 Python 3.11+。

```bash
# 1) 安装依赖（如系统是 PEP 668 受管环境，可加 --break-system-packages，
#    或自行创建虚拟环境）
python3 -m pip install -r requirements.txt

# 2) 启动（默认在当前目录创建 quote_sheet.db）
python3 run.py
# 或
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

数据库路径可用环境变量覆盖：

```bash
QUOTE_DB_PATH=/data/quote.db python3 run.py
```

服务起来后：

- 健康检查：`GET /health`
- 交互式文档：`http://127.0.0.1:8000/docs`（OpenAPI / Swagger UI）

## 自动化验证

```bash
python3 -m pytest -q
```

测试覆盖：基础读写与清空、整数/单元格/求和公式、空白按零、引用跟随移动、
求和分裂与新行排除、删除永久 `#REF`、删光求和为零、`#REF` 传播、
循环检测与 `#CYCLE` 优先、破除循环、整批回滚、过期修订、移动重排、
重启持久化、十万行稀疏性能与并发快照一致性；以及采购计划的建立/部分下单/
幂等重试/刷新/换科目/取消、共享额度原子性、报价变更校验、并发与重启续跑。
草稿相关测试（`tests/test_drafts.py`）覆盖草稿隔离与私有编辑、布局/公式/值
查询、三方合并（含移动后按行身份对照、改回起点、同值合流）、逐单元格冲突
解决与不匹配选择、行删除与插入空档冲突、空表插入、发布公式引用与原有公式
不扩大、采购计划续用行身份、发布回滚与重启持久化。
结算测试（`tests/test_settlement.py`）覆盖：旧订单明细标识可用、验收净额上限、
分次退货不越界、退货释放额度可重验收、跨订单/跨明细与非法金额拒绝、发票
多验收单分摊、票号唯一、未付款改派与整单原子、撤销、退货与已付款固定、
付款幂等与整单付清、并发验收/核准、重启续跑与审计。

## HTTP 接口

### 创建工作表

`POST /sheets`

```json
{ "columns": ["price", "qty", "total"], "blank_rows": 10 }
```

返回 `id`、`columns`、`revision`（初始为 1）、`row_count`。列名固定且唯一。

### 查询元数据

`GET /sheets/{sheet_id}` → 当前修订号、行数、列名。

### 提交一批编辑

`POST /sheets/{sheet_id}/batch`

```json
{
  "base_revision": 3,
  "edits": [
    { "op": "insert_rows", "position": 2, "count": 1 },
    { "op": "set_integer", "row": 2, "column": "price", "value": 55 },
    { "op": "set_formula", "row": 6, "column": "total",
      "formula": { "terms": [
        { "type": "integer", "value": 5 },
        { "type": "cell", "column": "price", "row": 1 },
        { "type": "sum", "column": "price", "from_row": 1, "to_row": 4 }
      ] } },
    { "op": "clear_cell", "row": 3, "column": "qty" },
    { "op": "move_rows", "from_row": 1, "to_row": 2, "position": 4 },
    { "op": "delete_rows", "from_row": 5, "to_row": 6 }
  ]
}
```

编辑类型：

| op | 字段 | 含义 |
| --- | --- | --- |
| `insert_rows` | `position`, `count` | 在 position 处插入 count 个空行 |
| `delete_rows` | `from_row`, `to_row` | 删除连续行（含两端） |
| `move_rows` | `from_row`, `to_row`, `position` | 把连续块移动；position 按移动前布局解释，块落到原第 position 行之后，`position=行数` 表示移到末尾 |
| `set_integer` | `row`, `column`, `value` | 写 64 位整数 |
| `clear_cell` | `row`, `column` | 清空单元格 |
| `set_formula` | `row`, `column`, `formula` | 写公式（替换原内容） |

公式项（`terms` 至少一项，按顺序相加）：

- `{"type":"integer","value":<int>}`
- `{"type":"cell","column":"<列名>","row":<行号>}`
- `{"type":"sum","column":"<列名>","from_row":<n>,"to_row":<m>}`

成功返回更新后的元数据（修订号 +1）。非法输入返回 `422`，过期修订返回
`409`，未知工作表返回 `404`。

### 读取单元格

两种等价方式：

```bash
GET /sheets/{id}/cells?column=price&from_row=1&to_row=20
POST /sheets/{id}/cells/query
# body: {"column": "price", "from_row": 1, "to_row": 20}
# column 省略则返回所有列
```

每个单元格返回原始输入 `raw`、计算结果 `value`、错误 `error`。
空单元格：`{"raw": null, "value": 0, "error": null}`。

公式单元格的 `raw.formula.terms` 会展开每个引用项在**当前布局**下的位置：

- 单元格引用：`references.current_row`（当前行号）、`references.deleted`
  （是否已删除）、`references.row_id`（永久身份）。
- 求和：`segments`（当前布局上的连续段列表）与 `deleted_member_rows`
  （已删除成员计数）。

## 数据模型

| 表 | 作用 |
| --- | --- |
| `sheets` | 工作表、列名 JSON、修订号 |
| `sheet_rows` | 行身份 `id`、`position`、墓碑标记 `deleted`（删除不物理移除） |
| `cells` | 仅非空单元格；整数或公式结果（值 / `#REF` / `#CYCLE`） |
| `formulas` / `formula_terms` | 公式及各项（整数 / 单元格 / 求和），引用存 `row_id` |
| `formula_sum_ranges` | 求和项的紧凑行 ID 区间，精确表示捕获的成员集合 |
| `sheets.kind` | `official`（共享报价）/ `draft`（草稿私有工作表） |

## 采购计划（预算预占与分批下单）

采购员在工作表上选定供应商/报价后，先用报价金额为各行预占预算科目的额度，
再分几次把预占转为已下单的支出。金额一律是**整数分**（字段名以 `_cents`
结尾）。所有金额计算在 SQLite 内完成，只做确认与记录，不接外部系统。

### 核心概念

- **预算科目**：有固定额度 `limit_cents`，由所有计划共享。恒等式（每次写入
  后都成立）：`已下单 + 活跃预占 <= 额度`。
- **计划**：绑定一份工作表、一个修订号和金额列，选择若干行。每行用永久
  `row_id` 标识（不是行号），分配一个科目，并**只能选一次**。
- **行预占**：建立或刷新时读取金额列在指定修订上的**计算结果**。只有正整数
  才能作为拟采购总额；空白、0、负数、`#REF`/`#CYCLE` 都无效。
- **下单确认**：一次可为一行或多行确认部分金额。每行金额必须为正且不超过该行
  剩余预占；确认后等额从预占转为该科目的已下单金额，支出归属确认时所在科目。
- **刷新**：按当前工作表整份重算。仍存在的原选中行，新预占 =
  `当前拟采购总额 - 该行累计已下单`（正差额，否则 0）；被删除的行释放剩余预占，
  之后插入的行（新身份）不会接替它；已下单记录及科目归属不变。
  仍存在但没有有效金额的行会让整次刷新失败并保留原计划。
- **取消**：一次释放本计划全部未下单预占，已下单支出继续占用预算。

### 事务、并发与重启

- 每个写操作在 `BEGIN IMMEDIATE` 中先完成全部校验、再统一写入；任何冲突都会
  回滚，不留部分变更。
- 工作表批处理提交时，数据库触发器在同一事务里推进跟踪该表的所有活跃计划的
  `revision`，因此报价编辑与计划写入共用同一写序，结果等价于某个串行顺序。
- 所有余额都实时从行预占表与下单明细表推导，没有进程内计数；重启后直接
  继续。幂等记录持久化在 `purchase_orders`，重启后仍可重放。

### HTTP 接口

#### 预算科目

```http
POST /budget-accounts
{"code": "RAW-MAT", "name": "原材料", "limit_cents": 5000000}
```

返回 `id`、`code`、`name`、`limit_cents`、`reserved_cents`、
`committed_cents`、`available_cents`。`code` 唯一，重复返回 `409`。

- `GET /budget-accounts`：列出全部科目及其实时余额。
- `GET /budget-accounts/{id}`：单个科目余额。

#### 建立计划

```http
POST /purchase-plans
{
  "sheet_id": 1,
  "base_revision": 7,
  "amount_column": "total",
  "lines": [
    {"row": 2, "account_id": 1},
    {"row": 5, "account_id": 2}
  ]
}
```

- `base_revision` 必须是工作表当前修订；过期返回 `409`。
- 行号按该修订的布局解释；同一行重复提交返回 `422`。
- 金额列在选定行上必须是正整数（含公式结果），否则 `422`。
- 任一所选科目额度不足（`已下单 + 预占 + 本次` 超限）→ 整份计划 `409`，
  不产生任何预占。

返回完整计划（见“查询”），`status` 为 `active`，`revision` 从 1 开始。

#### 分批确认下单

```http
POST /purchase-plans/{plan_id}/orders
{
  "request_id": "po-2026-11-30-01",
  "items": [
    {"row": 2, "amount_cents": 120000},
    {"row_id": 57, "amount_cents": 30000}
  ]
}
```

- 每项用 `row`（当前行号）或 `row_id`（永久身份）二选一，不能都给。
- 同一请求内每行只能下一次；每行金额为正且不超过该行剩余预占。
- 确认前逐条校验：原始报价行仍在（同一 `row_id`），当前金额列计算结果仍等于
  该行最近一次预占所依据的总额。仅调整布局、编辑无关报价不影响下单；
  报价变动需先刷新，否则 `409`。
- `request_id` 在计划内唯一。成功后再以**同号同内容**重试，直接返回原确认
  结果（不再扣预占），即使期间报价、科目或计划状态已变化；同号不同内容
  返回 `409`。
- 整单原子：任一明细非法，全部不写。

成功返回：`id`、`plan_id`、`plan_revision`、`request_id`、`total_cents`、
`created_at`、`items[]`（`line_id`、`row_id`、`account_id`、`amount_cents`）。

#### 刷新

```http
POST /purchase-plans/{plan_id}/refresh
{"base_revision": 9, "revision": 3}
```

两者都可省略：`base_revision` 省略时按当前工作表；`revision` 是计划级乐观
并发令牌，不匹配返回 `409`。整份计划的余额按**改动后**整体判断，同一次刷新中
释放的额度可立即复用；任一行失效或超限则整次失败，计划保持原样。

#### 更换科目

```http
POST /purchase-plans/{plan_id}/reassign
{"lines": [{"row_id": 57, "account_id": 3}]}
```

只迁移剩余预占；已下单支出仍归原科目。新科目余额不足时整次失败。

#### 取消

```http
POST /purchase-plans/{plan_id}/cancel
{"revision": 4}
```

释放全部剩余预占，`status` 变为 `cancelled`；已下单金额不变。取消后的计划
不能再下单、刷新或换科目。

#### 查询

- `GET /purchase-plans`：`?sheet_id=`、`?status=` 过滤，返回计划摘要。
- `GET /purchase-plans/{plan_id}`：计划详情：
  - `revision`、`status`、`reserved_cents`、`committed_cents`；
  - `lines[]`：`row_id`、`current_row`（当前行号）、`row_exists`、
    `orphaned`、`account_id`、`quote_revision`（金额读取时的修订）、
    `quoted_total_cents`（预占依据）、`current_total_cents`（当前计算值）、
    `quote_current`（当前是否仍可下单）、`reserved_cents`、`ordered_cents`；
  - `orders[]`：每次确认的 `request_id`、金额与明细；
  - `accounts[]`：本计划涉及科目的额度、预占、已下单、可用。
- `GET /purchase-plans/{plan_id}/orders`：仅下单记录。
- `GET /purchase-plans/{plan_id}/audit`：追加式审计日志
  （`?after_id=&limit=`），可用于对账与故障排查。

行被删除后，刷新会释放其余预占并把该行标记为 `orphaned`（保留身份与下单
历史）；被删除后即使行号被新行占用也不会恢复。

### 草稿 HTTP 接口

#### 建立草稿

```http
POST /sheets/{sheet_id}/drafts
{"base_revision": 7}
```

`base_revision` 必须是正式表当前修订（省略时取当前修订）。返回
`id`、`sheet_id`、`draft_sheet_id`、`base_revision`、`draft_revision`、
`official_revision`、`status`、`row_count`、`columns`。

#### 编辑 / 查询草稿

```http
POST /drafts/{draft_id}/batch
{"base_revision": 1, "edits": [ ...与 /sheets/{sheet_id}/batch 相同的编辑... ]}
```

- `GET /drafts/{draft_id}`：草稿元数据。
- `GET /drafts?sheet_id=&status=`：列出草稿。
- `GET /drafts/{draft_id}/layout`：布局，每行含 `row`（草稿行号）、
  `draft_row_id`、`origin_row_id`（复制自哪条正式表行，插入行为 `null`）、
  `inserted`。
- `GET /drafts/{draft_id}/cells?column=&from_row=&to_row=`（或
  `POST /drafts/{draft_id}/cells/query`）：与正式表读取接口相同的
  `raw` / `value` / `error` 结构，公式引用给出当前草稿行号。

#### 预览合并

```http
GET /drafts/{draft_id}/preview
```

```json
{
  "draft_id": 1,
  "official_revision": 9,
  "draft_revision": 3,
  "can_publish": true,
  "requires_resolution": [{"row_id": 4, "column": "price"}],
  "changes": {
    "cells": [
      {"row_id": 2, "column": "price", "source": "draft",
       "before": {"kind": "integer", "value": 10},
       "after": {"kind": "integer", "value": 12}}
    ],
    "inserts": [
      {"slot": 1, "gap": {"after_row_id": 1, "before_row_id": 2},
       "rows": [{"draft_row_id": 9,
                 "cells": [{"column": "price",
                            "content": {"kind": "integer", "value": 5}}]}]}
    ]
  },
  "conflicts": {
    "cells": [{"row_id": 4, "column": "price",
               "base": {"kind": "integer", "value": 1},
               "official": {"kind": "integer", "value": 2},
               "draft": {"kind": "integer", "value": 3}}],
    "rows": [{"kind": "official_deleted_modified_row", "row_id": 3,
              "columns": ["price"]}],
    "insertions": [{"kind": "insertion", "draft_row_ids": [10],
                    "gap": {"after_row_id": 1, "before_row_id": 2},
                    "reason": "anchors_no_longer_adjacent"}]
  }
}
```

`changes.cells` 是将采用的单元格变更；`changes.inserts` 是将插入的成组
空档与单元格；`conflicts.cells` 是需要审核者逐项选择的单元格；
`conflicts.rows` / `conflicts.insertions` 是不能强制发布的结构性冲突。
单元格内容统一用 `{"kind": "integer", "value": n}`、
`{"kind": "formula", "terms": [...]}` 或 `null`（空白）表示。

#### 发布

```http
POST /drafts/{draft_id}/publish
{
  "base_revision": 9,
  "draft_revision": 3,
  "resolutions": [
    {"row_id": 4, "column": "price", "choice": "draft"},
    {"row_id": 6, "column": "price", "choice": "official"}
  ]
}
```

成功返回：`official_revision`（发布后的新修订）、`applied.cells` /
`applied.inserts` / `applied.resolutions`、`layout`（发布后正式表的完整
布局）、`recalculated`（本次涉及单元格的重算值与错误）、`published_at`。

| 场景 | 状态码 |
| --- | --- |
| 未知草稿 / 草稿表被当正式表访问 | `404` |
| 正式表或草稿修订不是审核时的修订 | `409` |
| 行删除 / 插入位置冲突（不可强制） | `409` |
| 未解决的单元格冲突、或选择与冲突不匹配 | `409` |
| 已发布草稿再次发布或编辑 | `409` |
| 草稿批处理坐标 / 输入非法，或合并后公式溢出 64 位 | `422` |

冲突响应带结构化 `conflict` 字段（`rows` / `insertions` / `unresolved` /
`cell`），便于审核界面定位具体单元格或空档。

`GET /drafts/{draft_id}/published` 返回发布快照（布局、已应用变更、重算
结果），重启后仍可查询。

### 错误码

| 场景 | 状态码 |
| --- | --- |
| 未知计划/科目/工作表 | `404` |
| 工作表 `base_revision` 或计划 `revision` 过期 | `409` |
| 科目额度不足 | `409` |
| 行不属于计划 / 行不存在 / 金额非正 / 结构非法 | `422` |
| 报价已变、行已删除、超出剩余预占、计划非活跃或已取消 | `409` |
| `request_id` 重复但内容不同 | `409` |
| 刷新时仍存在的行金额无效 | `422` |

### 数据表

| 表 | 作用 |
| --- | --- |
| `budget_accounts` | 预算科目与固定额度 |
| `purchase_plans` / `purchase_plan_lines` | 计划与行预占（行按 `row_id` 标识，`orphaned` 标记历史行） |
| `purchase_orders` / `purchase_order_items` | 确认记录、幂等请求号与内容哈希、支出的科目归属 |
| `purchase_audit` | 追加式事件日志 |
| `quote_drafts` | 草稿元数据：来源表、草稿表、起点修订、状态、发布结果快照 |
| `quote_draft_rows` | 草稿行身份 → 正式表原行身份的对照 |
| `quote_draft_base_cells` | 起点单元格快照（语义内容，按草稿身份空间） |

草稿的私有工作表复用 `sheets` / `sheet_rows` / `cells` / `formulas*`，
通过 `sheets.kind='draft'` 与正式表区分；`quote_drafts.draft_sheet_id`
指向它。