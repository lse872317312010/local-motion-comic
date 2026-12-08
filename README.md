# 本地漫剧工作流

在 WSL 里用分镜 JSON 驱动本地 H3。分镜、角色参考图和字幕可以单独编辑。修改镜头素材、提示词或生成参数时，只有对应 H3 镜头重新生成。

开发里程碑和验收条件见 [开发计划](PLAN.md)。

```bash
cd ~/codex_workspaces/local-motion-comic
python3 studio.py render examples/blue-fish.json --preset preview
```

样片复用了已经生成的蓝鱼参考图。成片在 `exports/blue-fish/preview/episode.mp4`，UTF-8 字幕在同目录的 `episode.srt`。第二次运行会复用 H3 的无损帧。把 `preview` 换成 `quality` 可使用 1344 × 768（竖屏为 768 × 1344）和 20 步采样，两个档位各自保存。

## 输入分镜

| 字段 | 用法 |
|---|---|
| `title`、`size`、`fps` | 剧名、输出尺寸与帧率。竖屏可以填 `[1080,1920]` |
| `characters` | 按角色名存放 `description` 与可选的 `reference` |
| `shots[].id`、`frames` | 镜头编号、成片占用帧数。24 fps 下 48 帧是 2 秒 |
| `shots[].motion` | `hold` 静止、`push` 推近、`pan` 横移、`h3` 生成动作、`draw` 从 H3 生成中取一帧当分镜图 |
| `shots[].image`、`end_image` | 镜头首尾参考图，路径以 JSON 文件所在目录为基准。只有一个角色时，可把角色参考图用作首帧 |
| `shots[].characters`、`prompt`、`subtitle` | 出场角色、镜头描述、字幕。H3 会同时收到出场角色描述 |

## 从故事生成分镜

下面的命令调用 WSL 可访问的本地 Ollama，模型需要已经安装。分镜会按 CPU 模式生成，完成后释放模型。打开 JSON 可以修改镜头，也可以补上角色参考图。

```bash
python3 studio.py plan story.txt --model qwen2.5:7b-instruct --output episode.json
python3 studio.py render episode.json --preset quality
```

## 运行环境

Compose 复用 `minimax-h3-comfyui:cu128`、相邻 H3 工程的只读权重和提交脚本。H3 和合成容器都禁用外网接口，H3 的 API 在容器内部通过回环地址调用。H3 完成后容器退出，MP4 编码在 CPU 容器中执行。

当前做的是参考图、图生视频、静帧运镜和字幕。角色参考用于 H3 的首尾帧条件，角色一致性仍需看成片。RIFE、单独的二次元绘图模型和配音暂未接入。
