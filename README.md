# 绣花断线补绣台（Tajima DST 补绣工作站）

绣花机断线重启、绣框回到原点后，绣工只记得停机前的**落针数**。把 Tajima DST
平绣花样上传到本网页、填入落针数，即可看到**下一针在原花样里的针号与色段号**，
并下载一份可直接上机的**补绣 DST**：机台从原点抬针移动到接针处，第一针的起点、
落点与后续针迹都与原样逐字节一致；恰好绣完一色时，从下一针所属色段开绣，
后面的换色仍在原处停机。

若再次断线，只需凭**上一轮下载的补绣文件 + 本轮落针数**，换到一台没有原档、
没有历史记录的补绣台，也能按原花样的针号和色段继续续绣（可无限链式进行）。
随仓库附带含跳针与换色的演示花样，以及两份“针步记录截断”副本；遇到截断时
网页明确指出位置、当次不提供补绣件下载，随后仍可正常处理完好花样。

服务通过 **Docker Compose** 一键启动；后端与前端均只使用 Python / 浏览器原生
能力，**运行时零第三方依赖**。

---

## 1. 快速开始

### 方式 A：Docker Compose（推荐，对应题目要求）

```bash
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000
```

`docker-compose.yml` 会构建 `Dockerfile`（基于 `python:3.11-slim`，无需 pip
安装依赖），把容器 8000 端口映射到宿主机 8000，并带健康检查与自动重启。
若宿主机 8000 被占用，把 `docker-compose.yml` 中的 `"8000:8000"` 改成
`"18000:8000"` 后访问 `http://localhost:18000`。

### 方式 B：本机直接运行（仅需 Python 3.9+ 标准库）

```bash
cd /workspace
./run.sh                       # 等价于 python3 -m app.server
# 或自定义：
HOST=127.0.0.1 PORT=8010 python3 -m app.server
```

### 验证

```bash
# 单元 + HTTP 测试（29 个用例）
python3 -m unittest discover -s tests -v

# 启动服务后，跑完整业务剧情（35 项断言：首轮补绣 / 截断 / 二次链式续绣 / 网页）
python3 scripts/verify_scenario.py http://127.0.0.1:8000

# （可选，开发期）用真实 pyembroidery 交叉校验位编码与样例坐标
PYEMB_DIR=/tmp/dst-oracle/pe python3 scripts/crosscheck_oracle.py
```

重新生成随附样例（确定性产物）：

```bash
python3 scripts/build_samples.py
```

---

## 2. 网页使用流程

1. 打开 `http://localhost:8000`，在左侧「上传花样」拖入或选择 `.dst`
   （也可直接点「随附样例」里的 `demo_flat.dst`）。
2. 在「停机前落针数」填入**已经完成的落针条数 K**；可点样例预设胶囊
   （如「色段 1 恰好绣完（已落 28 针）」）。输入变化会自动重新分析。
3. 右侧「接针方案」显示：
   - **下一针 · 原花样针号**（K+1；对补绣文件则加上其头部基准）；
   - **所属色段号**（按换色指令划分，编号映射回原花样）；
   - 本次补绣落针数、接针起点 / 下一针落点（mm）、定位跳针条数、保留换色数；
   - SVG 针迹预览：每色段一种颜色、跳针灰色虚线、换色菱形、橙色虚线为原点
     抬针定位路径、红圈为下一针落点，并有「接针起点」高亮；
   - 色段明细表（原花样段号 / 本文件段号 / 原针号范围 / 针数 / 段末换色）。
4. 点「下载补绣 DST」得到 `补绣_<原档名>_第<针号>针_色段<段号>.dst`，
   拷到绣花机 / 补绣台即可。
5. **二次断线**：点结果区「把刚下载的补绣件载入本台，演练二次断线」（或重新
   上传该补绣 DST），把落针数改成**本轮**已完成条数，重复 3–4 步。

上传截断副本（如 `samples/demo_flat_trunc_mid.dst`）时，结果区变为红色截断
面板，给出字节偏移（十进制 + 十六进制）、记录序号、残缺字节数与截断类型；
下载按钮不可用。服务无状态，立刻再传完好花样即可正常处理。

---

## 3. 关键业务口径与实现原理

### 3.1 DST 记录与「落针数」

- DST = 512 字节文本头部 + 从偏移 512 开始的若干 **3 字节记录**。
- 每条记录用权重 `81/27/9/3/1` 的平衡三进制位表编码 X/Y 位移（单位
  **0.1 mm**，单条每轴 ±121）。位映射与 pyembroidery 的
  `DstReader/DstWriter` 逐位一致（已用真实 pyembroidery 交叉验证 81 针坐标、
  跳针 / 换色计数以及 5103 组编码往返）。
- 第三字节命令掩码：`(b2&0xF3)==0xF3` 结束（`00 00 F3`）；
  `(b2&0xC3)==0xC3` 换色（`00 00 C3`）；`(b2&0x83)==0x83` 抬针跳针；
  其余为普通落针。
- **落针数 K** 只统计普通落针记录（一次 needle drop）；跳针（抬针移动）、
  换色、结束指令均不计数。K 是“停机前已经完成的落针条数”，因此下一针是
  该文件针序列的第 `K+1` 针（0-based 下标 K）。

### 3.2 补绣件如何保证“第一针起点、落点与原样一致”

设原文件针序列为 `S[0..T-1]`，停机前完成 K 针，目标针为 `S[K]`，其记录
`r` 在记录区中的下标为 `rs`。

1. 计算 `r` 执行前的累计坐标 `J`（即原花样中这一针的**起点**）；
2. 补绣件开头写入若干条**抬针跳针记录**，从原点 `(0,0)` 移动到 `J`
   （距离超过 ±121 时自动拆成多条首尾相接的跳针；针始终抬起，不产生落针）；
3. 然后**原样逐字节复制** `r` 及其后到结束标记 `0xF3` 的全部记录。
   因为目标针的 3 字节记录没有任何改动，它的位移、起点 `J` 与落点
   `J + Δr` 与原花样完全相同；其后的跳针、针迹、换色记录也全部原样保留，
   所以“后续针迹一致、后面的换色仍在原处停机”由字节级复制天然保证。
4. 当 K 正好是某色段最后一针时，`S[K]` 就是下一色段的第一针；它前面那条
   换色记录属于被跳过的前缀，不会出现在补绣件开头（避免上机即要求换色 /
   停机），而该色段之后的换色记录仍在复制后缀中。

### 3.3 无原档补绣台的链式续绣：GSB 溯源头部

补绣件是“原花样从断点开始的连续后缀”，其针号与色段映射严格连续。我们在
补绣件的 512 字节头部写入自定义 ASCII 字段（Tajima 机器会忽略不认识的头部
行，针步区仍从 512 开始，文件仍是合法 DST）：

| 字段 | 含义 |
| --- | --- |
| `GSB-KIND:repair` | 标记这是本系统生成的补绣件 |
| `GSB-BASE-NEEDLE:<B>` | 补绣件第 1 针在**原花样**中的 1-based 针号 |
| `GSB-BASE-SEGMENT:<S>` | 补绣件第 1 针所属色段在原花样中的 1-based 段号 |
| `GSB-ORIG-NEEDLES:<T>` | 原花样总落针数 |
| `GSB-ORIG-SEGMENTS:<C>` | 原花样色段总数 |
| `GSB-CUT:<K>` / `GSB-SRC:<name>` | 首轮断点与来源文件名（便于追溯） |

链式规则（对任意一份上传文件，设其基准为 `(B,S)`）：

- 上传文件内已完成 K 个落针 → 下一针的原花样针号 = `B + K`；
- 下一针的原花样色段 = `S +（该针在本文件内的色段号 − 1）`
  （补绣件内部保留了全部后续换色指令，段号可直接走查得到）；
- 新补绣件的 `GSB-BASE-*` 就写成这个 `(B+K, 原段号)`。

于是第二台补绣台**只需要补绣文件本身**，不需要原 DST、数据库或任何历史；
该过程可反复迭代（测试覆盖了三轮链式）。服务端本身完全无状态：不写盘、
不建库、不保留上传内容，每个请求独立处理。

### 3.4 截断检测与位置报告

解析器严格按 3 字节记录走查，并区分三类问题：

- 头部不足 512 字节 → `kind=header`，位置为文件实际长度；
- 尾部剩 1–2 字节（残缺记录）→ `kind=partial_record`，报告残缺记录起始
  字节偏移、记录序号与实际读到的字节数；
- 全部是完整记录但未遇到 `0xF3` 结束标记 → `kind=missing_end`，报告 EOF
  偏移与下一条记录序号。

截断时 `/api/analyze` 与 `/api/repair` 均返回 HTTP 422 和结构化
`error.position`，网页据此指出位置；`/api/repair` 不会返回任何补绣件。
非 DST 文件返回 400 `DST_FORMAT`。

---

## 4. HTTP API

服务默认监听 `0.0.0.0:8000`（可用 `HOST` / `PORT` 或 `--host/--port` 调整）。
所有响应带 `Access-Control-Allow-Origin: *`。

### `GET /api/health`

```json
{"ok": true, "service": "gsb-embroidery-repair-station", "version": "1.0.0",
 "dst_unit": "0.1mm", "stateless": true}
```

### `GET /api/samples`

返回 `samples/manifest.json`：随附样例、已知断点预设（含期望针号 / 色段）
与截断位置契约。

### `GET /samples/<name>`

下载 `samples/` 下的样例文件（文件名白名单 + basename 防穿越）。

### `POST /api/analyze`

三种上传编码任选：

1. `multipart/form-data`：字段 `file`（DST）+ `needle_count`（整数，可省，
   默认 0）；
2. `application/json`：`{"filename":"x.dst","needle_count":28,
   "content_base64":"..."}`；
3. 原始字节 `application/octet-stream`：DST 作为 body，落针数放
   `?needle_count=28` 或请求头 `X-Needle-Count`。

成功返回 200 JSON，主要字段：

```json
{
  "ok": true,
  "provenance": {"kind": "original|repair", "base_needle": 1, "base_segment": 1, ...},
  "counts": {"needles": 81, "records": 91, "jumps": 7, "color_changes": 2, "segments": 3},
  "bounds": [-185, -35, 210, 40],
  "segments": [{"segment_no": 1, "original_segment_no": 1,
                "needle_start": 1, "needle_end": 28,
                "original_needle_start": 1, "original_needle_end": 28,
                "needle_count": 28, "color_change_after": true}],
  "track": [{"x": -175, "y": -35, "k": 0, "seg": 1}, ...],
  "needle_points": [[-175, -35], ...],
  "plan": {"completed": 28, "next_needle_no": 29, "next_segment_no": 2,
           "join_start": [28, 28], "next_point": [23, 33],
           "positioning_jump_records": 1, "positioning_track": [[0, 0], [28, 28]],
           "repair_needles": 53, "suffix_color_changes": 1,
           "new_base_needle": 29, "new_base_segment": 2, "finished": false}
}
```

错误：`422 DST_TRUNCATED`（带 `position`）、`400 DST_FORMAT / BAD_REQUEST`、
`409 NOTHING_TO_REPAIR`（K 等于总针数，全部绣完）。

### `POST /api/repair`

入参与 `/api/analyze` 相同。成功时 **直接返回补绣 DST 二进制**
（`Content-Type: application/octet-stream`，
`Content-Disposition: attachment; filename="repair_....dst"`），并带元信息头：

```
X-GSB-OK: 1
X-GSB-Completed: 28
X-GSB-Next-Needle: 29
X-GSB-Next-Segment: 2
X-GSB-Base-Needle: 29
X-GSB-Base-Segment: 2
X-GSB-Repair-Needles: 53
```

失败时与 analyze 相同的 JSON 错误体（截断 422 且 `downloadable:false`）。

curl 示例：

```bash
# 分析
curl -F "file=@samples/demo_flat.dst" -F "needle_count=28" \
     http://localhost:8000/api/analyze | python3 -m json.tool

# 下载补绣件（含响应头）
curl -F "file=@samples/demo_flat.dst" -F "needle_count=28" \
     -D headers.txt -o repair.dst http://localhost:8000/api/repair
grep X-GSB headers.txt

# 二次续绣：只带上一轮补绣件 + 本轮落针数
curl -F "file=@samples/demo_flat_repair_after28.dst" -F "needle_count=27" \
     -D r2_headers.txt -o repair2.dst http://localhost:8000/api/repair
```

---

## 5. 随附样例（`samples/`）

由 `scripts/build_samples.py` 确定性生成，`manifest.json` 是机器可读契约
（含每个断点预设的期望针号 / 色段与截断位置）：

| 文件 | 说明 |
| --- | --- |
| `demo_flat.dst` | 平绣演示花样：红正方形（色段1，针 1–28）→ 蓝圆弧带段内跳针缺口（色段2，针 29–55）→ 绿三角形（色段3，针 56–81）。共 81 落针、91 记录、7 跳针、2 换色。含原点定位跳针、段间长距跳针与段内跳针。 |
| `demo_flat_repair_after28.dst` | 由 `demo_flat.dst` 在 28 针后（色段1 恰好绣完）生成的一轮补绣件，头部基准 `GSB-BASE-NEEDLE=29 / GSB-BASE-SEGMENT=2`，53 针；用于“只有补绣文件的补绣台”链式演练。 |
| `demo_flat_trunc_mid.dst` | 截断副本 A：512 头 + 40 条完整记录 + 第 41 条记录的前 2 字节；截断位置**字节偏移 632（0x278），记录序号 40，已读 2/3 字节**。 |
| `demo_flat_trunc_records.dst` | 截断副本 B：512 头 + 前 55 条完整记录后结束，缺 `0xF3`；截断位置**字节偏移 677（0x2A5），记录序号 55，bytes_available=0（missing_end）**。 |

推荐验收断点（网页预设胶囊与 manifest 一致）：

| 首轮落针 K | 下一针原针号 | 色段 | 剧情点 |
| --- | --- | --- | --- |
| 0 | 1 | 1 | 从第一针开始 |
| 28 | 29 | 2 | **恰好绣完色段1**，从下一色段开绣 |
| 40 | 41 | 2 | 色段2 中段 |
| 46 | 47 | 2 | 弧段 A 完、越过段内跳针接弧段 B |
| 55 | 56 | 3 | **恰好绣完色段2** |
| 80 | 81 | 3 | 最后一针前 |

链式演练：上传 `demo_flat_repair_after28.dst`，本轮 K=27 → 下一针原针 56 /
色段 3，生成的 R2 首针落点与原 `demo_flat.dst` 第 56 针完全相同。

---

## 6. 目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── dst_codec.py      # DST 3 字节位编解码、头部构造、位移拆分
│   ├── dst_model.py      # 解析、记录/落针/色段模型、截断检测
│   ├── repair.py         # 落针规划、补绣件拼装、分析 JSON 序列化
│   └── server.py         # 标准库 HTTP 服务、multipart/JSON/裸字节输入、路由
├── web/
│   ├── index.html        # 中文单页界面
│   ├── styles.css
│   └── app.js            # 上传/分析/SVG 预览/下载/链式载入（原生 JS）
├── samples/              # 随附花样、一轮补绣件、两份截断副本、manifest.json
├── tests/
│   ├── test_core.py      # 19 个核心用例（编解码/不变量/边界/链式/manifest）
│   └── test_http_api.py  # 10 个 HTTP 端到端用例（临时端口真实服务）
├── scripts/
│   ├── build_samples.py       # 生成样例与 manifest
│   ├── verify_scenario.py     # 35 项业务剧情 HTTP 断言
│   └── crosscheck_oracle.py   # 与 pyembroidery 交叉验证（开发用）
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── .gitignore
├── run.sh
└── README.md
```

## 7. 测试与正确性说明

- `tests/` 共 29 个 `unittest` 用例全部通过：编码已知向量与 5103 组往返、
  样例结构与色段范围、两类截断位置契约、K∈{0,1,27,28,29,40,46,55,56,80}
  的补绣不变量（首针记录字节相同、起点坐标相同、后缀逐字节一致、基准滚动）、
  三轮链式续绣、manifest 预设一致性，以及真实 HTTP 服务的 multipart / JSON /
  裸字节三种上传方式、422 截断与无状态恢复。
- `scripts/verify_scenario.py` 对运行中的服务做 35 项剧情断言，全部通过。
- 编码位表与 pyembroidery 1.5.1 的 DST 读写实现一致；用真实 pyembroidery
  解码本项目样例，81 个普通针坐标、7 跳针、2 换色全部一致，且 pyembroidery
  回写的 DST 再由本项目解析坐标完全一致。

## 8. 约定与边界

- 仅处理 Tajima DST（`.dst`）平绣；亮片（sequin）命令会被识别但不做特殊
  工艺处理；不读取 / 转换其他绣机格式。
- 坐标内部一律使用 DST 整数单位（0.1 mm），网页与 API 的 mm 显示为 `/10`。
- 单条 DST 记录位移上限 ±121；补绣定位的长距离移动自动拆成多条跳针记录，
  不影响落针计数与针迹。
- 上传大小上限 64 MB；服务无状态、不持久化任何上传文件或历史。
- 时间与随机值不进入生成的 DST，补绣产物对同一输入与 K 确定
  （文件名中的来源名做 ASCII 净化，中文文件名通过浏览器下载名保留）。
