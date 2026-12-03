# GenLayer Season 2 — 合约与部署说明 (中文)

本目录有两份我原创的 Intelligent Contract (Python, GenLayer SDK), 带本地检查和测试。**我没有使用任何私钥, 没有签任何交易, 也没有部署到任何网络。** 部署由你本人用自己的钱包完成。

| 文件 | 说明 |
|---|---|
| `contracts/claim_arbiter.py` | ClaimArbiter: 证据驱动的双方争议裁决 (web 抓证据 + LLM 判决 + 验证者按"判决枚举+置信度容差"共识) |
| `contracts/banded_price_feed.py` | BandedPriceFeed: 多数据源中位数喂价 (无 LLM), 容差共识 + 大幅跳变二次确认 |
| `tests/direct/` | 39 个直接模式测试 (web/LLM 全 mock, 含 validator 通过/拒绝路径、SDK schema 校验) |
| `setup.sh` | 一键重建本地检查环境 (见下"本地验证") |
| `drafts/` | Wizard 提示词、X 推文串、Portal 提交文案草稿 |
| `RESEARCH.md` | Season 2 规则调研 (含来源、未核实项) |

## 一、合约在做什么 (评审关心的点)
**ClaimArbiter** 流程: `open_case` → 双方 `add_evidence` (各最多 3 条 https 链接) → `resolve` → 可选 `appeal` (败诉方一次) → `final`。
- 共识: leader 抓取证据网页并让 LLM 判 `claimant|respondent|undetermined`; 每个 validator **独立重新抓取并重判**, 只有"枚举一致 + 置信度差 ≤ 25"才通过, 自由文本理由不参与共识。
- 防护: URL 严格校验 (仅 https+域名, 拒绝 IP/端口/userinfo); 用户文本 `json.dumps` 后放在 prompt 的 DATA 区块, 明确声明为不可信数据; 证据页面一半以上抓不到 → 确定性降级为 `undetermined`; 置信度 < 60 的倾向性判决降级; 每次裁决绑定证据 sha256 摘要。
- 不托管资金。

**BandedPriceFeed** 流程: owner `add_source("https://host/path||json.path")` (最多 5 个) → 任何人 `update()`。
- 共识: leader 取各源数值 (整数微单位) 的中位数并计算源间离散度; validator 独立重抓, 要求"源数量够 + 离散度合格 + 中位数偏差 ≤ tolerance_bps"。
- 防抖: 相对上一轮跳变 > `max_jump_bps` 时先存 pending, 需再来一轮独立共识确认才生效。

> 诚实的风险提示: Portal 对 "Intelligent Contracts" 类型写明**不收** hello-world、简单存储、薄 LLM 包装、只校验格式的 validator、boilerplate fork、泛泛 "AI decides X" demo。我按这个标准设计了这两份, 但是否通过取决于 Steward 人工评审, 不保证被接受, 也不保证得分。

## 二、本地验证 (我已实际跑过, 2026-12-03)
```bash
cd /workspace/genlayer && ./setup.sh     # 创建 .venv29, 装依赖, lint, 跑测试
```
已验证 (在本机 Linux, 无 Docker):
- `genvm-lint check` 两份合约都 **通过** (Lint 3 项 + SDK 语义校验)
- `pytest tests/direct` **39 项全部通过** (ClaimArbiter 23, BandedPriceFeed 14, schema 2); 包含用 `direct_vm.run_validator` 模拟 validator 看到不同数据的接受/拒绝场景
- 官方 SDK 自带的 `get_schema` (GenVM/Studio 解析合约接口用的同一份代码) 能正确解析两份合约的构造函数和方法
- 用 2026-12-03 实际抓取的 Coinbase / Kraken / CoinGecko 返回结构验证了 BandedPriceFeed 的取值路径

**未验证 (请注意):**
- 没有在真实 Studio / Bradbury 上部署, 没有跑过真实 LLM 与真实验证者共识 (本机没有 Docker, 无法起本地 Studio; GLSim 的 schema 解析不稳定, 已放弃)
- LLM 的真实输出是否稳定落在容差内要部署后用真实案例试; 直接模式里 LLM 是 mock 的
- 发现并绕开的两个坑: `__init__` 参数**不要用默认值** (否则 GLSim 解析 schema 会出错); 存储 dataclass 里不放 `Address` 字段 (我存 hex 字符串)
- 最新 `genlayer-test 0.30.2` 默认运行时布局和文档里的 runner 哈希 (`py-genlayer:1jb45aa8…`) 不匹配, 直接模式会失败, 所以固定 0.29.2 + genvm v0.2.16 (已写入 setup.sh)。合约头部使用官方文档当前的 runner 哈希; `genvm-lint` 提示有更新的 runner (`1zr6nqk5…`), 官方文档和 Wizard 合约仍用 `1jb45aa8…`, 我跟随文档

## 三、部署步骤 (你来操作; 钱包只在弹窗里签名, 不要把私钥/助记词给任何人, 包括我)
### 方案 A (推荐, 最省事): GenLayer Studio 网页
1. 打开 https://studio.genlayer.com (Studionet, chain id 61999, 免费测试币)
2. 创建/导入一个**专用的新钱包账号** (Studio 自带测试账号, 页面右上角账号选择器里点 💧 水龙头领测试 GEN; 不要用你放真钱的钱包)
3. 左侧新建文件, 把 `contracts/claim_arbiter.py` 全文粘贴进去 (第一行 `# { "Depends": ... }` 必须保留)
4. 点 Deploy。ClaimArbiter 构造函数无参数。
5. 再新建文件粘贴 `contracts/banded_price_feed.py`, Deploy 时填 5 个构造参数 (**必须全部手填**, 没有默认值):
   `symbol="BTC/USD"`, `tolerance_bps=100`, `max_jump_bps=1000`, `max_spread_bps=300`, `min_sources=2`
6. 调用 `add_source` 两次 (2026-12-03 我用 curl 验证过这三个数据源可访问, 返回 200; 部署后仍建议你先手动 `update()` 试一次):
   - `https://api.coinbase.com/v2/prices/BTC-USD/spot||data.amount`
   - `https://api.kraken.com/0/public/Ticker?pair=XBTUSD||result.XXBTZUSD.c.0`
   - (可选第三个) `https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd||bitcoin.usd`
   然后调用 `update()` → 看交易结果, `get_latest()` 应返回价格。
7. ClaimArbiter 冒烟测试: 用两个账号 (自己的两个测试账号) `open_case` → `add_evidence` (给一个公开可访问的 https 链接) → `resolve`, 看 `get_case`。LLM 可能返回 `undetermined`, 属于正常。
8. 记录每个合约地址。

### 方案 B: genlayer CLI (已在本机装好 v0.40.3, 在 `/workspace/genlayer/npmglobal/bin/genlayer`)
```bash
npm install -g genlayer            # 你自己的机器
genlayer network set studionet     # 可选: studio-dev / testnet-bradbury
genlayer network info              # 部署前确认 RPC 与 chain id
genlayer deploy --contract contracts/claim_arbiter.py
genlayer deploy --contract contracts/banded_price_feed.py --args "BTC/USD" 100 1000 300 2
```
签名账号: CLI 的 `genlayer wallet` 支持用浏览器钱包 (MetaMask) 签名会话, 比把私钥写进文件更安全 (用法以 `genlayer wallet --help` 为准, 我没有运行它)。

### 方案 C: Bradbury 公共测试网 (更"真实", 有真实验证者)
- Chain ID 4221; 水龙头 https://testnet-faucet.genlayer.foundation ; 区块浏览器 https://scan.testnet-chain.genlayer.com
- Portal 配置里 Bradbury 3 的钱包 RPC: `https://rpc-genlayer-chain-testnet-cfn8m3xc6l.t.conduit.xyz/`; 官方文档写的是 `https://rpc.testnet-chain.genlayer.com` (**两处不一致, 我没法确定谁是最新**, 请直接用 Portal 里的 "Add network" 按钮)
- 注意文档说: Bradbury/Clarke 上读取 (`gen_call`) 需要 GenLayer 节点 RPC, Clarke 的节点 RPC 目前"未公布"; 新手建议先用 Studio。

## 四、提交到 Portal (得分的一步)
1. 登录 https://portal.genlayer.foundation (钱包签名登录, 不需要转账/授权), 绑定 GitHub (+25 BP, 官方 API 显示), 邮箱验证
2. Builders → 提交 → 类型选 **Intelligent Contracts** → 按 `drafts/portal_submission_text.md` 填写并附: GitHub 仓库 + Studio 导入链接 + 浏览器合约地址链接
3. 提交上限: 每人每周 2 次 (官方 API 字段 `max_submissions_per_user_per_week = 2`)
4. 积分每周日 23:59 UTC 结算 (见 RESEARCH.md; GLP 换算为推算, 非官方公式)

## 五、不能做的事 (会被判违规 / 封号风险)
多账号 / 女巫、机器人自动化刷任务、VPN 伪造地区、转让或出售积分、抄袭/boilerplate 原样提交、纯 AI 生成的低质量内容、用别人的赢法再提交。详见 RESEARCH.md。
