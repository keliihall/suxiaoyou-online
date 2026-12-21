# ZAP 租户扫描器部署

> 本机镜像构建和本地验证不涉及服务器运维。向项目服务器部署、调整配置或排障只能通过 CloudHall。操作前请阅读[运维规范](../../AGENTS.md)，使用离线包时请查阅源码仓库根目录的 `AGENTS.md`。

ZAP 在每个用户运行实例旁启动一个专属 scanner，共享该实例的网络命名空间；MCP 和代理只监听 loopback。扫描器会话、密钥、证书和报告均使用该用户独立的持久卷。不要使用全局共享 ZAP，也不要发布 8282 或 8081 端口。

## 固定版本和构建

在仓库根目录构建镜像：

```sh
docker build -f deploy/cloud/Dockerfile.zap -t suxiaoyou-online-zap:local .
```

`zap-sources.json` 固定 Eclipse Temurin JDK 镜像 digest、ZAP 2.17.0、MCP 0.4.0、Automation 0.59.0、Reports 0.44.0、Spider 0.20.0，以及全部下载的 SHA-256。其余插件来自同一个固定 ZAP 分发文件，不在运行时更新或下载安装。

MCP 0.4.0 的原始发布物存在非 ASCII 响应长度和请求解码问题。`prepare-zap.py` 仅重新编译一个 Http handler，加入上游固定 commit `201b7a2bfbb65e9188c4a08d8853906252c47ecb` 的两处修复：请求使用 UTF-8、响应长度按字节计算。补丁后的完整源文件必须符合预设 SHA-256，任何漂移会终止构建。镜像中的 `/opt/zap/scanner-build.json` 记录来源、实际编译器及补丁产物摘要。该版本标识为 `0.4.0+sxy.utf8.1`；原生 MCP 的 `serverInfo.version` 仍返回 `0.4.0`。

构建后在发布机记录实际镜像 digest，并在生产 `SUXIAOYOU_CLOUD_RUNTIME_ZAP_IMAGE` 中使用该 digest。构建需要联网；运行使用 `--pull=never`，不在用户请求中临时安装依赖。

## 云运行实例配置

控制平面设置：

```dotenv
SUXIAOYOU_CLOUD_RUNTIME_ZAP_ENABLED=true
SUXIAOYOU_CLOUD_RUNTIME_ZAP_IMAGE=suxiaoyou-online-zap:local
SUXIAOYOU_CLOUD_RUNTIME_ZAP_MEMORY=1536m
SUXIAOYOU_CLOUD_RUNTIME_ZAP_CPUS=1
SUXIAOYOU_CLOUD_RUNTIME_ZAP_PIDS=256
SUXIAOYOU_CLOUD_RUNTIME_ZAP_START_TIMEOUT=30
SUXIAOYOU_CLOUD_RUNTIME_SECURITY_TARGET_CIDRS=
```

内网测试目标只能由运维通过 `SUXIAOYOU_CLOUD_RUNTIME_SECURITY_TARGET_CIDRS` 配置，值为逗号分隔的 CIDR，默认空。主管校验并向 runtime 注入为 `SUXIAOYOU_SECURITY_TARGET_CIDRS`；用户插件表单不能扩大它。即使 IP 属于该 CIDR，仍需另外配置允许的目标 URL。不要为了单个测试站点配置整个内网或回环地址段。

运行主管负责依据用户身份生成 scanner 容器和卷名、核验归属标签及代次，并使用 `--network container:<该用户 runtime>`。scanner 使用 UID/GID 10001、只读根文件系统、独立 `/tmp` tmpfs、禁用 capabilities 和 `no-new-privileges`。正常 runtime 启停时同步管理其 scanner；旧用户实例首次启用需要重建容器，以加入只读卷挂载。

同一个独立卷的挂载关系如下：

| 用途 | scanner 内路径 | runtime 内只读路径 |
| --- | --- | --- |
| 专属持久卷 | `/scanner` | `/tenant-zap` |
| MCP 密钥 | `/scanner/mcp.key` | `/tenant-zap/mcp.key` |
| ZAP 私有 CA 公钥证书 | `/scanner/ca.pem` | `/tenant-zap/ca.pem` |
| 报告目录 | `/scanner/reports` | `/tenant-zap/reports` |

scanner 根目录、home、reports 权限为 0700；MCP/API key 和属性文件为 0600。runtime 与 scanner 使用同一个 UID，因而能通过本人只读挂载读取密钥和报告；其他用户不挂载该卷。`ca.pem` 是信任锚公钥，不能把 ZAP 的完整 CA 私钥导出给用户或外部服务。

主管自动向 runtime 注入：

```dotenv
SUXIAOYOU_ZAP_MCP_URL=https://127.0.0.1:8282
SUXIAOYOU_SECURITY_MCP_CA_BUNDLE=/tenant-zap/ca.pem
SUXIAOYOU_ZAP_MCP_KEY_FILE=/tenant-zap/mcp.key
SUXIAOYOU_ZAP_REPORT_ROOT=/tenant-zap/reports
SUXIAOYOU_ZAP_REMOTE_REPORT_ROOT=/scanner/reports
```

MCP 发送原样 `Authorization` 密钥，不加 `Bearer` 前缀。客户端验证该租户 CA 和服务端主机名；不使用 `verify=false`。报告工具只能写入约定的 scanner 报告目录，再按路径映射从 runtime 可见目录取回、校验并导入本人工作区。

用户选择 JSON 或 HTML 时，Online 都先要求原生 ZAP 输出 JSON，再依据当前允许的 URL 范围过滤每条告警实例。全局 insights、sequences、历史目标、相邻路径及其他端口的结果不导入。HTML 在本地对过滤结果进行转义并设置限制性的 CSP；不直接展示原生全局 HTML 报告。原生 Markdown 等其他报告模板暂不开放。页面中的最终文件可直接预览或下载。

## 运行规则

`zap-worker.py` 默认 MCP 端口为 8282，HTTP 代理端口为 8081，均绑定 127.0.0.1。默认 HTTPS 和密钥验证始终开启。健康检查完成真实 HTTPS `tools/list`；容器创建或进程存在不代表就绪。

ZAP 启动参数采用 `-silent -notel`，禁用更新检查和遥测。worker 明确清除宿主 JVM 选项和系统代理继承，避免将租户请求路由到运维人员的桌面代理。日志在载入含密钥的属性文件前设置为 WARN，防止上游 `-configfile` 的 INFO 日志记录密钥；不要为了排障启用会记录 MCP 请求/响应正文的 DEBUG 日志。

开始传统 spider 时，Online 先创建精确限定 URL 的 context，再传 context 名称给 `zap_start_spider`。原生 `zap_create_context` 会附加未转义的 `url + ".*"` include，Online 使用排除其余 URL 的 negative-lookahead exclude 收紧边界；用户不能提交自定义 include/exclude 正则。直接向 Online start 工具传 URL 时，会先校验并转换为该受限 context。

固定上游的原生 `tools/list` 有 17 个工具。Online 默认开放其中 13 个：排除 AJAX 三项和原始 `zap_get_history`。`zap_read_resource` 只开放当前范围告警、扫描策略、报告模板；原始历史、全局 context 和 sites 不开放。AJAX 还需要另外的浏览器镜像及专项验收，不通过填写 URL 或启用连接器自动获得。

原生状态文本存在语义限制：正常完成和调用 stop 后都返回 `stopped`、`Progress: 100%`。Online 结合自己保存的停止请求及外部任务 ID 判定取消；未收到完成证明的停止状态保留为未知。未知状态需要在扫描器确认后再解除新任务限制，不表示远端已经停止。

## 真实验收

可在开发机复现固定分发构建与本机靶验收：

```sh
backend/.venv-runtime-check/bin/python deploy/cloud/prepare-zap.py --cache /tmp/sxy-zap-source-cache --destination /tmp/sxy-zap-prepared --javac /opt/homebrew/opt/openjdk@21/bin/javac
backend/.venv-runtime-check/bin/python scripts/zap-mcp-smoke.py --zap-dir /tmp/sxy-zap-prepared --java-bin /opt/homebrew/opt/openjdk@21/bin --evidence-dir /tmp/sxy-zap-evidence
backend/.venv-runtime-check/bin/python scripts/zap-mcp-smoke.py --zap-dir /tmp/sxy-zap-prepared --java-bin /opt/homebrew/opt/openjdk@21/bin --evidence-dir /tmp/sxy-zap-spider-evidence --with-spider
python3 -m unittest discover -s deploy/cloud -p test_zap_worker.py -v
```

以上为本机实际使用的后端 Python 3.12 和 JDK 路径；其他发布机替换成对应环境路径。准备脚本拒绝覆盖已有安装，重现时使用新的 destination。

脚本只创建临时 loopback HTTP 靶，不接受外部目标地址。基础验收通过一次 GET 触发被动扫描；额外的 `--with-spider` 使用第二个本机端口作为不允许访问的观察靶，核验完成和运行中停止。不会调用主动扫描。私有临时会话在退出时删除；证据包含公开工具 schema、实际 JSON/HTML 报告、摘要及已核验不含凭据的启动日志。

2026-11-21 实际运行通过：17 个原生工具发现、initialize、version/info、缺少密钥拒绝、明文拒绝、未信任 CA 拒绝、中文 context 往返、被动告警及中文报告。传统 spider 完成和停止各运行一次；所有请求都指向脚本自建 loopback 靶，越界观察靶请求数为 0。独立策略测试 8 项通过。构建和运行使用本机 JDK 21.0.7、后端 Python 3.12.10，按 Java 17 目标编译。

随后也使用本机 JDK 17.0.15 对同一固定产物完成基础真实 MCP、HTTPS、中文和被动报告验证，确认镜像指定的 Java 主版本可运行；这仍不替代实际 Docker 容器验收。

本机 Docker daemon 未运行，因此该次真实验证覆盖固定源码准备产物和原生 ZAP 进程，未把 Docker 镜像构建、生产部署或云多容器实跑标为已通过。ZAP 自签 CA 缺少 AKI，Python 3.13 默认启用的 X509_STRICT 可能拒绝它；当前运行环境使用 Python 3.12，不关闭证书校验来回避错误。

AJAX 工具会出现在原生 schema 中，但轻量镜像未安装 Firefox/Chromium，Online 默认过滤这些工具。主动扫描工具需独立目标授权和范围限制，本次未发起主动扫描。准入时的 DNS 检查和 context URL 正则不能替代部署层的网络出站控制；上线放开主动扫描前，需要根据测试目标部署网络策略，并单独验收重定向与 DNS 变化的行为。

上游依据：[MCP 文档](https://www.zaproxy.org/docs/desktop/addons/mcp-integration/)、[0.4.0 发布](https://github.com/zaproxy/zap-extensions/releases/tag/mcp-v0.4.0)、[UTF-8 补丁来源](https://github.com/zaproxy/zap-extensions/blob/201b7a2bfbb65e9188c4a08d8853906252c47ecb/addOns/mcp/src/main/java/org/zaproxy/addon/mcp/McpHttpMessageHandler.java)。
