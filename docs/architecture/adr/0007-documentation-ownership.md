# ADR-0007 职责拆分时保留单文件的文档映射

```adr
{
  "id": "ADR-0007",
  "date": "2026-12-06",
  "status": "Accepted",
  "implementation": "implemented",
  "supersedes": [],
  "superseded_by": null,
  "evidence": ["docs/architecture/documentation-map.json", "scripts/check_doc_sync.py", "tests/test_doc_sync.py"]
}
```

运行库同时承担工作流执行、资源调度和事件记录。当一个专项实现拆出新文件时，旧路径仍可能让当次 PR 提示复核专项规范。漏掉新路径的归属会使后续单独修改新文件时失去这条提示。

本决定补充 ADR-0003。文件按职责关联文档。专用目录内的文件继承该目录规则，共享目录的通用复核范围与职责归属分开登记。拆分、移动时，由当次实现者维护接收路径的归属，并将接收文件单独作为输入，验证它仍触发所承担行为的规范。原路径按剩余职责保留或撤销关联。

这一做法保留同职责目录的自动覆盖，共享目录中的新路径需要显式归类。检查器能验证已声明的归属和预期规范，用例与内容审核负责判断职责声明是否符合实际行为。
