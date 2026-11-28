# 榆弦谱库·曲谱目录页索引

实现 B+ 树叶页和内部页分裂，沿叶页链查编号区间。面向演示数据和本地复现，场景、操作剧本和业务边界见 [BUSINESS.md](BUSINESS.md)。

## 业务模块

- 曲目索引批
- 页容量设置
- 索引巡检
- 范围借阅单
- 月底盘点对账（任选两批已巡检目录，按定宽号段核对新登、下架、谱名或份数变化）

### 月底盘点对账

- 经办员在「月底盘点对账」选择旧批、新批和号段宽度（1 至 10,000），可选「每轮核对号段数」让任务分段执行。
- 两批号段先比对内容指纹：指纹一致直接跳过且不读该段谱名原文，页边界不同但内容相同同样跳过；只有指纹不同的号段才逐条核对。
- 旧批缺少巡检材料时自动按需补做单批执行，补做记录进入对账报告。
- 任务按号段落库，可在暂停、失败或中断后从待核号段恢复；重试不会重复记录已确认的差异。
- 后端接口为 `POST /reconciliations`、`GET /reconciliations`、`GET /reconciliations/{id}`、`POST /reconciliations/{id}/retry`。
- 后端测试：`PYTHONPATH=. python tests/test_reconciliation.py` 与 `PYTHONPATH=. python tests/test_recon_api.py`（使用 SQLite 内存库，不依赖容器）。

## 本地运行

```sh
cp -n .env.example .env
docker compose up -d --build --wait
```

- 工作台 `http://127.0.0.1:18293`
- FastAPI 文档 `http://127.0.0.1:19293/docs`
- MySQL 8.0 端口 `127.0.0.1:17793`，账号 `app`，演示库 `workflow`
- `docker compose exec -T backend python -m scripts.seed_demo` 手动重跑演示数据
- `docker compose logs -f backend worker` 查看运行情况
- `docker compose down` 停容器并保留演示卷

### 演示账号

统一密码 `Demo-Walkthrough-2026`。

| 账号 | 角色 | 能执行的操作 |
|---|---|---|
| `operator` | 经办员 | 读取档案、创建实验输入、提交执行、导出结果 |
| `reviewer` | 复核员 | 读取、导出和签署结果 |
| `viewer` | 观察员 | 读取、导出已有结果 |

`SEED_DEMO=true` 启动时生成账号与一个业务样例。工作台新建档案会预填样例。可编辑表单中的数值、文本和结构化 JSON 后提交。业务说明中的原始文件是上游示例，演示数据通过表单录入。角色枚举位于后端 `src/constants/workflow.py` 与前端 `src/constants/workflow.js`。执行状态枚举也位于这两个文件，使用于队列、列表和执行详情。证据校验码是报告 JSON 按 UTF-8、键排序且省略多余空格序列化后的 SHA-256。

## 工程结构

| 服务 | 实现 |
|---|---|
| frontend | Nginx 与原生 HTML、CSS、JavaScript |
| backend | Python 3.11、FastAPI、SQLAlchemy |
| worker | Python 持久队列执行与 Redis 唤醒信号 |
| db | MySQL 8.0，持久卷保存档案、执行、证据及审计 |
| redis | Redis 7，追加日志卷保存队列唤醒信号 |

编辑 `backend/src/services/domain.py` 可修改试算方法与业务表单说明。API 路由、数据定义和页面位于 `backend/src/routes/`、`backend/src/models/` 与 `frontend/src/pages/`。开发时更新源文件后重新构建对应服务。

`.env.example` 提供 `FRONTEND_PORT`、`BACKEND_PORT`、`DB_PORT`、`DB_PASSWORD`、`AUTH_KEY` 、`SEED_DEMO` 与 `NETWORK_SUBNET`。修改 `NETWORK_SUBNET` 可避开本机现有容器网段。所有发布的端口绑定本机回环地址。接入独立部署前需配置自己的凭据并按业务范围做独立验收。

[MIT License](LICENSE)
