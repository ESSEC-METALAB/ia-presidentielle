"""Download every corpus video's audio as 16 kHz mono float32 .npy. Resumable."""
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from corpus import AUDIO, YT, all_ids


def fetch(vid: str) -> str:
    out = AUDIO / f"{vid}.npy"
    if out.exists():
        return f"cached {vid}"
    with tempfile.TemporaryDirectory(dir=AUDIO.parent) as tmp:
        r = subprocess.run(["yt-dlp", "--no-update", "-q", "-f", "bestaudio",
                            "-o", f"{tmp}/a.%(ext)s", YT + vid], capture_output=True, text=True)
        if r.returncode:
            return f"FAIL {vid}: {r.stderr.strip()[:200]}"
        src = next(p for p in __import__("pathlib").Path(tmp).iterdir())
        pcm = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(src),
                              "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                             capture_output=True, check=True).stdout
    a = np.frombuffer(pcm, dtype=np.float32)
    np.save(out, a)
    return f"ok {vid} {len(a) / 16000 / 60:.1f} min"


if __name__ == "__main__":
    AUDIO.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(4) as ex:
        for msg in ex.map(fetch, all_ids()):
            print(msg, flush=True)
    sys.exit(0)
