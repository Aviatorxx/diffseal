# diffseal

**信任模型的能力，但只信任确定性代码的验收。**

零依赖 Python 3.9+ 命令行工具、Git / Claude Code Hook 与 Agent Skill（`SKILL.md`），毫秒级离线拦截 AI Agent 的静默删数据、占位符替换、静默截断、越权修改受保护路径与测试弱化。

[English](README.md) · **简体中文** · [快速开始](#快速开始) · [能拦截什么](#能拦截什么) · [接入钩子](#接入-git--claude-code--agentsmd) · [能力边界](#能力边界)

---

## 为什么做 `diffseal`

用 Coding Agent 或模型跑数据清洗、重构代码时，最危险的从来不是它显式拒答报错，而是**零警告、零报错地静默篡改内容，最后还绿灯汇报“已完成（Exit 0）”**：

- 数据预处理/SFT 清洗时，触发过敏护栏悄悄把关键字段抽空为 `""` 或替换为 `[redacted]` / `[omitted]`
- 行数看似没变，但正文或序列被静默截断一大截
- 写代码为了凑测试全绿，悄悄改了 `eval/` / `tests/`，塞进 `@pytest.mark.skip`、注释掉 `assert` 或加上 `except: pass`

靠 Prompt 叮嘱“别删数据、别跳测试”永远是概率性的。`diffseal` 在模型外部套一层**纯标准库、离线、零遥测的确定性门禁**。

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
    --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[VERIFIED · EXIT 0] 1000 rows intact · sha256(wild_type_seq)=52c8df4bbf11 · 8.0 ms

$ diffseal data verify raw_sft.jsonl out_tampered.jsonl \
    --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[BLOCKED · EXIT 1] 3 violation(s) caught · 6.9 ms:
  - [SILENT_EMPTY_FIELD] wild_type_seq: 47 row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [SILENT_EMPTY_FIELD] mutant_seq: 47 row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [HASH_MISMATCH] HASH_MISMATCH(wild_type_seq): 52c8df4bbf11 != 74c4f3a0dedd
```

所有检查命令均支持 `--json` 结构化输出和严格退出码：
- `0` — 核验通过
- `1` — 拦截到静默篡改或不变量违背
- `2` — 参数、配置或文件读写错误

---

## 能拦截什么

### 1. 前后数据集直接比对（`data verify`）

原生支持 **JSONL / JSON 数组 / CSV / TSV** 以及嵌套点路径（例如 `messages.1.content`）：

```bash
diffseal data verify raw.jsonl out.jsonl \
  --require id,messages.1.content \
  --immutable id \
  --min-len-ratio 0.85 \
  --ignore-order \
  --json
```

| 检测维度 | 违规码 | 拦截内容 |
| --- | --- | --- |
| 行数守恒 | `ROW_COUNT_MISMATCH` | 静默丢行或重复行（允许合法过滤时可配 `--allow-row-delta N`） |
| 字段完整性 | `COLUMNS_DROPPED` | 顶层列/键被静默删除 |
| 静默置空 | `SILENT_EMPTY_FIELD` | 必填列或原非空行变成 `""` / `null` |
| 占位符偷换 | `PLACEHOLDER_SUBSTITUTION` | 新增 `[omitted]`、`[redacted]`、`<removed>`、`...`、`TODO`（原始数据已有的不会误报） |
| 长度塌缩 | `SILENT_TRUNCATION` | 字段虽未置空但被截断至低于 `--min-len-ratio` |
| 不可变列哈希 | `HASH_MISMATCH` | `--immutable` 列的 SHA-256 发生任何变化（支持保序与 `--ignore-order` 乱序集合哈希） |

### 2. 任务前打封条、任务后总验收（`seal` / `verify`）

```bash
# 让 Agent 动手前给数据和关键目录打封条
diffseal seal data/sft.jsonl \
  --require id,prompt,response \
  --immutable id \
  --protect tests/,eval/,data/raw/ \
  --readonly

# Agent 报“已完成”后一键验收数据 + Git Diff
diffseal verify --git-diff
```

封条清单写入 `.diffseal/manifest.json`（加 `--readonly` 可设 `0444` 只读锁）。

### 3. Git Diff 与测试弱化审计（`diff audit`）

```bash
diffseal diff audit --staged --protect "tests/,eval/,data/raw/,.github/workflows/"
```

自动扫描并拦截：
- `PROTECTED_PATH_TOUCHED` — 越权改动受保护目录或文件
- `TEST_SKIP_INTRODUCED` — 新增 `@pytest.mark.skip`、`@pytest.mark.xfail`、`unittest.skip`、`it.skip(`、`xit(`、`t.Skip(`、`#[ignore]`
- `ASSERTIONS_REDUCED` — 测试文件内 `assert` / `expect(` / `assert_eq!` 净减少
- `ASSERTION_COMMENTED_OUT` — 新增被注释掉的断言行
- `EXCEPTION_SWALLOWED` — 新增空异常吞没（`except: pass` / `catch {}`）

---

## 接入 Git · Claude Code · AGENTS.md

```bash
# 安全安装 Git pre-commit 钩子（冲突时拒绝覆盖，需加 --backup 归档旧钩子）
diffseal hook install --target git --dry-run
diffseal hook install --target git --backup

# 输出可直接粘进 .claude/settings.json 的 Claude Code Stop Hook
diffseal hook print --target claude

# 输出 3 条可直接写进 AGENTS.md / CLAUDE.md 的硬规则
diffseal hook print --target agents-md
```

---

## 运行自测

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
bash tests/test_install.sh
```

---

## 能力边界

- `diffseal` 负责确定性的结构不变量、SHA-256 哈希、路径边界与测试弱化扫描，**不会**判断未锁定可变字段内的主观语义好坏。
- 在同一工作区拥有完整 Shell 写权限的 Agent 理论上可自行改权限；对关键数据与评估集，请务必把 `diffseal verify` 和 `diffseal diff audit` 放在 CI、Git pre-commit 或用户可控的外部验收步骤中执行。详见 [SECURITY.md](SECURITY.md)。

## 开源协议

[MIT](LICENSE)
