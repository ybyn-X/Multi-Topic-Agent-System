# ADR-0006 显式维护跨层依赖许可

```adr
{
  "id": "ADR-0006",
  "date": "2026-12-06",
  "status": "Accepted",
  "implementation": "implemented",
  "supersedes": [],
  "superseded_by": null,
  "evidence": ["docs/architecture/import-layers.toml", "tests/test_architecture_boundaries.py", ".github/workflows/test.yml"]
}
```

服务入口接入后，运行库仍能独立使用，但原有逐条禁止的规则漏掉了运行库反向导入服务层的情况。仅要求新增包登记名称，也会放过已有层之间引入的新依赖。

开发者决定采用显式许可。每个顶层生产模块归属一个层，同层扩展沿用已有边界。结构检查独立发现源码，发现缺少归属或未经许可的跨层直接导入时失败。开发者决定新的职责及依赖方向，维护者据此更新分层清单。程序从清单检查源码，避免把已经写出的越界导入自动登记为许可。

初始许可依据当前版本的直接导入。分层清单及其维护成本随顶层模块和跨层关系增长。动态插件加载和包内职责变化仍通过架构审查和运行契约验证。
