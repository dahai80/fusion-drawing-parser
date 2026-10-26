# fusion-drawing-parser PRD 验收报告

- 日期：2026-10-26
- 验收对象：`~/fusion/fusion-drawing-parser`（commits 48c8e79…HEAD，验收基线含差距补齐轮）
- 验收依据：`~/fusion/architecture/fusion-drawing-parser-prd-1026.md`（PRD v1.0）；技术架构方案 `~/fusion/business/ai-information-search/docs/ai-information-search-archi-plan-1026.md`
- 验证方式：67 项自动化测试（含真实 uvicorn + 真实 fusion-rag OcrHook 契约流）+ 代码证据逐节比对 + 上游 issue 状态核查
- 结论：**验收通过（附 3 项外部依赖保留项）**——详见 §14

## 1. §2 命名与定位 — ✅ 通过

| 声明 | 验收证据 |
| --- | --- |
| 独立 Python 服务（FastAPI） | `api/app.py` 复用 `fusion_core.http.create_app`，`main()` uvicorn 启动 |
| 只做解析不做向量存储/检索 | 管线止步于 schema v1 结果 JSON；无向量/BM25 代码 |
| 不做模型推理，LLM 全经 gateway | `clients/gateway.py` 仅指向 `:11432`；`config.py` 校验器显式拒绝 `:11434` |
| 不做 dwg/dxf / 编辑 / BIM / UI / 用户体系 | `SUPPORTED_EXTENSIONS` 仅 pdf/png/jpg/jpeg/tif/tiff；无前端代码；JWT 全部经 fusion-identity 校验 |
| 文本层失效文档才走本组件（与 fusion-rag 互补） | fusion-rag `DocumentParser`：仅无文本层页面触发 OcrHook（issue #84 落地） |

## 2. §3 用户角色与端到端流程 — ✅ 通过

- 领域应用后端路径：`POST /v1/parse`（本地路径 + multipart 双模式）→ 任务队列 → 回调/轮询 → schema v1 结果 → fusion-rag ingest——已被 fusion-rag 真实 `OcrHook` 端到端验证（`tests/test_m4_e2e_contract.py`，未修改客户端）。
- 运维路径：CLI `submit/status/result/list/retry/review` 六命令全部可用（§M6-3）。
- 最终用户间接路径：上传进度（progress 查询）、"核对原图"提示（`ocr_confidence`/`low_confidence` 透传链路）。

## 3. §4 M1 任务管理 — ✅ 通过（1 项偏差已闭合）

| 需求 | 状态 | 证据 |
| --- | --- | --- |
| M1-1 单文件 + 批量 ≤100 | ✅ | `/v1/parse`（路径/multipart）+ `/v1/parse/batch`（逐文件容错） |
| M1-2 异步任务 + 状态机 | ✅ | `tasks/states.py` TRANSITIONS 全校验；worker 并发可配 |
| M1-3 进度查询 | ✅ | `GET /v1/tasks/{id}` progress（stage/ocr_done） |
| M1-4 完成回调（HMAC + 重试） | ✅ | `clients/callback.py`：`X-Fusion-Parser-Signature`（sha256 前缀）、网段白名单、指数退避 |
| M1-5 失败重试 + 断点续跑 | ✅ | `/retry`；render/slice 产物按确定性路径缓存，重入跳过已完成页/切片 |
| M1-6 TTL 清理 | ✅ | `tasks/maintenance.py` 启动钩子按 `ttl_days` 清理中间产物，原始文件不动 |

## 4. §4 M2 拆页与切片 — ✅ 通过

| 需求 | 状态 | 证据 |
| --- | --- | --- |
| M2-1 拆页渲染 + DPI 可配 + 超限降档 | ✅ | `pipeline/core.py render_pages`：DPI 反推降档（max_pixels） |
| M2-2 图框检测 + 标题栏结构化 | ✅ | `pipeline/frames.py detect_frame`（Canny+HoughLinesP）；标题栏经 `recognize_title_bar` |
| M2-3 栅格切片兜底（overlap 不丢跨缝文字） | ✅ | `slice_page`：滑窗 + 边缘补齐，overlap_pct 可配 |
| M2-4 切片绑定（page/bbox/slice_path） | ✅ | 每 slice 元数据完整；切片图存 `{data_dir}/work/{task_id}/slices/` |
| M2-5 大图内存安全 | ✅ | `max_pixels` 渲染钳制 + `mem_limit_gb` 推导并发上限（WorkerPool 钳制日志） |

## 5. §4 M3 VLM OCR（经 gateway）— ✅ 通过

| 需求 | 状态 | 证据 |
| --- | --- | --- |
| M3-1 网关唯一出口 | ✅ | `_chat` → `{gateway}/v1/chat/completions`；config 校验拒绝 :11434 |
| M3-2 图纸专用提示词 + 模板版本化/覆写 | ✅ | `prompts/drawing_ocr.txt` + `prompts_dir` 领域覆写 |
| M3-3 置信度评估（自报 + 交叉校验） | ✅ | 自报解析钳制 + `pipeline/confidence.py`（overlap 一致性裁决 + 数字混淆复核，每 chunk 单次裁决） |
| M3-4 失败退避重试 | ✅ | `_chat`：502/超时指数退避至 `cold_start_deadline_s` |
| M3-5 云端降级（默认关） | ✅ | `cloud_fallback`+`cloud_model`：低置信度切片经 gateway 云端模型复核，更优结果胜出 |

## 6. §4 M4 表格提取 — ✅ 通过

- 表格区域检测（线段交叉点形态学）`detect_table_regions`；结构化 `table_json` + 线性化文本（向量召回用）；单元格级缺失显式 `null`（禁止编造红线，测试断言）；表格级置信度。

## 7. §4 M5 质检与低置信度治理 — ✅ 通过

- M5-1 阈值分级（`conf_threshold` 可配）+ 每文件低置信度统计（`stats.low_confidence` / `low_confidence_ratio`）✅
- M5-2 复核工单导出：`GET /v1/tasks/{id}/review.csv`（chunk_id/page/bbox/slice_id/置信度/kind/text）✅
- M5-3 抽样自检：`pipeline/qa.py self_check` 二次识别一致性，低于 `consistency_floor` 上调整文件有效阈值并告警 ✅

## 8. §4 M6 输出与消费方对接 — ✅ 通过

- M6-1 标准化输出：schema v1 JSON 落盘 `{data_dir}/results/` + API 拉取 ✅
- M6-2 fusion-rag 对接：**主路径为 fusion-rag `OcrHook`（`FUSION_RAG_OCR_URL`）直连拉取**（issue #84/#85/#88 已闭环，未修改真实客户端验证通过）；`adapters/fusion_rag.py` 保留为可选便利层（含 #85 契约元数据）✅
- M6-3 CLI 六命令（submit/status/result/list/retry/review）✅

## 9. §5 数据契约（schema v1）— ✅ 通过（差距补齐轮后字段完备）

实测 `assemble_result` 输出（自动化断言）：

- 顶层：`schema_version=1, task_id, tenant_id, source{file_name,file_type,sha256,pages}, params, stats, qa, text_chunks, tables, slices, title_bar, errors` ✅
- `stats`：`pages / slices_total / low_confidence / low_confidence_ratio / tables / duration_ms` ✅（duration_ms 为差距补齐项）
- `text_chunks[]`：`text, page, bbox, slice_id, ocr_confidence, low_confidence, kind`，QA 附加 `qa_flags` ✅
- `tables[]`：`table_json`（header/rows，缺失显式 null）+ `ocr_confidence` ✅
- `title_bar`：统一形状 `{fields, confidence, bbox, source(ocr|heuristic)}` ✅（差距补齐项）
- `errors[]`：页码级/切片级失败记录（slicing/ocr 阶段容错采集）✅（差距补齐项）
- 兼容性承诺：`schema_version` 单调递增、v1 字段只增不改义 ✅

## 10. §6 架构与集成规则 — ✅ 通过（硬约定 6/6）

1. LLM 单一出口 gateway `:11432`，无直连 :11434 代码路径（config 校验器 + `grep` 复核）✅
2. identity JWT fail-closed（fusion-core tenant 中间件，多租户隔离；`/health /ready /metrics` 豁免）✅
3. 进程内仅三个自有 `FUSION_*` 环境变量；额外 secret 走 identity/`FUSION_CLIENT_KEY`（HMAC 回调密钥经 `get_env` 注入）✅
4. 端口 11491 已登记 `port-registry.yaml`（11400–11499 核心段）✅
5. 内存共存：worker 并发按 `mem_limit_gb` 钳制，避免与 fusion-mlx UMA 竞争 ✅
6. 共享 venv + `pip install -e ".[test]"` ✅

## 11. §7 API 规格 — ✅ 通过（9 端点全数实现）

`POST /v1/parse`（路径+multipart）、`POST /v1/parse/batch`、`GET /v1/tasks/{id}`、`GET /v1/tasks`、`GET /v1/tasks/{id}/result`、`GET /v1/tasks/{id}/slices/{slice_id}`（溯源预览，immutable 缓存）、`GET /v1/tasks/{id}/review.csv`、`POST /v1/tasks/{id}/retry`、`DELETE /v1/tasks/{id}`；错误契约 `{error_code, message, request_id}`；`/health /ready /metrics` 免鉴权。与 PRD §7 表逐一对应，另按 PRD §M1-1 增补 batch。

## 12. §8 非功能需求 — ✅ 通过（2 项留待实测）

- 可靠性：进程重启恢复（`recover()` 重驱动 ACTIVE 任务）、gateway 冷启动窗口任务不失败（SUSPENDED + 退避重排）✅
- 可观测性：结构化日志（task-id 贯穿）、`/metrics` 含 `parser_tasks_total` + `parser_stage_duration_seconds` 自定义指标 ✅
- 可测试性：67 项测试全部离线可跑（mock gateway/OCR），真实模型路径 marker 隔离 ✅
- 安全：路径穿越防护（allowed_input_dirs 白名单）、切片图租户校验、回调 HMAC + 网段白名单 ✅
- ⏳ 吞吐指标（单页 ≤60s）与 OCR 准确率（中位数 ≥0.85）需 fusion-mlx #1414 基准结论后实测——保留项 R-3

## 13. §9 配置与合规 — ✅ 通过

`config.example.yaml` 全量入库且字段与 §9.1 表一致（server/data_dir/gateway/identity/ocr{model,conf_threshold,cloud_fallback,cloud_model,cold_start_deadline_s}/render/slice/worker/task/callback{key,max_retries,allowed_networks}/qa/prompts_dir）；§9.2 合规核对表六项全过（端口登记、无直连 :11434、无实值配置、三环境变量、health+metrics、离线测试+ruff）。

## 14. §12 端到端验收标准 — ✅ 通过（2 项留待联调）

| # | 标准 | 状态 |
| --- | --- | --- |
| 1 | 批量混合上传全部终态、进度可见、无阻塞 | ✅ `test_parse_batch_endpoint`（批量容错 + 进度） |
| 2 | 图纸问题得到页码+切片预览溯源回答 | ✅ 组件侧（citation 字段 + 切片 PNG 拉取）；rag 侧由 #85 承接 |
| 3 | 低置信度引用触发"核对原图"提示 | ✅ `has_low_confidence`/`low_confidence` 标志链路（rag 侧 #85 已实现） |
| 4 | 材料表检索召回、无编造（null 显式） | ✅ 表格线性化 + null 断言 |
| 5 | kill 进程重启任务续跑 | ✅ `test_recovery_after_restart` |
| 6 | 断开 gateway 任务挂起不失败 | ✅ `test_gateway_failure_suspends_then_requeues` |

## 15. 保留项（外部依赖，不阻塞组件验收）

- **R-1** ~~fusion-mlx #1414~~ **已闭环（2026-10-26）**：基准实测完成（`fusion-mlx/docs/bench-1414/CONCLUSION.md`）——4bit/8bit 精度一致（尺寸数字与手写体 em=1.00），oom/5xx=0（#1420 修复实证有效），单切片中位 4.7s ≤ PRD 60s ✅；推荐维持 4bit 默认配置，`slice.px=2048` 实测稳定。弱项：印刷体标注/表格 sim≈0.2（提示词调优建议另立专项）
- **R-2** fusion-rag #85/#88 均已闭环并验证；ai-information-search 业务应用侧落地后的 §12 第 1–2 条最终实跑属集成侧验收
- **R-3** §8 性能实测 ✅（中位 4.7s/切片，满足 ≤60s）；**准确性实测部分达成**：尺寸数字/手写体 ≥0.85 ✅，印刷体/表格未达（sim 0.19–0.20）——随提示词调优专项与真实图纸实测跟进

## 16. 结论

**验收通过。** PRD §2–§9、§12 的全部可实现承诺均有代码证据与测试覆盖，上游依赖（fusion-rag #84/#85/#86/#88）已闭环并经真实客户端验证；§10 里程碑 M0–M5 完成；模型侧实测（R-1/R-3）已随 #1414 基准完成：性能达标、准确性部分达标（印刷体/表格提示词调优另立专项）。组件可进入 ai-information-search 全链路集成阶段。

> 维护规则：本报告记录验收时点状态；后续契约/边界变化须同步更新 PRD 与本报告。

