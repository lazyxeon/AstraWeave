# AstraWeave GitHub Pages Production-Grade Transformation Plan

**Date**: 2026-01-02  
**Status**: Strategic Plan  
**Authors**: Multi-Agent Analysis (Explorer, Auditor, Maintainer, ToT-Reasoner)

---

## Executive Summary

AstraWeave has a **documentation foundation** with 1,078+ files and 2M+ words of content, but the GitHub Pages deployment requires significant infrastructure improvements to achieve production-grade quality. This plan addresses:

- **Publishing**: `docs.yml`, `benchmark-dashboard.yml`, and `benchmark_alert.yml` each publish with `peaceiris/actions-gh-pages@v4`. `docs.yml` and `benchmark-dashboard.yml` set `keep_files: true`. `benchmark_alert.yml` does not set `keep_files`, so that step replaces files under `dashboard/benchmark_data` and leaves the book. None sets `force_orphan`. The book, `dashboard/benchmark_dashboard/`, and `dashboard/benchmark_data/` are separate directories.
- **Content Gaps**: 4 of 77 markdown pages under `docs/src`, excluding `SUMMARY.md`, are under 50 bytes (about 5%). The six `docs/src/dev/*.md` pages are 8726 to 14280 bytes.
- **Missing Features**: The comparison table lists 8 features. mdBook plugins (`mdbook-mermaid`), a custom 404, basic search, a partial code-copy button, and a sitemap are present. The docs job runs `docs/scripts/generate-sitemap.sh docs/book`, which writes `docs/book/sitemap.xml`. A version selector and analytics are absent. Deployment stability is the three separate publishes above.
- **Infrastructure**: `book.toml` enables `mdbook-mermaid`, and `docs.yml` installs it

**Current Grade**: D+ (Functional but fragile)  
**Target Grade**: A (Production-ready, best-in-class)  
**Estimated Total Effort**: 9-17 hours for core fixes, 12 weeks for full transformation

---

## Current State Analysis

The rows below are the tree at this head, not the 2026-01-02 inventory.

### What We Have

| Component | Status | Notes |
|-----------|--------|-------|
| **mdBook Framework** | Working | docs/book.toml configured |
| **78 Source Pages** | docs/src/ | SUMMARY.md navigation |
| **Benchmark Dashboard** | Working | tools/benchmark-dashboard/ |
| **Cargo Doc Integration** | Partial | 10 `--package` names in the Build API documentation step of `docs.yml` |
| **GitHub Actions** | 3 Workflows | docs.yml, benchmark-dashboard.yml, and benchmark_alert.yml publish to gh-pages |
| **gh-pages Branch** | Exists | Active deployment target |

### Critical Issues Identified

| ID | Issue | Severity | Impact |
|----|-------|----------|--------|
| **C-001** | Resolved at this head: three `peaceiris/actions-gh-pages@v4` publishes, no `force_orphan` | — | Book, dashboard UI, and benchmark data use separate directories |
| **C-002** | Resolved at this head: `docs.yml` runs `touch book/.nojekyll` | — | Jekyll processing stays off |
| **C-003** | 3 references in `docs/src/veilweaver/overview.md` to one external repository URL (HTTP 404; the clone line adds a `.git` suffix) | HIGH | Those three links 404 |
| **C-004** | 4 pages under 50 bytes, all under `docs/src/core-systems/ai/` | HIGH | Poor user experience |
| **C-005** | `mdbook-mermaid` is enabled | MEDIUM | `docs.yml` runs lychee on `docs/book/**/*.html` with `continue-on-error: true`, and skips that step on `workflow_dispatch` when `skip_link_check` is set. `book.toml` has no link-check preprocessor, so `mdbook build` does not check links. The admonish preprocessor stays commented out. |

### Content Completeness

```
Current Content Status:

Complete Pages (>100 lines):    52 pages
Partial Pages (50-100 lines):   18 pages
Stub Pages (<50 bytes):         4 pages
Other pages:                    4 pages

Highest Quality:
- architecture/overview.md (406 lines)
- architecture/ai-native.md (685 lines)
- getting-started/installation.md (298 lines)
- getting-started/quick-start.md (81 lines)
- examples/index.md (64 lines)

Core system pages at this head (not stubs):
- core-systems/audio.md (4604 bytes)
- core-systems/physics.md (6176 bytes)
- core-systems/rendering.md (17456 bytes)
- core-systems/navigation.md (16319 bytes)
- core-systems/networking.md (4771 bytes)
- core-systems/input.md (4512 bytes)

Pages under 50 bytes:
- core-systems/ai/behavior-trees.md (17 bytes)
- core-systems/ai/planning.md (17 bytes)
- core-systems/ai/perception.md (17 bytes)
- core-systems/ai/tools.md (15 bytes)
```

---

## Phase 0: Critical Infrastructure Fixes (1-2 Hours)

**Priority**: MUST DO IMMEDIATELY before any new deployments

### Task 0.1: Unify GitHub Pages Deployment Actions

**Problem**: Regression Alerts published `./docs` to `dashboard`, and Documentation copied `docs/archive/benchmark_dashboard` into `docs/book/dashboard/benchmark_dashboard`. That pair replaces the dashboard at `dashboard/benchmark_dashboard`. `docs.yml` deploys with `peaceiris/actions-gh-pages@v4` and `keep_files: true`. `benchmark-dashboard.yml` publishes to `dashboard/benchmark_dashboard` with `keep_files: true`. No workflow sets `force_orphan`.

**Solution**: The alert job publishes `./docs/benchmark_data` to `dashboard/benchmark_data` and leaves `force_orphan` unset. Documentation does not copy the archived dashboard into the book.

**Publishers**:

1. **`.github/workflows/docs.yml`** deploy step:
```yaml
- name: Deploy to GitHub Pages
  if: (github.event_name == 'push' && github.ref == 'refs/heads/main') || github.event_name == 'workflow_dispatch'
  uses: peaceiris/actions-gh-pages@v4
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    publish_dir: ./docs/book
    publish_branch: gh-pages
    keep_files: true
    commit_message: 'Deploy mdBook documentation: ${{ github.sha }}'
```

2. **`.github/workflows/benchmark_alert.yml`** publish step:
```yaml
- name: Deploy dashboard to GitHub Pages
  if: steps.merge.outputs.healthy == 'true' && success()
  uses: peaceiris/actions-gh-pages@v4
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    publish_dir: ./docs/benchmark_data
    publish_branch: gh-pages
    destination_dir: dashboard/benchmark_data
    commit_message: "Update benchmark dashboard (${{ github.sha }})"
    user_name: 'github-actions[bot]'
    user_email: 'github-actions[bot]@users.noreply.github.com'
```

`docs.yml` must not copy `docs/archive/benchmark_dashboard` onto the book dashboard. `assert_docs_no_archive_benchmark_dashboard_copy` reads `working-directory` from the step, then the job `defaults.run`, then the workflow `defaults.run`. It strips a `github.workspace` expression and the `$GITHUB_WORKSPACE`, `${GITHUB_WORKSPACE}`, and `GITHUB_WORKSPACE` prefixes from that directory and from shell words. `cd` and `pushd` use the second word. An option in the `pushd` word is not a directory. `popd` pops the directory stack and does not read a directory word. A directory change before a newline or `;` replaces the directory for later commands. A directory change before `||`, or before `&&` when another command follows, keeps the earlier directory beside the new one, including when the next command is flush against `&&` or `||`. A command after `&&` or `||`, including an assignment-only command, may not run, so the earlier state is kept beside the new one. A directory change before a single `|` or a single `&` does not apply. `set +e`, `set "+e"`, `set +o errexit`, and `set -o errexit` change errexit, including when the option word is quoted. An assignment, `builtin`, or `command` prefix may stand in front of `set`. A `set` inside an `if` compound or after `&&` or `||` keeps the earlier errexit beside the new one. `set +e` keeps the earlier directory beside a later `cd` or `pushd` until `set -e`. The shell template is read from the step, then the job `defaults.run`, then the workflow `defaults.run`. An unset shell starts with errexit on. A bash, sh, or dash template starts with errexit on only when it passes `-e` or `-o errexit`. `bash {0}` starts with errexit off. Words after `{0}` are script arguments and do not change errexit. `shopt -u -o errexit` and `shopt -uo errexit` turn errexit off, and `shopt -s -o errexit` turns it on. A redirection operator that contains `&` or `|` is not a command separator. A function body runs when that function is called, and the call binds the function's arguments. `cd -` uses the previous directory, including the workspace root. Distinct previous directories stay in their states. An `OLDPWD` assignment sets that directory when the value is not empty. An empty value does not name the workspace root, and `cd -` stays in the current directory. A `cd` stores the previous directory in `OLDPWD`, and a later `cd` of that parameter uses it. `cd` with no operand uses `HOME` when `HOME` is set. `~`, `~-`, and `~+` expand when an unquoted assignment is stored, and on an unquoted `cd` operand or an unquoted copy operand, including a slash after the tilde. A `~/` prefix also expands when the slash is unquoted and the rest of the word is quoted, including an assignment (`A=~/"path"`), `cd ~/"archive"`, and a function argument. `~"/path"` and a fully quoted tilde stay literal. A tilde that came from a parameter stays literal. `cd` resolves with the shell normalizer, so a backslash in `$'docs\\archive'` stays in the path and the `cd` fails. `test_tilde_expands_when_assigned_matches_bash`, `test_quoted_tilde_stays_literal_matches_bash`, `test_partial_tilde_matches_bash`, and `test_cd_backslash_and_quoted_tilde_match_bash` compare those cases with bash. `pushd +N` rotates the directory stack. `CDPATH` is searched for a `cd` operand with no slash, including a `CDPATH` prefix assignment on that `cd`. A workspace prefix in that value is resolved from the workspace root. A stored variable in a directory word is expanded, including when the word is quoted, when the value holds a parameter, and when more text follows the parameter in the word. A single-quoted assignment value is not expanded, and a workspace prefix inside that value is not stripped. A `$GITHUB_WORKSPACE`, `${GITHUB_WORKSPACE}`, or `GITHUB_WORKSPACE` prefix is resolved from the workspace root. A run block that contains an unmodeled construct is rejected. The constructs are found on parsed command words after quote removal, ANSI-C `$'...'` decoding, locale `$"..."` quotes, and empty-quote joins. Those quote forms are also decoded on operand words before the path is resolved. Locale quotes use double-quote escapes and keep a backslash bash keeps. `\$` and `\`` stay escaped, so a later parameter scan does not expand that dollar. `test_locale_quote_keeps_backslash_matches_bash` and `test_locale_escaped_dollar_stays_literal` compare those words with bash. A decoded ANSI-C backslash stays in the path word, and a quoted trailing space or tab stays on that word. Compound keywords `if`, `then`, `else`, `elif`, `fi`, `do`, `done`, `for`, `while`, `until`, `case`, `esac`, `in`, `!`, `{`, and `}` are not commands. They are: a command name that is not a plain literal (`command-word`); `eval`; `trap`; `alias`; `source` (`.` or `source`); an unquoted glob character (`*`, `?`, or `[`); an unquoted backslash, and a hex, octal, or unicode `\u` or `\U` escape inside an ANSI-C quote; `set --`; brace expansion; a subshell, including a function body written as parentheses; `exec` or `env` (`wrapper`); `command` or `builtin` followed by an option other than `-v` or `-V` (`command-option`); `cd -P`, `cd --`, or another `cd` option (`cd-option`); `printf`, `read`, `mapfile`, `readarray`, `declare`, `typeset`, `local`, `readonly`, `export`, or `getopts` (`binding`); an `IFS` assignment or an `IFS` append; a here-string; a process substitution; `bash`, `sh`, or `dash` with `-c` or a non-literal argument (`shell-c`); a for-loop variable binding (`for-binding`); a case statement (`case`); a coproc prefix (`coproc`); and a tilde form other than `~`, `~-`, `~+`, or a slash after one of those (`tilde`). Call depth over the cap is rejected the same way. A row in `scripts/ci/pages_unmodeled_allowlist.txt` exempts one step only while the sha256 of that step's run text equals the digest in the row. The columns are the workflow path, the job key, the step name, and the digest. The exemption skips the unmodeled-construct rejection and the call-depth rejection. An edit voids the exemption. A copy the checker models is still reported. The entries are `docs.yml` `build-and-deploy` Build API documentation, `docs.yml` `build-and-deploy` Check for broken links, `benchmark-dashboard.yml` `benchmark-and-deploy` Prepare Dashboard Assets, and `benchmark-dashboard.yml` `benchmark-and-deploy` Verify deployed assets. The errexit scan, the paren scan, the backtick scan, the shell word scan, and the shell template scan raise if the index does not advance. The shell scan raises if its index does not advance. A quoted `if`, `elif`, `then`, `else`, or `fi` is not a reserved word. A relative word is joined onto the current directory. A word that begins with `/` is resolved from the workspace root. A quoted metacharacter stays literal. More than one match fails that directory change and keeps earlier copies. While errexit is on, later commands in that state do not run. Distinct shell states are capped at 32, and passing that cap raises. 32 states do not raise. 33 states raise. A quoted literal expression scan raises if its index does not advance. A blank or non-string `working-directory` is ignored. A source that is `docs/archive/benchmark_dashboard`, a file under it, or an ancestor (`docs/archive`, `docs`) counts when the other path is the book dashboard. The copy command is `cp`, `mv`, or `rsync`, matched by basename. A leading `command` or `builtin` word is skipped before `cd`, `pushd`, `popd`, and a copy, including when that word is quoted. A leading `{` group token is skipped the same way. A leading redirection is skipped the same way, including a file-descriptor redirection and more than one redirection. A leading `if`, `elif`, `then`, `else`, `fi`, `do`, `done`, `for`, `while`, `until`, `case`, `esac`, `in`, `!`, or a brace-group token is skipped when the word is unquoted, so a copy or directory change after `then` or `do` is read, including when it shares the command with `then` or `else`. A `cd`, `pushd`, `popd`, or assignment-only command inside an `if` compound is kept together with the state from before that command. A later copy is checked against each of those states. An unconditional `cd`, `pushd`, `popd`, or assignment still replaces the state. That scan raises if its index does not advance. `command` followed by an option is left in place. A leading `NAME=value` is skipped. An assignment-only command expands a workspace prefix and a stored parameter in the value, then stores it when no unexpanded `$name` and no backtick remain. A single-quoted dollar is stored escaped. `+=` appends to the stored value. A single-quoted dollar stays escaped in a later ordinary word. `eval` of a parameter, and a trap body taken from a parameter, parse that value again, so a modeled copy on an exempt step is still reported. A later copy word that is `$name`, `${name}`, `$n`, or `${n}` uses it, including a one-character name and more text in the same word. An unquoted expansion splits on space, tab, and newline, including a function argument. A quoted expansion stays one field. An unquoted operand is pathname-expanded after that split, including a function argument. A quoted operand stays literal, including a quoted function argument (`test_quoted_function_argument_stays_literal`). POSIX classes such as `[[:alpha:]]` match one character. The match is relative to the current directory, so `cd docs` then an unquoted `archive/benchmark_dashboar?` matches under `docs`. `shopt -s extglob` and `shopt -s nocaseglob` apply to that expansion. `set -f` and `set -o noglob` leave the pattern literal. An absolute pattern is not searched in the workspace. A glob that matches only an ancestor of the archive does not count as a copy of the archive. `docs/archive/*` and `docs/archive/.` still do, because those operands copy the directory contents. Three or more copy operands use the last as the destination. That copy does not count unless the destination is an existing directory or `docs/book/dashboard`. `test_unquoted_field_split_matches_bash`, `test_pathname_expansion_matches_bash`, `test_posix_class_and_cwd_glob_match_bash`, `test_extglob_nocase_and_noglob_match_bash`, and `test_copy_false_positives_match_bash` compare those cases with bash. `set` stores operands that do not start with `-` or `+`. A clustered `o` consumes the next option name, so `set -euo pipefail ARCHIVE` stores `ARCHIVE` and not `pipefail`. A later `set` that only sets options keeps the earlier operands. Unquoted `set` operands split, pathname-expand, and tilde-expand. A quoted `set` operand stays one field. `shift` drops that many positional parameters, and a failed `shift` stops the state while errexit is on. `set --` still ends options. `test_set_positionals_match_bash`, `test_clustered_set_matches_bash`, `test_set_operand_expansion_matches_bash`, and `test_shift_matches_bash` compare those cases with bash. The assignment scan raises if its index does not advance. `cp` and `mv` contribute a `--target-directory=` or `--target=` value. `echo`, `echo -n`, and `echo -e` of literal words, including several words joined on a space, and `printf %s` of one literal word, are reduced when `$(...)` or backticks are the whole word, including an assignment value before the recordable check. `test_echo_assignment_matches_bash` and `test_echo_and_printf_literals_match_bash` compare those reductions with bash. The check reads one step at a time.

A step whose `uses` contains `gh-pages` or `github-pages` is checked. When that `uses` also contains `github-pages-deploy-action`, the step is held to `folder`, `target-folder`, `single-commit`, `branch`, and `force`. `folder` and `target-folder` use the same normalization as `publish_dir`, including a dropped leading slash. `folder` must stay off `docs/archive/benchmark_dashboard` and files under it. Ancestors are not that check. A missing `folder` does not raise. `target-folder` must be present. A missing value, a blank value, and a path that normalizes to empty are the worktree root, and that root raises. `.`, `/`, and `dashboard/benchmark_dashboard/../..` are that root. `target-folder` must not be `dashboard` or `dashboard/benchmark_dashboard`, or a path under that directory, and must not be `dashboard/benchmark_data` or a path under it. `single-commit` must be unset or a known false. `branch` must be unset, blank, or `gh-pages`. `force` must be YAML false or the false string. Unset `force` is not false. Other inputs on that step are not read. Otherwise the step is read as peaceiris: `keep_files` must stay true, and `force_orphan` must stay unset or a known false. Known false is YAML false, or a string that is `false` after surrounding space is removed and the letters are uppercased. `publish_dir` must stay off `docs/archive/benchmark_dashboard` and files under it. Ancestors such as `docs` and `docs/archive` are not that check. `destination_dir` must not be `dashboard` or `dashboard/benchmark_dashboard`, or a path under that directory. A quoted literal in `${{ }}` is reduced before those path checks. Another `destination_dir` stays allowed while `keep_files` is true.

The alert publish step must use `publish_branch: gh-pages`, must leave `external_repository` unset or the empty string, and must leave `force_orphan` unset or a known false. A step whose `uses` contains `github-pages-deploy-action` is held to `folder`, `target-folder`, `single-commit`, `branch`, `repository-name`, and `force`. The peaceiris input names on that step are not read. `folder` must be `docs/benchmark_data` and `target-folder` must be `dashboard/benchmark_data`. A value whose first non-space character is `/` does not match. `./` and a trailing slash still match. `single-commit` must be unset or a known false. `branch` must be unset, blank, or `gh-pages`. `repository-name` must be unset or the empty string. A value that is only space does not pass. `force` must be YAML false or the false string above. Unset `force` is not false.

Untested classes, also named on `assert_docs_no_archive_benchmark_dashboard_copy`: a copy split across multiple steps; a copy performed by a `uses:` action; a command word other than `cp`, `mv`, or `rsync`, aside from the rejected constructs named above; a `|`, `&`, or `;` inside a command substitution; `actions/deploy-pages`; `actions/upload-pages-artifact`; a `destination_dir`, `publish_dir`, `folder`, or `target-folder` expression that is not a quoted literal; a command substitution other than `echo`, `echo -n`, or `echo -e` of literal words, or `printf %s` of one literal word; a `pushd` directory that is not the second word; a glued `-t` destination; a working-directory expression other than `github.workspace`; any input other than `folder`, `target-folder`, `single-commit`, `branch`, and `force` on a documentation step whose `uses` contains `github-pages-deploy-action`; a `folder` or `target-folder` that begins with a backslash; a parameter expansion other than `$name`, `${name}`, `$n`, and `${n}`; a `cd` of `$RUNNER_TEMP`; a copy run through `sudo`, `time`, `xargs`, or `nohup`; an assignment prefix in front of `command cd`. The allowlist exemption covers one step only while the sha256 of its run text matches `scripts/ci/pages_unmodeled_allowlist.txt`. It skips the unmodeled-construct rejection and the call-depth rejection. A modeled copy on an exempt step is still reported. A stale or edited row is not exempt.

**Result**:
- mdBook docs at: `https://lazyxeon.github.io/AstraWeave/`
- Benchmark history JSONL file: `https://lazyxeon.github.io/AstraWeave/dashboard/benchmark_data/benchmark_history.jsonl`
- Interactive dashboard UI remains at: `https://lazyxeon.github.io/AstraWeave/dashboard/benchmark_dashboard/`

**Effort**: 15 minutes

---

### Task 0.2: Add `.nojekyll` File

**Status**: Done. `docs.yml` already runs `touch book/.nojekyll`.

**Problem**: GitHub Pages may process files through Jekyll, breaking certain assets.

**Solution**: Add to `docs.yml` workflow:

```yaml
- name: Build mdBook documentation
  run: |
    cd docs
    mdbook build
    mkdir -p book/api
    cp -r ../target/doc/* book/api/
    echo '<meta http-equiv="refresh" content="0; url=astraweave_core/index.html">' > book/api/index.html
    touch book/.nojekyll  # already present in docs.yml
```

**Effort**: 2 minutes

---

### Task 0.3: Fix Broken SUMMARY.md Links

**Problem**: Lines 55-58 reference non-existent `../../Games-VEILWEAVER/` directory.

**Solution**: Comment out or replace with placeholder:

```markdown
# Reference Implementation
# Note: Veilweaver is developed in a separate repository
- [Veilweaver Overview](./veilweaver-placeholder.md)
```

Create `docs/src/veilweaver-placeholder.md`:
```markdown
# Veilweaver: Reference Implementation

> **Coming Soon**: Veilweaver documentation is being migrated to this documentation site.

For now, see the [GitHub repository](https://github.com/lazyxeon/Games-VEILWEAVER) for the latest Veilweaver information.
```

Also fix line 85 (broken roadmap link):
```markdown
- [Roadmap](./resources/roadmap.md)  # Use actual local path
```

**Effort**: 15 minutes

---

### Task 0.4: Validate Unified Deployment

**Action**: After implementing Tasks 0.1-0.3:
1. Push changes to main branch
2. Wait for both workflows to complete
3. Verify both URLs accessible:
   - https://lazyxeon.github.io/AstraWeave/
   - https://lazyxeon.github.io/AstraWeave/dashboard/benchmark_dashboard/
   - https://lazyxeon.github.io/AstraWeave/dashboard/benchmark_data/benchmark_history.jsonl

**Effort**: 30 minutes (including wait time)

---

## Phase 1: Production Essentials (2-4 Hours)

**Priority**: Required for professional documentation site

### Task 1.1: Install Essential mdBook Plugins

**Plugins to Install**:
| Plugin | Purpose | Priority |
|--------|---------|----------|
| `mdbook-mermaid` | Architecture diagrams | P0 |
| `mdbook-admonish` | Warning/note callouts | P0 |
| `mdbook-linkcheck` | Validate internal/external links | P0 |

**Update `docs/book.toml`**:
```toml
[preprocessor.mermaid]
command = "mdbook-mermaid"

[preprocessor.admonish]
command = "mdbook-admonish"
assets_version = "3.0.2"

[output.linkcheck]
follow-web-links = true
traverse-parent-directories = false
exclude = ["localhost", "127.0.0.1"]
```

**Update `.github/workflows/docs.yml`**:
```yaml
- name: Install mdBook and plugins
  run: |
    cargo install mdbook mdbook-mermaid mdbook-linkcheck mdbook-admonish
    mdbook-admonish install docs  # Initialize admonish CSS
```

**Effort**: 1 hour

---

### Task 1.2: Create Custom 404 Page

**Status**: Done. `docs/src/404.md` exists and `book.toml` sets `input-404 = "404.md"`.

**Create `docs/src/404.md`**:
```markdown
# Page Not Found

The page you're looking for doesn't exist or has been moved.

## Quick Links
- [Home](./README.md)
- [Getting Started](./getting-started/quick-start.md)
- [API Documentation](./api/index.md)
- [Examples](./examples/index.md)

## Need Help?
- [FAQ](./resources/faq.md)
- [Troubleshooting](./resources/troubleshooting.md)
- [Report a broken link](https://github.com/lazyxeon/AstraWeave/issues/new?labels=documentation)
```

**Update `docs/book.toml`**:
```toml
[output.html]
input-404 = "404.md"
```

**Effort**: 20 minutes

---

### Task 1.3: Create Functional API Documentation Landing Page

**Rewrite `docs/src/api/index.md`**:
```markdown
# API Documentation

Browse the generated Rust API documentation for AstraWeave crates.

## Core Engine
- [astraweave_core](astraweave_core/index.html) - Core ECS, simulation, and world systems
- [astraweave_ecs](astraweave_ecs/index.html) - Entity Component System implementation

## AI & Behavior
- [astraweave_ai](astraweave_ai/index.html) - AI orchestration and planning
- [astraweave_behavior](astraweave_behavior/index.html) - Behavior trees and GOAP
- [astraweave_llm](astraweave_llm/index.html) - LLM integration layer

## Rendering & Graphics
- [astraweave_render](astraweave_render/index.html) - wgpu-based renderer
- [astraweave_materials](astraweave_materials/index.html) - PBR material system

## Physics & Navigation
- [astraweave_physics](astraweave_physics/index.html) - Rapier3D integration
- [astraweave_nav](astraweave_nav/index.html) - Navmesh and pathfinding

## Gameplay Systems
- [astraweave_gameplay](astraweave_gameplay/index.html) - Combat, crafting, dialogue
- [astraweave_terrain](astraweave_terrain/index.html) - Voxel terrain generation

> **Note**: API docs are auto-generated from source code on every push to main.
```

**Effort**: 30 minutes

---

### Task 1.4: Add Copy-to-Clipboard for Code Blocks

**Status**: `docs/theme/clipboard.js` exists and `book.toml` lists it under `additional-js`. `docs/theme/clipboard.css` is still absent.

**Create `docs/theme/clipboard.js`**:
```javascript
(function() {
    const blocks = document.querySelectorAll('pre code');
    blocks.forEach(function(block) {
        const button = document.createElement('button');
        button.className = 'copy-button';
        button.textContent = 'Copy';
        button.addEventListener('click', function() {
            navigator.clipboard.writeText(block.textContent);
            button.textContent = 'Copied!';
            setTimeout(() => button.textContent = 'Copy', 2000);
        });
        block.parentNode.insertBefore(button, block);
    });
})();
```

**Create `docs/theme/clipboard.css`**:
```css
.copy-button {
    position: absolute;
    right: 5px;
    top: 5px;
    padding: 4px 8px;
    font-size: 12px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 4px;
    cursor: pointer;
    opacity: 0;
    transition: opacity 0.2s;
}
pre:hover .copy-button { opacity: 1; }
pre { position: relative; }
```

**Update `docs/book.toml`**:
```toml
[output.html]
additional-js = ["theme/clipboard.js"]
additional-css = ["theme/clipboard.css"]
```

**Effort**: 30 minutes

---

### Task 1.5: Link Benchmark Dashboard from Main Docs

**Add to `docs/src/SUMMARY.md`** under Resources:
```markdown
# Resources

- [FAQ](./resources/faq.md)
- [Performance Tips](./resources/performance.md)
- [Best Practices](./resources/best-practices.md)
- [Common Patterns](./resources/patterns.md)
- [Troubleshooting](./resources/troubleshooting.md)
- [Community](./resources/community.md)
- [Roadmap](./resources/roadmap.md)
- [Benchmark Dashboard](https://lazyxeon.github.io/AstraWeave/dashboard/benchmark_dashboard/)
```

**Effort**: 5 minutes

---

## Phase 2: Content Expansion (1-2 Weeks)

**Priority**: Fill critical content gaps

### Task 2.1: Populate Core Systems Stubs

**Target**: Each core system page should have 100-200 lines with:
- System overview
- Key types/traits
- Basic usage example
- Link to API docs

**Files to expand**:
| File | Current Size | Target Size | Priority |
|------|-------------|-------------|----------|
| `core-systems/physics.md` | 6176 bytes | 200+ lines | P0 |
| `core-systems/rendering.md` | 17456 bytes | 300+ lines | P0 |
| `core-systems/audio.md` | 4604 bytes | 150+ lines | P1 |
| `core-systems/navigation.md` | 16319 bytes | 200+ lines | P1 |
| `core-systems/networking.md` | 4771 bytes | 200+ lines | P1 |
| `core-systems/input.md` | 4512 bytes | 150+ lines | P1 |
| `core-systems/ai/index.md` | 339 lines | 150+ lines | P0 |

**Effort**: 2-3 days

---

### Task 2.2: Complete Development Guides

**Files to expand**:
| File | Priority | Content Focus |
|------|----------|---------------|
| `dev/contributing.md` | P0 | PR process, code review, style |
| `dev/building.md` | P0 | Windows/Linux/Mac build instructions |
| `dev/testing.md` | P1 | Unit tests, integration tests, benchmarks |
| `dev/code-style.md` | P1 | Rust conventions, linting, formatting |
| `dev/new-features.md` | P2 | Feature proposal process |
| `dev/performance.md` | P2 | Profiling, optimization techniques |

**Effort**: 1-2 days

---

### Task 2.3: Complete Getting Started Stubs

**Files to expand**:
| File | Priority |
|------|----------|
| `getting-started/first-companion.md` | P0 |
| `getting-started/requirements.md` | P0 |

**Effort**: 4 hours

---

### Task 2.4: Create Reference Glossary

**Status**: Done. `docs/src/reference/glossary.md` exists and `SUMMARY.md` links it.

**Create `docs/src/reference/glossary.md`**:

```markdown
# Glossary

## A
**Arbiter** - The AI system responsible for validating tool calls and ensuring agents can only perform sanctioned actions within the game rules.

**Asset Pipeline** - The content processing workflow that converts raw assets (textures, models, audio) into engine-optimized formats.

## B
**Behavior Tree** - A hierarchical AI decision-making structure used for complex agent behaviors.

## E
**ECS (Entity Component System)** - Data-oriented architecture pattern where entities are IDs, components are data, and systems are logic.

## G
**GOAP (Goal-Oriented Action Planning)** - AI planning algorithm that finds optimal action sequences to achieve goals.

... (continue for all key terms)
```

**Effort**: 4 hours

---

## Phase 3: Professional Polish (1-2 Weeks)

**Priority**: Production-grade enhancements

### Task 3.1: SEO Optimization

**Update `docs/book.toml`**:
```toml
[output.html]
description = "Comprehensive documentation for AstraWeave, an AI-native game engine built in Rust with deterministic ECS architecture."

[output.html.search]
enable = true
limit-results = 30
use-boolean-and = true
boost-title = 2
boost-hierarchy = 1
boost-paragraph = 1
expand = true
heading-split-level = 3
copy-js = true
```

**Effort**: 30 minutes

---

### Task 3.2: Add Sitemap Generation

**Install**: `cargo install mdbook-sitemap`

**Update `docs/book.toml`**:
```toml
[output.sitemap]
hostname = "https://lazyxeon.github.io/AstraWeave"
```

**Status**: `docs/src/robots.txt` exists. `clipboard.css` and `docs/src/veilweaver-placeholder.md` do not, and `SUMMARY.md` has no placeholder link.

**Create `docs/src/robots.txt`**:
```
User-agent: *
Allow: /
Sitemap: https://lazyxeon.github.io/AstraWeave/sitemap.xml
```

**Effort**: 30 minutes

---

### Task 3.3: Analytics Integration (Optional)

**Add privacy-respecting analytics** (Plausible or Fathom):

**Update `docs/book.toml`**:
```toml
[output.html]
additional-js = ["theme/clipboard.js", "https://plausible.io/js/script.js"]
```

Or for self-hosted analytics, use Umami.

**Effort**: 30 minutes

---

### Task 3.4: Add Open Graph Tags

**Create `docs/theme/head.hbs`** (custom template):
```html
<meta property="og:title" content="AstraWeave Documentation">
<meta property="og:description" content="An AI-native game engine built in Rust">
<meta property="og:image" content="https://lazyxeon.github.io/AstraWeave/assets/og-image.png">
<meta property="og:url" content="https://lazyxeon.github.io/AstraWeave/">
<meta name="twitter:card" content="summary_large_image">
```

**Effort**: 1 hour

---

### Task 3.5: Automated Link Checking in CI

**Add to `.github/workflows/docs.yml`**:
```yaml
- name: Check for broken links
  run: |
    curl -sSL https://github.com/lycheeverse/lychee/releases/download/v0.15.1/lychee-v0.15.1-x86_64-unknown-linux-gnu.tar.gz | tar -xz
    ./lychee docs/book/**/*.html --exclude localhost --format markdown > link-report.md
  continue-on-error: true

- name: Upload link report
  uses: actions/upload-artifact@v4
  if: always()
  with:
    name: link-report
    path: link-report.md
```

**Effort**: 30 minutes

---

### Task 3.6: Version Selector (Pre-1.0 Preparation)

**Multi-version hosting strategy**:
```
gh-pages/
├── latest/           # Current development
├── v0.1.0/          # Tagged release
├── v0.2.0/          # Tagged release
├── dashboard/benchmark_dashboard/  # Dashboard UI
└── dashboard/benchmark_data/       # Benchmark history
```

**Implementation**: Create version dropdown in custom theme that links to version directories.

**Effort**: 4 hours

---

## Phase 4: Advanced Features (Ongoing)

**Priority**: Best-in-class documentation experience

### Task 4.1: Video Tutorial Placeholders

**Create `docs/src/tutorials/videos.md`**:
```markdown
# Video Tutorials

> Video tutorials are coming soon! Subscribe to our YouTube channel for updates.

## Planned Videos
1. Getting Started with AstraWeave (10 min)
2. Building Your First AI Companion (15 min)
3. Understanding the ECS Architecture (20 min)
4. Creating Adaptive Boss Battles (25 min)
5. Optimization and Profiling (15 min)
```

**Effort**: 1 hour (placeholder), 2 weeks (actual videos)

---

### Task 4.2: WebAssembly Demo Gallery

**Create interactive demos hosted at `/demos/`**:
- Fluids simulation
- Physics playground
- AI behavior visualization
- Rendering showcase

**Effort**: 1-2 weeks

---

### Task 4.3: Internationalization Framework (i18n)

**Future consideration** for Japanese, Chinese, etc. translations.

mdBook has experimental i18n support. Plan directory structure:
```
docs/src/
├── en/          # English (primary)
├── ja/          # Japanese
└── zh/          # Chinese
```

**Effort**: Ongoing community effort

---

## Implementation Timeline

### Week 1: Critical Fixes
| Day | Task | Owner | Status |
|-----|------|-------|--------|
| 1 | Task 0.1: Unify deployment actions | DevOps | |
| 1 | Task 0.2: Add .nojekyll | DevOps | |
| 1 | Task 0.3: Fix broken links | Docs | |
| 2 | Task 0.4: Validate deployment | DevOps | |
| 2 | Task 1.1: Install mdBook plugins | DevOps | |
| 3 | Task 1.2: Create 404 page | Docs | |
| 3 | Task 1.3: API docs landing page | Docs | |
| 4 | Task 1.4: Copy-to-clipboard | Frontend | |
| 5 | Task 1.5: Link benchmark dashboard | Docs | |

### Week 2-3: Content Expansion
| Task | Owner | Status |
|------|-------|--------|
| Task 2.1: Core systems pages | Core Team | |
| Task 2.2: Development guides | Contributors | |
| Task 2.3: Getting started stubs | Docs | |
| Task 2.4: Glossary | Docs | |

### Week 4: Polish
| Task | Owner | Status |
|------|-------|--------|
| Task 3.1: SEO optimization | Marketing | |
| Task 3.2: Sitemap | DevOps | |
| Task 3.3: Analytics | DevOps | |
| Task 3.4: Open Graph tags | Marketing | |
| Task 3.5: Link checking CI | DevOps | |

### Month 2+: Advanced Features
| Task | Owner | Status |
|------|-------|--------|
| Task 3.6: Version selector | DevOps | |
| Task 4.1: Video tutorials | Community | |
| Task 4.2: WASM demos | Web Dev | |

---

## Success Metrics

### Quantitative Goals
| Metric | Current | Target | Timeline |
|--------|---------|--------|----------|
| **Broken Links** | 5+ | 0 | Week 1 |
| **Stub Pages** | 4 | <5 | Week 3 |
| **Content Completeness** | 40% | 85% | Month 2 |
| **Core Web Vitals** | Unknown | Pass | Week 2 |
| **Search Result Ranking** | N/A | Top 3 for "AI native game engine" | Month 3 |

### Qualitative Goals
- Professional appearance comparable to Bevy, Tokio documentation
- Zero deployment conflicts
- Complete user journeys for all 4 audiences
- Clear, navigable structure

---

## Comparison to Industry Standards

| Feature | Bevy | Tokio | AstraWeave (Now) | AstraWeave (Target) |
|---------|------|-------|------------------|---------------------|
| mdBook plugins | 4+ | 3+ | **1** (`mdbook-mermaid`) | 4+ |
| Custom 404 | Yes | Yes | **Yes** | Yes |
| Version selector | Yes | Yes | **No** | Yes |
| Search quality | Advanced | Advanced | **Basic** | Advanced |
| Code copy button | Yes | Yes | **Partial** (`clipboard.js` is listed; `clipboard.css` is absent) | Yes |
| Analytics | Yes | Yes | **No** | Yes |
| Sitemap | Yes | Yes | **Yes** (`docs/scripts/generate-sitemap.sh` writes `docs/book/sitemap.xml`) | Yes |
| Deployment stability | Stable | Stable | **Split publishes** (alert replaces only `dashboard/benchmark_data`) | Stable |

**Current Grade**: D+ (Functional but fragile)  
**After Phase 0-1**: B+ (Production-ready)  
**After Phase 2-3**: A (Best-in-class)

---

## Appendix: File Changes Summary

### Files to Create
- `docs/src/404.md`
- `docs/src/veilweaver-placeholder.md`
- `docs/src/reference/glossary.md`
- `docs/theme/clipboard.js`
- `docs/theme/clipboard.css`
- `docs/src/robots.txt`

### Files to Modify
- `.github/workflows/docs.yml`
- `.github/workflows/benchmark-dashboard.yml`
- `docs/book.toml`
- `docs/src/SUMMARY.md`
- `docs/src/api/index.md`
- All `docs/src/core-systems/*.md` files
- All `docs/src/dev/*.md` files
- `docs/src/getting-started/first-companion.md`
- `docs/src/getting-started/requirements.md`

### Files to Delete/Archive
- Remove broken Veilweaver links from SUMMARY.md (lines 55-58)
- Remove broken roadmap link from SUMMARY.md (line 85)

---

## Conclusion

This plan transforms AstraWeave's GitHub Pages from a basic mdBook deployment with critical infrastructure conflicts into a **production-grade documentation site** comparable to the best Rust ecosystem projects.

**Key Takeaways**:
1. **Fix deployment conflict IMMEDIATELY** (15 min) - Prevents content destruction
2. **Install mdBook plugins** (1 hour) - Enables diagrams, callouts, link checking
3. **Fill content gaps** (2-3 weeks) - Critical for user experience
4. **Add production features** (ongoing) - SEO, analytics, versioning

**Next Step**: Begin with Phase 0, Task 0.1 - Unify deployment actions.

---

*Document generated by Multi-Agent Analysis (Explorer, Auditor, Maintainer, ToT-Reasoner)*  
*AstraWeave AI-Native Game Engine*
