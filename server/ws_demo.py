"""演示如何调用 /ws/asr 流式接口。

用法:
    python ws_demo.py <wav_path> [ws://host:port/ws/asr]

要求 wav 是 16kHz 单声道 16-bit PCM。如果你只有别的格式,先转:
    afconvert -f WAVE -d LEI16@16000 -c 1 input.aiff out.wav
    ffmpeg -i input.mp3 -ar 16000 -ac 1 -c:a pcm_s16le out.wav
"""
import asyncio
import json
import sys
import time
import wave

import websockets


async def stream(wav_path: str, ws_url: str) -> None:
    with wave.open(wav_path, "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2 or wf.getframerate() != 16000:
            raise SystemExit(
                f"需要 16kHz 单声道 16-bit PCM,你这个是 "
                f"{wf.getframerate()}Hz {wf.getnchannels()}ch {wf.getsampwidth() * 8}-bit"
            )
        # 100ms 一帧,16000 sps * 0.1s * 2bytes = 3200 bytes
        chunk_size = 3200
        all_pcm = wf.readframes(wf.getnframes())

    async with websockets.connect(ws_url) as ws:
        await ws.send(json.dumps({"format": "pcm", "sample_rate": 16000}))

        async def receiver():
            try:
                async for msg in ws:
                    event = json.loads(msg)
                    tag = event.get("event")
                    if tag in ("partial", "final"):
                        print(f"[{tag:>7}] {event.get('text', '')}")
                    elif tag == "started":
                        print("[started]")
                    elif tag == "complete":
                        print("[complete]")
                        return
                    elif tag == "error":
                        print(f"[error] {event.get('message', '')}")
                        return
            except websockets.ConnectionClosed:
                return

        recv_task = asyncio.create_task(receiver())

        t0 = time.time()
        for i in range(0, len(all_pcm), chunk_size):
            await ws.send(all_pcm[i : i + chunk_size])
            await asyncio.sleep(0.1)
        print(f"[client] streamed {len(all_pcm)} bytes in {time.time()-t0:.2f}s")
        await ws.send(json.dumps({"action": "stop"}))

        try:
            await asyncio.wait_for(recv_task, timeout=15)
        except asyncio.TimeoutError:
            print("[client] timeout waiting for complete")


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    wav = sys.argv[1]
    url = sys.argv[2] if len(sys.argv) > 2 else "ws://127.0.0.1:8000/ws/asr"
    asyncio.run(stream(wav, url))


if __name__ == "__main__":
    main()
