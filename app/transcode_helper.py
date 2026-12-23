# -*- coding: utf-8 -*-
"""独立转码进程：主程序创建 WebView2 窗口后无法再启动子进程（Job 限制），
所以把 ffmpeg 转码放到这个独立 exe 里，主程序通过本机 HTTP 把任务转发过来。
"""
import os
import sys
import json
import glob
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
if getattr(sys, "frozen", False):
    BASE = os.path.dirname(sys.executable)
    RES = getattr(sys, "_MEIPASS", BASE)
else:
    BASE = HERE
    RES = HERE


def find_ffmpeg():
    dirs = [BASE, os.path.join(BASE, "_internal"), RES]
    cur = BASE
    for _ in range(3):
        cur = os.path.dirname(cur)
        if not cur:
            break
        dirs += [cur, os.path.join(cur, "_internal")]
    seen = set()
    for d in dirs:
        if d in seen:
            continue
        seen.add(d)
        for p in glob.glob(os.path.join(d, "ffmpeg*.exe")):
            if os.path.isfile(p):
                return p
    return None


FF = find_ffmpeg()
JOBS = {}
LOCK = threading.Lock()

# mpv 也由这个 helper 启动：主程序创建 WebView2 窗口后不能再创建子进程。
MPV = {"proc": None, "pipe": None, "src": "", "title": "", "seq": 0}
MPV_LOCK = threading.RLock()
RID = [0]

# uosc 会画在视频画面上的可视元素；窗口内大图态整组禁用（用网页控制栏），
# 只有沉浸/全屏（mpv 铺满画面）才由页面放出来
UOSC_ELEMENTS = "timeline,controls,volume,top_bar,speed,window_border,menu"


def _mpv_log(msg):
    """mpv 由 helper 拉起，stdout/stderr 默认被主程序丢到 DEVNULL；
    启动失败时留一份日志，免得只有「running:false」没有原因。"""
    try:
        log = os.path.join(os.path.dirname(BASE), "mpv_launch.log")
        with open(log, "a", encoding="utf-8", errors="replace") as f:
            f.write(time.strftime("%H:%M:%S ") + str(msg) + "\n")
    except Exception:
        pass


def _mpv_log_tail(n=25):
    try:
        log = os.path.join(os.path.dirname(BASE), "mpv_launch.log")
        with open(log, "r", encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except Exception:
        return ""


def _mpv_send(command, wait=True, timeout=2.0):
    """通过 mpv 的 JSON IPC 发命令。Windows 上 --input-ipc-server 是命名管道。

    锁必须覆盖「写入 + 等响应」整段：IPC 是单根共享字节流，定时轮询和
    用户点击各开一个句柄并发读时，会把对方的响应读走，自己一路等到
    timeout（实测点击卡 92ms，并发时甚至 2s）。整段串行后不会串台。
    """
    with MPV_LOCK:
        pipe = MPV.get("pipe")
        if not pipe:
            return None
        try:
            f = open(pipe, "r+b", buffering=0)
        except Exception:
            return None
        try:
            os.set_blocking(f.fileno(), False)
            RID[0] += 1
            rid = RID[0]
            msg = json.dumps({"command": command, "request_id": rid}).encode("utf-8") + b"\n"
            f.write(msg)
            f.flush()
            if not wait:
                return {"ok": True}
            buf = b""
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                # 原来的 sleep(0.03) 让每次命令至少多花 30~90ms；mpv 本地
                # IPC 实测 10ms 就回，改成 2ms 密集轮询，手感即时。
                try:
                    chunk = os.read(f.fileno(), 65536)
                except BlockingIOError:
                    time.sleep(0.002)
                    continue
                except Exception:
                    break
                if not chunk:
                    time.sleep(0.002)
                    continue
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        j = json.loads(line.decode("utf-8", "ignore"))
                    except Exception:
                        continue
                    if j.get("request_id") == rid:
                        return j
            return {"error": "no response"}
        finally:
            try:
                f.close()
            except Exception:
                pass


def _kill_other_helpers():
    """启动时清掉除自己外的 helper：Windows 的 SO_REUSEADDR 允许多个进程
    同时监听 127.0.0.1:8899，每次重启 PhotoWall 都会多留一个监听者。

    后果是命令被随机送到一个没有 mpv 进程的老 helper —— 表现为
    「暂停无效 / 前进后退错乱 / 进度乱跳」。helper 只服务这一个软件，
    所以直接按进程名清场最可靠（老版本没有 /shutdown 接口也能清掉）。
    """
    if os.name != "nt":
        return
    try:
        me = os.getpid()
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq transcode_helper.exe", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.decode("utf-8", "ignore")
        for line in out.splitlines():
            parts = [p.strip(' \t"') for p in line.split('","')]
            if len(parts) < 2 or not parts[1].isdigit():
                continue
            pid = int(parts[1])
            if pid == me:
                continue
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def _watch_parent():
    """PhotoWall 退出后 helper 不该继续占着 8899；父进程变了就自我了断。"""
    parent = os.getppid()
    while True:
        time.sleep(2)
        if os.getppid() != parent:
            os._exit(0)


def _mpv_stop(proc=None, pipe=None, graceful=True):
    if graceful and pipe:
        _mpv_send(["quit"], wait=False)
        time.sleep(0.3)
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _mpv_wait_first_frame(timeout=3.0, paused=False):
    """等 mpv 真正把第一帧画到视频面板上。外壳在起播前盖着视频缩略图，
    等这里返回后再收掉——否则 mpv 原生窗口刚创建还没画面，用户会看到黑屏/闪一下。
    paused=True 时 mpv 起播即暂停：时间/帧号不会推进，改等首帧已解码（video-frame-info）
    再留呈现时间；暂停保证封面收起前画面不会先走掉，首帧能严丝合缝对上。"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with MPV_LOCK:
            proc = MPV.get("proc")
            alive = bool(proc and proc.poll() is None)
        if not alive:
            return False
        j = _mpv_send(["get_property", "time-pos"], timeout=0.35)
        if j and j.get("error") == "success" and j.get("data") is not None:
            if paused:
                settle_end = min(end, time.monotonic() + 0.8)
                while time.monotonic() < settle_end:
                    time.sleep(0.03)
                    k = _mpv_send(["get_property", "video-frame-info"], timeout=0.25)
                    info = k.get("data") if (k and k.get("error") == "success") else None
                    if isinstance(info, dict) and info.get("picture-type"):
                        time.sleep(0.18)   # 解码完成到 VO 真正呈现留一拍
                        return True
                return True
            # time-pos 可读只说明开始计时，VO 首帧往往还没呈现（实测早 80ms 左右）。
            # 再看一帧帧号真正推进，并留一点呈现时间，避免缩略图收起后闪一下黑屏。
            settle_end = min(end, time.monotonic() + 0.8)
            while time.monotonic() < settle_end:
                time.sleep(0.03)
                k = _mpv_send(["get_property", "estimated-frame-number"], timeout=0.25)
                if (k and k.get("error") == "success"
                        and isinstance(k.get("data"), (int, float)) and k.get("data") >= 1):
                    time.sleep(0.12)   # 帧号先于 VO 呈现推进，多留一拍再收封面
                    return True
            return True
        time.sleep(0.03)
    return False


def _mpv_open(data):
    exe = data.get("mpv") or ""
    src = data.get("src") or ""
    if not exe or not os.path.isfile(exe):
        return {"ok": False, "error": "没有找到 mpv.exe"}
    if not src or not os.path.isfile(src):
        return {"ok": False, "error": "视频文件不存在"}
    with MPV_LOCK:
        _mpv_stop(MPV["proc"], MPV["pipe"])
        MPV["seq"] += 1
        pipe = r"\\.\pipe\photowall_mpv_%d_%d" % (os.getpid(), MPV["seq"])
        title = str(data.get("title") or os.path.basename(src))
        # 静音状态必须跨视频保持：前端静音用的是 volume=0，新进程默认 100，
        # 不带 volume 过去就会出现"UI 显示静音、下一个视频却有声"。
        try:
            vol = max(0.0, min(100.0, float(data.get("volume", 100))))
        except Exception:
            vol = 100.0
        # 自带配置目录（uosc 皮肤、键位白名单都在里面）：
        # 用 --config-dir 而不是 --no-config，既不读用户全局配置，又能加载随程序走的皮肤
        cfg_dir = os.path.join(os.path.dirname(exe), "portable_config")
        mode = str(data.get("mode") or "stop")
        if mode not in ("stop", "loop", "next"):
            mode = "stop"
        cmd = [exe, "--config-dir=" + cfg_dir, "--force-window=yes", "--keep-open=yes",
               # 起播先暂停在 0s 首帧：等外层封面淡出后再由服务端发 play 恢复，
               # 避免等待/淡出期间画面已经往前走，封面切到视频时还是能看出跳了一下。
               "--pause=yes",
               "--loop-file=" + ("inf" if mode == "loop" else "no"),
               # 画质链路：手机相册的观感来自广色域/HDR 准确映射 + 高质量缩放。
               # gpu-next 走 libplacebo，能识别 iPhone 的 HLG/杜比视界并做感知色域映射；
               # spline36 下采样 + 抖动/消色带，避免 1080p 视频缩到窗口里发软、发灰。
               "--hwdec=auto-safe", "--vo=gpu-next", "--gpu-api=d3d11",
               "--tone-mapping=bt.2390", "--hdr-compute-peak=yes",
               # 视频时钟固定按系统单调时钟走，不让异常音频设备（虚拟声卡/蓝牙/HDMI
               # 时钟漂移）把视频拖成慢放；真实输出设备上音画仍各自按正常速率播放。
               "--video-sync=desync",
               "--gamut-mapping-mode=perceptual",
               "--scale=spline36", "--cscale=spline36", "--dscale=mitchell",
               "--correct-downscaling=yes", "--linear-downscaling=yes",
               "--sigmoid-upscaling=yes", "--dither-depth=auto", "--deband=yes",
               "--input-ipc-server=" + pipe,
               # 面板给的是整块预览区（比例随窗口变），不再是按视频比例抠出来的框。
               # 以前为了消 1px 竖黑边强制 keepaspect=no，结果竖屏/方图视频被拉变形；
               # 现在保持比例、由 mpv 自己在面板内居中留黑（和播放器一个观感）。
               "--keepaspect=yes",
               # 键盘归页面：mpv 不再处理任何键（空格暂停、Esc 关大图都由页面接管）
               "--input-vo-keyboard=no",
               "--volume=%g" % vol,
               "--title=" + title]
        try:
            wid = int(data.get("wid") or 0)
        except Exception:
            wid = 0
        if wid > 0:
            cmd.append("--wid=%d" % wid)   # 嵌入主程序创建的面板，不再弹独立窗口
        cmd.append(src)
        _mpv_log("open pid=%s pipe=%s wid=%s cmd=%s" % (os.getpid(), pipe, wid, " ".join(cmd)))
        try:
            logf = open(os.path.join(os.path.dirname(BASE), "mpv_launch.log"), "a",
                        encoding="utf-8", errors="replace")
            proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT)
            logf.close()
        except Exception as e:
            _mpv_log("Popen failed: %s" % e)
            return {"ok": False, "error": "启动 mpv 失败：%s" % e}
        MPV.update({"proc": proc, "pipe": pipe, "src": src, "title": title, "mode": mode})
    for _ in range(40):
        try:
            f = open(pipe, "r+b", buffering=0)
            f.close()
            break
        except Exception:
            time.sleep(0.1)
    ready = False
    try:
        if MPV.get("proc") and MPV["proc"].poll() is None:
            ready = _mpv_wait_first_frame(3.0, paused=True)
    except Exception:
        ready = False
    st = _mpv_status()
    st["ready"] = ready
    if not st.get("running"):
        st["log"] = _mpv_log_tail()
    else:
        # uosc 默认全部禁用：窗口内大图态用网页那条控制栏，只有沉浸/全屏
        # （mpv 铺满画面、网页 DOM 压不上去）才由前端 /mpvcmd{"cmd":"uosc","on":true} 放出来。
        # 脚本是异步加载的，启动瞬间发消息会丢，所以延迟 1 秒。
        def _hide_uosc():
            time.sleep(1.0)
            try:
                _mpv_send(["script-message-to", "uosc", "disable-elements", "app", UOSC_ELEMENTS],
                          wait=False)
            except Exception:
                pass
        threading.Thread(target=_hide_uosc, daemon=True).start()
    return st


def _mpv_status():
    with MPV_LOCK:
        proc = MPV["proc"]
        running = bool(proc and proc.poll() is None)
        if not running:
            MPV.update({"proc": None, "pipe": None, "src": "", "title": ""})
        return {"ok": True, "running": running, "pid": proc.pid if running else 0,
                "src": MPV["src"], "title": MPV["title"]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/ping":
            probe = "n/a"
            if FF:
                try:
                    ce = {"SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
                          "PATH": r"C:\Windows\System32;C:\Windows"}
                    rr = subprocess.run([FF, "-version"], capture_output=True, timeout=15,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                        env=ce)
                    probe = "rc=%s out=%s" % (rr.returncode, len(rr.stdout))
                except Exception as e:
                    probe = "exc:" + str(e)[:60]
            self.send_json({"ok": True, "ffmpeg": bool(FF), "probe": probe, "pid": os.getpid(),
                            "mpv": _mpv_status()["running"],
                            "env": {k: v for k, v in os.environ.items()
                                    if any(x in k.upper() for x in
                                           ("PYTHON", "WEBVIEW", "PATH", "HOME", "LOADER", "MEI"))}})
            return
        if self.path == "/mpvstatus":
            self.send_json(_mpv_status())
            return
        if self.path == "/mpvpos":
            st = _mpv_status()
            out = {"ok": True, "running": st.get("running", False)}
            if out["running"]:
                for prop, key in (("time-pos", "time"), ("duration", "duration"),
                                  ("pause", "paused"), ("volume", "volume"),
                                  ("eof-reached", "eof"), ("avsync", "avsync")):
                    j = _mpv_send(["get_property", prop])
                    if j and j.get("error") == "success":
                        out[key] = j.get("data")
            self.send_json(out)
            return
        if self.path.startswith("/status/"):
            key = self.path.split("/")[-1]
            with LOCK:
                st = JOBS.get(key, {"status": "idle"})
            self.send_json(st)
            return
        self.send_error(404)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            self.send_error(400)
            return
        if self.path == "/mpvopen":
            self.send_json(_mpv_open(data))
            return
        if self.path == "/mpvclose":
            with MPV_LOCK:
                proc, pipe = MPV["proc"], MPV["pipe"]
            _mpv_stop(proc, pipe)
            with MPV_LOCK:
                MPV.update({"proc": None, "pipe": None, "src": "", "title": ""})
            self.send_json({"ok": True})
            return
        if self.path == "/shutdown":
            self.send_json({"ok": True})
            threading.Thread(target=lambda: (time.sleep(0.2), os._exit(0)),
                             daemon=True).start()
            return
        if self.path == "/mpvcmd":
            c = data.get("cmd")
            if c == "pause":
                r = _mpv_send(["cycle", "pause"])
            elif c == "play":
                r = _mpv_send(["set_property", "pause", False])
            elif c == "seek":
                r = _mpv_send(["seek", float(data.get("seconds", 5)), "relative"])
            elif c == "seekabs":
                r = _mpv_send(["seek", float(data.get("seconds", 0)), "absolute"])
            elif c == "volume":
                r = _mpv_send(["set_property", "volume", float(data.get("value", 100))])
            elif c == "audiooff":
                # 音频设备时钟异常（如虚拟声卡）时关掉音轨，避免拖慢/片尾回跳；
                # 视频仍按 --video-sync=desync 的系统时钟正常播放
                r = _mpv_send(["set_property", "audio", "no"])
            elif c == "playmode":
                mode = str(data.get("mode") or "stop")
                if mode not in ("stop", "loop", "next"):
                    mode = "stop"
                r = _mpv_send(["set_property", "loop-file",
                               "inf" if mode == "loop" else "no"])
                with MPV_LOCK:
                    if MPV.get("proc"):
                        MPV["mode"] = mode
            elif c == "replay":
                r1 = _mpv_send(["seek", 0.0, "absolute"])
                r2 = _mpv_send(["set_property", "pause", False])
                r = r2 if (r2 and r2.get("error") == "success") else r1
            elif c == "uosc":
                # 名字沿用前端的老命令（页面不用改）。实际由自绘脚本 pw_progress.lua 画：
                #   on=True        → 展开（加厚 + 时间），3 秒后自己回落成常态细线
                #   on=False       → 回落成常态细线（不消失，所以永远看得见进度）
                #   额外带 off=True → 整个撤掉（窗口内大图态用网页控制栏，别画两条）
                # uosc 自带时间轴在嵌窗下收不到鼠标 hover、只会停在看不见的细线，
                # 已在 _mpv_open 里整组 disable，这里不再碰它。
                if data.get("off"):
                    arg = "off"
                else:
                    arg = "1" if data.get("on") else "0"
                r = _mpv_send(["script-message", "pw-progress", arg], wait=False)
            else:
                r = None
            self.send_json({"ok": bool(r and r.get("error") == "success"), "reply": r})
            return
        if self.path == "/transcode":
            key = data["key"]
            with LOCK:
                if JOBS.get(key, {}).get("status") in ("preparing", "ready"):
                    self.send_json(JOBS[key])
                    return
                JOBS[key] = {"status": "preparing"}
            threading.Thread(target=self._job, args=(key, data), daemon=True).start()
            self.send_json({"status": "preparing"})
            return
        self.send_error(404)

    def _job(self, key, data):
        try:
            if not FF:
                raise Exception("没有找到 ffmpeg")
            src = data["src"]
            out = data["out"]
            vf = data.get("vf", "")
            tmp = out + ".pending.mp4"
            cmd = [FF, "-hide_banner", "-loglevel", "error", "-y", "-i", src]
            if vf:
                cmd += ["-vf", vf]
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-pix_fmt", "yuv420p", "-color_primaries", "bt709",
                    "-color_trc", "bt709", "-colorspace", "bt709",
                    "-c:a", "aac", "-b:a", "96k"]
            # setparams 有时只改矩阵，primaries/trc 仍被源片覆盖成 bt2020/HLG，
            # 浏览器据此做错误色域转换 -> 泛白。用 bitstream filter 强制写成 bt709。
            cmd += ["-bsf:v", "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
                    "-f", "mp4", "-movflags", "+faststart", tmp]
            # 用完整继承环境（和 -version 探测一致）：缺失 UTF-8 环境变量时，
            # 中文路径传给 ffmpeg 会失败（rc=5）
            r = subprocess.run(cmd, capture_output=True, timeout=1800,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
                raise Exception("ffmpeg rc=%s %s" % (
                    r.returncode, (r.stderr or b"").decode("utf-8", "ignore")[-300:]))
            os.replace(tmp, out)
            with LOCK:
                JOBS[key] = {"status": "ready"}
        except Exception as e:
            with LOCK:
                JOBS[key] = {"status": "failed", "err": str(e)}

    def send_json(self, obj):
        b = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


if __name__ == "__main__":
    _kill_other_helpers()
    threading.Thread(target=_watch_parent, daemon=True).start()
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8899
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
