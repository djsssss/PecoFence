# 音频总控（Audio Mixer）v3.10.0

原生轻量级 **Direct2D / QuickJS** 音频总控插件（零 WebView2 进程、常驻渲染内存约 100 KB），配合本仓库的二开版 PecoFence 使用。

<p align="center">
  <img src="screenshot.png" alt="音频总控插件预览" width="420">
</p>

## 功能亮点
- **实时多源音频识别**：置顶显示正在播放的浏览器标签页（Chrome / Edge / Brave / Vivaldi）与桌面应用（QQ音乐、Steam 等），端到端反应延迟约 **`0.25s`**（配合脏检查，仅状态变化时重绘）
- **任意网站自动适配**：自动增量读取本机 Chromium 浏览器的 `History` 与 `Favicons` SQLite 缓存，自动获取小众网站、登录站甚至 `127.0.0.1` 本地服务的真实图标与站点名称；同时内置 50+ 常见站点规范中文名与前/中/后缀智能标题拆分
- **动态波形角标 + 静音保留**：应用图标右下角带无缝挖空 3 柱动态波形角标（播放中翠绿跳动 / 静音后灰色静止）；支持桌面应用与浏览器标签原地静音保留不消失，自定义透明底暗灰静音 SVG 图标
- **多维度精确跳转**：按 `完整 raw_name + 标签序号 + 播放/静音状态` 打分匹配，修复同标题多标签页（如静音首页 vs 播放页）误跳问题
- **纯白 / 雾感灰一键切换**：右上角按钮同帧原子切换纯白与不透明雾感灰（`#383e48`）主题并自动持久化；右键菜单保留「立即刷新发声列表」与「打开系统音量合成器」
- **极简安静态 + 防回跳滑块**：无音频时自动收紧为极简小卡片（仅保留「当前安静」与系统声音滑块）；Windows 11 质感主音量滑块，点击「系统声音」直达系统音量合成器

## 运行方式
1. 将本目录放到 PecoFence 的 `local-plugins/audio-mixer/`；
2. 启动本地桥接服务（仅监听 `127.0.0.1:18766`，仅依赖 Python 标准库 + Win32 ctypes/COM，无需安装 psutil/Pillow）：
   ```powershell
   pythonw.exe bridge.py
   ```
3. 在 PecoFence 中启用本地插件 `audio-mixer`，建议在栅栏设置中开启 `autoHeight: true` 与 `appearance.titleHidden: true`。

> 许可声明：本插件随本仓库以 **Apache License 2.0** 协议发布，基于 **[DayuanJiang/PecoFence](https://github.com/DayuanJiang/PecoFence)** 的轻量插件架构构建。
