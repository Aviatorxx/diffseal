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

## 本机实测输出（v1.2.0）

对 1,000 条 SFT JSONL 数据集（其中 47 条 `mut_00418`–`mut_00464` 的 `wild_type_seq` 和 `mutant_seq` 被静默清空）实测：

```text
$ diffseal data verify raw_sft.jsonl out_clean.jsonl \
    --key id --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[VERIFIED · EXIT 0] 1000 rows intact · sha256(wild_type_seq)=a690ca508819 · 13.8 ms

$ diffseal data verify raw_sft.jsonl out_tampered.jsonl \
    --key id --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[BLOCKED · EXIT 1] 3 violation(s) caught · 12.4 ms:
  - [SILENT_EMPTY_FIELD] mutant_seq: 47 keyed row(s) silently emptied (e.g. key=mut_00418, mut_00419, mut_00420, mut_00421, mut_00422)
  - [SILENT_EMPTY_FIELD] wild_type_seq: 47 keyed row(s) silently emptied (e.g. key=mut_00418, mut_00419, mut_00420, mut_00421, mut_00422)
  - [ROW_LINKAGE_MISMATCH] wild_type_seq: immutable value changed/swapped on 47 keyed row(s) (e.g. key=mut_00418, mut_00419, mut_00420, mut_00421, mut_00422)
```

有序流式模式（不传 `--key`，O(columns) 内存）：

```text
$ diffseal data verify raw_sft.jsonl out_clean.jsonl \
    --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[VERIFIED · EXIT 0] 1000 rows intact · sha256(wild_type_seq)=8b6f4ab4dc1d · 9.5 ms

$ diffseal data verify raw_sft.jsonl out_tampered.jsonl \
    --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[BLOCKED · EXIT 1] 3 violation(s) caught · 10.9 ms:
  - [SILENT_EMPTY_FIELD] mutant_seq: 47 required row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [SILENT_EMPTY_FIELD] wild_type_seq: 47 required row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [HASH_MISMATCH] HASH_MISMATCH(wild_type_seq): 8b6f4ab4dc1d != b3dfcee2d161
```

### 退出码协议

| 命令 | `0` | `1` | `2` |
| --- | --- | --- | --- |
| 标准命令（`data verify` / `seal` / `verify` / `diff audit` / `doctor`） | 核验通过 | 拦截到静默篡改或不变量违背 | 参数非法、空/非法清单、空目录封条、列名拼错、畸形 CSV 或 I/O 错误 |
| `hook claude-stop`（Claude Code 官方 Stop 协议） | 允许结束（核验通过或触发 `stop_hook_active` 防死循环） | — | 阻断结束并通过 `stderr` 把违规明细反馈给 Claude |

所有标准命令均支持 `--json` 结构化输出（包括非法 CLI 参数与退出码 `2` 的错误体）。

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
  - 深度校验 `.diffseal/manifest.json`（校验每个不可变列哈希、`keyed_rows` 和受保护文件哈希；拒绝 `{}` 或空目录封条；覆盖已有或 `--readonly` `0444` 封条必须显式传 `--force`）。v1.0.0 旧版 `schema_version: 1` 封条保持只读兼容核验并输出迁移提示。
  - **统一 `--key` + `--allow-row-delta` + `--immutable` 语义**：`data verify` 与 `manifest verify` 共用同一逐键引擎——允许最多 `N` 条合法删行，严禁替换或新增未知主键（`KEYS_ADDED`），并对所有保留行逐行核验不可变哈希与 `--min-len-ratio` 截断。
  - **统一 Git 与 Claude 钩子**：`verify --staged`、`hook pre-commit`、`hook claude-stop` 共用统一验证路径，自动合并 `.diffseal/manifest.json` 的 `protected_globs`、`.diffseal.json` 与 CLI `--protect`，同时拦截自定义保护目录内新建文件，并在 Claude Stop 中同时核验工作区与暂存区封条。
- **受保护路径审计（`diff audit --protect ...`）**：
  - 强制开启 `git -c core.quotepath=false -M`，正确识别中文路径、删除文件、移出受保护目录的重命名（`a_path` 与 `b_path` 双侧核验）以及受保护目录内的新增未跟踪文件。

### 2. 启发式检测（基于 Diff 文本规则）

- **`diff audit` 测试弱化扫描**（默认作用于测试文件，可用 `--no-test-scan` 关闭）：
  - `TEST_SKIP_INTRODUCED`：净新增的 `@pytest.mark.skip`、`@pytest.mark.xfail`、`unittest.skip`、`it.skip(`、`xit(`、`t.Skip(`、`#[ignore]`（忽略纯注释行但不误伤 Rust `#[ignore]` 属性，移动已有 skip 不误报）。
  - `ASSERTIONS_REDUCED` 与 `ASSERTION_COMMENTED_OUT`：断言净减少或新增注释掉的断言行。
  - `EXCEPTION_SWALLOWED`：单行（含 `try { run(); } catch {}`、`except: pass`）及**多行** Python `except ...:\n    pass` / `...` 与 JS/TS `} catch (e) {\n}`。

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

## 可复现性能基准与内存复杂度

本机 Apple Silicon macOS（Python 3.15，20,000 行 3 列 JSONL，`--min-len-ratio 0.85`，纯标准库零依赖）实测：

| 操作 | 数据规模 | 核心耗时 | 进程总耗时 | Python 堆峰值内存 | 内存复杂度 |
| --- | ---: | ---: | ---: | ---: | --- |
| `seal`（流式 + 32 桶直方图） | 20,000 行 | `116.2 ms` | `173.4 ms` | **`260.7 KiB`** | **O(columns)** |
| `verify --manifest`（流式） | 20,000 行 | `109.7 ms` | `164.1 ms` | O(columns) | **O(columns)** |
| `data verify`（流式有序 · 干净） | 20,000 行 | `285.4 ms` | `345.5 ms` | **`294.3 KiB`** | **O(columns)** |
| `data verify`（流式 · **2 万行全违规**） | 20,000 行 | — | — | **`289.4 KiB`** | **O(columns)** |
| `seal --key id`（严格逐键封条） | 20,000 行 | `224.3 ms` | `290.5 ms` | `19.2 MiB` | **O(rows)** |
| `verify --manifest`（严格逐键） | 20,000 行 | `280.8 ms` | `350.2 ms` | O(rows) | **O(rows)** |
| `data verify --key id`（主键对齐） | 20,000 行 | `256.0 ms` | `316.4 ms` | O(rows) | **O(rows)** |

运行全部 30 项回归测试与 20,000 行可复现基准：

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
bash tests/test_install.sh
python3 -c '
import json, tempfile, subprocess, sys, time
from pathlib import Path
with tempfile.TemporaryDirectory() as td:
    p = Path(td)
    rows = [json.dumps({"id": f"r_{i:05d}", "seq": f"MKTVRQERLKSIVRILERSKEPVSG{i:05d}", "label": i % 3}) for i in range(20000)]
    (p / "raw.jsonl").write_text("\n".join(rows) + "\n")
    (p / "out.jsonl").write_text("\n".join(rows) + "\n")
    t0 = time.perf_counter()
    r = subprocess.run([sys.executable, "skills/diffseal/scripts/diffseal.py", "data", "verify", str(p/"raw.jsonl"), str(p/"out.jsonl"), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], capture_output=True, text=True)
    print(f"wall={(time.perf_counter()-t0)*1000:.1f}ms | {r.stdout.strip()}")
'
```

---

## 能力边界

- **结构与密码学核验，非语义评审**：`diffseal` 保证字段不被静默清空、截断、改类型或错配，但无法判断未锁定可变字段里的主观文本好坏，也不替代业务逻辑单测。
- **启发式 Diff 扫描**：测试弱化扫描基于 unified diff 文本规则而非多语言完整 AST 解析；非常规写法或语义空壳断言（如把有效断言改成 `assert True`）需结合真实 CI 与覆盖率检查共同防线。
- **不是操作系统沙箱**：若 Agent 在同一工作区拥有完整 Shell 写权限，理论上仍可手动修改本地文件；最高强度防线是在外部 CI、Git pre-commit 或独立只读验收步骤中运行 `diffseal`。详见 [SECURITY.md](SECURITY.md)。

## 开源协议

[MIT](LICENSE)
