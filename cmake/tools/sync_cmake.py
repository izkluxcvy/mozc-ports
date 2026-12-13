#!/usr/bin/env python3
"""Sync cmake/ with upstream BUILD.bazel changes.

Compares BUILD.bazel between two upstream revisions and reports the matching
edits needed in cmake/**/CMakeLists.txt. --apply makes the mechanical ones.
"""

from __future__ import annotations

import argparse
import ast
import collections
import dataclasses
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CMAKE_DIR = REPO / 'cmake'

CC_RULES = {'mozc_cc_library', 'mozc_cc_binary', 'cc_library', 'cc_binary',
            'mozc_cc_qt_library', 'mozc_cc_qt_binary', 'proto_library',
            'cc_proto_library'}
GEN_RULES = {'genrule', 'mozc_py_binary', 'mozc_py_library',
             'mozc_run_build_tool', 'mozc_embed_file', 'run_binary',
             'mozc_qt_moc', 'mozc_qt_uic', 'mozc_qt_rcc', 'mozc_dataset'}
IGNORED_KWARGS = {'visibility', 'tags', 'size', 'testonly', 'licenses'}
PLATFORM_DIRS = {'android', 'chromeos', 'ios', 'mac', 'macos', 'wasm',
                 'win32', 'windows'}
# .bzl files whose logic cmake/ reimplements by hand.
HAND_PORTED_BZL = {'src/data_manager/mozc_data.bzl'}
# mozc_select() branch priority for an OSS Linux-like build.
MOZC_SELECT_ORDER = ('oss_linux', 'oss', 'linux', 'client', 'default')
KINDS = ('undefined_ref', 'stale_source', 'remove_target', 'add_target',
         'add_source', 'remove_source', 'add_dep', 'remove_dep', 'manual')


def git(*args: str, check: bool = True) -> str | None:
  r = subprocess.run(['git', '-C', str(REPO), *args], capture_output=True,
                     text=True)
  if r.returncode:
    if check:
      sys.exit(f'git {" ".join(args)} failed: {r.stderr.strip()}')
    return None
  return r.stdout


# --- BUILD.bazel ------------------------------------------------------------

# Values are lists of (item, condition); condition None = applies to us.
def eval_expr(node: ast.AST, env: dict) -> list:
  if isinstance(node, ast.Constant) and isinstance(node.value, str):
    return [(node.value, None)]
  if isinstance(node, (ast.List, ast.Tuple)):
    return [x for e in node.elts for x in eval_expr(e, env)]
  if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
    return eval_expr(node.left, env) + eval_expr(node.right, env)
  if isinstance(node, ast.Name):
    return list(env.get(node.id, []))
  if not isinstance(node, ast.Call):
    return []
  fname = getattr(node.func, 'id', '?')
  kwargs = {k.arg: k.value for k in node.keywords if k.arg}
  if fname == 'select' and node.args and isinstance(node.args[0], ast.Dict):
    out = []
    for k, v in zip(node.args[0].keys, node.args[0].values):
      key = getattr(k, 'value', '?')
      cond = (None if key == '//conditions:default' or 'linux' in key
              else f'select:{key}')
      out += [(i, c or cond) for i, c in eval_expr(v, env)]
    return out
  if fname == 'mozc_select':
    for branch in MOZC_SELECT_ORDER:
      v = kwargs.get(branch)
      if v is not None and getattr(v, 'value', 0) is not None:
        return eval_expr(v, env)
    return []
  if fname == 'glob':
    return [('glob()', None)]
  out = []
  for a in node.args:
    out += [(i, c or fname) for i, c in eval_expr(a, env)]
  for k, v in kwargs.items():
    out += [(i, c or f'{fname}:{k}') for i, c in eval_expr(v, env)]
  return out


@dataclasses.dataclass
class Rule:
  kind: str
  pkg: str
  name: str
  srcs: list
  hdrs: list
  deps: list
  raw: dict

  @property
  def label(self) -> str:
    return f'//{self.pkg}:{self.name}'


def parse_build(text: str, pkg: str) -> dict[str, Rule]:
  env, rules = {}, {}
  for stmt in ast.parse(text).body:
    if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)):
      env[stmt.targets[0].id] = eval_expr(stmt.value, env)
      continue
    call = getattr(stmt, 'value', None)
    if not (isinstance(stmt, ast.Expr) and isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)):
      continue
    kw = {k.arg: k.value for k in call.keywords if k.arg}
    name = getattr(kw.get('name'), 'value', None)
    if not isinstance(name, str):
      continue
    get = lambda *keys: [x for k in keys if k in kw
                         for x in eval_expr(kw[k], env)]
    rules[name] = Rule(call.func.id, pkg, name, get('srcs'),
                       get('hdrs', 'textual_hdrs'), get('deps'),
                       {k: ast.dump(v) for k, v in kw.items()
                        if k not in IGNORED_KWARGS})
  return rules


def is_label(s: str) -> bool:
  return s.startswith((':', '//', '@'))


def normalize_label(s: str, pkg: str) -> str:
  if s.startswith(':'):
    return f'//{pkg}{s}'
  if '//' not in s:
    return f'//{pkg}:{s}'
  repo, _, rest = s.partition('//')
  if ':' not in rest:
    rest = f'{rest}:{rest.rsplit("/", 1)[-1]}'
  return f'{repo}//{rest}'


def unconditional(items: list) -> set[str]:
  return {i for i, c in items if c is None}


def conditional(items: list) -> dict[str, str]:
  return {i: c for i, c in items if c is not None}


class Workspace:
  """BUILD.bazel files at one revision, parsed on demand."""

  def __init__(self, rev: str):
    self.rev = rev
    self._pkgs = {}
    self._files = None

  def package(self, pkg: str) -> dict[str, Rule] | None:
    if pkg not in self._pkgs:
      path = f'src/{pkg}/BUILD.bazel' if pkg else 'src/BUILD.bazel'
      text = git('show', f'{self.rev}:{path}', check=False)
      self._pkgs[pkg] = parse_build(text, pkg) if text is not None else None
    return self._pkgs[pkg]

  def rule(self, label: str) -> Rule | None:
    if label.startswith('@'):
      return None
    pkg, _, name = label[2:].partition(':')
    return (self.package(pkg) or {}).get(name)

  def file_exists(self, path: str) -> bool:
    if self._files is None:
      self._files = set(git('ls-tree', '-r', '--name-only', self.rev, '--',
                            'src').splitlines())
    return path in self._files


def rule_files(rule: Rule, attr: str = 'srcs') -> list[str]:
  prefix = f'src/{rule.pkg}/' if rule.pkg else 'src/'
  return [prefix + i for i, _ in getattr(rule, attr)
          if not is_label(i) and i != 'glob()']


# --- CMakeLists.txt ---------------------------------------------------------

@dataclasses.dataclass
class Command:
  name: str
  args: list[str]
  spans: list[tuple[int, int]]
  file: Path
  line: int
  start: int
  lparen: int
  end: int

  @property
  def where(self) -> str:
    return f'{self.file.relative_to(REPO)}:{self.line}'


TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|#[^\n]*|[()]|[^\s()#"]+|\s+')
COMMAND_RE = re.compile(r'([A-Za-z_]\w*)\s*\(')
VAR_RE = re.compile(r'\$\{(\w+)\}')


def parse_cmake(path: Path) -> list[Command]:
  text, pos, cmds = path.read_text(), 0, []
  while pos < len(text):
    if text[pos] == '#':
      pos = text.find('\n', pos)
      if pos < 0:
        break
      continue
    m = COMMAND_RE.match(text, pos)
    if not m:
      pos += 1
      continue
    depth, args, spans, pos = 1, [], [], m.end()
    for t in TOKEN_RE.finditer(text, pos):
      tok, pos = t.group(), t.end()
      if tok == '(':
        depth += 1
      elif tok == ')':
        depth -= 1
        if depth == 0:
          break
      elif not tok.isspace() and tok[0] != '#':
        args.append(tok[1:-1] if tok[0] == '"' else tok)
        spans.append(t.span())
    cmds.append(Command(m.group(1), args, spans, path,
                        text.count('\n', 0, m.start()) + 1, m.start(),
                        m.end(), pos))
  return cmds


def expand(s: str, var: dict) -> list[str]:
  m = VAR_RE.search(s)
  if not m or m.group(1) not in var:
    return [s]
  return [y for v in var[m.group(1)]
          for y in expand(s[:m.start()] + v + s[m.end():], var)]


@dataclasses.dataclass
class Target:
  """A mozc_library() / mozc_executable() call."""
  alias: str
  internal: str
  relpath: str
  sources: set[str]
  depends: list[str]
  source_args: dict[str, int]
  dep_args: dict[str, int]
  cmd: Command

  @property
  def where(self) -> str:
    return self.cmd.where


class CMakeIndex:

  def __init__(self):
    self.targets, self.by_alias = [], {}
    self.by_source = collections.defaultdict(list)
    self.references = collections.defaultdict(list)  # alias -> [(cmd, i)]
    self.aliases, self.dirs, self.commands = set(), set(), {}
    self.defined = set()  # real target names
    for path in sorted(CMAKE_DIR.rglob('CMakeLists.txt')):
      if '_deps' not in path.parts:
        self._load(path)
    internal = {t.internal: t.alias for t in self.targets}
    self.defined |= internal.keys()
    for cmds in self.commands.values():
      for cmd in cmds:
        for i, a in enumerate(cmd.args[1:], 1):
          if a in internal:
            self.references[internal[a]].append((cmd, i))

  def _load(self, path: Path) -> None:
    relpath = path.parent.relative_to(CMAKE_DIR).as_posix().strip('.')
    var = {'MOZC_SOURCE_DIR': ['src']}
    self.commands[path] = parse_cmake(path)
    for cmd in self.commands[path]:
      name, args = cmd.name.lower(), cmd.args
      if name == 'set' and args:
        var[args[0]] = [y for a in args[1:] for y in expand(a, var)]
      elif name == 'list' and args[:1] == ['TRANSFORM'] and 'PREPEND' in args:
        prefix = args[args.index('PREPEND') + 1]
        var[args[1]] = [p + x for x in var.get(args[1], [])
                        for p in expand(prefix, var)]
      elif name in ('mozc_library', 'mozc_executable') and args:
        self._add_target(cmd, relpath, var)
      elif name in ('add_library', 'add_executable') and 'ALIAS' in args:
        self.aliases.add(args[0])
      elif name in ('add_library', 'add_executable', 'add_custom_target'):
        self.defined.add(args[0])
      for i, a in enumerate(args):
        if a.startswith('mozc::'):
          self.references[a].append((cmd, i))

  def _add_target(self, cmd: Command, relpath: str, var: dict) -> None:
    # Mirrors mozc_target() in cmake/cmake/Macros.cmake.
    first, sources, depends, dep_args, mode = cmd.args[0], [], [], {}, None
    for i, a in enumerate(cmd.args[1:], 1):
      if a in ('SOURCES', 'DEPENDS', 'PROTO'):
        mode = a
      else:
        for x in expand(a, var):
          if mode == 'SOURCES':
            sources.append((x, i if x == a else -1))
          elif mode == 'DEPENDS':
            depends.append(x)
            if x == a:
              dep_args[x] = i
    tgt = first
    for ext, suffix in (('.cc', ''), ('.h', ''), ('.proto', '_pb')):
      if first.endswith(ext):
        sources.insert(0, (first, 0))
        tgt = first[:-len(ext)].replace('/', '-') + suffix
    if relpath:
      tgt = f'{relpath.replace("/", "-")}-{tgt}'
    resolved, source_args = set(), {}
    for s, i in sources:
      if not ('${' in s or s.startswith('src/')):
        s = f'src/{relpath}/{s}' if relpath else f'src/{s}'
      resolved.add(s)
      if i >= 0:
        source_args[s] = i
    t = Target('mozc::' + tgt.replace('-', '::'), tgt, relpath, resolved,
               depends, source_args, dep_args, cmd)
    self.targets.append(t)
    self.by_alias[t.alias] = t
    self.aliases.add(t.alias)
    for s in resolved:
      self.by_source[s].append(t)
      if s.startswith('src/'):
        self.dirs.add(s.rsplit('/', 1)[0])

  def covers(self, pkg: str) -> bool:
    return (f'src/{pkg}' in self.dirs
            or (CMAKE_DIR / pkg / 'CMakeLists.txt').exists())

  def user_of(self, cmd: Command) -> Target | None:
    return next((t for t in self.targets if t.cmd is cmd), None)

  def reference_places(self, alias: str) -> list[str]:
    return sorted({c.where for c, _ in self.references.get(alias, [])})


# --- Bazel -> CMake ---------------------------------------------------------

def load_absl_names() -> set[str] | None:
  for src in sorted(REPO.glob('*/_deps/absl-src/absl')):
    return {n for f in src.rglob('CMakeLists.txt') for n in
            re.findall(r'absl_cc_library\(\s*NAME\s+(\w+)', f.read_text())}
  return None


ABSL_NAMES = load_absl_names()


def external_to_cmake(label: str) -> str | None:
  repo, _, rest = label.partition('//')
  if repo in ('@com_google_protobuf', '@protobuf'):
    return 'protobuf::libprotobuf'
  if repo not in ('@com_google_absl', '@abseil-cpp'):
    return None
  if rest in ('absl/flags:flag', 'absl/random:random'):
    return {'flag': 'absl::flags', 'random': 'absl::random_random'}[
        rest.rsplit(':', 1)[1]]
  pkg, _, name = rest.partition(':')
  last = pkg.rsplit('/', 1)[-1]
  if ABSL_NAMES is not None:
    for cand in (f'{last}_{name}', name):
      if cand in ABSL_NAMES:
        return f'absl::{cand}'
    return None
  # No fetched abseil to look names up in: guess.
  prefixed = (last in ('random', 'flags', 'algorithm') or (last, name) in {
      ('log', 'initialize'), ('log', 'globals'), ('log', 'flags'),
      ('log', 'structured'), ('container', 'common'),
      ('strings', 'resize_and_overwrite')})
  return f'absl::{last}_{name}' if name != last and prefixed else \
      f'absl::{name}'


def cmake_home(pkg: str) -> tuple[str, str]:
  """('base', 'strings') for base/strings, built by cmake/base."""
  parts = pkg.split('/')
  for i in range(len(parts), 0, -1):
    if (CMAKE_DIR / '/'.join(parts[:i]) / 'CMakeLists.txt').exists():
      return '/'.join(parts[:i]), '/'.join(parts[i:])
  return pkg, ''


def is_header_only(rule: Rule) -> bool:
  return rule.kind in ('mozc_cc_library', 'cc_library') and all(
      not is_label(i) and i.endswith(('.h', '.inc')) for i, _ in rule.srcs)


def predicted_target(rule: Rule) -> tuple[str, str, list[str]]:
  """(alias, CMakeLists.txt, sources) for a new mozc_library()."""
  home, sub = cmake_home(rule.pkg)
  srcs = [i for i, _ in rule.srcs
          if not is_label(i) and i.endswith(('.cc', '.cpp', '.proto'))]
  srcs = srcs or [i for i, _ in rule.hdrs if not is_label(i)][:1]
  srcs = [f'{sub}/{x}' if sub else x for x in srcs]
  stem = re.sub(r'\.proto$', '_pb',
                re.sub(r'\.(cc|cpp|h)$', '', srcs[0] if srcs else rule.name))
  return ('mozc::' + '::'.join(home.split('/') + stem.split('/')),
          f'cmake/{home}/CMakeLists.txt', srcs)


class Mapper:

  def rules_for(self, t: Target) -> list[Rule]:
    out = []
    for s in t.sources:
      parts = s.split('/')[1:-1] if s.startswith('src/') else None
      for k in range(len(parts), -1, -1) if parts is not None else ():
        if (rules := self.ws.package('/'.join(parts[:k]))) is not None:
          out += [r for r in rules.values()
                  if r.kind in CC_RULES and s in rule_files(r)]
          break
    return out

  def __init__(self, ws: Workspace, cm: CMakeIndex):
    self.ws, self.cm = ws, cm

  def targets_for(self, rule: Rule, seen: set | None = None) -> list[Target]:
    seen = seen if seen is not None else set()
    if rule.label in seen:
      return []
    seen.add(rule.label)
    files = ([f for f in rule_files(rule)
              if f.endswith(('.cc', '.cpp', '.proto'))]
             or rule_files(rule, 'hdrs'))
    found = {t.alias: t for f in files for t in self.cm.by_source.get(f, [])}
    if not found and rule.kind == 'cc_proto_library':
      for d, _ in rule.deps:
        r = self.ws.rule(normalize_label(d, rule.pkg))
        found.update({t.alias: t for t in self.targets_for(r, seen)} if r
                     else {})
    alias = 'mozc::' + '::'.join(rule.pkg.split('/') + [rule.name])
    if not found and alias in self.cm.by_alias:
      found[alias] = self.cm.by_alias[alias]
    return list(found.values())

  def resolve(self, label: str) -> tuple[str | None, str]:
    """(CMake name, status): ok, new, header_only, ignore or unknown."""
    if label.startswith(('@platforms', '@bazel_skylib', '@rules_')):
      return None, 'ignore'
    if label.startswith('@'):
      c = external_to_cmake(label)
      return c, 'ok' if c else 'unknown'
    rule = self.ws.rule(label)
    if rule is None:
      return None, 'unknown'
    if ts := self.targets_for(rule):
      return ts[0].alias, 'ok'
    if is_header_only(rule):
      return None, 'header_only'
    if rule.kind in CC_RULES and rule.kind != 'cc_proto_library':
      return predicted_target(rule)[0], 'new'
    return None, 'unknown'


# --- Diff -------------------------------------------------------------------

@dataclasses.dataclass
class Action:
  kind: str
  pkg: str
  bazel: str
  cmake: str
  where: str
  detail: str
  item: str = ''
  data: dict = dataclasses.field(default_factory=dict)


def diff_rule(old: Rule | None, new: Rule | None, pkg: str, m_old: Mapper,
              m_new: Mapper, cm: CMakeIndex) -> list[Action]:
  acts, rule = [], new or old

  def act(kind, detail, t=None, item='', **data):
    acts.append(Action(kind, pkg, rule.label, t.alias if t else '',
                       t.where if t else '', detail, item, data))

  if rule.kind not in CC_RULES:
    if rule.kind in GEN_RULES:
      if not (old and new):
        act('manual', f'{rule.kind} {"added" if new else "removed"}')
      elif changed := sorted(k for k in old.raw.keys() | new.raw.keys()
                             if old.raw.get(k) != new.raw.get(k)):
        act('manual', f'{rule.kind} changed: {", ".join(changed)}')
    return acts

  if old is None:
    if m_new.targets_for(new):
      old = Rule(new.kind, pkg, new.name, [], [], [], {})
    elif new.kind == 'cc_proto_library' or is_header_only(new):
      return acts
    else:
      deps, unmapped = set(), []
      for d in sorted(unconditional(new.deps)):
        c, status = m_new.resolve(normalize_label(d, pkg))
        if c:
          deps.add(c)
        elif status == 'unknown':
          unmapped.append(d)
      alias, cmake_file, srcs = predicted_target(new)
      call = 'mozc_executable' if 'binary' in new.kind else 'mozc_library'
      parts = srcs[:1] + (['SOURCES'] + srcs[1:] if len(srcs) > 1 else [])
      parts += ['DEPENDS'] + sorted(deps) if deps else []
      blockers = []
      if unmapped:
        blockers.append(f'unmapped deps: {" ".join(unmapped)}')
      if cond := conditional(new.srcs + new.deps):
        blockers.append(f'conditional: {cond}')
      if not (REPO / cmake_file).exists():
        blockers.append('needs a new CMake dir')
      detail = f'{call}({" ".join(parts)})' + ''.join(
          f'  # {b}' for b in blockers)
      acts.append(Action('add_target', pkg, new.label, alias, cmake_file,
                         detail, data=dict(call=call, srcs=srcs,
                                           deps=sorted(deps),
                                           blockers=blockers)))
      return acts

  if new is None:
    for t in m_old.targets_for(old):
      srcs = [f for f in t.sources if f.startswith('src/')]
      if srcs and all(m_new.ws.file_exists(f) for f in srcs):
        continue  # moved to another Bazel target; sources still built
      refs = cm.reference_places(t.alias)
      act('remove_target', 'remove target' +
          (f'; used in {", ".join(refs)}' if refs else ''), t)
    return acts

  ts = m_new.targets_for(new) or m_old.targets_for(old)
  old_src, new_src = set(rule_files(old)), set(rule_files(new))
  for f in sorted(new_src - old_src):
    if f.endswith(('.cc', '.cpp', '.proto')) and f not in cm.by_source:
      if ts:
        act('add_source', f'add {f}', ts[0], f, source=f)
      else:
        act('manual', f'{f} added but no CMake target for {new.label}')
  pkg_src = {f for r in (m_new.ws.package(pkg) or {}).values()
             for f in rule_files(r)}
  for f in sorted(old_src - pkg_src):
    for t in cm.by_source.get(f, []):
      act('remove_source', f'remove {f}', t, f, source=f)
  if not ts:
    return acts

  own = {t.alias for t in ts}
  for d in sorted(unconditional(new.deps) - unconditional(old.deps)):
    label = normalize_label(d, pkg)
    c, status = m_new.resolve(label)
    if c in own or status in ('ignore', 'header_only'):
      continue
    for t in ts:
      if c is None:
        act('manual', f'no CMake target for added dep {label}', t)
      elif c not in t.depends:
        act('add_dep', f'add {c} (from {label}'
            f'{"; target not in CMake yet" if status == "new" else ""})',
            t, c, dep=c)
  # Keep deps another Bazel rule built by the same CMake target still needs.
  needed = {m_new.resolve(normalize_label(d, pkg))[0]
            for r in (m_new.ws.package(pkg) or {}).values()
            if r.kind in CC_RULES
            and own & {t.alias for t in m_new.targets_for(r)}
            for d in unconditional(r.deps)}
  for d in sorted(unconditional(old.deps) - unconditional(new.deps)):
    label = normalize_label(d, pkg)
    c = m_old.resolve(label)[0]
    if c and c not in own and c not in needed:
      for t in ts:
        if c in t.depends:
          act('remove_dep', f'remove {c} (from {label})', t, c, dep=c)
  old_cond = conditional(old.deps)
  for i, cond in sorted(conditional(new.deps).items()):
    if old_cond.get(i) != cond:
      act('manual', f'conditional dep {i} [{cond}] changed', ts[0])
  return acts


def global_checks(cm: CMakeIndex, ws: Workspace, frm: str, to: str
                  ) -> list[Action]:
  acts = []
  for t in cm.targets:
    for s in sorted(t.sources):
      if (s.startswith('src/') and not ws.file_exists(s)
          and not (REPO / s).exists()):  # fork-only files exist locally
        acts.append(Action('stale_source', s.split('/')[1], '', t.alias,
                           t.where, f'{s} no longer exists', s,
                           dict(source=s)))
  for name in sorted(cm.references):
    if name not in cm.aliases:
      for where in cm.reference_places(name):
        acts.append(Action('undefined_ref', name.split('::')[1], '', name,
                           where, f'{name} is not defined', where))
  for cmds in cm.commands.values():
    for c in cmds:
      if c.name.lower() in ('target_link_libraries', 'add_dependencies'):
        for a in c.args[1:]:
          if re.fullmatch(r'\w+(-\w+)+', a) and a not in cm.defined:
            acts.append(Action('undefined_ref', a.split('-')[0], '', a,
                               c.where, f'{a} is not defined', c.where))
  # CMake runs the generators with hand-written args, which BUILD.bazel
  # diffs do not show.
  scripts = collections.defaultdict(set)
  for cmds in cm.commands.values():
    for c in cmds:
      for a in c.args:
        if m := re.search(r'([\w/]+\.py)\b', a):
          scripts['src/' + m.group(1).removeprefix('${MOZC_SOURCE_DIR}/')
                  ].add(c.where)
  for path in git('diff', '--name-only', frm, to, '--', 'src').splitlines():
    if path in scripts or path in HAND_PORTED_BZL:
      commits = '; '.join(git('log', '--format=%h %s', f'{frm}..{to}', '--',
                              path).splitlines()[:3])
      acts.append(Action('manual', path.split('/')[1], '', '',
                         min(scripts.get(path, {''})),
                         f'{path} changed: {commits}', path))
  return acts


def lost_deps(acts: list[Action], cm: CMakeIndex, m: Mapper) -> list[Action]:
  """Deps a consumer only got through a removed target or dropped dep.

  Bazel lists them directly, so its diff never shows them.
  """
  edges = [(user, cm.by_alias[a.cmake]) for a in acts
           if a.kind == 'remove_target'
           for cmd, i in cm.references.get(a.cmake, [])
           if (user := cm.user_of(cmd)) and i in user.dep_args.values()]
  edges += [(cm.by_alias[a.cmake], cm.by_alias[a.data['dep']]) for a in acts
            if a.kind == 'remove_dep' and a.data['dep'] in cm.by_alias]
  out = []
  for user, gone in edges:
    wanted = {m.resolve(normalize_label(d, r.pkg))[0]
              for r in m.rules_for(user) for d in unconditional(r.deps)}
    for dep in gone.depends:
      if dep in wanted and dep not in user.depends and dep != user.alias:
        out.append(Action('add_dep', user.relpath, '', user.alias,
                          user.where, f'add {dep} (was provided by '
                          f'{gone.alias})', dep, dict(dep=dep)))
  return out


def is_new_subpackage(pkg: str, ws_old: Workspace) -> bool:
  """New upstream package under a dir CMake builds (code may move there)."""
  home, _ = cmake_home(pkg)
  return ((CMAKE_DIR / home / 'CMakeLists.txt').exists()
          and ws_old.package(pkg) is None
          and not PLATFORM_DIRS & set(pkg.split('/')))


def run(frm: str, to: str) -> tuple[list[Action], CMakeIndex]:
  cm = CMakeIndex()
  ws_old, ws_new = Workspace(frm), Workspace(to)
  m_old, m_new = Mapper(ws_old, cm), Mapper(ws_new, cm)
  acts = []
  for path in git('diff', '--name-only', '--no-renames', frm, to, '--',
                  'src').splitlines():
    if not path.endswith('BUILD.bazel'):
      continue
    pkg = path[len('src/'):-len('BUILD.bazel')].rstrip('/')
    if not (cm.covers(pkg) or is_new_subpackage(pkg, ws_old)):
      continue
    old, new = ws_old.package(pkg) or {}, ws_new.package(pkg) or {}
    for name in sorted(old.keys() | new.keys()):
      o, n = old.get(name), new.get(name)
      if not (o and n and o.raw == n.raw):
        acts += diff_rule(o, n, pkg, m_old, m_new, cm)
  acts += global_checks(cm, ws_new, frm, to)
  acts += lost_deps(acts, cm, m_new)

  added = {a.data['srcs'][0].rsplit('/', 1)[-1]: a.cmake
           for a in acts if a.kind == 'add_target' and a.data['srcs']}
  for a in acts:
    if a.kind == 'remove_target':
      for src in cm.by_alias[a.cmake].sources:
        if moved := added.get(src.rsplit('/', 1)[-1]):
          a.detail += f'; moved to {moved}?'
          a.data['moved_to'] = moved

  seen, out = set(), []
  for a in acts:
    if (key := (a.kind, a.cmake, a.item or a.detail)) not in seen:
      seen.add(key)
      out.append(a)
  return out, cm


# --- Apply ------------------------------------------------------------------

@dataclasses.dataclass
class Plan:
  target: Target
  add: dict = dataclasses.field(
      default_factory=lambda: {'SOURCES': [], 'DEPENDS': []})
  remove: set = dataclasses.field(default_factory=set)
  replace: dict = dataclasses.field(default_factory=dict)
  delete: bool = False


def line_span(text: str, cmd: Command) -> tuple[int, int]:
  end = cmd.end + (text[cmd.end:cmd.end + 1] == '\n')
  return text.rfind('\n', 0, cmd.start) + 1, end


def render(plan: Plan, text: str) -> list[tuple[int, int, str]]:
  cmd = plan.target.cmd
  if plan.delete:
    return [(*line_span(text, cmd), '')]
  sections, cur = {}, None
  for i, a in enumerate(cmd.args[1:], 1):
    if a in ('SOURCES', 'DEPENDS', 'PROTO'):
      cur = a
      sections[a] = (i, [])
    elif cur:
      sections[cur][1].append(i)
  remove = set(plan.remove)
  for kw, (kw_i, idxs) in sections.items():
    if idxs and set(idxs) <= remove and not plan.add.get(kw):
      remove.add(kw_i)
  edits = [(cmd.spans[i - 1][1], cmd.spans[i][1], '') for i in remove]
  edits += [(*cmd.spans[i], new) for i, new in plan.replace.items()]
  multiline = '\n' in text[cmd.lparen:cmd.end]
  for kw in ('SOURCES', 'DEPENDS'):
    if not plan.add[kw]:
      continue
    if kw in sections:
      anchor = max(sections[kw][1] or [sections[kw][0]])
      words = plan.add[kw]
    else:
      anchor, words = len(cmd.args) - 1, [kw] + plan.add[kw]
    a_start, a_end = cmd.spans[anchor]
    indent = text[text.rfind('\n', 0, a_start) + 1:a_start]
    sep = ('\n' + (indent if not indent.strip() else '    ') if multiline
           else ' ')
    edits.append((a_end, a_end, ''.join(sep + w for w in words)))
  return edits


def format_target(data: dict) -> str:
  srcs, deps = data['srcs'], data['deps']
  lines = [f'{data["call"]}({srcs[0]}']
  if len(srcs) > 1:
    lines += ['    SOURCES'] + [f'    {s}' for s in srcs[1:]]
  if deps:
    if len(srcs) > 1:
      lines.append('    DEPENDS')
    else:
      lines[0] += ' DEPENDS'
    lines += [f'    {d}' for d in deps]
  return '\n'.join(lines) + ')'


def apply(acts: list[Action], cm: CMakeIndex, prune: bool
          ) -> list[tuple[Action, str | None]]:
  """Edits CMakeLists.txt. Returns (action, skip reason or None)."""
  results, plans = [], {}
  appends = collections.defaultdict(list)
  raw_edits = collections.defaultdict(list)

  def plan_for(alias):
    t = cm.by_alias.get(alias)
    return plans.setdefault(alias, Plan(t)) if t else None

  # New targets, once all their mozc:: deps exist (possibly as new targets).
  pending = []
  for a in acts:
    if a.kind != 'add_target':
      continue
    if a.data['blockers']:
      results.append((a, '; '.join(a.data['blockers'])))
    elif a.cmake in cm.aliases:
      results.append((a, f'{a.cmake} already exists'))
    else:
      pending.append(a)
  will_exist, new_at = set(cm.aliases), {}
  progress = True
  while progress:
    progress = False
    for a in list(pending):
      if all(d in will_exist for d in a.data['deps'] if d.startswith('mozc::')):
        path = REPO / a.where
        appends[path].append(format_target(a.data))
        new_at[a.cmake] = (path, len(appends[path]) - 1)
        will_exist.add(a.cmake)
        results.append((a, None))
        pending.remove(a)
        progress = True
  for a in pending:
    missing = [d for d in a.data['deps']
               if d.startswith('mozc::') and d not in will_exist]
    results.append((a, f'missing deps: {" ".join(missing)}'))

  # Removed targets: references follow the move, or go if Bazel dropped them.
  dropped = {(a.cmake, a.data['dep']) for a in acts if a.kind == 'remove_dep'}
  deleted, dropped_with_target = set(), set()
  for a in acts:
    if a.kind != 'remove_target':
      continue
    t = cm.by_alias[a.cmake]
    moved = a.data.get('moved_to')
    moved = moved if moved in will_exist else None
    ref_edits, unresolved = [], []
    for cmd, i in cm.references.get(t.alias, []):
      user = cm.user_of(cmd)
      if (user and i in user.dep_args.values()
          and (user.alias, t.alias) in dropped):
        ref_edits.append((cmd, i, user, None))
      elif moved:
        ref_edits.append((cmd, i, user, moved))
      else:
        unresolved.append(cmd.where)
    own_cmds = [c for c in cm.commands[t.cmd.file]
                if c is not t.cmd and c.args[:1] == [t.internal]]
    if unresolved:
      results.append((a, f'unresolved references: {", ".join(unresolved)}'))
      continue
    for cmd, i, user, new in ref_edits:
      if user is None:
        raw_edits[cmd.file].append((*cmd.spans[i], new))
      elif new and new not in user.depends:
        plan_for(user.alias).replace[i] = new
      else:
        plan_for(user.alias).remove.add(i)
        dropped_with_target.add((user.alias, t.alias))
    text = t.cmd.file.read_text()
    for c in own_cmds:  # e.g. add_dependencies(<internal name> ...)
      raw_edits[c.file].append((*line_span(text, c), ''))
      if moved in new_at:
        path, idx = new_at[moved]
        appends[path][idx] += '\n' + text[c.start:c.end].replace(
            t.internal, moved[len('mozc::'):].replace('::', '-'))
    plan_for(t.alias).delete = True
    deleted.add(t.alias)
    results.append((a, None))

  for a in acts:
    if a.kind not in ('add_source', 'remove_source', 'stale_source',
                      'add_dep', 'remove_dep'):
      continue
    if (a.cmake in deleted
        or (a.cmake, a.data.get('dep')) in dropped_with_target):
      results.append((a, None))
      continue
    if a.kind == 'stale_source' and any(
        b.kind == 'remove_target' and b.cmake == a.cmake for b in acts):
      results.append((a, 'see remove_target'))
      continue
    p = plan_for(a.cmake)
    t, reason = p.target, None
    if a.kind == 'add_dep':
      dep = a.data['dep']
      if dep.startswith('mozc::') and dep not in will_exist:
        reason = f'{dep} does not exist'
      elif dep not in t.depends + p.add['DEPENDS']:
        p.add['DEPENDS'].append(dep)
    elif a.kind == 'remove_dep':
      if not prune:
        reason = 'needs --prune'
      elif a.data['dep'] not in t.dep_args:
        reason = 'set through a variable'
      else:
        p.remove.add(t.dep_args[a.data['dep']])
    elif a.kind == 'add_source':
      src, prefix = a.data['source'], f'src/{t.relpath}/'.replace('//', '/')
      p.add['SOURCES'].append(src.removeprefix(prefix) if src.startswith(prefix)
                              else '${MOZC_SOURCE_DIR}/' + src[4:])
    else:
      i = t.source_args.get(a.data['source'])
      if i is None:
        reason = 'set through a variable'
      elif i == 0:
        reason = 'first argument names the target'
      else:
        p.remove.add(i)
    results.append((a, reason))

  files = {p.target.cmd.file for p in plans.values()} | set(appends) | set(
      raw_edits)
  for path in files:
    text = path.read_text()
    edits = list(raw_edits[path])
    for p in plans.values():
      if p.target.cmd.file == path:
        edits += render(p, text)
    for start, end, new in sorted(edits, reverse=True):
      text = text[:start] + new + text[end:]
    if appends[path]:
      text = text.rstrip('\n') + '\n' + '\n'.join(appends[path]) + '\n'
    path.write_text(text)
  return results


# --- Main -------------------------------------------------------------------

def report(acts: list[Action]) -> None:
  by_pkg = collections.defaultdict(list)
  for a in acts:
    by_pkg[a.pkg].append(a)
  for pkg in sorted(by_pkg):
    print(f'\n== {pkg or "(root)"}')
    for a in sorted(by_pkg[pkg],
                    key=lambda a: (KINDS.index(a.kind), a.where, a.detail)):
      print(f'  [{a.kind}] {a.detail}')
      if a.cmake:
        print(f'      cmake: {a.cmake} ({a.where})')
      if a.bazel:
        print(f'      bazel: {a.bazel}')
  counts = collections.Counter(a.kind for a in acts)
  print('\nsummary: ' + (', '.join(f'{k}={counts[k]}' for k in KINDS
                                    if counts[k]) or 'nothing to do'))


def main() -> None:
  p = argparse.ArgumentParser(description=__doc__)
  p.add_argument('--from', dest='frm',
                 help='old upstream revision (default: last synced)')
  p.add_argument('--to', help='new upstream revision (default: merged)')
  p.add_argument('--upstream', default='upstream/master')
  p.add_argument('--apply', action='store_true',
                 help='edit CMakeLists.txt, then report what is left')
  p.add_argument('--prune', action='store_true',
                 help='with --apply, also remove deps Bazel dropped')
  args = p.parse_args()
  if args.prune and not args.apply:
    p.error('--prune requires --apply')

  # cmake/ was last synced to the upstream commit its last change was based on.
  last = git('log', '-1', '--format=%H', '--', 'cmake',
             ':(exclude)cmake/tools').strip()
  frm = args.frm or git('merge-base', last, args.upstream).strip()
  to = args.to or git('merge-base', 'HEAD', args.upstream).strip()
  for rev in (frm, to):
    if git('rev-parse', '--verify', '--quiet', f'{rev}^{{commit}}',
           check=False) is None:
      p.error(f'unknown revision: {rev}')
  for name, rev in (('from', frm), ('to', to)):
    print(f'{name + ":":5} ' + git('log', '-1', '--format=%h %ad %s',
                                   '--date=short', rev).strip())

  acts, cm = run(frm, to)
  if args.apply:
    results = apply(acts, cm, args.prune)
    for applied in (True, False):
      rows = [(a, r) for a, r in results if (r is None) == applied]
      print(f'\n{"applied" if applied else "skipped"} ({len(rows)}):')
      for a, r in sorted(rows, key=lambda x: (x[0].where, x[0].kind)):
        print(f'  [{a.kind}] {a.cmake or a.bazel}: {a.item or a.detail}'
              + (f'\n      -> {r}' if r else ''))
    print('\nremaining:')
    acts, _ = run(frm, to)
  report(acts)


if __name__ == '__main__':
  main()
