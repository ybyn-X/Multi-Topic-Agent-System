# ADR-0005 通过只读版本部署单机运行库

```adr
{
  "id": "ADR-0005",
  "date": "2026-12-06",
  "status": "Accepted",
  "implementation": "implemented",
  "supersedes": [],
  "superseded_by": null,
  "evidence": ["deploy/install.py", "task_service/__main__.py", "docs/specs/deployment.md", "tests/test_deployment.py"]
}
```

部署者需要在只有 Git 读取权限时从指定版本搭建环境。部署说明、样例和启动代码随实现一同版本化，从一个仓库地址即可找到对应版本的操作方法。使用独立部署仓库会让操作者另外查找两个仓库间的版本对应关系。

安装器在外部目录构建所选 Git 提交，安装成功后记录提交号。服务采用已有的单写宿主接收任务，进程配置、凭据、数据库和工作区由部署环境持有。切换程序版本时复用独立的数据目录，通过重启后查询原任务检验状态保存。
