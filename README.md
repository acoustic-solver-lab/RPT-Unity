# QuestPool (Unity) — Vision-Verified QA Bounty Pool

> **全程录屏留证 · 原生视觉审图 · 独立盲测验货 · 假修一键驳回重做**

**QuestPool (Unity)** 是一套面向 Unity 游戏与 Mod 开发的**视觉实证型 AI QA 任务池与全自动修复闭环引擎**。

和只看接口返回值或纯文本日志的普通工作流不同，QuestPool 把 QA 闭环做成了一座**“眼见为实、不达标直接打回”的冒险者悬赏公会**：

```mermaid
flowchart LR
    S["🔭 Scout (斥候)<br/>50步深度扫图 + H.264 录屏<br/>原生看图确认缺陷"] -->|附带证据帧 PNG 发单| P["📜 QuestPool (悬赏任务池)<br/>多槽位 NTFS-Junction 沙盒<br/>去重 · 原子抢单 · 2D 雷达回放"]
    P -->|GET /api/bugs/next| H["🛠 Hunter (猎人)<br/>看红框截图定位 C# 源码<br/>修复 · 编译 · 同步沙盒槽位"]
    H -->|独立新槽位盲测| I["⚖️ Inquisitor (盲测裁判官)<br/>前后截图逐像素对比<br/>--evidence-shot 锁帧验货"]
    I -->|铁证通过| D["✅ FIXED 核销结单"]
    I -->|假修 / 仍有穿模或遮挡| R["❌ REJECT 打回 STILL_BROKEN<br/>(最多 3 轮防震荡)"]
    R --> P
```

## 核心特性

- **🎥 全程 H.264 `.mp4` 实机录屏 + 中文诊断 HUD**
  - 多后端自动降级抓帧（`PrintWindow` → 黑帧自动切 Unity `DevBridge /screenshot` → `ImageGrab`），录制 1280×720 / 1080P 流畅 `.mp4`。
  - 实时叠加微软雅黑四行红框诊断卡（依据 / 预期 / 实际 / 修复建议）、C# 报错浮层与右下角 **2D 实时战术小雷达**。
- **📌 `--evidence-shot` 证据帧锁定（彻底消灭“时间漂移”假验收）**
  - 发单（`bug`）和验收（`verify`）直接把诊断卡/验收条合成在 Agent **亲眼核验过的那一帧 PNG** 上，并冻结写入 `.mp4`，绝不再出现“看的是上一帧、贴条时拍到下一帧地面”的乌龙。
- **⚖️ 怀疑主义独立盲测 + 一键驳回打回（Reject Bounce-Back）**
  - 永远由**独立新上下文的盲测裁判官**验货，默认 `fixed=false`（有罪推定），必须对比修复前后截图逐像素举证；未达标自动打回 `STILL_BROKEN` 重修（上限 3 轮防震荡）。
  - 看板每张验收记录和工单均带 **`❌ 误判打回`** 按钮，人工一眼识破假通过可一键打回队列。
- **🗂 轻量级 NTFS-Junction 多槽位并发沙盒池**
  - 通过目录联接（Junction）零空间复制派生 `slot_1..slot_N` 独立游戏沙盒，自动分配隔离桥接端口并同步最新编译 `*.dll`，支持多窗口并发探索与盲测。
- **🔁 重复进图回归（Repeat Map Re-Entry）+ 0-Token 确定性回放**
  - 单次连续录屏循环 `SceneA → SceneB → SceneA` 专抓重复 Canvas、幽灵残留与 `MissingReferenceException`；每次 Solo 自动导出 0-Token JSON 用例库，一键复现。
- **🧩 开箱即用的 Agent Skill (`skill/questpool-unity/`)**
  - 内置完整 `SKILL.md` 与 `solo_ctl.py`，支持 Antigravity / Claude Code / Codex / 任意支持视觉与命令行的 AI Agent 零外部幻觉代理直接跑通全闭环（默认 **50 步 Deep Raid** 深度扫图）。

## 快速开始

### 1. 安装依赖

```powershell
pip install -r requirements.txt
copy .env.example .env
# 编辑 .env 填入你的 Unity 游戏路径 QUESTPOOL_UNITY_EXE 与源码仓 QUESTPOOL_REPO_DIR
```

### 2. 启动 QuestPool 控制台

Windows 双击 [`start.cmd`](./start.cmd)，或命令行运行：

```powershell
py -3 scripts/dashboard.py --port 39899
```

打开浏览器访问 `http://127.0.0.1:39899`，即可看到：
- **多槽位沙盒池管理**（一键预建 / 同步最新 DLL）
- **历史录屏 `.mp4` 播放、红框截图与 2D 雷达时间轴回放**
- **悬赏工单池**（原子领单、状态流转、`❌ 误判打回`、JSON/CSV 导出）

### 3. 安装为 Agent Skill（推荐）

将 [`skill/questpool-unity`](./skill/questpool-unity) 复制到你的 Agent Skills 目录（例如 `~/.gemini/config/skills/questpool-unity/` 或项目的 `.agent/skills/questpool-unity/`），并设置环境变量 `QUESTPOOL_ENGINE_DIR` 指向本仓库目录。

之后只需在对话中对 Agent 说：
> “用 `questpool-unity` 对当前改动跑一轮 50 步深度扫图，抓到真实 Bug 自动修完并盲测验收。”

### 4. 接入你的 Unity 游戏

参考 [`skill/questpool-unity/references/bridge_protocol.md`](./skill/questpool-unity/references/bridge_protocol.md) 在你的 Unity 开发版或 BepInEx Mod 中暴露轻量级本地 HTTP 桥接端口，即可立即接入。

## 姊妹项目

- 🌐 Web 端视觉实证任务池：**[`questpool-web`](https://github.com/acoustic-solver-lab/questpool-web)**（Playwright + `.webm` 录屏 + F12 报错拦截 + Trace Viewer + 同款悬赏盲测驳回闭环）

## License

[MIT](./LICENSE)
