# 湿实验记录交接与复核

同一套 Schema，两个可单独安装的技能。供方负责给出可核实的原件和记录范围，收件团队按完整交件独立核查。两端都不自动领取、投递或标记验收。

没有正式编号、供方名称或登记表时，供方先整理，按临时编号交件。接收方在[收件时补录](references/intake.md#补录管理信息)，不向供方重复索取管理资料。

| 使用方 | 技能 | 产物 |
|---|---|---|
| 供方 | [wetlab-record-handoff](https://github.com/MedgeAI/wetlab-record-handoff) | Schema 1.0 单例 ZIP 与包外 `handoff.json`。缺正文时先建工作稿 |
| 收件团队 | [wetlab-record-audit](SKILL.md) | 同号及同源索引、各单待审底稿、同版复算和回执分流 |

## 分发

给供方转发[微信消息与提示词](https://github.com/MedgeAI/wetlab-record-handoff/blob/main/handoff.txt)或[最新版供方 ZIP](https://github.com/MedgeAI/wetlab-record-handoff/releases/latest/download/wetlab-record-handoff.zip)。两仓库均公开，实验原件、工作稿和回执不得提交到仓库。

供方仓库的[同步任务](https://github.com/MedgeAI/wetlab-record-handoff/actions/workflows/sync.yml)计划每小时第 17、47 分钟读取本仓库 main 分支的[供方目录](skills/wetlab-record-handoff)。只同步清单内的文件，不复制本仓库历史。内容未变时复用已有版本。临时需要发布时，可在供方仓库的 Actions 页面手动运行同步。清单或共享源不匹配时先检查构建与同步日志。

用 Python 3.9 或更高版本在仓库根目录运行。指定新的仓库外目录。

~~~sh
python tools/build_skills.py --out "../交付"
~~~

输出两个同名目录与两个 ZIP。将所需目录放进技能目录，或将相应 ZIP 发给使用者解压安装。只给供方分发 `wetlab-record-handoff.zip`。内部包也含标准化能力，能独立处理散件。仓库根目录原有 CLI 路径保持可用。

- 供方用 `scripts/start.py` 逐份整理，再用 `scripts/finish.py pack` 把本批获准交接的原件、成品与待补稿封装为 `交接.zip`。接收方解压后先用 `scripts/finish.py restore` 验证并恢复原文件。[交接说明](references/schema.md)
- 收件方用 `scripts/intake.py` 读一个或多个单例包，各自放在同版清单旁。可选 `--compare-pages` 需要 PyMuPDF。[收件初查](references/intake.md)
- 预警只影响核查顺序。每份送审包由未制稿的复核人从原件出发独立裁决。[严检与反馈](references/strict-qc.md)

## 维护

主分支提交和拉取请求会运行[交接回归测试](.github/workflows/handoff.yml)。供方分发任务只发布已通过该版本测试的更新。失败时保留上一个可下载版本。

供方目录自包含，共享代码与规则以根目录为准。修改共享源文件时运行 `python tools/build_skills.py --sync` 更新副本。未同步时常规打包会报错。运行 `python -B -m unittest discover -s tests` 验证两份技能的独立安装和交接。仓库只使用合成测试，真实记录、工作底稿和回执留在本地。
