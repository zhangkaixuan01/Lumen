import ts from 'typescript';
import { expect, it } from 'vitest';

const stateOrViewPackage = /^(react|react-dom|zustand|lucide-react)(\/|$)/;
const audioPlan = 'components/canvas/nodes/audioParams';
const pureRules = new Set([
  audioPlan,
  ...['catalog', 'normalization', 'names', 'audio', 'image', 'video', 'options', 'selection', 'pricing', 'speech']
    .map(name => 'config/models/' + name),
  'components/canvas/nodes/audioNodeRules',
  'components/canvas/nodes/audioEdgeRules',
  'components/canvas/nodes/videoNodeRules',
  'hooks/canvasStream/nodeEvents',
  'hooks/canvasStream/snapshotRules',
  'hooks/canvasStream/threadDeltas',
]);

function dependencies(file: string, source: string, files: Set<string>) {
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest);
  const eager = new Set<string>();
  const lazy = new Set<string>();
  function add(spec: string, edges = eager) {
    if (!spec.startsWith('@/') && !spec.startsWith('.')) {
      if (stateOrViewPackage.test(spec)) edges.add(spec);
      return;
    }
    const path = spec.startsWith('@/') ? spec.slice(2) : spec;
    const base = spec.startsWith('@/') ? 'file:///' : 'file:///' + file;
    const target = new URL(path, base).pathname.slice(1).replace(/\/$/, '').replace(/\.[jt]sx?$/, '');
    edges.add(!files.has(target) && files.has(target + '/index') ? target + '/index' : target);
  }
  function visit(node: ts.Node) {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      const clause = node.importClause;
      const names = clause?.namedBindings;
      if (clause?.isTypeOnly) return;
      if (!clause?.name && names && ts.isNamedImports(names) &&
          names.elements.length && names.elements.every((el) => el.isTypeOnly)) return;
      add(node.moduleSpecifier.text);
    }
    if (ts.isExportDeclaration(node) && !node.isTypeOnly && node.moduleSpecifier &&
        ts.isStringLiteral(node.moduleSpecifier)) {
      const names = node.exportClause;
      if (names && ts.isNamedExports(names) && names.elements.every((el) => el.isTypeOnly)) return;
      add(node.moduleSpecifier.text);
    }
    if (ts.isCallExpression(node) && node.expression.kind === ts.SyntaxKind.ImportKeyword &&
        node.arguments[0] && ts.isStringLiteralLike(node.arguments[0])) {
      add(node.arguments[0].text, lazy);
    }
    ts.forEachChild(node, visit);
  }
  visit(tree);
  return { eager, lazy };
}

function checkSources(sources: Record<string, string>) {
  const key = (file: string) => file.replace(/\.tsx?$/, '');
  const files = new Set(Object.keys(sources).map(key));
  const graph = new Map<string, ReturnType<typeof dependencies>>();
  for (const [path, source] of Object.entries(sources)) {
    const file = key(path);
    const deps = dependencies(path, source, files);
    graph.set(file, deps);
    for (const dep of [...deps.eager, ...deps.lazy]) {
      if (
        (file.startsWith('store/') && dep.startsWith('components/')) ||
        (/^store\/(canvas|runtime)/.test(file) && dep === 'store/useCanvasStore') ||
        (file.startsWith('store/runtime') && dep === 'store/useRuntimeStore') ||
        (file === 'store/styleMentionCache' && dep === 'store/useAuthStore')
      ) {
        throw new Error('Forbidden import: ' + file + ' -> ' + dep);
      }
    }
  }

  // Lazy edges still obey ownership rules, but do not form static import cycles.
  const seen = new Set<string>();
  function visit(file: string, stack: string[]) {
    if (seen.has(file)) return;
    if (stack.includes(file)) throw new Error('Import cycle: ' + [...stack, file].join(' -> '));
    for (const dep of graph.get(file)?.eager ?? []) visit(dep, [...stack, file]);
    seen.add(file);
  }
  for (const file of files) visit(file, []);

  const checked = new Set<string>();
  function checkPure(file: string, stack: string[]) {
    if (checked.has(file)) return;
    checked.add(file);
    const deps = graph.get(file);
    if (!deps) return;
    const path = [...stack, file];
    for (const dep of [...deps.eager, ...deps.lazy]) {
      if (dep === 'lib/api' || stateOrViewPackage.test(dep) ||
          (/^(store|api|hooks|components)\//.test(dep) && !pureRules.has(dep))) {
        throw new Error('Rule side effect: ' + [...path, dep].join(' -> '));
      }
      checkPure(dep, path);
    }
  }
  for (const rule of pureRules) checkPure(rule, []);
}

it('follows static imports and re-exports while ignoring type-only dependencies', () => {
  const deps = dependencies('store/a.ts', `
    import type { A } from './types';
    import { type B } from '@/store/types';
    import { type C, d } from './helper';
    export { e } from '@/store/core';
    export { type E } from '@/store/types';
    void import('./nested');
  `, new Set(['store/nested/index']));
  expect([...deps.eager]).toEqual(['store/helper', 'store/core']);
  expect([...deps.lazy]).toEqual(['store/nested/index']);
});

it('detects nested, lazy and indirect violations with their dependency path', () => {
  expect(() => checkSources({
    'store/nested/session': "void import('../../components/common/Menu')",
  })).toThrow('store/nested/session -> components/common/Menu');
  expect(() => checkSources({
    'lib/a': "export * from './b'", 'lib/b/index': "import '@/lib/a.ts'",
  })).toThrow('lib/a -> lib/b/index -> lib/a');
  expect(() => checkSources({
    [audioPlan]: "import '@/lib/helper'", 'lib/helper': "import '@/store/useRuntimeStore'",
  })).toThrow('audioParams -> lib/helper -> store/useRuntimeStore');
  expect(() => checkSources({
    'lib/a': "void import('./b')", 'lib/b': "import './a'",
  })).not.toThrow();
});

it('checks all source directories, including state owners and pure stream and media rules', () => {
  const sources: Record<string, string> = {};
  for (const file of ts.sys.readDirectory('src', ['.ts', '.tsx'])) {
    if (file.endsWith('.d.ts')) continue;
    const source = ts.sys.readFile(file);
    if (source === undefined) throw new Error('Cannot read ' + file);
    sources[file.slice('src/'.length)] = source;
  }
  for (const file of [...pureRules, 'store/useRuntimeStore', 'store/useCanvasStore', 'store/styleMentionCache']) {
    expect(sources[file + '.ts'], file).toBeDefined();
  }
  checkSources(sources);
});

it('keeps model rules independent of the presentation facade and icons', () => {
  expect(() => checkSources({
    'config/models/pricing': "export * from './catalog'",
    'config/models/catalog': "import { Music } from 'lucide-react'",
  })).toThrow('catalog -> lucide-react');
  expect(() => checkSources({
    'config/models/selection': "import('@/config/models')",
    'config/models': "export * from './models/display'",
    'config/models/display': "import { Music } from 'lucide-react'",
  })).toThrow('selection -> config/models -> config/models/display -> lucide-react');
});

it('resolves trailing directory separators and checks runtime package subpaths', () => {
  expect(() => checkSources({
    'lib/source': "export * from './nested/'", 'lib/nested/index': "import '../source'",
  })).toThrow('Import cycle');
  expect(() => checkSources({
    [audioPlan]: "export * from '@/lib/helper'", 'lib/helper': "import 'zustand/vanilla'",
  })).toThrow('audioParams -> lib/helper -> zustand/vanilla');
});
