# RPT-Unity — Unity 3D 游戏视觉实证 QA 控制台与闭环技能

> **1920×1080 MP4 实机录屏 · 2D 战术雷达回放 · NTFS 零拷贝并发沙盒池 · 独立盲测与反摆烂硬门禁 · 企业级 TestOps 看板**

**RPT-Unity（Replay Proof Test for Unity）** 是 [RPT](https://github.com/acoustic-solver-lab/RPT) 的 Unity 3D 姊妹版，默认运行在独立端口 **`http://127.0.0.1:39900`**，与 Web/终端版（`39899`）完全数据隔离、并行运行，界面风格与操作体验保持 100% 一致。

---

## 快速开始（3 分钟上手）

### 第 1 步：安装依赖

```powershell
git clone https://github.com/acoustic-solver-lab/RPT-Unity.git
cd RPT-Unity
pip install -r requirements.txt
pip install openpyxl pillow imageio-ffmpeg
copy .env.example .env
# 在 .env 中填入 Unity 游戏路径 QUESTPOOL_UNITY_EXE 与 C# 源码仓 QUESTPOOL_REPO_DIR
```

### 第 2 步：安装为本地 Agent Skill（简称 `rpt-unity`）

将 [`skill/questpool-unity`](./skill/questpool-unity) 复制到你的 Agent Skills 目录（例如 `~/.agents/skills/rpt-unity/`）。

### 第 3 步：启动企业级控制台（端口 39900）

Windows 双击 [`start.cmd`](./start.cmd)，或执行：

```powershell
py -3 scripts/dashboard.py --port 39900
```

浏览器访问 `http://127.0.0.1:39900`，即可看到与 RPT Web 版完全一致的 5 个一级菜单：
- **效能总览 (KPI)**：闭环率、首次盲测通过率、打回率、缺陷严重级别分布、近 7 天趋势与近期测试批次质量明细。
- **缺陷工单池**：分页展示、状态筛选、缺陷原图与验收后新实拍图并排放大灯箱、一键打回/删除、导出 **Excel（内嵌实图）/ CSV / JSON**。
- **录屏与批次**：1920×1080 H.264 MP4 / MOV 播放与下载、**2D 战术雷达轨迹回放**（`/unity-trace`）、展开关联工单与按单次批次导出。
- **0-Token 用例库**：沉淀每次探索的确定性回放脚本，零模型消耗重复回归（含重复进图回归）。
- **快速开始**：内置三种核心工作流流程图与一键复制 Harness 指令。

---

## 三种核心使用方式

### 方式一：单兵全自动闭环（Harness 直接调 `rpt-unity`）

适合单人自测自修：给 Harness 发一句话，自动完成 3D 实机探索录屏、建单、改 C# 代码、同步沙盒 DLL、独立盲测验货，直到工单核销。

```mermaid
flowchart LR
    U["用户发一句话<br/>用 rpt-unity 测并修"] --> S["Scout 斥候<br/>MP4 录屏 + 2D 雷达<br/>看图确认缺陷建单"]
    S --> P["RPT-Unity 工单池<br/>http://127.0.0.1:39900"]
    P --> H["Hunter 猎人<br/>看红框截图修 C#<br/>编译并同步沙盒槽位"]
    H --> I["Inquisitor 裁判官<br/>独立槽位盲测 + 新图过门禁"]
    I -->|铁证通过| D["FIXED 核销结单"]
    I -->|假修 / 仍有穿模或报错| R["打回 STILL_BROKEN<br/>最多 3 轮防震荡"]
    R --> H
```

### 方式二：研发领单流水线（Hunter 领单修 C#）

点击看板顶部 **「复制 Harness 领单指令」** 粘贴进编码 Agent：
1. 原子领取待修复工单（`GET http://127.0.0.1:39900/api/bugs/next`）。
2. 看实拍截图与报错修改 C# 源码、编译并同步沙盒槽位。
3. 仅调用 `POST /api/bugs/notify-fixed` 将工单置为 `VERIFYING` 交接给独立 QA 值守（严禁研发自批通过）。

### 方式三：QA 轮询值守（只测不改 · 斥候 + 裁判）

在看板「快速开始 → 方式三」一键复制 QA 值守指令，专门跑一个不改业务源码的 QA Harness：
- 一边按测试清单/自由探索 3D 场景录屏建单；
- 一边每 2 分钟轮询 `GET /api/bugs`，盯住 `VERIFYING` 工单在独立槽位盲测，凭验收后新实拍图裁决通过或打回 `STILL_BROKEN`；
- 满足三层结束条件（全部工单终态 / 连续 15 分钟无新回调 / 达 60 分钟上限）自动收尾并支持一键导出带图 Excel + MP4。

---

## 核心工程特性

- **反摆烂服务端硬门禁**：`fixed=true` 必须提供真实存在的验收后新实拍截图（≥ 15 KB，禁止拿缺陷原图或历史旧图顶包），否则服务端返回 HTTP 400 直接拒审；通过后卡片并排展示修复前后实拍图。
- **NTFS-Junction 轻量级并发沙盒池**：零空间复制派生 `slot_1..slot_N` 独立游戏实例与桥接端口，支持一键同步最新编译 `*.dll`。
- **2D 战术雷达回放**：每步记录坐标轨迹与事件，在 `/unity-trace` 可视化回放。
- **防爆盘存储管理**：顶部一键「存储瘦身」，自动保护所有工单关联截图与 MP4。

## License

[MIT](./LICENSE)
