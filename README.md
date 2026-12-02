# 航标巡检调度中心

接收巡检任务请求，分配可过期的航道巡检租约并核对完成回执与设备状态上报。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 航标登记 | `beacon` | 航标 | 航标编号、航标类型、安装位置 |
| 航段划分 | `waterway` | 航段 | 航段名称、起点坐标、终点坐标 |
| 巡检路线 | `route` | 巡检路线 | 路线名称、包含航段、巡检周期 |
| 巡检排期 | `schedule` | 巡检排期 | 计划日期、巡检路线、船员班组 |
| 船员档案 | `crew` | 船员 | 船员姓名、技术等级、证书编号 |
| 巡检报告 | `inspection` | 巡检报告 | 报告日期、巡检路线、巡检结果 |
| 维修记录 | `maintenance` | 维修记录 | 维修日期、维修内容、更换部件 |
| 故障上报 | `fault` | 故障上报 | 故障时间、故障现象、影响范围 |
| 备件管理 | `sparepart` | 备件 | 备件名称、规格型号、现有数量 |
| 气象记录 | `weather` | 气象记录 | 记录日期、风速风向、浪高等级 |
| 船舶轨迹 | `vessel` | 船舶轨迹 | 船舶名称、轨迹时间、途经航段 |
| 航行通告 | `notice` | 航行通告 | 通告编号、发布单位、发布时间 |
| 灯光检测 | `light` | 灯光检测 | 检测日期、光强读数、闪烁频率 |
| 电源状态 | `power` | 电源状态 | 航标编号、电池电压、太阳能板功率 |
| 信号测试 | `signal` | 信号测试 | 测试时间、信号频率、信号强度 |
| 浮标定位 | `position` | 浮标定位 | 浮标编号、当前经度、当前纬度 |
| 塔台巡检 | `tower` | 塔台巡检 | 塔台编号、结构评估、防腐状态 |
| 电池日志 | `battery` | 电池日志 | 电池编号、安装日期、预期寿命 |
| 太阳能板 | `panel` | 太阳能板 | 板体编号、额定功率、清洁日期 |
| 通信检查 | `commcheck` | 通信检查 | 检查时间、通信设备、信号质量 |


## 航次记录迁移（船舶轨迹）

船舶轨迹原先按模块保存整份 JSON（`modules.vessel`）。为逐航次保留路线审核与更正历史，
提供一份可独立更新的航次记录：

| 层 | 位置 | 作用 |
| --- | --- | --- |
| 旧整表入口 | `modules.vessel` | 旧页面、列表、导出与回退后的事实来源，始终保留 |
| 航次记录 | `__voyage_catalog` | 每个航次一行，按 `voyage_id` 可独立更新 |
| 修订历史 | `__voyage_revisions` | 每次受理/更正追加一条，保留逐航次的变更来源 |
| 回退归档 | `__vessel_voyage_archive` | 回退时归档的航次行与修订行，凭据仍可从归档找回航次 |

- 迁移校验凭据：航次上写入 `航次迁移校验`（由航次身份派生，内容更正不会改变它）。
  上线和回退环境都用它找回“实际采用的历史航次”，因此回退后再迁移仍是同一凭据。
- 迁移是逐行短事务：搬移途中受理的更正会先落在旧 JSON，再写当前航次和修订；
  两条记录在同一 SQLite 事务提交，不会变成第二个航次。
- 路线审核：途经 `X6` 的航次会在巡检路线里生成一条 `审核来源=航次迁移` 的待办，
  带 `实际采用航次`、`航次迁移校验`、`审核通过时间`；受理时按凭据定位航次，
  沿用原通过时间继续办理。旧库若已有同航次的迁移待办则就地同步，不重复新建。
- 回退：撤掉独立航次表并归档，旧 `modules.vessel` 不变；旧页面仍能看到切换期间
  已受理的更正，重复迁移/回退不会新增航次，也不会重复归档同一行。

接口：

```text
GET  /api/vessel/voyages/status          航次记录、修订、待办与最近迁移/回退凭据
GET  /api/vessel/voyages/credential?credential=VMP-…&voyage=V28
POST /api/vessel/voyages/migrate         迁移（可重复执行）
POST /api/vessel/voyages/rollback        回退到旧入口（保留归档）
```

前端 `航次迁移` 模块（`/voyages`）提供迁移/回退按钮、航次凭据表、凭据找回与归档查询。
回归脚本：`cd backend && .venv/bin/python tests/test_voyage_migration.py`。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
