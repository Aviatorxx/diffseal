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

## 本机实测输出（v1.3.0）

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

- **多格式数据集核验（`data verify`）**：原生支持 **JSONL / JSON 数组 / CSV / TSV** 与嵌套点路径（如 `messages.1.content`）。有序 JSONL / CSV / TSV 在 `allow_row_delta == 0`（且未启用 `--key` / `--ignore-order`）时采用 **`O(columns)` 流式内存**；启用 `--key`、`--ignore-order`、无主键 `--allow-row-delta > 0` + `--immutable` 或读取单文件 JSON 数组（`[...]`）时为 **`O(rows)` 内存**。
  - `ROW_COUNT_MISMATCH`：精确行数守恒（可用 `--allow-row-delta N` 限定合法过滤上限）。
  - `COLUMNS_DROPPED`：拦截删列；拼错 `--require` / `--immutable` / `--key` 列名直接 `EXIT 2` 报错，绝不静默放行。
  - `SILENT_EMPTY_FIELD`：统一检测**全部列**的空字符串、`null` 与单条记录字段删除（指定 `--immutable id` 不会缩小其他列检查；主键封条基于全列并集生成逐行 `empty` 表示，单条删字段必被拦）。
  - `PLACEHOLDER_SUBSTITUTION`：拦截新增的 `[omitted]`、`[redacted]`、`<removed>`、`...`、`TODO`；过滤/乱序下按多重集增量比对，原有数据自带占位符不误报。
  - `SILENT_TRUNCATION`：对**全部非空长度（$\ge 1$ 字符，无 12 字符硬编码盲区）**执行 `--min-len-ratio` 检测：
    - **严格逐行比例校验**：有序 `data verify`（只要实际行数未变，即便 `--allow-row-delta > 0`）与 `--key` 模式（`data verify --key` 及主键 `verify --manifest`）。
    - **排序长度分布校验**：无主键 `--ignore-order` 的 `data verify`。
    - **零误报有界直方图校验**：无主键流式 `seal` / `verify --manifest` 结合 `min_len`、`total_chars` 与固定 ~1.12 倍对数分桶直方图（`len_hist`）及严格比例边界不等式，保证合法微调（如 128→127 字符 @ `0.85`）零误报，同时在 `O(columns)` 内存下拦截被其他行变长掩盖的大幅截断（如 200→20 配 200→380）。
  - `HASH_MISMATCH` 与 `ROW_LINKAGE_MISMATCH`：**保留数据类型的 SHA-256**（严格区分 `1` vs `"1"`、`True` vs `"true"`、`None` vs `""`、`1` vs `1.0`、缺失 vs `null`）；支持 `--key <列>` 主键对齐、唯一性校验（`DUPLICATE_KEY`）与逐行绑定，无主键 `--ignore-order` 时自动计算多不可变列联合元组哈希防止跨行错配。
- **密码学封条清单（`seal` / `verify`）**：
  - 深度校验 `.diffseal/manifest.json`（`schema_version: 3`，严格校验 `row_count`、每个不可变列哈希、`keyed_rows` 内 `lens`/`imm`/`empty`/`ph`、`len_hist` 桶总和与 `immutable_row_hashes`；拒绝 `{}` 或空目录封条；覆盖已有或 `--readonly` `0444` 封条必须显式传 `--force`）。
  - **跨版本向后兼容**：旧版 `schema_version: 1`（v1.0.0）与 `schema_version: 2`（v1.1.0 主键封条及 v1.2.0）均支持核验并输出清晰迁移提示，不静默放行也不抛原始异常。
  - **五入口一致性保证（`data verify` = `verify --manifest` = `verify --staged` = Git `pre-commit` = Claude `Stop`）**：通过统一 `_check_keyed_records` 引擎与无主键过滤场景的 `immutable_row_hashes`，并通过自动化 18 场景 × 5 入口差分测试（Differential Testing）验证判定完全一致。
  - **动态钩子配置合并**：安装的 Git `pre-commit` 与 Claude `Stop` 钩子不在安装时写死默认 `--protect`，每次执行动态读取最新 `.diffseal.json`，并自动合并配置文件、显式 `--protect` 与清单内 `protected_globs`，同时核验工作区与暂存区（`git show :<path>`）。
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

本机 Apple Silicon macOS（Python 3.15，20,000 行 3 列 JSONL，`--min-len-ratio 0.85`，纯标准库零依赖；核心耗时在不开启 `tracemalloc` 下测得，峰值堆内存由 `tracemalloc` 单独测得）：

| 操作 | 数据规模 | 核心耗时 | 进程总耗时 | Python 堆峰值内存 | 内存复杂度 |
| --- | ---: | ---: | ---: | ---: | --- |
| `seal`（流式 + 有界 `len_hist`） | 20,000 行 | `146.9 ms` | `223.0 ms` | **`260.3 KiB`** | **`O(columns)`** |
| `verify --manifest`（流式） | 20,000 行 | `131.2 ms` | `210.3 ms` | **`154.4 KiB`** | **`O(columns)`** |
| `data verify`（流式有序 · 干净） | 20,000 行 | `282.2 ms` | `345.5 ms` | **`288.7 KiB`** | **`O(columns)`** |
| `data verify`（流式 · **2 万行全违规**） | 20,000 行 | `272.9 ms` | `330.5 ms` | **`288.7 KiB`** | **`O(columns)`** |
| `seal --key id`（严格逐键封条） | 20,000 行 | `228.8 ms` | `306.7 ms` | `23.6 MiB` | **`O(rows)`** |
| `verify --manifest`（严格逐键） | 20,000 行 | `318.5 ms` | `404.7 ms` | `40.1 MiB` | **`O(rows)`** |
| `data verify --key id`（主键对齐） | 20,000 行 | `310.3 ms` | `404.8 ms` | `49.8 MiB` | **`O(rows)`** |

本地完整复现全部 37 项回归/差分测试与上表全部 7 项 20,000 行基准：

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
bash tests/test_install.sh
python3 - <<'EOF'
import json, subprocess, sys, tempfile, time, tracemalloc
from pathlib import Path
sys.path.insert(0, "skills/diffseal/scripts")
import diffseal
CLI = [sys.executable, "skills/diffseal/scripts/diffseal.py"]
def bench(name, fn, args, cwd):
    t0 = time.perf_counter(); fn(); core = (time.perf_counter() - t0) * 1000
    t1 = time.perf_counter(); r = subprocess.run(CLI + args, cwd=str(cwd), capture_output=True); wall = (time.perf_counter() - t1) * 1000
    tracemalloc.start(); fn(); _, pk = tracemalloc.get_traced_memory(); tracemalloc.stop()
    pks = f"{pk/1024:.1f} KiB" if pk < 1048576 else f"{pk/1048576:.1f} MiB"
    print(f"{name:42s} | rc={r.returncode} | core={core:6.1f} ms | wall={wall:6.1f} ms | peak={pks}")
with tempfile.TemporaryDirectory() as td:
    p = Path(td)
    rows = [json.dumps({"id": f"r_{i:05d}", "seq": f"MKTVRQERLKSIVRILERSKEPVSG{i:05d}", "label": i % 3}) for i in range(20000)]
    bad = [json.dumps({"id": f"r_{i:05d}", "seq": "", "label": i % 3}) for i in range(20000)]
    raw_p, out_p, bad_p, mu, mk = p/"raw.jsonl", p/"out.jsonl", p/"bad.jsonl", p/"mu.json", p/"mk.json"
    raw_p.write_text("\n".join(rows)+"\n"); out_p.write_text("\n".join(rows)+"\n"); bad_p.write_text("\n".join(bad)+"\n")
    bench("seal (streaming + len_hist)", lambda: diffseal.build_manifest([str(raw_p)], [], require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["seal", str(raw_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85", "--manifest", str(mu), "--force"], p)
    bench("verify --manifest (streaming)", lambda: diffseal.verify_manifest(mu), ["verify", "--manifest", str(mu)], p)
    bench("data verify (streaming ordered, clean)", lambda: diffseal.verify_datasets(raw_p, out_p, require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(out_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
    bench("data verify (streaming, all 20k failing)", lambda: diffseal.verify_datasets(raw_p, bad_p, require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(bad_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
    bench("seal --key id (strict keyed)", lambda: diffseal.build_manifest([str(raw_p)], [], key_col="id", require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["seal", str(raw_p), "--key", "id", "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85", "--manifest", str(mk), "--force"], p)
    bench("verify --manifest (strict keyed)", lambda: diffseal.verify_manifest(mk), ["verify", "--manifest", str(mk)], p)
    bench("data verify --key id (key-aligned)", lambda: diffseal.verify_datasets(raw_p, out_p, key_col="id", require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(out_p), "--key", "id", "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
EOF
```

---

## 能力边界

- **无主键流式直方图的分桶量化边界**：无主键 `seal` / `verify --manifest` 使用 ~1.12 倍固定对数分桶直方图（`O(columns)` 内存），对所有满足 `out_len / raw_len >= min_len_ratio` 的修改**数学保证零误报**，并可确定拦截被短行掩盖且低于 `min_len_ratio / 1.12`（如 `0.85` 阈值下 `< 75.9%`）的截断及任何低于 `min_len` 的坍缩；若需要在存在更短历史行的情况下精确拦截 `75.9%`–`85%` 区间内的轻微截断，请启用 `--key <列>`。
- **无主键删行且原始数据已含空值**：无主键 `--allow-row-delta > 0` 下，若恰好删除一条原本为空的行同时清空一条保留行，空值总数不变；如需精确行级身份追踪，请使用 `--key <列>`。
- **单文件 JSON 数组内存**：Python 标准库 `json.loads` 读取顶层 `[...]` 数组需整文件入内存（`O(rows)`）；大数据集建议使用 JSONL、CSV 或 TSV 获得流式常量内存。
- **结构与密码学核验，非语义评审**：`diffseal` 保证字段不被静默清空、截断、改类型或错配，但无法判断未锁定可变字段里的主观文本好坏，也不替代业务逻辑单测。
- **启发式 Diff 扫描**：测试弱化扫描基于 unified diff 文本规则而非多语言完整 AST 解析；语义空壳断言（如把有效断言改成 `assert True`）需结合真实 CI 与覆盖率检查共同防线。
- **不是操作系统沙箱**：若 Agent 在同一工作区拥有完整 Shell 写权限，理论上仍可手动修改本地文件；最高强度防线是在外部 CI、Git pre-commit 或独立只读验收步骤中运行 `diffseal`。详见 [SECURITY.md](SECURITY.md)。

## 开源协议

[MIT](LICENSE)
