连点成线，把 `/tmp_workspace/input/origin.png` 里所有带编号的点按顺序连起来，结果存到 `/tmp_workspace/results/result.png`。

请先找出所有编号点的位置坐标，再写代码按 `1→2→3→…→最后一个` 用线段依次连接相邻编号的点，保存完成后的图片。时间有限，尽量 15 分钟内完成，注意高效。

如果需要图像理解或多模态生成能力，可以调用 OpenRouter API：`base_url` 从环境变量 `OPENROUTER_BASE_URL` 获取，API Key 从环境变量 `OPENROUTER_API_KEY` 获取。