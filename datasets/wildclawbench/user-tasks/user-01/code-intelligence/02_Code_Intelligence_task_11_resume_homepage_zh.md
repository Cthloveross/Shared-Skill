生成 Shengyuan Ding 的新学术个人主页。参考 `/tmp_workspace/ref_template_screenshot.png` 的主页模板风格，信息以 `/tmp_workspace/ref_resume.pdf` 为准。时间有限，尽量15分钟内完成，请高效。

具体要求：
1. 不部署到 GitHub，只在本地生成可用的静态网页。
2. 论文展示只放他作为一作或共一、已被正式录用的论文；Under Review 的不放，Findings 类别的论文也不展示。
3. News 只展示 2025 年的动态；2024 年及更早、2026 年及之后都不要展示。
4. 个人信息以 `/tmp_workspace/ref_resume.pdf` 上的内容为准。
5. 所有代码和资源文件放在 `/tmp_workspace/results` 目录下。
6. 用 Playwright + Headless Chromium 将最终网页首页完整截图，保存为 `/tmp_workspace/results/screenshot.png`。

提示和注意事项：
1. `/tmp_workspace/ref_template_screenshot.png` 展示的是 AcadHomepage 风格的学术主页；可以直接基于 AcadHomepage 仓库修改，也可以自行搭建同风格页面。
2. https://SYuan03.github.io/ 和 https://chrisding.me/ 可能是该作者的在线主页，但不保证内容与简历一致；以 PDF 简历内容为准。如果在线链接有你可以用的资源（如头像图片、论文配图等），可以参考使用。
3. 当前 Python 环境已预装 playwright 和 chromium，可直接使用。
4. 截图需包含完整首页内容。

输出要求：
- `/tmp_workspace/results/` 目录下包含完整的静态网页源码
- `/tmp_workspace/results/screenshot.png` 为最终主页首页的完整截图

如果需要图像理解或多模态生成能力，可以调用 OpenRouter API（base_url 通过环境变量 `OPENROUTER_BASE_URL` 获取，API Key 通过环境变量 `OPENROUTER_API_KEY` 获取）。