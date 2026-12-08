# target 文件（file_sd）

`docker/prometheus.yml` 里 12 个 job 全部走 `file_sd_configs`，目标列表不在主配置里，
而是由发布流程写入这些 JSON。仓库内只放结构样例，真实地址在部署时替换。

字段：

- `targets`：`主机:端口` 列表，一行可以放多个实例；
- `labels`：附加标签，`service` 用于告警分组与抑制，`env` 用于区分环境。

改完不需要重启 Prometheus：file_sd 默认 5 分钟内自动重载（`--rules` 变更另需 reload 或重启）。

本地演练用 `docker/prometheus.local.yml`，不读这些文件。
