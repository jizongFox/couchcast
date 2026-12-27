# couchcast

Cast videos, web links, audio, images, slides and your desktop from Linux to an AirPlay TV.

把视频、网页链接、音频、图片、PPT/PDF 和电脑桌面从 Linux 投到支持 AirPlay 的电视上。
AirPlay 协议由 [doubletake](https://github.com/omarroth/doubletake) 处理，媒体由 `ffmpeg` 和 `yt-dlp` 处理。

## 前提

- Linux（在 Ubuntu GNOME / Wayland 上开发和测试）
- 支持 AirPlay 2 的电视（在 TCL Roku TV 上测试），并在电视设置里开启 AirPlay
- 电脑和电视在同一个局域网
- [uv](https://docs.astral.sh/uv/getting-started/installation/)

## 安装

```bash
sudo apt install ffmpeg gstreamer1.0-tools gstreamer1.0-plugins-{base,good,bad,ugly} gstreamer1.0-libav \
  gstreamer1.0-pipewire gstreamer1.0-pulseaudio pulseaudio-utils poppler-utils fonts-noto-cjk

uv tool install git+https://github.com/jizongFox/couchcast
couchcast setup     # 下载固定版本的 doubletake（校验 SHA-256）并检查依赖
```

按需安装：

- **YouTube 等网页视频**：需要 Node.js 22 以上（或 Deno 2.3 以上）。
- **PPT / Word 文档**：`sudo apt install libreoffice`

更新到最新版本：`uv tool install --reinstall git+https://github.com/jizongFox/couchcast`

## 第一次使用

```bash
couchcast devices            # 应该能看到你的电视
couchcast pair               # 输入电视上显示的配对码，只需一次
couchcast play movie.mp4
```

配对码出现后尽快输入。连续输错几次，电视会暂时拒绝，等几分钟再试。

## 播放

```bash
couchcast play movie.mp4                      # 本地视频
couchcast play movie.mkv --start 21:10        # 从 21:10 开始
couchcast play movie.mkv --subs movie.srt     # 烧录字幕（内嵌字幕：--subs movie.mkv）
couchcast play 'https://www.youtube.com/watch?v=aqz-KE-bpKQ'   # 网页视频
couchcast play 'https://example.com/index.m3u8'                # 直链、点播或直播
couchcast play song.mp3                       # 音频，电视上显示封面或文件名
couchcast play a.jpg b.png --interval 5       # 图片轮播
couchcast play slides.pptx                    # PDF 和 Office 文档，逐页轮播
couchcast play ep1.mp4 ep2.mp4                # 依次播放
couchcast desktop                             # 投屏幕和电脑声音
couchcast audio                               # 只投电脑声音
```

链接要加引号，否则其中的 `&`、`?` 会被终端当成命令符号。

`play` 会一直占着终端，直到播完或按 Ctrl+C。一台电视同时只能放一个内容，再运行一次 `play` 会替换当前的。

## 控制

播放时在**另一个终端**运行：

```bash
couchcast status        # 正在播什么、播到哪里
couchcast forward 15m   # 快进
couchcast back 30s      # 快退
couchcast seek 1:02:00  # 跳到指定时间
couchcast next another.mp4   # 当前这个放完后接着放（也可以是网页链接）
couchcast stop
```

时间可以写成 `90`、`90s`、`15m`、`1h2m`、`21:10` 或 `1:02:03`。

电视不止一台时用 `-d`（名称的一部分或 IP），或设置环境变量 `COUCHCAST_DEVICE`。

## 说明

- **快进快退**通过从新位置重新推流实现，画面会中断几秒；电视遥控器控制不了进度。位置按经过的时间估算，可能差几秒。
- **桌面投屏**每次弹出系统对话框让你选一块屏幕；想直接沿用上次选的，用 `couchcast desktop --same-screen`。没有 `pactl`（`pulseaudio-utils`）时只投画面，因为 `doubletake` 会错录麦克风。
- **网页链接**最高取 1080p，不支持播放列表。
- **下载慢的点播 HLS**（有些网站限制单连接速度）会自动用 8 个连接提前下载后续分片。开始播放和每次跳转后可能要缓冲十几秒，这期间 `status` 显示 `(loading)`。
- **图片和文档**自动循环翻页，所以排在它们后面的内容不会播放。要手动翻页（例如演讲），用 `couchcast desktop`。
- **DRM 内容**（如 Netflix）投不了。

## 常见问题

| 现象 | 处理 |
|---|---|
| 找不到电视 | 确认电视开机、AirPlay 已开启、在同一网络；或用 `-d <电视IP>` |
| 有画面没声音 | 用遥控器调大电视音量（`couchcast` 沿用电视当前音量） |
| 连上了但黑屏，且电脑开了防火墙 | 放行电视：`sudo ufw allow from <电视IP>` |
| YouTube 等网站要求登录 | 加 `--cookies-from-browser chrome`，这会让 `yt-dlp` 读取该浏览器的 cookies |
| 其他错误 | 加 `-v` 查看详细输出，或看 `$XDG_RUNTIME_DIR/couchcast/last.log` |

## 测试情况

- **在电视上验证过**：本地视频、直播和点播 `.m3u8`、图片、音频文件、快进快退、桌面投屏。
- **只在本机验证过**：YouTube、字幕烧录、PDF 和 Office 文档。
- **还没验证**：只投电脑声音。

## 开发

```bash
git clone https://github.com/jizongFox/couchcast && cd couchcast
uv tool install --editable .
uv run pytest
```
