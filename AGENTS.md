---
description: DV-AGENT 项目架构师视角与成熟通用产品开发准则
---

# DV-AGENT 项目开发规则

1. **对标成熟通用产品（Benchmark First）**：实现任何功能、需求或修复问题前，必须先参考市面上成熟通用产品（如 Chrome、Dia、Perplexity Comet、ChatGPT Atlas 等）的主流做法与行业教训，站在成熟通用产品的高度进行设计，不得局限于单点问题或临时特化方案。
2. **架构师全局视角**：从系统架构、数据模型、状态生命周期、安全边界与长期演进（如单机与云端兼容、多身份隔离）统一设计，不头痛医头、脚痛医脚。
3. **机制优先，禁止提示词打补丁**：
   - 通过**工具契约自洽**（默认行为符合直觉、返回值闭环）、**环境上下文注入（Ambient Context）**和**代码层边界兜底**解决确定性问题；
   - 禁止每遇到一个边界情况就在 AI 系统提示词中堆叠“禁止/必须”类微操规则来掩盖工具或架构缺陷。
4. **遵循仓库既有规范与验证闭环**：
   - 架构与工程原则见 [docs/architecture-principles.md](docs/architecture-principles.md)；
   - UI 与组件规范见 [docs/ui-conventions.md](docs/ui-conventions.md)；
   - 改动完成后必须执行相关测试与构建验证（`npm run build`、`npm run backend:test` 等），只报告真实观察到的结果。
