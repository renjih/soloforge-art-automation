# SoloForge Art Automation · 美术自动化

A public workflow specification for reviewing 2D concept art and 3D game assets. It covers independent visual review, selective rework, and handoff between AI coordinators.

**Status · Specification draft 0.1.** The review form and worked examples can be used manually. No automation runtime, model weights, or production assets are included.

## 修好一个地方，怎样确认其他地方没被改坏？

假设一盏游戏里的提灯需要加宽提手。新提手能握住了，但灯罩上的标记也消失了。整张图看起来更精致，这一版能交付吗？

这套流程要求分开记录两件事。提手是否达到了本轮目标，灯罩标记是否仍与已确认的设计一致。只有两项都有证据，才有依据决定保留哪些改动。

## 从一张图开始

1. 从[审图表](templates/review.md)复制一份工作记录。制作者写明本轮目标、允许改动的范围和必须保留的细节。
2. 选一张候选图，分别交给两位独立评审。第一位只看成图，第二位另看参考。两份判断收齐后，再处理下一张。
3. 按[执行规则](docs/protocol.md)决定放行、局部返工或补充证据。修订稿沿用同一镜位与展示尺寸，重新接受独立审查。
4. 用[验收案例](examples/acceptance.md)检查流程能否发现局部退步、避免重复出图，并在更换主控后继续未完成的工作。

## 设计原则

| 工作 | 由谁处理 |
| --- | --- |
| 文件检查、任务队列、固定渲染、版本比较、重试和归档 | 确定性程序 |
| 绘制、建模和视觉判断 | 按需调用相应创作工具或评审者 |
| 现有规则无法处理的美术取舍 | 可替换或关闭的主控 AI，必要时交给作者 |
| 最终是否采用作品 | 作者或指定的美术负责人 |

程序应能在没有主控 AI 值守的情况下推进常规任务。盲审者不继承制作历史。出图工具若会在内部连续生成多个版本且无法逐张交回，应明确标注这一限制。

## Public scope and license

The [Apache License 2.0](LICENSE) covers the original materials published in this repository. The examples are fictional. Private projects, production logs, credentials, and third-party assets are excluded.

Feedback is welcome. To report an edge case, describe the intended edit, the protected detail, and the decision you expected. Use a fictional example or material you have permission to share.
