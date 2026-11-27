# refund-check · 淘宝退货退款事后筛查工具

针对电商售后场景的「已退款但货没退回来」问题，把千牛导出的退款流水 + 快递物流轨迹自动对齐，挑出疑似异常单，输出可直接跟进的 Excel 清单。

传统做法是人肉打开每一单，比对「签收城市是否是自己的退货仓」「有没有揽收记录」。单量上千后基本做不动。本工具把这件事变成一条命令。

## 功能

- **表格导入**：支持千牛导出的 `.xlsx` / `.csv`，按退款编号幂等入库（重复导入不会产生脏数据），自动清洗单号里的全角字符与空格，18-19 位大单号按文本处理不变形。
- **物流核验**：对接快递100 查询轨迹，解析出签收城市、区县、是否退回寄件方；结果落 SQLite 做缓存，避免重复烧接口额度。
- **规则筛查**：基于轨迹文本判定 6 类风险标签（见下表），区分「疑似异常」与「待人工核对」。
- **清单导出**：生成分 Sheet 的 Excel（疑似异常 / 极速退款 / 无法核验 / 全部），带标签与核验说明。
- **网页端**：FastAPI + Jinja2，上传表格、筛选标签、逐单标记核对状态、一键导出。
- **脱敏工具**：`tools/desensitize.py` 可独立把原始导出表按白名单列裁剪，剔除手机号、真实姓名、详细地址等，方便把样本交给外部排查。

## 风险标签

| 标签 | 含义 | 级别 |
| --- | --- | --- |
| `RETURNED_TO_BUYER` | 疑似异常：退回寄件方签收 | 高 |
| `NO_TRACE` | 疑似异常：超时无揽收轨迹 | 高 |
| `SIGNED_MISMATCH` | 疑似异常：签收城市不符 | 高 |
| `REDIRECTED` | 疑似异常：中途改址/转寄 | 高 |
| `SIGNED_DISTRICT_REVIEW` | 待人工核对：同城不同区签收 | 中 |
| `DUPLICATE_SID` | 低优提醒：一号多单（常见合包） | 低 |

`NO_TRACE` 的判定阈值由 `NO_TRACE_HOURS`（默认 48 小时）控制。

## 快速开始

```bash
pip install -r requirements.txt
cp .env.example .env          # 按需填写
```

跑一遍全链路 demo（Mock 物流，不消耗接口额度）：

```bash
python -m app.cli demo
```

> demo 需要 `data/sample_orders.csv` 作为输入样本。该文件属于本地数据，未纳入版本库；字段见下方「输入字段」，可自行准备一份或先用 `python -m app.cli import <你的表格>` 导入真实数据。

## 命令行

```bash
# 导入千牛导出的退款表（.xlsx / .csv）
python -m app.cli import 导出表.xlsx

# 对库内全部单据做物流核验 + 规则筛查，导出带时间戳的清单
python -m app.cli scan

# 单查一个真实运单号，打印结构化解析结果与快递100 原始 JSON（便于逐单核对）
python -m app.cli query-one 中通快递 78xxxxxxxxxxxx --phone-tail 1234
```

`query-one` 的 `--phone-tail` 用于顺丰等需要收/寄件人手机后四位的渠道，`--no-cache` 可跳过本地缓存强制实时查询。

## 网页端

```bash
uvicorn app.web.main:app --host 0.0.0.0 --port 8000
```

访问 `http://localhost:8000`，用 `.env` 里的 `APP_USER` / `APP_PASSWORD` 登录（HTTP Basic 会话 Cookie）。页面支持上传表格、按标签或极速退款筛选、逐单记录核对结论、导出当前结果。

## Docker

```bash
docker compose up -d --build
```

`.env` 通过 `env_file` 在运行时注入，不会打进镜像；`data/` 与 `output/` 以卷挂载，数据留在宿主机。容器限额 512M 内存。

## 配置项

`config.py` 从项目根目录的 `.env` 读取，全部有默认值。

| 变量 | 说明 | 默认 |
| --- | --- | --- |
| `RETURN_CITIES` | 退货仓所在城市，多个用逗号分隔 | `杭州市` |
| `RETURN_DISTRICTS` | 退货仓所在区县，留空则只比城市 | 空 |
| `NO_TRACE_HOURS` | 超过多少小时仍无揽收轨迹判定为异常 | `48` |
| `LOGISTICS_PROVIDER` | `mock` 或 `kuaidi100` | `mock` |
| `LOGISTICS_DAILY_CAP` | 物流接口每日调用上限 | `2000` |
| `LOGISTICS_CACHE_TTL_HOURS` | 缓存有效期 | `24` |
| `KUAIDI100_KEY` | 快递100 授权 key | 空 |
| `KUAIDI100_CUSTOMER` | 快递100 customer | 空 |
| `WECOM_WEBHOOK_URL` | 企业微信群机器人，留空则只打终端 | 空 |
| `APP_USER` / `APP_PASSWORD` | 网页端登录凭据 | `admin` / 空 |
| `DB_PATH` | SQLite 路径 | `data/refund.db` |
| `OUTPUT_DIR` | 导出目录 | `output` |

## 输入字段

`data/sample_orders.csv` 使用千牛「退款管理」导出的中文列名，核心字段：

`退款编号`、`订单编号`、`买家昵称`、`商品标题`、`退款金额`、`退款状态`、`是否退货`、`退货物流公司`、`退货物流单号`、`填单时间`、`退款申请时间`

## 测试

```bash
python -m pytest tests -q
```

覆盖导入幂等与单号清洗、规则判定、物流缓存与限流、Web 端登录与导出、脱敏工具。

## 目录结构

```
app/
  cli.py          CLI 入口（demo / import / scan / query-one）
  config.py       .env 解析与 Settings
  db.py           SQLite 建表与连接
  importer.py     表格导入、单号清洗、幂等入库
  rules.py        风险标签与轨迹判定规则
  service.py      筛查主流程
  exporter.py     Excel 导出
  logistics/      物流适配层（base / mock / kuaidi100）
  web/            FastAPI 网页端（auth / main / templates）
tools/
  desensitize.py  独立脱敏工具
tests/            pytest 用例
```

## 隐私与安全

- `.env`、`data/`、`output/` 均已在 `.gitignore` 中排除，本地配置与业务数据不会进仓库。
- 交给外部排查前，先用 `tools/desensitize.py` 按白名单裁剪原始导出表。

## License

[MIT](LICENSE)
