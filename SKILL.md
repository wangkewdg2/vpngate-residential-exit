# VPNGate 住宅出口部署

在任意一台 Linux VPS 上，用 VPNGate 志愿者节点搭一条指定国家的住宅出口：守护进程自动选节点、验明出口国家与住宅属性、节点失效自动切换，并以本机 HTTP/SOCKS5 代理的形式供 Xray 等程序按域名分流使用。

## 适用场景

- 用户要某个国家的住宅 IP 出口（如 AI 站点按国家分流、Meta 系只认美加日），而手上没有该国的真实家宽线路。

- 机器资源紧张（1 核、512MB 级别内存），跑不动带面板的全家桶管理器，只要无人值守的隧道加代理。

- 同一台机器要多条不同国家的出口并存（每国一个实例）。

## 架构

- `scripts/vpngate_supervisor.py` 是守护本体（本 skill 原创）。它从 VPNGate 公开 API 拉节点列表，按目标国过滤，逐个用 OpenVPN 试连，验真通过才启用。

- OpenVPN 以 `--route-nopull` 连接，主机默认路由不动。守护为每条隧道建一张独立策略路由表，用 `ip rule add oif <tun> table <表>` 让绑定该网卡的流量走隧道。

- 代理层复用 AimiliVPN 开源项目（GPLv3，https://github.com/baoweise-bot/aimili-vpngate）的 `proxy_server.py`。它把出站 socket 用 SO_BINDTODEVICE 绑到 tun 网卡、DNS 查询也经隧道发往 8.8.8.8，是这套方案里最难自己写对的部分，不要重写它。

- 守护内置第二条测试隧道：平时在测试网卡上预验候选节点，常备一池热备用（默认 2 个）。主隧道故障时直接连备用节点，这是切换快的关键，不要为了省资源关掉它。

- 消费方（如 Xray）只认本机代理端口。守护、隧道、节点怎么换，消费方配置都不用动。

## 实例参数分配

- 每个实例必须独占一组参数：一对 tun 网卡（主加测试）、一对路由表号、一对本机代理端口（主加测试）、一个实例目录、一个国家代码。

- 参数全部经 systemd unit 的 Environment 传入，见 `templates/vpngate-instance.service`。守护代码本身不改。

- 一台双实例机器的现役分配可作参照：日本主 tun1/表 101/代理 7929、测试 tun2/表 102/代理 7931。韩国主 tun3/表 103/代理 7930、测试 tun4/表 104/代理 7932。新机器从 tun1 起顺排即可。

- 把每台机器的实例分配记进该机的运维笔记或记忆，避免以后加实例时撞网卡、撞表、撞端口。

## 部署步骤

- 先做前置检查：root 权限、已装 openvpn 与 python3 与 curl、`/dev/net/tun` 存在、磁盘至少留 100MB。内核 `net.ipv4.conf.all.rp_filter` 为 1（严格反向路径过滤）时隧道回包会被丢弃，需放宽到 2 或 0。

- 取代理代码：`git clone https://github.com/baoweise-bot/aimili-vpngate`，只要其中的 `proxy_server.py` 与 `vpn_utils.py`。

- 在实例目录生成两份设备绑定的代理副本。代理代码里网卡名是写死的字符串，主代理执行 `sed "s/tun0/<主网卡>/g" proxy_server.py > <实例目录>/proxy_server.py`，测试代理把网卡换成测试网卡、输出到 `proxy_server2.py`。`vpn_utils.py` 同法生成一份放同目录即可，它只在代理报错时被引用做诊断。

- 把 `scripts/vpngate_supervisor.py`、`scripts/run_proxy.py`、`scripts/run_proxy2.py` 放进实例目录并加执行权限。

- 按模板写 systemd unit，填好该实例的全部 Environment，`systemctl daemon-reload` 后 `systemctl enable --now vpngate-<国家小写>`。

- 等守护日志出现 `CONNECTED` 且实例目录的 `state.json` 为 `status: up`。再等两条 `standby ready` 日志，确认备用池已满才算部署完成。

- 用 `curl -x http://127.0.0.1:<主代理端口> http://ip-api.com/json/?fields=countryCode,city,isp,hosting,proxy` 独立复核出口。countryCode 是目标国、hosting 为 false 才算合格。

## 节点筛选与守护行为

- 候选排序：真实家庭节点优先（主机名以 `public-vpn` 开头的是筑波大学 SoftEther 中继，排到最后），TCP 配置优先于 UDP，同组内按 VPNGate Score 降序。

- 验真只认两条：ip-api 的 countryCode 等于目标国、hosting 等于 false。`proxy` 字段为 true 不要当否决项，VPNGate 出口常被 ip-api 标 proxy，Aimili 时代的干净韩国节点也有双 false 的，看运营商是不是正经宽带 ISP 综合判断。

- 验过的好节点记入 `known_good.json`（保留 20 个），重连时优先复用，能减少出口 IP 漂移。失败节点记入 `blacklist.json` 拉黑 6 小时。

- 健康检查每 20 秒一轮（8 秒超时），连续 2 次失败触发切换。openvpn 进程死亡由主循环每 5 秒轮询，感知更快。

- 备用池每 10 分钟过期刷新。切换时先用备用池，没有可用备用才回到逐个试连的老路。一轮 10 个候选都验不过时守护置 `down` 并在 120 秒后整轮重试，日志会写明，不要误判为进程坏死，先看 state.json 的 error。

- 实测切换耗时（1 核 512MB 级小机，2026-10-31）：杀进程型故障总恢复约 12 秒（检出 3 秒内、连备用 8 秒）。节点静默死亡型（进程活着但服务器无响应）约 45 秒恢复。作为对照，同机 AimiliVPN 分别为约 19 秒与约 89 秒。

- 单实例内存约 30MB、目录不到 1MB（不含日志）。systemd 的 MemoryCurrent 可查。

## 接入 Xray 分流

- 在 Xray 出站里加一个 http 出站指向实例主代理，形如 `{"tag": "vpngate-<国家小写>", "protocol": "http", "settings": {"servers": [{"address": "127.0.0.1", "port": <主代理端口>}]}}`。

- 路由规则按从具体到宽泛的顺序排列，Xray 按顺序首命中。同一域名被两个 geosite 分类同时收录时，排前面的规则决定出口，这是可利用的机制（如 Meta 的域名同在 AI 分类与 meta 分类里，要 Meta 走日本就把 meta 规则放 AI 规则之前）。

- 改配置前先备份，用 `/usr/local/bin/xray run -test -config <配置>` 校验通过再重启。改完逐类做端到端复测（见验证清单）。

## geosite 运维

- Xray 官方 geosite 来自 v2fly domain-list-community 的 `dlc.dat`，下载地址 `https://github.com/v2fly/domain-list-community/releases/latest/download/dlc.dat`，同目录有 `dlc.dat.sha256sum` 可校验。下载后改名 `geosite.dat` 放 `/usr/local/share/xray/`，先用 `XRAY_LOCATION_ASSET=<临时目录>` 指向新文件跑一遍配置校验，再替换并重启。

- 判断某个分类在当前 geosite.dat 里是否真实存在，用假名对照法：把规则里的分类名改成一个编造的名字跑配置校验，应当报错 code not found。真名能过、假名报错，才证明分类存在，不要只靠 strings 搜到字符串就下结论。

- `geosite:category-ai-chat-!cn` 是 AI 聊天类（排除中国）的现成分类，2026-10-30 版含 214 条，覆盖 OpenAI、Anthropic、Gemini、Perplexity、Grok、Copilot、Cursor 等。旧版只有 28 条，发现某个 AI 站没被分流时先怀疑 geosite 太旧。

- `geosite:facebook` 只有 Facebook 本体及相关域名，不含 Instagram、Meta AI 与 muse.ai。Meta 全家桶在 `geosite:meta`（含 facebook.com、instagram.com、whatsapp.com、meta.ai、muse.ai、metaaivm.com）。给 Meta 分流要两个分类一起写。

- 解析 geosite.dat 里某个分类的完整域名清单，用 protobuf 结构逐条读（顶层重复字段是分类条目，条目内字段 1 是分类名、字段 2 是域名子消息、子消息字段 2 是域名值）。不要用 strings 加行号猜归属，相邻分类会串。

## 验证清单

- 第一层看守护自身：state.json 为 up、出口 IP 与 ISP 合理、备用池非空、三条服务（守护、Xray、其它实例）都 active。

- 第二层经消费方实测目标域名出口。Cloudflare 托管的站点可用 `/cdn-cgi/trace` 路径直接读回出口 IP 与国家（如 chatgpt.com、perplexity.ai、claude.com）。Meta 系站点没有这个端点，改用下一条。

- 第三层用 Xray 访问日志定性：临时把 loglevel 调到 info 并给 access 单独指一个文件，重启后从外部真实连入目标域名，日志里 `accepted tcp:<域名>:443 [<出站tag>]` 一行就是铁证。验完把日志级别改回去。

- 每轮验证都要带对照组：一个不在任何分流分类里的站点（如 ipinfo.io）必须保持直连出口不变，证明规则没有误伤全量流量。

- 破坏性自测（可选，部署后做一次）：kill 主隧道 openvpn 进程，掐表看 journal 里检出与 CONNECTED 的时间差。再用 `iptables -I INPUT -s <当前节点IP> -j DROP` 模拟静默死亡测一轮，测完务必删规则并确认两条线状态。

## 已知坑

- ip-api 的 `country` 字段是国家全名（如 Japan），不是代码。验真必须用 `countryCode` 比对，这一步写错会把所有合格节点误杀，守护表现是反复试连无一通过。

- 从本机经 SSH 跑长轮询时注意会话超时（很多 SSH 封装脚本有 60 秒级的期望超时）。长测试拆成短轮询逐段看，或者让测试脚本在远端后台跑、结果落文件再读。掐流量做静默死亡测试时，清理防火墙规则的命令不要和长轮询写在同一条 SSH 里，轮询被超时杀掉会把规则留在机器上。

- 按命令行模式 kill 进程会误伤执行命令的 shell 本身（pgrep 与 pkill 的 `-f` 会匹配到包装命令的字符串）。按 PID 精确 kill，或用 `[x]xx` 形式的方括号模式。

- 出口 IP 不一定等于节点连接 IP。部分节点经 NAT 出去（如连接 IP 尾号 .196、出口 .142），判断节点身份以连接 IP 为准，判断出口质量以出口 IP 为准，两者分开记。

- 同一个节点可以同时被两个隧道连接（迁移切换时新旧守护连同一节点是安全的），这让零 IP 变动切换成为可能：先让新守护连上旧出口同一节点并验通，再改消费方端口，最后停旧守护。

- 美国池很薄（常只有 1 个志愿者节点），某轮 10 个候选全灭不等于脚本有问题，可能只是当下无合格美国住宅节点。守护会自动重试，等池子回血或换时段再看。

- VPNGate 出口是陌生志愿者的机器，出口运营者理论上能看到未加密流量的元数据。给 AI 与 Meta 这类全程 TLS 的站点用没有内容风险，不要拿它跑明文协议或当敏感账号的唯一防线。

## 回滚

- 消费方回滚最快：把 Xray 出站端口改回旧代理端口（或恢复改前备份的配置），校验后重启 Xray，一分钟内完成。

- 实例回滚：`systemctl stop vpngate-<国家>` 不影响其它国家的实例与直连流量，只影响指向它的出站。删实例要连带删 unit、实例目录，并 `ip route flush table <表>` 与删对应 ip rule。

- 从 AimiliVPN 迁移过来时，Aimili 先只 stop 与 disable、文件保留一周观察。观察期内回滚就是恢复 Xray 端口加 `systemctl enable --now aimilivpn`。
