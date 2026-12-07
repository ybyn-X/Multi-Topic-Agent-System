# 知识检查 CLI 的可执行规范

本规范适用于已实现的知识检查命令。默认快照位置为 `docs/architecture/knowledge-baseline.json`。实现见[检查脚本](../../scripts/check_knowledge.py)，回归测试见[测试文件](../../tests/test_check_knowledge.py)。

## 命令约定

- `check`：检查工作区与审核快照；通过退出码为 0，快照缺失或漂移为 1。
- `check --require-git`：还要求 Git 根目录、已提交快照及干净工作区。
- `record --note <审核说明>`：记录已经完成的审核，不能代替内容审核；缺少必需参数时退出码为 2。在包含 `main` 或 `origin/main` 的 Git 仓库中，会自动清理 `docs/architecture/documentation-reviews.json` 中 `base` 严格早于当前 `HEAD` 与 `main` 共同祖先的过期复核条目。
- `--root <路径>`：放在子命令之前，用于指定被检查的项目。

## 可执行示例

以下 `pycon` 代码块由[文档同步检查器](../../scripts/check_doc_sync.py)直接提取并执行，不复制成另外一份测试。`run_cli` 调用真实 CLI，并自动指定独立临时项目；`example_root` 指向该临时目录，初始仅有 README。示例不会更新真实项目的快照。

```pycon
>>> result = run_cli("--help")
>>> result.returncode
0
>>> "check" in result.stdout and "record" in result.stdout
True
>>> run_cli("record").returncode
2
>>> run_cli("check").returncode
1
>>> run_cli("record", "--note", "Reviewed the example README.").returncode
0
>>> run_cli("check").returncode
0
>>> _ = example_root.joinpath("README.md").write_text("Changed example.\n", encoding="utf-8")
>>> run_cli("check").returncode
1
>>> run_cli("check", "--require-git").returncode
1
```

这些断言验证参数约定、成功/失败退出码及文件变化后的真实行为。其他说明文字仍需要审核，未被断言覆盖的内容不应宣称已由程序验证。

[返回产品规范索引](README.md)
