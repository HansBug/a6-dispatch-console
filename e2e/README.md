# 跨服务浏览器验收

在仓库根目录使用 Docker Compose 和 Python 3.10 以上版本运行。

```bash
python -m pip install -r e2e/requirements.txt
python -m playwright install --with-deps chromium
bash e2e/run.sh
```

Chromium 登录构建出的工作台，按原拼写分别添加 Responses、Chat Completions 和 Messages 型号。每个型号由 PostgreSQL 队列交给采购 worker，页面显示的百分比逐行与 worker 写入的计划核对。演习再翻转六个商户的报价，并向监控日志追加 25 笔合成原生回执，分别验证历史修订、实测权重和重复样本去重。归档其中一个测试型号后，检查采样暂停、历史可查和其它型号仍在登记表中。

模拟 A6 服务只在 API 容器的回环地址监听。它统计询价、写请求、认证请求和推理调用。测试还从两个独立账号检查浏览和写权限，从两张同一账号的标签页检查退出。缺少采购凭据时，worker 记录发布失败发生在原生写入之前，取消意图后恢复关闭状态。另一个回环监听器记录这段时间内的原生管理请求。三种协议的发布、实际原生回读及关闭另有跨服务演习。[原生发布验收](native_publication/README.md)

每次运行使用独立的 Compose 项目、数据库和密钥卷。脚本自动选择回环端口，并在退出时删除本次的卷和临时日志目录。设定 `E2E_PORT` 可指定端口。CI 已构建同一运行镜像时，设定 `E2E_SKIP_BUILD=1` 和 `WORKSPACE_IMAGE` 可复用该镜像。
