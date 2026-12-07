# 防风控、静默不抢鼠标与高吞吐设备接入 SOP (Anti-Risk & Device SOP v4.1)

本手册为**不可违背的工程操作红线**，保证连续处理数百个商品零滑块、零风控、零干扰用户正常使用电脑。

---

## 一、1688 浏览器控制铁律（100% 后台静默，绝不抢鼠标与焦点）

### 1. 启动常规调试 Chrome（严禁使用 webdriver/测试浏览器）
1. 从 `9222` 端口开始检查空闲端口（`lsof -i :9222`），占用则顺延 `9223`、`9224`...
2. 使用系统原生 Chrome 启动独立配置目录（完全避开 `navigator.webdriver` 与自动化横条）：
   ```sh
   /Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome \
     --remote-debugging-port=9224 \
     --user-data-dir="/tmp/chrome_dev_session_9224" &
   ```
3. 请用户在其中登录一次 1688（及牵牛花，如需抓主图）。之后 `lib/cdp_1688.py` 自动嗅探 `9222..9229` 端口依附。
4. 每次依附浏览器后，`lib/cdp_1688.py` 自动执行 `Browser.setDownloadBehavior({"behavior": "default"})`，防止下载文件名变成无后缀 GUID。

### 2. 严禁抢占用户鼠标与窗口焦点（硬约束）
- **允许的操作**：`Page.navigate`、`DOM.setFileInputFiles`、在同标签页注入 `window.open = url => { location.href = url; return window; }` 钩子、纯 DOM `el.click()`、`Runtime.evaluate`。
- **绝对禁止的操作**：
  - ❌ 禁止调用 `Input.dispatchMouseEvent` / `Input.dispatchKeyEvent`；
  - ❌ 禁止调用 `Page.bringToFront`；
  - ❌ 禁止在 1688 搜图时弹出新前台标签页。

### 3. 1688 防滑块节奏与遇验即停
- **以图搜图 (`--mode img`)**：默认执行 **`--img-burst 12 --img-cooldown 45 --img-delay-min 5.2 --img-delay-max 6.8`**（每搜 12 张图自动静默冷却 45 秒，单次间隔 `5.2~6.8s`），防止短时突发限流。
- **关键词补搜 (`--mode kw`)**：默认执行 **`--kw-burst 4 --kw-cooldown 55`**（每 4 次词搜冷却 55 秒，单次间隔 `4.8~6.2s`），连续 2 次空结果立即判定软限流并以退出码 `9` 安全中止。
- **详情页抓取 (`--mode detail`)**：严格执行 **`--burst 18 --cooldown 65`**（每抓 18 个详情强制静默冷却 65 秒，单次请求间隔 `3.8~4.7s`），有牵牛花账号时优先走 `qnh_1688_validator.py` 0 滑块企业接口。
- 一旦 `RISK_JS` 检测到任何滑块、安全验证、登录失效或 `punish/captcha` 跳转，脚本**立刻以退出码 `9` 中止**并回报用户。**严禁绕过、破解或强行重试验证码**。

---

## 二、拼多多真机原生 App 高吞吐原子流铁律（Raw ADB + 常驻 Vision OCR + 静默 H5 辅助）

### 1. 为什么主通道用真机原生 App，且 v3.6 提速 3~4 倍？
- 拼多多 Web/H5 端风控严且未登录时不可用；USB 连接已登录的 Android 真机驱动原生 App，可连续执行数百次检索零拦截，并读取真实店铺券与百亿补贴到手价。
- **v3.6 底层极速管线（不降准确度、不绕风控）**：
  1. **原生帧缓冲截屏（`adb exec-out screencap`）**：绕过手机端单线程软件 PNG 压缩（`screencap -p` 约 2.2s/帧），直取原始 RGBA/RGBX 帧缓冲并在 Mac 端 24ms 解码落盘 JPEG（实测 ~0.55s/帧，提速 4 倍；遇到非标准像素格式自动回退 `screencap -p`）。
  2. **常驻 Vision OCR 守护进程（`mac_ocr --daemon`）**：整批队列只冷启一次 macOS Vision 框架，热态 OCR 仅 ~180ms/帧（比逐帧冷启提速 2 倍）；源码更新后 `resolve_ocr()` 自动重新编译。
  3. **50ms Activity 栈校验 + 零重复详情截屏**：用 `dumpsys activity com.xunmeng.pinduoduo`（~50ms）直接判断当前是否回到搜索页及卡片 `goods_id` 是否重复，重复卡片 0 截屏直接跳过；详情页复用同一帧 `det` 进入 SKU 抓取，短抽屉跳过冗余上滑。
  4. **单队列连续执行 + 同系列去重复用**：整单首轮拼多多任务一次喂入同一 `--jobs-file`（标品首轮 `max_cards: 2`），相同关键词自动去重、同品牌多规格支持 `"reuse_from"` 复用，Agent 边跑边流式审图，彻底消除批间停顿。

### 2. 拼多多检索与核价通道策略
1. **智能关键词通道（`--mode smart-kw`，标品首选）**：
   - **大牌横幅避让坐标**：威露士、海天、蒙牛、清扬、全棉时代、味滋源等大品牌搜索页顶部会渲染 `y=650~1000` 的旗舰店广告横幅，旧脚本点 `(300, 950)` 会全部点空。`smart_kw_search` 写死了四点级联探测坐标 `[(300, 1080), (900, 1080), (300, 1800), (900, 1800)]`，跳过已售罄/重复 `goods_id`，实测命中率 **100%**。
   - **迷你/旅行装必须关销量排**：搜索 `25g / 30ml / 180ml / 1.5L` 等小规格或冷门规格时，必须传 `"sort_sales": false`，防止按销量排序把正装大瓶顶到最前淹没目标小规格。
2. **相册单件原子流以图搜图通道（`--mode img`，非标品/词搜未命中兜底）**：
   - 推送单张门店图至 `/sdcard/DCIM/Camera/` 并发送 `MEDIA_SCANNER_SCAN_FILE` 广播；
   - 唤起 `pinduoduo://com.xunmeng.pinduoduo/search_image_capture.html`，经像素向量校验确认相册缩略图匹配后点击识图；
   - **`finally` 强制物理粉碎**：无论成功、超时还是报错，必执行 `rm -f` 删除手机临时图并再次广播刷新媒体库，保证真机相册 **0 留存、0 污染**。
3. **拼多多找品核价铁律 & 收藏页优先合成结算链（`--mode h5-probe` / `--mode resolve-checkout`，v4.1）**：
   - **严禁拿电脑网页端找品或批量查候选商品页**：拼多多找品、看图、多规格选品与券后核价 **100% 在 Android 真机原生 App 完成**；绝不允许在视觉裁判前把未筛选的全部候选 `goods_id` 丢给网页端批量查规格（会快速触发拼多多网页端频控，连累收藏页一起报「网络繁忙」）。电脑网页端仅在最后一步针对已敲定的最终链接合成直达结算链与实测偏远地区运费。
   - 底层 `lib/cdp_pdd_h5.py` 使用独立临时后台标签页（`Target.createTarget(..., background=True)` 并在 `finally` 关闭，绝不抢焦点/绝不碰业务标签页）。
   - **默认主路径（0 次访问高风控网页 `goods.html`，最稳抗风控）—— 手机一键收藏 + 电脑 `likes.html` 收藏页反解**：
     1. 先快照 `https://mobile.yangkeduo.com/likes.html` 已有收藏（已存在的直接反解且绝不删除）；若收藏页出现「网络繁忙，请稍后再试 / 系统繁忙」，**立即判定 `h5_network_busy_rate_limited` 并以退出码 `9` 停止**（绝不误报成账号不一致）；
     2. 其余仅对**最终选中的商品**按每批 `≤ 6` 品由 Android 真机**仅点击左下角 `收藏`（`x < 45%W, y > 84%H`）**，**绝不触碰右下角购买/支付区**（彻底杜绝误弹多多钱包密码框；若遇到「商品已售罄，推荐以下相似商品」立即识别不盲重试）；
     3. Chrome 9222 重载 `likes.html` 读取 `window.rawData.baseStore.goodsSet[gid].skuIdList` 全量 SKU 编号，直接在该标签页内喂给 `transac_batch_checkout.html` 反解全部原样规格与真实结算链（**0 次碰网页 `goods.html`**）；
     4. **同号校验与 `finally` 零污染清理**：若手机与电脑非同一拼多多账号，立即识别并回报 `account_mismatch_phone_vs_h5`；无论成功、限流、失败还是账号不匹配，`finally` 强制仅取消本次临时加入的收藏（绝不误删用户原有收藏）。
   - **网页 `goods.html` 备选（默认关闭，仅显式传 `--allow-goods-fallback` 按需开启 + 连错 2 次强制熔断）**：
     - 仅在手机临时不可用时显式启用，后台读取 `goods.html` `window.rawData` → `transac_batch_checkout.html`；内置 **连续 2 次 `no_raw_data` 立即熔断**（`goods_h5_circuit_breaker`），绝不连续硬撞把账号撞成全站「网络繁忙」。
4. **单会话批量 SKU 点选核价通道（`--mode inspect-sku --jobs-file`）**：
   - 需要查看多规格选项和真机专属店铺券/百亿补贴实价时，**优先使用手机单会话批量 SKU 点选**（复用同一常驻 OCR 守护进程，且目标 SKU 在折叠区以下时自动下滑一次再点选），严禁改用电脑网页端批量扫候选，也严禁循环冷启动十几次单条命令。

### 3. 拼多多遇验即停与隐私脱敏
- 任何页面 OCR 出现 `请完成验证|安全验证|请先登录|操作频繁|访问频繁|实名认证|账号存在风险`，或电脑网页收藏页出现 `网络繁忙|系统繁忙|请稍后再试` 时，脚本**立即以退出码 `9` 中止**并汇报用户，绝不硬撞或绕过。
- 抓取 SKU 抽屉 OCR 文本时自动正则过滤收货地址、手机号尾号、门牌号等隐私字段，绝不落盘到 JSON 或 Excel。
