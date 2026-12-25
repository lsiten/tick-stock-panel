# AI 开发入口

先理解调用链、调用方和现有测试。优先复用现有契约，保留工作区里的修改。用实际运行的检查作为验收依据。

项目规范集中在 [CONTRIBUTING.md](CONTRIBUTING.md#中文版原文)。按改动读取相关章节。中英文是同一份规范，选一版阅读。

- 模块归属看第 2 节。行情、单位、复权和时间看第 3 节。数据源和能力路由看第 4 节。策略、监控和回测再看第 5 节。
- 涉及缓存、并发、前端、权限或兼容性时读对应的第 6 至 8 节。执行第 9 节对应的验证矩阵。准备提交或复审 PR 时读第 10 至 14 节。
- 二次开发、前端插槽、后端扩展注册或升级兼容，读 [二次开发指南](docs/secondary-development.md) 的相关章节。按已注册的接口核验重点行为。

## 按任务找现行契约

- 对接已部署的 TSP、选择 MCP 或调用 Open API，先读 [AI 接入指南](docs/ai-integration.md)。
- 编写可导入的配置、指标、资源或插件，先查 [文档导航](docs/README.md) 和 [统一导入](docs/extension-packages.md)，再读对应契约。
- 运行策略回测或引擎研究，先核对 [回测证据](docs/backtest-evidence.md) 与 [引擎研究](docs/engine-platform/workbench-research-jobs.md)。配置、包版本和验收结果按目标部署实际返回值记录。

## 离线研究与外部数据接入约定

- 离线策略或因子研究默认直接读取本地 `data/` 已有基础库（`kline_daily*`、`kline_minute`、`depth5`、`dragon_tiger`、`financials`、`ext_data`、`adj_factor`），禁止重复拷贝或重拉已有日线/分钟线。
- 中间衍生宽表（`.parquet` / `.ipc`）属于临时计算缓存，优先放到 `/tmp` 或在产出 `.md` 报告后及时清理；研究目录只保留 `.md` 结论、可复现脚本与轻量 JSON 指标。
- 外部原始数据采用「先小样本验证、有效再转正」流程：标准行情走自定义数据源 YAML / `plugin.yaml` 插件；个股或市场级扩展维度走 `ext_data`（支持 CSV / Excel / Parquet 及 `date_col` 多日拆分区导入、定时拉取或 `ExtCollector`）。
- `data/research/engine`、`data/research/mining`、`data/research/guardian` 为工作台系统运行目录，严禁当作临时研究目录删除。
