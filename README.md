# 本地漫剧工作流

在 WSL 里用分镜 JSON 驱动本地 H3。分镜、角色参考图、字幕和配音可以单独编辑。修改影响 H3 生成的素材、提示词或参数时，只有对应 H3 镜头重新生成。

开发里程碑和验收条件见 [开发计划](PLAN.md)。

```bash
cd ~/codex_workspaces/local-motion-comic
python3 studio.py render examples/blue-fish.json --preset preview
```

样片复用了已经生成的蓝鱼参考图。成片在 `exports/blue-fish/preview/episode.mp4`，UTF-8 字幕在同目录的 `episode.srt`。第二次运行会复用 H3 的无损帧。预览档在横屏以 352 × 192、8 步采样生成动作，高画质档使用 1344 × 768、20 步采样。竖屏交换宽高，成片尺寸由分镜的 `size` 决定。两个档位各自保存。

《湖畔铃声》样例包含 17 秒剧情和两个角色，使用同一组参考图串起对话和动作。先渲染 `examples/pier-reference.json` 的高画质档。查看该任务在 `.studio/jobs/` 下的 `timeline.json`，其镜头的 `source` 指向 `.studio/` 中的缓存目录。把该目录中的第 1、3、5 张 PNG 依次复制到 `.studio/validation/pier-assets/`，命名为 `first.png`、`guide.png`、`last.png`，然后渲染 `examples/pier-episode.json`。

## 输入分镜

| 字段 | 用法 |
|---|---|
| `title`、`size`、`fps` | 剧名、输出尺寸与帧率。竖屏可以填 `[1080,1920]` |
| `characters` | 按角色名存放 `description` 与可选的 `reference` |
| `shots[].id`、`frames` | 镜头编号、成片占用帧数。24 fps 下 48 帧是 2 秒 |
| `shots[].motion` | `hold` 静止、`push` 推近、`pan` 横移、`h3` 生成动作、`draw` 从 H3 生成中取一帧当分镜图 |
| `shots[].image`、`end_image` | 镜头首尾参考图，路径以 JSON 文件所在目录为基准。只有一个角色时，可把角色参考图用作首帧 |
| `shots[].characters`、`prompt`、`subtitle` | 出场角色、镜头描述、字幕。H3 会同时收到出场角色描述 |
| `shots[].guides`、`seed` | H3 动作可指定中间引导图列表，每一项包含从 0 开始的成片 `frame` 编号和 `image`。可指定 H3 随机种子 |
| `shots[].speaker`、`audio` | 说话人必须在该镜出场名单中。可指定配音或音效文件，音频从镜头起点播放，时长需要小于或等于镜头 |

## 从故事生成分镜

下面的命令调用 WSL 可访问的本地 Ollama，模型需要已经安装。分镜会按 CPU 模式生成，完成后释放模型。打开 JSON 可以修改镜头，也可以补上角色参考图。

```bash
python3 studio.py plan story.txt --model qwen2.5:7b-instruct --output episode.json
python3 studio.py render episode.json --preset quality
```

本机也可以用 llama.cpp 在断网 CPU 容器内运行 Qwen GGUF。下面使用已编译的 `.studio/llama-build/build/bin/llama-server` 和已下载的 Qwen2.5 7B Q4_K_M 权重，容器只在自身回环地址监听。等待日志出现模型就绪后生成分镜。

```bash
cp examples/pier-story.txt .studio/pier-story.txt
docker compose run --rm --pull never -d -T --name comic-qwen \
  --entrypoint /data/llama-build/build/bin/llama-server tools \
  --offline --no-webui --host 127.0.0.1 --port 8080 \
  --model /data/downloads/Qwen2.5-7B-Instruct-Q4_K_M.gguf \
  --alias qwen2.5:7b-instruct --gpu-layers 0 --ctx-size 4096 --threads 4 --parallel 1
docker exec comic-qwen /opt/h3-venv/bin/python /app/studio.py plan /data/pier-story.txt \
  --backend llama.cpp --model qwen2.5:7b-instruct --output /data/pier-draft.json
docker stop comic-qwen
```

## 配音和补帧

将 Piper 和依赖的本地 wheels 安装到 `.studio/piper/`。把 ONNX 模型和同名的 `.onnx.json` 放在一起。脚本给有说话人和字幕的镜头生成 WAV，也可在原分镜中提供现成的配音。字幕保留说话人标签，可以用不同的现成语音区分角色。

```bash
python3 studio.py voice examples/pier-episode.json \
  --model .studio/downloads/voice/zh_CN-huayan-medium.onnx \
  --output .studio/pier-voiced.json
python3 studio.py render .studio/pier-voiced.json --preset quality
```

对单个动作镜头，可用 RIFE 在 CPU 容器中导出原速与双倍帧率视频。将 `<缓存目录名>` 替换为该镜头 `source` 中的目录名。两个视频时长相同。

```bash
docker compose run --rm --pull never -T tools /app/rife_compare.py \
  /data/cache/<缓存目录名> /data/downloads/rife_v4.25.safetensors /data/rife-comparison
```

## 运行环境

Compose 复用 `minimax-h3-comfyui:cu128`、相邻 H3 工程的只读权重和提交脚本。容器禁用外网接口，H3 的 API 在容器内部通过回环地址调用。H3 推理结束后容器退出，MP4 编码、配音和可选的 RIFE 对照都在 CPU 容器内执行。Git 保存源码、分镜和工作流，权重、缓存和成片留在本机。
