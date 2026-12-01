# Literature Harvester

一个在本机运行的文献研究工作台。用自然语言描述想了解的问题，DeepSeek 将需求拆成需要证据回答的子问题。每轮检索后，Agent 根据实际题录和可读的开放全文判断已知信息与缺口，再决定下一步。工作台保留每轮判断、论文版本、字段出处和可核对的引文。

## 启动

需要 Python 3.11 或以上版本和 uv。下载或克隆仓库后，在仓库根目录创建本机配置。

```bash
uv sync --locked
cp .env.example .env
```

在 `.env` 填入自己的 `DEEPSEEK_API_KEY`。如果已有环境变量或 macOS 钥匙串配置，可直接运行启动命令并省略 `--env-file .env`。

```bash
uv run --locked --env-file .env uvicorn harvester.app:app --host 127.0.0.1 --port 8765
```

打开工作台，在对话输入框提交研究需求。左侧打开历史会话和配置，中间显示研究计划、每轮工具调用及结果，右侧查看证据覆盖。 [本地工作台](http://127.0.0.1:8765) · [配置页](http://127.0.0.1:8765/settings)

工作台面向本机单用户，请保持默认监听地址 `127.0.0.1`。会话、SQLite、缓存 PDF 和从馆藏导入的附件保存在 `data/`，或由 `HARVESTER_DATA_DIR` 指向独立本地目录。首次启动会自动建库，历史列表为空。

### 实时研究

实时研究需要 DeepSeek API 密钥和可访问的学术来源。把密钥设为 Uvicorn 进程的 `DEEPSEEK_API_KEY`。macOS 也可以通过「钥匙串访问」添加密码条目，服务名为 `com.literatureharvester.deepseek`，账户名为 `api`。后端使用密钥请求模型，浏览器显示服务状态和模型名。DeepSeek 接收研究需求、相关题录和所选的开放 PDF 文本片段，用于拆解、筛选与补查。 [DeepSeek API 文档](https://api-docs.deepseek.com/)

| 环境变量 | 用途 |
| --- | --- |
| `DEEPSEEK_API_KEY` | DeepSeek 密钥，未设置时在 macOS 查询登录钥匙串 |
| `DEEPSEEK_MODEL` | DeepSeek 模型，默认为 `deepseek-flash` |
| `OPENALEX_API_KEY` | 可选，供 OpenAlex 检索、引用数核查和开放 PDF 副本查询使用，优先于配置页保存的密钥 |
| `HARVESTER_CONTACT_EMAIL` | 可选，增加 Unpaywall DOI 开放副本查询，也用作 Crossref 请求的联系信息 |
| `HARVESTER_DATA_DIR` | SQLite 与 PDF 缓存目录，默认为项目下的 `data/` |

在对话框中直接描述主题、关注方向和想看到的证据。例如「请调研 2023 年以来 RAG 的文档切分方法，重点比较语义切分与固定长度切分的检索指标」。年份和目标篇数都可以按需写在需求中，未指定的年份边界保持开放。

- **普通模式**通常在计划生成后直接开搜。范围有影响纳入结果的歧义时，先展示需求确认卡，通过简短选项确认。研究开始后仍可查看所采用的范围和条件。
- **计划模式**发送后，任务在计划生成后暂停。可以修改精确日期、榜单篇数、文献类型、必检来源、全文读取权限和各子问题的证据条件。保存草稿后可确认启动。
- **历史任务**可重开研究记录。中断后可继续，已保存的观察与预算沿用原任务，研究轨迹会显示停止原因。

### 来源与配置

配置页可设置新会话默认勾选的文献来源、修改 DeepSeek 模型名和填写 Unpaywall 联系邮箱。在底部输入框展开「检索来源」，可为本次会话单独勾选来源，至少选一个。提交时保存这次选择和模型，联系邮箱供后续 PDF 查询读取。DeepSeek 密钥从环境变量或 macOS 钥匙串读取。

要使用 OpenAlex 账号额度，可将账号中的 API Key 填入 `OPENALEX_API_KEY`。macOS 也可从工作台「配置」保存到系统钥匙串。OpenAlex 请求可并发发送。遇到 HTTP 429 时，题录、引用数和 PDF 副本查询共用冷却时间，优先遵循服务端的 `Retry-After`。当日额度耗尽或需要长时间等待时，任务暂停使用 OpenAlex，并继续处理其他来源。 [OpenAlex 认证与限流](https://help.openalex.org/api/authentication/)

| 检索来源 | 适用范围 | 默认 |
| --- | --- | --- |
| [arXiv](https://info.arxiv.org/help/api/user-manual.html) | AI、数学、物理等预印本，保留可核对的修订号 | 启用 |
| [Crossref](https://www.crossref.org/documentation/retrieve-metadata/rest-api/tips-for-using-the-crossref-rest-api/) | DOI、正式版元数据与来源提供的版本关系 | 启用 |
| [OpenAlex](https://help.openalex.org/api/searching/) | 跨学科发现，补充题名、摘要及出版信息 | 启用 |
| [Europe PMC](https://europepmc.org/RestfulWebService) | 生命科学及生物医学，补充 PubMed、PMC 等题录 | 启用 |
| [DBLP](https://dblp.org/faq/13501473.html) | 计算机科学会议及期刊 | 关闭 |
| [中国知网](https://libproxy.ruc.edu.cn/ermsClient/eresourceInfo.do?rid=114) | 使用本机 Chrome 的机构会话检索中文题录，每个检索式返回首屏 | 关闭 |

首轮同时查询勾选的全部来源，每个来源独立检索。「检索与判断」显示各来源的题录请求用量。点击来源可以查看检索式、返回的题录、初筛结论和理由，并打开对应论文版本。后续由主 Agent 根据各来源的证据选择补查、翻页、读 PDF 或收尾。

允许读取全文时，系统会并行核读与必查证据缺口相关、已经纳入且有开放副本线索的候选论文，同一作品每批选一个版本。开放许可和版本核对通过后，用 DeepSeek 按缺口和论文语言提出的短语在本机检索 PDF 的可提取正文，最多扫描前 120 个物理页，将最相关的原文片段和页码交给下一轮判断。首次未命中时可返回开头片段辨认术语，之后可用新词再扫描一次。需要补足命中片段的上下文或核对具体预览时，才按页补读。大批量核读时，送入模型的片段会适当缩短，已提取的原文片段保存在任务记录中。新任务的 PDF 版本数随符合条件的论文数增长，历史任务沿用各自保存的额度。

### 人大馆藏全文

中国知网是可选来源，当前集成面向有中国人民大学订阅权限的用户，需要本机 Google Chrome。在底部输入框的「检索来源」勾选「中国知网」后，首次查询会按需打开专用 Chrome。本人通过机构入口完成认证后，后续查询可复用该浏览器的会话。遇到登录失效或知网安全验证时，工作台保存进度并提示处理。 [人大馆藏获取 SOP](RUC_LIBRARY_SOP.md) · [人大数据库使用常见问题](https://libproxy.ruc.edu.cn/ermsClient/eresourceInfo.do?rid=900)

知网题录可从结果表的「获取馆藏 PDF」进入对应论文版本，再发起「获取本篇馆藏 PDF」。工作台复用专用 Chrome 的人大机构会话，核对单篇论文，使用知网官方 PDF 下载按钮并校验文件。知网明确要求安全验证时会打开官方验证窗口。本人处理后可手动重试本篇。获取成功后，可从结果表或论文详情下载本机 PDF。也可以在知网官方页面下载后手动导入对应版本。知网 AI Link 使用独立的 API Key。 [知网 AI Link](https://mcp.cnki.net/guide)

## 研究循环与 SOCM

1. **需求和计划。** DeepSeek 把请求整理为目标、范围、约束和带预期证据的子问题。计划模式由用户确认当前修订版。
2. **分派与初筛。** 主 Agent 依据覆盖缺口安排检索、翻页或读 PDF。多个来源可独立查询时，各来源子 Agent 同时检索，并用 DeepSeek 根据该来源的题名与摘要做初筛。程序校验来源、分页、年份约束和各来源预算，各来源独立提交结果。遇到知网认证，已完成的其他来源可以在恢复时复用。
3. **汇总与判断。** 主 Agent 读取各来源的结果与初筛建议，按 DOI、arXiv 标识及来源给出的版本关系归组。已完成且无分歧的初筛可随本轮决定保存，主 Agent 可改判，并负责评估缺少初筛、来源意见不一致或需要核对范围的候选。它核查证据出处，统一更新证据覆盖，再决定补查、读取开放 PDF 或结束。重复检索、重复索引 PDF 或重复读页会在执行前被拦截，筛选与证据评估照常保存，主 Agent 会看到已查检索式、可用分页和 PDF 进度，据此调整下一步。来源空结果、失败或限流也反馈给主 Agent。
4. **收尾。** 程序检查必查问题和约定的交付目标。可执行的补查先处理。题录或模型额度不足、来源受限、补查停滞时，保存部分结果并记录具体原因。

点名必须纳入的论文进入独立清单，显示定位状态和命中的版本。系统按 DOI 或题名、作者及年份查找这些论文，专题检索式改写后仍保留清单。跨学科或双语研究先覆盖不同方向，并可围绕已有论文，在启用 OpenAlex 时各抽查一页参考文献和后续引文。独立检索和引文补查计入对应来源的题录预算。

| SOCM 部分 | 在工作台中的对应内容 |
| --- | --- |
| Frontier | 待执行动作、检索或分页位置，以及题录请求和模型调用进度 |
| Evidence | 按作品归组的论文版本、来源题录和可回到原文的观测引文 |
| Coverage Map | 工作台的「证据覆盖」按 E1、E2 等编号展示子问题的预期证据、状态、缺口、判断依据和引文，可回看每轮决策时的快照 |

「证据覆盖」按计划中的判据显示「完全满足」「部分满足」「不满足」。待检索、核验中断和冲突单独标记。独立的模型调用根据已确认的条件合并核验各轮引文，部分满足会显示已核实的引文和剩余缺口。新一轮没有取得证据时沿用仍可核对的判断。已引用的论文被重新排除时，复核其余引文。有与必查缺口直接相关的可读候选时，优先给尝试较少的缺口补充阅读。点击引文可查看原题录、论文版本或 PDF 物理页。年份和来源分布用于观察纳入文献的范围，同一个作品组可以出现在多个来源中。

### 影响力榜单

例如输入「2025 年 6 月至今最具影响力的未来心智与文化论文 Top 20」。Agent 将篇数和日期写入计划，按主题筛选论文，核查论文版本是否在日期范围内。启用 OpenAlex 时，用本次题录中的引用数及最多 4 次额外的 DOI 或 OpenAlex ID 批量核查构建榜单。真实的零引用参与排序，缺少指标或无法核实日期的候选在结果中说明。榜单按本次可核实的 OpenAlex 引用数排序，显示指标来源和获取时间。引用数受学科、发表时间和来源收录范围影响。榜单不足目标篇数时显示实际交付量。 [OpenAlex 引用字段](https://help.openalex.org/data/works/attributes/)

## 版本、全文与预算

- 同一规范化 DOI 的题录合并，同一 arXiv 基础 ID 的多个修订版归到一个作品组。正式版与预印本在有共同标识或显式关系时归组，各版本保留独立题录和字段出处。相似题名标记为疑似重复。榜单任务默认按榜单的顺序和版本导出。普通研究导出已纳入的作品，BibTeX 优先选已纳入的正式版。JSONL 保留各版本和出处，榜单任务另有排名和引用指标。
- 检索期间分批核验已纳入及被证据引用的题录，优先核对必纳文献。按 DOI 查登记题录，或使用来源提供的稳定文章标识。每批最多处理 4 篇，收尾阶段核验剩余交付文献，最多 75 秒。每个任务最多发送 96 次题录核验请求，其中检索阶段最多使用一半。单次请求的超时上限为 10 秒，临时网络故障或超时可重试一次，遇到限流按来源要求延后。每篇核验结果单独保存。论文详情显示核验依据、链接及可确认的各版本日期，字段差异保留各来源原值。
- 勾选中国知网时，进入收尾核验范围且缺少文章入口的题录可按完整题名补定位。每个论文版本最多补查一次，每次研究最多补查三篇，收尾补定位最多等待 60 秒。知网后台检索提交至少间隔 8 秒。补定位结果记在核验详情中。结果列表先展示已核验且无字段差异的题录，接着按有字段差异、缺文章入口、待核验或核验超时、题录有冲突的顺序展示。
- 「获取 PDF」优先为指定版本核验开放许可并缓存文件。无法缓存时，检查 arXiv、Europe PMC 或通过 DOI 发现的 PDF 候选。通过 PDF 文件头检查后显示「直达 PDF」，没有可核验的 PDF 则保留「查看来源」。 [Crossref 全文链接](https://www.crossref.org/documentation/retrieve-metadata/rest-api/text-and-data-mining-for-researchers/) · [OpenAlex 开放副本字段](https://help.openalex.org/data/works/open-access/) · [Europe PMC REST API](https://europepmc.org/RestfulWebService)
- 许可经核验为 CC0、CC BY 或 CC BY-SA 且版本明确时，系统可缓存 PDF，每份不超过 25 MiB。arXiv 通过 OAI 核查修订版。DOI 副本的许可和版本来自 OpenAlex 或配置了联系邮箱的 Unpaywall。缓存后，用户可下载文件，Agent 可先索引最多 60 个物理页，或单次读取最多 4 个指定页。全文证据带来源 URL、版本、物理页和文件 SHA-256。 [arXiv 元数据与许可](https://info.arxiv.org/help/oa/index.html) · [Unpaywall 开放副本字段](https://unpaywall.org/data-format)
- 新建实时研究时，每个启用的来源各有 10 次题录请求额度。检索、翻页和普通重试各扣一次对应来源的额度。任务模型调用上限为 `12 + 20 × 来源数`，包括计划、初筛、主 Agent 决策、独立证据核验和模型重试。单来源在同一批次最多执行一个请求，arXiv 元数据请求串行发送，至少间隔 3 秒。同一文件的多次读取共享 PDF 缓存。 [arXiv 使用条款](https://info.arxiv.org/help/api/tou.html) · [Crossref REST API](https://www.crossref.org/documentation/retrieve-metadata/rest-api/tips-for-using-the-crossref-rest-api/)

## 接口与验证

| 方法与路径 | 用途 |
| --- | --- |
| `POST /api/research` | 创建研究，正文包含 `request` 与 `mode`，模式为 `normal` 或 `plan`。传入 `enabled_sources` 可指定本次首轮并行检索的全部来源。省略时沿用设置来源和自主调度 |
| `POST /api/cnki/session` | 打开本机知网会话浏览器，供用户处理机构登录和安全验证 |
| `GET /api/config` | 查询本机设置、来源目录和模型配置状态 |
| `PUT /api/config` | 按 `revision` 保存来源、模型名与联系邮箱 |
| `PUT /api/research/{id}/plan` | 保存规划版次，正文为 `{revision, plan}` |
| `POST /api/research/{id}/start` | 用已保存的版次开始研究，正文为 `{revision}` |
| `GET /api/runs/{id}` | 查看进度、计划、决策记录、各来源请求用量与初筛详情、证据覆盖和作品列表 |
| `POST /api/runs/{id}/resume` | 恢复中断的任务 |
| `GET /api/runs/{id}/works/{work_id}` | 查看论文版本与出处 |
| `POST /api/runs/{id}/versions/{version_id}/pdf-link` | 核验原站 PDF 直链，返回地址和已知的副本版本、许可 |
| `POST` 或 `GET /api/runs/{id}/versions/{version_id}/pdf` | 获取开放 PDF 或打开已缓存的 PDF。`POST` 可传 `?fallback=true` 在无法缓存时核验原站 PDF 直链 |
| `GET /api/runs/{id}/library` | 查看当前任务的馆藏待取清单和本地附件 |
| `PUT /api/runs/{id}/versions/{version_id}/library` | 保存版本的馆藏与待取状态 |
| `POST /api/runs/{id}/versions/{version_id}/library/cnki-pdf` | 通过人大专用 Chrome 获取指定知网版本的单篇馆藏 PDF。需要人工处理时返回对应的会话状态 |
| `POST` 或 `GET /api/runs/{id}/versions/{version_id}/library/pdf` | 导入或打开该版本的本地馆藏 PDF |
| `GET /api/runs/{id}/export/{format}` | 导出 `bibtex` 或 `jsonl`，研究任务可传 `?candidates=true` 导出候选池 |

```bash
uv run --locked pytest -q
```

测试使用固定样例和测试替身，可以在无需学术源、DeepSeek 凭据或 Chrome 会话的环境中运行。实时研究的展示步骤和既有实验记录见报告演示文档。 [报告演示脚本](DEMO.md) · [运行中的 API 文档](http://127.0.0.1:8765/docs)

## 上游归属

SearchOS 的 SOCM 为本项目提供了持久状态与缺口调度的设计启发。Literature Harvester 独立实现了模型与程序的研究循环、需求拆解、持久化的覆盖快照、文献版本建模、字段级溯源和开放 PDF 页证据。 [SearchOS 技术报告](https://arxiv.org/abs/2607.15257)

arXiv Atom 解析改编自 SearchOS 提交 `0aa92ba` 的 `arxiv-search/scripts/search.py`，补充 DOI、arXiv 修订号以及指向特定修订版的 PDF 链接。 [本项目解析代码](harvester/sources.py) · [上游 MIT 许可](LICENSE-SearchOS) · [上游解析代码](https://github.com/antins-labs/SearchOS/blob/0aa92bab31f6c55bfc69b74459b9a01c6b697a6b/searchos/skills/library/access/arxiv-search/scripts/search.py)

工作台的会话导航、对话输入与检查面板参考 DeepSeek Harness。 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) · [上游 MIT 许可](LICENSE-DeepSeek-Harness)

这两份许可记录对应的上游内容。本项目的原创代码尚未指定项目级许可。
