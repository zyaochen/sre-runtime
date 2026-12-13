# SRE-Runtime

写作中。应用运行时与服务韧性 SRE 专著：面向 JVM/Go/Python/Node.js 内存与 GC、进程内并发与过载、RPC 客户端与序列化、异步工作流幂等及线上剖析的机制拆解、可复算算术与 Runbook。

正文在 [`book/`](book/README.md)，从总览 RT-00 读起。在线阅读：<https://zyaochen.github.io/sre-runtime/>，推送到 `main` 后自动发布；本地预览：`pip install -r docs-site/requirements.txt && mkdocs serve`。

## 目录结构

| 路径 | 内容 |
|---|---|
| `book/README.md` | RT-00 总览 |
| `book/NN-slug.md` | 第 NN 篇正文，文件名编号与标题里的 `RT-NN` 一致 |
| `book/assets/NN-slug/fig-KK.svg` | 配图 SVG，提交在仓库中，直接可用 |
| `figures/NN-slug/KK.json` | 配图 spec：一句判断标题、要素、数字与来源，版式由排版引擎生成 |
| `book.json` | 篇号前缀、阶段名与门禁阈值 |
| `tools/check_book.py` | 全书门禁：标题格式、引用与参考文献一一对应、配图标题对账、Runbook 清单、篇幅与禁用词 |
| `tools/build_figures.py` | 从 spec 生成 SVG；`--check` 校验已提交的 SVG 是否与 spec 一致 |
| `mkdocs.yml`、`docs-site/` | 在线阅读站配置、构建钩子与锁定依赖 |

## 怎么检查

```bash
python3 -m unittest discover -s tools     # check_book 单测
python3 -m unittest discover -s docs-site # MkDocs 构建钩子单测
python3 tools/check_book.py --all         # 全部 Markdown 门禁检查
```

## 限制

- 事实只用公开来源；案例章节按五类标签区分信息源：`【公开事故】`（运营方一手复盘）、`【公开事故·媒体报道】`（媒体或监管公开文件）、`【厂商公告】`（厂商安全公告或官方工程实践）、`【公开事件·审计报告】`（独立测试或开源社区缺陷调查）、`【示意】`（按机制构造的推演，不出现具名组织）。
- 算例是理论模型与示意参数，不替代真实负载压测；正文与配图中的计算均由 `calc/NN.py`（最终合入 `tools/arith.py`）可复算脚本产出。
- 配图排版引擎不在本仓库里，渲染好的 SVG 已全部提交。

## 许可

[MIT](LICENSE)。正文引用的标准文档、论文与公开技术报告，版权归原作者所有。
