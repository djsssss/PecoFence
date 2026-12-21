# Fork 改动记录（基于 DayuanJiang/PecoFence v0.5.6）

- 上游仓库：<https://github.com/DayuanJiang/PecoFence>
- 基线版本：`v0.5.6`（commit `0f8f73e`）
- 许可证：Apache License 2.0（完整保留 `LICENSE`、`NOTICE`、`third_party/`）

## 主要新增与修改文件

### 1. 原生轻量「音频总控」插件（`plugins/audio-mixer/`，v3.10.0）
- `main.js`：原生 Direct2D / QuickJS 界面（零 WebView2），支持动态波形角标、静音保留、纯白 ↔ 雾感灰同帧切换、50+ 常见站点标题智能拆分、无音频极简态、防回跳主音量滑块、脏检查重绘（`0.25s` 轮询）。
- `bridge.py`：仅依赖 Python 标准库的本地回环桥接服务（`127.0.0.1:18766`），音频检测 `0.15s` / 标签扫描 `0.25s`，内置 `BrowserSiteResolver` 自动读取本机 Chromium 浏览器 `History` 与 `Favicons` SQLite 缓存，支持任意小众网站与本地网页图标自动获取。
- `audio_mixer.py`：Core Audio 与 UIA 浏览器标签引擎，修复同标题多标签页跳转错误（按 `raw_name + tab_index + state` 多维度精确打分）。
- `ui_muted.png` / `ui_muted_dark.png`：自定义透明底暗灰静音图标。

### 2. 客户端与渲染层改动
- `crates/core/src/model.rs`：新增 `IconTileSurface::MistGray`（不透明雾感灰）与图标模式外观参数模型。
- `crates/plugin-host/src/view.rs`：支持 `pf.show({ surface })` 原子切换栅栏表面。
- `crates/plugin-host/src/lib.rs`：非对齐 `pf.every()` 最小间隔从 `1.0s` 下调至 `0.2s`（对齐定时器保持整秒/整分）。
- `crates/app/src/app/light.rs`：`pf.fence.surface` 初始化回传当前表面；处理 `surface` 字段同帧切换并持久化。
- `crates/app/src/app/fence_options.rs`：支持 `"mistGray"` 表面属性解析与查询。
- `crates/app/src/app/menus.rs`：图标模式下右键菜单项显示为「切换回栅栏模式」。
- `crates/app/src/fence_window/api.rs`：
  - 轻量插件/脚本栅栏接入 `auto_height_px()`；
  - `needed_icons()` 常驻保留图标模式磁贴前 4 张 `24 DIP` 预览图标，修复悬停偶发闪烁。
- `crates/app/src/fence_window/selection.rs`：磁贴悬停时跳过重复 `redraw_chrome_only()`。
- `crates/app/src/fence_window/hit.rs` & `render.rs`：精确脚本行 `autoHeight`、纯白/雾感灰 `16 DIP` 圆角裁剪与不透明 `#383e48` 表面绘制。
- `crates/render/src/fence_chrome.rs`：图标模式磁贴渲染、动态波形角标（挖空环自动跟随 `theme.solid_fill`）、媒体行一体化悬停卡片、圆形动作按钮悬停底、图片静音按钮居中渲染。
- `ui/settings.html`：图标模式外观自定义设置项。
