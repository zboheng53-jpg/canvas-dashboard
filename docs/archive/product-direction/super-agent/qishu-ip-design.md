# 第一代「启迪色」与「启枢 / Qishu」全站 IP 重塑设计规范

> **版本定位**：Gen-1 Production Design Specification（2026-12）<br>
> **适用范围**：原 `Canvas Dashboard` 向「启枢 / Qishu」校园学业与 AI 学习中枢演进（对齐 [`docs/super-agent/roadmap.md`](./roadmap.md)、[`meeting.md`](./meeting.md)、[`meeting02.md`](./meeting02.md)）<br>
> **交付属性**：独立设计资产文档（未修改现行 `tokens.css`、模板与后端代码；所有色值、OKLCH、WCAG 2.1、CVD 矩阵及 6 枚内联 SVG 均已通过 Python 数值与 XML 校验）

---

## 一、广泛调研与实证基线

### 1.1 同济大学与启迪书院一手实证证据

直接抓取解析同济大学启迪书院官网（`https://qdc.tongji.edu.cn/`）、国豪书院官网（`https://ghc.tongji.edu.cn/`）、工程智能研究院（`https://iaie.tongji.edu.cn/`）与同济主页（`https://www.tongji.edu.cn/`）的公开前端资产、院徽图像像素与栏目原典：

1. **启迪书院官方双色院徽与官网色谱实测**
   - **启迪书院官网登录态与下载专区实证**：公开网站未提供免登录的 PDF 版 VIS 手册；经校内实机截图核实，`qdc.tongji.edu.cn` 「下载专区」（`wbtreeid=1127`）存放的是书院教务与学生事务表格（学籍相关文件、免修免听相关文件、成绩复核申请表、竞赛目录、其他），并非 VIS 设计素材包。同时，该登录态页面采用深靛蓝侧栏头 + 暖鎏金选中页签 + 靛紫渐变「查看详情」按钮与回纹分割线，进一步直接印证了路线 A（启迪天枢靛 + 启明金）与启迪书院官网视觉的一脉相承。
   - 但官网已公开正式院徽 `images/droplogo.png`（411×62，左侧圆形双环院徽）与完整改色 CSS：
     - **官方院徽双色实测像素**：深星靛 **`#2F3877` / `#2C3B7C`**（`OKLCH 0.3690 / 0.1071 / 273.8°`，`270.5°–273.8°`）+ 启明品紫 **`#8A2B7D` / `#98297E`**（`333.8°–338.9°`）。
     - **官网 CSS 真实改色基线**（对比兄弟书院模板）：导航/页头/按钮/激活态由国豪紫全量替换为深钴靛 `#000772`（18 处）、**`#363DAA`**（`273.7°`，2 处）、`#070085`（3 处）；栏目标题图使用 `#3040A8 → #4028A0` 钴靛渐变；通知标题图保留**书院鎏金 `#CCAA65` / `#C8A860`**（`83.9°`）；新闻区使用暖浅底 `#F8F0ED`。
   - **国豪书院官网实测**：`ghc.tongji.edu.cn` CSS 明确采用**「国豪紫」`#502F73`**（`OKLCH 0.380 / 0.114 / 303.8°`，34 处）+ 书院鎏金 `#CCAA65`（21 处），目前无公开 PDF VIS 手册。
   - **结论**：启迪书院并非“色彩空白”，而是处于“已有官方院徽双色（`#2F3877` + `#8A2B7D`）与初步官网色（`#000772/#363DAA` + `#CCAA65`），但尚未精炼为命名清晰、符合 WCAG 与深暗 UI 标准的『第一代启迪色』体系”的状态。

2. **校区建筑与历史事实边界（X-Lab 答辩关键避坑）**
   - **西南一楼（国豪书院）**：1954 年由吴景祥、朱亚新、赵汉光设计，列入上海市第四批优秀历史建筑，为同济著名的中式“大屋顶”宿舍楼。
   - **西南二楼（启迪书院）**：建于 1950 年代初的五层传统学生宿舍（校友回忆中曾被称为“黄颜色五层楼”），近年经微更新打造出 2 楼「启智书坊」「家立方·启业坊」「209 党建室与驻楼导师工作站」等现代通透社区空间（室内偏暖木/米白、浅绿绿植与红棕点缀）。
   - **答辩红线**：严禁在任何文案、海报或答辩 PPT 中将西南一楼的“1954 吴景祥优秀历史建筑”误安到西南二楼名下。建筑与空间基因应准确锚定同济四平路校区现代主义秩序与西南二楼「启智书坊」的现代书院阅读社区感。

3. **启迪书院原典与「启」字辈社区矩阵**
   - 据官网《院长寄语》（`yzjy.htm`）与《书院简介》（`syjj.htm`）：
     - 课程体系官方顺序为 **「电、力、算、信、感、控」**。
     - 明确提出**「四大领域知识图谱」**（机器人、工程互联网、智能网联交通、智慧空间，单点知识成网状结构）与**「苏格拉底智能体」**——与启枢从 `Title → Artifact → 学科知识库 → 教学 Agent` 的演进天然同频。
   - 启迪书院现有线下/社区品牌矩阵：**启智书坊**（共享阅读）· **启思畅谈**（驻楼导师工作站）· **启思·润心咖啡馆** · **师启智汇** · **家立方·启业坊** · **启迪专项**。
   - **生态位补全**：**「启枢」**精准补齐该矩阵中长期空缺的**数字学业与 AI 学习中枢**。

---

### 1.2 国内外标杆高校 / 书院标准色体系与治理范式

所有数字基准色经 Python 统一换算至感知均匀的 OKLCH 空间，并对照各校公开 VIS 资料复核印刷参数：

| 高校 / 机构 | 官方色名 | HEX（数字基准） | OKLCH (`L / C / H°`) | 官方 CMYK / Pantone 印刷规范 | 命名范式与治理特征 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **同济大学** | 同济蓝 | `#003366`（CMYK 换算）<br>`#004A98`（常见网页） | `0.3233 / 0.1025 / 253.9°`<br>`0.4190 / 0.1428 / 256.0°` | 常用 `C100 M80 Y0 K20`（另见经典数字近似 `#005BAC` / `#0066CC` `C100 M60 Y0 K0`，以最新版校 VIS 源文件为准） | 校名直称；工科稳健深蓝，但与浙大/复旦/牛津/耶鲁同挤 `254°–261°` |
| **浙江大学** | 求是蓝 | `#003F88` | `0.3805 / 0.1349 / 257.0°` | `C100 M70 Y0 K25`（辅色创新红 `C35 M100 Y100 K0`） | **校训命名**，精神价值与标准色强绑定 |
| **复旦大学** | 复旦蓝 | `#0E419C` | `0.4047 / 0.1576 / 261.2°` | 官方以 RGB `14,65,156` 及 VIS 矢量色卡（`.ase`）统一分发，配复旦红 `204,26,26` | 校名直称，源文件强约束防偏色 |
| **清华大学** | 清华紫 | `#660874` | `0.3722 / 0.1700 / 321.6°` | `Pantone 259 C`，`C65 M100 Y0 K20`，RGB `102,8,116` | 紫白双校色，强占国内高校 `322°` 紫色制高点 |
| **南京大学** | 南大紫 | `#63065F`（参考） | `0.3512 / 0.1537 / 330.4°` | 视校庆/院系 VIS 手册 | 浓厚人文深紫（`330°`） |
| **南开大学** | 青莲紫 | `#711A5F`（参考） | `0.3892 / 0.1431 / 337.7°` | 传统色体系 | **传统物象命名**（「青莲」喻高洁） |
| **北京大学** | 北大红 | `#94070A`（Web）<br>`#8B0012`（RGB 标） | `0.4218 / 0.1684 / 28.1°`<br>`0.4011 / 0.1627 / 25.2°` | `Pantone DS 821 C/U`，`C0 M100 Y100 K45` | 明确区分 RGB/Web 双值，统一商标治理 |
| **上海交通大学** | 交大红 | `#C8161E` | `0.5310 / 0.2064 / 26.7°` | `Pantone P 49-8 C`，`C20 M100 Y100 K0` | 百年历史红，明确区隔西南交大 |
| **同济·国豪书院** | 国豪紫 | `#502F73`（官网 CSS 实测） | `0.3800 / 0.1140 / 303.8°` | 未公开 PDF VIS 手册（官网配书院鎏金 `#CCAA65`） | 驻西南一楼；同辈书院已占深紫心智，启迪主色应避开紫带 |
| **Oxford** | Oxford Blue | `#002147` | `0.2505 / 0.0808 / 254.4°` | `Pantone 282 C/U`，`C100 M80 Y0 K60` | 极深正统蓝搭配严格黑白基底与低饱和辅色阶 |
| **Cambridge** | Cambridge Blue | `#85B09A`（官方 557 C）<br>`#A3C1AD`（历史浅青） | `0.7197 / 0.0563 / 162.3°`<br>`0.7829 / 0.0430 / 156.1°` | **`Pantone 557 C`**（RGB `133,176,154`） | 高明度灰青绿，严禁深色块滥用 |
| **Yale** | Yale Blue | `#00356B` | `0.3324 / 0.1071 / 254.4°` | 定制校色，最近 **`Pantone 289`**，`C100 M75 Y8 K40` | 高度克制的经典深蓝 |
| **Stanford** | Cardinal + **Digital Red** | `#8C1515`（主品牌）<br>`#B1040E`（数字交互） | `0.4136 / 0.1534 / 27.2°`<br>`0.4793 / 0.1939 / 27.7°` | `Pantone 201 C`，`C0 M100 Y65 K34` | **核心范式**：官宣 `Digital Red` 专司 Web 交互与无障碍，不替代 Logo 中的 `Cardinal` |
| **MIT** | MIT Red + **Bright Red** | `#750014`（传承主色）<br>`#FF1423`（亮红）<br>`#8B959E`（银灰） | `0.3550 / 0.1432 / 22.6°`<br>`0.6333 / 0.2521 / 27.0°` | **`Pantone 202 C / 7427 U`**，CMYK `30/100/95/43`；Bright Red `PMS Red 032`；银灰 `7543 C` | **核心范式**：专色、CMYK、数字交互色与 WCAG 对比度同步写入品牌宪法 |

**「第一代官方色」四条治理铁律**：
1. **双层版本命名**：`第一代启迪色 · 启迪天枢靛（Qidi Star-Indigo, Gen-1）`，兼具书院归属、文化意象与未来迭代空间。
2. **Stanford/MIT 式三轨色治理（Heritage Anchor × Light Interactive × Dark Interactive）**：院徽原色 `#2F3877`（`L=0.369`）在暗色卡片 `#191A20` 上仅 `1.61:1` 不可读，因此锁定 `600` 为传承锚点（`#2F3877`）、`500` 为浅色交互主色（`#3E4AB3`）、`450` 为暗色实心按钮轨（`#4F5CD0`）、`400/300` 为暗色前景交互与文字色（`#6D7AEE` / `#A4AEF7`）。
3. **全球高校色轮天然空位在 `274°`**：蓝系名校密集挤在 `254°–261°`，紫系名校及同济国豪书院集中在 `304°–338°`；**启迪院徽主靛 `#2F3877`（`273.8°`）与官网色 `#363DAA`（`273.7°`）恰好共同落在全球高校极稀缺的 `274°` 智算深靛子午线上**。
4. **孵化耦合、开源白标解耦**：通过 CSS 主题层（`data-theme="qidi"` / `"blue"` / `"moss"`）与可拆卸联名组（`<g data-cobrand="tongji-qidi">`）实现“同济启迪默认亮相、开源社区一键去校标”。

---

### 1.3 现代 AI 工作台、学术工具与 DSH 宿主标杆调研

结合外部产品调研与对 [`docs/super-agent/assets/studyhub-reference.png`](./assets/studyhub-reference.png)（`3072×1664`）的 Python 逐像素采样：

| 标杆产品 | 核心色与表面语言（含实测 OKLCH） | 品牌符号与 IP 形态 | 宿主 / 插件与暗色协同机制 | 对「启枢 / Qishu」的直接借鉴 |
| :--- | :--- | :--- | :--- | :--- |
| **Linear** | `#5E6AD2`（`0.5674 / 0.1585 / 275.2°`）+ `#08090A` / `#141516` 冷炭暗底 + 1px 细线 | 极简几何斜切圆；**无卡通吉祥物**，以光学精密度建立识别 | 用 LCH 感知均匀色空间程序化生成高对比主题 | Linear `#5E6AD2`（`275.2°`）与启迪院徽 `#2F3877`（`273.8°`）仅差 `1.4°`，证明深靛轴天生契合高密度工作台 |
| **Raycast** | 深炭暗底 `#07080A` + 高亮珊瑚红 `#FF6363` | 锐利几何折翼；命令面板优先 | 要求插件提供高分 PNG 且适配暗色变体 | 区分「宿主侧栏绝对克制融入」与「独立 App / PWA 图标品牌张力」 |
| **Notion / Notion AI** | 极净纸白 / 深灰基底，信息区近零品牌色噪点 | 黑白极简标 + **Notion Faces** 模块化矢量头像 | 高频列表与表格零插画；人文趣味收束于欢迎页与个人名片 | **内外分层铁律**：待办行与课表绝不塞插画，陪伴 IP 只居外层 |
| **Claude / Claude Code** | 暖赤陶 `#D97757`（`38.8°`）+ 暖纸底 + 衬线/无衬线混排 | 几何星芒做产品标；CLI 衍生像素小生物 **Clawd** | Clawd 严格停留在 CLI 启动页与周边，不侵入正文与 Diff | **最佳外层 IP 范本**：几何主标进核心 UI，轻量器灵 IP 居外层与周边 |
| **Perplexity** | 深青碧 `#20808D`（`208.5°`）+ 暖白纸面 | 几何棱镜标；引用溯源优先 | 单色线框侧栏 + 低噪学术信息流 | 学术工作台第一情绪是「冷静、可溯、零废话」 |
| **Obsidian** | 晶紫 `#7C3AED`（`293.0°`）+ 黑曜石底 | 多面体紫晶标；本地优先知识库 | 完整 CSS 变量体系支持社区主题无缝换肤 | 支撑启枢从同济启迪版平滑演进为开源白标版 |
| **Craft / Arc** | 磨砂层次、克制微动效；Arc 通过 `--arc-palette-*` 向页面注入宿主色 | 靠空间情绪与卡片质感形成记忆 | 插件/页面主动贴合宿主色板 | 启枢作为 DSH 插件应主动贴合宿主暗灰，禁止生硬白底 iframe |
| **DeepSeek & DSH 宿主** | DeepSeek 蓝 `#4D6BFE`（`269.6°`）；**实测 `studyhub-reference.png`**：侧栏纯中性炭灰 **`#1B1B1C`**、激活胶囊 **`#2D2D2E`**、新会话钮 **`#43454A`**、主区底 **`#161412`**、顶栏横幅 **`#252524`**、StudyHub CTA **`#C93D22`**（`32.9°`，朱红赤陶系） | 主品牌蓝鲸；**DSH 侧栏全部使用 16–20px 单色线框图标**（`StudyHub`、`插件`、`自动化任务`、`默认工作区`），右上状态为 `学习库: huiyan \| 已连接` | 侧栏零彩色干扰，插件主区温和显色 | **DSH 接入硬规范**：启枢侧栏图标必须为 `currentColor` 线框；暗色侧栏与 `#1B1B1C` 同色衔接，启迪靛 `#4F5CD0`/`#6D7AEE`（`274°`）与 StudyHub `#C93D22`（`33°`）成**一冷一暖双星互补** |
| **HKUDS DeepTutor** | 开源学术 AI 辅导工作台 | 多引擎 RAG + 知识图谱 + 持久记忆 | 学科资料库 + 原页引用溯源 | 与 [`roadmap.md`](./roadmap.md) 及 [`meeting02.md`](./meeting02.md)「从 Title 走向 Artifact 与学科工作区」完全同频 |

---

### 1.4 「启」「枢」「启迪」「天枢」字源、典籍与视觉符号学

1. **「启」（推户开扉，不愤不启）**：甲骨文从「户」（单扇门）从「又」（手），本义用手推开门扉；《说文·户部》「启，开也」，《说文·攴部》「啟，教也……《论语》曰：‘不愤不启。’」——化为**右上敞开的建筑单扉门框**，象征推开 Canvas、好课、智学盟、智慧树、课堂派、同济 OJ 六大平台围墙。
2. **「迪」与「启迪」（引道启智，开而弗达）**：《说文·辵部》「迪，道也」。典出**《尚书·商书·太甲上》**「旁求俊彦，启迪后人」（启迪书院院名本源）；呼应《礼记·学记》「道而弗牵，强而弗抑，开而弗达」——确立阶段 C 教学 Agent 核心伦理：**启发引导而非替写代交**。
3. **「枢」与「天枢」（环中应无穷，北斗第一星）**：
   - 建筑器物：《说文·木部》「樞，户枢也」；《吕氏春秋·尽数》「户枢不蝼」喻系统常转常新。
   - 哲学本体：**《庄子·齐物论》**「彼是莫得其偶，谓之道枢。**枢始得其环中，以应无穷。**」——精准映射启枢架构使命：**以单一事实底座（Single Source of Truth）居于“环中”，统一响应 Web、DSH、MCP、QQ/iLink 多端变化**。
   - 天文定位：《史记·天官书》载北斗第一星名**「天枢」**（大熊座 α 星），为斗杓运转与定位基准——化为徽标右上的**四角启明金星芒**。
4. **核心几何母题 ——「门启环枢 · 天枢折光」**：
   - ① 右上敞开的单扉建筑框（兼具「启」字门户与英文字母 **`Q`** 轮廓）；
   - ② 居中同心「环中」圆轴 + 右下 `45°` 枢键出锋；
   - ③ 右上豁口处的四角启明金「天枢星芒」。

---

### 1.5 商标与重名碰撞审计（开源与商业化避险）

公开检索已确认科技/AI 领域存在 **5 个直接叫「启枢」的实体**及若干同名开源项目：

| 冲突实体 | 领域 / 产品 | 风险等级 | 规避要求 |
| :--- | :--- | :--- | :--- |
| **启枢 AI（GIBIRA，`gibira.com`）** | 面向**建筑工程与泛工业**的 AI 专业作业系统，旗舰框架直呼 **`GIBIRA Harness`** | **极高**（同济王牌建筑工程 + `Harness` 双关键词精准撞车） | **严禁使用 `启枢 Harness` 或 `qishu-harness` 作为产品主名 / 仓库名** |
| **启枢智能（KRoute，`kroute.cc`）** | AI 大模型 API 聚合与路由平台 | 中 | 明确锚定「高校学业 / AI 学习中枢」品类 |
| **上海北门启枢（`norgateai.com`）** | 上海本地 AI 软件服务商（VideoSyncMaster） | 中 | 同城重名，后续需核查第 9/41/42 类商标 |
| **讯蜂科技「启枢」平台（`xfsec.com.cn`）** | 企业资产大数据 AI 智管平台 | 低–中 | 对外始终携带学业垂直限定副标 |
| **启枢科技（`qishusolution.com`）& 九江启枢科技** | 软件技术服务公司 | 低 | 开源阶段强化 `Qishu Academic` 辨识 |
| **GitHub `wuyw/qishu`** | 量化框架仓库 | 中 | 开源仓库已定稿采用 **`qishu-hub`（Qishu Hub）**，避免裸名 `qishu` |

---

## 二、第一代「启迪色」完整生产级规范

### 2.1 三套备选路线决策矩阵与主选推荐

现行 [`frontend/assets/css/tokens.css`](../../../../frontend/assets/css/tokens.css) 默认主色 `--accent: #0071e3`（`256.2°`）与 `--color-source-zhixuemeng: #4078c8`（`257.6°`）、`--color-source-ketangpai: #2e7bee`（`258.8°`）仅差 `1.4°–2.6°`，视觉拥挤。经全色轮扫描，启迪双色院徽的 `#2F3877`（`273.8°`）与 `#8A2B7D`（`333.8°`）恰好位于避开 6 平台与 3 语义色的 `274°–334°` 走廊两端。

| 维度 | **Route A（主选推荐）：启迪天枢靛**<br>Qidi Star-Indigo | **Route B（备选）：启迪曙梅紫**<br>Qidi Dawn-Plum | **Route C（备选）：启迪玄霁青**<br>Qidi Precision Teal-Slate |
| :--- | :--- | :--- | :--- |
| **核心色相轴** | `H ≈ 274°`（配 ≤ 5%–8% 礼仪色「启明金」`#CCAA65`） | `H ≈ 334°`（配深靛 `#2F3877`） | `H ≈ 220°–230°`（配暖灰中性面） |
| **官方血统** | **100% 锁定**：`600` 即院徽主色 `#2F3877`（`273.8°`），`500` 承袭官网 `#363DAA`（`273.7°`） | `600` 锁定院徽辅色 `#8A2B7D`（`333.8°`） | 脱离现有院徽色系，偏工程冷青 |
| **高校 / 校内区隔** | **最优**：距蓝系名校（`254°–261°`）`+18°`，距国豪紫（`304°`）/ 清华紫（`322°`）`30°–48°` | **风险较高**：易与同济国豪紫及清华紫视觉混淆 | 避开蓝紫扎堆区，但缺乏书院一眼识别度 |
| **DSH 暗色协同** | **极佳**：与 Linear（`275.2°`）同轴，暗卡 `#191A20` 衔接 DSH `#1B1B1C`，与 StudyHub 赤陶 `#C93D22` 冷暖互补 | 高饱和梅紫在高频行长看易疲劳，暗底贴近逾期红 | 冷静克制，适合未来纯开源白标皮肤 |
| **Machado 2009 全色觉（CVD）** | **唯一浅/深双模零塌陷**：Light `500` 对 6 平台全模 `≥ 0.109`；Dark `400` (`#6D7AEE`) 对 3 语义全模 `≥ 0.100`，全表最小 `0.077`（无 `<0.05` 混淆） | **暗色严重塌陷**：`400` (`#C867B6`) 对 Canvas (`0.035`, T)、Danger (`0.043`, T)、Project (`0.045`, D) 均 `<0.05`；`300` (`#DC96CE`) 对 ZXM (`0.035`, P)、Warning (`0.035`, T) 塌陷 | **浅/深双模塌陷**：Light `500` (`#166E8E`) 对 Success (`0.022`, T) 塌陷；Dark `400` (`#47A2C0`) 对 ZXM (`0.025`, T)、Project (`0.027`, D)、KTP (`0.029`, T)、TJOJ (`0.032`, T) 均塌陷 |

**主选决策**：正式推荐 **Route A「第一代启迪色 · 启迪天枢靛（Qidi Star-Indigo）」+ ≤ 5%–8% 礼仪色「启明金（Qidi Dawn Gold `#CCAA65`）」**。它在官方血统、校内区分度、工程耐看度与浅/深全色觉安全上为唯一全优解；**注**：`274°` 与 DeepSeek `#4D6BFE`（`269.6°`）同属冷靛大类，需靠**更沉稳的矿物彩度（`C≈0.107–0.165` vs DeepSeek `0.220`）+ 启明金天枢星芒**在 `dsh` 内建立品牌区隔。

---

### 2.2 三套路线完整 11 级色阶规范（Python 实测验证）

> OKLCH 由 sRGB HEX 精确计算；CMYK 为理论换算值（实印 GCR 建议见 2.4 节）；WCAG 2.1 等级：`AAA ≥ 7.0`、`AA ≥ 4.5`、`AA-UI ≥ 3.0`、`Deco < 3.0`。

#### Route A（主选推荐）：启迪天枢靛 · Qidi Star-Indigo（DSH 协调暗卡 `#191A20`，侧栏 `#1B1B1C`）

| 阶位 | HEX | RGB | OKLCH (`L`, `C`, `H`) | CMYK (`C/M/Y/K`) | vs `#FFFFFF` | vs `#191A20` | 角色定位 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **50** | `#F2F3FC` | `242, 243, 252` | `0.9660, 0.0120, 281.1°` | `4 / 4 / 0 / 1` | `1.11:1` (Deco) | `15.70:1` (**AAA**) | 浅色极淡主色调底、浮层底 |
| **100** | `#E4E7F9` | `228, 231, 249` | `0.9310, 0.0245, 278.4°` | `8 / 7 / 0 / 2` | `1.23:1` (Deco) | `14.13:1` (**AAA**) | 浅色胶囊底、柔底按钮按下态 |
| **200** | `#C8CEFA` | `200, 206, 250` | `0.8612, 0.0614, 278.9°` | `20 / 18 / 0 / 2` | `1.54:1` (Deco) | `11.29:1` (**AAA**) | 浅色主按钮描边、空状态柔线 |
| **300** | `#A4AEF7` | `164, 174, 247` | `0.7705, 0.1050, 277.6°` | `34 / 30 / 0 / 3` | `2.11:1` (Deco) | `8.24:1` (**AAA**) | **暗色文字链接 (`--accent-ink`)**、柔底按钮文字、Toast 操作字 |
| **400** | `#6D7AEE` | `109, 122, 238` | `0.6263, 0.1726, 275.4°` | `54 / 49 / 0 / 7` | `3.70:1` (AA-UI) | `4.69:1` (**AA**)<br>*(vs `#1B1B1C`: `4.65:1` AA)* | **暗色前景交互与焦点色 (`--accent` / `--color-action`)** |
| **450\*** *(暗色实心轨)* | `#4F5CD0` | `79, 92, 208` | `0.5296, 0.1776, 273.8°` | `62 / 56 / 0 / 18` | `5.56:1` (**AA**) | `3.12:1` (**AA-UI**)<br>*(vs `#1B1B1C`: `3.09:1` AA-UI)* | **暗色实心白字按钮 (`--color-action-solid` / `--btn-primary-bg`)**，与院徽同相 `273.8°` |
| **500** | `#3E4AB3` | `62, 74, 179` | `0.4625, 0.1654, 273.1°` | `65 / 59 / 0 / 30` | `7.41:1` (**AAA**) | `2.34:1` (Deco) | **浅色数字主交互色 (`--accent` / `--color-action`)**，白字达 AAA |
| **600** | `#2F3877` | `47, 56, 119` | `0.3690, 0.1071, 273.8°` | `61 / 53 / 0 / 53` | `10.75:1` (**AAA**) | `1.61:1` (Deco) | **第一代启迪色·传承锚定主色**（100% 锁定院徽原色）；浅色 `--accent-ink` / `--color-action-hover` |
| **700** | `#252C62` | `37, 44, 98` | `0.3192, 0.0949, 274.2°` | `62 / 55 / 0 / 62` | `13.00:1` (**AAA**) | `1.34:1` (Deco) | 浅色按下态 (`--color-action-active`)、印刷正文大字 |
| **800** | `#1C214B` | `28, 33, 75` | `0.2689, 0.0771, 274.9°` | `63 / 56 / 0 / 71` | `15.35:1` (**AAA**) | `1.13:1` (Deco) | 图标深端渐变、答辩封面/海报深底 |
| **900** | `#141838` | `20, 24, 56` | `0.2253, 0.0616, 275.0°` | `64 / 57 / 0 / 78` | `17.25:1` (**AAA**) | `1.01:1` (Deco) | 器灵面板内腔、深靛徽章底 |
| **950** | `#0D1024` | `13, 16, 36` | `0.1822, 0.0411, 275.1°` | `64 / 56 / 0 / 86` | `18.81:1` (**AAA**) | `1.08:1` (Deco) | 极深靛黑（印刷满版烫金底；压 `#6D7AEE` 达 `5.08:1` AA） |

**Route A 礼仪辅色 —— 启明金（Qidi Dawn Gold，界面占比严格 `≤ 5%–8%`）**：
- **官方礼仪金 `#CCAA65`**（RGB `204,170,101`，OKLCH `0.7534, 0.0964, 83.9°`，CMYK `0/17/50/20`）：直采启迪官网金色；压 `#2F3877` 达 **`4.87:1` AA**，压 `#191A20` 达 **`7.86:1` AAA**；白底仅 `2.21:1`，**严禁作浅底文字**。
- **暗底高光金 `#DBC07E`**（RGB `219,192,126`，OKLCH `0.8160, 0.0899, 88.1°`）：压 `#191A20` 达 **`9.80:1` AAA**，用于暗色星芒与里程碑高亮。
- **浅底古铜文字金 `#846526`**（RGB `132,101,38`，OKLCH `0.5256, 0.0913, 81.2°`）：压 `#FFFFFF` **`5.43:1` AA**、压 `--page (#F3F4F9)` **`4.94:1` AA**、压侧栏 `#ECEEF6` **`4.68:1` AA**，仅用于极少数礼仪印章小字（与 `--amber: #b07208` 警告色严格隔离）。

#### Route B（备选）：启迪曙梅紫 · Qidi Dawn-Plum（DSH 暗卡 `#1C191E`）

| 阶位 | HEX | RGB | OKLCH (`L`, `C`, `H`) | CMYK (`C/M/Y/K`) | vs `#FFFFFF` | vs `#1C191E` | 角色定位 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **50** | `#FCF2F9` | `252, 242, 249` | `0.9709, 0.0141, 336.1°` | `0 / 4 / 1 / 1` | `1.09:1` (Deco) | `15.91:1` (AAA) | 浅色极淡底 |
| **100** | `#F7E2F2` | `247, 226, 242` | `0.9343, 0.0310, 334.0°` | `0 / 9 / 2 / 3` | `1.23:1` (Deco) | `14.18:1` (AAA) | 浅色胶囊底 |
| **200** | `#ECC2E3` | `236, 194, 227` | `0.8604, 0.0643, 333.6°` | `0 / 18 / 4 / 7` | `1.57:1` (Deco) | `11.09:1` (AAA) | 浅色描边 |
| **300** | `#DC96CE` | `220, 150, 206` | `0.7596, 0.1107, 334.0°` | `0 / 32 / 6 / 14` | `2.26:1` (Deco) | `7.70:1` (AAA) | 暗色文字链接 |
| **400** | `#C867B6` | `200, 103, 182` | `0.6529, 0.1563, 334.6°` | `0 / 48 / 9 / 22` | `3.46:1` (AA-UI) | `5.03:1` (AA) | 暗色交互色（*暗色 CVD 塌陷*） |
| **500** | `#A33A94` | `163, 58, 148` | `0.5286, 0.1735, 333.8°` | `0 / 64 / 9 / 36` | `5.85:1` (AA) | `2.97:1` (Deco) | 浅色数字交互色 |
| **600** | `#8A2B7D` | `138, 43, 125` | `0.4626, 0.1602, 333.8°` | `0 / 69 / 9 / 46` | `7.71:1` (AAA) | `2.26:1` (Deco) | 锁定启迪院徽辅色 |
| **700** | `#6E2164` | `110, 33, 100` | `0.3940, 0.1359, 333.4°` | `0 / 70 / 9 / 57` | `10.17:1` (AAA) | `1.71:1` (Deco) | 浅色按下态 |
| **800** | `#54194C` | `84, 25, 76` | `0.3285, 0.1097, 333.6°` | `0 / 70 / 10 / 67` | `12.96:1` (AAA) | `1.34:1` (Deco) | 深梅紫底 |
| **900** | `#3D1237` | `61, 18, 55` | `0.2682, 0.0851, 333.5°` | `0 / 70 / 10 / 76` | `15.67:1` (AAA) | `1.11:1` (Deco) | 深紫墨底 |
| **950** | `#260B23` | `38, 11, 35` | `0.2053, 0.0592, 331.9°` | `0 / 71 / 8 / 85` | `18.19:1` (AAA) | `1.05:1` (Deco) | 极暗紫黑 |

#### Route C（备选）：启迪玄霁青 · Qidi Precision Teal-Slate（DSH 暗卡 `#171B1D`）

| 阶位 | HEX | RGB | OKLCH (`L`, `C`, `H`) | CMYK (`C/M/Y/K`) | vs `#FFFFFF` | vs `#171B1D` | 角色定位 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **50** | `#EFF7FA` | `239, 247, 250` | `0.9710, 0.0094, 222.1°` | `4 / 1 / 0 / 2` | `1.08:1` (Deco) | `15.98:1` (AAA) | 浅色极淡底 |
| **100** | `#DCEEF4` | `220, 238, 244` | `0.9376, 0.0207, 219.7°` | `10 / 2 / 0 / 4` | `1.19:1` (Deco) | `14.52:1` (AAA) | 浅色胶囊底 |
| **200** | `#B5DCE8` | `181, 220, 232` | `0.8704, 0.0441, 218.4°` | `22 / 5 / 0 / 9` | `1.46:1` (Deco) | `11.86:1` (AAA) | 浅色描边 |
| **300** | `#7FC2D8` | `127, 194, 216` | `0.7771, 0.0746, 220.7°` | `41 / 10 / 0 / 15` | `1.98:1` (Deco) | `8.76:1` (AAA) | 暗色文字链接 |
| **400** | `#47A2C0` | `71, 162, 192` | `0.6694, 0.0963, 222.8°` | `63 / 16 / 0 / 25` | `2.92:1` (Deco) | `5.94:1` (AA) | 暗色交互色（*D/T 双塌陷*） |
| **500** | `#166E8E` | `22, 110, 142` | `0.5045, 0.0921, 228.5°` | `85 / 23 / 0 / 44` | `5.75:1` (AA) | `3.02:1` (AA-UI) | 浅色数字交互色（*T 塌陷*） |
| **600** | `#105671` | `16, 86, 113` | `0.4256, 0.0784, 229.9°` | `86 / 24 / 0 / 56` | `8.10:1` (AAA) | `2.14:1` (Deco) | 工程青主锚点 |
| **700** | `#0D455B` | `13, 69, 91` | `0.3669, 0.0664, 229.8°` | `86 / 24 / 0 / 64` | `10.40:1` (AAA) | `1.67:1` (Deco) | 浅色按下态 |
| **800** | `#0A3648` | `10, 54, 72` | `0.3133, 0.0558, 230.4°` | `86 / 25 / 0 / 72` | `12.85:1` (AAA) | `1.35:1` (Deco) | 深青底 |
| **900** | `#082836` | `8, 40, 54` | `0.2613, 0.0448, 231.0°` | `85 / 26 / 0 / 79` | `15.36:1` (AAA) | `1.13:1` (Deco) | 深海青底 |
| **950** | `#051923` | `5, 25, 35` | `0.2022, 0.0331, 232.4°` | `86 / 29 / 0 / 86` | `17.95:1` (AAA) | `1.04:1` (Deco) | 极暗青黑 |

---

### 2.3 `frontend/assets/css/tokens.css` 语义 Token 映射表与架构红线（Route A）

#### CSS 架构守卫红线（依据 `tests/test_css_architecture.py`）
1. **唯一 `:root` 定义源与 `set(overrides) <= set(names)`**：所有新增变量（`--color-qidi-gold`、`--color-qidi-gold-ink`、`--color-action-solid`、`--theme-preview-qidi`）**必须声明在基座 `:root {}` 内**，否则单测直接失败。
2. **六块 `:root` 层叠顺序（严禁打乱，防同优先级 `(0,2,0)` 浅色反向覆盖深色）**：
   1. `:root`（Qidi Light 默认）
   2. `:root[data-theme="blue"]`（Blue Light，保留兼容与开源中立皮肤）
   3. `:root[data-theme="moss"]`（Moss Light）
   4. `:root[data-resolved-scheme="dark"]`（Qidi Dark 默认，与 DSH `#1B1B1C` 同步）
   5. `:root[data-theme="blue"][data-resolved-scheme="dark"]`（Blue Dark）
   6. `:root[data-theme="moss"][data-resolved-scheme="dark"]`（Moss Dark）
3. **字体与动效禁令**：延续 `Geist` + `Noto Serif SC`；禁止 `!important`、`transition: all` 及黑名单字体。

#### Route A 全量语义 Token 映射

| `tokens.css` 语义变量 | Light（默认 `:root`） | Dark（`:root[data-resolved-scheme="dark"]`） | 实测对比度与工程说明 |
| :--- | :--- | :--- | :--- |
| `--page` | `#f3f4f9` | `#141519` | 同步写入 `appearance.js` `THEME_COLOR_META['qidi:light' / 'qidi:dark']` |
| `--surface` | `#ffffff` | `#191a20` | 主卡片表面，贴合 DSH 暗色宿主 |
| `--color-navigation-surface` | `#eceef6` | `#1b1b1c` | **深色侧栏与 DSH 原生 `#1B1B1C` 100% 同色** |
| `--color-mobile-header` | `rgba(243, 244, 249, 0.88)` | `rgba(20, 21, 25, 0.88)` | 移动端毛玻璃顶栏 |
| `--color-surface-subtle` / `-elevated` | `#f6f7fc` / `#ffffff` | `#20222b` / `#22242e` | 次级面 / 弹窗浮层 |
| `--color-surface-inset` / `-hover` | `#e8ebf4` / `#ffffff` | `#111216` / `#262834` | 输入槽 / 悬停面 |
| `--ink` | `#16192b` | `#eff1f8` | 浅 `17.38:1` AAA / 深 `15.38:1` AAA |
| `--ink-2` | `#4e556b` | `#a5abc0` | 浅 `7.41:1` AAA / 深 `7.59:1` AAA |
| `--ink-3` | **`#616980`** | **`#858ca4`** | 浅对白 `5.47:1`、对 `--page` `4.98:1`、对侧栏 `4.72:1` **全 AA**；深对 `#191a20` `5.19:1`、对 `#1b1b1c` `5.15:1`、对 `#20222b` `4.74:1`、对 `#22242e` `4.62:1` **全 AA** |
| `--line` / `--line-soft` | `rgba(22,25,43,0.085)` / `rgba(22,25,43,0.05)` | `rgba(255,255,255,0.08)` / `rgba(255,255,255,0.05)` | 1px 精密分割线 |
| `--color-border-strong` / `--color-card-border-hover` | `rgba(22,25,43,0.16)` / `rgba(22,25,43,0.14)` | `rgba(255,255,255,0.16)` / `rgba(255,255,255,0.14)` | 强调边框与卡片悬停边 |
| `--color-sidebar-active-bg` / `-shadow` | `#ffffff` / `0 1px 3px rgba(22,25,43,0.07), 0 0 0 0.5px rgba(22,25,43,0.04)` | `rgba(109,122,238,0.14)` / `inset 0 1px 0 rgba(164,174,247,0.12), 0 2px 8px rgba(0,0,0,0.28)` | 暗色与 DSH 激活胶囊质感统一 |
| `--color-pill-bg` / `-border` / `-text` | `#eceef6` / `rgba(22,25,43,0.08)` / `#4b5268` | `#22242e` / `rgba(255,255,255,0.09)` / `#a5abc0` | 浅 `6.70:1` AA / 深 `6.76:1` AA |
| `--accent` / `--color-action` | `#3e4ab3` (500) | `#6d7aee` (400) | 浅 `7.41:1` AAA / 深对 `#191a20` `4.69:1` AA、对 `#1b1b1c` `4.65:1` AA |
| `--color-action-solid` *(新增)* / `--btn-primary-bg` | `#3e4ab3` (500) | **`#4f5cd0` (450)** | 浅白字 `7.41:1` AAA；**深白字 `5.56:1` AA 且对 `#191a20` `3.12:1` AA-UI**（解决白字与暗卡双达标，适配实心主按钮及白字徽标底） |
| `--accent-soft` / `--color-action-soft` | `rgba(62, 74, 179, 0.09)` | `rgba(109, 122, 238, 0.15)` | 轻交互选中底 |
| `--accent-ink` | `#2f3877` (600) | `#a4aef7` (300) | 浅对白 `10.75:1` AAA（对柔底 `9.39:1` AAA）/ 深对 `#191a20` `8.24:1` AAA |
| `--color-action-hover` | `#2f3877` (600) | `#7c88f2` | 浅白字 `10.75:1` AAA；深对 `.ui-checkbox:checked:hover` 白钩 `3.15:1` AA-UI，对柔底文字 `4.84:1` AA |
| `--color-action-active` | `#252c62` (700) | `#a4aef7` (300) | 100% 落于 11 级色阶内，零杂色 |
| `--color-action-soft-hover` / `-border` | `rgba(62,74,179,0.14)` / `rgba(62,74,179,0.24)` | `rgba(109,122,238,0.22)` / `rgba(109,122,238,0.34)` | 同步映射到 `--color-primary-border` 与 `--color-primary-soft-hover`（消除旧蓝残留） |
| `--color-qidi-gold` *(新增)* | `#ccaa65` | `#dbc07e` | 仅限徽标星芒、空态光点、答辩细线；深底 `9.80:1` AAA |
| `--color-qidi-gold-ink` *(新增)* | `#846526` | `#dbc07e` | 浅对白 `5.43:1`、对 `--page` `4.94:1`、对侧栏 `4.68:1` **全 AA** |
| `--button-primary-bg` / `-hover` / `-active` | `#f7f8fe` / `#eef0fc` / `#e4e7f9` | `rgba(109,122,238,0.16)` / `rgba(109,122,238,0.24)` / `rgba(109,122,238,0.30)` | 延续项目轻量近白主按钮风格 |
| `--button-primary-border` / `-hover` | `#c8cefa` / `#a4aef7` | `rgba(109,122,238,0.36)` / `rgba(164,174,247,0.54)` | 边框阶位对齐 200 / 300 |
| `--button-primary-text` | `#2f3877` (600) | `#a4aef7` (300) | 浅 `10.15:1` AAA / 深合成底 `6.76:1` AA+ |
| `--control-bg` / `-hover` / `-border` / `-border-hover` | `#ffffff` / `#fafbfe` / `rgba(22,25,43,0.13)` / `rgba(22,25,43,0.22)` | `#13141a` / `#191b23` / `#2c3040` / `#424861` | 暗色输入框低噪中性 |
| `--control-focus-border` / `-shadow` | `#3e4ab3` / `0 0 0 3.5px rgba(62,74,179,0.18)` | `#6d7aee` / `0 0 0 3px rgba(109,122,238,0.24)` | 焦点态统一 |
| `--color-focus-ring` / `--color-focus-outline` | `rgba(62,74,179,0.22)` / `rgba(62,74,179,0.68)` | `rgba(109,122,238,0.24)` / `rgba(164,174,247,0.75)` | 键盘无障碍焦点环 |
| `--color-info` / `-soft` / `-border` | `#325f9e` / `#eef3fb` / `#c8d9f0` | `#7ca8e8` / `rgba(124,168,232,0.12)` / `rgba(124,168,232,0.26)` | 浅 `5.77:1` AA / 深 `7.13:1` AAA |
| `--color-empty-halo` / `-ring` / `-surface` | `rgba(62,74,179,0.075)` / `rgba(62,74,179,0.14)` / `#ffffff` | `rgba(109,122,238,0.10)` / `rgba(109,122,238,0.20)` / `#20222b` | 驱动全部 `72×64` 空状态微 IP SVG |
| `--color-empty-stroke-soft` / `-stroke` / `-accent` / `-accent-soft` | `#c8cefa` / `#6d7aee` / `#3e4ab3` / `#a4aef7` | `#343a5e` / `#6d7aee` / `#8e99f4` / `#5560b8` | 双模空态线条清晰无发虚 |
| `--color-glass` / `-hover` / `-border` / `-divider` | `rgba(255,255,255,0.84)` / `0.96` / `rgba(218,223,238,0.88)` / `rgba(218,223,238,0.65)` | `rgba(25,26,32,0.86)` / `rgba(32,34,43,0.95)` / `rgba(54,58,74,0.68)` / `rgba(54,58,74,0.48)` | 浮层磨砂微靛化 |
| `--shadow-mobile-accent` / `--btn-primary-shadow` | `0 2px 10px rgba(62,74,179,0.16)` / `inset 0 1px 0 rgba(255,255,255,0.3), 0 3px 12px rgba(62,74,179,0.22)` | `0 2px 10px rgba(0,0,0,0.32)` / `inset 0 1px 0 rgba(255,255,255,0.06), 0 3px 12px rgba(0,0,0,0.28)` | 清除旧 `#0071e3` / `#2f6fe4` 阴影残留 |
| `--color-schedule-today-bg` / `-header` | `#f5f6fe` / `#eef0fc` | `rgba(109,122,238,0.06)` / `rgba(109,122,238,0.12)` | 课表今日高亮列 |
| `--color-toast-bg` / `--color-toast-action` | `#1b1f38` / `#a4aef7` | `#22242e` / `#a4aef7` | 浅 `7.68:1` AAA / 深 `7.34:1` AAA |
| `--color-nav-hover` / `--color-progress-track` / `--color-scrollbar-thumb` | `#e6e9f5` / `#e5e8f4` / `#c5cbde` | `#22242e` / `#252834` / `#383d50` | 导航与进度条中性微靛化 |
| `--avatar-bg` / `-ring` / `--badge-bg` / `--badge-moon` | `#eceef8` / `#e4e7f9` / `#1c214b` / `#a4aef7` | `#232634` / `#2f3347` / `#252838` / `#a4aef7` | 侧栏头像与昼夜徽章 |
| `--theme-preview-qidi` *(新增)* | `linear-gradient(135deg, #f3f4f9 50%, #2f3877 50%)` | `linear-gradient(135deg, #191a20 50%, #6d7aee 50%)` | 供 `.ui-theme-swatch--qidi` 与 `.guide-theme__swatch--qidi` |
| 6 平台来源色 & 3 语义状态色 | **保持现有校准值不变** | **保持现有校准值不变** | 品牌色严禁覆盖平台来源色或逾期/预警/成功语义 |

---

### 2.4 60/30/10 配比法则、数字/印刷双轨规范与 CVD 色觉无障碍验证

1. **60 / 30 / 10 视觉配比**
   - **60% 中性画布**：浅色 `#F3F4F9` + `#FFFFFF`；深色 `#141519` + `#191A20` + DSH `#1B1B1C`。
   - **30% 墨色层级与结构线**：`--ink` / `--ink-2` / `--ink-3` + 1px `--line` + 低面积 6 平台来源胶囊。
   - **10% 启迪品牌色**（7%–8% 启迪天枢靛 + ≤ 2%–3% 启明金）：主 CTA、激活导航、焦点环、徽标与空态微标。

2. **数字与印刷双轨规范（Route A 核心三色）**

| 色标 | 用途 | HEX | sRGB | OKLCH | 印刷四色 CMYK（GCR 实印建议） | Pantone 视觉近似参考\* |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **启迪原靛 (600)** | 院徽、证书、答辩主色、烤漆徽章 | `#2F3877` | `47, 56, 119` | `0.3690 0.1071 273.8°` | 理论 `61/53/0/53`；铜版纸专印建议 **`C95 M84 Y12 K15`**（防 K 墨发灰） | **Pantone 2756 C / 2746 C** 区间 |
| **启迪交互靛 (500)** | 浅色 Web 主交互、App 图标高光 | `#3E4AB3` | `62, 74, 179` | `0.4625 0.1654 273.1°` | 理论 `65/59/0/30`；铜版纸建议 **`C86 M75 Y0 K0`** | **Pantone 2726 C / 2736 C** 区间 |
| **启明金 (Accent)** | 烫金工艺、徽标星芒、暗底里程碑 | `#CCAA65` | `204, 170, 101` | `0.7534 0.0964 83.9°` | 理论 `0/17/50/20`；四色建议 **`C18 M28 Y66 K4`**，实体物料优先哑光烫金 | **Pantone 872 C（金属金）/ 4017 C** 区间 |

> \* **签样说明**：以上 Pantone 色号为 sRGB/OKLab 视觉近似区间；实体印刷、烤漆徽章与织物丝印投产前须在实体 Pantone Formula Guide 色卡 D65 标准光源下最终签样。

3. **CVD 色觉缺陷可区分性验证（Machado 2009 主矩阵，`severity=1.0`，OKLab `ΔE_OK`）**
   - 判定标准：`≥ 0.10` 明确可分；`0.07–0.10` 配合文字双编码安全；`< 0.05` 高混淆风险。

| 对比目标（现有 `tokens.css` 固定色） | Light 主交互 `#3E4AB3` (N / P / D / T) | Light 传承靛 `#2F3877` (N / P / D / T) | Dark 主交互 `#6D7AEE` (N / P / D / T) |
| :--- | :--- | :--- | :--- |
| **Canvas**（`--src-canvas #c4564f` / `--color-source-canvas #c45b55` / Dark `#cc7e79`） | `#c4564f`: `0.287/0.208/0.281/0.295`<br>`#c45b55`: `0.285/0.207/0.282/0.291` | `#c4564f`: `0.304/0.207/0.306/0.338`<br>`#c45b55`: `0.306/0.214/0.310/0.338` | `0.229 / 0.197 / 0.238 / 0.230` |
| **好课**（`#2f8a64` / `#5eb38a`） | `0.249 / 0.237 / 0.225 / 0.118` | `0.266 / 0.266 / 0.253 / 0.212` | `0.247 / 0.235 / 0.227 / 0.096` |
| **智学盟**（`#4078c8` / `#6ea0df`） | `0.122 / 0.124 / 0.109 / 0.119` | `0.210 / 0.222 / 0.204 / 0.220` | `0.107 / 0.110 / 0.108 / 0.077` |
| **智慧树**（`#c48a2c` / `#d4a052`） | `0.358 / 0.323 / 0.370 / 0.292` | `0.383 / 0.347 / 0.403 / 0.363` | `0.304 / 0.286 / 0.321 / 0.234` |
| **课堂派**（`#2e7bee` / `#69a2ed`） | `0.145 / 0.150 / 0.130 / 0.158` | `0.247 / 0.262 / 0.239 / 0.259` | `0.104 / 0.109 / 0.101 / 0.087` |
| **同济 OJ**（`#0d9488` / `#4fb3a8`） | `0.237 / 0.228 / 0.209 / 0.157` | `0.275 / 0.281 / 0.259 / 0.254` | `0.212 / 0.201 / 0.189 / 0.100` |
| **长期项目**（`#8068c5` / `#9f8bd4`） | `0.134 / 0.102 / 0.124 / 0.131` | `0.220 / 0.202 / 0.215 / 0.220` | `0.099 / 0.082 / 0.111 / 0.109` |
| **Danger**（`#d64545` / `#d47a77`） | `0.317 / 0.212 / 0.299 / 0.340` | `0.332 / 0.200 / 0.323 / 0.378` | `0.238 / 0.198 / 0.243 / 0.249` |
| **Warning**（`#b07208` / `#dca84f`） | `0.320 / 0.287 / 0.329 / 0.249` | `0.329 / 0.289 / 0.346 / 0.307` | `0.322 / 0.303 / 0.340 / 0.249` |
| **Success**（`#2e7d5a` / `#58b58b`） | `0.230 / 0.217 / 0.207 / 0.082` | `0.234 / 0.232 / 0.221 / 0.173` | `0.251 / 0.237 / 0.227 / 0.100` |

> **Brettel / Viénot (1999) 交叉验证与无障碍护栏**：在极罕见的完全蓝黄盲（Tritanopia，占比 `<0.01%`）且采用线性投影较激进的 Viénot 1999 模型时，所有蓝/青/靛系都会强烈折叠（如 `#6D7AEE` 与智学盟 `#6EA0DF` 可降至 `0.0046`，`#3E4AB3` 与同济 OJ `#0D9488` 可降至 `0.0217`）。因此全站**强制维持「文字平台名 + 6px 色点」双编码铁律，严禁仅靠颜色区分来源或紧急度**。

---

## 三、「启枢 / Qishu」全产品 IP 重塑完整规范

### 3.1 品牌架构：双层解耦、命名矩阵、金字塔与全端文案改造

#### 1. 双层解耦 IP 架构
- **Layer 1 · 核心产品 IP（`Qishu / 启枢` 开源可白标内核）**：定位于高校学业数据与 AI 学习中枢（Academic Core + MCP + Artifact 流转 + DSH 插件工作台）。
- **Layer 2 · 孵化期书院皮肤包（`第一代启迪色 · 同济启迪书院版`）**：封装在 `data-theme="qidi"` 与 `<g data-cobrand="tongji-qidi">` 中，未来开源阶段一键切换即可白标化。

#### 2. 命名矩阵
| 场景 / 阶段 | 标准称谓 | 消歧定位副标题 | 边界约束 |
| :--- | :--- | :--- | :--- |
| **校内孵化（2026–2027 答辩）** | **启枢** / **启枢 · Qishu** | `同济 · 启迪书院学业中枢` / `Campus Academic Hub` | 严禁使用 `启枢 Harness` 作为产品主名（仅在技术形态说明写「DeepSeek Harness (`dsh`) 插件」） |
| **DSH 宿主插件侧栏** | **启枢** | 顶栏面包屑 `启枢 → 今日学业` / `启枢 → 学科资料库` | 与宿主内 `StudyHub` 保持极短等宽视觉节奏 |
| **GitHub 开源白标阶段** | **Qishu Hub**（仓库名 **`qishu-hub`**） | `Open Academic Hub for Personal Agents` | 避开裸名 `qishu`（`wuyw/qishu`）与 `qishu-harness`（`GIBIRA Harness`） |
| **MCP 与协议兼容标识** | 人类名：`Qishu Academic Core` / `启枢 · 课表` | 机器契约留兼容别名 | `canvas://overview` 等 URI、`cda_*` `localStorage` 键、`@canvas-dashboard` UID 保持向后兼容 |

#### 3. 品牌金字塔与文案人格
- **愿景**：让高校学习者散落各处的作业、课表与课件自动沉淀为结构化知识资产，让 Personal Agent 真正理解真实学业并赋能深度学习。
- **使命**：以统一可信底座居于“环中”，贯通 6 大教学平台与 DSH 学科工作区、MCP、QQ/iLink，把「查完作业再切软件干活」变成「资料已归档、打开即开学」。
- **核心价值**：可信单一事实（Single Source of Truth） · 静默零噪（Silent When Calm） · 开而弗达（AI 启发而非代写） · 同济启迪血脉 × 开源普惠架构。
- **品牌人格与语气**：**沉静、笃定、透明的学业大副**——如一台校准精准的靛蓝黄铜天枢仪。突出事实边界（“已核验最近同步时间”“仅更新本地状态”“已归档至力学工作区”）。

#### 4. Slogan 体系
- **核心中文 Slogan**：**万课归枢，启智成学。**（日常友好版：**六源归枢，作业与课件一步到位。**）
- **核心英文 Slogan**：**Where Campus Courses Converge for AI Learning.** / **The Academic Hub for Personal Agents.**
- **落地页 Hero**：**把散落的作业与课件，收进一个能直接开学的学习中枢。**
- **DSH 插件引导**：**作业自动归档，课件一键入库，在学科工作区直接问 AI。**
- **2027 X-Lab 答辩主标**：**启枢（Qishu）—— 面向 Personal Agent 时代的高校学业数据与学科工作台基础设施（同济大学启迪书院孵化）**

#### 5. 全端 Before / After 文案改造对照表

| 界面位置 & 源码路径 | Before（现存文案） | After（启枢 / Qishu） | 兼容/测试备注 |
| :--- | :--- | :--- | :--- |
| **登录 / 注册 / 重置 `<title>`**（`auth_login.html:6` 等 3 文件） | `登录 / 注册 / 重置密码 · Canvas Dashboard` | `登录 / 注册 / 重置密码 · 启枢 Qishu` | 同步增配「启迪靛」切换钮 |
| **6 平台接入页 `<title>`**（`login_*.html:6`） | `Canvas / 好课 / … 接入 · Canvas Dashboard` | `Canvas / 好课 / … 接入 · 启枢 Qishu` | 6 文件批量同步 |
| **落地页顶栏与 Hero**（`_auth_landing_showcase.html:4-21`） | `CD` / `Canvas Dashboard` / `多平台作业与日程面板` / `少一些切换，多一点专注` | `[28px 启枢标]` `启枢 Qishu` / `校园学业与 AI 学习中枢` / `同济启迪书院孵化 · 面向 Personal Agent 时代` / `作业、课表与课件，统一归枢；打开工作台，直接进入学习。` | 建议直接用内联变体 2 SVG |
| **落地页底部署名**（`_auth_landing_showcase.html:159`） | `Canvas Dashboard · 高校课程作业与个人日程工作台` | `启枢 Qishu · 同济大学启迪书院孵化 · 学业数据与 AI 学习中枢` | 开源白标可隐藏书院署名 |
| **主页面标题与移动顶栏**（`index.html:6,31-35`） | `<title>Canvas Dashboard</title>` / `<span>台</span><strong>Canvas Dashboard</strong>` | `<title>启枢 · Qishu</title>` / `[20px 启枢线框标] <strong>启枢</strong>` | 同步清理 `dashboard-shell.css:164-179` 遗留 `--color-danger-soft` 粉红圆底 |
| **偏好设置主题卡片**（`_settings.html:14-15`） | `蓝白` / `苔绿` | **`启迪靛（默认 · 启迪天枢靛与启明金）`** / `蓝白（清爽中立）` / `苔绿（暖纸松绿）` | 同步更新 `_guide.html:392-395` 与 `appearance.js` |
| **隐私中心 / 上手指南 / 满额页 / 启动横幅**（`privacy.html:6,215-216`、`_guide.html:438,446`、`capacity_guard.py:224`、`app.py:2324`） | `数据与隐私中心 · Canvas Dashboard` / `感谢你关注 Canvas Dashboard…` | `数据与隐私中心 · 启枢 Qishu` / `感谢你关注启枢（Qishu）…` | `privacy.html` 需同步清理内联 `<style>` 硬编码旧蓝 fallback |
| **Agent 接入页副标题**（`_agent.html:6`） | `把课表和作业连到你的 AI 助手，它会主动了解你的习惯并按时提醒你。` | `通过标准 MCP 把你的课表、6 平台作业与学科课件接入 DeepSeek Harness、Claude 或任意 Personal Agent。` | 贴合阶段 B/C 定位 |
| **MCP 引导与指令**（`routes/agent_v2.py:656,718,737,1997-2000`） | `Canvas Dashboard` / `Canvas Dashboard Academic & Planning Core` | 人类可读名升级为 **`启枢 (Qishu)`** / **`Qishu Academic Core`**；**红线**：`canvas://overview\|preferences\|health`、`Bearer realm` 与 `serverInfo.name` 须保留兼容别名 | 同步核查 `tests/test_agent_v2*.py` |
| **Apple 日历订阅名**（`services/workspace.py:745-777`、`apple_calendar.py:139,157,163`） | `Canvas Dashboard · 综合/课表/作业/计划/日程` | `启枢 · 综合/课表/作业/计划/日程` | **严禁改 `@canvas-dashboard` UID**；同步更新 `test_apple_calendar*.py` |
| **待办空状态**（`todos.js:2079,2085`） | `没有待办事项` / `写一句话就能记下新待办…` | `环中清朗，暂无待办` / `记下一条新计划，或在「连接与同步」接入课程平台，作业与课件将自动归枢。` | 替换为微 IP 1 SVG |

---

### 3.2 六枚生产级可直接渲染的内联 SVG 代码（均经 XML 与几何校验）

#### 几何构造原理（「门启环枢 · 天枢折光」）
1. **外框「启 / Q」**：左侧与底部连贯圆角单扉门框（右上象限敞开），对齐像素网格。
2. **中核「枢 / 环中」**：居中同心圆轴（`r=2.85` @ 20px；`r=8.6` @ 64px）+ `45°` 枢键斜线果断穿出右下圆角（`20px` 端点 `(17.6, 17.6)` 超出外弧 `1.94px ≈ 1.3×` 线宽，杜绝 `16px` 缩放毛刺）。
3. **右上「天枢星芒」**：置于敞开的东北门扉口，四角锐星（启明金 `#CCAA65`）象征北斗天枢与「开而弗达」。

#### 变体 1：20×20px DeepSeek Harness (`dsh`) 单色线框侧栏图标（兼容 16px / 20px）
```xml
<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 20 20" fill="none" role="img" aria-label="启枢 Qishu">
  <path d="M10 2.75H6.25A3.5 3.5 0 0 0 2.75 6.25v7.5a3.5 3.5 0 0 0 3.5 3.5h7.5a3.5 3.5 0 0 0 3.5-3.5V10" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
  <circle cx="10" cy="10" r="2.85" stroke="currentColor" stroke-width="1.5"/>
  <path d="M12.15 12.15L17.6 17.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>
  <path d="M15.25 2.1L15.95 4.05L17.9 4.75L15.95 5.45L15.25 7.4L14.55 5.45L12.6 4.75L14.55 4.05Z" fill="currentColor"/>
</svg>
```

#### 变体 2：64×64px 彩色 Favicon / PWA & 桌面应用图标
```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-labelledby="qishu-icon-title qishu-icon-desc">
  <title id="qishu-icon-title">启枢 · Qishu</title>
  <desc id="qishu-icon-desc">Qidi Star-Indigo rounded emblem featuring an open architectural portal, central pivot ring, Q-pivot key, and Qidi Dawn Gold polar star.</desc>
  <defs>
    <linearGradient id="qishu-bg" x1="8" y1="4" x2="56" y2="60" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#3E4AB3"/>
      <stop offset="52%" stop-color="#2F3877"/>
      <stop offset="100%" stop-color="#1C214B"/>
    </linearGradient>
    <linearGradient id="qishu-rim" x1="0" y1="0" x2="64" y2="64" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.24"/>
      <stop offset="100%" stop-color="#FFFFFF" stop-opacity="0.04"/>
    </linearGradient>
    <linearGradient id="qishu-gold" x1="42" y1="10" x2="54" y2="24" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#E6CF96"/>
      <stop offset="100%" stop-color="#CCAA65"/>
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="15" fill="url(#qishu-bg)"/>
  <rect x="1" y="1" width="62" height="62" rx="14" fill="none" stroke="url(#qishu-rim)" stroke-width="1.2"/>
  <path d="M32 14H22a8 8 0 0 0-8 8v20a8 8 0 0 0 8 8h20a8 8 0 0 0 8-8V32" fill="none" stroke="#F2F3FC" stroke-width="4.4" stroke-linecap="round" stroke-linejoin="round"/>
  <circle cx="32" cy="32" r="8.6" fill="none" stroke="#F2F3FC" stroke-width="4.2"/>
  <circle cx="32" cy="32" r="2.4" fill="url(#qishu-gold)"/>
  <path d="M38.2 38.2L51.5 51.5" fill="none" stroke="#F2F3FC" stroke-width="4.4" stroke-linecap="round"/>
  <path d="M47.5 10.5L49.4 15.6L54.5 17.5L49.4 19.4L47.5 24.5L45.6 19.4L40.5 17.5L45.6 15.6Z" fill="url(#qishu-gold)"/>
</svg>
```

#### 变体 3：356×64px 横版 / 启迪书院联名 Lockup（内置可拆卸 `<g data-cobrand="tongji-qidi">`）
```xml
<svg xmlns="http://www.w3.org/2000/svg" width="356" height="64" viewBox="0 0 356 64" fill="none" role="img" aria-labelledby="qishu-lockup-title">
  <title id="qishu-lockup-title">启枢 Qishu · 同济大学启迪书院</title>
  <defs>
    <linearGradient id="lockup-bg" x1="6" y1="4" x2="46" y2="52" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#3E4AB3"/>
      <stop offset="55%" stop-color="#2F3877"/>
      <stop offset="100%" stop-color="#1C214B"/>
    </linearGradient>
  </defs>
  <g transform="translate(4, 8)">
    <rect width="48" height="48" rx="11.5" fill="url(#lockup-bg)"/>
    <rect x="0.75" y="0.75" width="46.5" height="46.5" rx="10.75" stroke="#FFFFFF" stroke-opacity="0.18" stroke-width="1"/>
    <path d="M24 10.5H16.5a6 6 0 0 0-6 6v15a6 6 0 0 0 6 6h15a6 6 0 0 0 6-6V24" stroke="#F2F3FC" stroke-width="3.3" stroke-linecap="round" stroke-linejoin="round"/>
    <circle cx="24" cy="24" r="6.4" stroke="#F2F3FC" stroke-width="3.2"/>
    <circle cx="24" cy="24" r="1.8" fill="#CCAA65"/>
    <path d="M28.6 28.6L38.6 38.6" stroke="#F2F3FC" stroke-width="3.3" stroke-linecap="round"/>
    <path d="M35.6 7.8L37.0 11.7L40.9 13.1L37.0 14.5L35.6 18.4L34.2 14.5L30.3 13.1L34.2 11.7Z" fill="#CCAA65"/>
  </g>
  <text x="64" y="33" fill="var(--ink, #16192B)" font-family="'Noto Serif SC', 'Songti SC', serif" font-size="22" font-weight="700" letter-spacing="1.5">启枢</text>
  <text x="116" y="32" fill="var(--accent-ink, #2F3877)" font-family="'Geist', -apple-system, 'Segoe UI', sans-serif" font-size="15" font-weight="600" letter-spacing="0.6">Qishu</text>
  <text x="64" y="50" fill="var(--ink-3, #616980)" font-family="'Geist', 'PingFang SC', 'Microsoft YaHei', sans-serif" font-size="10.5" font-weight="500" letter-spacing="0.3">校园学业与 AI 学习中枢</text>
  <g data-cobrand="tongji-qidi">
    <line x1="194" y1="16" x2="194" y2="48" stroke="var(--line, rgba(22,25,43,0.16))" stroke-width="1"/>
    <path d="M208 22.5L209.2 25.8L212.5 27L209.2 28.2L208 31.5L206.8 28.2L203.5 27L206.8 25.8Z" fill="var(--color-qidi-gold, #CCAA65)"/>
    <text x="218" y="30" fill="var(--ink-2, #4E556B)" font-family="'Noto Serif SC', 'Songti SC', serif" font-size="12.5" font-weight="600" letter-spacing="0.8">同济 · 启迪书院</text>
    <text x="218" y="46" fill="var(--ink-3, #616980)" font-family="'Geist', sans-serif" font-size="9" font-weight="500" letter-spacing="0.5">QIDI COLLEGE INCUBATED</text>
  </g>
</svg>
```

#### 环境微 IP 1：待办清空「环中清朗」（`72×64`，兼容 `todos.js:2095` `.ui-empty-svg`）
```xml
<svg class="ui-empty-svg" width="72" height="64" viewBox="0 0 72 64" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
  <circle cx="36" cy="32" r="27" fill="var(--color-empty-halo)" stroke="var(--color-empty-halo-ring)" stroke-width="1"/>
  <path d="M36 14H24a6 6 0 0 0-6 6v24a6 6 0 0 0 6 6h24a6 6 0 0 0 6-6V32" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" stroke-dasharray="3.5 3"/>
  <circle cx="36" cy="32" r="10.5" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke-soft)" stroke-width="1.4"/>
  <circle cx="36" cy="32" r="6.5" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent)" stroke-width="1.5"/>
  <path d="M33.2 32.1L35.2 34.1L39.1 29.9" stroke="var(--color-empty-accent)" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
  <path d="M43.4 39.4L51.2 47.2" stroke="var(--color-empty-stroke)" stroke-width="1.5" stroke-linecap="round"/>
  <path d="M52.5 12.5L53.6 15.6L56.7 16.7L53.6 17.8L52.5 20.9L51.4 17.8L48.3 16.7L51.4 15.6Z" fill="var(--color-qidi-gold, #CCAA65)"/>
  <circle cx="23.5" cy="22.5" r="1.4" fill="var(--color-empty-accent-soft)"/>
</svg>
```

#### 环境微 IP 2：六源同步 / 巡检「轨环归枢」（`72×64`，兼容连接未确认 / 日程空态）
```xml
<svg class="ui-empty-svg" width="72" height="64" viewBox="0 0 72 64" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
  <circle cx="36" cy="32" r="27" fill="var(--color-empty-halo)" stroke="var(--color-empty-halo-ring)" stroke-width="1"/>
  <circle cx="36" cy="32" r="18.5" stroke="var(--color-empty-stroke)" stroke-width="1.3" stroke-dasharray="4 3.5"/>
  <path d="M25.66 23.32A13.5 13.5 0 0 1 47.06 24.26" stroke="var(--color-empty-accent)" stroke-width="1.5" stroke-linecap="round"/>
  <path d="M46.34 40.68A13.5 13.5 0 0 1 24.94 39.74" stroke="var(--color-empty-accent-soft)" stroke-width="1.5" stroke-linecap="round"/>
  <circle cx="36" cy="32" r="6.8" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent)" stroke-width="1.6"/>
  <circle cx="36" cy="32" r="2.2" fill="var(--color-qidi-gold, #CCAA65)"/>
  <circle cx="36" cy="13.5" r="2.3" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent)" stroke-width="1.4"/>
  <circle cx="52.02" cy="22.75" r="2.3" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4"/>
  <circle cx="52.02" cy="41.25" r="2.3" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent-soft)" stroke-width="1.4"/>
  <circle cx="36" cy="50.5" r="2.3" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4"/>
  <circle cx="19.98" cy="41.25" r="2.3" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent)" stroke-width="1.4"/>
  <circle cx="19.98" cy="22.75" r="2.3" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke-soft)" stroke-width="1.4"/>
</svg>
```

#### 环境微 IP 3：学科资料 / 长期项目「卷册归档」（`72×64`，兼容 `projects.js:150` 与 Artifact 资料库空态）
```xml
<svg class="ui-empty-svg" width="72" height="64" viewBox="0 0 72 64" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
  <circle cx="36" cy="32" r="27" fill="var(--color-empty-halo)" stroke="var(--color-empty-halo-ring)" stroke-width="1"/>
  <rect x="21" y="15" width="24" height="30" rx="4" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke-soft)" stroke-width="1.3"/>
  <rect x="27" y="19" width="26" height="30" rx="4.5" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4" stroke-dasharray="3.5 2.5"/>
  <path d="M33 27H47" stroke="var(--color-empty-accent)" stroke-width="1.6" stroke-linecap="round"/>
  <path d="M33 33H44" stroke="var(--color-empty-accent-soft)" stroke-width="1.5" stroke-linecap="round"/>
  <path d="M33 39H40" stroke="var(--color-empty-stroke-soft)" stroke-width="1.5" stroke-linecap="round"/>
  <circle cx="26" cy="42" r="5.5" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent)" stroke-width="1.5"/>
  <path d="M26 39.4V44.6M23.8 42.4L26 44.6L28.2 42.4" stroke="var(--color-empty-accent)" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/>
  <path d="M54 13L54.9 15.6L57.5 16.5L54.9 17.4L54 20L53.1 17.4L50.5 16.5L53.1 15.6Z" fill="var(--color-qidi-gold, #CCAA65)"/>
</svg>
```

---

### 3.3 外层陪伴 IP 设计圣经：「枢灵 · Shuling」（小名：小枢）

遵循 **Claude Code Clawd × Notion Faces** 的“内核精密克制、外层轻盈陪伴”法则，设计一台呼应同济工程精密感与启迪书院「电、力、算、信、感、控」基因的**微型天象仪几何器灵（Pocket Astrolabe Automaton）**。

1. **视觉解剖与几何构造（`64u × 64u` 网格）**
   - **主壳体（Body）**：`36u × 32u` 超圆角哑光启迪靛机身（`r = 10u`，主色 `#2F3877`，顶沿高光 `#3E4AB3`），沿用主标 `Q` 门框圆角曲率。
   - **视窗面罩（Visor）**：居中内嵌 `26u × 16u` 圆角深曜石面板（`#141838`，内描边 `1u` `#6D7AEE` 25% 透明）。
   - **光眸系统（Optical Eyes）**：面罩内仅一对间距 `10u` 的**启明金（`#DBC07E`）几何光点/短弧**；**绝不画嘴、鼻、眉毛、四肢或服饰**。
   - **环中陀螺轨（Gimbal Ring）**：`1.5u` 黄铜细椭圆外环（`#CCAA65`），默认倾角 **`23.5°`**（呼应黄赤交角与天枢导航）。
   - **天枢指示星（Polar Beacon）**：右肩外上方 `45°` 象限悬浮四角启明金星芒。

2. **四大标准语义状态**
   - **① 静候 / 归枢态（Idle / Clear）**：双眸平直微圆（`r=2.2u`）、外环 `23.5°` 缓浮、天枢星暖金常亮 → 欢迎页、QQ 机器人头像、全部清空里程碑、实体徽章/贴纸。
   - **② 巡检 / 归档态（Syncing / Archiving）**：双眸聚拢微缩为竖胶囊、外环顺时针慢旋、星轨浮现 6 粒微星点向中心收敛 → DSH 首次拉取课件归档、MCP 首次握手。
   - **③ 启发 / 提醒态（Nudge / Alert —「不愤不启」）**：左眸正圆、右眸微扬成短弧、天枢星放大脉冲（1.2×） → 72h 紧急截止卡片、平台掉线提醒、教学 Agent 引导反问。
   - **④ 休眠 / 免打扰态（DND / Night）**：双眸化为两道纤细新月下弧、外环归平 `0°`、天枢星降至 `35%` 柔光 → 夜间免打扰确认、周末收束简报。

3. **严格内外边界矩阵**

| 允许出现（外层与情感触点） | 严禁出现（高密度工作区） |
| :--- | :--- |
| QQ 机器人 / iLink 头像与早晚报卡片头图 | Web 主工作台待办列表行、KPI 卡片、侧栏导航 |
| 登录/引导欢迎页角落、MCP 破冰完成祝贺卡 | DSH 宿主左侧栏（必须用变体 1 单色线框标） |
| 阶段 B/C 首次开启学科工作区的引导浮卡 | 课程表网格、附件列表、AI 辅导对话正文流 |
| 2027 X-Lab 答辩 PPT 过场页、GitHub README 徽章、书院周边 | 报错弹窗、账号删除/密码修改等严肃安全页 |

4. **反模式清单**：禁止 Clippy 式主动打断弹窗（严守 `silent_when_no_changes`）；禁止过度拟人话痨文案；禁止混拼 3D 毛绒 / 二次元立绘 / 扁平矢量多套画风。

---

### 3.4 端到端全触点 IP 应用蓝图

#### 1. Web Console 改造蓝图
- **落地页**（`_auth_landing_showcase.html` + `auth_login.html` / `auth_register.html` / `auth_reset_password.html`）：`CD` 文字方块换变体 2（`28×28`）或变体 3 Lockup；三主题按钮顺序 `启迪靛`（默认）、`蓝白`、`苔绿`。
- **桌面 / 移动端总览**：保留三栏布局与 `105px`/`76px` 卡片高度上限；移动端顶栏 `<span>台</span><strong>Canvas Dashboard</strong>` 改为 `[20px 变体 1 线框标] <strong>启枢</strong>`；三组空状态换装 `72×64` 环境微 IP SVG。
- **外观引擎**：`appearance.js` 支持 `'qidi' | 'blue' | 'moss'`（默认 `'qidi'`），保留 `cda_appearance_v2` 等既有 `localStorage` 键名。

#### 2. Artifact 与学科工作区视觉语言（阶段 B）
- **课程资料胶囊（Artifact Row）**：保持 `13.5px` 标题与 6 平台来源色点，右侧新增轻量附件芯片（`PDF` / `PPTX` / `LAB` / `CODE`，统一 `--color-pill-bg` + `--ink-2`）；三态微标为 `待抓取`（虚线圆环）→ `已预处理入库`（启迪靛对勾）→ `已同步至 DSH 工作区`（启明金星点）。
- **只读边界可视化**：同济 OJ 严格延续 `AGENTS.md` 只读契约，仅展示作业题目与截止时间，绝不显示“下载代码/提交”按钮。
- **学科工作区卡片**：沿用 `--radius-card: 14px` 与 1px `--line`，显示「未完成作业 · 已归档课件 · 最近更新」，配 `一键归档到工作区` 与 `在 DSH 中问 AI`。

#### 3. DeepSeek Harness (`dsh`) 插件无缝融合规范
- **左侧栏（`#1B1B1C`）**：入口名 `启枢`，使用变体 1 单色线框 SVG（默认 `#ADB2B8`，激活胶囊 `#2D2D2E` + `#F9FAFB`）。
- **顶栏面包屑**：`[16px 变体 1 标] 启枢 → 今日学业`（或 `学科资料库`）；右侧 `同步源: 6/6 · 个人中转已连接`（`#58B58B` 绿点）+ `同济云 · DeepSeek-V4.1-Flash`。
- **主区协同**：画布底 `#141519`、卡片 `#191A20`、横幅 `#20222B`、主按钮 **`#4F5CD0`**（与相邻 StudyHub 暖赤陶 `#C93D22` 形成**「一靛一陶」冷暖双星识别**）。首次打开同构 StudyHub「左欢迎 + 右 3 步清单」引导。

#### 4. PA / MCP 与 QQ / iLink 主动触达 5 类模板（阶段 C）
遵循「静默优先 · 免打扰尊重 · 结论先行 · 一步直达」：
1. **晨间学业简报（08:15）**：`【启枢晨报 · 第 12 周 周三】今日课程 3 节 / 72h 截止 2 项（含已附讲义提示）/ 资料更新 1 份 → 打开 DSH「启枢」插件即可提问复习。`
2. **临期紧急提醒（6h 前，非 DND）**：`【启枢提醒 · 6h 后截止】[课堂派] 自动控制原理实验预习报告（今晚 23:59 截止）尚未标记完成。回复「已完成」同步销账，或回复「推迟2小时」再提醒。`
3. **Artifact 自动归档回执（合并推送）**：`【启枢归档】已同步「信号与系统」2 份新资料（Lec09_Fourier.pdf、Lab04指导书.docx），预处理完成并写入 DSH 学科工作区。`
4. **平台掉线 / 凭据过期告警**：`【启枢连接提示】「智慧树」登录态已失效，暂保留上次缓存数据。请打开启枢网页端「连接与同步」重新扫码认证。`
5. **周日晚间复盘**：`【启枢周报 · 第 12 周】本周清零 9 项作业，沉淀 7 份学科课件。下周二前有 2 项硬截止已排入日程，晚安。`

#### 5. 2027 X-Lab 中期答辩与实体周边（300–500 元控费）
- **答辩 PPT**：封面深靛渐变 `#1C214B → #2F3877` + 8% 天枢星轨底纹 + 变体 3 联名 Lockup + 1px `#CCAA65` 金线；正文浅瓷白 `#F3F4F9` + 纯白卡片 `#FFFFFF`；演示段切换至暗色 DSH 插件实时录屏对照。
- **周边清单**（总预算 3,000 元内留足域名与服务器经费）：
  1. **启枢金属烤漆胸针**（28mm，古铜金金属线 + `#2F3877` 软珐琅，50 枚 ≈ 180 元）；
  2. **哑膜 / 透明 PVC 笔记本贴纸套装**（主标 + 「枢灵」4 状态 + “万课归枢”书签条，100 份 ≈ 80 元）；
  3. **答辩桌卡 / 二维码立牌**（哑光深靛卡纸 + 烫哑金星芒，≈ 40 元）。

---

## 四、代码迁移清单、兼容红线与待拍板项

### 4.1 实施改造文件清单（须另开独立 worktree 执行）
- **Token 与外观引擎**：`frontend/assets/css/tokens.css`（按 6 块顺序补齐 `qidi` 与 `blue` 块）、`frontend/assets/js/appearance.js`（`THEME_COLOR_META`、`normalizeTheme`、L35/L52/L125/L141/L186 默认回退与文案）、`frontend/assets/css/components.css`（`.ui-theme-swatch--qidi`）、`frontend/assets/css/guide.css`（`.guide-theme__swatch--qidi`）、`frontend/assets/css/dashboard-shell.css`（L164–179 清理移动端遗留 `--color-danger-soft` 粉红圆底）。
- **图标与模板**：已绘制并交付全套 12 枚独立 SVG 资产（`frontend/assets/icons/qishu-mark.svg` 与 `frontend/assets/icons/brand/` 下 `qishu-dsh-wireframe.svg`、`qishu-lockup.svg`、`qishu-empty-clear.svg`、`qishu-empty-sync.svg`、`qishu-empty-archive.svg`、`shuling-idle.svg`、`shuling-sync.svg`、`shuling-nudge.svg`、`shuling-dnd.svg`、`shuling-avatar.svg`、`qishu-enamel-pin.svg`）；更新 `_favicon.html`、`index.html`、`_auth_landing_showcase.html`、`auth_login.html`、`auth_register.html`、`auth_reset_password.html`、6 个 `login_*.html`、`_settings.html`、`_guide.html`、`_agent.html`、`component_lab.html`、`privacy.html`（含清理内联 `<style>` 硬编码旧蓝 fallback）。
- **后端面向用户文案**：`capacity_guard.py:224`、`app.py:2324`、`apple_calendar.py:139,157,163`、`services/workspace.py:745-777`、`routes/agent_v2.py:656,718,737,1997-2000`。
- **构建与预览产物**：运行 `static_assets.py` 重建 `frontend/assets/built/` 与 `manifest.json`；运行 `scripts/export_open_design_preview.py` 刷新 `frontend/open-design-preview/index.html`。
- **同步调整的测试守卫**：`tests/test_css_architecture.py`、`tests/test_appearance_browser.py`、`tests/test_apple_calendar.py`、`tests/test_apple_calendar_api.py`、`tests/test_frontend_playwright.py`、`tests/test_mobile_compact.py`、`tests/test_release_onboarding.py`、`tests/test_open_design_preview.py`。

### 4.2 严禁破坏的协议与运维红线
1. **iCalendar 事件 UID 后缀 `@canvas-dashboard`**：`apple_calendar.py:178`、`services/workspace.py`（L948/979/1007/1036/1328/1430）、`project_store.py`（L407/1222/1603/1617）严禁修改，否则会导致存量订阅日历出现重复日程并破坏持久化 `uid` 幂等键。
2. **MCP 机读标识**：`routes/agent_v2.py` 的 `canvas://overview|preferences|health` URI、`WWW-Authenticate` realm 与 `serverInfo.name: "canvas-dashboard"` 升级须保留双别名兼容。
3. **环境变量与存储隔离**：`CANVAS_DASHBOARD_*`、`cda_` Token 前缀、`cda_appearance_v2` `localStorage` 键、Docker 镜像名与 `data/` 目录结构第一阶段保持不变。

### 4.3 已定稿决策与剩余外部核验缺口
1. **已定稿决策（Confirmed Decisions）**：
   - ① 第一代「启迪色」定稿采用 **路线 A（启迪天枢靛 `#2F3877` / `#3E4AB3` / `#6D7AEE` / `#4F5CD0` + ≤5%–8% 启明金 `#CCAA65`）**；
   - ② 主题体系采用 **三色并存（`qidi` 启迪靛默认 / `blue` 蓝白 / `moss` 苔绿）**，与 `system / light / dark` 正交组合；
   - ③ 开源仓库与对外英文产品名定稿为 **`qishu-hub`（`Qishu Hub`）**（严禁使用 `qishu-harness` / `启枢 Harness`）；
   - ④ 已同步绘制并交付 12 枚品牌与「枢灵 · Shuling」全套独立矢量 SVG 资产（`frontend/assets/icons/` 与 `frontend/assets/icons/brand/`）。
2. **下载专区事实说明**：经校内实机截图核实，`qdc.tongji.edu.cn` 「下载专区」存放的是书院教务与学生事务表格（学籍、免修免听、成绩复核、竞赛目录等），并非 VIS 设计文件包；如需正式院徽矢量原件或联名规范，可直接联系书院指导老师确认。
3. **真实 DSH 插件 SDK 验证**：待核查同济 `agi.tongji.edu.cn` 的 `dsh` 插件 manifest、侧栏 SVG/PNG 规范及浅色/CSS 变量注入能力。
4. **实物印刷与浏览器实机验收**：实体周边制作前须完成 Pantone 色卡签样；三主题前端改版已在独立 worktree `codex/qishu-qidi-rebrand` 落地并通过自动化测试与截图验收。
