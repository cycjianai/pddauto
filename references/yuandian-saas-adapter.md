# 原点闪购管理后台适配规程 (Yuandian SaaS Admin Adapter Contract v4.5)

本规程定义 `pddauto` **模式 B（原点闪购管理后台 `https://saas.fuliops.cn/procurement-sourcing` 实时寻源订单）** 的全自动拉取、校验、回填与护栏结算标准。

> **核心架构原则**：仅替换 **Step 1（任务读取）** 与 **Step 4（结果回填）**；**Step 2（1688 静默搜图/牵牛花企业 API + 拼多多真机原生 App / 免拼收银台验价）** 与 **Step 3（多模态视觉拼图裁判）** 100% 复用与本地 Excel 模式完全相同的高标准内核。

---

## 一、双模式对照与自动分流

| 维度 | 模式 A：本地 Excel 17 列模式（含 1688 起购数/下单倍数） | 模式 B：原点闪购管理后台模式 (`yuandian_saas`) |
| :--- | :--- | :--- |
| **触发场景** | 用户指定本地 `.xlsx` 工作簿路径 | 用户要求处理 `saas.fuliops.cn/procurement-sourcing` 采购寻源订单，或 9222 浏览器当前打开管理后台订单 |
| **Step 1 入口** | `scripts/step1_prepare.py --excel <表.xlsx>` | `scripts/step1_yuandian_pull.py --workdir <dir> [--task-no ...]` |
| **规则源** | `references/pricing-and-matching-contract.md` | **先拉取在线实时规则** `GET /api/v1/admin/procurement-sourcing/rules`（落盘 `yuandian_rules.json`），与本 Skill 硬闸门叠加取严 |
| **中间契约** | `<workdir>/manifest.json` + `store/{row}.jpg` | **完全同构**（附带 `source_mode: "yuandian_saas"`, `task_no`, `yuandian_item_id`） |
| **Step 2 & 3** | 1688 静默 + 拼多多真机 App + 视觉裁判拼图 | **100% 复用**（零改动直接跑 `step2_1688_search.py` / `step2_pdd_search.py` / `step3_render_judge_sheet.py`） |
| **Step 4 入口** | `scripts/step4_apply_and_export.py`（写 17 列 + 出 HTML 看板） | `scripts/step4_yuandian_push.py --auto-deliver`（PATCH 12 列 + 同步 `channel` + 红队九项全绿自动回传结算） |
| **安全边界** | 原子替换 `.xlsx` + ZIP 校验 | **九项全绿自动调用 `/deliver` 回传结算；遇异常自动刹车停在 `ready_to_deliver`；物理严禁调用 `/cancel`** |

---

## 二、原点闪购管理后台 12 列与 API 映射契约

后台页面 `https://saas.fuliops.cn/procurement-sourcing` 内嵌 `<script type="application/json" id="agent-task-payload">` 并暴露标准 REST 接口（通过页面 `localStorage.getItem("admin_token")` 鉴权）：

| 后台列 | 字段名 (`PATCH` Key) | 权限与写入规范 |
| :---: | :--- | :--- |
| **A** | `skuid` | 🔒 只读锁行主键（`step4_yuandian_push.py` 强制校验与 `decisions.json` 100% 吻合） |
| **B** | `spuid` | 🔒 只读 |
| **C** | `product_name` | 🔒 只读 |
| **D** | `spec_name` | 🔒 只读（门店基础销售规格） |
| **E** | `retail_price` | 🔒 只读（若为 `0.00` 则不判 50% 毛利，但仍按全网低价高销严选） |
| **F** | `main_image_url` | 🔒 只读（若需 1688 副图补搜且同浏览器登录牵牛花，可按 SPUID 调牵牛花抓全套 `picUrlList`） |
| **G** | `supply_url` | ✏️ 干净详情页 URL：`https://detail.1688.com/offer/{oid}.html` 或 `https://mobile.yangkeduo.com/goods.html?goods_id={gid}` |
| **H** | `supply_spec` | ✏️ **零人工备注逐字符原值**（双层严格用英文分号加空格 `; `，100% 过 `step4_apply_and_export.validate_verbatim_spec` 闸门） |
| **I** | `checkout_url` | ✏️ 1688 同 `supply_url`；**拼多多一律强制留空 `""`（v4.4.2 死红线）**：回传时供货商品链接、供货规格、结算链接、下单比例、采购价、基础单位价全部按最新结果覆盖，且整单所有拼多多行（含货源池预匹配带出项）的旧结算链接必须清为空，绝不把维护前的旧结算链接回传给客户（`step4_yuandian_push.py` 自动清扫残留并以 `pdd_stale_checkout_urls=0` 硬拦截） |
| **J** | `order_ratio` | ✏️ 正数，按“一份采购可拆为多少个门店基础销售包装”计算 |
| **K** | `purchase_price` | ✏️ 浮点数保留两位小数（1688 核对阶梯价/起订量/分摊运费；拼多多核对常规店铺券/平台券/百亿补贴/大促直降后实付） |
| **L** | `unit_purchase_price` | 🔒 服务端自动按 `ROUND(purchase_price / order_ratio, 2)` 计算 |
| **隐藏字段** | `channel` | ✏️ **必须同步修正**：按 `supply_url` 自动推导为 `"1688"` 或 `"pdd"`，杜绝后台默认值 `"1688"` 污染拼多多行 |
| **判定字段** | `match_status` / `unmatched_reason` | ✏️ 命中写 `"matched"`（毛利须 ≥ 20%，其中 `20%~50%` 必须已点开比价 ≥ 3 个同款链接并标 `"low_margin_compared": true`）；找不到同款/最低价毛利低于 20%/组合/生鲜写 `"unmatched"` 并清空 G~K 字段、填入简明原因（注意：包装盒/礼盒规格带「+苹果」等自装说明直接匹配空礼盒，不按组合跳过） |

---

## 三、原点闪购专项工程与安全红线

1. **九项全绿自动回传结算 + 异常自动刹车 + 物理禁止取消订单（v4.0 安全红线）**：
   - `lib/cdp_yuandian.py` 仅提供带乐观锁 `expected_version` 与显式确认的 `deliver_task()`，**物理不实现 `/cancel`（「取消订单」）接口**。
   - 常规全自动订单统一使用 `step4_yuandian_push.py --auto-deliver`：只有当 `status == "ready_to_deliver"`、`pending == 0`、`matched > 0`（或显式允许全无同款退款）、服务端红队 `red_team_checks` 全绿且本地红队 `channel_mismatches=0`、`pdd_first_unverified_1688=0`、`pdd_stale_checkout_urls=0`、`bad_spec_annotations=0`、`tiny_cost_suspects=0`、`below_min_margin_20=0`、`price_inversions=0` 全部通过时，才自动调用 `/deliver` 完成「回传客户并结算」，回读确认 `status == "completed"` 并静默刷新后台页；
   - 任一护栏未通过（如存在毛利 < 20% 命中行、残留旧拼多多结算链接、疑似单片错算或自检失败）时，脚本自动刹车停在 `ready_to_deliver`（待回传）并列明阻断原因；对于毛利 < 50% 的货源池预匹配带出项，`step1_yuandian_pull.py --only-pending` 会自动一并拉入待重搜清单，强制比价 ≥ 3 个链接升级低价货源或在确认 < 20% 时标为未匹配放弃。
2. **保护 9222 业务标签页（严禁劫持或误关）**：
   - `lib/cdp_1688.py` 已内置受保护域名白名单（`saas.fuliops.cn`、`qnh.meituan.com`、`shangoue.meituan.com`、`nr.ele.me`、`saas-retail.ele.me`、`mini.guodongcheng.cn` 等）。
   - 若 9222 浏览器尚无 `1688.com` 标签页，必须通过 CDP `Target.createTarget(..., background=True)` 在后台静默新建独立标签页，**严禁**覆盖或关闭用户已打开的业务标签页。
3. **在线规则优先与版本留痕**：
   - 每次执行 `step1_yuandian_pull.py` 时，必先调用 `GET /api/v1/admin/procurement-sourcing/rules` 并落盘 `<workdir>/yuandian_rules.json`；若后台规则升级（如新增排除品类或格式要求），以在线最新版与本 Skill 强制闸门的**并集最严标准**执行。
4. **多人协作锁定保护**：
   - 若某行已被其他客服认领（`assignee_staff_id != current_staff.id`），`step4_yuandian_push.py` 立即拒绝覆盖，防止多人并发互踩。
5. **套装/规格表述歧义显式标注**：
   - 遇到门店标题写明多色套装（如 `柔雾粉+海盐蓝+缎光肤`）而 `spec_name` 误标 `1条` 等 ERP 脏数据时，在最终汇报中必须单独向操作员点明所填 `order_ratio` 的换算口径，方便人工点击结算前一键微调。
