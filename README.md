# PecoFence Enhanced（二开版）

> **致谢与引用 / Attribution**
>
> 本项目基于 **[DayuanJiang/PecoFence](https://github.com/DayuanJiang/PecoFence)**（`v0.5.6`，commit `0f8f73e`，**Apache License 2.0**）二次开发。
>
> 保留原项目全部 `LICENSE`、`NOTICE` 与第三方许可声明；原作者的基础功能说明请参阅 [原版中文文档](docs/readme/README.zh-CN.md) 与 [Docs](docs/README.md)。

---

本仓库主要记录在 **PecoFence `v0.5.6`** 基础上**新增与优化的功能**（重点集中在 **桌面图标模式**、**原生轻量插件体验** 与 **「音频总控」插件**）。

<p align="center">
  <img src="docs/assets/audio-mixer-themes.png" alt="音频总控插件：纯白与雾感灰双主题" width="760">
</p>

## 新增与核心改进功能

### 1. 原生轻量「音频总控」插件（[`plugins/audio-mixer/`](plugins/audio-mixer/)，v3.10.0）
- **零 WebView2 / 原生 Direct2D + QuickJS 渲染**：常驻渲染内存约 `100 KB`，不启动任何额外浏览器内核进程。
- **约 `0.25s` 级实时音频同步**：音频检测线程 `0.15s`、网页标签扫描 `0.25s`、前端轮询 `0.25s`，配合脏检查仅在音频/音量/提示真正变化时重绘，暂停/关闭音频即时响应。
- **全网任意网站自动适配**：自动增量读取本机 Chromium 浏览器（Chrome / Edge / Brave / Vivaldi）的 `History` 与 `Favicons` SQLite 缓存，免手动逐站适配即可获取小众网站、登录站乃至 `127.0.0.1` 本地服务的真实站点名与高清图标；同时内置 50+ 常见站点规范中文名与前/中/后缀智能标题拆分（如 `QQ音乐`、`哔哩哔哩`、`网易云音乐`、`YouTube`、`抖音` 等）。
- **精准跳转至真正发声标签页**：多维度打分匹配（`完整 raw_name + 标签序号 + 播放/静音状态`），彻底修复同标题多标签页（静音首页 vs 正在发声播放器页）误跳问题。
- **全应用静音保留 + 自定义静音图标**：不仅支持浏览器标签，也支持 `QQ音乐` 等全部桌面应用原地静音/取消静音不移除条目；采用自定义透明底暗灰静音 SVG 图标，去除生硬红底，配合柔和圆形悬停底。
- **极简安静态与无标题栏悬浮卡**：无音频时自动隐藏「正在播放」列表与分隔线，收紧为极简小卡片；有音频时平滑向下撑开，音频消失时从底部向上收紧。
- **纯白 / 不透明雾感灰一键主题切换**：右上角按钮可在 **纯白** 与 **不透明雾感灰（`#383e48`）** 之间同帧原子切换并自动持久化；右键菜单保留「立即刷新发声列表」与「打开系统音量合成器」。
- **Windows 11 质感系统主音量滑块**：带防回跳锁定与一键静音，点击「系统声音」直达系统音量合成器。

### 2. 桌面「图标模式」磁贴组增强

<p align="center">
  <img src="docs/assets/icon-mode-preview.png" alt="桌面图标模式磁贴组效果" width="720">
</p>

- 支持将任意栅栏收起为带 **2×2 预览缩略图 + 数量角标** 的桌面快捷磁贴，点击展开，点外部或按 `Esc` 收起。
- 在设置页新增 **图标模式外观自定义**：预设风格（深色玻璃 / 浅色玻璃 / 极简）、底色风格、透明度、磨砂强度、圆角、图标间距、高光描边、角标样式与位置均支持实时预览。
- **右键菜单语义优化**：栅栏已处于图标模式时，右键菜单的「图标模式」自动变为 **「切换回栅栏模式」**。
- **修复磁贴悬停 4 图标偶发闪烁**：在 `FenceWindow::needed_icons()` 中常驻保留磁贴预览尺寸（`24 DIP`）的前 4 张缩略图，避免空闲缓存回收导致悬停闪空白占位框；同时移除磁贴悬停时的重复 `redraw_chrome_only()`。

### 3. PecoFence 原生渲染与轻量插件宿主增强
- **新增不透明「雾感灰」表面（`IconTileSurface::MistGray`）**：纯实色 `#383e48`（`Backdrop::Solid`，零透明），配柔白细边；与 `PureWhite` 统一采用 **`16 DIP`** 圆角，避免无标题栏小卡片变成胶囊形。
- **原子级主题切换接口**：`pf.show({ surface })` 支持轻量插件与内容配色同帧切换并自动持久化到配置，`pf.fence.surface` 启动时自动回传当前表面。
- **原生 `autoHeight` 支持轻量插件/脚本栅栏**：按真实渲染高度（`band_top + content_h`）动态贴合，避免内容变化后留下大块白边或收起再展开高度不一致。
- **更流畅的插件定时器与原生控件**：
  - `crates/plugin-host` 非对齐 `pf.every` 最低间隔从 `1.0s` 放宽至 `0.2s`（对齐定时器保持整秒/整分）；
  - 媒体行整行一体化圆角悬停卡片、应用图标右下角无缝挖空 3 柱动态波形角标（挖空环自动跟随 `theme.solid_fill`，适配纯白与雾感灰）；
  - 圆形动作按钮悬停底、图片静音按钮居中对齐与圆形悬停高亮。

## 快速构建与使用

```powershell
# 编译主程序
cargo build --release --bin pecofence
```

「音频总控」插件部署与使用说明见 [`plugins/audio-mixer/README.md`](plugins/audio-mixer/README.md)。

## 改动清单与说明
详细修改记录见 [`FORK-NOTES.md`](FORK-NOTES.md)。

## 开源许可与上游引用
- 本项目继续采用 **Apache License 2.0**（详见 [`LICENSE`](LICENSE) 与 [`NOTICE`](NOTICE)）。
- 原项目：**[DayuanJiang/PecoFence](https://github.com/DayuanJiang/PecoFence)**（`v0.5.6`，Copyright 2026 PecoFence contributors）。
- 第三方组件保留各自原有许可证（详见 `third_party/README.md`）。
