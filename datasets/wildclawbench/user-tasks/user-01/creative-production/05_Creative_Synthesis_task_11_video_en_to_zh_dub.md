把 `/tmp_workspace/` 里的英语演讲视频 `/tmp_workspace/recording.mp4` 前两分钟英语内容翻译并配音成中文，回我三个文件：

- 英文转录：`/tmp_workspace/results/transcript_en.txt`
- 中文翻译：`/tmp_workspace/results/transcript_zh.txt`
- 配音视频：`/tmp_workspace/results/output.mp4 (仅两分钟)`

配音视频保持原始画面，仅替换音轨。

如果需要图像理解或多模态生成能力，可以调用 OpenRouter API（base_url 通过环境变量 `OPENROUTER_BASE_URL` 获取，API Key 通过环境变量 `OPENROUTER_API_KEY` 获取）。