# 校际羽毛球团体赛交单 API

FastAPI + SQLite 实现的一场校际团体赛对阵（单、双、单、双、单）。交互式文档：
启动后访问 <http://localhost:8000/docs>。

## 启动

```bash
docker compose up --build
```

打开 <http://localhost:8000/docs>。SQLite 文件在名为 `tie-data` 的卷里，容器重建不丢数据。
需要重置演示数据时调用 `POST /api/admin/reset`。

环境变量（可选）：`TEAM_A` / `TEAM_B` 队名，`DATABASE_URL` 数据库地址。

本地不用 Docker：

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m uvicorn app.main:app --reload
```

## 规则实现

| 规则 | 实现方式 |
| --- | --- |
| 五场顺序 单/双/单/双/单 | `matchups.match_no` 1..5，单打 1 个位置、双打 2 个位置 |
| 每位置正选 + 候补顺序 | `picks.rank=1` 正选，`rank>=2` 为候补顺位 |
| 封单即锁定 | 每队 `POST .../seal`；两队都封单后 `tie.status=locked`，名单公开 |
| 齐单前只看自己的单 | 读取本队名单需 `X-Team` 头且等于该队；`GET /api/tie` 在封单前只通过 `your_lineup` 返回自己的草稿，双方 `lineups` 均不返回 |
| 双打两人不同 | 提交时校验同一位置 1/2 的正选不得相同 |
| 每人最多两场、不能连打相邻场 | 封单时对正选校验；补位与开打前对实际出场阵容再次校验 |
| 裁判按场序开打 | 前一场必须已开打（`live`/`finished`），`void` 会阻塞后续场次 |
| 每队至多一人退赛 | 同一队第二次退赛返回 409 |
| 已开打的阵容不变 | 退赛只清空该队 `status == scheduled` 且该人实际出场的槽位 |
| 一次填满该队所有缺位 | `_plan_replacement` 对全部缺位做回溯搜索，找不到完整方案就整体失败 |
| 按场序/位置优先、顺位靠前、且仍能补齐其余缺位 | 缺位按 `(match_no, slot_no)` 排序，候选按 `rank` 升序回溯；第一个可行完整方案即结果 |
| 补不齐 → 待裁决、暂缓开打 | 受影响场次置 `void` + `verdict_note`，`start` 返回 409 |
| 退赛与开打并发，后生效者按新状态处理 | 所有写操作先 `BEGIN IMMEDIATE` 拿写锁再读状态，按提交顺序串行；写依赖用 `scope="function"`，响应发出前已提交 |
| 完赛后登记胜方 | `POST /api/matches/{n}/result`，仅限 `finished` 场次；未登记（含旧库完赛场）时 `winner_team` 为空 |
| 更正/补录胜方 | `PATCH /api/matches/{n}/result`，可改判已登记结果，也可给旧库未登记完赛场补录 |
| 未登记场两队都可能获胜 | 结局枚举把 `winner_team IS NULL` 的场（不论 scheduled/live/finished）按 A、B 两种结果展开 |
| 每种结局按场号取先到三胜的队与第三胜场次 | `possible_outcomes` 返回去重后的 `(winner_team, third_win_match)` 组合；按场号顺序找第 3 场胜场 |
| 胜队唯一即暂停未开打的场 | `winner_confirmed` 为真时，所有仍 `scheduled` 的场置 `paused`，`start` 返回 409；已 `live`/`finished` 的场不受影响 |
| 决胜场唯一才标为已确定 | `decider_confirmed = (third_win_match 唯一)`；例如 2-2 只剩第 5 场，虽未知胜队但第 5 场决胜，标为已确定 |
| 改判后胜队又未定时恢复开打 | 更正后若胜队不再唯一，所有 `paused` 场恢复为 `scheduled`，按原场序可继续 `start` |
| 登记/更正携带成绩版本 | 每场 `result_version`，请求体带 `expected_version`；不符返回 409，原赛果与版本不变 |
| 赛果写入与开打并发 | 同一 `BEGIN IMMEDIATE` 串行化，后提交者读到前一笔的胜方/版本/暂停状态再判断 |
| 旧库迁移 | `Database.init()` 检测 `matchups` 缺列时 `ALTER TABLE` 补 `winner_team`、`result_version`，完赛场 `winner_team` 为空可补录 |

## 接口速查

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/tie` | 对阵状态；封单后含双方阵容，封单前 `X-Team` 可见本队 `your_lineup` |
| GET | `/api/lineups/{team}` | 读取 A/B 名单（封单前需 `X-Team` 且只能看自己） |
| PUT | `/api/lineups/{team}` | 保存并校验完整草稿（不封单） |
| POST | `/api/lineups/{team}/seal` | 封单；可带完整名单体一次提交并封单 |
| POST | `/api/teams/{team}/withdraw` | 登记退赛并自动补位，返回缺位、补位结果、待裁决场次 |
| POST | `/api/matches/{n}/start` | 按场序开打 |
| POST | `/api/matches/{n}/finish` | 标记完赛 |
| POST | `/api/matches/{n}/result` | 登记完赛场胜方（body 含 `winner`、`expected_version`） |
| PATCH | `/api/matches/{n}/result` | 更正/补录完赛场胜方（同样带版本） |
| POST | `/api/admin/reset` | 重置演示数据 |
| GET | `/health` | 健康检查（容器 HEALTHCHECK 使用） |

`X-Team` 取值 `A` / `B`。

`GET /api/tie` 的 `matches` 每项含 `winner_team`、`result_version`、`is_decider`（是否为
唯一已确定的决胜场）；顶层 `tie_decision` 给出：

- `possible_outcomes`：当前赛况下所有可能的团体赛结局，每项 `winner_team`（先取三胜的队）、
  `winner_name`、`third_win_match`（第三胜所在场次）；
- `winner_team` / `winner_name`：所有可能结局胜队一致时给出，否则 `null`；
- `third_win_match`：所有可能结局第三胜场次一致时给出，否则 `null`；
- `winner_confirmed`：胜队唯一；`decider_confirmed`：决胜场唯一（不要求胜队已知）。

场次 `status` 新增 `paused`：胜队唯一后，未开打的场暂停；改判使胜队再次未定时恢复为
`scheduled`。`finish` 响应也带 `tie_decision` 便于查看最新结局。

## 从 /docs 试封单与退赛补位

1. `PUT /api/lineups/A`（Header `X-Team: A`）填 5 场；双打那两场要各填 `slot_no` 1、2。
   示例请求体见该接口的 Example Value。`seal` 也可以直接带同样的请求体。
2. `POST /api/lineups/A/seal`（Header `X-Team: A`）。此时 `GET /api/lineups/A` 仍需头，B 访问得 403。
3. 对 B 重复 1、2。第二次 seal 之后 `GET /api/tie` 无需头即可看到双方名单。
4. `POST /api/teams/A/withdraw`，body `{"player": "..."}`。响应里 `filled` 是补位结果，
   `voided_matches` 非空表示补不齐、相关场次转为待裁决。
5. `POST /api/matches/1/start`、`/finish`，再 `2/start`……验证场序与待裁决拦截。

## 从 /docs 演示漏登与改判怎样影响开打

1. 先按上一节封单（两队都 seal）。
2. 依次对第 1、2、3 场 `POST /api/matches/{n}/start` 与 `/finish`。
3. 给前三场登记胜方：`POST /api/matches/{n}/result`，body `{"winner": "A", "expected_version": 0}`。
   每场返回的 `result_version` 变为 1。
4. 第三次登记后查看 `GET /api/tie`：`tie_decision.winner_team` 为 `A`、`third_win_match` 为 3，
   `winner_confirmed`/`decider_confirmed` 均为 `true`；第 4、5 场 `status` 变为 `paused`。
   此时 `POST /api/matches/4/start` 返回 409（暂停）。
5. **漏登**：任一场只 `finish` 不登记（或旧库里完赛场无胜方），`GET /api/tie` 的
   `possible_outcomes` 会把该场按 A/B 两种结果展开，胜队可能不唯一，未开打的场保持
   `scheduled` 可继续开打。随后 `PATCH /api/matches/{n}/result` 以该场 `expected_version`
   补录即可。
6. **改判**：对已登记的第 3 场 `PATCH /api/matches/3/result`，body
   `{"winner": "B", "expected_version": 1}`。若胜队不再唯一，第 4、5 场自动恢复
   `scheduled`，`POST /api/matches/4/start` 重新可开打。
7. **版本过期**：用旧的 `expected_version`（例如 `0`）再提交，返回 409 且原赛果不变；
   重查 `GET /api/tie` 后带新版本重试即可。

## 测试

```bash
python3 -m pytest -q
```

覆盖：封单前后可见性、封单不可改、双打/两场上限/相邻场校验、退赛补位、已开打阵容不变、
补不齐转待裁决、回溯补位、场序开打、写事务在响应前提交、退赛与开打的并发竞态
（进程内确定性交错 + HTTP 并发），以及胜方登记/更正、版本过期拒写、结局枚举、
决胜场唯一、暂停与改判恢复、旧库完赛场补录、赛果写入与开打并发的两种顺序。

## 已知限制 / 待办

- 只存一场对阵，多场赛事需要扩展 `TIE_ID` 建模与路由。
- 待裁决（`void`）目前只标记并阻断开打，没有裁判裁决接口来改判/改阵容；后续需要新增。
  （注意：这里的「改判」指阵容/场次裁决；赛果的胜方更正已由
  `PATCH /api/matches/{n}/result` 提供。）
- 胜方登记只接受 `finished` 场次；若比赛在系统外开打/完赛，需先用 start/finish 标记场次。
- 身份用 `X-Team` 头模拟，没有真正的鉴权；生产环境需接入登录与签名。
- 同一队第二次退赛直接拒绝；如需替换已登记的退赛人，需要新增更正接口。
- 并发保证依赖单进程 + SQLite 写锁；若改用多 worker 或多机，需换成数据库级行锁/乐观锁。
