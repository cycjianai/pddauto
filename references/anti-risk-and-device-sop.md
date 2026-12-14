# 防风控、静默不抢鼠标与多设备无线并发接入 SOP (Anti-Risk & Device SOP v4.3)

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
4. 纯原生 WebSocket CDP 依附浏览器时**禁止主动调用 `Browser.setDownloadBehavior`**（Chromium Issue 324282051：一旦调用哪怕是 `behavior: "default"`，也会触发 `DevToolsDownloadManagerDelegate` 永久接管下载管理器，导致用户在下载气泡/`chrome://downloads` 中点击文件无法打开）；只有在使用 Playwright `connectOverCDP` 且已被其改成 GUID 下载时才需处理。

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
1. **相册单件原子流以图搜图通道（`--mode img`，全部拼多多寻源默认第一首选，抗风控最强）**：
   - 历史多账号实测证明：手机关键词连搜 55~115 品即触发安全验证，而手机以图搜款可连续运行 **370~400+ 品零弹窗**，且对百货/非标/标品同款视觉命中率均极高。**除非缺主图，否则所有拼多多商品第一轮一律优先走 `--mode img`！**
   - 推送单张门店图至 `/sdcard/DCIM/Camera/` 并发送 `MEDIA_SCANNER_SCAN_FILE` 广播；
   - 唤起 `pinduoduo://com.xunmeng.pinduoduo/search_image_capture.html`，经像素向量校验确认相册缩略图匹配后点击识图；
   - **`finally` 强制物理粉碎**：无论成功、超时还是报错，必执行 `rm -f` 删除手机临时图并再次广播刷新媒体库，保证真机相册 **0 留存、0 污染**。
2. **智能关键词通道（`--mode smart-kw`，仅无图或以图搜图未命中时的二轮兜底）**：
   - 仅当商品无门店主图，或第一轮 `--mode img` 未找到满意同款/需要补找特定容量规格时启用；
   - **大牌横幅避让坐标**：威露士、海天、蒙牛、清扬、全棉时代、味滋源等大品牌搜索页顶部会渲染 `y=650~1000` 的旗舰店广告横幅，旧脚本点 `(300, 950)` 会全部点空。`smart_kw_search` 严格校验 `search_result.html` 并用四点级联探测避让横幅，跳过已售罄/重复 `goods_id`。
   - **迷你/旅行装必须关销量排**：搜索 `25g / 30ml / 180ml / 1.5L` 等小规格或冷门规格时，必须传 `"sort_sales": false`，防止按销量排序把正装大瓶顶到最前淹没目标小规格。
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

---

## 三、多设备纯 Wi-Fi 无线并发集群接入、快速启动与防软限流熔断规范（v4.3 新增）

经 1,500+ 门店全拼多多实战验证，单机串联处理千品订单耗时过长且易触达单账号详情页限流天花板；采用 **多台安卓真机（手机 + 安卓平板）纯 Wi-Fi 并发 + 智能分片 + 双熔断保护** 可将吞吐提升 **2.5~3 倍** 且显著降低风控命中率。

### 1. 2 秒快速启动体检（每次新会话开工必跑）
```sh
python3 scripts/pdd_fleet.py status
```
- 自动读取本机 gitignored 的 `local_fleet.json`（模板见 `local_fleet.example.json`，**严禁将含真实序列号与局域网 IP 的 `local_fleet.json` 提交到公开仓库**）；
- 同时探测默认 ADB 服务（`5037`）与 macOS 上可能并存的二级 ADB 服务（如 `5038`）、以及 `adb mdns services` 无线调试广播（自动应对重启后无线端口变化）；
- 自动核验每台设备的 **形态（手机 vs 竖屏平板）**、**是否密码锁屏（`deviceLocked=0`）**、**前台应用隐私防打扰（检测到微信通话/视频/通话/抖音等人类正在使用的前台界面时强制标为 `USER_ACTIVE`，绝不抢屏）**、**拼多多安装状态** 与 **当前是否已有运行中的寻源进程**。

### 2. 三大安卓品牌纯 Wi-Fi 接入与重启恢复矩阵（实战验证）

| 品牌 / 系统 | 首次接入步骤 | 模拟点击权限 | 无线稳定性与重启后行为 | 实测能力与定位 |
| :--- | :--- | :--- | :--- | :--- |
| **小米 / MIUI / HyperOS** | 开发者选项 → 开启「无线调试」→「使用配对码配对设备」（`adb pair <ip>:<pair_port> <6位码>`），全程 0 线缆 | **必须同时开启「USB 调试（安全设置）」**，否则 `input tap` 报 `INJECT_EVENTS` 权限拒绝 | 重启后无需重新配对，系统默认会关掉「无线调试」开关，手动重新拨开即可重连（端口变化可用 `adb mdns services` 自动发现） | `img` / `smart-kw` / `inspect-sku` 全能；若账号绑定偏远省区地址（如内蒙古），详情 OCR 可直接验真真实加收运费与超区提示 |
| **一加 / ColorOS / OxygenOS** | 插数据线 5 秒运行 `python3 scripts/pdd_fleet.py wifi-enable`（或原生无线调试）后即可拔线 | 无需额外安全开关 | `tcpip 5555` 不重启可连续稳定在线数日；重启后插线 5 秒跑一次 `wifi-enable` 即恢复 | `img` / `smart-kw` / `inspect-sku` 全能主力机 |
| **vivo / iQOO / OriginOS 平板（如 8.8 英寸 `1440x2304` 竖屏）** | 部分版本无配对码入口：插数据线在通知栏选「**管理文件**」→ 运行 `python3 scripts/pdd_fleet.py wifi-enable` 切 `tcpip 5555` → 授权「一律允许」后即可拔线 | 无需额外安全开关（Android 17 实测 `input tap` 直接通过） | 拔线后纯 Wi-Fi 持续在线；重启后插线选「管理文件」跑一次 `wifi-enable` 即恢复 | `inspect-sku` 实测 **7~9s/品、100% 命中**，是规格核价超级加速器；开工前必检前台应用防打扰用户日常使用 |

### 3. macOS 双 ADB 服务抢占 USB 接口排障（关键坑点固化）
- 现象：设备插上 USB 后 `ioreg` 已显示 `ff 42 01`（ADB 接口），但默认 `adb devices` 看不到设备。
- 根因：macOS 同一时刻仅允许**一个**进程独占 `IOUSBHostInterface`。若同时存在 `root` 用户的 `5037` 服务与当前用户的 `5038` 服务，后插上的 USB 设备可能被 `5038` 抢先独占。
- 标准解法：`python3 scripts/pdd_fleet.py wifi-enable` 已内置自动扫描所有本地 ADB 服务端口（`5037`/`5038` 等），由持有 USB 的服务下发 `tcpip 5555`，再由默认 `5037` 服务执行 `adb connect <ip>:5555`，把全部无线设备统一收归默认 `5037` 通道，互不干扰。

### 4. 动态滚动抢单池（v4.4 核心调度）+ 防软限流双熔断 + 模式切换脱困
1. **动态滚动抢单池（`pdd_fleet.py run-pool`，彻底消除快慢机木桶效应与空转停顿）**：
   - **禁止大单一次性静态均分成三大坨**：不同机型速度差异可达 2.5 倍（如平板词搜 ~16s/品 vs 副机 ~40s/品）且滑块触发时机随机，静态死分必然导致快机早早停机干等、慢机拖慢整单。
   - **标准解法**：把 1 单或多单全部待跑任务装入同一个文件锁保护的共享抢单池（`pdd_pool.json`），所有在线设备并发执行 `pdd_fleet.py run-pool --chunk-size 15 --max-inspect-per-device 100`：
     - 每台设备每次只滚动认领 **15 品微批**（同 `gid`/`kw` 自动绑定不拆散）；谁最快跑完立刻无缝认领下一批，全程零停机、速度拉满；
     - 任一设备遇滑块（退出码 `9`）或锁屏（退出码 `8`）停机时，当前微批里尚未完成的条目**立即自动退回共享池**，其余健康设备立刻接管吃完，整单不卡死；
     - 单机 `inspect-sku` 达到安全上限（默认 `100` 品）或触发假售罄熔断时，自动卸下 `inspect-sku` 并无缝改抢池中 `smart-kw`/`img` 微批，算力零浪费。
2. **`inspect-sku` 假售罄软限流熔断（`--max-consec-soldout 4`）与单机 `≤ 100` 品上限**：
   - 实战规律：单账号连续执行约 `~150` 次 `goods.html` 直链详情抓取后，拼多多会触发静默详情页限流，对后续所有正常在售商品全部返回假「`商品已售罄，推荐以下相似商品`」（`snaps=0` 且 `blocked=False`）。
   - **代码硬熔断**：`step2_pdd_search.py --mode inspect-sku` 现内置连续 **4 个不同 `goods_id`** 触发假售罄/空规格立即以退出码 `9` 熔断中止，并**自动删除该连续误判批次的假 `snaps=0` 脏文件**，绝不污染后续裁判。
   - **架构规避**：用 `python3 scripts/pdd_fleet.py split --mode inspect-sku --max-inspect-per-device 100` 按 `gid` 聚类分片，确保同款多规格留在同一台设备、且每台设备单波严格 `≤ 100` 品（远离 ~150 软限流红线）。
   - **模式切换零等待脱困**：当某账号触发 `inspect-sku` 详情直链软限流时，**App 内常规搜索（`--mode smart-kw`）并不受其影响**，可立刻把该设备无缝切去跑 `smart-kw` 关键词补搜继续满速产出，无需干等冷却！
2. **`img` / `smart-kw` 连续超时软冷却熔断（`--max-consec-empty 5`）与安全节奏**：
   - 多设备并发时，图搜/详情推荐 `--delay-min 6.0 --delay-max 10.0`，关键词补搜推荐 `--delay-min 7.0 --delay-max 11.0`（实测 117/117 零超时、零滑块）；
   - 连续 5 次出现空候选/`search_timeout` 立即以退出码 `9` 熔断停机，避免在 20~25 分钟软冷却期间白烧 30 分钟队列产生大量空缓存。
3. **SPU/主图去重 + 关键词同组分片 + 边跑边流式视觉裁判**：
   - `pdd_fleet.py split --mode img` 按 `spuid`/门店图先去重再分片（典型百货门店可直接减少 **25%~30%** 重复搜图）；
   - `pdd_fleet.py split --mode smart-kw` 保证相同规范化关键词留在同一台设备，完整保留 0.0s 自动 `[DEDUP]` 复用收益；
   - 大单（>100 品）执行时不要等全部搜图跑完再看图：每产出 50 品即流式启动 Step 3 视觉拼图裁判并顺手把已匹配但需核价的 `gid` 喂给另一台空闲设备跑 `inspect-sku`，整体交付耗时压缩 **50%+**。
