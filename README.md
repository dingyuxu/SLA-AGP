# Agentic AI Geospatial Platform (AGP) · Queenstown 演示

（页面上的名称是 Agentic AI Geospatial Platform (AGP)；早期叫 Next-Gen Geospace。服务名和数据集名仍以 `igp-` / `igp_` 开头。）

Queenstown 长者照护与社区规划的端到端演示：公开数据进 BigQuery，三个用例固化成分析配方，Gemini 智能体优先调用配方回答问题，结果在 WebGIS 页面上展示。

演示覆盖目标架构的一条纵切线，不是完整平台。居民数据是合成的，见下文“数据”。

## 演示了什么

| 目标架构的部分 | 演示里的实现 | 没有做的 |
|---|---|---|
| BigQuery GIS 数据底座 | `igp_core`、`igp_derived`、`igp_agency`、`igp_mock` 四个数据集，asia-southeast1 | CMEK、策略标签、洁净室 |
| Geo Analytics API（配方） | Cloud Run 服务 `igp-geo-api`：步行可达、设施缺口（可按营业时间筛选）、跨分区错配、接送路线可靠性 | 模板保存与复用 |
| 智能体 | ADK + `gemini-3.5-flash`，asia-southeast1 区域端点；配方优先，只读 SQL 兜底 | Agent Runtime 托管、代码执行沙箱、Model Armor |
| WebGIS 门户 | Cloud Run 服务 `igp-portal`：地图、四个面板（三个用例加接送路线）、对话；数字以图表展示（见“页面上的图表”） | 机构模板、3D |
| 隐私边界 | 智能体的服务账号读不到 `igp_agency`；配方只返回聚合值，1 到 4 的计数不返回 | 查询审计、差分攻击防护 |
| 接入 | 门户在 IAP 后面，Geo API 只接受门户服务账号的调用 | Apigee、MCP、OGC 服务 |
| 外部数据 | 底图可选 OneMap、Google、OpenStreetMap（见“底图”）。Google 底图下，设施弹窗里的营业时间从 Google Maps（Places API）实时取；其他底图下，弹窗只给一个打开 Google Maps 的链接。筛选用的营业时间和道路通行时间是**模拟数据**（见“数据”） | OneMap 路由、Places Insights、RMI、RSFM、LiDAR |

## 数据

**真实的公开数据**（data.gov.sg，下载清单和校验值在 `data/raw/manifest.json`）：

- URA Master Plan 2019 分区边界。
- HDB Existing Building（楼栋轮廓）和 HDB Property Information（户数、户型）。
- MOH Eldercare Services、CHAS Clinics；MSF Family Services、Social Service Agencies；PA Community Clubs；NParks Community in Bloom。
- SingStat Census of Population 2020：各分区按年龄段和住宅类型的居民数。

**派生数据**：步行网络来自 OpenStreetMap（ODbL），代替 OneMap 路由。楼栋到中心的步行距离由 `pipeline/04_network.py` 计算。

**合成数据**：楼栋级的居民年龄结构、男女人数和独居长者人数是 `pipeline/05_synth_demographics.py` 编出来的。分区总数对齐 Census 2020（男女比例按 Census 2020 各分区各年龄段的女性占比），楼栋之间怎么分、多少人独居、独居长者的男女比例都是假设。这些数字只用来演示分析流程，不能当统计结果引用。

合成数据里还有一组“长者和住户画像”，**背后没有任何真实数字，全部是假设**：行动不便的长者、认知障碍的长者、领取经济援助的长者、没有在任何长者中心登记的长者（离最近的指定中心越远，比例越高）；住户数、租赁组屋住户数（按 HDB 真实的租赁单位占比）、有孩子的住户数。设施缺口配方可以用 `group` 参数换成其中任何一组人来统计。

**模拟数据（mock）**：`pipeline/05b_mock_maps_data.py` 生成，放在 `igp_mock` 数据集，界面和助手的回答里都标了 mock。它们代替演示里没有接入的两个 Google Maps Platform 数据源，不是真实数据：

- 设施营业时间（`igp_mock.facility_hours`）：按设施类型套一个固定模式，哪些设施晚上或周末开门由设施编号的哈希决定。代替 Google Maps Platform 的地点营业时间。
- 道路通行时间（`igp_mock.historical_travel_time`）：14 条路线（每个分区的指定长者中心到 Alexandra Hospital 和 National University Hospital），28 天、每天 06:00 到 22:00 每小时一条。列名与 Roads Management Insights 的 `historical_travel_time` 表一致。路线和畅通时间是在 OpenStreetMap 道路上算的（不含单行道和转向限制），每小时的通行时间是编的。

**Google Maps 的真实营业时间（只在弹窗里）**：`pipeline/05c_match_google_places.py` 把公开登记册里的设施对到 Google Maps 的地点，**只保存 place ID**（`igp_core.facility_places`）。用户在 Google 底图上点开设施时，门户的 `/api/places/hours` 用这个 ID 实时向 Places API 取营业时间并显示。按 Google Maps Platform 条款：Places 的内容不存储、不缓存（place ID 除外）；只配 Google 地图显示（`BASEMAP` 不是 `google` 时这个功能关闭）；不参与任何配方的计算，也不交给智能体。"Open at" 筛选继续用模拟数据。

底图不是 Google 时（例如 OneMap），页面不向 Google 取任何数据，弹窗里只有一个链接 "Look up opening hours on Google Maps"：在新标签页打开 Google Maps，按登记册里的名称和地址搜索这个设施。链接里不含 place ID，也不显示任何 Google 的内容。

**演示里的假设**：

- 提案写 8 个分区，其中 7 个是 URA 分区；“Dawson” 不是 URA 分区（在 Margaret Drive 内），没有公开边界，所以演示用 7 个。
- “每个分区一个指定长者中心”没有公开的指定关系。演示按规则从公开图层里取：分区内的长者服务设施；Dover 和 Tanglin Halt 在公开图层（2016 年的数据）里没有长者服务设施，用社区俱乐部和家庭服务中心占位，界面上标为 stand-in。
- OSM 里楼栋之间的小路不全，步行距离在短距离上会偏大。

## 页面上的图表

图表都直接用配方返回的数据画，不从智能体写的文字里取数字，所以图表、面板和地图一定一致。被隐去的小计数（1 到 4）不画图，显示 `<5`。

| 位置 | 图表 |
|---|---|
| 1 · Service planning 的选址卡片 | 年龄段条形图；男女环形图（居民、65 岁以上、独居长者）；长者画像和住户各一组环，每个环是“这一组占总数的多少” |
| 2 · Community resources | 全区一个饼（超出范围 / 范围内）；超出范围的人里男女一个饼；每个分区一个环，点环缩放到该分区 |
| 3 · Service gaps | 全区一个饼（离别的中心更近 / 本区中心最近）；每个分区一个环 |
| 对话的回答下面 | 步行范围：年龄段条形、男女环、长者画像环；设施缺口和服务缺口：每个分区一根条；接送路线：状态环形图和每条路线的晚点比例 |

长者画像的几组人互相重叠，所以每组单独一个环，不合成一个饼。有计数被隐去时合计只是下限，全区的饼不画，只保留文字。

## 目录

```
pipeline/            数据管道（只用 Python 标准库 + bq 命令行）
  01_download.py       从 data.gov.sg 下载
  02_fetch_osm.py      从 Overpass 取步行网络
  03_prepare.py        清洗、楼栋与户型表关联、设施归一、指定中心
  04_network.py        建图、算步行矩阵
  05_synth_demographics.py  生成合成居民数据（含男女）
  05b_mock_maps_data.py     生成模拟的营业时间和道路通行时间
  05c_match_google_places.py  可选：把设施对到 Google Maps 的地点，只保存 place ID（需要开通 Places API (New)；只有 Google 底图用得到）
  06_load_bigquery.py  入库、建表、17 项交叉检查
services/geo_api/    Geo Analytics API（FastAPI）
services/portal/     门户后端、ADK 智能体、静态页面
tests/               配方检查、浏览器检查、智能体命令行
deploy/deploy.sh     部署脚本
DEPLOYMENT.md        部署到一个新项目的分步说明（英文）
scripts/dev.sh       本地运行两个服务
```

## 从头搭建

**分步说明、前提条件、排错和清理见 [DEPLOYMENT.md](DEPLOYMENT.md)（英文）。** 2026-12-07 按那份说明在一个全新的空项目里从零部署了两次（中间用清理命令删干净），两次都成功。

前提：项目已关联账单、在一个组织下面（IAP 需要）；`gcloud` 已登录有项目 Owner 权限的账号，并且它是当前账号（`gcloud config set account <账号>`，入库步骤用的是当前账号）。脚本里没有内置项目名，`PROJECT_ID` 必须显式给出。`uv` 只有本地运行才需要。

```bash
export PROJECT_ID=<项目>

# 1. 数据
python3 pipeline/01_download.py
python3 pipeline/02_fetch_osm.py
python3 pipeline/03_prepare.py
python3 pipeline/04_network.py
python3 pipeline/05_synth_demographics.py
python3 pipeline/05b_mock_maps_data.py
GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token) python3 pipeline/05c_match_google_places.py   # 可选，只有 Google 底图需要
python3 pipeline/06_load_bigquery.py

# 2. 部署（BASEMAP 不给时是 osm）
ACCOUNT=<账号> BASEMAP=onemap deploy/deploy.sh check   # 只读检查：工具、项目、账单、组织、数据
ACCOUNT=<账号> BASEMAP=onemap deploy/deploy.sh all
```

全程大约 15 分钟：数据 1.5 分钟，入库 3.5 分钟，部署 6 分钟。

公开数据源会更新（OpenStreetMap 每天都有人编辑），所以不同时间重建出来的数字会有少量出入，引用前以页面为准。

`deploy.sh` 可以重复运行。可调的环境变量：`PROJECT_ID`、`REGION`、`PORTAL_MEMBERS`（允许通过 IAP 的成员，空格分隔）、`BASEMAP`、`AGENT_MODEL`。

## 本地运行和检查

```bash
uv venv .venv && VIRTUAL_ENV=$PWD/.venv uv pip install -r services/portal/requirements.txt
PROJECT_ID=<项目> ACCOUNT=<账号> scripts/dev.sh          # 门户 http://127.0.0.1:8080

export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token --account=<账号>)
PROJECT_ID=<项目> .venv/bin/python tests/test_recipes.py        # 配方：每个结果用第二种方法复算
.venv/bin/python tests/browser_check.py --chat                   # 无头 Chrome 走一遍页面和对话
```

检查云上的版本（只在打开 IAP 之前可用；IAP 打开后只接受浏览器登录）：

```bash
.venv/bin/python tests/local_auth_proxy.py <门户 URL> --port 8082 --account <账号> &   # 只监听 127.0.0.1，替你带上身份令牌
.venv/bin/python tests/browser_check.py --url http://127.0.0.1:8082/ --chat --out data/screenshots_deployed
```

健康检查路径是 `/health`。Cloud Run 保留了一部分以 `z` 结尾的路径（例如 `/healthz`），请求到不了容器。

## 访问控制

- `igp-portal`：只能通过 IAP 访问。给人开权限：`PROJECT_ID=<项目> PORTAL_MEMBERS="user:a@example.com user:b@example.com" deploy/deploy.sh access`。
- `igp-geo-api`：没有公开入口，调用方要有 `roles/run.invoker`。
- 没有任何资源对 `allUsers` 开放。

### 让 `@google.com` 账号访问

Argolis 组织默认的域限制（`iam.allowedPolicyMemberDomains`）只允许本组织的账号。2026-11-25 在这个项目上加了一条项目级覆盖：继承上级规则，再加上 google.com 的客户 ID `C02h8e9nw`。这偏离了 Argolis 的默认基线，自动扫描可能会开工单；项目所有者已确认可以这样做。

- 访问者只绑定在 `igp-portal` 的 IAP 资源上，不要加到项目 IAM。
- 加人：`PROJECT_ID=<项目> PORTAL_MEMBERS="user:someone@google.com" deploy/deploy.sh access`。
- 组织外的账号还需要在控制台把这个服务的 IAP 切换到 Custom OAuth，否则登录后仍然显示没有权限。

撤销（这组命令还没有实际执行过；改组织策略需要临时给管理员加组织策略管理员角色）：

```bash
P=<项目>; A=<管理员账号>; ORG=<组织 ID>
gcloud iap web remove-iam-policy-binding --resource-type=cloud-run --service=igp-portal --region=asia-southeast1 \
  --project=$P --account=$A --member=user:someone@google.com --role=roles/iap.httpsResourceAccessor
gcloud organizations add-iam-policy-binding $ORG --member=user:$A --role=roles/orgpolicy.policyAdmin --condition=None --account=$A
gcloud org-policies delete iam.allowedPolicyMemberDomains --project=$P --account=$A
gcloud organizations remove-iam-policy-binding $ORG --member=user:$A --role=roles/orgpolicy.policyAdmin --condition=None --account=$A
```

## 底图

部署时用 `BASEMAP` 选择，地图库都是 MapLibre，数据图层不变。不指定时是 `osm`。**每次部署都要带上想要的 `BASEMAP`**，否则会回到 `osm`。

| `BASEMAP` | 底图 | 条件 |
|---|---|---|
| `onemap` | SLA OneMap 的 Default 样式 | OneMap 使用条款要求搭建 Web 应用前先注册并接受 Developer Agreement（https://www.onemap.gov.sg/apidocs/register）。瓦片不需要密钥 |
| `google` | Google 地图（Map Tiles API 的 roadmap 瓦片） | 先运行 `deploy.sh maps`，按量计费 |
| `osm` | OpenStreetMap 瓦片 | 无 |
| `none` | 不加载外部瓦片 | 无 |

### OneMap

```bash
PROJECT_ID=<项目> ACCOUNT=<账号> BASEMAP=onemap deploy/deploy.sh services
```

- 按 OneMap 底图文档（https://www.onemap.gov.sg/docs/maps/）：必须显示 OneMap 标志和署名。页面右下角用的是文档给的署名原文；瓦片按原样显示，不改透明度和颜色；缩放范围 11 到 19。
- 这和 proposal 的设计一致（底图用 SLA 的 OneMap）。
- Google Maps Platform 条款不允许把 Places 的内容显示在非 Google 地图上，所以这时弹窗里的 Google 营业时间关闭，换成一个打开 Google Maps 的链接（见“数据”）。

### Google

```bash
PROJECT_ID=<项目> ACCOUNT=<账号> BASEMAP=google deploy/deploy.sh maps        # 启用 Map Tiles API 和 Places API，创建只能在门户地址使用的浏览器密钥
PROJECT_ID=<项目> ACCOUNT=<账号> BASEMAP=google deploy/deploy.sh services    # 部署时从项目里读取密钥，不写进任何文件
```

- 密钥限制：只允许门户地址作为 HTTP referrer，只允许调用 Map Tiles API。
- 按 Map Tiles API 的规定：瓦片按原样显示（不改透明度和颜色），左下角显示 Google Maps 标志和接口返回的数据署名，我们自己图层的署名单独放在右下角。
- 费用：2D 瓦片每月有免费额度，超出后按次计费；弹窗每取一次营业时间是一次 Place Details 请求。都记在本项目的账单上。
- 只有这个底图下，设施弹窗才显示从 Google Maps 实时取的营业时间。

## 清理

```bash
P=<项目>; R=asia-southeast1
for s in igp-portal igp-geo-api; do gcloud run services delete $s --region=$R --project=$P --quiet; done
for d in igp_staging igp_core igp_derived igp_agency igp_mock; do bq rm -r -f $P:$d; done
gcloud artifacts repositories delete igp-demo --location=$R --project=$P --quiet
gcloud storage rm -r gs://$P-igp-build

# 服务账号，以及它们在项目上的授权
gcloud projects remove-iam-policy-binding $P --member=serviceAccount:igp-build@$P.iam.gserviceaccount.com --role=roles/logging.logWriter
gcloud projects remove-iam-policy-binding $P --member=serviceAccount:igp-geo-api@$P.iam.gserviceaccount.com --role=roles/bigquery.jobUser
gcloud projects remove-iam-policy-binding $P --member=serviceAccount:igp-portal@$P.iam.gserviceaccount.com --role=roles/bigquery.jobUser
gcloud projects remove-iam-policy-binding $P --member=serviceAccount:igp-portal@$P.iam.gserviceaccount.com --role=roles/aiplatform.user
# 只有运行过 deploy.sh maps（Google 底图）才有下面这一条授权和浏览器密钥 igp-portal-maps（在控制台的 API 凭据里删除）
gcloud projects remove-iam-policy-binding $P --member=serviceAccount:igp-portal@$P.iam.gserviceaccount.com --role=roles/serviceusage.serviceUsageConsumer
for a in igp-build igp-geo-api igp-portal; do gcloud iam service-accounts delete $a@$P.iam.gserviceaccount.com --project=$P --quiet; done
```

这组清理命令 2026-12-07 在测试项目里执行过（OneMap 底图的部署，不含 Google 底图那两项）：执行后项目里没有留下演示的服务、数据集、镜像仓库、存储桶和服务账号；已启用的 API 不会被关闭。`igp_staging` 只是加载用的中间数据集，随时可以单独删掉。

服务缩到 0 实例时不产生计算费用；BigQuery 的数据量不到 50 MB。

## 署名

- 图层：data.gov.sg（URA、HDB、MOH、MSF、PA、NParks、SingStat），Singapore Open Data Licence。
- 步行网络、道路路线和 `osm` 底图：© OpenStreetMap contributors，ODbL。
- `onemap` 底图：OneMap © contributors | Singapore Land Authority，按 OneMap 使用条款显示标志和署名。
- `google` 底图和弹窗里的营业时间：Google Maps，按 Map Tiles API 和 Places API 的规定显示标志和署名。
- 地图库：MapLibre GL JS，BSD-3-Clause（`services/portal/static/vendor/`）。
