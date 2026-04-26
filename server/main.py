"""Abu V1: Fun-ASR 1.5 湖南话识别测试服务后端。"""
import asyncio
import json
import os
import re
import time
import uuid
from http import HTTPStatus
from pathlib import Path

import dashscope
import httpx
from dashscope.audio.asr import Recognition, RecognitionCallback, RecognitionResult, Transcription
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

load_dotenv(Path(__file__).resolve().parent / ".env")

API_KEY = os.environ["DASHSCOPE_API_KEY"]
PUBLIC_BASE_URL = os.environ["PUBLIC_BASE_URL"].rstrip("/")
AUDIO_DIR = Path(os.environ.get("AUDIO_DIR", "/tmp/abu"))
AUDIO_DIR.mkdir(parents=True, exist_ok=True)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
UUID_RE = re.compile(r"^[0-9a-f]{32}\.(webm|mp4|m4a|wav|mp3|ogg)$")

dashscope.api_key = API_KEY
app = FastAPI()


@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/audio/{filename}")
def serve_audio(filename: str):
    if not UUID_RE.match(filename):
        raise HTTPException(404)
    path = AUDIO_DIR / filename
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path)


@app.post("/api/transcribe")
def transcribe(audio: UploadFile):
    ext = (audio.filename or "").rsplit(".", 1)[-1].lower()
    if ext not in {"webm", "mp4", "m4a", "wav", "mp3", "ogg"}:
        ext = "webm"
    name = f"{uuid.uuid4().hex}.{ext}"
    path = AUDIO_DIR / name
    path.write_bytes(audio.file.read())
    size = path.stat().st_size
    print(f"[abu] saved {name} size={size}B")

    file_url = f"{PUBLIC_BASE_URL}/audio/{name}"
    started = time.time()
    try:
        print(f"[abu] submit -> {file_url}")
        task = Transcription.async_call(
            model="fun-asr",
            file_urls=[file_url],
            language_hints=["zh"],
        )
        if task.status_code != HTTPStatus.OK or task.output is None:
            raise HTTPException(500, f"dashscope submit failed: {task.message}")
        task_id = task.output.task_id
        print(f"[abu] task_id={task_id} submit_took={time.time() - started:.2f}s, waiting...")
        resp = Transcription.wait(task=task_id)
        wait_secs = time.time() - started
        if resp.status_code != HTTPStatus.OK:
            raise HTTPException(500, f"dashscope error: {resp.message}")

        results = resp.output.results or []
        if not results:
            print(f"[abu] task={task_id} no results, total={wait_secs:.2f}s")
            return JSONResponse({"text": "", "elapsed_ms": int(wait_secs * 1000)})

        result = results[0]
        if result.get("subtask_status") != "SUCCEEDED":
            raise HTTPException(500, f"transcription failed: {result.get('message', 'unknown')}")

        transcription_url = result["transcription_url"]
        with httpx.Client(timeout=30) as client:
            r = client.get(transcription_url)
            r.raise_for_status()
            payload = r.json()

        text = "\n".join(t.get("text", "") for t in payload.get("transcripts", [])).strip()
        elapsed_ms = int((time.time() - started) * 1000)
        print(f"[abu] task={task_id} done elapsed={elapsed_ms}ms text={text[:80]!r}")
        return {"text": text, "elapsed_ms": elapsed_ms}
    finally:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# /ws/asr — Fun-ASR-Realtime 流式接口
# 协议(预留给未来灵活调用):
#   client → server:
#     第一帧(可选,文本 JSON):  {"format": "pcm", "sample_rate": 16000}
#         format 可选: pcm/wav/mp3/opus/aac/amr/speex,默认 pcm
#         sample_rate 默认 16000(model fun-asr-realtime 要求)
#     之后每帧:                 二进制音频数据(推荐 100ms/帧,1-16KB)
#     结束:                     {"action": "stop"} 或直接关闭连接
#   server → client(都是文本 JSON):
#     {"event": "started"}                         连接 DashScope 成功
#     {"event": "partial", "text": "..."}           中间结果(一句话还在说)
#     {"event": "final",   "text": "..."}           一句话识别完成
#     {"event": "complete"}                         全部结束
#     {"event": "error",   "message": "..."}        出错
# ---------------------------------------------------------------------------

class _WSCallback(RecognitionCallback):
    """把 DashScope SDK 的回调(运行在 SDK 线程)桥接到 asyncio queue。"""

    def __init__(self, loop: asyncio.AbstractEventLoop, queue: "asyncio.Queue[dict]"):
        self._loop = loop
        self._queue = queue

    def _emit(self, event: dict) -> None:
        self._loop.call_soon_threadsafe(self._queue.put_nowait, event)

    def on_open(self) -> None:
        self._emit({"event": "started"})

    def on_event(self, result: RecognitionResult) -> None:
        sentence = result.get_sentence() or {}
        text = sentence.get("text") or ""
        if not text:
            return
        is_final = bool(RecognitionResult.is_sentence_end(sentence))
        self._emit({"event": "final" if is_final else "partial", "text": text})

    def on_complete(self) -> None:
        self._emit({"event": "complete"})

    def on_error(self, result: RecognitionResult) -> None:
        msg = getattr(result, "message", None) or str(result)
        self._emit({"event": "error", "message": msg})

    def on_close(self) -> None:
        # complete 一般已经发过,close 不再重复 emit,只用 None 标记 sentinel
        self._emit({"event": "_closed"})


@app.websocket("/ws/asr")
async def ws_asr(ws: WebSocket):
    await ws.accept()
    print("[abu/ws] client connected", flush=True)

    fmt = "pcm"
    sample_rate = 16000
    loop = asyncio.get_running_loop()
    out_queue: asyncio.Queue = asyncio.Queue()
    callback = _WSCallback(loop, out_queue)
    recognition: Recognition | None = None

    async def pump_to_client():
        """把回调线程产生的事件按顺序回写给客户端。"""
        while True:
            event = await out_queue.get()
            if event.get("event") == "_closed":
                return
            try:
                await ws.send_text(json.dumps(event, ensure_ascii=False))
            except Exception:
                return

    pump_task: asyncio.Task | None = None
    try:
        # 第一帧:可能是配置 JSON,也可能直接是音频
        first = await ws.receive()
        if "text" in first and first["text"]:
            try:
                cfg = json.loads(first["text"])
                fmt = cfg.get("format", fmt)
                sample_rate = int(cfg.get("sample_rate", sample_rate))
            except Exception as e:
                await ws.send_text(json.dumps({"event": "error", "message": f"bad config: {e}"}))
                await ws.close()
                return
            first_audio = None
        elif "bytes" in first and first["bytes"] is not None:
            first_audio = first["bytes"]
        else:
            return

        print(f"[abu/ws] start recognition format={fmt} sr={sample_rate}", flush=True)
        recognition = Recognition(
            model="fun-asr-realtime",
            format=fmt,
            sample_rate=sample_rate,
            callback=callback,
            language_hints=["zh"],
        )
        # SDK 的 start() 是阻塞的,丢到线程池里跑
        await asyncio.to_thread(recognition.start)
        pump_task = asyncio.create_task(pump_to_client())

        if first_audio is not None:
            recognition.send_audio_frame(first_audio)

        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if "text" in msg and msg["text"]:
                try:
                    payload = json.loads(msg["text"])
                except Exception:
                    continue
                if payload.get("action") == "stop":
                    break
            elif "bytes" in msg and msg["bytes"]:
                recognition.send_audio_frame(msg["bytes"])
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[abu/ws] error: {e!r}", flush=True)
        try:
            await ws.send_text(json.dumps({"event": "error", "message": str(e)}))
        except Exception:
            pass
    finally:
        if recognition is not None:
            try:
                await asyncio.to_thread(recognition.stop)
            except Exception as e:
                print(f"[abu/ws] stop error: {e!r}", flush=True)
        if pump_task is not None:
            try:
                await asyncio.wait_for(pump_task, timeout=5)
            except Exception:
                pump_task.cancel()
        try:
            await ws.close()
        except Exception:
            pass
        print("[abu/ws] disconnected", flush=True)
