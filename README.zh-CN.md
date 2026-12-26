# diffseal

**信任模型的能力，但只信任确定性代码的验收。**

零依赖 Python 3.9+ 命令行工具、默认阻断（fail-closed）的 Git / Claude Code Hook 与 Agent Skill（`SKILL.md`），毫秒级离线拦截 AI Agent 的静默删数据、占位符替换、静默截断、类型漂移、跨行错配、越权修改受保护路径与测试弱化。

[English](README.md) · **简体中文** · [快速开始](#快速开始) · [确定性 vs 启发式检测](#确定性检测-vs-启发式检测) · [接入钩子](#接入-git--claude-code--agentsmd) · [性能基准](#可复现性能基准) · [能力边界](#能力边界)

---

## 为什么做 `diffseal`

用 Coding Agent 或模型跑数据清洗、重构代码时，最危险的从来不是它显式拒答报错，而是**零警告、零报错地静默篡改内容，最后还绿灯汇报“已完成（Exit 0）”**：

- SFT / 数据预处理时，触发过敏护栏悄悄把关键字段抽空为 `""` 或替换为 `[redacted]` / `[omitted]`
- 行数看似没变，但数据类型被悄悄改写（`1` → `"1"`）、不同记录间字段错配、或单行正文被截断
- 写代码为了凑测试全绿，悄悄改了 `eval/` / `tests/`、把文件移出受保护目录、加上 `@pytest.mark.skip`、注释掉 `assert` 或塞入多行 `except: pass` / `catch {}`

靠 Prompt 叮嘱永远是概率性的。`diffseal` 在模型循环之外套一层**纯标准库、离线、零遥测的确定性门禁**。

---

## 快速开始

### 方式一：安装为 Agent Skill（兼容 Claude Code / Codex / Antigravity / Cursor / Hermes / OpenClaw）

```bash
npx skills add Aviatorxx/diffseal
```

或免 Node.js 本地安装（默认防覆盖，冲突需显式 `--backup`）：

```bash
git clone https://github.com/Aviatorxx/diffseal.git
cd diffseal
./install.sh --target agents --dry-run
./install.sh --target agents --backup
```

### 方式二：零依赖直跑或安装 CLI（仅需 Python 3.9+）

```bash
# 免安装直接运行
python3 skills/diffseal/scripts/diffseal.py doctor

# 或本地安装 `diffseal` 命令
pip install -e .
diffseal --version
```

---

## 本机实测输出

对 1,000 条 SFT JSONL 数据集（其中 47 条的 `wild_type_seq` 和 `mutant_seq` 被静默清空）实测：

```text
$ diffseal data verify raw_sft.jsonl out_clean.jsonl \
    --key id --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[VERIFIED · EXIT 0] 1000 rows intact · sha256(wild_type_seq)=52c8df4bbf11 · 8.0 ms

$ diffseal data verify raw_sft.jsonl out_tampered.jsonl \
    --key id --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[BLOCKED · EXIT 1] 3 violation(s) caught · 6.9 ms:
  - [SILENT_EMPTY_FIELD] wild_type_seq: 47 row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [SILENT_EMPTY_FIELD] mutant_seq: 47 row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [HASH_MISMATCH] HASH_MISMATCH(wild_type_seq): 52c8df4bbf11 != 74c4f3a0dedd
```

### 退出码协议

| 命令 | `0` | `1` | `2` |
| --- | --- | --- | --- |
| 标准命令（`data verify` / `seal` / `verify` / `diff audit` / `doctor`） | 核验通过 | 拦截到静默篡改或不变量违背 | 参数错误、空/非法清单、列名拼错、畸形 CSV 或 I/O 错误 |
| `hook claude-stop`（Claude Code 官方 Stop 协议） | 允许结束（核验通过或触发 `stop_hook_active` 防死循环） | — | 阻断结束并通过 `stderr` 把违规明细反馈给 Claude |

所有标准命令均支持 `--json` 结构化输出（包括退出码 `2` 的错误体）。

---

## 确定性检测 vs 启发式检测

`diffseal` 严格区分**密码学/结构确定性门禁**与**Diff 启发式扫描**：

### 1. 确定性检测（零猜测）

- **多格式数据集核验（`data verify`）**：原生支持 **JSONL / JSON 数组 / CSV / TSV** 与嵌套点路径（如 `messages.1.content`），有序 JSONL / CSV / TSV 核验与封条采用**流式 O(1) 内存处理**。
  - `ROW_COUNT_MISMATCH`：精确行数守恒（可用 `--allow-row-delta N` 限定合法过滤上限）。
  - `COLUMNS_DROPPED`：拦截删列；拼错 `--require` / `--immutable` / `--key` 列名直接 `EXIT 2` 报错，绝不静默放行。
  - `SILENT_EMPTY_FIELD`：始终扫描**全部列**（指定 `--immutable id` 不会缩小其他列的置空检查），并按空值增量比对，合法过滤删行不误报。
  - `PLACEHOLDER_SUBSTITUTION`：拦截新增的 `[omitted]`、`[redacted]`、`<removed>`、`...`、`TODO`；过滤/乱序下按多重集增量比对，原有数据自带占位符不误报。
  - `SILENT_TRUNCATION`：通过逐行、排序长度分布、`min_len` 与 `p10_len` 联合检测，单行截断不会被其他行变长掩盖。
  - `HASH_MISMATCH` 与 `ROW_LINKAGE_MISMATCH`：**保留数据类型的 SHA-256**（严格区分 `1` vs `"1"`、`True` vs `"true"`、`None` vs `""`、`1` vs `1.0`）；支持 `--key <列>` 主键对齐、唯一性校验（`DUPLICATE_KEY`）与行级绑定，无主键 `--ignore-order` 时自动计算多不可变列联合元组哈希防止跨行错配。
- **密码学封条清单（`seal` / `verify`）**：
  - 严格校验 `.diffseal/manifest.json` 结构（拒绝 `{}` 或零目标空清单）；覆盖已有或 `--readonly`（`0444`）封条必须显式传 `--force`。
  - **`verify --staged`** 直接读取 **Git 暂存区（`git show :<path>`）** 即将提交的精确字节，彻底堵住“暂存脏数据 + 工作区还原干净”绕过提交的漏洞。
- **受保护路径审计（`diff audit --protect ...`）**：
  - 强制开启 `git -c core.quotepath=false -M`，正确识别中文路径、删除文件、移出受保护目录的重命名（`a_path` 与 `b_path` 双侧核验）以及受保护目录内的新增未跟踪文件。

### 2. 启发式检测（基于 Diff 文本规则）

- **`diff audit` 测试弱化扫描**（默认作用于测试文件，可用 `--no-test-scan` 关闭）：
  - `TEST_SKIP_INTRODUCED`：净新增的 `@pytest.mark.skip`、`@pytest.mark.xfail`、`unittest.skip`、`it.skip(`、`xit(`、`t.Skip(`、`#[ignore]`（自动忽略纯注释行，移动已有 skip 不误报）。
  - `ASSERTIONS_REDUCED` 与 `ASSERTION_COMMENTED_OUT`：断言净减少或新增注释掉的断言行。
  - `EXCEPTION_SWALLOWED`：单行及**多行** Python `except ...:\n    pass` / `...` 与 JS/TS `} catch (e) {\n}`。

---

## 配置文件（`.diffseal.json`）

仓库根目录可选放置 `.diffseal.json` 省去重复传参（命令行参数优先级高于配置）：

```json
{
  "manifest": ".diffseal/manifest.json",
  "protect": ["tests/", "eval/", "data/raw/"],
  "key": "id",
  "require": ["id", "wild_type_seq", "mutant_seq"],
  "immutable": ["wild_type_seq"],
  "min_len_ratio": 0.85
}
```

---

## 接入 Git · Claude Code · AGENTS.md

```bash
# 1. 默认阻断（fail-closed）的 Git pre-commit 钩子（同时核验暂存区 diff 与暂存区封条！）
#    CLI 缺失时默认 EXIT 1 阻断（仅显式 DIFFSEAL_ALLOW_MISSING=1 时放行）
diffseal hook install --target git --dry-run
diffseal hook install --target git --backup

# 2. 官方 Claude Code Stop Hook（.claude/settings.json）
#    一次覆盖工作区 + 暂存区 + 未跟踪受保护文件 + 封条清单
#    发现问题以 exit 2 + stderr 阻断结束，并遵循 stop_hook_active 防死循环
diffseal hook print --target claude

# 3. 写入 AGENTS.md / CLAUDE.md / GEMINI.md 的 3 条硬规则
diffseal hook print --target agents-md

# 4. 自检环境、配置、封条合法性、core.hooksPath、钩子可执行权限与 Claude 配置
diffseal doctor
```

---

## 可复现性能基准

本机 Apple Silicon macOS（Python 3.15，20,000 行 3 列 JSONL，纯标准库零依赖）实测：

| 操作 | 数据规模 | 核心耗时 | 进程总耗时 | Python 堆峰值内存 |
| --- | ---: | ---: | ---: | ---: |
| `seal`（流式） | 20,000 行 | `97.0 ms` | `145.3 ms` | **`259.5 KiB`** |
| `verify --manifest` | 20,000 行 | `101.1 ms` | `160.4 ms` | 流式 O(1) |
| `data verify`（流式有序） | 20,000 行 | `134.1 ms` | `179.7 ms` | **`295.7 KiB`** |
| `data verify --key id`（主键对齐） | 20,000 行 | `139.2 ms` | `188.3 ms` | 主键索引 |

运行全部 20 项回归与真实 Git 提交集成测试：

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
bash tests/test_install.sh
```

---

## 能力边界

- **结构与密码学核验，非语义评审**：`diffseal` 保证字段不被静默清空、截断、改类型或错配，但无法判断未锁定可变字段里的主观文本好坏，也不替代业务逻辑单测。
- **启发式 Diff 扫描**：测试弱化扫描基于 unified diff 文本规则而非多语言完整 AST 解析；非常规写法或语义空壳断言（如把有效断言改成 `assert True`）需结合真实 CI 与覆盖率检查共同防线。
- **不是操作系统沙箱**：若 Agent 在同一工作区拥有完整 Shell 写权限，理论上仍可手动修改本地文件；最高强度防线是在外部 CI、Git pre-commit 或独立只读验收步骤中运行 `diffseal`。详见 [SECURITY.md](SECURITY.md)。

## 开源协议

[MIT](LICENSE)
