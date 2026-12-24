# PaddleOCR 工具

`ocr_file` 在 OpenSandbox 容器内按需识别扫描 PDF 页、PNG、JPEG、WebP、BMP。默认使用 CPU 版 PaddleOCR 3.3.2 / PaddlePaddle 3.2.2，检测与识别模型为 `PP-OCRv5_mobile_det` / `PP-OCRv5_mobile_rec`，覆盖常见中文、英文文字。PDF 用 PDFium 渲染指定页。API 服务只处理调度与结果，不加载推理模型，不执行宿主 OCR。

## 部署与配置

在 `backend/` 执行 `docker build -f sandbox/Dockerfile -t r-agent-tools:latest .`，再重启后端。镜像包含 PaddleOCR、PDFium、图片解码依赖和两个预下载模型；首次构建需要网络和足够的 Docker 磁盘空间。已有同名旧镜像不会被一键启动脚本自动重建。推荐部署时使用固定镜像 digest，避免同名 tag 内容改变。

在 `backend/.env` 配置，修改后重启后端；本地配置不进入 Git。当前配置入口是服务端环境变量，不增加前端设置页。

| 环境变量 | 默认值 | 含义 |
|---|---|---|
| `R_AGENT_OCR__ENABLED` | `true` | 禁用后不注册、不自动选择 OCR 工具，执行层也拒绝调用 |
| `R_AGENT_OCR__DETECTION_MODEL` | `PP-OCRv5_mobile_det` | 镜像中预装的检测模型名称 |
| `R_AGENT_OCR__RECOGNITION_MODEL` | `PP-OCRv5_mobile_rec` | 镜像中预装的识别模型名称 |
| `R_AGENT_OCR__DPI` | `150` | PDF 渲染 DPI，72–300 |
| `R_AGENT_OCR__MAX_PIXELS` | `12000000` | 单页或图片解码像素上限；超限报错，不静默降质 |
| `R_AGENT_OCR__MAX_PAGES` | `200` | 可接受 PDF 总页数，不代表一次识别所有页 |
| `R_AGENT_OCR__TIMEOUT_SECONDS` | `120` | 单次 OCR worker 超时，包含模型初始化、渲染与识别 |
| `R_AGENT_OCR__CPU_THREADS` | `1` | 推理 CPU 线程数，1–4 |
| `R_AGENT_OCR__MIN_CONFIDENCE` | `0.0` | 过滤低置信度行，结果说明过滤行数 |
| `R_AGENT_OPENSANDBOX_MEMORY` | `2Gi` | Run 沙箱内存限额，原文件工具也使用此配置 |

引擎固定为当前实现的 `paddleocr`，模型名称不是下载地址。切换其他模型时，需先修改镜像准备脚本，把相应模型放到 `/opt/ocr/models/<模型名称>/`，再配置名称；缺少模型返回 `ocr_model_missing`，运行期间不自动下载。默认关闭方向分类、文档矫正与文字行方向模型；旋转文字可能需要预处理。图片会应用 EXIF 方向。

沙箱继续禁止外网访问，仅只读挂载当前会话目录。模型配置由后端编码后传给固定 worker，不在模型可填写的工具参数中。不要将 OCR 当成通用图像理解或表格、公式结构还原。

## 请求和分页

```json
{"path":"uploads/file_x/scan.pdf","page":1,"max_bytes":16384}
```

成功结果仍是 `ToolResultPart.content` 中的 JSON：`{ "ok": true, "data": {...}, "truncated": false }`。`data` 包含 `format="ocr"`、`engine`、`page`、`page_count`、`content`、`result_id`、`byte_offset`、`next_offset`、`eof`、`next_page`、`document_eof`、`line_count`、`mean_confidence`、`filtered_lines` 和 `limitations`。

- 每次只识别一页；图片固定 `page=1`。上传只提供元数据，不触发识别。已有文字层先用 `read_file`；扫描页或用户明确要求 OCR 时用 `ocr_file`。
- 同页内容超长：保留 `path/page/result_id`，把 `next_offset` 作为 `byte_offset` 续读。偏移是该页识别文本的 UTF-8 字节，`size_bytes` 是该页文本大小，`source_size_bytes` 是原文件大小。
- `eof=true` 只表示这一页读完；有 `next_page` 时，设置新的 `page`，清空 `result_id` 和 `byte_offset`。只有 `document_eof=true` 才是最后一页末尾。
- 默认返回 16 KiB，最多 32 KiB，完整工具 JSON 仍受 64 KiB 限制；单页识别文字最多 256 KiB，Run 内 OCR 缓存最多 64 MiB，源文件最多 10 MiB。
- 空识别结果成功返回空文本、空置信度及限制说明，不把它当作“确定空白”。置信度是引擎分数，不是保证。

续读复用容器私有缓存，缓存按文件内容、页码和配置绑定，不存入可上传的工作区。文件或配置变化返回 `ocr_result_changed`；容器被清理、过期后旧游标返回 `ocr_result_expired`，需从该页重新读取，绝不静默重识别后拼接旧文本。每个 Run 的沙箱独立，不共享识别缓存。

## 停止、快照和错误

工具沿用 `tool.started` / `tool.completed` / `tool.interrupted`，结果和最终回答由现有 SSE 展示、存储及重放。主动停止或超时终止整个执行沙箱，包括 PDFium/Paddle 原生执行；确认清理后才记录 Run 终态。会话原文件和已完成的事件继续保留。SSE 重连和后端重启后的已完成 Run 回放不重新运行 OCR。

Run 快照记录 OCR 工具定义、超时、版本及沙箱中的 OCR 配置。排队 Run 执行前检查配置一致性；部署配置变化时，旧排队任务返回 `configuration_unavailable`，不会套用新参数偷偷执行。快照不保存模型密钥，也不是模型权重和原文件的备份。

结构化错误包括 `ocr_disabled`、`ocr_unavailable`、`ocr_model_missing`、`ocr_failed`、`invalid_image`、`invalid_document`、`invalid_page`、`ocr_pixel_limit`、`ocr_page_limit`、`ocr_text_limit`、`ocr_cache_limit`、`ocr_result_changed`、`ocr_result_expired`。路径穿越、符号链接和特殊文件继续按原文件工具规则拒绝；动画、多帧图片明确拒绝。原始推理异常不会进入模型结果。

## 验证

```sh
uv run pytest -q tests/test_ocr_tools.py tests/test_ocr_runs.py
R_AGENT_TEST_OCR=1 uv run pytest -q tests/test_ocr_live.py
```

第一组使用真实图片/PDF 解码和确定性的推理替身，覆盖分页、资源边界、配置、快照、重连、停止和超时。第二组需要本机 OpenSandbox 与新镜像，真实调用 PaddleOCR 识别中英文图片和两页扫描 PDF，经 Agent 工具流程输出最终回答、销毁容器并验证重启后回放，同时验证识别中主动停止；只有聊天模型响应被替换。中文样本默认使用 macOS 黑体或 Linux Noto Sans CJK，也可通过 `R_AGENT_TEST_OCR_FONT` 指定本机中文字体文件。

执行详情中的 OCR 结果按 JSON 格式展开；分页截断会明确提示，停止识别显示“读取已中断，未获得完整结果”。

参考：[PaddleOCR 3.x Python API](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/OCR.html)。
