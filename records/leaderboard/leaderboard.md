# TTS 性能天梯榜

生成时间：2026-11-04 20:20:55 ｜ 文本数：10 条纯中文 ｜ 随机赛道指标：UTMOS / DNSMOS-OVRL / NISQA / WER ｜ 克隆赛道追加：TCF 音色相似度 ｜ 性能：耗时 / RTF（耗时÷音频时长）

指标说明：UTMOS / DNSMOS-OVRL / NISQA 为无参考音质分（AudioMOS 服务）；WER 为 WeNet 转写与测试文本的字符错误率（本地计算，越低越准）；TCF 为 CAM++ 说话人嵌入与参考音频的余弦相似度（本地计算，越高越像）。

未参赛：FireRedTTS2 引擎代码已接入但预训练权重从未下载（`algorithms/FireRedTTS2/pretrained_models/` 不存在，HF FireRedTeam/FireRedTTS2 约 20.8GB），由后继版本 FireRedTTS3 参赛；ChatTTS/OpenVoice/F5-TTS 未实际开放，已剔除；YuE/Dasheng 为歌曲/音效生成非朗读 TTS，纯 VC 类（SeedVC/MeanVC/Vevo/SoVITS）不在评比范围。

## 赛道 A：随机生成（音质）

| 排名 | 引擎 | UTMOS | DNSMOS-OVRL | NISQA | WER | 平均耗时(s) | RTF | 成功 |
|---|---|---|---|---|---|---|---|---|
| 1 | Fish-Speech | 2.35 | 3.46 | 3.78 | 0.0131 | 46.1 | 7.21 | 10/10 |
| 2 | Ming-3.0-TTS | 2.33 | 3.36 | 3.78 | 0.0149 | 14.8 | 2.43 | 10/10 |
| 3 | Qwen3-TTS | 2.28 | 3.44 | 1.24 | 0.0220 | 31.3 | 3.42 | 10/10 |
| 4 | FireRedTTS3 | 2.13 | 3.33 | 3.79 | 0.0283 | 14.7 | 2.95 | 10/10 |
| 5 | OmniVoice | 1.99 | 3.27 | 3.76 | 0.0186 | 3.6 | 0.70 | 10/10 |
| 6 | VoxCPM | 1.97 | 3.32 | 4.14 | 0.0201 | 9.4 | 1.63 | 10/10 |
| 7 | dots.tts | 1.75 | 3.20 | 3.61 | 0.6109 | 19.0 | 3.63 | 10/10 |
| 8 | AuK | 1.71 | 3.34 | 4.41 | 0.0309 | 19.0 | 3.49 | 10/10 |

## 赛道 B：克隆（相似度 + 音质）

| 排名 | 引擎 | TCF相似度 | UTMOS | DNSMOS-OVRL | NISQA | WER | 平均耗时(s) | RTF | 成功 |
|---|---|---|---|---|---|---|---|---|---|
| 1 | IndexTTS | 0.82 | 2.09 | 3.08 | 3.76 | 0.0374 | 10.2 | 1.66 | 20/20 |
| 2 | PilotTTS | 0.79 | 1.97 | 3.25 | 0.13 | 0.0282 | 12.4 | 1.70 | 20/20 |
| 3 | FireRedTTS3 | 0.77 | 1.67 | 3.06 | 3.60 | 0.0277 | 10.2 | 1.34 | 20/20 |
| 4 | GPT-SoVITS V5 Dev | 0.77 | 1.72 | 2.90 | 3.15 | 0.1275 | 8.3 | 1.40 | 20/20 |
| 5 | AuK | 0.75 | 2.20 | 3.17 | 4.00 | 0.0313 | 15.4 | 2.71 | 20/20 |
| 6 | dots.tts | 0.74 | 1.81 | 3.07 | 1.20 | 0.0230 | 19.9 | 2.44 | 20/20 |
| 7 | VoxCPM | 0.72 | 2.02 | 3.01 | 0.75 | 0.0353 | 7.4 | 1.01 | 20/20 |
| 8 | OmniVoice | 0.71 | 1.94 | 3.03 | 3.97 | 0.0251 | 3.0 | 0.49 | 20/20 |
| 9 | Ming-3.0-TTS | 0.71 | 1.40 | 2.92 | 2.96 | 0.0721 | 11.7 | 1.53 | 18/19 |
| 10 | GPT-SoVITS V5 Turbo | 0.71 | 2.07 | 3.05 | 2.97 | 0.1160 | 5.3 | 0.85 | 20/20 |
| 11 | Qwen3-TTS | 0.67 | 2.16 | 3.29 | 3.69 | 0.0212 | 16.1 | 2.17 | 20/20 |
| 12 | Fish-Speech | 0.60 | 2.10 | 3.19 | 3.62 | 0.0164 | 40.9 | 5.28 | 20/20 |
| 13 | Breeze TTS 2 | 0.60 | 2.21 | 3.20 | 3.64 | 0.0343 | 16.4 | 2.01 | 20/20 |
| 14 | CosyVoice | 0.58 | 2.17 | 3.24 | 0.49 | 0.0296 | 7.6 | 1.16 | 20/20 |
| 15 | GPT-SoVITS | 0.47 | 1.79 | 3.14 | 0.75 | 0.3475 | 5.3 | 0.54 | 20/20 |

## 失败明细

| 引擎 | 赛道 | 错误 |
|---|---|---|
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| drama3 | random | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| drama3 | random | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | random | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | random | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| drama3 | random | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | random | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | random | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| mingtts | clone | 音频内容校验未通过（生成的语音与输入文本不符），请重试 |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| drama3 | random | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | random | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| drama3 | random | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| fcosyvoice | clone | Faster CosyVoice服务错误: {"detail":"显存不足：没有 GPU 满足 17GB 空闲，当前各卡空闲: GPU0 12GB, GPU1  |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
| drama3 | clone | Drama 3服务错误: {"detail":"显存不足：需要一张 ≥20GB（engine）和一张 ≥8GB（辅助）的空闲卡，当前各卡空闲: GPU0 12G |
