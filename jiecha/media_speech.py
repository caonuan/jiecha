"""独立 CPU 语音识别子进程。只接受父进程解码的 16 kHz 单声道 PCM，不加载远端代码。"""
import json
import os
from pathlib import Path
import re
import sys


def recognize():
    import numpy as np
    from funasr import AutoModel

    custom = os.environ.get("JIECHA_SPEECH_MODEL", "").strip()
    root = Path(custom).expanduser() if custom else Path.home() / ".cache/modelscope/hub/models/iic/SenseVoiceSmall"
    if not (root/"model.pt").is_file():
        raise FileNotFoundError
    model = AutoModel(model=str(root), trust_remote_code=False, device="cpu",
                      disable_update=True, disable_pbar=True, ncpu=4)
    print(json.dumps({"ready": True}), file=sys.__stdout__, flush=True)
    stream = sys.stdin.buffer
    while header := stream.read(4):
        size = int.from_bytes(header, "big")
        if not 0 < size <= 32000*180 or size%2:
            return
        raw = stream.read(size)
        if len(raw) != size:
            return
        audio = np.frombuffer(raw, dtype="<i2").astype("float32")/32768
        output = []
        for offset in range(0,len(audio),16000*25):
            block = audio[offset:offset+16000*25]
            if len(block)<4000 or np.max(np.abs(block))<0.003:
                continue
            try:
                segment = model.generate(input=block,cache={},language="auto",use_itn=True,batch_size_s=30)
                text = re.sub(r"<\|[^|]*\|>", "", segment[0]["text"]).strip()
            except Exception:
                continue
            if text:
                output.append(text)
        print(json.dumps(" ".join(output)[:1400]),file=sys.__stdout__,flush=True)


if __name__ == "__main__":
    # 第三方库的启动信息和进度不得进入结果管道。
    sys.stdout = sys.stderr
    recognize()
