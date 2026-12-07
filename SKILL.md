---
name: pddauto
description: 1688（双路径自适应：有牵牛花账号直连企业 1688 批量接口 0 滑块极速取真规格/起购数/下单倍数+导入前 100% 实库预检；无牵牛花账号走 Chrome CDP 100% 后台静默直读原始 skuInfoMap 与起购数/下单倍数）+ 拼多多（严禁拿电脑网页端批量扫候选商品页；找品、看图、多规格核价 100% 走 Android 真机原生 App 原生帧缓冲极速截屏 + 常驻 Vision OCR 守护进程 + 50ms Activity 栈防重复 + 同系列复用/批量 SKU 点选；仅在视觉裁判敲定最终链接后合成直达结算链：默认优先走「手机一键收藏 + 电脑 likes.html 收藏页全量 skuIdList 反解 + finally 零污染自动清理」（全程 0 次碰高风控网页 goods.html），网页商品页仅作为显式备选且内置连续 2 次失败熔断，收藏页遇「网络繁忙」直接识别限流停机）双平台采购寻源、食品/快消品第一轮拼多多物理硬锁（仅拼多多实搜无同款或毛利不达标方可转 1688）、多模态大模型批量图文核验裁判、零人工备注逐字符原样规格强校验、常规店铺券/百亿补贴实付核价、双模式任务适配（模式 A：标准 17 列 Excel 含 1688 P列起购数/Q列下单倍数原子回填与离线双向直检 HTML 看板；模式 B：原点闪购管理后台 `saas.fuliops.cn/procurement-sourcing` 12 列单单/多单攒批全自动无人值守寻源、动态规则同步、渠道对齐、红队九项全绿自动「回传客户并结算」+ 异常自动刹车停机）、偏远七省区收货地址同市/同省智能匹配与真实地区运费实测（常规地区直跑、新缺地区非阻塞兜底不卡停机）、全流程 Skill (v4.1.0)。
---

# 1688 & 拼多多多模态采购寻源与双模式全自动交付 Skill (`pddauto v4.1.0`)

本 Skill 是经 3,300+ 真实门店 SKU 实测、牵牛花 1688 接口导入验真与原点闪购管理后台全自动听单联调沉淀的 **v4.1 手机优先防风控 + 收藏页优先合成结算链 + 偏远地区同省运费核验生产标准架构**，支持：
- **双输入/输出模式自适应**：
  - **模式 A（本地 Excel 17 列工作簿模式，向下兼容 15 列输入并自动升列）**：`step1_prepare.py` ➔ 通用双引擎寻源 & 多模态裁判 ➔ `step4_apply_and_export.py`（17 列原子回填，1688 行必填 P 列 `起购数` + Q 列 `下单倍数` + 同步离线直检 HTML 看板）；
  - **模式 B（原点闪购管理后台全自动实时订单模式）**：`step1_yuandian_pull.py`（从 9222 端口读取 `saas.fuliops.cn/procurement-sourcing` 当前订单与在线实时 `/rules`）➔ **100% 复用同一套 1688 + 拼多多真机 App + 视觉裁判高标准内核** ➔ `step4_yuandian_push.py --auto-deliver`（零备注逐字节闸门 + `channel` 同步 + 红队九项全绿自动调用「回传客户并结算」完成闭环；遇异常自动刹车停在「待回传」，严禁自动取消订单）。
- **有牵牛花 / 无牵牛花双路径两手准备**：有牵牛花账号优先走企业 1688 批量接口 0 滑块取真规格、起购数（`minOrderQuantity`）与下单倍数（`batchNumber`）并 100% 实库预检；无牵牛花账号走 100% 后台静默 CDP 直读 `skuInfoMap` 与 `orderParamModel`。所有旧版盲填正则脚本、前台抢鼠标脚本均已彻底移除。

---

## 一、十大强制闸门（HARD GATES — 违背任何一条视为执行失败）

1. **【强制闸门 1：严禁盲填，必须过视觉拼图裁判】**
   - 严禁写脚本按正则/标题相似度直接把链接写入 Excel！
   - 每一批待入表商品，**必须**先运行 `scripts/step3_render_judge_sheet.py` 生成「门店主图 vs 供货商实拍图」对照拼图（每张 ≤10 行）和完整 SKU/属性文本，由**第一梯队多模态大模型**通过 `read_file` 实际看图 + 核对 SKU/属性/券后价并出具 `"visual_verified": true` 的 `decisions.json` 后，方可调用 `step4_apply_and_export.py` 入表。
   - **大模型能力硬要求**：Step 3 视觉裁判环节必须由具备细粒度视觉识别与多步算术推理能力的多模态强模型执行（如 Gemini Pro/旗舰多模态、Claude Sonnet/Opus、GPT-4o/5 视觉档）；切勿用纯文本或弱视觉模型硬跑该环节。
2. **【强制闸门 2：严禁抢占用户鼠标与浏览器焦点】**
   - 1688 全程通过 `scripts/step2_1688_search.py`（底层 `scripts/lib/cdp_1688.py`）以 **100% 后台静默 DOM 模式**运行：仅允许 `Page.navigate`、`DOM.setFileInputFiles`、`window.open` 同标签劫持、`el.click()`；**绝对禁止** `Input.dispatchMouseEvent`、`Page.bringToFront` 或弹出前台新标签。
3. **【强制闸门 3：严禁绕过任何验证码/滑块/风控】**
   - 任何脚本检测到 1688 滑块/登录拦截或拼多多风控/安全验证，必须**立即以退出码 `9` 停止**并回报用户。绝不尝试点击、计算、等待绕过验证码。
4. **【强制闸门 4：拼多多与 1688 核价口径写死】**
   - **拼多多**：必须计入常规 `店铺优惠 / 店铺券 / 无门槛店铺券 / 平台券 / 百亿补贴 / 官方补贴 / 大促直降` 后的**真实券后到手价**；**严禁计入**个人新客或客诉赔付类无门槛红包；严禁选用 `临期` 或已售罄 SKU；吃喝/洗护/纸品等标品优先选 `6/12/24` 整箱装，避免单瓶含运费高价陷阱。
   - **1688**：多维度双层 SKU（`options` 非空且目标不是首项）**必须**通过 `--mode detail` 传 `"option"` 静默点击后读取真价；必须核对 `attrs` 剔除假大牌/错类目链接；**必填** O 列无缩略后缀高清 CDN 主图 URL，以及 **P 列 `起购数`（正整数 ≥1，取牵牛花 `minOrderQuantity` 或 1688 起批量）** 与 **Q 列 `下单倍数`（正整数 ≥1，取牵牛花 `batchNumber` 或 1688 拍下倍数，为空/不限填 `1`）**（拼多多/组合/生鲜行 `P/Q` 严格留空）。
5. **【强制闸门 5：I 列《供货规格》零人工备注、逐字符原样匹配（1688 + 拼多多全平台死红线）】**
   - **所有平台（1688、拼多多及其他任何采购渠道）找链接填 `I 列（供货规格）` 时，绝对禁止添加任何人工备注、括号注释、品牌前缀或口语改写，必须一个字、一个符号、一个空格都不差地严格照抄商品页真实可选的原始规格！**
   - **严禁写入的垃圾注释示例**：`(包邮)`、`(N个起批)`、`（颜色随机同价）`、`（1袋3条）`、`（店铺优惠-X元券后）`、`（百亿补贴）`、`（大促直降）`、`（限量低价）`、`（官方旗舰店）`、`(共XX片)`、以及任何原文里不存在的单位换算/品牌前缀。
   - **严禁删改原文任何字符**：原文带条码（如 `6902890237754`）、带符号（`⚑☆`、`【建议拍10的倍数】`）、带连续多空格（如 `常规款   铜芯`）、带屏蔽星号（`半**田`）、带奇怪单字规格（如 `5`、`其他`、`如图`），都必须 **100% 逐字节照抄**，绝不“好心”补全或精简！
   - **1688 严格格式（直接取 `cdp_1688.py` 提取的底层 `skuModel.skuInfoMap` / `qnh_specs`）**：
     - **单层规格 / 工业规格型号表 / 3 层分号键值**：逐字节照抄 `skuInfoMap` 原始键（保留连续多空格与内部 `;`）。
     - **双层规格**：严格用英文分号+空格 **`第一层; 第二层`** 拼接（**绝对禁止**用 `" / "` 或纯空格，严禁漏写任一层）。
     - **无规格单品（`skuProps` / `skuInfoMap` 为空）**：严格填 1688 官方完整商品标题 `offerTitle`（去掉 ` - 阿里巴巴`）。
   - **拼多多严格格式**：逐字照抄拼多多 SKU 弹窗里对应真实选项的原文（双层用 `第一层; 第二层`），不得在末尾附加券后/补贴/大促/包邮等说明。
   - **严禁硬拼合成多 SKU**：如果门店卖 1 套（如 1 碗+1 勺、刀+叉、勾面+毛面、男戒+女戒），而供货商拆成了两个独立 SKU 售卖，**绝对禁止**自己写成 `A(¥x)+B(¥y)=1套` 这类不存在的假规格；必须另找“整套单 SKU”链接，找不到就如实标 `不匹配` 或 `组合商品`。
   - **代码层强拦截**：`step4_apply_and_export.py` 已内置零备注 + 1688 `skuMap` 逐字节强校验闸门，凡未逐字节命中真实规格或包含违规备注/分隔符的，直接报错阻断写入。
6. **【强制闸门 6：双模式原子回填 + 红队自检必跑 + 原点后台全自动回传结算护栏（v4.0 升级）】**
   - **模式 A（本地 Excel 17 列，自动兼容升列 15 列原表）**：所有写入必须经过 `scripts/step4_apply_and_export.py`：强制校验 `SKUID` 防串行、`A~G` 只读保护、`I` 列零备注逐字节规格强校验、`M` 列强制写 `=ROUND(L{r}/K{r},2)` 公式、**1688 行强校验必填正整数 `moq`（P 列 `起购数`）与 `order_multiple`（Q 列 `下单倍数`）**、自动清理 C/O/P/Q 列旧残留、写入前执行 `zipfile.testzip()` 校验，写入后自动输出红队自检（含 `miss_moq_1688=0` 与 `stale_moq_pdd=0`）。
   - **模式 B（原点闪购管理后台 12 列 — 全自动回传结算 + 异常自动刹车）**：所有回填必须经过 `scripts/step4_yuandian_push.py --auto-deliver`：强制校验 `SKUID` 锁行、复用零备注逐字节 `skuMap` 强校验闸门、自动同步 `channel`（`1688`/`pdd`）、核验服务端 `red_team_checks` 四项全绿（`zero_manual_notes` / `unit_price_formula` / `supply_url_valid` / `checkout_url_valid`）及本地红队审计。
     - **全自动回传放行（九项全绿自动点击/调用「回传客户并结算」`/deliver`）**：当 `status == "ready_to_deliver"`、`pending == 0`、`matched > 0`、`server_all_passed == true`、`channel_mismatches == 0`、`pdd_first_unverified_1688 == 0`、`bad_spec_annotations == 0`、`tiny_cost_suspects == 0`、`price_inversions == 0` 全部满足时，自动带当前 `state_version` 调用 `/deliver` 完成回传客户并结算，回读确认状态变为 `completed` 后静默刷新后台页；
     - **异常自动刹车保护**：任一项未通过（例如存在价格倒挂、疑似单片错算、整单 0 命中、尚有待处理行或四项自检未通过）时，脚本自动刹车安全停在 `ready_to_deliver`（待回传）并输出阻断原因供人工复核；
     - **绝对禁令**：脚本与 Agent **依然物理严禁调用「取消订单（`/cancel`）」**。
7. **【强制闸门 7：模式对应交付物强制验收】**
   - **模式 A（本地 Excel）**：`step4_apply_and_export.py` 每次提交 Excel 后**默认自动调用** `scripts/export_visual_audit_html.py`，基于最新落盘的 Excel 同步生成单文件离线直检看板 `<表名>_直检看板.html`，跑完必须同时交付 Excel 与同步 HTML 看板。
   - **模式 B（原点闪购后台）**：`step4_yuandian_push.py --auto-deliver` 回填并结算后默认静默刷新后台标签页并落盘 `yuandian_push_report.json`，确认四项红队自检全绿、`pending=0` 且 `final_status == "completed"`（若触发自动刹车则停在 `ready_to_deliver` 并列明原因）后交付大白话汇总清单。
8. **【强制闸门 8：食品与快消品「第一轮锁死拼多多」物理硬锁（不达毛利或无同款方可二轮转 1688）】**
   - **第一轮硬锁对象（`platform_policy = "pdd_first_lock"`）**：所有**食品吃喝类**（零食、饮料、速食、粮油调味干货、营养冲调、酒水乳饮、茶叶）与**快消日化类**（洗护、护肤美妆、纸品/洗脸巾/湿巾、卫生巾、家清洗衣液、母婴纸尿裤、宠物食品）商品。
   - **绝对禁止第一轮绕过拼多多抄近道**：**严禁**在未完成拼多多真机实搜前直接调用 1688 搜索，**严禁**直接沿用历史表自带的 1688 旧链或牵牛花 1688 缓存直接入表。
   - **第二轮有条件放行 1688（双物理铁证缺一不可，无 CLI 绕过参数）**：只有当以下两项同时满足时，才允许转去 1688 补找并入表：
     1. **磁盘实搜铁证**：`<workdir>/pdd_*/R{row}.json` 真实存在（且 `blocked != true`），证明第一轮已完成拼多多实搜；
     2. **结构化回退声明**：`decisions.json` 必须显式填写 `"pdd_fallback_reason"`，仅允许两个合法值——`"pdd_no_match"`（拼多多实搜无相似可售同款）或 `"pdd_low_margin"`（拼多多有同款但毛利 `< 50%` 或价格倒挂；附带 `"pdd_best_unit_price"` 时代码会强制复核毛利确实 `< 50%`，若拼多多已达标则物理阻断转 1688）。
   - **代码三点强拦截**：`step2_1688_search.py`、`step4_apply_and_export.py`、`step4_yuandian_push.py` 均已内置物理级拦截代码，凡未先在拼多多实搜就想搜 1688 或写 1688 链接的，直接报错阻断；红队自检强制核查 `pdd_first_unverified_1688 = 0`。
9. **【强制闸门 9：拼多多「手机找品核价 + 严禁网页端扫候选 + 默认收藏页优先合成结算链（0 次碰网页商品页）」防风控硬闸门（v4.1 升级）】**
   - **铁律 A（严禁拿电脑网页端找品或批量查候选）**：拼多多搜索找品、看实拍主图、多规格选品与券后核价 **100% 必须通过 Android 真机原生 App 完成**（`--mode smart-kw` / `--mode img` / `--mode inspect-sku`），**绝对禁止**在视觉裁判敲定最终商品前，把全部原始候选 `goods_id` 一股脑交给电脑 Chrome 网页端批量抓规格（极易触发拼多多网页端频控，连带把收藏页封成「网络繁忙」）。电脑网页端只允许在**最后一步**，针对已敲定同款的最终链接合成直达结算链和实测偏远地区运费。
   - **铁律 B（真实结算链接物理硬校验）**：所有拼多多命中行的 `checkout`（Excel J 列 / 原点后台 `checkout_url`）**必须**为真实直达结算链接：`https://mobile.yangkeduo.com/order_checkout.html?goods_id={gid}&sku_id={sid}&goods_number=1`，**绝对禁止**将 `goods.html?goods_id=...` 镜像复制到结算链接列，且**严禁携带 `group_id=`**（会触发排队拼团失败）。
   - **铁律 C（合成结算链默认主路径：手机一键收藏 + `likes.html` 收藏页反解，0 次碰网页 `goods.html`）**：运行 `step2_pdd_search.py --mode resolve-checkout --decisions <decisions.json> --in-place --port 9222` 时：
     1. **默认主路径（0 次访问网页 `goods.html`，最抗风控）—— 手机一键收藏 + 电脑 `likes.html` 收藏页全量 `skuIdList` 反解 + 零污染自动清理**：
        - 先在 Chrome 9222 后台快照 `https://mobile.yangkeduo.com/likes.html` 已有收藏（已存在的直接反解且绝不删除）；若收藏页提示「网络繁忙 / 系统繁忙」，**立即以退出码 `9` 停止并回报 `h5_network_busy_rate_limited`**（绝不误报成账号不一致）；
        - 其余仅对**最终选中的商品**按每批 `≤ 6` 品（稳落首页）由 Android 真机**仅点击左下角「收藏」**（严禁触碰右下角购买/支付按钮，0 弹密码框风险；遇商品已售罄/直链掩码立即识别不盲重试）→ Chrome 9222 重载 `likes.html` 读取 `window.rawData.baseStore.goodsSet[gid].skuIdList` 全量 SKU 编号 → **直接在该标签页内喂给 `transac_batch_checkout.html` 反解完整原样规格与真实结算链**（全程 **0 次**访问高风控网页 `goods.html`）；
        - **同号检测与零收藏夹污染铁律**：要求手机与 Chrome 9222 登录同一拼多多账号（不同号自动诊断 `account_mismatch_phone_vs_h5`）；无论成功、限流、账号不一致还是中途报错，`finally` 块**强制仅取消本次临时加入的收藏**，100% 保留用户原有收藏。
     2. **网页商品页备选（仅显式开启 `--allow-goods-fallback` 时按需启用 + 连错 2 次强制熔断）**：
        - 默认**关闭**，绝不在后台偷偷撞网页 `goods.html`；仅当手机临时不可用且显式传入 `--allow-goods-fallback` 时，才对失败项尝试 Chrome 后台 `goods.html` → `transac_batch_checkout.html`，且内置 **连续 2 次 `no_raw_data` 立即熔断**（`goods_h5_circuit_breaker`），绝不连续硬撞几十次升级账号风控。
   - **代码层强拦截**：`step4_apply_and_export.py` 与 `step4_yuandian_push.py` 均已物理阻断任何将 `goods.html` 或带 `group_id=` 的拼多多链接写入结算链接列的操作。
10. **【强制闸门 10：拼多多偏远地区收货地址智能匹配与真实运费核验闸门（v4.0 全自动升级）】**
    - **平台硬事实（偏远省区运费差异巨大，常规内地大多包邮）**：拼多多对西藏、新疆、内蒙古、青海、宁夏、甘肃、海南等 7 大偏远省区的运费（如内地 ¥0 包邮 vs 偏远地区 ¥28 运费或超区不发货）与内地差异巨大；而中国大部分常规包邮省市无需特意切换地址。拼多多结算页忽略链接里裸传的 `province_id`，必须基于账号地址簿里已保存的地址编号（`sel_address_id`）静默实测该地区真实运费与可达性（全程不改动默认地址）。
    - **建议提前常驻 7 大偏远省区参考地址**：在常用拼多多账号地址簿中提前预置西藏、新疆、内蒙古、青海、宁夏、甘肃、海南各 1 个非默认地址（保持常用包邮地址为默认地址不变）。
    - **开工自动分流（精准同市/同省匹配 + 全自动不阻塞卡死）**：
      - **非偏远常规地区门店**（如江浙沪、广东、福建、山东、河南、湖北、四川、湖南等常规包邮区，且用户未特殊指定）：直接按账号默认包邮地址执行，**无需停机**；
      - **偏远省区或用户明确指定地区的门店**：执行 `python3 scripts/step2_pdd_search.py --workdir <dir> --mode check-region --region "<目标地区>" --non-blocking --port 9222`（人工交互严格核查可去掉 `--non-blocking`）：
        1. **同市精确命中或同省自动匹配（`found: true`，如「呼和浩特/赤峰」自动匹配已存的「内蒙古通辽」，「拉萨」自动匹配已存的「西藏林芝」）**：取出 `recommended_address_id`（`sel_address_id`）与 `recommended_snapshot_id`，在拼多多核价阶段必须执行 `--mode check-freight --sel-address-id <id>` 实测该地区**真实运费与是否超区不可达**，淘汰超区或高运费倒挂链接，并将真实含运费到手价计入核价；
        2. **全自动无人值守模式遇未预置的新地区（`--non-blocking` 且 `found: false`）**：**不中断阻塞全自动流程**，自动降级按账号默认地址继续完成寻源与交付，并在最终汇报里明确标注「地址簿暂无该地区地址，本次已按默认地址核价，如客户有运费反馈可补充该地区地址」；若为人工交互严格指定地区（不带 `--non-blocking`，退出码 `4`），再暂停询问用户确认补充地址。
    - **交付结算链干净红线**：`sel_address_id` 仅用于寻源核价阶段的地区运费实测；最终写入 Excel J 列或原点后台 `checkout_url` 的标准结算链接**依然保持干净无操作员个人地址参数**（`https://mobile.yangkeduo.com/order_checkout.html?goods_id={gid}&sku_id={sid}&goods_number=1`）。


---

## 二、固定端到端执行流水线（严禁跳步）

> 详细业务规则、防风控设备配置、原点后台适配与脚本 JSON Schema 见四份随附合同：
> - 核价、匹配容差与 17 列表格枚举：[references/pricing-and-matching-contract.md](references/pricing-and-matching-contract.md)
> - 原点闪购管理后台适配规程（12 列/动态规则/安全锁）：[references/yuandian-saas-adapter.md](references/yuandian-saas-adapter.md)
> - 浏览器静默控制与真机 ADB 规程：[references/anti-risk-and-device-sop.md](references/anti-risk-and-device-sop.md)
> - 全部脚本 CLI 与 JSON 输入输出契约：[references/tool-io-schemas.md](references/tool-io-schemas.md)

### Step 0：任务模式判定 + 环境核对与「有/无牵牛花」双路径分流（开工必查）
0. **【首先判定任务输入/输出模式】**：
   - 用户提供本地 `.xlsx` 路径 → 走 **模式 A（Excel 模式）**；
   - 用户要求处理原点闪购「采购寻源订单」或 9222 浏览器已打开 `saas.fuliops.cn/procurement-sourcing` → 走 **模式 B（原点闪购管理后台模式）**（先读在线 `/rules`，详看 `references/yuandian-saas-adapter.md`）。
1. **【开工必问：确认用户是否有牵牛花账号 → 自动分流两手准备】**
   - 先自动检查本机常规 Chrome（`9222..9229`）是否已有登录态的牵牛花标签页（`qnh.meituan.com`）；若未检测到，**开工前必须明确询问用户是否有牵牛花账号**：
   - **路径 A（有牵牛花账号 — 极速 100% 企业 API 实库直连路径）**：
     - 牵牛花 1688 接口（`/qnh-gw2/scm/online-procure/batch-query-channel-goods` 等）受网关鉴权与美团 H5Guard 保护，**必须使用当前用户自己在常规 Chrome 登录后的会话**（严禁硬编码或跨用户共享他人 Cookie）。
     - 请用户在常规 Chrome 登录牵牛花后：1688 候选的详情/全规格/价/库存拉取优先直走 `scripts/qnh_1688_validator.py --mode fetch-offers`（25~50 品/批、~65ms/品、0 1688 滑块），模式 A 交付前必跑 `--mode verify-excel` 对全部 1688 行做 **100% 实库预校验**；模式 B 亦可顺手通过牵牛花按 SPUID 抓取全套副图以提升 1688 以图搜图命中率。
   - **路径 B（无牵牛花账号 — 独立通用零备注直抓路径）**：
     - 完全不依赖牵牛花账号；1688 详情统一走 `scripts/step2_1688_search.py --mode detail`（底层 `cdp_1688.py` 自动在后台新建独立 1688 标签页，绝不劫持 `saas.fuliops.cn`/`qnh.meituan.com` 等业务标签页，并直读 `window.context...skuModel.skuInfoMap` + `offerTitle` 提取原始规范键）；
     - 严格配合 `step3_render_judge_sheet.py` 与 Step 4 零人工备注 + 逐字节 `skuMap` 强校验闸门，**绝不自造或改写规格**。
2. **数据与门店主图**：模式 A 若原表缺 `G/F` 列可用 `qnh_spu_extractor.mjs` 补全；模式 B 直接由 `step1_yuandian_pull.py` 从后台拉取订单与主图。
3. **1688 浏览器**：确认常规 Chrome 调试端口已开（`9222..9229` 任意端口，模式 B 优先复用已登录 `saas.fuliops.cn` 的 `9222` 端口）且 1688 可正常访问。
4. **拼多多真机**：确认 `adb devices` 在线（同时支持 USB 序列号与无线 ADB `ip:port`）且真机已登录拼多多 App。
5. **【偏远/指定地区任务自动匹配】拼多多收货地址簿地区核对**：门店属于西藏、新疆、内蒙古、青海、宁夏、甘肃、海南 7 大偏远省区或用户明确指定地区时，执行 `python3 scripts/step2_pdd_search.py --workdir <dir> --mode check-region --region "<目标地区>" --non-blocking --port 9222`（自动支持同市精确命中与同省兜底匹配）；命中后全程用对应 `sel_address_id` 实测目标地区真实运费与可达性；全自动模式下若遇新缺地区不阻塞停机，按默认地址完成并在汇报中注明。普通内地常规包邮地区直接正常核价。

### Step 1：数据预处理、主图缓存与双平台分流（按模式二选一，产出同构 `manifest.json`）

- **模式 A（本地 Excel 15/17 列）**：
```sh
python3 scripts/step1_prepare.py \
  --excel /abs/path/to/target.xlsx \
  --workdir /abs/path/to/workdir \
  --only-unmatched
```
- **模式 B（原点闪购管理后台 12 列订单）**：
```sh
# 可选：先查看后台队列中有哪些订单
python3 scripts/step1_yuandian_pull.py --list-tasks --port 9222

# 拉取当前页面打开的订单（或传 --task-no 指定订单号）及在线实时规则
python3 scripts/step1_yuandian_pull.py \
  --workdir /abs/path/to/workdir \
  [--task-no YD-20261122-CG-000001] \
  --only-pending --port 9222
```
- **统一产出**：`<workdir>/store/{row}.jpg` 与 `<workdir>/manifest.json`（含锁定 `skuid` 与 `route`: `1688` / `pdd` / `combo` / `fresh`；模式 B 额外落盘 `yuandian_rules.json` 与 `yuandian_task.json`）。
- 对 `combo` / `fresh` 行核对确认后，直接写入 `status_only: "组合商品"` / `"生鲜蔬果本地采购"`（免检索）。

### Step 2：双引擎静默/真机并发采集（不调视觉模型，纯确定性脚本）

#### 通道 A — 1688 静默后台采集（百货 / 五金 / 文具 / 家居 / 宠物 / 贴牌日化优先）
1. **先以图搜图**（获取前 60 个候选）：
   ```sh
   python3 scripts/step2_1688_search.py --workdir <dir> --mode img --rows-file <1688_rows.json>
   ```
2. **轻量规则粗筛 Top 2~4**：从 `<workdir>/aliimg/{row}.json` 过滤掉异品类和低销幽灵店，按「品牌/规格词命中 + 高销量 + 合理价位」挑出 Top 2~4 写入 `<detail_plan.json>`。图搜无结果的补跑 `--mode kw`。
3. **获取候选详情与全量真规格（按 Step 0 选定的路径执行）**：
   - **路径 A（有牵牛花账号 — 极速 0 滑块通道）**：直接运行 `scripts/qnh_1688_validator.py --mode fetch-offers --oids-file <oids.txt> --out-json <workdir>/qnh_1688_db.json` 调用牵牛花 `POST /qnh-gw2/scm/online-procure/batch-query-channel-goods`（单次 25~50 个 offerId，~65ms/品，0 1688 滑块），一次性拿齐**牵牛花官方规范 `channelSpecName`、全规格价、实时库存、`minOrderQuantity`（起购数）、`batchNumber`（下单倍数）、混批量与高清主图**；交付前必跑 `scripts/qnh_1688_validator.py --mode verify-excel --excel <表.xlsx>` 做 **100% 实库预校验（含规格、在售状态、库存与 P/Q 列起购数/下单倍数逐行比对）**。
   - **路径 B（无牵牛花账号 — 或需补看 1688 `attrs` 商品属性页时）**：运行静默详情抓取（每 18 个自动冷却 65 秒）：
     ```sh
     python3 scripts/step2_1688_search.py --workdir <dir> --mode detail --plan-file <detail_plan.json>
     ```
     - 底层 `cdp_1688.py` 已升级直读 `window.context...skuModel.skuInfoMap`、`orderParamModel` 与 `offerTitle`（保留连续多空格、3 层分号键、同名双层去重，并提取 `moq` / `order_multiple`），严禁自己编造或改写规格；若目标规格不在默认首项且需核对实价，必须追加带 `"option": "目标一级规格名"` 的计划再跑一次 `--mode detail`。

#### 通道 B — 拼多多真机原生 App 高速采集（食品 / 快消品【第一轮物理锁死】，百货二轮兜底）
1. **单队列连续跑 + 标品首轮 `max_cards=2` + 同系列去重复用**（v3.6 高吞吐规范）：
   - **严禁把首轮拼多多任务拆成多个停顿子批干等看图**：将本单全部拼多多首轮任务放入同一份 `<pdd_kw_jobs.json>` 连续执行，Agent 边等后台跑队列、边流式读取已落盘的 `R*.json` 生成拼图审校，彻底消除批间空窗；
   - **首轮标品默认 `max_cards: 2`**（二轮补搜再升至 `3`）；迷你装 `25g/30ml/180ml` 必须设 `"sort_sales": false`；
   - **同品牌同系列多规格复用**：相同关键词自动去重，不同规格同系列商品可配 `"reuse_from": <主行号>` 直接复用已抓候选（自动落盘各行独立 `R{row}.json`，不破坏 Step 3/4 铁证闸门）。
   ```sh
   python3 scripts/step2_pdd_search.py --workdir <dir> --mode smart-kw --jobs-file <pdd_kw_jobs.json>
   ```
2. **非标品或词搜未命中 → 跑相册单件原子流以图搜图**（`finally` 自动删手机图，0 相册污染）：
   ```sh
   python3 scripts/step2_pdd_search.py --workdir <dir> --mode img --jobs-file <pdd_img_jobs.json>
   ```
3. **两轮流转红线（严禁破坏第一轮锁死）**：
   - **食品 / 快消品（`pdd_first_lock`）**：第一轮**必须**先完成拼多多实搜（产出 `pdd_*/R{row}.json`）并经视觉核价；**仅当拼多多实搜无相似同款（`pdd_no_match`）或毛利未达 50%（`pdd_low_margin`）时**，才允许第二轮转入 1688 补找并在 `decisions.json` 填写 `pdd_fallback_reason`（否则 Step 2A 与 Step 4 均物理报错阻断）。
   - **非快消百货 / 五金 / 文具 / 家居（`1688_first`）**：第一轮优先 1688；1688 无合适源头、起批量过高或单价过高时，可切拼多多兜底。
4. **多 SKU 精确核价（手机优先）与真实结算链接反解（默认收藏页优先，0 次碰网页商品页，v4.1）**：
   - **多 SKU 选品与核价优先在手机真机 App 完成**（严禁把未看图筛选的全部原始候选 `goods_id` 批量丢给电脑网页端查规格！）：通过单会话批量 SKU 点选复用同一常驻 OCR 守护进程查看真实券后价与多规格文本：
     ```sh
     python3 scripts/step2_pdd_search.py --workdir <dir> --mode inspect-sku --jobs-file <pdd_inspect_jobs.json>
     # 单品临时核查仍兼容：--gid <goods_id> --taps "目标规格词" --tag R<row>
     ```
   - **Step 3 视觉裁判敲定最终商品后、Step 4 回填前（拼多多行必跑）：只对最终选中的链接合成真实结算链（默认走「手机一键收藏 + 电脑 `likes.html` 收藏页反解 + 零污染自动清理」，全程 0 次碰网页 `goods.html`）**：
     ```sh
     python3 scripts/step2_pdd_search.py --workdir <dir> --mode h5-probe --port 9222
     python3 scripts/step2_pdd_search.py --workdir <dir> --mode resolve-checkout --decisions <workdir>/decisions.json --in-place --port 9222
     ```
     （报告 `resolve_checkout_report.json` 会完整记录 `primary_plan: "likes_primary"`、`plan_b_fetched`、`plan_b_cleanup`、`goods_fallback_triggered` 与逐行 `checkout_plan`；仅当确需查看**最终少数已选中商品**的全量原始规格时，才可用 `--mode h5-inspect --gids <最终选中gid>`，同样默认走收藏页 0 次碰 `goods.html`。如收藏页提示「网络繁忙」会直接以退出码 `9` 停止，绝不硬撞；如提示 `account_mismatch_phone_vs_h5`，提醒用户将手机与 Chrome 9222 切到同一拼多多账号后重试；仅当手机临时不可用时才可显式传 `--allow-goods-fallback` 开启带连错 2 次熔断保护的网页商品页备选。）

### Step 3：强制多模态图文核验裁判（分水岭闸门）
1. **生成对照拼图与完整证据文本**（每批 ≤10 行，确保图片文字清晰可读）：
   ```sh
   python3 scripts/step3_render_judge_sheet.py \
     --manifest <workdir>/manifest.json \
     --workdir <workdir> \
     --platform 1688 \
     --rows '[...]' \
     --out-prefix <workdir>/judge/b1_1688
   ```
   （拼多多批次将 `--platform` 改为 `pdd`。）
2. **多模态大模型逐行审图决策**：
   - 使用 `read_file` 查看每张 `<out-prefix>.jpg` 拼图，结合 `<out-prefix>.txt` 中的 SKU 列表、券/补贴 OCR、`attrs` 属性，按 `references/pricing-and-matching-contract.md` 逐行输出 `decisions.json`。
   - **每一条命中项必须核实**：视觉同款 + 品牌吻合 + 包装比例 `units` 正确（拒绝单片错算）+ 拼多多常规券/补贴已计入 + 1688 已带高清 `img_url` 及真实正整数 `moq`（起购数）/ `order_multiple`（下单倍数）+ `"visual_verified": true`。
   - 确属全网无在售同款或线下专供迷你装的，绝不硬填，归入交付时的“待拍板清单”并附最优替代参考。

### Step 4：双模式原子回填 + 红队自检 + 交付验收（按模式二选一，消费同构 `decisions.json`）

#### 模式 A — 本地 17 列 Excel + 同步 HTML 直检看板
```sh
python3 scripts/step4_apply_and_export.py \
  --excel /abs/path/to/target.xlsx \
  --decisions <workdir>/decisions_b1.json \
  --pdd-img-dirs "<workdir>/pdd_kw,<workdir>/pdd_img"
```
- **必检红队自检输出**：
  - `bad_formula=0`、`stale_c_matched=0`、`stale_o_pdd=0`、`miss_o_1688=0`、`miss_moq_1688=0`、`stale_moq_pdd=0`、`pdd_first_unverified_1688=0`；
  - 有牵牛花账号时交付前必跑 `qnh_1688_validator.py --mode verify-excel`，确认 `Mismatches: 0 | Delisted: 0 | OOS(stock=0): 0 | MOQ/Multiple mismatches: 0`；
  - 若 `tiny_cost_suspects`（疑似单片错算）非空，必须立即复核 `K` 比例；
  - 若 `single_pack_low_margin`（`K=1` 且毛利 `<25%`）中存在标品单瓶/单包高价陷阱，必须回炉 Step 2 补搜整箱/多包装降本后重新运行 Step 4；
  - 若存在 `price_inversions`（单位采购价 > 门店原价），必须二次核实是否为全网真实底价倒挂并在交付说明中单列。
- **同步交付物验收**：
  - 确认 `<excel_stem>.xlsx` 与 `<excel_stem>_直检看板.html` 均已落盘更新，看板中 1688 CDN 图与拼多多内嵌实拍头图均正常展示，且导入导出已核对 Excel 严格保留单 `.xlsx` 后缀与全部 `不匹配` 标记。

#### 模式 B — 原点闪购管理后台 12 列订单全自动回填与护栏结算（v4.0）
```sh
# 可选预演校验（不写后台，只跑零备注/skuMap/SKUID/拼多多结算链全套硬闸门）：
python3 scripts/step4_yuandian_push.py \
  --workdir /abs/path/to/workdir \
  --decisions <workdir>/decisions.json \
  --port 9222 --dry-run

# 正式回填 + 自动同步 channel(1688/pdd) + 红队九项全绿自动「回传客户并结算」+ 静默刷新页面：
python3 scripts/step4_yuandian_push.py \
  --workdir /abs/path/to/workdir \
  --decisions <workdir>/decisions.json \
  --port 9222 --auto-deliver
```
- **必检红队验收与自动结算护栏**：
  - 确认服务端 `red_team_checks` 四项全为 `true`（`zero_manual_notes`、`unit_price_formula`、`supply_url_valid`、`checkout_url_valid`），`channel_mismatches=0`、`pdd_first_unverified_1688=0`、`bad_spec_annotations=0`、`tiny_cost_suspects=0`、`price_inversions=0`、`pending=0` 且 `matched > 0`；
  - **九项全绿自动回传客户并结算**：全部通过时 `--auto-deliver` 自动带当前 `state_version` 调用 `/deliver` 完成回传客户并结算，回读确认状态变为 `completed`；
  - **异常自动刹车**：存在价格倒挂、疑似单片错算、整单 0 命中或四项自检任一不通过时，自动刹车安全停在 `ready_to_deliver`（待回传）并列明刹车原因等待人工拍板；**绝不自动调用「取消订单」**。

---

## 三、目录结构与核心脚本清单

```text
procurement-sourcing/
├── SKILL.md                                      # 主执行规程与十大强制闸门 (v4.1.0，手机找品核价 + 收藏页优先合成结算链0碰网页商品页 + 连错2次熔断 + 全自动护栏结算 + 偏远七省同省运费实测)
├── references/
│   ├── pricing-and-matching-contract.md          # 17 列架构（含 1688 起购数/下单倍数）、核价口径与状态枚举
│   ├── yuandian-saas-adapter.md                  # 原点闪购管理后台 12 列适配、动态规则与结算安全锁
│   ├── anti-risk-and-device-sop.md               # 1688 静默防抢鼠标、防滑块节奏与真机 ADB 高速采集规范
│   └── tool-io-schemas.md                        # 全部脚本 CLI 参数与 JSON 输入输出契约
└── scripts/
    ├── bin/mac_ocr                               # macOS Vision OCR 可执行文件（支持 --daemon 常驻，源码更新自动重编）
    ├── tools/mac_ocr.swift                       # mac_ocr Swift 源码（单帧 + --daemon 常驻模式）
    ├── lib/
    │   ├── cdp_1688.py                           # 1688 静默后台 Chrome CDP 引擎（自动保护业务标签页）
    │   ├── cdp_pdd_h5.py                         # 拼多多 H5 1 秒探活 + 防风控收藏页优先结算链合成（默认手机一键收藏+likes.html，0碰网页goods.html；显式备选带连错2次熔断与网络繁忙直停）
    │   ├── cdp_yuandian.py                       # 原点闪购管理后台静默 CDP API 客户端（物理禁调用结算/取消）
    │   └── adb_pdd.py                            # 拼多多真机原生帧缓冲 ADB + 常驻 Vision OCR + 安全一键收藏/取消引擎
    ├── step1_prepare.py                          # Step 1A (Excel): 读表锁 SKUID、下门店图、路由分类
    ├── step1_yuandian_pull.py                    # Step 1B (原点后台): 拉队列/当前订单/在线规则 -> 同构 manifest.json
    ├── step2_1688_search.py                      # Step 2A: 1688 静默图搜/词搜/详情与二级 SKU 点击
    ├── step2_pdd_search.py                       # Step 2B: 拼多多防横幅词搜(去重/复用)/相册搜图/批量SKU点选/H5探活与提取
    ├── step3_render_judge_sheet.py               # Step 3: 强制多模态审图拼图与证据文本生成
    ├── step4_apply_and_export.py                 # Step 4A (Excel): 原子写回 + 红队自检 + 自动同步出 HTML
    ├── step4_yuandian_push.py                    # Step 4B (原点后台): 零备注强校验回填 + 渠道同步 + 服务端红队验证
    ├── test_yuandian_adapter.py                  # 原点后台双模式适配与安全闸门确定性单元测试
    ├── export_visual_audit_html.py               # 单文件离线双向直检看板导出器（支持直读 Excel + 嵌 PDD 图）
    ├── qnh_spu_extractor.mjs                     # 牵牛花后台 SPU 主图与指导价高速抓取器
    ├── qnh_1688_validator.py                     # 牵牛花企业 1688 批量查真规格/价/库存与导入前预校验器
    └── audit_server.mjs                          # 可选本机 8899 看板直连写盘服务
```
