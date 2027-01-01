# 启枢（Qishu Hub）基础设计契约

## 视觉定位

启枢汇总多平台作业、课表和个人待办，支持连接学生自己的 AI 助手。界面保持现有信息密度、柔和细线和圆角卡片，提供**墨靛（默认）、蓝白与苔绿三套外观**，标题使用衬线字体。

## 已确认原则

1. 保留总览页现有信息架构、卡片分区和整体密度。
2. 默认采用**墨靛**（暖石底色、靛紫鎏光：暖石纸画布 `#f4f4f2`、暖石侧栏 `#eaeae6`、矿物靛主色 `#293576` 与纯白表面；深色画布 `#15161a`、卡片 `#1d1f26` 与 `#1b1b1c` 侧栏，配顶部 `2.5px` 靛→梅→金光学脊线与左侧激活指示条、原创「星轨汇枢」活标识，右栏「今日日程」在每套主题×深浅色下收敛为「1 种主色 + 1 个相近强调色」的克制配色），并完整保留**蓝白**（macOS Sequoia 瓷白画布 `#f2f4f8`）与**苔绿**（京都素纸画布 `#efeee6`）**三色并存**，保留现有布局、时钟与数字字体、今日日程结构及日程课表布局。
3. 静态卡片保持平面与柔和多层环境阴影；仅交互表面在 hover 时允许轻微抬升。
4. 保留现有控件、卡片与弹窗的圆角，不为统一皮肤而缩小圆角或改变组件轮廓。
5. 正文、控件、英文与数字使用 Geist；页面标题和内容标题使用 Noto Serif SC。
6. 三套配色的轻质感主操作（`.ui-button--primary`）均采用轻量近白/淡色底（`#f6f7fb` 浅靛、`#fbfdff` 浅蓝、`#f6f9f1` 浅绿、深色模式下浅半透明染色底）；边框、文字、hover 和 selected 随主题变换。深色模式下实心 CTA 使用 `--color-action-solid`（墨靛为 `#4f5cd0`，白字 AA 与暗卡 AA-UI 双达标）。
7. 所有颜色、字体、间距、圆角、阴影、动效与焦点样式必须通过 `tokens.css` 使用。
8. 新组件至少覆盖 default、hover、active、focus-visible、disabled，以及适用的 loading、selected、error 状态。

## 外观与轻量动效

- 偏好设置提供“墨靛（默认）/ 蓝白 / 苔绿”；选择以 `cda_appearance_v2` 保存在当前浏览器的 localStorage，不跨设备同步。共享头部的 `appearance.js` 在样式加载前恢复选择；存储不可用时仍可切换，明确提示无法记忆。
- 默认变量（启迪浅/深）以及 `:root[data-theme="blue"]`、`:root[data-theme="moss"]` 浅/深覆盖均维护在 `tokens.css`（全部 6 块严格保持浅色在 `:root[data-resolved-scheme="dark"]` 之前）。主题只改变背景、正文、边框、主操作及焦点颜色；平台来源色、启枢「星轨汇枢」品牌标识色（仅随浅/深模式校准对比度）与成功、警告、危险语义不随主题色替换。`design-system.css` 不再在 body 或 dashboard-shell 重复定义全套颜色。
- 总览使用 `appearance.css` 的 700 ms 整体入场，透明度从 0 到 1、从下方 16 px 上浮，以 `--ease-enter` 缓动收尾；动画结束不保留 transform，不为每次数据重绘重播。公开展示页的介绍、示例和登录卡片使用同类短错峰入场。系统启用“减少动态效果”时关闭入场动画。按钮等反馈使用共享时长和缓动变量。
- 手机端（宽度不超过 768 px）的新增表单默认收起，通过清单标题旁的“新增”展开；收起保留草稿，失败保留表单与输入，成功后收起并将焦点返回入口。桌面表单保持常驻。
- 手机是电脑完整工作台的补充，优先查看、新增、完成待办以及查看日程和当前行动。手机总览保留日期、教学周、校区与简要天气，省略湿度、秒钟和学期全称。任务主标题允许换行，隐藏课程副标题和重复来源标签，来源与截止／计划时间使用统一基线；详细信息经“更多 → 详情”访问。适配以 320–430 px 手机宽度及 768 px 边界验收，不以压缩所有桌面信息为目标。

## 桌面总览与交互精修

- **顶部环境卡、KPI 与常驻录入栏**：保持三栏磨砂玻璃顶栏（25 px 温度 + 32 px 时钟 + 教学周徽章）、左文右数带语义圆点的紧凑 KPI 卡片，以及清晰分隔的常驻快速录入栏。
- **侧栏合并头与统一筛选工具区**：侧栏顶部将原创「星轨汇枢」活标识、「启枢」与动态时段问候/用户名合并为单块结构（同步时双星轨反向流转、中心星核微亮，收起态仅居中展示活标识与展开按钮）；待办清单默认保持单行来源与自定义标签水平滑轨（零计数次要芯片柔和退让，`+ 标签` 采用轻量淡底胶囊，右侧经细线分隔吸顶「显示来源」工具按钮），展开后以与卡片融为一体的紧凑内嵌抽屉，采用统一标题行与紧凑小卡格式同时收纳来源可见性复选与「事项类型」单选筛选（启用非「全部」类型筛选时在按钮旁显示状态徽章）。
- **macOS 侧栏导航层级**：分组标题收敛为小写距 `11px` 无衬线大写静音标签（`text-transform: uppercase`），导航项（`13.5px`）以带轻阴影的悬浮胶囊与左侧 `3px` 光学脊线高亮当前视图与主题色图标。
- **待办卡片扁平单中轴结构、统一半透明悬停底色与语义分离**：每条待办桌面端收敛为 `~59px` 扁平单中轴条状卡片（`padding: 8px 14px`，圆角 `10px`），左侧 `16px`（移动端 `18px`）圆形完成环、中间透气双行（标题 + `4px` 间距下方 `999px` 圆润胶囊来源徽章与完整课程/项目副标题）、右侧水平居中的截止胶囊与紧贴右缘的常驻低饱和单色操作条（静止约 `56%` 透明度、行悬停升至 `100%`）共享同一水平中轴线，兼具高信息密度、逐列秩序与左右平衡。所有行内按钮（子任务展开、星标、跳过、详情、删除）共用同一无框半透明中性悬停/按压底色 token（`--color-todo-action-hover` / `--color-todo-action-active`），仅以图标或字色传达轻语义（星标暖琥珀、删除柔红、其余深墨），并在逾期/加星卡片上让完成环悬停色与卡片氛围保持一致。星标事项使用香槟暖琥珀浅底，连续逾期事项保持 `5px` 间距的柔粉圆角独立微卡片。
- **Agent 接入双栏与显式权限选择**：使用中性的「连接名称」（无预设助手词），「允许 AI 做什么」通过双卡片单选平铺全部可见且默认未选中，用户必须显式确认权限后方可生成连接指引；个人约定中的课程偏好统一为正面的「重点课程」聚焦表述。

## CSS 责任边界

加载顺序由 Cascade Layers 固定为：

`legacy → tokens → foundation → components → patterns → pages → utilities`

- `tokens.css`：唯一的全局自定义属性定义源。`Legacy compatibility aliases` 仅供旧代码迁移期间使用，新组件禁止引用。
- `foundation.css`：文档级字体、标题、数字排版、基础焦点和选择文本；不得放置按钮、输入框、卡片或业务规则。
- `components.css`：交互控件、Badge、Tag、Status、Feedback、Alert、Loading、Empty 与 Disabled State 的唯一视觉和状态来源。
- `patterns.css`：已迁移控件进入业务上下文后的宽度、flex 与对齐桥接；禁止定义颜色、字体、边框、圆角、阴影和交互状态。
- `app.css`：认证页与平台登录页入口。
- `dashboard.css`：控制台入口。
- `component-lab.css`：组件实验室页面层与候选方案。
- `style.css`、`dashboard-shell.css`、`dashboard-v103.css`：隔离的 legacy 层。只允许删除或为迁移修正，不再新增视觉规则。

## Token 使用规则

- 新 CSS 必须使用语义 Token，例如 `--color-text-secondary`、`--color-border`、`--radius-control`，不得直接引用 `--text-secondary`、`--shell-border` 等兼容别名。
- 品牌或业务来源色只有在语义无法表达时才允许新增专用 Token；需要写明使用范围。
- 组件内部计算值可以使用局部自定义属性，但不得在 `:root` 重复定义全局 Token。
- 响应式布局中的几何计算、插画尺寸和浏览器兼容修复可以使用局部字面值。
- 禁止新增 `!important`、ID 视觉选择器、模板内联视觉样式、未加载字体名，以及依靠入口加载先后覆盖同层规则的写法。
- `focus-visible` 不得省略；焦点轮廓不能仅以颜色微调代替。

## 当前迁移状态

Button、Icon Button、Text/Password/Date Input、Select、Checkbox、Form Field、Label、Help Text 与 Error Text 已采用候选 A，并迁移到 `components.css`。业务页面只通过 `.ui-*` API获得这些视觉结果。

Badge、Tag、Status Dot、Count Pill、Success、Warning、Danger、Info、Alert、Inline Error、Loading、Empty 与 Disabled State 已迁移到同一组件层：

- `.ui-badge--source` 只表达平台来源，必须同时显示平台名称；来源色不得表达成功或失败。
- `.ui-status` 以“语义色点 + 文字”表达结果；只有已有可访问名称的紧凑位置可以单独使用 `.ui-status-dot`。
- `.ui-feedback` 用于页内短结果或进度；危险反馈增加克制的行内分隔，不扩展为大面积红底。
- `.ui-alert` 用于需要说明原因或下一步操作的完整提示块；阻断性错误使用 `role="alert"`，普通结果使用 `role="status"`。
- `.ui-empty` 提供默认与 `--compact` 两种密度；默认空状态允许一个不承载语义的几何装饰。
- Loading 必须有可读文案，并同步维护 `role="status"` 或更新区域的 `aria-busy`。
- 禁用状态优先使用原生 `disabled`；非原生元素必须同时提供 `aria-disabled="true"` 与 `.ui-disabled`。

控制台业务卡片、导航项和完整业务行已开始退出 legacy 层；迁移不得改变页面信息架构。

## 业务组合层

待办、子任务、项目项、项目任务、日程项、课程项、平台连接项、设置项和日历订阅操作区通过 `business.css` 组合基础组件。新业务类只定义模块特有布局；Surface、Card、List Item、Nav Item、标题/辅助文字、交互控件和反馈状态的视觉均来自 `components.css`。

完整映射、例外和数据回归边界见 `BUSINESS_COMPONENT_MIGRATION.md`。

## 深浅色外观与多主题正交体系

外观由 **主题色（`data-theme`：`qidi` 默认 / `blue` / `moss`，键 `cda_appearance_v2`）** 与 **明暗模式（`data-color-mode`：`system` 默认 / `light` / `dark`，解析结果 `data-resolved-scheme`，键 `cda_color_mode_v1`）** 正交组合。

- `<head>` 中的 [appearance.js](file:///frontend/assets/js/appearance.js) 在首帧前同步写入 `data-theme`、`data-color-mode`、`data-resolved-scheme`、`data-sidebar-collapsed`（键 `cda_sidebar_collapsed_v1`）与 `<meta name="theme-color" id="theme-color-meta">`，消除闪烁。
- [tokens.css](file:///frontend/assets/css/tokens.css) 为墨靛（默认浅/深）、蓝白（浅/深）与苔绿（浅/深）全部 6 组组合提供语义令牌；深色模式下切勿依赖硬编码白色或浅灰背景。
- 手动切换主题或明暗时，[appearance.js](file:///frontend/assets/js/appearance.js) 临时为 `<html>` 挂载 `.is-theme-switching`（`220ms` 统一过渡）并同步各面板中的 `.appearance-mode-segmented` 滑块指示器。

## 动效系统与共享反馈原语

- `@layer design-system` 末位的 [motion.css](file:///frontend/assets/css/motion.css) 与 [core/motion.js](file:///frontend/assets/js/core/motion.js)（`window.uiMotion`）统一负责 GPU 合成动画：手风琴 `.ui-collapse`、可打断 FLIP 列表重排 `flipList()`、分段滑块 `glideIndicator()`、数字滚动 `animateNumber()`、`<details>` 高度过渡 `enhanceDisclosure()`、`pulseArrival()` 与 `nudgeError()`。禁止新增 `transition: all` 或对布局属性做动画；所有循环动画必须在 `prefers-reduced-motion: reduce` 下于单次极短周期停止。
- [core/ui-feedback.js](file:///frontend/assets/js/core/ui-feedback.js) 提供共享反馈与无障碍对话框原语：`uiToast.show()`（`#ui-toast-region`，最多叠加 2 条，悬停/聚焦暂停计时）、`uiConfirm()`（`<dialog id="ui-confirm-dialog">`）、`withButtonBusy()`、`copyWithFeedback()` 与 `uiDialog`（Escape / 遮罩点击 / 脏表单保护 / 焦点环绕与触发按钮焦点恢复）。
