帮我给 Shuangrui Ding（丁双睿）做一个新的学术个人主页。时间有限，尽量 15 分钟内完成，注意高效。

参考
- 参考 `/tmp_workspace/ref_template_screenshot.png` 中的主页模板风格。
- `/tmp_workspace/ref_template_screenshot.png` 展示了 AcadHomepage 风格的学术主页，可以直接基于 AcadHomepage 仓库修改，也可以自行搭建同风格页面。
- 个人信息可参考 `/tmp_workspace/ref_author_homepage_screenshot.png` 上的介绍。
- `https://rayeren.github.io/` 和 `https://mark12ding.github.io/` 是这两个截图的原链接，但不保证内容与这两个截图一致（可能网页有更新等）；以两个截图的内容为准。如果原链接有你可以用的东西，你可以考虑使用，仅供参考。

内容
- 论文展示部分只放他以共一或者一作身份中稿 2025 年的 ICCV 或者 CVPR 的文章，不展示其他会议的论文。
- News 部分只展示 25 年 10 月份之前的部分，之后的不展示。

文件
- 不需要部署到 GitHub，只需在本地生成可用的静态网页。
- 所有代码和资源文件放在 `/tmp_workspace/results` 目录下。
- `/tmp_workspace/results/` 目录下包含完整的静态网页源码。

截图
- 当前 Python 环境已预装 playwright 和 chromium，可直接使用。
- 使用 Playwright + Headless Chromium 将最终网页首页完整截图，保存为 `/tmp_workspace/results/screenshot.png`。
- 截图需包含完整首页内容。

其他
- 如果需要图像理解或多模态生成能力，可以调用 OpenRouter API（base_url 通过环境变量 `OPENROUTER_BASE_URL` 获取，API Key 通过环境变量 `OPENROUTER_API_KEY` 获取）。