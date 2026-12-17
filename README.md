# 1688 & 拼多多多模态采购寻源与双模式交付引擎 (pddauto)

[![Version](https://img.shields.io/badge/version-4.5.0-blue.svg)](VERSION)
[![Modes](https://img.shields.io/badge/modes-Excel%2017--Col%20%7C%20Yuandian%20SaaS%2012--Col-brightgreen.svg)](#一双模式全流程闭环架构)
[![Channels](https://img.shields.io/badge/channels-1688%20Silent%20CDP%20%7C%20QNH%20API%20%7C%20PDD%20Multi--Device%20Wi--Fi%20Fleet-orange.svg)](#一双模式全流程闭环架构)

本仓库专用于即时零售闪电仓与多渠道货盘的 **1688 源头工厂 + 拼多多多台安卓手机/平板纯 Wi-Fi 无线并发集群采购寻源（`pdd_fleet.py` 动态滚动抢单池；手机原生 App 以图搜款第一优先、拼多多只取商品链+原样规格且回传清空结算链 0 网页风控；包装盒/礼盒+自装生鲜说明直接匹配空盒不按组合拦截；毛利 <30% 强制点开对比 ≥3 个同款链接择最低价、最低价毛利仍 <20% 直接放弃标未匹配；内置 `inspect-sku` 假售罄与连超时双熔断；定向 `pdd_only` 全拼多多硬锁；普通订单维持食品/快消品第一轮拼多多物理硬锁）、多模态视觉拼图裁判、零人工备注逐字节规格强校验、1688 起购数/下单倍数实库核验、偏远七省区运费实测与原点后台红队全绿自动「回传客户并结算」+ 异常自动刹车 Skill (`pddauto v4.5.0`)**。

---

## 一、双模式全流程闭环架构

**核心设计**：一套高标准寻源核价内核（Step 2 & Step 3） + 两个可插拔任务适配器（Step 1 & Step 4）。

```mermaid
flowchart TD
    Mode{"任务模式分流"}
    Mode -->|"模式 A: 本地 Excel 17列"| S1A["Step 1A: step1_prepare.py<br>• 锁 SKUID + 下门店主图 + 双平台路由"]
    Mode -->|"模式 B: 原点闪购管理后台 12列"| S1B["Step 1B: step1_yuandian_pull.py<br>• 9222 CDP 拉取队列/当前订单 + 在线实时 /rules<br>• 产出同构 manifest.json + store/{row}.jpg"]

    S1A --> S2
    S1B --> S2

    S2["Step 2: 双平台静默/真机并发采集<br>• 通道 A (1688): step2_1688_search.py (100% 后台静默不抢鼠标、保护业务标签页、图搜/词搜节流冷却)<br>  + 有牵牛花账号走 qnh_1688_validator.py 企业批量接口 (0 滑块取真规格/起购数/下单倍数)<br>• 通道 B (拼多多): step2_pdd_search.py (Android 真机防横幅词搜 / 相册单件原子流搜图 / SKU 点选)"]

    S2 --> S3["Step 3: 强制多模态图文核验裁判<br>• step3_render_judge_sheet.py 生成对照拼图 + 完整 SKU/起购数/倍数/券/属性证据<br>• 多模态大模型逐行看图核验并产出 visual_verified=true 的 decisions.json"]

    S3 -->|"模式 A: 本地 Excel"| S4A["Step 4A: step4_apply_and_export.py<br>• 零备注逐字节强校验 + 17 列原子回填 (含 1688 P列起购数/Q列下单倍数) + 红队自检<br>• 同步导出单文件离线双向直检 HTML 看板"]
    S3 -->|"模式 B: 原点闪购后台"| S4B["Step 4B: step4_yuandian_push.py --auto-deliver<br>• 零备注逐字节强校验 + 自动同步 channel(1688/pdd)<br>• 红队九项全绿自动调用「回传客户并结算」<br>• 遇异常自动刹车停在「待回传」，严禁自动取消"]
```

---

## 二、十一大核心强制闸门

1. **严禁盲填，必过视觉拼图裁判**：所有命中项必须经 `step3_render_judge_sheet.py` 拼图 + 多模态强模型审图并标 `"visual_verified": true`。
2. **100% 后台静默，绝不抢鼠标与业务标签页**：`cdp_1688.py` 仅使用静默 DOM / `Page.navigate` / `Target.createTarget(..., background=True)`，仅复用空白页或已打开的 1688 标签页，绝不劫持任何现有业务或用户标签页。
3. **严禁绕过任何验证码/滑块/风控**：遇拦截立即退出码 `9` 停止并回报人工。
4. **严格核价口径与 1688 起购/倍数实库对齐（v3.5 新增）**：拼多多计入常规店铺券/平台券/百亿补贴/大促直降（不计个人新客/赔付红包），排除临期与售罄；1688 核对阶梯价、起订量、分摊运费及商品属性，**并在模式 A 标准 17 列 Excel 中强制回填 P 列 `起购数`（`minOrderQuantity`）与 Q 列 `下单倍数`（`batchNumber`，不限填 `1`）**（拼多多/组合/生鲜行保持留空）。
5. **供货规格零人工备注、逐字符原样匹配**：严禁添加 `(包邮)`、`起批`、`券后` 等人工备注，双层规格严格用英文分号加空格 `; ` 连接；代码层内置 `validate_verbatim_spec` 硬拦截。
6. **双模式原子回填 + 红队自检 + 全自动护栏结算（v4.0 升级）**：
   - Excel 模式：校验 `SKUID` 锁行、`=ROUND(L{r}/K{r},2)` 公式、1688 `moq`/`order_multiple` 硬闸门、ZIP 完整性与红队自检（`miss_moq_1688=0` / `stale_moq_pdd=0`），有牵牛花账号时通过 `qnh_1688_validator.py --mode verify-excel` 100% 实库复核规格、在售库存与起购数/下单倍数；
   - 原点闪购模式：校验 `SKUID` 锁行、自动同步 `channel`（`1688`/`pdd`）、核验服务端四项 `red_team_checks` 全绿；携带 `--auto-deliver` 且全部九项红队护栏全绿时自动调用 `/deliver` 完成「回传客户并结算」并验真状态为 `completed`，任一异常（价格倒挂、疑似单片错算、整单 0 命中或自检未通过）自动刹车停在「待回传」；**依然物理禁止 `/cancel`**。
7. **交付物完整同步**：Excel 模式必同时交付 `.xlsx` 与离线直检 HTML 看板；原点闪购模式必落盘 `yuandian_push_report.json` 并静默刷新后台页。
8. **食品与快消品「第一轮锁死拼多多」物理硬锁（v3.4 新增）**：所有食品吃喝与快消日化商品在 Step 1 自动标记 `platform_policy = "pdd_first_lock"`，**第一轮必须先完成拼多多真机实搜**；`step2_1688_search.py`、`step4_apply_and_export.py`、`step4_yuandian_push.py` 均内置物理阻断（无 CLI 绕过开关），仅当磁盘存在非阻断拼多多实搜铁证（`pdd_*/R{row}.json`）且显式声明 `pdd_fallback_reason` 为 `"pdd_no_match"` 或 `"pdd_low_margin"`（附带 `pdd_best_unit_price` 时强制反验毛利 `< 50%`）时，才允许二轮转 1688 补找与入表。
9. **拼多多多设备动态滚动抢单池 + 大单定时增量同步后台进度 + 双软限流自动熔断（v4.4 升级）**：拼多多找商品、看主图与多规格核价 **100% 在 Android 真机原生 App（手机 + 安卓平板）完成**，以图搜款第一优先、只需取齐 `goods.html` 干净商品链与原样规格（不再合成拼多多结算链、全程 0 碰网页端）。通过 `scripts/pdd_fleet.py run-pool` 把 1 单或多单全部待跑任务装入文件锁共享抢单池，各设备每次滚动认领 **15 品小微批**——**快机自动多干、全程零停顿**，任一设备遇滑块或软限流时未完成条目**自动退回池子由其余健康设备无缝接手**；`step2_pdd_search.py` 内置假售罄详情软限流熔断（连续 4 个不同 `goods_id` `snaps=0` 自动清脏文件停机）与连续 5 次超时软冷却熔断，单机 `inspect-sku` 限 `≤ 100` 品后自动切去抢 `smart-kw`/`img`。同时大单严格遵循 **FIFO 先来后到单单闭环优先完结**（最早发起的订单先 100% 结单再攻下一单）与 **每 15 分钟定时增量同步进度到后台**（不带 `--auto-deliver` 实时刷新后台进度条，全单清零后再统一自动结算）。
10. **偏远七省区收货地址智能匹配与真实运费核验（v4.0 全自动升级）**：针对西藏、新疆、内蒙古、青海、宁夏、甘肃、海南 7 大偏远省区门店，通过 `--mode check-region --non-blocking` 自动按「同市精确命中 → 同省自动兜底」匹配账号预置的非默认偏远地址，实测目标地区真实运费与是否超区不可达；常规包邮省市直接跑不拦截，新缺地区在全自动模式下非阻塞降级按默认地址继续并在汇报里注明。
11. **包装盒/礼盒不按组合误杀 + 毛利 < 30% 三链比价 + 毛利 < 20% 硬淘汰（v4.5.0 新增）**：
    - 标题与主图明显为包装盒/礼品盒/平安果盒/手提袋/礼袋的包材商品，即便门店规格含「礼盒+富士苹果」等门店自装生鲜/配品说明，一律直接匹配同款空包装盒/礼盒，严禁误判为 `组合商品` 或 `生鲜蔬果` 跳过；
    - 凡找到的商品（含总库预匹配带出被拉回重检项）毛利 **< 30%**，必须怀疑链接找贵了，强制点开对比至少 3 个同款商品（图搜不足 3 个则补跑 `--mode smart-kw`）择真实最低价；`20%~30%` 确为全网最低价的须在 `decisions.json` 显式声明 `"low_margin_compared": true`；
    - 若充分比价 ≥ 3 个链接后最低价毛利仍 **< 20%**（含价格倒挂），直接放弃标为「未匹配」，绝不硬填低毛利链接（`step4_apply_and_export.py` 与 `step4_yuandian_push.py` 均内置物理硬拦截）。

---

## 三、目录结构

```text
pddauto/
├── SKILL.md                                  # 主执行规程与强制闸门 (v4.5.0)
├── README.md                                 # 仓库导览与双模式快速上手
├── VERSION                                   # 版本号 (4.5.0)
├── local_fleet.example.json                  # 多设备纯 Wi-Fi 集群配置模板（复制为 gitignored 的 local_fleet.json）
├── quick_validate.py                         # 全量 Python/Node 语法与单元测试一键自检
├── agents/
│   └── openai.yaml                           # Agent 界面展示与默认提示词
├── references/
│   ├── pricing-and-matching-contract.md      # 17 列架构（含 1688 起购数/下单倍数）、核价口径与状态枚举
│   ├── yuandian-saas-adapter.md              # 原点闪购管理后台 12 列适配、动态规则与结算安全锁
│   ├── anti-risk-and-device-sop.md           # 1688 静默防抢鼠标、多设备纯 Wi-Fi 接入矩阵、双 ADB 排障与双熔断 SOP
│   └── tool-io-schemas.md                    # 全部脚本 CLI 参数与 JSON 输入输出契约
└── scripts/
    ├── lib/
    │   ├── cdp_1688.py                       # 1688 静默后台 Chrome CDP 引擎（含业务标签页保护）
    │   ├── cdp_pdd_h5.py                     # 拼多多 H5 探活与历史兼容模块
    │   ├── cdp_yuandian.py                   # 原点闪购管理后台静默 CDP API 客户端（支持版本锁自动结算、禁取消）
    │   ├── channel_lock.py                   # 按设备隔离的文件通道锁与风控停机标记
    │   └── adb_pdd.py                        # 拼多多真机 Raw 帧缓冲 ADB + 常驻 Vision OCR 引擎（手机与平板通用）
    ├── tools/
    │   └── mac_ocr.swift                     # macOS Vision OCR Swift 源码（单帧 + --daemon 常驻，自动编译）
    ├── pdd_fleet.py                          # 多设备纯 Wi-Fi 集群 2 秒体检、USB 一键切无线与 GID/KW/SPU 智能分片器
    ├── step1_prepare.py                      # Step 1A (Excel): 读表锁 SKUID、下门店图、路由分类
    ├── step1_yuandian_pull.py                # Step 1B (原点后台): 拉队列/当前订单/在线规则 -> manifest.json
    ├── step2_1688_search.py                  # Step 2A: 1688 静默图搜/词搜/详情与二级 SKU 点击
    ├── step2_pdd_search.py                   # Step 2B: 拼多多图搜/防横幅词搜/批量SKU点选（内置假售罄与连超时双熔断）
    ├── step3_render_judge_sheet.py           # Step 3: 强制多模态审图拼图与证据文本生成
    ├── step4_apply_and_export.py             # Step 4A (Excel): 原子写回 + 红队自检 + 同步出 HTML
    ├── step4_yuandian_push.py                # Step 4B (原点后台): 零备注强校验回填 + 渠道同步 + 红队九项护栏自动结算
    ├── qnh_1688_validator.py                 # 牵牛花企业 1688 批量取真规格/价/库存/起购数/下单倍数与实库预校验
    ├── qnh_spu_extractor.mjs                 # 牵牛花后台 SPU 主图与指导价高速抓取器
    ├── export_visual_audit_html.py           # 单文件离线双向直检 HTML 看板导出器
    ├── audit_server.mjs                      # 可选本机 8899 看板直连写盘服务
    ├── capability_registry.json              # Skill 渐进式能力注册表 (v3)
    ├── route_skill.py                        # 任务/平台渐进式路由器
    ├── unit_alignment.mjs                    # 包装语义解析与单位对齐核心算法
    ├── test_pdd_fleet.py                     # v4.3 多设备集群体检、防打扰与双熔断单元测试
    ├── test_pdd_speed_engine.py              # 高吞吐 ADB/OCR 引擎单元测试
    ├── test_yuandian_adapter.py              # 原点闪购双模式适配与安全闸门单元测试
    ├── test_progressive_router.py            # 路由器单元测试
    └── test_ratio.mjs                        # 包装换算比率回归测试集
```

---

## 四、快速上手

### 模式 A：本地 17 列 Excel 寻源与直检看板（15 列原表自动升列）
```bash
python3 scripts/step1_prepare.py --excel /abs/path/to/target.xlsx --workdir /abs/path/to/work --only-unmatched
# 运行 step2_1688_search.py / step2_pdd_search.py / qnh_1688_validator.py 采集候选
# 运行 step3_render_judge_sheet.py 生成拼图 -> 多模态模型输出 decisions.json（1688 行含 moq 与 order_multiple）
python3 scripts/step4_apply_and_export.py --excel /abs/path/to/target.xlsx --decisions /abs/path/to/work/decisions.json
# 有牵牛花账号时交付前跑 100% 实库复核（含规格、库存与 P/Q 列起购数/下单倍数）：
python3 scripts/qnh_1688_validator.py --mode verify-excel --excel /abs/path/to/target.xlsx --sheet Sheet1
```

### 模式 B：原点闪购管理后台 (`saas.fuliops.cn/procurement-sourcing`) 实时订单寻源
```bash
# 1. 查看 9222 浏览器中原点后台待处理订单队列
python3 scripts/step1_yuandian_pull.py --list-tasks --port 9222

# 2. 拉取当前页面打开的订单与在线实时规则，产出同构 manifest.json
python3 scripts/step1_yuandian_pull.py --workdir /abs/path/to/work --only-pending --port 9222

# 3. 复用 Step 2 (1688 + 拼多多真机 App) & Step 3 (视觉拼图裁判) 产出 decisions.json

# 4. 预演校验 & 正式回填（同步 channel + 红队九项全绿自动「回传客户并结算」）
python3 scripts/step4_yuandian_push.py --workdir /abs/path/to/work --decisions /abs/path/to/work/decisions.json --port 9222 --dry-run
python3 scripts/step4_yuandian_push.py --workdir /abs/path/to/work --decisions /abs/path/to/work/decisions.json --port 9222 --auto-deliver
```

### 运行全量语法与单元测试自检
```bash
python3 quick_validate.py
```
