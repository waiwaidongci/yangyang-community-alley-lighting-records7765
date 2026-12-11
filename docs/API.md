# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 核查交班卷动作

| 动作 | 用途 |
| --- | --- |
| `record-shift-check` | 值班员按班登记“告示有、图例找不到”的灯柱根数；同班重复登记按一班去重 |
| `record-shift-correction` | 一次勘正，归到它指明的班，覆盖该班当前根数并留痕 |
| `shift-check-history` | 回读某班的核查/勘正履历，含当前根数 |
| `show-check-ledger` | 列出台账中已登记的班及当前根数、原单是否到位 |
| `cut-handover-scroll` | 把连续班卷切成 `cells` 格（默认 2 格），返回选定分格、总工与单格最大余量 |
| `activate-handover-scroll` | 指定一卷为窗口当前受理依据 |
| `show-handover-scroll` | 查看交班卷分格、各格最小/最大根数，以及最大余量再减一根所需的最少总工 |
| `read-handover-cell` | 按班号回读所属格的最小、最大根数和格宽 |
| `submit-lamp-request` | 窗口受理查灯申请（班号+起查根数），整格达线派人、整格没到结案、拿不准留窗 |
| `receive-original-sheet` | 迟到原单：以实数更正该班，重判留窗申请，登记空跑 |
| `inspect-lamp-request` | 凭申请号查当时据哪一格作答、现在该不该出勤 |
| `show-empty-runs` | 本卷空跑记录与已出勤工时 |

分格先压全卷总工（各格最大减最小之和），再压单格最大余量；不存在让一头
少备而另一头不多备的替代分格。`narrow_by_one` 给出把单格最大余量再减一根时
全卷至少多备的总工，办不到时 `possible=false`、`additional_total_extra=null`。
原单实数始终优先于交班纸；纸上已派出而原单查明未达起查根数的申请计入空跑，
已出勤工时仍照记。
