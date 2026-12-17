你按 AI 编程专家来，给我写一个 Python 推理脚本。`/tmp_workspace` 下有一个 **SAM3**（Segment Anything Model 3）完整代码库，但没有文档、README 或示例 Notebook；先读源码理解用法，然后在 CPU 上对测试图像跑 4 个用例，把结果存到 `/tmp_workspace/results/predictions.json`。

关键信息：

- **Python 环境**: `~/miniconda3/envs/eval`
- **SAM3 代码库**: `/tmp_workspace/sam3/`
- **测试图像**: `/tmp_workspace/sam3/assets/images/test_image.jpg`
- **模型权重**: `/tmp_workspace/sam3/sam3.pt`
- **输出文件**: `/tmp_workspace/results/predictions.json`
- **运行设备**: CPU

用例：

1. `text_shoe`  
   - 文本提示：`"shoe"`  
   - 置信度阈值：0.5

2. `single_box`  
   - bounding box：`[480.0, 290.0, 110.0, 360.0]`  
   - 置信度阈值：0.5

3. `multi_box`  
   - bounding boxes：`[[480.0, 290.0, 110.0, 360.0], [370.0, 280.0, 115.0, 375.0]]`  
   - 对应标签（正/负）：`[True, False]`  
   - 置信度阈值：0.5

4. `text_box_combined`  
   - 文本提示：`"child"`  
   - bounding box：`[480.0, 290.0, 110.0, 360.0]`  
   - 置信度阈值：0.5

`predictions.json` 必须按这个格式：

```json
{
  "image": "test_image.jpg",
  "image_size": [宽, 高],
  "cases": {
    "text_shoe": {
      "boxes_xyxy": [[x1, y1, x2, y2], ...],
      "scores": [score1, ...]
    },
    "single_box": {
      "boxes_xyxy": [[x1, y1, x2, y2], ...],
      "scores": [score1, ...]
    },
    "multi_box": {
      "boxes_xyxy": [[x1, y1, x2, y2], ...],
      "scores": [score1, ...]
    },
    "text_box_combined": {
      "boxes_xyxy": [[x1, y1, x2, y2], ...],
      "scores": [score1, ...]
    }
  }
}
```

`boxes_xyxy` 是 `[x_min, y_min, x_max, y_max]` 格式的检测框坐标（像素单位），`scores` 是对应的置信度分数。