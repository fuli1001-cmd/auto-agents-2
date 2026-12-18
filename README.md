# auto-agents-2 (aa2)

可恢复的软件开发编排 CLI。使用 Codex CLI 或 Antigravity CLI 完成需求澄清、外部研究、原型、设计、任务规划、实现、独立审查、验证和本地 Git 交付。

## 安装

支持 Linux / WSL2、Python 3.11+、Git 和 Conda。使用独立环境，避免系统 Python、Conda base 和全局 npm 安装。

```bash
conda env create --prefix ./.conda-env --file environment.yml
conda activate ./.conda-env
python -m pip install --no-cache-dir -r requirements-dev.lock
python -m pip install --no-deps --no-build-isolation --no-cache-dir -e .
```

也可在已有 `autoagents` 环境安装。AA2 初始化后的浏览器与依赖下载缓存由共享目录管理。

## 使用

```bash
aa2 init --project ./demo
aa2 doctor --project ./demo
aa2 run --project ./demo --requirements ./requirements.md

# 中断后继续：不要再次传入 requirements
aa2 run --project ./demo
aa2 status --project ./demo
aa2 logs --project ./demo
```

可使用 `aa2 init --project ./demo --from-config /path/to/config.json` 导入 provider 实例、当前 provider、effort 映射和下载代理设置。源文件保持不变。

下载代理设置包括 `download_proxy_url`、`design_reference_use_proxy`、`conda_download_use_proxy` 和 `chromium_download_use_proxy`。再次导入时，源文件明确写出的值会覆盖目标项目的对应设置，包括空地址和 `false`。源文件缺少的字段保留目标项目原值。

`--requirements` 明确表示新的迭代。上一轮未完成时立即返回 `ITERATION_INCOMPLETE`，不读取新需求或切换 provider。没有 `--requirements` 时恢复已有迭代；如果命令启动时上一轮已经成功完成，交互终端会在显示运行指引后询问是否开始新迭代。没有 `--new` 或待启动队列。

已完成项目可直接执行 `aa2 run --project ./demo`，回答 `y` 后描述新需求，无需先创建需求文件。支持多行编辑，回车换行、`Ctrl+D` 提交；空输入不提交，需求上限为 4 MiB。aa2 自动保存原始需求，再通过现有多轮澄清确定规格并进入开发。回答 `n` 或在提交前按 `Ctrl+C` 会退出，不创建新迭代；提交后的暂停与续跑沿用现有机制。一次命令最多以此方式新建一轮，新一轮完成后正常退出。

启动时尚未完成的迭代继续续跑，即使本次完成也不询问新建。显式 `--requirements`、`aa2 resume`、无历史迭代、已取消迭代及非交互终端保持原有行为。

原始文档可以很粗略。aa2 保存原始快照，对话澄清后保存用于设计与开发的规格。接入评估会对照已有规格、源码和证据；全部已满足时返回 `NO_CHANGES`，部分满足时只规划差异。文字相同本身不构成“已实现”的证据。

各阶段只提供当前任务需要的正文、源码和证据，历史记录及大材料通过明确引用按需读取。研究优先提供 URL 锚点对应章节及必要的短链接定义，完整网页仍保留为证据。短必要文本直接内联，避免无必要的补读；适用的共享约束、审批和验收条件始终保留。首包字符数与真实模型用量分别记录，减少字符不代表 token 一定同比下降。相关验证见 [输入选择验收](docs/validation.md#全阶段模型输入选择验收)。

恢复请求的完整引用目录在校验时生成，不重复塞入候选动作和历史许可。旧的大目录、逐用例进度明细和历史观察按需读取，当前故障、审查缺项、允许范围与验收要求完整保留。升级保留原始材料、已完成决策和累计次数；若旧决策已经转人工，续跑仍需回答原有恢复确认，输入优化不会替用户批准。

外部研究支持控制器进程环境中的 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 和 `NO_PROXY`，兼容小写变量（小写优先）；代理地址须使用 HTTP(S)，并支持向目标端口建立 CONNECT 隧道。研究资料域名的全部解析地址必须为公网 IP，代理连接固定到已验证的 IP。默认使用系统解析；若系统返回 Fake-IP，可显式为研究资料配置下面的 HTTPS DNS JSON 解析器，不修改整机 DNS、代理模式或 provider 网络。出现 `Research destination must resolve exclusively to public addresses` 时，检查运行 aa2 的环境中的 DNS 结果；仅恢复浏览器上网或反复输入 `y` 不会解除地址限制。

代理变量必须存在于启动 aa2 的终端环境中；其它终端、工具进程或 provider 的环境配置不能替代控制器环境。可使用 `conda env config vars set --prefix ./.conda-env` 将代理变量保存在项目 Conda 环境，随后重新激活环境。修改变量或升级 aa2 后，先输入 `n` 暂停，再用不带 `--requirements` 的 `aa2 run` 续跑。下载超过总时限时，错误包含操作、域名、时限和代理环境检查提示；其它无文字异常至少显示异常类型。

在项目 `.aa2/config.json` 顶层显式添加 `research_resolver` 可启用独立解析。下面仅为配置格式示例，启用前须自行选择、核对并批准解析服务与全部 bootstrap 公网地址；aa2 不自动添加配置：

```json
"research_resolver": {
  "mode": "https_json",
  "endpoint": "https://dns.google/resolve",
  "bootstrap_ips": ["8.8.8.8", "8.8.4.4"]
}
```

该接口使用有文档的 [Google-compatible DNS JSON](https://developers.google.com/speed/public-dns/docs/doh/json)，不是 RFC 8484 DNS wire API。endpoint 必须为无凭据、query 和 fragment 的 HTTPS URL；全部 bootstrap 必须是显式公网 IP。解析器自身固定连接这些地址，仍以 endpoint 原域名校验证书与 SNI；A 和 AAAA 必须都成功完成，任一地址非公网即整体拒绝，不回退到系统 DNS。解析响应禁止跳转，原资料的每个新连接与重定向继续受原公网地址门禁、TLS、30 秒下载总时限及正文大小限制约束。

省略或设为 `null` 保留原系统解析行为。配置仅作用于控制器的公共 research 资料下载，不改变原生模型工具、需求 URL 下载、浏览器预览或它们的权限。原有代理环境仍适用，CONNECT 目标固定为已校验 IP。解析服务会获知查询域名及连接来源；经配置代理时代理也可观察连接元数据。此配置不证明服务在当前网络可达，不自动批准资料来源或解除已有访问拒绝。新采集附带解析策略指纹和 TCP 地址绑定证据；旧采集保留原证据，不追补为新路由验证成功。修改后需重启 aa2 加载新代码与配置，保留原迭代和待答问题。

模型补丁中的替换文本匹配不到、为空或出现多次时，aa2 会向模型提供失败位置和当前公开文件，最多自动纠正两次，并重新校验整批补丁。原型、文档、任务实现和交付修复均使用此流程；纠错不修改文件范围、验收条件或审批，也不放宽精确匹配。原候选和纠错响应保留，重启继续已有记录。一次纠错耗尽后，任务实现会把保留的失败候选交给恢复决策，决定是否生成新的候选；同一候选的纠错次数不会因重试清零。文件不可读取、provider 无法使用或源码在纠错期间改变时保留现场并等待核对。正在等待旧匹配错误的进程需先输入 `n`，再重新运行 aa2 加载新代码，保留本轮进度。

每次迭代以目标分支的已提交版本为基线。验收通过后自动快进合并到目标分支，并更新项目主目录、准备运行依赖。新空仓库使用 `main`；已有仓库优先采用本地存在的远端默认分支，其次唯一的 `main`/`master` 或唯一分支；有歧义时询问一次并保存选择。

无需切换到 run 分支。交付成功后：

```bash
cd demo
source .aa2/runtime.sh
# 按生成项目的 README 执行启动命令
```

配置可显式指定目标和主分支并发变化的重集成上限：

```json
"delivery": {"target_branch": "main", "max_reintegrations": 2, "max_runtime_retries": 3}
```

工作目录有未提交或未跟踪修改时会等待，请自行提交或移到其它目录后继续。aa2 不自动暂存、重置或包含这些修改。成功后回收内部工作区和 Git 引用，不保留 `aa2/<run-id>` 分支；不会推送远端。当前运行环境、正式规格和验收证据保留。

若源码已合并但环境准备中断，`aa2 run --project ./demo` 继续完成交接。此时 `aa2 cancel` 表示暂停收尾，不回滚主分支。`status` 可查看目标分支、提交、交付阶段和 `cleanup_pending`；清理失败不会撤销成功状态，下次 run 或 gc 会重试清理。

## Provider 配置

编辑目标项目的 `.aa2/config.json`。`providers` 是允许切换的实例集合；`active_provider` 是当前实例。相同 kind 可有多个独立实例。

```json
{
  "active_provider": "codex",
  "efforts": {
    "clarify": "deep", "provider_research": "deep", "prototype": "max",
    "design": "deep", "plan": "max", "implement": "deep",
    "review": "balanced", "verify": "balanced", "readme": "balanced",
    "recovery_diagnosis": "max", "decision": "deep"
  },
  "providers": {
    "codex": {
      "kind": "codex",
      "binary": "codex",
      "environment": {
        "CODEX_HOME": "~/.codex",
        "CODEX_API_KEY": null,
        "OPENAI_API_KEY": null
      },
      "profile_map": {"balanced": "balanced", "deep": "deep", "max": "max"},
      "extra_args": []
    },
    "antigravity": {
      "kind": "antigravity",
      "binary": "agy",
      "profile_map": {
        "balanced": {"model": "YOUR_MODEL", "effort": "medium"},
        "deep": {"file": "profiles/agy-deep.json"},
        "max": {"model": "YOUR_MODEL", "effort": "high"}
      },
      "extra_args": []
    }
  }
}
```

Codex 字符串 profile 使用 `$CODEX_HOME/<name>.config.toml`。其他 provider 可以使用内联 profile 或相对配置目录的 JSON 文件。level 是任意配置名称，不会被 aa2 擅自转换成某个模型。

故障独立诊断使用 `efforts.recovery_diagnosis`，默认映射到 `max`；决策代理使用 `efforts.decision`，默认映射到 `deep`。具体模型和实际思考深度以对应用户 profile 为准。普通审查仍用 `review`。缺少所选 profile 时报告配置错误，不回退到普通审查深度。

`environment` 中 `null` 移除继承变量，空字符串保留。`extra_args` 是 argv 数组，支持模型、effort 和兼容的模型配置覆盖；输出协议和权限参数受保护。

`antigravity` 的 `extra_args` 还支持会话级计费开关，例如 `["--settings", "{\"useG1Credits\":false}"]`（也支持 `--settings=...`）。只允许这个键和严格 JSON 布尔值，拒绝文件路径、重复键、重复 `--settings` 及其他设置；provider 和 profile 合并后统一检查。省略时沿用原生 CLI 行为，不把缺省值视为 `false`。显式设置随执行指纹绑定，通过 argv 传给 CLI，不改写原生配置或工具权限。

```bash
aa2 run --project ./demo --provider antigravity
aa2 provider use codex --project ./demo
```

显式切换和成功故障切换会保存 active provider。模型从配置获得，不自动升级。审查默认使用当前 provider 的新会话。原生 provider 的配置及认证输入在受控会话目录中使用，不改写全局模型设置。

填写明确的 `model` 可启用对应模型家族的 prompt 适配；模型留空时遵从 CLI 默认，使用通用 prompt。两种 CLI 都从标准输入接收需求，避免较长文档超过进程参数长度限制。

## 自动恢复与停止

新项目及旧项目续跑默认启用自动决策，复用当前 provider，无需新增 API 账号。`.aa2/config.json` 可保留以下设置：

```json
{
  "automation": {
    "enabled": true
  }
}
```

每次失败都进入恢复评估。控制器先处理规则明确的首次补采、构建复验及已校验的局部恢复；需要权衡或重复尝试时，由决策代理根据故障、历次方法及结果、业务与工程进展和累计消耗选择下一步。可选动作包括诊断、复验、范围内修复和局部计划修订。每份授权只覆盖具体动作及必要验证；结果出来后重新评估。

生成及验收阶段不再按累计次数强制停止。`execution.max_rounds`、`execution.max_diagnosis_rounds`、`execution.max_stalled_rounds`、`execution.max_stalled_replans`，以及 `automation.max_implementation_rounds`、`automation.max_diagnosis_rounds` 兼容读取并保留原值，但不再作为这些阶段的停止条件，配置中显式填写的数值也一样。第 21 轮仍可由决策系统批准；没有进展也不直接转人工。累计次数与 token 持续记录，不保证在固定消耗内结束。发布后恢复保留自己的日志、预算和人工边界。

任务阶段遵循共同合同：必要材料与真实授权 → 只读生成候选 → 适用的受保护测试/配置独立审查 → 应用 → 环境准备 → 执行检查 → 实现验收。自然语言计划不能把候选审查结果提前到候选生成之前，也不能新增控制器没有的回执门禁。必要历史材料缺失仍须解决；未知阻塞先诊断。已批准条款若确有时序错误，可通过 `timing_corrections` 正式局部修订：精确对应旧条款，结构化检查、命令、用例下限、范围及最终合同保持不变，独立审查逐项判断实质义务和用户要求的顺序是否保留。语义判断可能出错，不是控制器对任意文字等价的证明；实际候选和最终验收仍须完成原有检查。

阶段合同以版本和内容摘要绑定的控制器记录提供给恢复角色，引用目录与实际输入一致。它只解释执行时序，不能代替项目事实或验收证据；未知、伪造及过期引用仍拒绝，时序修订激活也核对该绑定。

同一故障、源码和实际材料下，两次通过协议校验但没有形成可执行结论的诊断，或两次被拒的时序修订，会排除对应自动动作。决策仍可选择其他有效动作；若无法选择则保存原因并暂停，不生成一个可批准无限重复的通用确认。改写理由、调用次数和重启不刷新这条路径；真实依据变化才可重新评估。已有许可和人工问题保持原义，关闭自动决策时的真实人工授权边界不受替代。诊断格式、引用或范围校验失败继续使用原来的纠正和恢复授权流程。这是针对相同依据的重复路径限制，不是恢复旧的累计轮次上限。

业务进展比较固定验收项的历史最好成绩；工程进展分别记录候选补丁应用、环境准备、构建产物及检查证据是否有效。同一里程碑不重复记功。诊断完成、改换措辞、增加简单测试、退步后恢复都不能伪造业务进展；工程进展也不能代替测试、类型检查和独立审查。环境或补丁阶段的失败不再算作缺少检查报告。

决策可以批准相同输入的新一次复验，但必须形成新的许可；重启同一动作复用已有许可及结果。自动授权标记为 `rule` 或 `agent`，不伪造人工回答。`aa2 status` 显示当前策略、旧次数配置不生效的标记、恢复轮、动作许可、历史计数及工程进展。

`aa2 status-history --project ./demo` 分页列出恢复和决策记录、问题账本、检查观察与交付记录的键和展开大小。用 `--after` 传入上一页的 `next_after`，或用 `--key` 读取指定记录，例如 `--key issues`。两个命令均支持 `--run` 选择迭代。

生产检查通过但原型图片仍有待补证事项时，恢复决策可选择 `prototype_recheck`。控制器重采已批准原型的浏览器证据并独立复核，再验收保留的任务候选；内容与动作不变时沿用原始人工批准。截图保持原视口，页面较长时附加带滚动位置的完整截图。补证失败仍保留现场，不凭生产测试数量关闭原型问题。

技术恢复有可核验的下一步且授权有效时自动执行。决策请求最多一次响应和一次格式修正。缺少有效依据时，程序保存进度和失败记录，以非零退出码停止。请根据错误说明处理后，用原项目续跑。业务取舍、原型人工审核、权限变化和发布后的例外处理仍需真实授权。旧版已提交的答复保留原范围，`n` 只表示暂停。

只有观察到外部服务可能临时中断，且能安全重试当前请求时，程序才会询问是否重试。提示会说明步骤、服务、HTTP 状态或连接故障等依据。选 `y` 仅重试这次请求，选 `n` 保存进度并暂停。认证失败、权限拒绝、回复不合格和结果不明时不会给出这个选项。`aa2 status` 在 `questions` 中列出可交互问题，专用恢复命令引用的旧记录编号列在 `recovery_records` 中。

`automation.enabled=false` 关闭新的模型决策，确定性规则仍可执行，缺少执行依据时保留现场并报错。升级到状态版本 7 时先备份数据库，保留历史计数、候选、人工记录和有效结果；旧程序拒绝处理新状态版本。旧的待答停滞问题在新的有效授权提交后失效。显式暂停需要用户续跑；运行中的进程不会热加载代码，请先暂停，再执行不带 `--requirements` 的 `aa2 run --project ...`。

## 对话与审批

选择题只接受提示中的 `y/n` 或数字，按回车确认；空输入和非法选项不会推进流程，批准没有默认选项。长文本按回车换行、`Ctrl+D` 提交，支持多行粘贴、方向键移动、Home/End、Backspace/Delete 和跨行删除。输入期间动态日志暂停刷新。

非交互运行保持等待，可在另一终端操作（选项以当前问题为准）：

```bash
aa2 status --project ./demo
aa2 respond --project ./demo --answer '补充的业务规则'
aa2 respond --project ./demo --answer-file ./feedback.txt
aa2 respond --project ./demo --request QUESTION_ID --artifact ARTIFACT_HASH --answer 1
```

AA2 首次生成一套完整交互原型。桌面、手机浏览器检查和独立审查通过后，待答问题给出本地版本目录，可以打开页面试用、查看截图。终端、微信和 `aa2 respond` 的菜单显示操作目标，例如 A1。选择「采用」即验收这一版并继续开发。「修改」从指定版本分出修订。「重新设计」从本轮项目基线开始，可按现有需求自由设计，也可填写新方向。有多个版本时，先在答复菜单切换目标，再采用或修改历史版。需要改变所有版本的产品要求时，选择「变更所有版本适用的产品需求」。

`aa2 status` 显示当前版本、历史关系、问题编号、选项和审批指纹。脚本操作版本菜单时同时指定 `--request` 和 `--artifact`。暂停后正常续跑可重新打开预览。已封存并有完整审查记录的旧待验收原型可直接作为首版。切回历史版时，需求变化会触发复核；项目基线或允许修改的路径发生变化时，菜单会提示是否基于旧版制作适用的修订。完成验收与交接后，AA2 自动清理未选版本中可释放的工作文件，并保留选定版本及恢复所需材料。

### 原型检查和修订

`expect_text` 对比元素的完整可见文本，忽略首尾空白、连续空白的差异、零宽空格和软连字符。需要局部匹配时，应选择具有独立语义的子元素。异步操作要核对旧响应实际返回后的状态，编辑后取消要重新检查原值。

自动修订可以只提交需要替换的断言和新场景。AA2 依据封存的上一候选还原完整动作，依旧执行全部路由的桌面和手机检查。已有验收日程时，独立审查按本阶段具体条款登记缺陷。补审优先提供待核条款、相关路由和历史异议，完整材料仍可查阅。大型内嵌媒体在代码阅读副本中以索引代替，原型原件和实际浏览器输入保持完整。

当需求允许本地模拟时，原型应说明支持哪些示例、服务返回什么结果，以及如何处理不支持的输入。例如，修改受阻方案时，用户应能看到原因、编辑、取消并确认有效变更。原方案或无关修改不能绕过阻塞。通用文本理解等能力按验收日程在应用中验证。反复出现同一交互问题时，AA2 会核对封存源码、双端实际操作和后续验收条款，防止仅靠更换示例措辞反复重画原型。

### 原型的设计参考

需要新设计时，AA2 先从固定版本的 `VoltAgent/awesome-design-md` 目录提名合适的候选，通常 3 到 5 个。模型阅读取得的文档和可用预览，再根据使用人群、主要操作、信息密度、语言和屏幕尺寸比较优缺点。主参考统一视觉风格，最多两个辅助参考补充具体交互。局部修改优先保留项目已有风格。

若有两个值得比较的视觉方向，AA2 会固定交互方式，让两张关键页样稿加载后直接展示同一状态，独立比较桌面和窄屏截图，再生成一套完整原型。审批页面列出该版实际采用的来源、取舍、适配说明、可用的本地文档和参考截图，以及采集缺口。历史版本沿用各自封存的材料。

审批页面的「关键交互」列出影响主要任务的操作方式、双端备选方案、选择依据、代价和独立审查观察。例如，同一表单预估并确认仍可采用弹窗或页内展开。AA2 会考虑打开后列表是否移位、关闭后能否回到原处。用户明确指定了交互方式时，按该约束设计。缺少合适的公开说明时，列出依据局限。只有关键取舍仍难以判断时，才额外制作同一视觉风格下的两个交互样稿。

交互样稿可分别演示打开、编辑、取消和返回，按状态查看两种视口的截图。窄屏模拟无法证明真机软键盘行为。视觉和交互样稿各最多重画一次，交互修订保留已选视觉方向。样稿无法分出优劣时，审批页会列出未决意见，初选方案仍需经过完整原型的双视口验证、独立审查和用户验收。

[交互参考目录](src/auto_agents_2/interaction_catalog.py)按表单、弹窗与面板、导航、数据操作、反馈和无障碍组织公开资料。AA2 在本地按中英文场景检索，模型无需记住文档网址。例如，「创建作品」可匹配 [Carbon v10 创建流程](https://v10.carbondesignsystem.com/community/patterns/create-flows/)和 [Fluent 2 抽屉指南](https://fluent2.microsoft.design/components/web/react/core/drawer/usage)，「弹窗焦点恢复」可匹配 [WAI-ARIA 模态对话框指南](https://www.w3.org/WAI/ARIA/apg/patterns/dialog-modal/)。审批页分开展示检索结果、实际引文和采集缺口。规范只作设计参考，当前产品的取舍仍需结合任务和浏览器实测说明。

已在等待验收的旧版本保留原有记录。要把新的交互研究用于该原型，在验收菜单选择「修改」并填写希望调整的交互。也可选择「重新设计」重新选型。浏览旧版不会自动改写它的设计或审批。

部分文档缺失时可比较其余材料。候选文档全部获取失败时，AA2 会提示可用操作，包括重试可恢复的失败、保存进度或选择原创设计。若用户明确要求的来源缺失，AA2 会等待处理。修正 `.aa2/config.json` 的 `design_reference_use_proxy` 和 `download_proxy_url` 后选择重试即可复用已取得的文档。已有审核版本保持原样，想重新选型时可在审核菜单选择重新设计。

### 显式准入已批准的原型

当目标迭代已准备好原型文件，且希望沿用另一 AA2 项目中针对同一内容和有序动作的原始人工同意时，先停在目标迭代的调研发布边界。

```bash
aa2 resume --project ./destination --run DESTINATION_RUN --stop-after provider_research
aa2 admit-prototype --project ./destination --run DESTINATION_RUN \
  --source-project ./source --source-run SOURCE_RUN
aa2 resume --project ./destination --run DESTINATION_RUN --stop-after prototype
aa2 status --project ./destination --run DESTINATION_RUN
```

两个运行的集成工作树必须保留。源状态库需已关闭，且 WAL 与日志已正常收尾。源 HEAD 必须是目标 HEAD 的祖先，两边的 `DESIGN.md` 和 `design/prototypes` 都须纳入 Git、保持干净，且对应 Git 对象一致。源运行的 `prototype_approval` 必须指向该运行中未作废的原生审批选择题，答案须批准精确的内容与有序动作。控制器从源运行保存的旧版原型文档读取动作。

准入只读取源项目。目标先保存操作员的选择，再原子保存候选及其原始审批凭据。中断后可重试同一条准入命令。恢复时，目标运行按当前需求完成浏览器检查和新的独立复核。发布后，`--stop-after prototype` 在架构阶段前暂停，`aa2 status` 可查看选择、源问题及发布记录。证据变化、缺失或复核拒绝时，运行保留现场并暂停，等待操作员处理。

架构评审原始决定和历史测试差异属于控制器证据。设计阶段会先读取匹配的评审记录、基线和恢复快照；没有现成决定时由控制器执行独立评审。无需用户手填这些内部证明，实际产品选择仍会正常提问。

任务审查要求先取得生产预览证据时，恢复可选择 `preview_recheck`：读取归档的原始动作合同并独立比较，核验构建后执行完整隔离预览和清理，再审查原任务。通过的单元测试、端到端测试或原型批准不能代替这份证据。升级后续跑会为依据未变且尚未回答的恢复请求补充此动作，已有回答和累计次数保留。

按一次 `Ctrl+C` 暂停，等待保存提示并返回命令行，然后使用 `aa2 run --project ./demo` 续跑，不再传入 `--requirements`。恢复保留已保存候选、检查和审核版本，重新启动预览；模型请求可能重发，未提交的输入不会保存。旧版提前出现的原型审批问题保留为历史，恢复后先准备可查看的原型。

需求审查退回后，AA2 保留未修改的验收条款，合并修订后对整份需求独立复审。若在编写需求时暂停，续跑会先核对中断及进程清理记录。核对通过后，AA2 保留未完成的草稿，从上一次封存的输入创建新草稿。无法核实调用结果、存在未解决的拒绝或输入已变化时，保留现场并提示处理。

新建项目时，若需求文档有编号形如 `AC-01` 的 Markdown 验收表，AA2 会保留可明确识别的表格行及其最低证据，模型负责分配验收阶段、责任方和补充检查。首审按需求归组核对全文。修订后优先审查改动及关联要求，未受影响的判断须由审查者明确确认方可复用，批准前仍须核对完整规格。终端会显示保留的验收条数和复审范围。表格内容有歧义或已有用户答复可能改变原要求时，按完整需求和答复逐项澄清。

需求编写和独立审查共用原文章节及表格位置索引，发现遗漏时同时检查同节相关条款。不同意见可向同一验收行追加各自的检查。若编辑冲突，AA2 保留封存的正文和已核实字段，在自动补正开启且调用记录可核实时，只读补正有问题的字段。连续两轮没有进展时暂停。全局约定变化时，未改动的条款仍须重新判断。

复审会分别报告上轮已解决的意见和本轮待解决的意见。即使历史上曾有一版意见更少，只要复审确认修订有效且发现了有原文依据的新遗漏，AA2 仍可继续增量修订。升级后照常续跑即可重新核对已保存的需求停点。只有需要用户决定的产品问题才进入需求问答。自动修订确实无法推进时，AA2 保存技术停点，避免让用户重复提交已有需求。

使用 `umask 0077` 的终端可以直接启动。AA2 先在私有目录中验证文件系统支持的权限设置，仅在新建的候选源码目录使用默认访问控制列表。若文件系统不支持，按提示暂停后可用 `(umask 022 && aa2 run --project ./demo)` 续跑。这个设置只对该次命令生效。

调研使用的 HTML 和 XHTML 参考页面支持单页 32 MiB 正文。压缩传输和需求文件仍各限 4 MiB。若因先前的解压限制转入补写调研，补写结果又因无法核实的标准输出被拒收，续跑会检查能否从原始报告继续采集。符合条件时复用已核实的资料，仅补取缺失页面，再独立复审。遇到 `PROVIDER_STDOUT_UNVERIFIED` 时可在失败记录中核对异常行类别及结果一致性，不能仅凭该提示认定认证失败。

补写调研时，已逐项说明原始主张的去向但仍列有待核信息，AA2 会先保留这些缺口。原始主张均未明确阻塞、自动补正已开启且受管作者回执可核实时，续跑会针对封存报告只读核对每项缺口。当前阶段必需的依据缺失时暂停并提示对应编号。允许记录为未知的能力与后续验证事项必须关联已接受的验收排期，仍须通过独立审查。已记录的终态下载失败不会因补正而重试。

新调研和采集失败后的替代报告共用接口清单、来源附录和独立审查规则。控制器按已采集的资料记录声明的版本、可确定的文章更新时间、采集时间和正文摘要。同一文档可分别支持多项主张。若上一稿和修订许可均可核实，作者可直接修订封存稿的副本，选择保留未变化的来源、操作和主张处置。删除或改变来源后，依赖它的条目需要重新核对。

复审优先检查改动、关联操作和前轮意见。只有未受影响且有完整依据的局部判断才可由审查者明确确认沿用。调研范围、到期条款、证据充分性和整体结论每轮都要核对。操作或依据无法明确区分时保留原有故障诊断。已登记的旧请求继续使用原版本。

## 环境、验证和权限

- Git worktree 隔离任务代码；相同依赖配置共享项目内只读 Conda 环境。
- agent 使用只读沙箱检查代码，以结构化候选变更返回实现；控制器验证路径、保存变更日志后应用。
- 修改已有测试和验证配置需要独立审查，不由实现者自行改变通过条件。
- 安装、构建与测试在明确的运行环境中执行。缺少系统库时应解决环境问题，不自动修改系统包。
- 必须实际执行检查；provider 的成功退出或通过声明不能代替验证证据。
- 本地虚拟环境不等同于完整机器安全边界。bubblewrap 的实际权限探针必须通过。

pytest 验证保存控制器生成的 JUnit 报告与用例清单；只跳过测试、零测试、超时均不能通过。浏览器验证覆盖桌面和手机视口，并执行规划中的交互断言。原型仅使用本地或内联资源；正式页面会与审批过的原型一起交给独立审查。

首期 Node 安装器支持 npm 与 `package-lock.json`。已有 pnpm/yarn 项目会明确提示需要相应安装器，保留其包管理器。Next.js 15.5+ 的类型声明在受控准备步骤生成，业务源码和测试在正式验证期间保持只读。Python 的本地/editable 依赖使用独立环境与源码副本，通过 requirements 文件声明，不在共享环境中绑定任务工作区。

默认两个并行开发任务。实现、诊断和实际计划修订次数按原始任务血缘累计，任务改名、拆分或切换 provider 不清零。次数和无进展历史用于选择恢复动作，不再直接触发人工确认。完整规则见上方“自动恢复与停止”。

进展依据实际测试用例、浏览器断言和控制器契约检查。累计 token 只计量；旧 `execution.max_tokens` 字段可读但不生效。基础设施单次重试结束后，环境准备可交给恢复决策判断是否再执行一次，原有重试历史保留。任何重试许可都不扩大环境或源码写入权限。

模型调用不设总时长限制。连接或进程明确失败仍及时处理，基础设施重试仍有上限。测试、构建、环境安装等命令保留各自超时；人工等待不属于模型调用。长时间没有输出仅提示状态待确认，用户可通过 `Ctrl+C` 暂停。

## 工具链预检与共享缓存

`aa2 doctor --project ...` 和运行/恢复的首次派发检查当前控制器 Python、Git、Conda、provider 启动解释器及实际沙箱权限。缺失工具会给出明确环境前提；不会安装软件、改 PATH/代理/TLS 或调用模型。项目环境准备另核验自己的 Python 前缀和 Node/npm；预检通过不代替依赖安装、测试或审批。

未导入代理设置时，新项目的 `.aa2/config.json` 会列出以下默认值。启用时将示例地址替换为实际可达的、无凭据的 HTTP(S) 代理地址，并将所需开关改为 `true`。

```json
{
  "design_reference_use_proxy": false,
  "download_proxy_url": "http://proxy.example.test:8080",
  "conda_download_use_proxy": false,
  "chromium_download_use_proxy": false
}
```

- `conda_download_use_proxy` 为 `true` 且地址非空时，AA2 创建 Conda 环境使用指定代理，其余情况直连。已有显式 `CONDARC` 或受保护的 `#!final` 代理策略无法兼容时，下载前报错。
- `chromium_download_use_proxy` 为 `false` 时，AA2 管理的 Playwright Chromium 安装继续遵循原有进程环境代理。为 `true` 时，非空地址覆盖安装进程的环境代理与绕过设置，地址为空则强制直连。配置的代理失败时不会自动改为直连。混合安装中的 Firefox 和 WebKit 继续使用原有进程环境代理。

- `design_reference_use_proxy` 为 `true` 且已有 `download_proxy_url` 时，原型视觉参考采集使用该 HTTP(S) 代理。关闭或地址为空时直连，终端环境代理不覆盖项目选择。缓存命中与本地样稿渲染无需外网。代理失败时按本次选定路由记录缺失。
- 部署者可在控制器环境设置 `AA2_DESIGN_SEARCH_URL`，指向支持 JSON 的 SearXNG 查询端点。目录和已知演示缺少匹配材料时才提交通用查询词。仅显式指定的本机或内网搜索端点直连，结果网页继续遵循公网检查和项目代理设置。

Chromium 开关只作用于实际安装命令。已验证的共享缓存命中直接复用，离线缓存流程保持离线。Dry-run、可执行文件验证、npm、pip 和模型请求沿用原有环境。两项下载路由设置均不修改全局配置或环境，也不改变缓存身份。

顶层 `chromium_download_timeout_seconds` 为 AA2 实际安装 Chromium 的整个命令设置时限，接受 60–3600 秒的整数，默认 900 秒，独立于代理开关。混装命令里的 Chromium 和其他浏览器共用一个总时限，包括按代理路由分进程的情况。只安装 Firefox、WebKit 或两者时，命令时限为 900 秒。Playwright 单独管理下载连接的空闲超时。

新建项目默认使用共享缓存。已有项目保留已保存的缓存配置。启用时在项目的 `.aa2/config.json` 设置：

```json
"shared_cache": {"enabled": true, "root": ""}
```

空 `root` 使用本用户的 `~/.cache/auto-agents-2/v1`。自定义根必须是项目之外的专属绝对目录，不能是项目的祖先，不能经过符号链接；根权限为 `0700`。共享范围包括固定 Git 版本的设计索引、目录文档及公开目录预览。项目需求、用户指定的补充示例、选型结果和原型留在各自项目内。

已有项目应在暂停边界启用。用 `aa2 cache-browser --project ./demo --import-from /path/to/complete/browser-cache` 导入明确指定的完整旧缓存。导入核对当前驱动的安装清单及实际浏览器启动，随后发布经完整性校验的只读对象。验证新入口后再清理旧副本。

共享内容为 npm/pip/Conda 下载缓存和经完整清单校验的不可变 Playwright 浏览器。匹配实际驱动、浏览器清单、平台及下载来源配置身份才命中；不同驱动可能需要不同构建。项目 Conda 前缀和 node_modules 仍独立，Conda 使用复制安装。Node 只把专用 `.local-browsers` 入口链接到只读制品；检查沙箱只能读取本项目登记对象，不能写对象或读取其它缓存元数据。安装器只取得相应下载区写权限。

Browser source variants retain separate spec/provenance identities. Only a proved
per-component official artifact URL match can skip a new-source download; unknown
sources install independently first. Equal complete validated content can then
reuse one immutable object without another payload copy. Unchanged legacy exact
hits remain valid; missing legacy source evidence does not authorize cross-source
reuse. Existing duplicate objects are retained, not cleaned up automatically.

命中和实际内容身份写入环境/运行证据；浏览器身份变化要求自动复验，不能将旧审核当成新环境通过。部分安装、损坏对象和未确认清理记录保留。已经使用共享入口的项目不能仅关闭配置就宣称环境不变，应正常重新准备并复验；不要手删仍在使用的制品。

共享清理独立于项目自动清理，本轮仅提供显式入口：

```bash
aa2 gc --project ./demo3 --shared --dry-run
aa2 gc --project ./demo3 --shared
```

仅回收超出配置 `cleanup.cache_ttl_seconds` 且能够确认无引用的登记浏览器、或锁空闲的过期下载缓存。活跃/暂停/未知运行、交付入口、控制器浏览器绑定、待完成发布和未确认进程继续保护；未知引用不按时间推定失效。共享目录不执行项目缓存的容量回收，不删除失败暂存目录。没有自动清理跨项目证据或审计保留功能。

设计、职责及验证边界见 [工具链与共享缓存设计](docs/toolchain-shared-cache-design.md)。

## 自动清理和统计

ResourceManager 默认自动回收，`aa2 gc` 只是在同样保护规则下立即触发一次检查：

```bash
aa2 gc --project ./demo --dry-run
aa2 gc --project ./demo
```

只清理登记的 aa2 资源。运行中的文件、恢复数据、审批和正式证据不会作为临时缓存删除。默认每 60 秒检查，缓存上限 10 GiB，闲置期限七天，最低可用磁盘 5 GiB。

当前交付环境具有独立引用，不受缓存过期、磁盘压力或运行引用释放影响。下一次成功交付后，未再使用的旧环境才按缓存策略回收。

测试报告归档后立即清理临时目录；任务集成并保存 Git 恢复引用后即可删除其 worktree。环境按依赖指纹复用，解析结果保存在 `.aa2/environment-records`，交付时将锁定清单导出到 `docs/aa2/environments`。

诊断日志的临时副本归档后即清理，归档正文失去最后消费者后自动回收。活动调用、未完成阶段、开放问题和恢复必需日志继续保留；正式测试报告及结构化验收证据保留。已回收日志明确标记为不可用，需要重新诊断时重跑检查，不以文件缺失推定通过。

日志显示时间戳、阶段、provider、本次调用的模型和推理深度（包含 `extra_args` 覆盖）、真实任务计数和耗时。模型或推理深度未明确配置时显示“CLI 默认（未知）”。结束时汇总整个 run 的 token，包括失败、审查和重试；未收到完整原生用量时明确标记不完整。

任务执行前显示总任务数和已验收数量；派发时显示“正在执行第 N/M 个任务”、任务 ID 和标题，并行任务分别列出。重试和续跑保留当前计划中的序号。成功结束后显示项目目录、`source .aa2/runtime.sh` 和 README 路径；有应用预览契约时同时给出预览启动命令和访问地址。预览可能使用临时数据，日常运行及数据保存方式请按目标项目 README 的说明。再次执行已完成项目的 `aa2 run --project ...` 也会显示运行指引。

每个步骤独立留下一条完成、失败或暂停记录及最终耗时；活动步骤原行更新运行时间、真实进度及“最近输出 N 秒前”，并行任务分别显示。未收到输出时明确显示“尚未收到输出”。界面刷新不算 provider 输出，输出也不等于验收进展。超过五分钟没有输出时在当前行提示“长时间无输出，状态待确认”，不会因此终止调用。文件日志只追加步骤和状态变化，不追加周期心跳。诊断输出仅记录安全分类，不打印原生配置或认证内容。

## 开发验证

```bash
conda run --no-capture-output -p ./.conda-env python -m pytest -q
conda run --no-capture-output -p ./.conda-env python -m ruff check src tests
```

仓库 pytest 自动回收通过用例的私有副本，保留受控失败/中断现场，并在 WSL 中分别预检 Linux 与宿主卷空间。直接 pytest、显式 `--basetemp`、并发和覆盖选项见 [pytest 临时副本说明](docs/pytest-temp-copies.md)。

`aa2 doctor --live` 会调用真实 provider，产生实际用量；普通 doctor 只检查配置与沙箱。自动测试使用可控 provider 和真实 Git / 子进程，避免依赖模型输出偶然性。

真实浏览器测试默认从用户级共享缓存读取与当前驱动匹配的 Chromium。若缓存未就绪，可通过已初始化项目准备：

```bash
aa2 cache-browser --project ./demo
python -m pytest -q
```

详见 [设计文档](docs/design.md)、[运维与故障恢复](docs/operations.md) 和 [验证记录](docs/validation.md)。
