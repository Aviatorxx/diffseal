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

## 本机实测输出（v1.4.0）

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

- **多格式数据集核验（`data verify`）**：原生支持 **JSONL / JSON 数组（`[...]`）/ CSV / TSV** 与嵌套点路径（如 `messages.1.content`）。有序非过滤模式（`allow_row_delta == 0` 且未启用 `--key` / `--ignore-order`）下，**全部 4 种格式（含单文件 JSON 数组，基于标准库 `JSONDecoder.raw_decode()`）均采用 `O(columns)` 流式常量内存**；启用 `--key`、`--ignore-order` 或无主键 `--allow-row-delta > 0` + `--immutable` 时为 `O(rows)` 内存。
  - `ROW_COUNT_MISMATCH`：精确行数守恒（可用 `--allow-row-delta N` 限定合法过滤上限）。
  - `COLUMNS_DROPPED`：拦截删列；拼错 `--require` / `--immutable` / `--key` 列名直接 `EXIT 2` 报错，绝不静默放行。
  - `SILENT_EMPTY_FIELD`：统一检测**全部列**的空字符串、`null` 与单条记录字段删除（指定 `--immutable id` 不会缩小其他列检查；主键封条基于全列并集生成逐行 `empty`；无主键 `--allow-row-delta > 0` + `--immutable` 绑定逐行非空列位掩码 `row_non_empty_masks`，可拦截“删掉原本为空的行同时清空一条保留行”）。
  - `PLACEHOLDER_SUBSTITUTION`：拦截新增的 `[omitted]`、`[redacted]`、`<removed>`、`...`、`TODO`；过滤/乱序下按多重集增量比对，原有数据自带占位符不误报。
  - `SILENT_TRUNCATION`：对**全部非空长度（$\ge 1$ 字符）**执行 `--min-len-ratio` 检测：
    - **严格逐行比例校验**：有序 `data verify`（只要实际行数未变，即便 `--allow-row-delta > 0`）与 `--key` 模式（`data verify --key` 及主键 `verify --manifest`）。
    - **排序长度分布校验**：无主键 `--ignore-order` 的 `data verify`。
    - **零误报高精度有界直方图校验**：无主键流式 `seal` / `verify --manifest` 结合 `min_len`、`total_chars` 与固定高精度对数直方图（`len_hist`：1–50 逐字符精确 + ~1.02 倍几何分桶）及严格比例边界不等式，合法微调（`128→127` / `100→85` @ `0.85`）零误报，且可在 `O(columns)` 内存下拦截被短行与变长行双重掩盖的低至 `< 83.3%` 的截断（如 `100→80` 配 `100→120`）。
  - `HASH_MISMATCH` 与 `ROW_LINKAGE_MISMATCH`：**保留数据类型的 SHA-256**（严格区分 `1` vs `"1"`、`True` vs `"true"`、`None` vs `""`、`1` vs `1.0`、缺失 vs `null`）；支持 `--key <列>` 主键对齐、唯一性校验（`DUPLICATE_KEY`）与逐行绑定，无主键 `--ignore-order` 时自动计算多不可变列联合元组哈希防止跨行错配。
- **密码学封条清单（`seal` / `verify`）**：
  - 深度校验 `.diffseal/manifest.json`（`schema_version: 4`，严格校验 `row_count`、每个不可变列哈希、`keyed_rows` 内 `lens`/`imm`/`empty`/`ph`、`len_hist` 桶总和、`immutable_row_hashes`、`row_non_empty_masks` 与 `signature`；拒绝 `{}` 或空目录封条；覆盖已有或 `--readonly` `0444` 封条必须显式传 `--force`）。
  - **可选 HMAC-SHA256 封条防伪签名与外部只读路径**：支持通过 `DIFFSEAL_MANIFEST` 将封条存放在工作区外只读目录，并通过 `DIFFSEAL_SIGNING_KEY`（或 `DIFFSEAL_SIGNING_KEY_FILE`）自动签发/验签（CI 中配合 `--require-signature`）；即使本地 Agent 篡改数据并用 `--force` 重建封条，无密钥也无法伪造合法签名（立刻报 `MANIFEST_SIGNATURE_INVALID`）。
  - **跨版本向后兼容**：旧版 `schema_version: 1`（v1.0.0）、`schema_version: 2`（v1.1.0 主键封条及 v1.2.0）与 `schema_version: 3`（v1.3.0）均支持核验并输出清晰迁移提示。
  - **五入口一致性保证（`data verify` = `verify --manifest` = `verify --staged` = Git `pre-commit` = Claude `Stop`）**：由自动化 **20 场景 × 5 入口（100 次调用）** 差分测试矩阵验证判定 100% 一致。
  - **动态钩子配置合并**：安装的 Git `pre-commit` 与 Claude `Stop` 钩子运行时动态读取 `.diffseal.json`，并自动合并配置文件、显式 `--protect` 与清单内 `protected_globs`，同时核验工作区与暂存区（`git show :<path>`）。
- **受保护路径审计（`diff audit --protect ...`）**：
  - 强制开启 `git -c core.quotepath=false -M`，正确识别中文路径、删除文件、移出受保护目录的重命名（`a_path` 与 `b_path` 双侧核验）以及受保护目录内的新增未跟踪文件。

### 2. Python AST 语义测试审计与多语言启发式检测

- **Python `.py` 测试文件（基于标准库 `ast` 对比 Git `HEAD` / `--base`）**：
  - `ASSERTION_TAUTOLOGY`：精准拦截将真实断言偷换为 `assert True`、`assert 1`、`assert 1 == 1`、`assert x == x`、`self.assertTrue(True)`、`self.assertEqual(x, x)` 等永真空壳断言（按净增量比对，既有旧代码不误报）。
  - `TEST_BODY_EMPTIED`：拦截把 `def test_*` 测试函数掏空为仅 `pass` / `...` / `return` / docstring。
  - `EXCEPTION_SWALLOWED` 与 `ASSERTIONS_REDUCED`：识别 `except Exception: return` / `continue` / `print(...)` 等宽泛吞异常与真实有效断言净减少（不受多行折行或字符串字面量干扰）。
- **多语言 Diff 启发式扫描**（Python / JS / TS / Go / Rust / Java，可用 `--no-test-scan` 关闭）：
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

# 4. 生成远端 GitHub Actions CI 门禁（支持配合 DIFFSEAL_SIGNING_KEY 校验封条 HMAC 签名）
diffseal hook print --target github-ci > .github/workflows/diffseal.yml

# 5. 自检环境、配置、封条合法性、core.hooksPath、钩子可执行权限与 Claude 配置
diffseal doctor
```

---

## 可复现性能基准与内存复杂度

本机 Apple Silicon macOS（Python 3.15，20,000 行 3 列 JSONL 及 1.36 MB 单文件 JSON 数组 `[...]`，`--min-len-ratio 0.85`，纯标准库零依赖；核心耗时在不开启 `tracemalloc` 下测得，峰值堆内存由 `tracemalloc` 单独测得）：

| 操作 | 数据规模 | 核心耗时 | 进程总耗时 | Python 堆峰值内存 | 内存复杂度 |
| --- | ---: | ---: | ---: | ---: | --- |
| `seal`（流式 + 1.02× `len_hist`） | 20,000 行 | `191.3 ms` | `354.7 ms` | **`260.3 KiB`** | **`O(columns)`** |
| `verify --manifest`（流式） | 20,000 行 | `255.3 ms` | `361.2 ms` | **`154.5 KiB`** | **`O(columns)`** |
| `data verify`（流式 JSONL · 干净） | 20,000 行 | `437.5 ms` | `556.7 ms` | **`288.7 KiB`** | **`O(columns)`** |
| `data verify`（流式 JSONL · **2 万行全违规**） | 20,000 行 | `434.5 ms` | `676.2 ms` | **`288.8 KiB`** | **`O(columns)`** |
| `data verify`（流式 JSON 数组 `[...]`，1.36 MB） | 20,000 行 | `405.5 ms` | `494.7 ms` | **`525.6 KiB`** | **`O(columns)`** |
| `seal --key id`（严格逐键封条） | 20,000 行 | `334.6 ms` | `478.3 ms` | `23.6 MiB` | **`O(rows)`** |
| `verify --manifest`（严格逐键） | 20,000 行 | `865.6 ms` | `1103.3 ms` | `40.1 MiB` | **`O(rows)`** |
| `data verify --key id`（主键对齐） | 20,000 行 | `419.2 ms` | `613.6 ms` | `49.8 MiB` | **`O(rows)`** |

本地完整复现全部 42 项回归/差分测试与上表全部 8 项 20,000 行基准：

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
    print(f"{name:44s} | rc={r.returncode} | core={core:6.1f} ms | wall={wall:6.1f} ms | peak={pks}")
with tempfile.TemporaryDirectory() as td:
    p = Path(td)
    objs = [{"id": f"r_{i:05d}", "seq": f"MKTVRQERLKSIVRILERSKEPVSG{i:05d}", "label": i % 3} for i in range(20000)]
    rows = [json.dumps(r) for r in objs]
    bad = [json.dumps({"id": f"r_{i:05d}", "seq": "", "label": i % 3}) for i in range(20000)]
    raw_p, out_p, bad_p, arr_p, mu, mk = p/"raw.jsonl", p/"out.jsonl", p/"bad.jsonl", p/"raw.json", p/"mu.json", p/"mk.json"
    raw_p.write_text("\n".join(rows)+"\n"); out_p.write_text("\n".join(rows)+"\n"); bad_p.write_text("\n".join(bad)+"\n"); arr_p.write_text(json.dumps(objs))
    bench("seal (streaming + 1.02x len_hist)", lambda: diffseal.build_manifest([str(raw_p)], [], require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["seal", str(raw_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85", "--manifest", str(mu), "--force"], p)
    bench("verify --manifest (streaming)", lambda: diffseal.verify_manifest(mu), ["verify", "--manifest", str(mu)], p)
    bench("data verify (streaming JSONL, clean)", lambda: diffseal.verify_datasets(raw_p, out_p, require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(out_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
    bench("data verify (streaming JSONL, 20k failing)", lambda: diffseal.verify_datasets(raw_p, bad_p, require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(bad_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
    bench("data verify (streaming JSON array [...])", lambda: diffseal.verify_datasets(arr_p, arr_p, require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(arr_p), str(arr_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
    bench("seal --key id (strict keyed)", lambda: diffseal.build_manifest([str(raw_p)], [], key_col="id", require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["seal", str(raw_p), "--key", "id", "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85", "--manifest", str(mk), "--force"], p)
    bench("verify --manifest (strict keyed)", lambda: diffseal.verify_manifest(mk), ["verify", "--manifest", str(mk)], p)
    bench("data verify --key id (key-aligned)", lambda: diffseal.verify_datasets(raw_p, out_p, key_col="id", require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(out_p), "--key", "id", "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
EOF
```

---

## 能力边界

- **无主键流式直方图的极窄量化裕度（~1.7%）**：无主键 `seal` / `verify --manifest` 使用 1–50 逐字符精确 + ~1.02 倍固定对数分桶直方图（`O(columns)` 内存），对所有满足 `out_len / raw_len >= min_len_ratio` 的修改**数学保证零误报**，并确定拦截低于 `min_len` 或被短行掩盖且低于 `min_len_ratio / 1.02`（例如 `0.85` 下 `< 83.3%`）的截断；若需要在存在更短历史行的情况下精确卡死 `83.3%`–`85%` 区间，请启用 `--key <列>`。
- **无任何锚点列的无主键删行**：当 `--allow-row-delta > 0` 且既不指定 `--key` 也不指定 `--immutable` 时，删除原本为空的行同时清空一条保留行会使列空值数持平；只要指定 `--key <列>` 或 `--immutable <列>` 即可彻底闭环。
- **非 Python 测试文件仍为 Diff 启发式**：`.py` 测试文件采用 Python 标准库 `ast` 精准语义结构审计（拦住 `assert True` / `assert x == x` / 掏空函数体 / 宽泛吞异常），JS/TS/Go/Rust/Java 仍基于 unified diff 规则，需配合真实 CI 与覆盖率门禁。
- **结构与密码学核验，非语义评审**：`diffseal` 保证字段不被静默清空、截断、改类型或错配，但无法判断未锁定可变字段里的主观文本好坏，也不替代业务逻辑单测。
- **本地工作区 vs 外部信任锚**：若 Agent 在同一工作区拥有完整 Shell 写权限，理论上可改写本地未签名清单或钩子；生产建议将 `DIFFSEAL_MANIFEST` 指向工作区外只读卷，并在外部 CI（`diffseal hook print --target github-ci`）中配合 `DIFFSEAL_SIGNING_KEY` + `--require-signature` 完成不可伪造的最终验签。详见 [SECURITY.md](SECURITY.md)。

## 开源协议

[MIT](LICENSE)
