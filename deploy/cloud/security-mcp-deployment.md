# ZAP 和 Pencheff 接入与验收

> 产品插件授权不授予服务器权限。涉及项目服务器的部署和配置只能通过 CloudHall。操作前请阅读[运维规范](../../AGENTS.md)，使用离线包时请查阅源码仓库根目录的 `AGENTS.md`。

插件页面新增 ZAP、Pencheff 预设，复用原有每用户运行实例、凭据存储和输出文件预览。添加预设后默认停用；启用连接、填写允许目标、授权远端账号和执行扫描是不同操作。两种集成保持自定义 MCP 的工具审批，不获得内置工具信任。

当前代码已完成本地实现与真实 ZAP 联调；Pencheff 已验证动态客户端注册、PKCE 授权跳转至 Clerk 登录页，账号登录仍待完成。该变更没有部署到生产，Pencheff 尚未完成真实账号 OAuth、授权后工具发现与扫描验收；公开入口的证书状态也不由本次接入改变。

## 部署 ZAP

先按 [ZAP 租户扫描器部署](zap-deployment.md) 构建固定版本镜像，在 Compose 环境配置中启用：

```dotenv
SUXIAOYOU_CLOUD_RUNTIME_ZAP_ENABLED=true
SUXIAOYOU_CLOUD_RUNTIME_ZAP_IMAGE=suxiaoyou-online-zap:local
SUXIAOYOU_CLOUD_RUNTIME_ZAP_MEMORY=1536m
SUXIAOYOU_CLOUD_RUNTIME_ZAP_CPUS=1.0
SUXIAOYOU_CLOUD_RUNTIME_ZAP_PIDS=256
SUXIAOYOU_CLOUD_RUNTIME_ZAP_START_TIMEOUT=30
SUXIAOYOU_CLOUD_RUNTIME_SECURITY_TARGET_CIDRS=
```

这些变量由 `compose.cloud.yaml` 传给控制平面 API；默认 `ENABLED=false`。API 按当前用户身份创建 scanner，禁止全局共用会话。每个 scanner 额外配置 1536 MiB 内存上限；容量应按实际同时在线用户数验证。

私网/回环目标默认不通过准入。需要内网测试时，仅运维可设置 `SUXIAOYOU_CLOUD_RUNTIME_SECURITY_TARGET_CIDRS`，由主管受控透传到每用户 runtime；用户填写允许目标 URL 不能修改该网络策略。此配置是准入 IP 校验范围，不等于出站防火墙。

每个 scanner 与本人的 runtime 共享网络命名空间。MCP 为 `https://127.0.0.1:8282`，不向宿主或公网发布端口；密钥、CA 和报告通过本人独立卷只读挂载到 runtime 的 `/tenant-zap`。CA、原样 Authorization 和报告目录映射由主管自动注入，用户无需复制云端 scanner 密钥。

启用后启动或重建用户运行实例，再检查 `/api/cloud/runtime/status` 中的 `zap_status`：只有 `ready` 表示原生 HTTPS 健康检查通过。`starting` 表示等待健康检查；`failed/unavailable` 需要查看对应用户 scanner 状态。镜像未准备好时，普通对话运行环境仍可使用，ZAP 不应显示已连接。

插件页面点击 ZAP 的设置，按行填写真实获授权的 HTTP(S) 目标 URL 并保存，然后启用、测试连接。目标为空时，扫描、读取告警和生成报告会被拒绝。`https://host/app` 仅授权该路径及子路径，不包含 `/application`、其他端口或其他域名。URL 不接受账号密码、查询参数、片段或路径穿越。

连接成功后，Online 默认保留 13 个原生工具，另提供持久任务的查询与停止。传统 spider/主动扫描任务会记录外部扫描 ID，关闭页面后仍由服务端运行；停止请求需由远端状态确认。报告支持当前范围 JSON 和本地安全生成的 HTML，作为当前会话的最终文件导入。原始历史、全局 contexts/sites、AJAX/browser 和原生 Markdown 报告不在默认开放范围。

## 授权 Pencheff

Pencheff 使用固定端点 `https://mcp.pencheff.com/mcp`，不部署同名本地平台，也不接受替换成用户提供的其他 MCP URL。

在插件页面添加 Pencheff，填写允许的目标、保存并启用，随后点击授权。浏览器会打开供应商账号登录与授权页；授权回到当前 Online 入口的 `/api/connectors/oauth/callback`。云端运行主管根据受信任的 `SUXIAOYOU_CLOUD_ALLOWED_ORIGIN` 配置回调来源，不依据请求 Host 任意生成。正式验收需要浏览器信任该入口的 HTTPS 证书。

授权使用每次独立的高熵 state、S256 PKCE 和动态客户端注册；回调 state 只能消费一次，并受连接器认证代次约束。当前 Pencheff 分支采用默认 MCP 资源授权，不追加供应商 OIDC 元数据中的 `openid/profile/email` 等身份 scope，避免向该动态客户端请求不受支持的 scope。账号授权由对应用户完成，token 留在本人的私有凭据存储中；供应商若返回 refresh token，再按其有效期刷新。

首期只允许已明确适配的 Web 会话流程：初始化测试会话、读取状态、有限配置、被动侦察、Web 规则测试、发现读取与内联报告。以下能力不开放：`recon_active`、任意仓库/SAST、安装命令、外部代理/回调、全局历史比较、任意文件路径或 URL 报告导出。报告只导入 `generate_report` 返回的内联 Markdown/JSON，不把远端本地路径视为 Online 可用文件。

Pencheff 的托管服务需要真实授权后取得工具清单和响应契约。当前适配器在返回格式不明、异步状态不明或远端停止无法证实时保留 `unknown`，不报告成功或远端已停止；解除限制前应到供应商平台核查。Pencheff 自身推理和扫描费用由供应商计量，尚不能等同为 Online 的模型 Token 账本。

## 测试命令与完成标准

仓库根目录运行策略及 API 回归：

```sh
PYTHONPATH=backend backend/.venv-runtime-check/bin/python -m pytest backend/tests/test_api/test_security_connectors.py backend/tests/test_security_scanning/test_artifacts.py backend/tests/test_security_scanning/test_zap_adapter.py backend/tests/test_security_scanning/test_jobs.py -q
python3 -m unittest discover -s deploy/cloud -p test_zap_worker.py -v
```

这些测试包含真实 SQLite 作业和文件系统，但外部 MCP 边界使用测试替身。它们与真实扫描器联调分开记录。

真实 ZAP 原生验证使用 `scripts/zap-mcp-smoke.py`，完整命令见 ZAP 部署说明。真实 Online 适配层验证还可复现如下流程。在第一个终端启动专用 worker：

```sh
PATH=/opt/homebrew/opt/openjdk@21/bin:$PATH backend/.venv-runtime-check/bin/python deploy/cloud/zap-worker.py --zap-dir /tmp/sxy-zap-prepared --state-root /tmp/sxy-zap-online-private --mcp-port 48282 --proxy-port 48080
```

第二个终端运行实际 MCP client → 包装工具 → 持久后台作业 → 报告过滤与导入 → deliverable 数据库记录验证：

```sh
SUXIAOYOU_ZAP_MCP_URL=https://127.0.0.1:48282 \
SUXIAOYOU_SECURITY_MCP_CA_BUNDLE=/tmp/sxy-zap-online-private/ca.pem \
SUXIAOYOU_ZAP_MCP_KEY_FILE=/tmp/sxy-zap-online-private/mcp.key \
SUXIAOYOU_ZAP_REPORT_ROOT=/tmp/sxy-zap-online-private/reports \
SUXIAOYOU_ZAP_REMOTE_REPORT_ROOT=/tmp/sxy-zap-online-private/reports \
backend/.venv-runtime-check/bin/python scripts/security-mcp-online-smoke.py
```

这两个脚本只测试自身创建的临时 loopback HTTP 靶，不接受外部扫描目标，也不执行主动扫描。联调结束后终止专用 worker。以上 JDK 和后端 Python 路径与开发环境一致，其他发布机应替换为对应路径。

生产发布验收仍需实际构建 scanner 镜像，确认 A/B 用户分别拥有容器、卷、网络、CA、密钥与报告，A 无法读取或取消 B 的任务；分别验收启停、重启对账、取消未知状态、限额、页面刷新后结果和文件预览。部署层需约束 scanner 出站网络，单独核验跨目标重定向与 DNS 变化，不能把准入 DNS 预检当作网络隔离。

Pencheff 还需使用真实账号完成 OAuth、授权后 `initialize/tools/list`、只读调用、一次专用测试靶工作流、报告导入、失效 token 和远端停止语义验证。上述验收完成前，Pencheff 应保留待联调状态，不能把本地策略测试写成供应商已运行通过。
