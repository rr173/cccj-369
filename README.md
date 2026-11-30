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
重启持久化、十万行稀疏性能与并发快照一致性。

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
