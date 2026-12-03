from pathlib import Path
from threading import Thread
import argparse
import json
import logging
import msvcrt
import os
import secrets
import socket
import sys
import time

ROOT = Path(__file__).resolve().parent


def configure():
    work = ROOT / ".work"
    cache = work / "cache"
    temp = work / "tmp"
    for folder in (temp, cache):
        folder.mkdir(parents=True, exist_ok=True)
    for name in ("TEMP", "TMP", "TMPDIR"):
        os.environ[name] = str(temp)
    for variable, folder in {
        "XDG_CACHE_HOME": "", "PADDLE_PDX_CACHE_HOME": "paddlex", "PADDLE_HOME": "paddle",
        "PADDLE_EXTENSION_DIR": "paddle_extension", "AISTUDIO_CACHE_HOME": "aistudio",
        "HF_HOME": "huggingface", "HF_HUB_CACHE": "huggingface/hub",
        "HUGGINGFACE_HUB_CACHE": "huggingface/hub", "HF_ASSETS_CACHE": "huggingface/assets",
        "TORCH_HOME": "torch", "NUMBA_CACHE_DIR": "numba", "MODELSCOPE_CACHE": "modelscope",
        "MPLCONFIGDIR": "matplotlib", "CUDA_CACHE_PATH": "cuda",
    }.items():
        os.environ[variable] = str(cache / folder)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
    os.environ["FLAGS_use_pir_api"] = "1"
    os.environ["FLAGS_enable_pir_api"] = "1"
    sys.dont_write_bytecode = True
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    return work


def start_browser(url, server, skip):
    if skip:
        return
    for _ in range(200):
        if server.started:
            os.startfile(url)
            return
        if server.should_exit:
            return
        time.sleep(0.1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    work = configure()
    import uvicorn
    from app import app

    instance = work / "instance.json"
    with (work / "instance.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("이 폴더의 업무수첩이 이미 실행 중입니다.", flush=True)
            if not args.no_browser and instance.is_file():
                address = json.loads(instance.read_text(encoding="utf-8"))["url"]
                if address.startswith("http://127.0.0.1:") and address.removeprefix("http://127.0.0.1:").rstrip("/").isdigit():
                    os.startfile(address)
            return
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", args.port))
                listener.listen()
                port = listener.getsockname()[1]
                address = f"http://127.0.0.1:{port}/"
                instance.write_text(json.dumps({"pid": os.getpid(), "url": address}), encoding="utf-8")
                logging.basicConfig(
                    filename=work / "notebook.log", encoding="utf-8", level=logging.WARNING,
                    format="%(asctime)s %(levelname)s %(message)s",
                )
                server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                                       access_log=False, timeout_graceful_shutdown=10))
                Thread(target=start_browser, args=(address, server, args.no_browser), daemon=True).start()
                print(f"나의 업무수첩  {address}\n종료하려면 Ctrl+C를 누르세요.", flush=True)
                server.run(sockets=[listener])
        finally:
            instance.unlink(missing_ok=True)
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


if __name__ == "__main__":
    main()
