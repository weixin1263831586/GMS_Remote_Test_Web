# 公共 PDF 文档解析

知识空间上传、更新版本和受限规范导入，以及 Redmine PDF 附件分析，统一调用 `foundation.document_parser.parse_pdf_markdown`。普通 HTML、DOCX、Markdown 等格式仍保留既有解析入口及安全约束。前端沿用统一 Markdown 渲染器，不在浏览器解码 PDF。

- Docling 结构化解析 + RapidOCR（中文模型兼容英文）+ CPU ONNX Runtime；禁止远程推理。首次使用需要本地模型缓存（允许下载模型权重，不上传原文），离线部署应预先准备模型。
- 发现 U+FFFD、私用区、CID 标记或控制字符时，对对应原始页强制 OCR；复检失败、页码缺失、超限、解析失败时拒绝导入，更新版本也不会覆盖原文。
- 保留原始 PDF 与物理页码。空白/无可识别文字的页面不编造内容。真实图片按版本绑定的资源保存；原生文字层明确证明的误判标题与技术测试树可恢复为文字，不能确认的图像仍保留。
- 默认限制 100 MiB、500 页、500 万字符；重用模型并串行化转换。单次 Docling 转换超时 600 秒；这不是整个上传请求的 SLA。
- 既有 PDF Markdown 和索引不会被自动替换：使用知识空间“更新版本”提交同一原始 PDF 后，沿既有版本与索引机制重新构建。不要直接删除乱码字符或让 LLM 猜测技术数值。
- 安装：在系统实际使用的 Python 环境执行 `python -m pip install -r requirements.txt`。模型首次加载及全仓库依赖兼容性应在 Runner 上验证。
- 专项测试：`python -m pytest features/knowledge/tests/test_document_parsers.py -q`。这些单元测试使用替身验证质量门禁，不代表实际 OCR 字符准确率；需另行用 Rockchip 原文逐页核对。

## 原生文字保真

Docling 提供版面、表格和阅读顺序，PDFium 在同一页、同一坐标区域内提供原生文字证据；只在字符序列（忽略空白与下划线）一致时恢复空白、下划线与代码行分隔，不猜测不同数字、字母或操作符。独立宏赋值及明确误判的文字区域可恢复为代码或标题；无可靠原生文字层的扫描页继续使用 RapidOCR。对带图片、图注或不确定语义的区域保留原结构，不对 Markdown 做全局替换。

## 结构化证据

新导入与重新解析在同一数据库事务内保存 Docling JSON、逐页 Markdown 字符范围及 OCR 覆盖页，按所有者、文档、原始文件哈希与 Markdown 哈希隔离。旧正文与旧版本不能误用新坐标。原生 JSON 中被 OCR 覆盖的页仅用于诊断，不得作为检索证据；以 pages 中 selected 指定的结果为准。物理页码保留在存储正文及证据范围中，知识空间阅读器和文档大纲不再显示合成的页码标题；复制与下载 Markdown 同样排除这些标题（代码围栏内文字不受影响）。

## 批量重新解析与实机验证

使用控制器可信 OS 账号运行 `python -m tools.scripts.maintenance.reparse_pdf_documents --db data/knowledge/knowledge.sqlite3 --attachments data/knowledge/attachments --owner 'public knowledge' --space public_knowledge`。默认只读预览；确认结果后显式加 `--apply` 更新正文、版本和索引。失败逐文档报告，不覆盖旧正文。可用 `--after` 和 `--limit` 继续批次；授权规范必须通过原授权导入流程处理。Runner 专项工作流使用实际 Docling/RapidOCR 模型验证文字层及扫描件，并只读预览公共知识库原始 PDF。日志不输出正文或原文件路径。测试成功不代表对技术数字、表格、图片的人工逐项对照通过。

## Python 运行环境与安全边界

Web 服务保留 Python 3.10 基线；Docling 的传递依赖安全修复版本要求 Python 3.11+，因此 Python 3.10 不安装 Docling。使用服务账号运行 `bash scripts/deployment/install_pdf_runtime.sh` 创建 `.venv-pdf`。优先复用已有解析环境或系统 Python 3.11+（含 venv/ensurepip）；如果缺失，则通过临时引导环境安装固定版本 uv，自动下载独立 Python 3.11 到解析虚拟环境内的 .managed-python 目录，不修改系统 Python 或 PATH。引导仍需要系统 python3-venv 及可访问 PyPI、Astral Python 分发源和 OCR 模型源的网络；离线部署可通过 GMS_PDF_BASE_PYTHON 指定预装解释器。显式设置 GMS_PDF_BASE_PYTHON=managed 可强制首次安装使用独立解释器。如采用非默认路径，设置服务环境变量 `GMS_PDF_PYTHON` 为独立环境的 Python 可执行文件。3.11+ 控制器可直接使用 requirements.txt 安装的解析依赖，也会优先使用已配置或已安装的独立解析环境。解析解释器须为正式发布的 Python 3.11 或更高版本。预发布解释器被识别为依赖不可用。3.10 控制器通过统一解析接口调用本地隔离子进程，限制运行时间和输出大小，不将原文打印到日志。尚未接入编译发布包的独立解析环境安装流程；旧部署运行 `./restart_services.sh --install-pdf-runtime`，在停止服务之前由 Web 服务账号安装并实测本地解析环境；失败则保留现有服务。替换不兼容的旧虚拟环境时，安装器保留原目录，并在安装或解析测试失败时恢复。普通重启不自动联网安装，只在停止服务前只读预检解析环境（`GMS_PDF_PYTHON` → `.venv-pdf` → 服务解释器自身的 Python 3.11+ 与 Docling），缺失时告警但不阻断重启。源码安装流程在主解释器无法导入解析依赖时创建独立解析环境。解析依赖缺失或解释器不可用时，知识空间上传及版本更新返回 HTTP 503，而非把环境故障误报为 HTTP 400。

## PDF 图片与区域证据

Docling 生成图片后按内容哈希写入版本绑定的资源清单，Markdown 使用受控相对路径；知识空间复用现有资源解析器与原始附件下载权限校验。历史版本使用对应版本的资源，禁止把原生失效 OCR 页误当证据。私人助理检索及显式读取附带物理页码；仅当所选 Docling 文本块在未脱敏原文中唯一精确匹配且坐标有效时返回区域坐标，不能匹配时只返回页码。复杂表格、跨页图注和 OCR 识别准确性仍需实际验证。图片资源不进入模型视觉理解链路。

Runner 新增 `--verify-index`：使用只读生产原文和旧正文在独立临时库执行真实更新版本、全文索引、图片资源校验与跨 Owner 隔离，并通过 Playwright 真实上传、阅读原生及扫描 PDF。专项 Runner 从 Python 3.10 使用正式安装脚本创建独立解析环境，验证缺少系统 Python 3.11 的安装路径。测试数据与生产数据库分离；未执行生产 `--apply`。


专项回归 `tools.scripts.testing.audit_rockchip_pdf` 按用户上传原文件 SHA-256 从控制器原始附件中定位 88 页文档，仅只读复制到临时目录；对第 17、20、21、39、80、81 页进行定点核验，并检查物理页完整性。只输出检查项及布尔结果，不上传原始 PDF 或正文。若原件缺失、哈希不同或任意检查失败，专项不通过。该回归不能替代全 88 页语义、表格和图片人工对照。
