# Creator Launch OS · 消费电子达人资源决策

面向消费电子新品发布的达人运营黑客松项目：虚构品牌 **NOVA / Halo Glass 智能眼镜**，覆盖科技测评、生活方式、摄影创作者三类达人，以及寄样、共创、直播与线下体验等内容动作。

## 看什么

- **增长驾驶舱**：资源投入、各轮行动、执行结果与达人资格得分趋势。资格得分不是转化率或收入预测。
- **达人机会池**：八维合作证据、下一步动作、内容与档期前置条件。
- **资源推演**：日期与资源输入 → 候选资格过滤 → 逐级目标与最优性状态 → 资源分配结果 → 未入选原因 → 重放核对。
- **行动清单**：反馈后更新达人资格，在下一阶段重新分配。模拟反馈始终保留标记。
- **场景与方法**：解释达人运营场景、目标偏好与算法边界。

## 算法不变

`backend/app/solver/` 与比赛版本完全相同。算法是 **OR-Tools CP-SAT 分阶段约束优化**，不是动态规划。每轮最多给每家客户一个动作，预算、人天、活动、深度项与单动作次数是硬约束；先优化覆盖或资格得分，再按既有规则尽量使用预算，最后按编号打破并列。页面展示实际求解结果，不模拟搜索过程。FEASIBLE 不等于已证明最优。

所有数据均为模拟，成本参数沿用原题量级以保持算法回归可比。合作原话、固定抽取样本、角色词表、动作名称、AI 背景与验证用例同步改为达人运营场景。缺少 AI 配置时，现有离线样本和规则说明可运行。

## 本地运行

Python 3.12+、Node 20.19+：

```sh
python3.12 -m venv .venv
.venv/bin/pip install -r backend/requirements.txt
cp backend/config/dev.example.yaml backend/config/dev.yaml
npm --prefix frontend ci
npm --prefix frontend run build
cd backend
../.venv/bin/python run.py --profile dev
```

打开 http://127.0.0.1:8600 。默认使用独立的 `backend/data/channel_compass.db`，不会读取其他项目数据库。不需要 API 密钥即可体验离线样本与求解。需要 AI 时只在未提交的 `dev.yaml` 中填写你自己的凭据。

数据库首次启动只装载样本。若想看完整的三轮方案与明确标记的模拟反馈，可在项目根目录运行 `.venv/bin/python scripts/demo_rounds.py`；已有分析记录时脚本拒绝覆盖。

## 检查与比赛归档

```sh
cd backend && ../.venv/bin/python -m pytest -q
# 在项目根目录
npm --prefix frontend run build
```

当前系统说明见 [系统说明](docs/系统说明.md)、[资格规则](docs/customer-qualification-rules.md)。比赛原版 README 和规则说明原样保存在 `docs/archive/`；历史路演、评测报告和比赛提交仍属于原始比赛记录，并非消费电子版验证结果。未复制仓库之外的私有数据库、API 密钥或云端视频。

项目定位：消费电子新品达人运营资源分配黑客松 Demo。

## 部署在线 Demo

仓库包含 `Dockerfile` 和 `render.yaml`。在 Render 里选择 **New → Blueprint**，连接本仓库后即可创建在线服务。项目会自动构建前端、启动 FastAPI，并生成公网地址。当前演示使用离线样本，不需要配置 AI Key。
