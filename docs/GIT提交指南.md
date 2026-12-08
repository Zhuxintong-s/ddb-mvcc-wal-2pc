# Git 提交指南（分工与提交记录互证）

> 课程模板要求“分工表与 git 提交记录一致；不一致时以提交记录为准”。当前仓库已初始化 Git，但**只有 AI 的基线提交和 AI 的整改提交**；三位成员必须用自己的身份补交本人复核/重写记录，不能把 AI 提交改写成自己的名字。

## 1. 当前状态

| 提交 | 作者 | 内容 |
|---|---|---|
| `09b354e` | AI 助手 (DeepSeek Harness) | 核查前基线：原始代码、evidence、文档；AI 辅助生成 |
| 后续 `fix(...)` | AI 助手 (DeepSeek Harness) | 2026-12-08 的 P0–P3 工程整改：两个正确性缺陷、WAL 损坏判定、E07 重复、`--only` 合并、E00 manifest、文档 |
| 待补 | 组员1/2/3 本人 | 本人复核、重写函数、新增破坏实验、答辩演练记录 |

查看：

```powershell
git log --oneline --decorate --all
git show --stat HEAD
```

## 2. 每人第一次提交前设置身份

在项目根目录执行（只影响本仓库）：

```powershell
git config user.name "你的真实姓名"
git config user.email "你的学号或学校邮箱"
```

不要使用 `--global`，避免影响其他课程仓库。

## 3. 按模块提交，一次只做一件事

| 人 | 主要文件 | 建议 commit message |
|---|---|---|
| 组员1 | `src/mvccdb/wal.py`、`src/mvccdb/recovery.py`、`experiments/e04*`–`e07*` | `review(wal): 重写 read_records 损坏判定并复跑 E04/E05` |
| 组员2 | `src/mvccdb/twopc.py`、`experiments/e08*`–`e10*` | `review(2pc): 复核参与者 COMMIT durable 顺序并复跑 E10` |
| 组员3 | `src/mvccdb/storage.py`、`experiments/e01*`–`e03*` | `review(mvcc): 重写可见性排序并补同键写用例` |
| 公共 | `tests/test_core.py`、`run.py` | `test: 新增本人设计的崩溃场景并接入 E00` |

示例：

```powershell
git status
git diff -- src/mvccdb/storage.py
git add src/mvccdb/storage.py tests/test_core.py
git commit -m "review(mvcc): 重写可见性排序并补同键写用例"
git log --oneline -3
```

## 4. 提交内容边界

**应该提交**：源码、实验脚本、测试、`docs/`、`README.md`、`AI_USAGE.md`、`requirements*.txt`、`evidence/`（最终全量运行后）。

**不要提交**：`.work/`、`__pycache__/`、临时脚本、个人草稿、最终报告的大二进制文件（按课程平台要求单独上传 PDF）。`.gitignore` 已覆盖前两类。

**注意**：`evidence/` 会随每次 `--demo` 变化。提交前先跑一次全量 `python run.py --demo`，再 `git add evidence`，避免把半量 `--only` 结果当成最终证据。

## 5. 与分工表对齐

`docs/分工表.md` 的负责人、实验编号、行数应与 `git log --stat` 能对上：

- 至少每人有 1 个只改自己模块的提交；
- 至少每人有 1 个新增/修改测试或实验的提交；
- 不要把三个人的改动合成一个“大提交”，否则无法核验分工。

## 6. 如果课程要求远程仓库

```powershell
git remote add origin <课程仓库地址>
git branch -M main
git push -u origin main
```

推送前确认没有把姓名/学号之外的个人信息、密钥或大文件带进去。若平台不允许 AI 作者提交，保留 AI 提交历史并在 `AI_USAGE.md` 说明，另开本人分支提交复核记录；不要 `rebase` 掉 AI 历史来伪装成纯手工。