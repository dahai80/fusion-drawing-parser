# fusion-drawing-parser

Fusion 生态的图纸/扫描件解析服务。通过 fusion-gateway 承载的 VLM OCR（Qwen2.5-VL）把 PDF / 扫描图纸转为结构化可检索文本，带租户隔离、可断点续跑的多页管线，以及可选的 fusion-rag 知识库入库。

## 状态

M0（服务骨架）已完成：

- FastAPI 服务，端口 `11491`，基于 `fusion-core`（`create_app`、租户中间件、统一错误体）
- SQLite 任务库（WAL）+ 严格状态机：`queued → rendering → slicing → ocr → assembling → done`，含 `failed` / `suspended` / `cancelled` 恢复路径
- 对接 fusion-identity 的 JWT + 租户校验（fail-closed；`X-Tenant-Id` 头须与 token claims 一致）
- 接口：`POST /v1/parse`（JSON 路径或 multipart 上传）、`GET /v1/tasks/{id}`、`GET /v1/tasks`、`GET /v1/tasks/{id}/result`、`GET /v1/tasks/{id}/slices/{slice_id}`、`GET /v1/tasks/{id}/review.csv`、`POST /v1/tasks/{id}/retry`、`DELETE /v1/tasks/{id}`，以及 `/health`、`/ready`、`/metrics`
- 每个解析请求做输入目录白名单 + 文件类型白名单 + 500MB 大小上限（PRD M1）校验；运行中任务接受 `DELETE`，在下一个阶段/切片检查点停止工作
- 按任务粒度 checkpoint，支持重启后续跑（阶段级：已渲染页与切片落盘缓存）
- 端口已登记 `architecture/port-registry.yaml`（11491）

M1（任务管线）已完成：

- worker 池，限并发；排队任务全管线驱动
- PDF 渲染（PyMuPDF，DPI + 像素上限保护）→ 栅格切片（固定像素 + 重叠）→ 组装 schema v1 → 结果落 `data_dir/results/`
- `POST /v1/parse` 支持 JSON `file_path` 或 multipart 上传（暂存 `data_dir/uploads/{task_id}/`）
- 切片下载：`GET /v1/tasks/{id}/slices/{slice_id}`（PNG，租户隔离）
- 完成回调：HMAC-SHA256 签名（`X-Fusion-Parser-Signature`，密钥来自 `FUSION_CLIENT_KEY`），私网白名单，退避重试，回调失败不改变任务状态
- TTL 清理器：终态任务超过 `task.ttl_days` 后清理文件 + 数据库记录
- CLI：`fusion-drawing-parser submit|status|result`

M2（OCR）已完成：`GatewayOcrClient` 走 fusion-gateway `:11432` vision chat（禁止直连 `:11434`），502 冷启动重试窗口，`parse_llm_json` 带纯文本兜底。瞬时故障（网络 / 429 / 500 / 503）最多退避重试 3 次后任务挂起。提示词模板版本化（`PROMPT_VERSION`），打包在 `src/fusion_drawing_parser/prompts/`；配置 `prompts_dir` 可覆盖打包模板。`prompt_version` 写入结果 `params` 做溯源。切片图片落 `{data_dir}/slices/{task_id}/`；`/health` 上报服务版本、worker 统计、OCR 客户端模式、gateway 可达性与模型可用性。测试样例图（标准图框 + 手绘退化图）在 `tests/fixtures/`，用 `python tests/fixtures/gen_fixtures.py` 可重新生成。

M3（结构）已完成：OpenCV 图框/标题栏检测、网格密度表格区域识别、切片分类（`table` > `title_bar` > `annotation`）、表格与标题栏识别钩子。

M4（治理）已完成：低置信度复核 CSV（`GET /v1/tasks/{id}/review.csv`）、fusion-rag 入库适配器（schema v1 → ingest payload）。

M5（质检）已完成：stats 携带低置信度切片数与占比；每任务抽样自检（`qa.sample_size` 个切片二次识别，一致性对比 `qa.consistency_floor`）—— 不达标时全文件上调有效置信度阈值并告警日志；报告写入结果 `qa` 字段。

PRD 补差轮（PRD §7 / §8.4）：

- 请求级 `params` 覆盖（`dpi`、`slice_px`、`overlap_pct`、`model`、`conf_threshold`、`cloud_fallback`）在 API 层白名单校验（未知键或类型错误返回 400），并端到端生效：渲染/切片几何、网关模型选择、置信度阈值、云端回退均以请求值为准。合并后的参数记录在结果 `params` 中。
- `POST /v1/tasks/{id}/retry` 与挂起退避重排队现在会重新派发到 worker 池 —— 此前空闲池上的 QUEUED 行永远不会被拾取（任务永久卡在 `queued`）。
- `GET /v1/tasks` 的 `total` 改为符合过滤条件的全量计数（原为当页条数）；CLI `submit` 新增 `--dpi --slice-px --overlap-pct --model --conf-threshold --cloud-fallback`。
- 结果 `stats.stage_ms` 携带各阶段耗时（`render` / `slice` / `ocr` / `assemble`，PRD §8.4），同时以 `parser_stage_duration_seconds` 直方图暴露在 `/metrics`。

运维轮（#3 / #4）：

- **进程标题（#3）**：serve 进程在 `ps`/活动监视器中显示为 `fusion-drawing-parser serve :11491`（此前裸 `Python`），通过 `fusion_core.proc.set_process_title` 实现（fail-open；`setproctitle` 为硬依赖）。
- **配置单点解析（#4）**：端口 / 数据目录 / client-key 环境变量解析迁移到 `fusion_core.config`（`service_port("drawing-parser")`、`service_data_dir("drawing-parser")`、`client_key()`），config Phase 2.2。环境变量契约不变：`FUSION_DRAWING_PARSER_PORT`、`FUSION_DRAWING_PARSER_DATA_DIR`、`FUSION_CLIENT_KEY`；端口环境变量格式非法时快速失败抛 `ValueError`；client key 缺失时 dev 告警 / prod 抛错，遵循 config-conventions。

## 依赖

- Python 3.12（fusion 仓库根 `.venv/`）
- 运行中的 `fusion-identity`（不可达时 fail-closed 拒绝）
- `fusion-gateway`（:11432），M2+ OCR 调用需配置 `routing.multimodal.local_model`

## 安装

```bash
cd fusion-drawing-parser
source ../.venv/bin/activate
pip install -e ".[test]"
cp config.example.yaml config.yaml   # 可选；默认值见该文件
```

## 启动

```bash
./start.sh start     # nohup uvicorn，端口 11491
./start.sh status
./start.sh log -f
./start.sh stop
```

## 测试 / 代码检查

```bash
source ../.venv/bin/activate
python -m pytest tests/ -q
ruff check .
```

## 配置

默认值全部在 `config.example.yaml`。覆盖方式：复制为 `config.yaml`，或用 `FUSION_DRAWING_PARSER_CONFIG` 指向 YAML 文件。环境变量覆盖（经 `fusion_core.config` 单点解析，#4）：`FUSION_DRAWING_PARSER_PORT`、`FUSION_DRAWING_PARSER_DATA_DIR`、`FUSION_CLIENT_KEY`。API key 走 `fusion-core.load_api_key`（`FUSION_DRAWING_PARSER_API_KEY`）。

主要配置段：

| 配置段 | 用途 |
|---|---|
| `server` | host / port（11491） |
| `data_dir` | SQLite、渲染页、切片、结果存放目录 |
| `allowed_input_dirs` | 解析请求允许读取的目录 |
| `gateway` | fusion-gateway 地址（:11432）；配置校验会拒绝直连 `:11434` |
| `identity` | fusion-identity verify 地址 |
| `ocr` | 模型名、置信度阈值、DPI、切片尺寸/重叠 |
| `callback` | 可选完成回调，私网白名单 |

## 架构

评审通过的设计文档：`architecture/fusion-drawing-parser-archi-plan-1026.md`（workspace 内）。代码布局：

```
src/fusion_drawing_parser/
├── adapters/     # 复核 CSV 导出、fusion-rag 入库 payload
├── api/          # FastAPI app、路由、依赖、统一错误
├── clients/      # fusion-identity JWT 校验、gateway OCR、回调发送
├── config.py     # Pydantic 配置 + YAML/env 加载
├── pipeline/     # 渲染、切片、图框/表格检测、组装 schema v1
├── tasks/        # 状态机、SQLite 存储、可排序 ID、TTL 清理
├── worker/       # worker 池 + OCR 客户端接口
└── cli/          # 入口（serve、submit、status、result）
```

## 许可

私有项目 —— Fusion workspace 内部使用。
