# fusion-drawing-parser 浏览器端到端验收报告（Playwright）

- 日期：2026-10-26
- 执行方式：gstack browse（持久化 headless Chromium，Playwright 内核）驱动真实浏览器会话，全程截图取证
- 覆盖链路：identity 登录 → drawing-parser 解析（真实 VLM OCR）→ 切片溯源 → fusion-rag 知识库问答（引用 + 低置信标志）
- 结论：**验收通过（附 2 项发现 F-1/F-2 与 1 项环境债 D-1）**

## 1. 截图证据索引

| # | 文件（/tmp/fdp-e2e/shots/） | 证据内容 |
| --- | --- | --- |
| 01 | 01-identity-login-docs.png | fusion-identity Swagger UI（登录上下文）；浏览器内 JS fetch 实际执行 `POST /api/v1/auth/login`（tenant_id=default）返回 200，JWT 852 字符存于页面变量 |
| 02 | 02-drawing-parser-docs.png | fusion-drawing-parser Swagger UI，浏览器携带 `Authorization: Bearer <JWT>` + `X-Tenant-Id: default` 头 |
| 03 | 03-parse-result.png | 解析结果页：schema v1、6 切片、OCR 置信度 1.0、low_confidence=0、duration_ms=28912、转录文本（FLOOR PLAN-LEVEL 02 / STEEL BEAM 254x146x31 UB…）、QA 自检 |
| 04 | 04-slice-preview.png | 溯源切片预览：浏览器直接渲染 `GET /v1/tasks/{id}/slices/slc_0_0` 的 PNG |
| 05 | 05-rag-ask-citations.png | fusion-rag `/ask` 问答页：正确答案（钢梁 254x146x31 UB、02 层）+ 3 条引用（doc/page）+ has_low_confidence=false |

辅助证据：`ingest_response.json`（ingest 200 响应）、`/tmp/fdp-e2e/`（配置、日志、测试图纸）。

## 2. 链路验证明细

| 步骤 | 操作 | 结果 |
| --- | --- | --- |
| 登录 | 浏览器 JS 驱动 identity 登录（引导管理员 + default 租户） | ✅ JWT 签发（expires_in=28800s） |
| 解析提交 | 浏览器 fetch `POST /v1/parse`（白名单路径输入） | ✅ 任务 tsk_01M5WCJVTX… 入队 |
| 解析执行 | worker 经 gateway 调 fusion-mlx 真实 VLM（Qwen2.5-VL-7B-4bit） | ✅ OCR 6/6 切片完成 |
| 结果契约 | `GET /result` | ✅ schema v1 字段完备（§截图 03） |
| 溯源 | `GET /slices/{slice_id}` PNG | ✅ 浏览器直出切片图（§截图 04） |
| 知识库 | rag 建 KB → ingest OCR 文本 | ✅ doc 08e83039…，1 chunk 索引（BM25+向量） |
| 问答溯源 | `POST /ask`（rag 默认模型 qwen3.5-9b 经 gateway→mlx） | ✅ 正确事实 + 3 引用 + 低置信标志（§截图 05） |

## 3. 发现（问题与整改建议）

- **F-1（功能，中）**：rag 的 inline ingest 对 `content_type=pdf` 的 base64 载荷按纯文本入库（base64 字符进了索引，回答曾引用"文件头/base64 数据"）。建议：ingest 层识别 base64 PDF 并走 DocumentParser/OcrHook，或显式拒绝。
- **F-2（可用性，低）**：drawing-parser 对 SUSPENDED 任务拒绝手动 `/retry`（409 INVALID_STATE）。PRD §12-6 设计为 30s 退避自动续跑，但运维视角缺少"立即重试"入口；建议允许 SUSPENDED → QUEUED 的手动重试。
- **D-1（环境债，外部）**：本次拉起过程中发现多处服务编排漂移——`charactervoice` 应用占用 :11491（已登记给 drawing-parser，已清退）；gateway 宕机未自愈（已重启）；rag 默认模型 `qwen3.5-9b` 未在 gateway supply 注册、mlx 亦无别名（已在 gateway supply + mlx aliases 补齐）。建议后续统一编排脚本消除手工依赖。
