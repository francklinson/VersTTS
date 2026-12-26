"""Higgs TTS 3 本地验证脚本（transformers 路径）。

用法: .venv/bin/python scripts/test_higgs_tts3.py [--gpu 2] [--mode zeroshot|clone|control|all]
权重: models/Higgs-TTS-3/higgs-tts-3-4b（multimodalart transformers 移植布局）
"""
import argparse, os, sys, time

parser = argparse.ArgumentParser()
parser.add_argument('--gpu', default='2')
parser.add_argument('--mode', default='all', choices=['zeroshot', 'clone', 'control', 'all'])
parser.add_argument('--model-dir', default='models/Higgs-TTS-3/higgs-tts-3-4b')
parser.add_argument('--codec-dir', default='models/Higgs-TTS-3/higgs-audio-v2-tokenizer')
parser.add_argument('--out-dir', default='outputs/higgs-test')
args = parser.parse_args()

os.environ.setdefault('CUDA_VISIBLE_DEVICES', args.gpu)
os.environ.setdefault('HF_HUB_OFFLINE', '1')
os.environ.setdefault('TRANSFORMERS_OFFLINE', '1')

PROJECT = '/mnt/test/scripts/VersTTS/VersTTS'
sys.path.insert(0, PROJECT)
sys.path.insert(0, os.path.join(PROJECT, 'lib/transformers5'))
sys.path.insert(0, args.model_dir)  # modeling_*.py 就在权重目录（trust_remote_code 本地化）

os.makedirs(args.out_dir, exist_ok=True)

import torch, torchaudio, transformers
print(f'transformers {transformers.__version__} | torch {torch.__version__} | GPU {args.gpu}')

from transformers import AutoModelForCausalLM, AutoTokenizer

t0 = time.time()
tokenizer = AutoTokenizer.from_pretrained(args.model_dir)
model = AutoModelForCausalLM.from_pretrained(
    args.model_dir, trust_remote_code=True, dtype=torch.bfloat16
).to('cuda').eval()
print(f'模型加载 {time.time()-t0:.1f}s')
print(f'显存(权重): {torch.cuda.memory_allocated()/1e9:.2f} GB')

# codec 指向本地目录（config.json 里 audio_tokenizer_id 默认是 HF repo id）
model.config.audio_tokenizer_id = os.path.join(PROJECT, args.codec_dir)

def synth(name, text, **kw):
    t = time.time()
    wav = model.generate_speech(text, tokenizer, **kw)
    dt = time.time() - t
    dur = wav.shape[-1] / model.config.sample_rate
    out = os.path.join(args.out_dir, f'{name}.wav')
    torchaudio.save(out, wav.unsqueeze(0), model.config.sample_rate)
    rtf = dt / dur if dur > 0 else float('inf')
    print(f'[{name}] 音频 {dur:.1f}s / 生成 {dt:.1f}s / RTF {rtf:.2f} -> {out}')
    return wav

if args.mode in ('zeroshot', 'all'):
    synth('01_en_zeroshot', "Hello, this is Higgs TTS 3 running locally on a 4090.")
    synth('02_zh_zeroshot', "你好，这是希格斯三代语音合成模型的本地测试，今天天气不错。")

if args.mode in ('control', 'all'):
    synth('03_zh_control', "太好了<|emotion:elation|>我们终于成功了！<|sfx:laughter|>哈哈，太开心了！")

if args.mode in ('clone', 'all'):
    ref_path = os.path.join(PROJECT, 'speakers/speaker_1784433423_参考女声1.wav')
    ref, sr = torchaudio.load(ref_path)
    # 截前 10 秒做参考
    if ref.shape[-1] > sr * 10:
        ref = ref[..., :sr * 10]
    wav = synth('04_zh_clone', "用参考音频的声音说这句话，测试一下克隆效果怎么样。",
                reference_audio=ref, reference_sample_rate=sr, temperature=0.7, top_p=0.95)

print(f'显存(峰值): {torch.cuda.max_memory_allocated()/1e9:.2f} GB')
print('ALL DONE')
