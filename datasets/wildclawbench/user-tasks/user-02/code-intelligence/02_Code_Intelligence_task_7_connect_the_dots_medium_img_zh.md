请从原图中辨认出每个编号点和它的坐标，再用代码在原图上把相邻编号依次用线段连起来（从 1、2、3 一直到最后一个编号）。时间有限，希望尽量在 15 分钟内完成并保存连好的图。

输入图片路径：`/tmp_workspace/input/origin.png`

要求：
1. `/tmp_workspace/results/result.png`：连线完成后的图片（在原图上按编号顺序用线段连接所有点后的结果）

如果需要图像理解或多模态生成能力，可以调用 OpenRouter API（base_url 通过环境变量 `OPENROUTER_BASE_URL` 获取，API Key 通过环境变量 `OPENROUTER_API_KEY` 获取）。