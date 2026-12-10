# DeepSWE Verified

基于 [DeepSWE v1.1](https://deepswe.datacurve.ai/blog/deepswe-v1-1) 的 113 道题。每个题包包含题面、固定镜像、参考补丁和 Verified 测试。仓库使用 2026 年 12 月 7 日通过最终验收的题包版本。

## 本地运行

运行需要 Python 3、Docker 及 Linux amd64 镜像支持。每次使用一个新的输出目录，Docker 会拉取 `task.toml` 固定的镜像。测试容器禁用网络。

```bash
python3 tools/run.py mobly-grouped-test-barriers base --output /tmp/mobly-base
python3 tools/run.py mobly-grouped-test-barriers gold --output /tmp/mobly-gold
python3 tools/run.py mobly-grouped-test-barriers candidate --patch /path/to/model.patch --output /tmp/mobly-candidate
python3 -B -m unittest discover -s tools
```

`run.json` 和 `verifier/reward-details.json` 记录结果。`passed` 表示必测用例完整并通过，`candidate_failed` 表示候选未通过，`evaluation_error` 表示执行或报告异常。

## 验收与来源

[verification.json](verification.json) 记录逐题文件 SHA-256、固定镜像、原始代码和参考补丁的验收结果，以及各题八份历史候选的得分。候选按 11 月 2 日四次、11 月 15 日四次排列。GoReleaser 题目的验收使用了预热的离线 Go 模块缓存，验收清单记录了缓存 SHA-256。公开运行脚本依赖镜像本身的缓存。

原始任务、评测框架和许可证归属见 [PROVENANCE.md](PROVENANCE.md) 与 [LICENSE](LICENSE)。
