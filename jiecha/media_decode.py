"""将桌面交付的媒体限制在本地解码器中，只输出抽样画面、文字和音轨转写。"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import selectors
import shutil
import subprocess

from . import autonomous, models, safety

MAX_FILE = 96 * 1024**2
MAX_SECONDS = 180


class Speech:
    """按需加载一次 SenseVoice，每个媒体独立重置语言上下文。"""
    child = None

    def close(self):
        p, self.child = self.child, None
        if p is not None:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            p.stdin.close()
            p.stdout.close()

    def _read_line(self, p, deadline):
        import time
        fd = p.stdout.fileno()
        buf = getattr(p, "_rxbuf", bytearray())
        with selectors.DefaultSelector() as events:
            events.register(fd, selectors.EVENT_READ)
            while True:
                nl = buf.find(b"\n")
                if nl != -1:
                    raw = bytes(buf[:nl + 1])
                    del buf[:nl + 1]
                    p._rxbuf = buf
                    return raw
                if len(buf) > 32768:
                    raise ValueError
                rem = deadline - time.monotonic()
                if rem <= 0 or not events.select(rem):
                    raise TimeoutError
                chunk = os.read(fd, 4096)
                if not chunk:
                    raise EOFError
                buf.extend(chunk)

    def __call__(self, pcm):
        import time
        if not pcm:
            return ""
        pcm = pcm[:32000 * MAX_SECONDS]
        if len(pcm) & 1:
            pcm = pcm[:-1]
        if not pcm:
            return ""
        cold_started = False
        if self.child is None or self.child.poll() is not None:
            self.close()
            from .settings import SPEECH_PYTHON as python
            env = dict(os.environ, HF_HUB_OFFLINE="1", MODELSCOPE_OFFLINE="1",
                       CUDA_VISIBLE_DEVICES="", OMP_NUM_THREADS="4", OPENBLAS_NUM_THREADS="2")
            self.child = subprocess.Popen([python,"-I","-u",Path(__file__).with_name("media_speech.py")],
                env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
            cold_started = True
        p = self.child
        try:
            # 拆分模型冷启超时（75s）与单段推理超时（40s），并用 selectors 非阻塞读避免死等。
            if cold_started:
                ack = json.loads(self._read_line(p, time.monotonic() + 75))
                if not isinstance(ack, dict) or ack.get("ready") is not True:
                    raise ValueError
            deadline = time.monotonic() + 40
            pending = memoryview(len(pcm).to_bytes(4,"big")+pcm)
            with selectors.DefaultSelector() as events:
                events.register(p.stdin,selectors.EVENT_WRITE)
                while pending:
                    rem = deadline - time.monotonic()
                    if rem <= 0 or not events.select(rem):
                        raise TimeoutError
                    pending = pending[os.write(p.stdin.fileno(),pending[:4096]):]
            result = json.loads(self._read_line(p, deadline))
            if not isinstance(result,str):
                raise ValueError
            return result
        except Exception:
            self.close()
            raise


def resolve_binary(name):
    found = shutil.which(name)
    if found:
        return found
    fallback = Path("/usr/bin") / name
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise FileNotFoundError(f"未找到可执行文件 {name}")


def wrap_sandbox(cmd, *, mem_bytes=2147483648, cpu_seconds=25):
    prlimit = shutil.which("prlimit")
    if not prlimit and Path("/usr/bin/prlimit").is_file() and os.access("/usr/bin/prlimit", os.X_OK):
        prlimit = "/usr/bin/prlimit"
    if prlimit:
        return [prlimit, f"--as={mem_bytes}", f"--cpu={cpu_seconds}", "--", *cmd]
    return list(cmd)


def _command(binary, args):
    cmd = wrap_sandbox([
        resolve_binary(binary), "-v", "error", "-max_alloc", "134217728",
        "-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,image2,jpeg_pipe,png_pipe,webp_pipe",
        *args,
    ], mem_bytes=2147483648, cpu_seconds=25)
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, timeout=28, check=True).stdout


def decode(path,kind):
    """不跟随播放列表。视频只读普通 MP4，抽帧覆盖首尾，超限时不谎称处理了全片。"""
    if kind not in ("image","video") or path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=MAX_FILE:
        raise ValueError
    with path.open("rb") as f:
        header = f.read(16)
    if kind=="image":
        if not (header.startswith((b"\xff\xd8\xff",b"\x89PNG\r\n\x1a\n")) or header[8:12]==b"WEBP"):
            raise ValueError
    elif header[4:8]!=b"ftyp":
        raise ValueError
    meta = json.loads(_command("ffprobe",["-show_entries","stream=codec_type,width,height:format=duration",
                                           "-of","json","-i",str(path)]))
    video = next((s for s in meta["streams"] if s["codec_type"]=="video"),None)
    if not video or not 1<=video["width"]*video["height"]<=40000000:
        raise ValueError
    audio = any(s["codec_type"]=="audio" for s in meta["streams"])
    seconds = 0.0
    stamps = [0.0]
    if kind=="video":
        seconds = float(meta["format"]["duration"])
        if not 0<seconds<=MAX_SECONDS:
            raise ValueError
        n = max(3,min(6,math.ceil(seconds/3)+1))
        stamps = [max(0,seconds-.32)*i/(n-1) for i in range(n)]
    frames = []
    bound = 1280 if kind=="image" else 624
    scale = f"scale=w='min(iw,{bound})':h='min(ih,{bound})':force_original_aspect_ratio=decrease:force_divisible_by=2"
    for stamp in stamps:
        seek = ["-ss",f"{stamp:.3f}"] if stamp else []
        frame = _command("ffmpeg",["-threads","2",*seek,"-i",str(path),"-an","-sn","-dn",
                                    "-filter_threads","1","-vf",scale,"-frames:v","1","-c:v","mjpeg","-q:v","3",
                                    "-threads","1","-f","image2pipe","pipe:1"])
        if frame and frame not in frames:
            frames.append(frame)
    if not frames:
        raise ValueError
    pcm = b""
    if audio and seconds:
        pcm = _command("ffmpeg",["-threads","2","-i",str(path),"-map","0:a:0","-vn","-sn","-dn",
                                  "-t",str(MAX_SECONDS),"-ar","16000","-ac","1","-f","s16le","pipe:1"])
        pcm = pcm[:32000 * MAX_SECONDS]
        if len(pcm) & 1:
            pcm = pcm[:-1]
    return frames,pcm,round(seconds,2)


def checked(text):
    from .reasoning import unsafe
    text = " ".join(text.split()).replace("\x00","")
    if unsafe(text) or safety.violation(text,request=True) or safety.untrusted(text):
        return ""
    return text


def _transcript(speech,pcm):
    try:
        text = checked(speech(pcm))[:1400]
        return (text if any(c.isalnum() for c in text) else ""),False
    except (OSError,ValueError,subprocess.SubprocessError):
        return "",True


class FilteredMedia(ValueError):
    """原件可保留，但自动识别结果不进入群内检索。"""


def analyze(path, kind, speech, *, focus=""):
    from concurrent.futures import ThreadPoolExecutor
    frames,pcm,duration = decode(path,kind)
    # 冷启动语音模型和画面识别同时进行，单个工作进程始终只使用一条音轨。
    with ThreadPoolExecutor(max_workers=1) as pool:
        audio=pool.submit(_transcript,speech,pcm) if pcm else None
        with autonomous.budget(100 if kind == "image" else 150):
            view = checked(models.vision(frames,focus=focus))[:620]
        transcript,failed=audio.result() if audio else ("",False)
    if not view and not transcript:
        raise FilteredMedia
    return dict(kind=kind, duration=duration, frames=len(frames), visual=view,
                audio="failed" if failed else "transcribed" if transcript else "unclear" if pcm else "none",
                speech=transcript)
