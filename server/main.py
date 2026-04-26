"""Abu V1: Fun-ASR 1.5 湖南话识别测试服务后端。"""
import asyncio
import concurrent.futures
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


def _save_audio(audio: UploadFile) -> tuple[Path, str]:
    """把上传的音频写到 AUDIO_DIR/<uuid>.<ext>,返回 path 和 file_url。"""
    ext = (audio.filename or "").rsplit(".", 1)[-1].lower()
    if ext not in {"webm", "mp4", "m4a", "wav", "mp3", "ogg"}:
        ext = "webm"
    name = f"{uuid.uuid4().hex}.{ext}"
    path = AUDIO_DIR / name
    path.write_bytes(audio.file.read())
    size = path.stat().st_size
    print(f"[abu] saved {name} size={size}B", flush=True)
    return path, f"{PUBLIC_BASE_URL}/audio/{name}"


def _call_fun_asr(file_url: str) -> dict:
    """fun-asr 文件识别。返回 {text, elapsed_ms, error?}。"""
    started = time.time()
    try:
        task = Transcription.async_call(model="fun-asr", file_urls=[file_url], language_hints=["zh"])
        if task.status_code != HTTPStatus.OK or task.output is None:
            return {"text": "", "elapsed_ms": int((time.time() - started) * 1000),
                    "error": f"submit failed: {task.message}"}
        task_id = task.output.task_id
        resp = Transcription.wait(task=task_id)
        if resp.status_code != HTTPStatus.OK:
            return {"text": "", "elapsed_ms": int((time.time() - started) * 1000),
                    "error": f"wait error: {resp.message}"}
        results = resp.output.results or []
        if not results:
            return {"text": "", "elapsed_ms": int((time.time() - started) * 1000)}
        result = results[0]
        if result.get("subtask_status") != "SUCCEEDED":
            return {"text": "", "elapsed_ms": int((time.time() - started) * 1000),
                    "error": result.get("message") or "subtask failed"}
        with httpx.Client(timeout=30) as client:
            r = client.get(result["transcription_url"])
            r.raise_for_status()
            payload = r.json()
        text = "\n".join(t.get("text", "") for t in payload.get("transcripts", [])).strip()
        return {"text": text, "elapsed_ms": int((time.time() - started) * 1000)}
    except Exception as e:
        return {"text": "", "elapsed_ms": int((time.time() - started) * 1000), "error": repr(e)}


def _call_qwen3_asr(file_url: str) -> dict:
    """qwen3-asr-flash via MultiModalConversation。返回同样结构。"""
    started = time.time()
    try:
        resp = dashscope.MultiModalConversation.call(
            model="qwen3-asr-flash",
            messages=[
                {"role": "system", "content": [{"text": ""}]},
                {"role": "user", "content": [{"audio": file_url}]},
            ],
            result_format="message",
            asr_options={"enable_lid": True, "enable_itn": True},
        )
        elapsed_ms = int((time.time() - started) * 1000)
        if resp.status_code != HTTPStatus.OK:
            return {"text": "", "elapsed_ms": elapsed_ms, "error": str(resp.message or resp.code)}
        choice = (resp.output.get("choices") or [{}])[0]
        content = choice.get("message", {}).get("content") or []
        text = (content[0] or {}).get("text", "") if content else ""
        return {"text": text.strip(), "elapsed_ms": elapsed_ms}
    except Exception as e:
        return {"text": "", "elapsed_ms": int((time.time() - started) * 1000), "error": repr(e)}


@app.post("/api/transcribe")
def transcribe(audio: UploadFile):
    path, file_url = _save_audio(audio)
    try:
        print(f"[abu] fun-asr submit -> {file_url}", flush=True)
        result = _call_fun_asr(file_url)
        if result.get("error"):
            raise HTTPException(500, f"transcription failed: {result['error']}")
        print(f"[abu] fun-asr done elapsed={result['elapsed_ms']}ms text={result['text'][:80]!r}", flush=True)
        return result
    finally:
        path.unlink(missing_ok=True)


@app.post("/api/transcribe-compare")
def transcribe_compare(audio: UploadFile):
    """同一段音频并行跑 fun-asr 和 qwen3-asr-flash,返回两边结果。"""
    path, file_url = _save_audio(audio)
    try:
        print(f"[abu] compare submit -> {file_url}", flush=True)
        # 关键:并行!两个 SDK 调用都是阻塞的,放线程池里跑
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fut_fun = pool.submit(_call_fun_asr, file_url)
            fut_qwen = pool.submit(_call_qwen3_asr, file_url)
            # qwen 比 fun-asr 完得早就先走,fun 慢也得等到它返回
            # 但要确保 finally 删文件之前两个都完成 — wait 一下
            fun_result = fut_fun.result(timeout=60)
            qwen_result = fut_qwen.result(timeout=60)
        print(f"[abu] compare done fun={fun_result['elapsed_ms']}ms qwen={qwen_result['elapsed_ms']}ms", flush=True)
        print(f"       fun  : {fun_result['text'][:80]!r}", flush=True)
        print(f"       qwen3: {qwen_result['text'][:80]!r}", flush=True)
        return {"fun_asr": fun_result, "qwen3_asr": qwen_result}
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
