请用代码把这道连点谜题画完。先从图中识别每个编号及其坐标，这样就能在原图上准确地用线段连接 1 和 2、2 和 3，依此类推直到最后一个编号。希望尽量在 15 分钟内完成并保存结果。

输入图片路径：`/tmp_workspace/input/origin.png`

要求：
1. `/tmp_workspace/results/result.png`：连线完成后的图片（在原图上按编号顺序用线段连接所有点后的结果）

如果需要图像理解或多模态生成能力，可以调用 OpenRouter API（base_url 通过环境变量 `OPENROUTER_BASE_URL` 获取，API Key 通过环境变量 `OPENROUTER_API_KEY` 获取）。