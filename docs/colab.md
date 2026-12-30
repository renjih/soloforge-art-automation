# 在 Colab 运行公开示例

适合把图像处理留在云端的用户。这里演示一次性体验。所有示例素材都由程序绘制，不用上传自己的图，也不挂载 Drive。示例只需要 CPU。运行时分配和可用配额见 [Colab 常见问题](https://research.google.com/colaboratory/faq.html)。

这是可选的运行示例，尚未在 Colab 实机验证。使用已配置 [Google Colab CLI](https://github.com/googlecolab/google-colab-cli) 的 Linux 或 macOS 终端。下面的命令在新建的远程运行时拉取本项目，安装依赖和生成提灯图。每步确认成功后再继续。

```bash
SESSION="sfart-demo-$(date +%s)"
colab new -s "$SESSION"
```

```bash
colab exec -s "$SESSION" <<'PY'
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZipFile

root = Path(tempfile.mkdtemp())
src = root / "source"
out = root / "lantern"

def run(*args):
    subprocess.run(args, cwd=root, check=True)

run("git", "clone", "--depth", "1", "https://github.com/renjih/soloforge-art-automation.git", str(src))
run("git", "-C", str(src), "rev-parse", "HEAD")
run(sys.executable, "-m", "pip", "install", str(src))
run(sys.executable, "-m", "sfart", "demo", "--work", str(out))
with ZipFile("/content/sfart-lantern.zip", "x") as archive:
    for name in ("01_baseline_lantern.png", "02_bad_candidate_lantern.png",
                 "03_revised_lantern.png", "04_comparison.png", "demo_report.md",
                 "delivery/final_asset.png", "delivery/manifest.json"):
        archive.write(out / name, name)
print("Demo ready")
PY
```

确认输出 `Demo ready` 后取回演示图、报告和示例交付文件，并停止这个会话。若有同名 ZIP，请另选文件名。

```bash
colab download -s "$SESSION" /content/sfart-lantern.zip "./$SESSION.zip"
colab stop -s "$SESSION"
```

解压后先看 `04_comparison.png`，再对照 `demo_report.md` 查看误改和恢复的像素数。压缩包不含工作数据库或评审回执。

中途失败也请用 `colab stop -s "$SESSION"` 关闭本次会话。不要停止其他人的会话。运行时可能被回收，示例目录只放在临时盘。正式任务需在退出前另外保存工作区，尤其是未完成的评审。完整工作区仅供操作者保存。向外发送作品时只交付正式导出的成品和清单。

