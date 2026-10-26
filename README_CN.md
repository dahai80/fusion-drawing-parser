# fusion-drawing-parser

Fusion 生态的图纸/扫描件解析服务。通过 fusion-gateway 承载的 VLM OCR（Qwen2.5-VL）把 PDF / 扫描图纸转为结构化可检索文本，带租户隔离、可断点续跑的多页管线，以及可选的 fusion-rag 知识库入库。

## 状态

M0（服务骨架）已完成：

- FastAPI 服务，端口 `11491`，基于 `fusion-core`（`create_app`、租户中间件、统一错误体）
- SQLite 任务库（WAL）+ 严格状态机：`queued → rendering → slicing → ocr → assembling → done`，含 `failed` / `suspended` / `cancelled` 恢复路径
- 对接 fusion-identity 的 JWT + 租户校验（fail-closed；`X-Tenant-Id` 头须与 token claims 一致）
- 接口：`POST /v1/parse`、`GET /v1/tasks/{id}`、`GET /v1/tasks`、`POST /v1/tasks/{id}/retry`、`DELETE /v1/tasks/{id}`，以及 `/health`、`/ready`、`/metrics`
- 每个解析请求做输入目录白名单 + 文件类型白名单校验
- 按任务粒度 checkpoint，支持重启后续跑
- 端口已登记 `architecture/port-registry.yaml`（11491）

后续里程碑：M1 任务管线（渲染/切片/组装 worker）、M2 OCR 接入、M3 图框与表格提取、M4 治理对接。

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

默认值全部在 `config.example.yaml`。覆盖方式：复制为 `config.yaml`，或用 `FUSION_DRAWING_PARSER_CONFIG` 指向 YAML 文件。环境变量覆盖：`PORT`、`DATA_DIR`。API key 走 `fusion-core.load_api_key`（`FUSION_DRAWING_PARSER_API_KEY`）。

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
├── api/          # FastAPI app、路由、依赖、统一错误
├── clients/      # fusion-identity JWT 校验
├── config.py     # Pydantic 配置 + YAML/env 加载
├── tasks/        # 状态机、SQLite 存储、可排序 ID
└── cli/          # 入口（serve）
```

## 许可

私有项目 —— Fusion workspace 内部使用。
