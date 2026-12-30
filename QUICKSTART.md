# SoloForge Art Automation 0.1.0 快速上手（Quick Start）

> **English Quick Entry**
>
> SoloForge Art Automation (`sfart`) is an offline, zero-server, Python 3.11+ CLI (stdlib + Pillow only) for solo developers to manage 2D local-edit art review, pixel-exact RGBA protected-region recovery, dual blind review material separation, replayable offline generation handoff, and a **limited read-only GLB precheck** + multi-view rendered PNG blind review.
>
> ```bash
> # Run directly from repository root (requires Python 3.11+ and Pillow; --work must be a new or empty directory):
> python -m sfart demo --work ./demo_run_1
>
> # Or install editable and use the `sfart` entry point:
> pip install -e .
> sfart --version
> sfart --help
> ```
>
> **Important Boundaries**:
> - Blind review guarantees **material separation only** (`material_separation_only`) and does **not** verify reviewer identity. Review report JSON is parsed strictly (duplicate keys, conflicting verdicts, and non-standard JSON constants are rejected).
> - Only `sfart demo` uses scripted simulated opinions; production commands **never** auto-vote, explicit `--confirm` is required for sign-off, and demo-simulated 2D sign-offs cannot be used as real 3D concept inputs.
> - Input PNGs must be **static single-frame 8-bit (or lower) PNGs** with valid chunk framing, CRC32 checksums (every chunk including `IHDR`/`IDAT`/`IEND`), and full pixel decode; all 16-bit PNGs, corrupted-CRC PNGs, and animated/non-PNG formats are rejected before RGBA conversion.
> - All multi-file directory outputs (`demo --work`, `review export --out`, `model render-export --out`, `deliver --out`) exclusively claim/lock the target directory, verify emptiness through completion, reject symlinks and non-empty directories, and never overwrite or silently delete existing/external files.
> - `sfart model inspect` is a **limited read-only precheck** for self-contained uncompressed GLB files (not full glTF 2.0 specification validation). It checks container framing, strict JSON, self-containment, `POSITION`/accessor alignment, `POSITION` `min`/`max` vs actual finite float vertices, texture `source`/`sampler` and material texture index links, acyclic node trees, active scene mesh instances, and embedded PNG chunk/CRC + PNG/JPEG pixel decoding. Unsupported features (`sparse` accessors, compression extensions, KTX2/WebP/APNG) return `structure_status: "unsupported"` with a non-zero exit code and cannot be registered. Structural readability **never** certifies hands, anatomy, or art approval.

---

## 1. 环境要求与安装

- **Python**: 3.11 及以上
- **唯一第三方依赖**: `Pillow >= 10.0.0`（其余全部使用 Python 标准库与内置 `sqlite3`）
- **输入图像限制**: 所有基准图、参考图、候选图、生成原件与 3D 渲染视角图均须为**静态单帧 8 位（或更低位深）PNG**；在 Pillow 转换 RGBA 前会直接校验原始 PNG 块结构、每个分块的 CRC32（含 `IHDR`/`PLTE`/`IDAT`/`IEND` 及辅助块，翻转任意一位都会拒收）、尾部无多余字节，并确保图像实际完成解码；明确拒绝**所有 16 位 PNG**（含 16 位灰度、灰度+透明、RGB、RGBA，防止不同原值折叠为同一 8 位值），以及 APNG、GIF、WebP、JPEG 等动画或非静态 PNG 格式。
- **无服务端 / 无界面 / 无常驻进程 / 无付费接口**

```bash
# 方式 A：直接从仓库根目录运行（无需安装）
python -m sfart --version

# 方式 B：以可编辑方式安装到本地虚拟环境
pip install -e .
sfart --version

# 方式 C：完全离线安装到独立临时虚拟环境（需系统/环境中已有 setuptools 与 Pillow）
python -m venv --system-site-packages /tmp/sfart-venv
/tmp/sfart-venv/bin/pip install --no-build-isolation --no-deps --no-index .
# 可从源码目录外直接运行
/tmp/sfart-venv/bin/sfart --version
```

> **`--json` 参数位置说明**：所有命令均支持 `--json` 输出机器可读 JSON。推荐写在子命令末尾（如 `python -m sfart model inspect ./asset.glb --json`、`python -m sfart status --workspace ./my_art_ws --json`），同时 CLI 也兼容写在主命令或命令组之前（如 `python -m sfart --json status --workspace ./my_art_ws`）。

---

## 2. 无密钥离线体验（虚构灯笼 Demo）

只需一条命令即可离线复现虚构灯笼的完整闭环（程序用 Pillow 现场绘制小图，不联网、不需要任何密钥）。`--work` **必须是尚不存在的新目录或完全空的目录**：

```bash
python -m sfart demo --work ./sfart_demo_run_1
```

演示会自动走完真实状态机与 SQLite 事务：
1. 生成虚构灯笼基准图 `01_baseline_lantern.png`（小提手 + 灯罩中央深红菱形徽记）；
2. 生成第 1 轮坏稿 `02_bad_candidate_lantern.png`（放大了矩形内提手，但误删了矩形外灯罩徽记）；
3. 导出第 1 轮 A/B 匿名盲审包 `packets_round_1/`，录入**演示模拟意见**，裁决退回（并检出保护区越界改动 > 0 像素）；
4. 用 `restore` 从基准逐像素还原矩形外保护区，保留放大的提手，输出全新文件 `03_revised_lantern.png`（越界改动 = 0 像素）；
5. 登记第 2 轮修订稿（第 1 轮回执码自动失效），重新导出 `packets_round_2/`，录入**演示模拟复审**并通过；
6. 演示模拟签收，重验原件后导出干净交付包 `delivery/`，并生成四联前后对比图 `04_comparison.png` 与简洁报告 `demo_report.md`。

> **模拟意见声明**：`demo` 中的双审意见与签收均由演示脚本模拟，仅用于离线体验。**正式流程命令绝不自动投票**，必须由评审人和作者明确提交。
>
> **目录安全与防竞写保证**：`demo`（以及 `deliver`、`review export`、`model render-export`）在运行期间对目标目录持有独占目录锁，验证目录非符号链接且始终为空直到完成，**绝不递归删除、覆盖或复用任何非空目录**（即便目录里是上次演示产物或含任意标记文件），并发写入同一空目录时至多一个进程成功。如需再次体验，请改用新的目录，例如：
> ```bash
> python -m sfart demo --work ./sfart_demo_run_2
> ```

---

## 3. 用自己的静态 PNG 逐步操作（完整 2D 闭环）

你可以继续使用任何熟悉的画师、绘图软件或生图工具，只需把产出的**静态单帧 PNG**交给 `sfart` 管理版本、盲审、保护区校验和交付。以下示例可按顺序直接复制执行（工作区为 `./my_art_ws`）。

### 第 1 步：新建任务

指定目标、可选基准图、可编辑矩形（`x,y,w,h`）、明确返工上限（`--max-reworks`），并至少提供一份参考图（`--reference`）或一条确认的中性要求（`--requirement`）供 B 席使用：

```bash
python -m sfart task create \
  --workspace ./my_art_ws \
  --task-id lantern-task \
  --goal "放大灯笼顶部铜提手，保持灯罩徽记与主体不变" \
  --baseline ./baseline.png \
  --edit-rect 64,8,128,64 \
  --reference ./baseline.png \
  --requirement "顶部提手需明显加宽加粗，轮廓清晰" \
  --requirement "灯罩徽记与灯身细节需保持原样" \
  --max-reworks 3
```

### 第 2 步：登记第 1 轮候选图（按内容哈希绑定，单任务同时仅一张）

```bash
python -m sfart candidate register \
  --workspace ./my_art_ws \
  --task lantern-task \
  --image ./candidate_v1.png
```

- 非静态 PNG（如动画 APNG/GIF/WebP/JPEG）、任意 16 位 PNG 或与基准尺寸不符会**立即拒绝**。
- `--edit-rect` 若显式传入空字符串（`--edit-rect ""`）会直接报错，不会被静默当成未配置。
- 相同像素内容即使改文件名也不能冒充新轮次；所有登记图像均按同一份已校验字节原子写入工作区 `blobs/`，若源文件在校验与入库间发生改变则拒绝并回滚。
- 若存在越界改动（矩形外 RGBA 任意通道变动 > 0 像素），会明确报告变动像素数，且后续**严格禁止签收与交付**。

### 第 3 步：导出 A/B 两个匿名盲审包（仅宣称材料分离）

```bash
python -m sfart review export \
  --workspace ./my_art_ws \
  --task lantern-task \
  --out ./round1_packets
```

导出目录结构（`--out` 须为新目录或空目录；盲审仅提供**材料分离**，**不声称能验证评审人身份**）：
- `round1_packets/seat_a/`：仅含**去元数据**的匿名图 `subject.png`、中性问题 `packet.json`、`response_template.json`、`REVIEW_INSTRUCTIONS.md`（不含目标文案、参考图、中性要求、B 席信息或本机绝对路径）。
- `round1_packets/seat_b/`：含**去元数据**的 `subject.png`、去元数据匿名参考图 `reference_01.png`、中性要求、独立随机回执码与 `response_template.json`。
- 导出席位目录与各文件摘要仅记录在**本机私有 SQLite** 中（绝不写入公开包、报告或错误信息）；提交回执时会自动复验原 `packet.json` 内容、`subject.png` 与 B 席全部 `reference_*.png` 是否缺失或被篡改。

### 第 4 步：分别回收 A/B 独立报告

两位评审分别复制并填写各自的 `response_template.json`（字段格式参考 `examples/review_a_example.json` 和 `examples/review_b_example.json`），填写字符串类型的 `verdict`（`approve` / `reject` / `uncertain`）、字符串列表 `evidence`（具体视觉观察）、字符串 `summary` 与可选字符串列表 `issues`、`reviewer_label`。使用 `--report` 提交模板 JSON 时**必须显式保留正确 `scope` 与非空 `subject_rgba_sha256`**（缺失、`null` 或空串均拒绝；直接命令行参数可沿用原规则），且**切勿修改** `seat`、`receipt_code`、`packet_sha256` 或导出的原包文件：

```bash
python -m sfart review submit --workspace ./my_art_ws --report ./seat_a_r1.json
python -m sfart review submit --workspace ./my_art_ws --report ./seat_b_r1.json
```

- 只收到一份报告时可随时退出或重启，后续运行 `status` / `next` 接续提交另一份即可。
- `--report` 使用严格 JSON 解析：任何重复键（如相互冲突的重复 `verdict`、嵌套重复键）或非标准 JSON 常量（`NaN`/`Infinity`）都会直接拒绝，杜绝“后一个覆盖前一个”。
- 相同回执原样重放幂等成功；过期、串席（A 码填 B 席）、篡改哈希、导出的原包文件缺失/篡改、字段类型畸形或重复改判冲突均会直接报错拒绝。
- 若某一席的包丢失、被改动或需补发，可对新空目录运行 `review export --reissue`：**只替换未提交席位并作废该席旧回执**；已提交席位的票永久有效且保留回执幂等，不会重新导出或改动；两席均已提交时直接拒绝重发。

### 第 5 步：第 1 轮裁决

```bash
python -m sfart review adjudicate --workspace ./my_art_ws --task lantern-task
```

裁决规则（绝不静默通过）：
- 保护区越界改动 > 0 像素：**直接硬退回 (`rejected`)**，即使双席都选 `approve` 或无证据也不得通过。
- 双席均 `reject` **且双方均有有效视觉证据**：**退回 (`rejected`)**；若双席均 `reject` 但缺少有效证据（包括空列表、`ok`/`LGTM`/`通过` 等占位词，或“没有证据”“没有任何证据”“No evidence provided.”一类明确否认），则进入 **待核 (`needs_human_check`)**。
- 意见分歧（一过一拒）、任一席 `uncertain`，或任一席缺少实质证据：进入 **待核 (`needs_human_check`)**，禁止直接签收。
- 双席均 `approve`、证据充分且保护区越界 = 0：**待作者签收 (`approved_for_signoff`)**（此时可直接跳到第 8 步签收交付）。
- 若停在 `needs_human_check` 并经人工审核决定退回返工：
  ```bash
  python -m sfart review resolve-hold \
    --workspace ./my_art_ws \
    --task lantern-task \
    --decision reject \
    --reason "人工核查确认需退回重修"
  ```
  已记录的人工退回不可通过重复执行 `review adjudicate` 覆盖。

### 第 6 步（按需）：若保护区越界，局部恢复并完成第 2 轮复审

如果第 1 轮因保护区越界被退回，先还原矩形外像素到**工作区外的全新 `.png` 文件**（`restore` 绝不覆盖已有文件、软链接、工作区数据库、blobs 或原件），再登记第 2 轮并重新完成双审：

```bash
# 1. 从已校验基准还原 edit_rect 外全部 RGBA 像素，写入全新 .png 文件
python -m sfart restore \
  --workspace ./my_art_ws \
  --task lantern-task \
  --output ./candidate_v2_restored.png

# 2. 登记第 2 轮修订稿（第 1 轮回执码自动失效）
python -m sfart candidate register \
  --workspace ./my_art_ws \
  --task lantern-task \
  --image ./candidate_v2_restored.png

# 3. 导出第 2 轮匿名包至新空目录，回收两份新报告并裁决
python -m sfart review export \
  --workspace ./my_art_ws \
  --task lantern-task \
  --out ./round2_packets

python -m sfart review submit --workspace ./my_art_ws --report ./seat_a_r2.json
python -m sfart review submit --workspace ./my_art_ws --report ./seat_b_r2.json
python -m sfart review adjudicate --workspace ./my_art_ws --task lantern-task
```

### 第 7 步：随时查看进度和下一步

```bash
python -m sfart status --workspace ./my_art_ws --task lantern-task --json
python -m sfart next --workspace ./my_art_ws --task lantern-task --json
```

> `next` 输出的 `command` 会自动附带经过 shell 正确引用的 `--workspace` 参数（支持含空格的工作区路径），可直接执行或补全占位参数后执行。

### 第 8 步：作者明确签收并导出干净交付包

当当前轮次裁决为 `approved_for_signoff` 后，作者显式确认签收并导出干净交付包：

```bash
python -m sfart signoff \
  --workspace ./my_art_ws \
  --task lantern-task \
  --signer author \
  --confirm \
  --note "双审与保护区均已复核无误"

python -m sfart deliver \
  --workspace ./my_art_ws \
  --task lantern-task \
  --out ./final_delivery
```

签收与交付前会自动从磁盘重验存储原件（候选图、基准图与 **B 席全部参考图**的文件及 RGBA 哈希）、尺寸、保护区 0 越界与双审记录。`./final_delivery/` 内**只包含两个文件**：
- `final_asset.png`：去元数据且 RGBA 像素与签收稿完全一致的终稿；
- `manifest.json`：去敏清单（不含回执码、内部评语、工作区路径或本机绝对路径；若任务未配置基准图或 `--edit-rect` 保护区，清单记录 `checked: false`、`status: "not_checked"`、`outside_changed_pixels: null`，绝不将未比较误显示为 `0` 像素）。

---

## 4. 可重放生成交接（离线手工导入，不接付费接口）

如果你把任务交给外部画师或本地/任意生图工具，可用 `gen request` -> `gen receipt` -> `candidate register --from-gen-key` 严格管住授权配额与幂等重放。下面新建一个独立任务 `lantern-gen-task` 演示完整顺序（可从头直接复制执行）：

```bash
# 1. 新建任务并显式指定生成授权上限 --max-generations
python -m sfart task create \
  --workspace ./my_art_ws \
  --task-id lantern-gen-task \
  --goal "生成顶部铜提手修图稿" \
  --baseline ./baseline.png \
  --edit-rect 64,8,128,64 \
  --requirement "顶部提手清晰加粗，灯罩主体保持不变" \
  --max-reworks 2 \
  --max-generations 2

# 2. 申请授权票据（状态进入 authorized，占 1 次配额）
#    同任务同键同输入重复执行幂等返回，绝不重复扣额；同键改输入直接拒绝
python -m sfart gen request \
  --workspace ./my_art_ws \
  --task lantern-gen-task \
  --key run-r1 \
  --prompt "Enlarge brass lantern handle inside top area" \
  --input-file ./baseline.png \
  --tool-hint manual-external

# 3a.（可选）若外部工具中断、回执不明或暂未拿到原图，记录 uncertain -> 进入 awaiting_artifact（等待原件）
python -m sfart gen receipt \
  --workspace ./my_art_ws \
  --task lantern-gen-task \
  --key run-r1 \
  --status uncertain \
  --note "导出中断，正在找回原图"

# 3b. 拿到实际静态 PNG 原件后提交交付回执 -> 验证并进入 received_verified
#    （若外部生成明确彻底失败且无产物，则改为：--status failed --note "失败原因"）
python -m sfart gen receipt \
  --workspace ./my_art_ws \
  --task lantern-gen-task \
  --key run-r1 \
  --status delivered \
  --artifact ./generated_v1.png

# 4. 用已核验的生成结果登记为候选图，随后按第 3 节执行盲审与签收
python -m sfart candidate register \
  --workspace ./my_art_ws \
  --task lantern-gen-task \
  --from-gen-key run-r1

# 5. 随时查看生成配额与回执清单
python -m sfart gen list --workspace ./my_art_ws --task lantern-gen-task --json
```

关键闸门与防重复计费规则：
- **同任务同键同输入优先幂等**：重放相同 `gen request` 永远返回原记录，`budget_charged: false`，不重复占额；重放完全相同的 `gen receipt`（图片字节、`--external-ref`、`--note` 完全一致）保持幂等，但**即使图片字节相同，变更 `--external-ref` 也会以 `receipt_conflict` 拒绝冲突**。
- **未结案生成阻止新键与绕过注册**：只要存在 `authorized` 或 `awaiting_artifact` 状态的生成记录，既**禁止使用新键再次申请占额**，也**禁止绕过回执直接 `candidate register --image` 提交候选**；必须先通过 `gen receipt` 明确落定为 `received_verified` 或 `failed` 才能继续。
- **超限或在审停止**：超过 `--max-generations` 授权上限，或当前任务已有活跃候选在审时，拒绝新申请。

---

## 5. 3D GLB 有限只读预检与多视角渲染 PNG 双审

> **严格边界（非全规范校验）**：`sfart model inspect` 仅作**有限只读预检**，覆盖 GLB 2.0 容器头/分块长度与对齐、严格 JSON 解析（拒绝重复键与非标准常量）、自包含性（禁止外部 URI）、未压缩且非 `sparse` 的 `POSITION`/`indices`/accessor 地址对齐与缓冲边界、`POSITION` `min`/`max` 声明与实际有限浮点顶点边界核对、纹理 `source`/`sampler` 与材质贴图索引关联（不能缺图）、节点树无环、默认活动场景中存在有效活动网格实例，以及内嵌 PNG 块结构/CRC32 与 PNG/JPEG 实际像素解码检查。它**不是**完整的 glTF 2.0 规范校验器；遇到未支持的 `sparse` 访问器、压缩/量化扩展（如 Draco、Meshopt、KTX2、WebP 等）会明确返回 `structure_status: "unsupported"` 与非零退出码，并禁止 `model register` 登记。**文件可读绝不代表手部、比例、贴图或美术合格。**

### 只读预检任意 GLB 文件（无需任务）

```bash
python -m sfart model inspect ./asset.glb --json
```

### 经 2D 原画签收后登记模型并逐视角双审

以下命令承接第 3 节中已签收的 `lantern-task`，可按顺序直接复制执行：

```bash
# 1. 仅在 2D 任务经真实双审并显式 signoff/delivered 后允许登记自包含未压缩 GLB
#    （demo 模拟签收不可作为真实 3D 输入；登记与签收前均会重验 2D 原画、基准图与 B 席参考图）
python -m sfart model register \
  --workspace ./my_art_ws \
  --task lantern-task \
  --glb ./lantern.glb \
  --model-id mdl-lantern

# 2. 可先导入多个不同视角的实际渲染静态 PNG（拒绝动画格式，也拒绝同一张图换视角名混用）
python -m sfart model render-add \
  --workspace ./my_art_ws \
  --task lantern-task \
  --model-id mdl-lantern \
  --view front \
  --image ./render_front.png

python -m sfart model render-add \
  --workspace ./my_art_ws \
  --task lantern-task \
  --model-id mdl-lantern \
  --view closeup_hands \
  --image ./render_hands.png

# 3. 同一时间每个模型只派出一张待审图：先完成 front 视角导包、双审与裁决
#    （在 front 裁决完成前，禁止给 closeup_hands 导包）
#    注意：3D 渲染包的 response_template.json 中 "scope" 为 "3d_render"
python -m sfart model render-export \
  --workspace ./my_art_ws \
  --task lantern-task \
  --model-id mdl-lantern \
  --view front \
  --out ./render_front_packets

python -m sfart model render-submit --workspace ./my_art_ws --report ./render_front_a.json
python -m sfart model render-submit --workspace ./my_art_ws --report ./render_front_b.json

python -m sfart model render-adjudicate \
  --workspace ./my_art_ws \
  --task lantern-task \
  --model-id mdl-lantern \
  --view front

# 4. front 裁决完成后，再派出并裁决下一个视角 closeup_hands
python -m sfart model render-export \
  --workspace ./my_art_ws \
  --task lantern-task \
  --model-id mdl-lantern \
  --view closeup_hands \
  --out ./render_hands_packets

python -m sfart model render-submit --workspace ./my_art_ws --report ./render_hands_a.json
python -m sfart model render-submit --workspace ./my_art_ws --report ./render_hands_b.json

python -m sfart model render-adjudicate \
  --workspace ./my_art_ws \
  --task lantern-task \
  --model-id mdl-lantern \
  --view closeup_hands

# 5. 所有已登记视角均双审通过后，明确确认并知悉未核验项方可签收
#    签收前会自动重验 2D 原画、GLB 模型与全部渲染图；一旦 signed_off 即永久不可变
python -m sfart model signoff \
  --workspace ./my_art_ws \
  --task lantern-task \
  --model-id mdl-lantern \
  --signer author \
  --confirm \
  --ack-unverified

# 6. 查看模型摘要、视角评审状态与未核验项清单
python -m sfart model status \
  --workspace ./my_art_ws \
  --task lantern-task \
  --model-id mdl-lantern \
  --json
```

---

## 6. 故障恢复与常见问题

| 现象 / 错误码 | 原因 | 恢复做法 |
| --- | --- | --- |
| `demo_dir_not_empty` / `demo_dir_busy` / `demo_work_is_symlink` | `demo --work` 指向非空目录、符号链接，或另一进程正并发占用同一目录 | `demo` 绝不删改非空目录或跟随符号链接，换用新的独立空目录重试 |
| `output_dir_not_empty` / `output_dir_busy` / `output_is_symlink` | `deliver` / `review export` / `model render-export` 的 `--out` 非空、为符号链接，或正被另一进程并发写入 | 换用新的独立空目录重新运行；失败方不会覆盖已有文件，原任务状态完好可重试 |
| `output_file_exists` / `output_is_symlink` / `output_inside_workspace` | `restore --output` 指向了已有文件、软链接、非 `.png` 或工作区内部路径 | 改为工作区外尚不存在的全新 `.png` 文件路径 |
| `duplicate_json_key` / `invalid_report_json` | `--report` JSON 含重复键（如相互冲突的 `verdict`）、`NaN`/`Infinity` 或语法/编码损坏 | 清理报告中的重复键并保持标准 UTF-8 JSON 对象后重新提交 |
| `signoff_confirmation_required` | 执行 `signoff` 或 `model signoff` 时漏写 `--confirm` | 确认核验无误后显式加上 `--confirm` 重新执行 |
| 只收到 A 席报告就中断 / 重启 | SQLite 事务已持久化已收报告 | 运行 `sfart status --task <id>` 确认缺席方，继续 `sfart review submit` 提交另一席即可 |
| `expired_receipt` | 用了上一轮候选或已被 `--reissue` 作废的未提交席旧回执码 | 使用当前最新导出目录中对应席位的 `response_template.json` |
| `all_seats_already_submitted` | 两席均已提交后又尝试 `--reissue` | 已提交的票永久有效，直接运行 `adjudicate` 或登记修订后的新图开新轮 |
| `seat_mismatch` / `packet_tampered` / `missing_scope` / `missing_subject_rgba_sha256` / `invalid_subject_rgba_sha256` | 串席提交、篡改哈希、`--report` 模板缺失/置空 `scope` 或 `subject_rgba_sha256`，或字段类型畸形 | 核对席位与 `response_template.json` 的原始字符串字段（保留 `scope` 与 `subject_rgba_sha256`），修正后重提 |
| `exported_packet_missing` / `exported_packet_tampered` | 本地 SQLite 记录的导出席位目录内 `packet.json`、`subject.png` 或 B 席 `reference_*.png` 缺失或被篡改 | 本席投票已拒绝；对新空目录运行 `--reissue` 仅补发未提交席位（不动已提交的另一席） |
| `duplicate_conflict` | 同一回执码已录过不同结论或不同证据 | 不可就地改票，也不能用 `--reissue` 洗掉已提交席位；如需重评，登记修订后的新图开新轮 |
| `human_hold_already_resolved` | `resolve-hold` 人工退回后又重复执行 `review adjudicate` | 人工退回记录不可覆盖，请直接准备修订图登记下一轮 |
| `protected_region_violation` | 矩形外有 RGBA 像素变化（含仅透明通道变化） | 运行 `sfart restore --task <id> --output ./restored_new.png` 恢复保护区并重新登记双审 |
| `invalid_png_file` / `corrupted_png` | PNG 数据块损坏、CRC32 校验失败（如 `IDAT` CRC 翻转）、缺少 `IDAT`/`IEND`、尾部有附加数据或像素解码失败 | 从源绘图/渲染软件重新无损导出静态 PNG 后再提交 |
| `unsupported_png_bit_depth` | 输入了 16 位 PNG（含 16 位灰度、灰度+透明、RGB、RGBA）或其他不支持位深 | 在绘图或导出工具中转为 8 位（或更低）静态单帧 PNG 后重新提交 |
| `animated_png_unsupported` / `animated_image_unsupported` | 输入了 APNG、GIF 或其他动画/多帧格式 | 在绘图或渲染软件中导出静态单帧 PNG 后重新提交 |
| `invalid_edit_rect` | `--edit-rect` 传入空字符串或非四整数 `x,y,w,h` | 传入有效四整数矩形，或在无需保护区时省略 `--edit-rect` |
| `source_file_changed` | 图像源文件在校验与入库之间发生内容变化 | 确保文件写入完成后再提交，重新执行对应登记命令 |
| `dimension_mismatch` | 候选图与基准图宽高不一致 | 在绘图工具中对齐到基准图的准确像素尺寸后再登记 |
| `pending_generation_authorized` / `awaiting_unresolved_receipt` / `open_generation_receipt_pending` / `receipt_conflict` | 存在未结案生成票据，或对同键提交了冲突产物 / 变更了 `--external-ref` | 先结案未完成票据，或保持原样重试；如需新生成请更换新 `--key` |
| `demo_signoff_cannot_gate_real_3d` | 尝试把 `demo` 模拟签收的 2D 任务作为真实 3D 模型前置输入 | 新建真实 2D 任务并完成真实双审与作者显式签收后再登记 3D 模型 |
| `another_render_in_review` | 同一 3D 模型已有另一视角尚未裁决就尝试给第二张导包 | 先完成当前在审视角的 `render-submit` 与 `render-adjudicate`，再导出下一视角 |
| `duplicate_render_across_views` | 把同一张像素图换视角名重复导入同一 3D 模型 | 为每个视角提供实际渲染出的不同视角 PNG |
| `model_already_signed_off` | 对已 `signed_off` 的 3D 模型再次执行导入、导包或裁决 | 已签收模型不可变；如需修改请登记新的模型 ID |
| `glb_unsupported` / `structure_status: "unsupported"` | GLB 使用了 `sparse` 访问器、Draco/Meshopt 压缩、KTX2/WebP 纹理等超出有限预检范围的特性 | 在 DCC/导出工具中导出未压缩、非 sparse、内嵌 PNG/JPEG 的自包含 GLB 2.0 后再预检与登记 |
| `stored_blob_missing` / `stored_blob_tampered` / `reference_rgba_tampered` | 签收、交付或 3D 复用前重验发现工作区 `blobs/` 内原画、基准图、B 席参考图、模型或渲染副本缺失/损坏 | 禁止交付/签收；排查磁盘损坏或重建任务并重新完成双审签收 |

---

## 7. 已知边界

- 盲审机制仅保证**材料分离**（去元数据、匿名命名、分包独立回执码与本地原包哈希复验），**不声称能验证评审人真实身份**，也不对评审人线下沟通或环境作强隔离宣称。
- 工具为纯本地离线命令行，不内置图形界面、HTTP 服务、后台守护进程或任何 AI/付费接口。
- 仅接受静态单帧 8 位（或更低）PNG 输入，所有入口均校验 PNG 数据块结构与每块 CRC32 并强制完成像素解码；损坏分块/无效 CRC、所有 16 位 PNG（含 16 位灰度和 RGB）与动画格式（APNG/GIF/WebP 等）均在转 RGBA 前被显式拒绝。
- 多文件目录出口（`demo`、`deliver`、`review export`、`model render-export`）通过独占目录锁（POSIX `O_DIRECTORY | O_NOFOLLOW` + `flock` 配合 `O_CREAT | O_EXCL | O_NOFOLLOW` 文件写入，非 POSIX 平台采用独占锁文件回退）防止双进程竞写同一空目录；若同一空目录同时收到两个请求，至多一个成功，失败方不覆盖文件且可重试。在不支持 `flock` 或跨网络文件系统（如部分无锁挂载）场景下，仍建议为每次任务/导出使用独立目录名。
- 3D 模块不做离线实时渲染，也不声称完整的 glTF 2.0 全规范校验；仅提供有限只读自包含未压缩 GLB 预检（覆盖容器、严格 JSON、自包含性、`POSITION`/accessor 对齐、`POSITION` `min`/`max` 与实际有限顶点边界核对、纹理 `source`/`sampler` 与材质贴图索引关联、节点无环、活动场景网格实例、内嵌 PNG CRC/分块及 PNG/JPEG 像素解码，明确将 `sparse`/压缩扩展等判为 `unsupported` 非零拒绝登记）、摘要登记与外部渲染 PNG 的逐张串行双审流程，并在输出与签收中显式列出未核验项（如手部解剖、实时光影、绑定权重变形、UV 拉伸等）。
