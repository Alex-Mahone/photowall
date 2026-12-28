# mpv 配置（源码备份）

`pw_progress.lua` 是沉浸/全屏时画在视频画面底部的那条进度条（蓝条 + 时间，2.6 秒自动消失）。

部署位置（不进 git，运行时目录）：

    run\mpv\portable_config\scripts\pw_progress.lua

mpv 会自动加载 `portable_config\scripts` 下的 lua，改完重启播放的视频即生效（不用重新打包）。
由 `app\transcode_helper.py` 的 `/mpvcmd {"cmd":"uosc"}` 发 `script-message pw-progress` 唤起。
