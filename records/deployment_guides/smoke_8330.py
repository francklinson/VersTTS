"""8330 直连全链路冒烟：voxtral_stream ASR + pause 切句 + LLM + voxcpm2"""
import sys, asyncio, json, wave, time, base64

w = wave.open('/mnt/test/scripts/VersTTS/VersTTS/outputs/simulst_demo/asr_test_src.wav')
pcm = w.readframes(w.getnframes()); sr = w.getframerate()
# 重采样 48k→16k（ASR 要 16k）
import struct
n = len(pcm) // 2
out = bytearray()
ratio = sr / 16000
for i in range(0, int(n / ratio)):
    idx = int(i * ratio)
    out += pcm[idx*2:idx*2+2]
pcm16 = bytes(out); sr16 = 16000
print(f"源音频: {len(pcm16)/2/sr16:.1f}s @16k")

async def main():
    import websockets
    uri = "ws://127.0.0.1:8330/ws"
    async with websockets.connect(uri, max_size=50*1024*1024) as ws:
        await ws.send(json.dumps({"type": "start", "target": "yue", "sample_rate": sr16}))
        chunk = int(sr16 * 0.5) * 2
        async def pump():
            for i in range(0, len(pcm16), chunk):
                await ws.send(pcm16[i:i+chunk])
                await asyncio.sleep(0.5)
                elapsed = i / 2 / sr16
                if abs(elapsed % 5.0 - 5.0) < 0.6 and elapsed > 3:
                    await ws.send(json.dumps({"type": "pause"}))
            await ws.send(json.dumps({"type": "stop"}))
        pump_task = asyncio.create_task(pump())
        t0 = time.time(); n_seg = 0; n_partial = 0
        try:
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=90)
                ev = json.loads(raw)
                et = ev.get("type")
                if et == "partial":
                    n_partial += 1
                    if n_partial % 10 == 1:
                        print(f"[{time.time()-t0:5.1f}s] partial: {ev['text'][:35]}")
                elif et == "segment":
                    n_seg += 1
                    t = ev.get("timings", {})
                    print(f"[{time.time()-t0:5.1f}s] segment#{n_seg}: {ev['zh'][:22]} -> {ev['translated'][:22]} (llm {t.get('llm')}s tts {t.get('tts')}s)")
                elif et == "stopped":
                    print(f"[{time.time()-t0:5.1f}s] stopped, 共 {n_seg} segment, {n_partial} partial")
                    break
                elif et == "error":
                    print(f"[{time.time()-t0:5.1f}s] ERROR: {ev['message'][:150]}")
                    break
        except asyncio.TimeoutError:
            print("超时")
        pump_task.cancel()

asyncio.run(main())
