# DHU 选课辅助工具

[![Stars](https://img.shields.io/github/stars/CoffeeCat0667/DHU_Course_Selection_Assistant?style=flat-square&logo=github&label=Stars)](https://github.com/CoffeeCat0667/DHU_Course_Selection_Assistant/stargazers)
[![Last Commit](https://img.shields.io/github/last-commit/CoffeeCat0667/DHU_Course_Selection_Assistant?style=flat-square&label=Last%20Commit)](https://github.com/CoffeeCat0667/DHU_Course_Selection_Assistant/commits/main)
[![Issues](https://img.shields.io/github/issues/CoffeeCat0667/DHU_Course_Selection_Assistant?style=flat-square&label=Issues)](https://github.com/CoffeeCat0667/DHU_Course_Selection_Assistant/issues)
[![Repo Size](https://img.shields.io/github/repo-size/CoffeeCat0667/DHU_Course_Selection_Assistant?style=flat-square&label=Size)](https://github.com/CoffeeCat0667/DHU_Course_Selection_Assistant)

[![Version](https://img.shields.io/badge/Version-3.4.0-blue?style=flat-square)](https://github.com/CoffeeCat0667/DHU_Course_Selection_Assistant)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%7C%2011-0078D6?style=flat-square&logo=windows&logoColor=white)](https://www.microsoft.com/windows)
[![PySide6](https://img.shields.io/badge/GUI-PySide6%206-41CD52?style=flat-square&logo=qt&logoColor=white)](https://doc.qt.io/qtforpython/)
[![License](https://img.shields.io/badge/License-MIT-yellow?style=flat-square)](https://opensource.org/license/mit)

东华大学（DHU）选课系统的 Windows 桌面辅助工具。

当前版本 **Ver3.4.0** —— 单进程 PySide6 桌面应用，不需要 Web 面板，也不需要 Tkinter 配置器。

---

## 功能

### 三个标签页

| 标签 | 内容 |
| --- | --- |
| **配置** | 账号信息（学号 / 密码 / 学期 / 校区）+ 代理设置 + LLM + 可选 Server酱通知 |
| **选课** | 当前已选课程、总学分、当前课程表、应读未读课程 |
| **抢课** | 循环设置、激活模式、任务列表、实时监控与抢课控制 |

### 选课页

- **当前已选课程**：课程代码 / 课程名称 / 学分 / 课程类别 / 组班 / 任课教师 / 校区，并汇总总学分
- **查看当前课程表**：**13 节 × 7 天**网格，每格标注课程名、上课周次（第 n-n 周）与上课地点，每门课一种底色
- **查看应读未读课程**：按课程类别分组（必修 / 选修），每个类别显示**要求学分 / 已修学分**；本学期已选的课程**黄色高亮**并标注「已选」
  - **上学期已选但还没出分**的课程标为「上学期已选」，Agent 不会重复选
  - **双击任意课程**可查看该课程**本学期的开课情况**：所有教学班、任课教师、已录 ÷ 名额、上课周次、上课时间、上课地点
  - 该课程本学期不开课时显示 **「无 —— 本学期不开课」**
  - 在开课情况里**双击教学班**：未满 → 直接提交选课；**已满 → 不提交**，弹出「直接提交 / 查询后抢课 / 查询后调课」三选一，确认后把对应任务加入「抢课」页（调课模式还需在抢课页补全退课班号 / 回滚ID）

### 校区提醒

在「配置」页选择校区后，对面校区的课程会被标出来，提醒谨慎选择：

- **松江校区**：`X教xxx`、`中主xxx` 等教室 → 标为「⚠ 跨校区」（延安路）
- **延安路校区**：`松xxxx`、`图文`、`x号学院楼` 等教室 → 标为「⚠ 跨校区」（松江）

标记会出现在「当前已选课程」（校区列 + 浅橙底色）、「查看当前课程表」（格子内 ⚠）、「查看应读未读课程」（状态列）。Agent 自动排课**不会安排跨校区课程**，并在方案说明里写明被排除的门数。

### 选课 Agent

用自然语言描述选课要求，Agent 自动挑选教学班并排出一张不冲突的课程表。

1. 先在「配置」页填好 LLM 的 baseURL / API Key / 模型（OpenAI 兼容接口）
2. 点「开始运行」完成登录，再到「选课」页的「选课 Agent」输入要求，点「开始分析」
   - 例：`选高数、大物，别排周一，学分别超 20`
   - 课程名由模型在**真实课程目录**里匹配：`大学物理一`、`大学物理A1` 都能对上 `大学物理A(1)`；匹配不到会直接问你，不会擅自换成别的课
   - 点名的课程优先保留：与自动补足的课冲突时，先放弃补足课，点名课继续换教学班
   - 多轮「加课 / 也加上」会在**上一轮方案基础上追加**；只想「凑 30 学分」时会保留上一轮课程并补齐缺口，不会退化成只排一门；只有说「只要 / 全部换成」才清空重排
   - 自动跳过「上学期已选但未出分」的课程（应读未读里标为「上学期已选」）
   - 每轮的新增 / 去掉，以及 Agent 的提问，都会写进下方对话区
   - `不选早八` 只排除第 1、2 节（8:15 起），不会误伤 3、4 节；`上午都别排` 才是 1-4 节
   - `不要选计算思维、概率论` 会写入排除列表，本轮及后续轮次都不会再排这些课
   - 也可以说 `至少凑 6 学分`、`随便选一门`、`再选两门`，Agent 会按必修缺口自己挑
   - 不在应读未读里的课程，直接写 **6 位课程代码**（任意本学期开课课程都能现场抓取）
   - 需求太模糊（没说课程、也没给学分上限）时，Agent 会先**主动提问**，在预览窗口里回答后点「重新排课」继续
   - 按学分补足时，若某门课本学期不开课/抓取失败，会自动换下一门补位，直到达标或没有更多课（每轮最多尝试 80 门）
3. 立即弹出**选课窗口**：解析进度、Agent 提问、多轮修正与选课结果都在这个窗口里，选课页只保留首次输入框
4. 窗口内展示教学班清单、已满课程标红；点左下角「预览预选课程」单独打开 13 × 7 预选课表（灰色为已选课程）
5. 窗口顶部有**方案说明**：目标与实际、选课依据与排课规则、**每门课的选班理由**，以及未达成目标的具体原因（不开课 / 时间冲突 / 避让排除等）
6. 点「确认方案」：逐门提交选课；**已满的课程自动写入「抢课」页的 FQTS 任务**并切到 FQTS 模式、自动保存配置

> 排课只按 `(星期, 节次)` 判断冲突（忽略周次差异，偏保守）；避让规则按硬约束执行，排不下会如实列出原因。

### 抢课页

| 模式 | 名称 | 行为 |
| --- | --- | --- |
| `Only_Submit` | 直接抢课 | 不查名额，直接多线程并发提交 |
| `FQTS` | 查询后抢课 | 先查名额，有余量再提交 |
| `FQTDLS` | 调课模式 | 退旧课后选新课，失败自动回滚 |

- 实时监控：状态卡片（激活模式 / 当前状态 / 选课结果 / 已完成轮次 / 查询次数）+ 分级着色日志
- 登录失效后自动重新登录（进程内进行）
- **网络中断自动重试**：连续 3 次连不上（不可达 / 被跳转到 `webproxy.dhu.edu.cn`）后，按 30/60/120/240/480/600 秒递增等待并继续重试，**不会退出抢课**
- **可选 Server酱通知**：「配置」页填 SendKey 后，连接失败 3 次与抢课成功都会推送到微信；不配置则完全不发，抢课照常
- 可选 HTTP 代理

---

## 环境要求

- Windows 10 / 11
- **Python 3.14**（开发环境为 3.14.8 64 位）
- **Microsoft Edge**：用于完成学校 CAS 登录，驱动由 Selenium Manager 自动匹配下载，无需手动安装 webdriver
- 能够访问 `jwgl.dhu.edu.cn` 的网络（校园网或学校 VPN）

---

## 安装

```powershell
python -m pip install -r requirements.txt
```

---

## 配置

### 方式一（推荐）

直接运行程序，在「配置」页填写后点「保存配置」。

### 方式二

```powershell
copy config.example.json config.json
```

然后手工编辑 `config.json`。

| 字段 | 说明 |
| --- | --- |
| `username` / `password` | 学号与密码 |
| `term_id` | 学期编号，见下方对照 |
| `campus` | 校区：`松江` / `延安路`，用于跨校区提醒与 Agent 排课 |
| `active_mode` | 本次启用的模式，需与任务的 `mode` 一致 |
| `loop_interval` | 轮询间隔（秒），仅 FQTS / FQTDLS 模式生效 |
| `proxy` | 代理设置，`enabled: false` 时忽略 |
| `tasks[].mode` | 该任务的模式 |
| `tasks[].main_id` | 课程代码 |
| `tasks[].target_ids` | 目标教学班 ID，可填多个 |
| `tasks[].del_class_no` | 退课班号，仅 FQTDLS 模式需要 |
| `tasks[].del_raw_id` | 回滚 ID，仅 FQTDLS 模式需要 |
| `notify` | Server酱通知：`enabled` + `sendkey`，可留空（不影响抢课） |

### 学期编号（term_id）

自 2026-2027 学年起：

| 学期 | term_id |
| --- | --- |
| 2026-2027 秋 | 88 |
| 2026-2027 春 | 89 |
| 2027-2028 秋 | 90 |
| 2027-2028 春 | 91 |
| …… | 每学期 +1 |

---

## 使用

```powershell
python main.py
```

1. 在「配置」页填写学号、密码、学期与代理设置，点「保存配置」
2. 点「开始运行」→ 程序登录并抓取数据，**自动切换到「选课」页**
3. 在「选课」页查看当前已选课程、总学分、当前课程表与应读未读课程
4. 切到「抢课」页配置循环间隔、激活模式与任务，点「开始抢课」
5. `Only_Submit` 模式每完成一轮会等待确认，点「继续下一轮」继续；随时可点「停止」中止

> 「保存配置」与「开始运行」只在「配置」页显示。

---

## 项目结构

```
main.py         唯一入口：Qt 界面（配置页 / 选课页 / 抢课页）+ 工作线程
agent.py        选课 Agent：需求解析、课程解析、必修补足、回溯排课
state.py        线程安全的运行状态快照，供界面轮询
auth.py         Selenium 完成 CAS 登录，导出 Cookie
api.py          选课系统的 HTTP 调用
parser.py       解析接口返回的数据（已选课程 / 培养方案 / 教学班 / 课程表）
strategies.py   三种抢课模式的实现
loader.py       读取 config.json
config.json     本地配置文件
```

---

## 更新日志

### Ver3.4.0

- 「本学期开课情况」窗口加宽，右侧内嵌当前课程表预览（不再单独开窗口）
- 选中教学班即预览对应时间：单击或键盘上下键都可以
- 按**周次精确**判断冲突（1-8 周 vs 9-16 周不算冲突），冲突格子红框，表格下方列出冲突课程
- 所有课程表都显示**周次 + 教师**
- 预览表使用紧凑字号和行高，自动撑满面板，不需要翻页
- 修复教学班时间未解析出节次导致预览空白的问题
- 双击选课 / 已满转抢课逻辑不变

### Ver3.3.7

- 登录更稳：每次登录使用**全新的 Edge 临时配置目录**，关闭崩溃上报，避免残留配置导致 Edge 起不来
- 无头模式启动失败时自动改用**有头模式**兜底一次（仍失败才报错）
- 同目录新增 `edgedriver.log`：Edge/msedgedriver 的启动日志，登录失败时用它定位问题
- 打包版仍内置 selenium-manager，本机没有 EdgeDriver 时自动下载

### Ver3.3.6

- 修复打包版登录报 `No module named 'selenium.webdriver.edge.webdriver'`：exe 内置 selenium 全部子模块与 `selenium-manager`，本机没有 EdgeDriver 时自动下载
- 打包版使用 `icon/icon.png` 作为程序图标（窗口与任务栏）
- `config.json` / `log.txt` 固定放在 exe 同目录，不再指向打包临时解压目录
- 发布包：exe + `config.json` 模板 + 使用说明，不含任何个人配置

### Ver3.3.5

- **课程名交给模型在真实目录里映射**：`大学物理一`、`大学物理A1` 都能对上 `大学物理A(1)`；映射不到会直接提问，不再擅自换成别的课
- **多轮连续**：说「加课 / 也加上」会在上一轮方案上追加；只说要凑多少学分时，保留上一轮课程并补齐缺口，不会退化成只排一门；说「只要 / 全部换成」才清空重排
- **点名课 + 学分目标**：先排点名课，剩余学分继续按缺口补足；「不要选 X」不会卡住补足，排课说明会写清「点名课程优先」
- **排课改为按学分装箱**：优先级为 点名课 > 上一轮保留 > 自动补足；补位自适应重试（最多尝试 80 门），不再只补两轮
- **修复补位重排丢失校区参数**：任何阶段都不会再排入跨校区课程
- **应读未读新增「上学期已选」**：上学期选了但还没出分的课程会标出来，Agent 自动跳过，避免重复选
- 方案说明与对话区同步：名称识别、每轮新增/去掉、Agent 提问都会显示在下方对话区
- 「早八」只排除第 1、2 节；「不要选 X」写入排除列表并跨轮保留

### Ver3.2.1

- 「抢课」页新增**保存配置**按钮
- 抢课**断网自动重试**：连续 3 次连不上（不可达 / 跳转 `webproxy.dhu.edu.cn`）后按 30/60/120/240/480/600 秒递增重试，**不再退出**
- 新增可选 **Server酱** 微信通知：连接失败 3 次 / 抢课成功时推送；未配置则不发，抢课照常
- 已满课程双击改为加入抢课任务（直接提交 / 查询后抢课 / 查询后调课）
- 选课方案窗口内完成全部对话，并给出方案说明：目标对照、每门课选班理由、未达成原因
- 方案窗口不再内嵌课表，改为「预览预选课程」按钮单独查看
- 新增**校区设置**：跨校区课程在已选课程 / 课程表 / 应读未读课程中标记，Agent 自动排课排除跨校区课程

### Ver3.2

- 新增**选课 Agent**：自然语言选课要求 → 自动排课 → 方案预览 → 多轮修正 → 一键选课
- 课程范围不再限于应读未读：任意本学期开课课程按 **6 位课程代码**现场抓取（`initACC`）
- 已满课程在预览中标红，确认后自动写入「抢课」页的 FQTS 任务并切换模式、保存配置
- Agent 支持主动提问、学分/门数目标、失败自动补位

### Ver3.1

- 界面改为**三标签**：配置 / 选课 / 抢课；「保存配置」「开始运行」仅在配置页显示
- 「开始运行」改为**登录并抓取数据后停留在「选课」页**，不再直接进入抢课循环
- 新增**当前已选课程**：数据来自 `initSelCourses`，含任课教师、组班序号、学分与总学分
- 新增**查看当前课程表**：13 节 × 7 天网格，标注上课周次与上课地点
- 新增**查看应读未读课程**：按课程类别分组，显示要求学分 / 已修学分；本学期已选课程黄色高亮
- 应读未读课程支持**双击查看本学期开课情况**（所有教学班与上课时间），本学期不开课时显示「无」
- 移除荣誉课程展示
- **修正 termId 基准为 88**（原按 86 计算会使公共查询接口返回空，并触发无限重新登录）

### Ver3.0

- 移除 Flask 与 Web 监控面板，监控界面改为 Qt 原生实现
- 移除独立的 Tkinter 配置编辑器，配置界面并入 `main.py`
- 三个进程合并为单进程单窗口
- 界面使用 Qt 自带的 Windows 11 原生样式（浅色）
- 登录失败改为进程内重试，最多 5 次，超过则阻塞等待人工处理

---

## 许可证

本项目基于 [MIT License](https://opensource.org/license/mit) 开源。
