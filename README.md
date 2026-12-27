# DeepSWE Verified

DeepSWE Verified 收录了 113 道经过复核的 DeepSWE v1.1 任务。每个题包位于 [`tasks/<task-id>/`](tasks/)，包含题面、固定镜像配置、参考补丁和 Verified 测试。此版本于 2026 年 12 月 7 日完成最终验收。[DeepSWE v1.1 发布说明](https://deepswe.datacurve.ai/blog/deepswe-v1-1)

## 我们做了什么

- **Agent review**。逐题对照官方题面、参考解、测试和两批历史轨迹，检查题意是否清楚、测试是否覆盖要求、评分是否正确。对有证据支持的问题做最小修订，再用固定镜像复跑原始代码（Base）、参考补丁（Gold）和八份历史候选补丁。
- **公开 issue 核查**。对照 DeepSWE 的公开 GitHub issue、相关源码和评测日志，核实问题在 v1.1 中的实际表现。代表性例子包括测试名匹配导致误判，以及测试进程崩溃后仍被判通过。[公开 issue 列表](https://github.com/datacurve-ai/deep-swe/issues) · [Obsidian #75](https://github.com/datacurve-ai/deep-swe/issues/75) · [Vulture #122](https://github.com/datacurve-ai/deep-swe/issues/122) · [Vitest #107](https://github.com/datacurve-ai/deep-swe/issues/107)
- **SWE Evolve**。 一种利用agent patch来反向修正FN/FP问题的方法，只针对于verifier。

## 本地运行

运行需要 Python 3、Docker 及 Linux amd64 镜像支持。以下命令从仓库根目录运行。每次使用一个新的输出目录，Docker 会使用该题 `task.toml` 固定的镜像。测试容器禁用网络。

```bash
python3 tools/run.py mobly-grouped-test-barriers base --output /tmp/mobly-base
python3 tools/run.py mobly-grouped-test-barriers gold --output /tmp/mobly-gold
python3 tools/run.py mobly-grouped-test-barriers candidate --patch /path/to/model.patch --output /tmp/mobly-candidate
python3 -B -m unittest discover -s tools
```

`run.json` 和 `verifier/reward-details.json` 记录结果。`passed` 表示必测用例完整并通过，`candidate_failed` 表示候选未通过，`evaluation_error` 表示执行或报告异常。

## 验收与来源

[verification.json](verification.json) 记录逐题文件 SHA-256、固定镜像、原始代码和参考补丁的验收结果，以及各题八份历史候选的得分。文件路径相对于各自的题包目录。候选按 11 月 2 日四次、11 月 15 日四次排列。GoReleaser 题目的验收使用了预热的离线 Go 模块缓存，验收清单记录了缓存 SHA-256。公开运行脚本依赖镜像本身的缓存。

原始任务、评测框架和许可证归属见 [PROVENANCE.md](PROVENANCE.md) 与 [LICENSE](LICENSE)。
