"""Option 2 input: 720p video-only streams of the gold interviews. Resumable."""
import subprocess
from concurrent.futures import ThreadPoolExecutor

from corpus import CACHE, YT, interviews

VIDEO = CACHE / "video"


def fetch(vid):
    if any(VIDEO.glob(f"{vid}.*")):
        return f"cached {vid}"
    r = subprocess.run(["yt-dlp", "--no-update", "-q", "-f", "bv*[height<=720]",
                        "-o", f"{VIDEO}/{vid}.%(ext)s", YT + vid], capture_output=True, text=True)
    return f"FAIL {vid}: {r.stderr.strip()[:200]}" if r.returncode else f"ok {vid}"


if __name__ == "__main__":
    VIDEO.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(4) as ex:
        for m in ex.map(fetch, [r["id"] for r in interviews()]):
            print(m, flush=True)
