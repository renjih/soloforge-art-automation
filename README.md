# SoloForge Art Automation

**提灯的提手改好了，灯罩上的徽记却不见了。** `sfart` 把改稿和底稿逐像素比较，保留选框内的新提手，恢复选框外的徽记。你可以把修订稿交给两名评审，收齐意见后再签收和导出。

**v0.1.0 · 公开试用版**　Python 3.11+ · Pillow · SQLite · Apache-2.0

A command-line tool for reviewing revisions to game art. Restore protected PNG pixels, send two reviewers different materials, resume an interrupted review, and export a signed-off image. Includes a basic GLB preflight and a review flow for externally rendered views. The demo uses synthetic art and scripted votes. No API key, GPU or account is required to run it.

## 先看一盏提灯

想把计算放在云端，可以照着 [Colab 命令行示例](docs/colab.md) 取回对比图。已有 Python 3.11+ 环境时，在选定的终端运行下面四行。安装可能需要联网获取依赖，演示可离线运行。

```sh
git clone https://github.com/renjih/soloforge-art-automation.git
cd soloforge-art-automation
python -m pip install .
python -m sfart demo --work ./lantern-demo
```

先打开 `lantern-demo/04_comparison.png`。从左到右看底稿、改坏的第一稿、恢复后的修订稿和交付图。第一稿的提手加大了，灯罩上的红色徽记也消失了。恢复后，提手保留了新尺寸，徽记回到原位。在 `lantern-demo/demo_report.md` 里核对选框外的变化。第一稿应大于 0，修订稿应为 0。这个数只回答选框外的像素有没有变化，提手画得好不好还需要人看。

| 想做什么 | 从哪里开始 |
| --- | --- |
| 试着修自己的图 | [快速上手](QUICKSTART.md) 包含从建任务到导出的完整命令 |
| 分头收集两份意见 | 把 `seat_a`、`seat_b` 分别交给两名评审。A 先看匿名图，B 另看参考或确认的要求 |
| 从中断处继续 | `python -m sfart next --workspace ./my_art_ws --task lantern-task`，换成自己的工作区和任务号 |
| 检查已有模型 | `python -m sfart model inspect ./asset.glb --json` |
| 查看所有命令 | `python -m sfart --help`，安装后也可用 `sfart --help` |

### 用同一组样图练习评审

1. 每次演示使用新目录。把演示目录里的 `01_baseline_lantern.png` 和 `02_bad_candidate_lantern.png` 复制到一个独立的练习目录，分别命名为 `baseline.png` 和 `candidate_v1.png`。
2. 在安装好 `sfart` 的同一环境里切到练习目录，按[快速上手](QUICKSTART.md)第 3 节操作。图中提手对应的可改范围为 `64,8,128,64`，四个数依次表示左上角横坐标、纵坐标、宽度和高度。
3. 让两名评审各自填写报告。首轮即使两人都同意，程序也应拦下越界改动。运行 `restore`，把修订稿作为下一轮新图送审。

正式任务请把素材、工作区和原始评审包放在 Git 仓库外。评审者各取本席的副本，制作者保留原始目录供回执校验。签收后的二维交付目录只含 `final_asset.png` 和 `manifest.json`。清单会列出任务编号，请用可公开的编号。

## 适用范围

- **二维修订**　使用画布尺寸相同的静态 PNG，局部保护需要底稿和矩形选区。程序比较解码后的 RGBA 像素，拒绝 16 位 PNG。全图调色、缩放或移动构图时，请先确认这种局部恢复是否适用。
- **评审与签收**　演示使用模拟意见。正式任务需要实际评审和作者确认。两份材料分开发放，程序无法验证评审人的身份或隔离他们的设备。请自行检查画面和问题中有没有可辨认的姓名或版本信息。
- **出图交接**　记录外部工具的申请、预算和回执。画师或生成工具自行选择。程序不会替你购买服务、调用出图 API 或核对供应商账单。
- **三维复核**　对支持的自包含、未压缩 GLB 做基础预检。原画签收后，可录入外部制作的模型和实际渲染 PNG，逐视角复核。通过预检不能证明手型、骨骼或视觉质量合格。建模和渲染需要另行完成，使用者还需确认所有必需的视角都已提交。

## 协议与复跑

[执行规则](docs/protocol.md) 描述完整目标，当前功能以 [快速上手](QUICKSTART.md) 为准。也可以单独使用[审图表](templates/review.md)和[虚构案例](examples/acceptance.md)。本版在 Linux 云端用合成素材完成了安装、命令行试跑和 41 项测试。Windows、Colab 环境尚未实测。建议在独立目录完成每次导出，避免在同一目录里并发编辑。

在装好依赖的项目根目录执行以下命令可以复跑测试。

```sh
python -m unittest discover -s tests -v
```

## 用到的开源工具

图像解码、像素处理和示例绘制使用 [Pillow](https://github.com/python-pillow/Pillow)。任务和回执由 Python 的 `sqlite3` 模块写入 [SQLite](https://www.sqlite.org/)。安装包使用 [setuptools](https://github.com/pypa/setuptools) 构建。

## License and feedback

The [Apache License 2.0](LICENSE) covers the original code, documentation and fictional examples in this repository. Bring your own art and tools. Keep working files, review packets, and credentials out of Git.

反馈问题时，请写明运行命令、预期效果和实际结果。建议用虚构素材复现，勿上传私人作品、回执码、数据库或账号信息。

