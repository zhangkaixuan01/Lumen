import ts from 'typescript';
import { expect, it } from 'vitest';

const folders = [
  'store',
  'components/canvas/nodes',
  'components/canvas/nodes/shared',
  'components/settings',
  'components/canvas/studios',
];

// Keep type-only dependencies out of the runtime import graph.
function dependencies(file: string, source: string) {
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest);
  const edges = new Set<string>();
  function add(spec: string) {
    if (!spec.startsWith('@/') && !spec.startsWith('.')) return;
    const target = spec.startsWith('@/')
      ? spec.slice(2)
      : new URL(spec, 'file:///' + file).pathname.slice(1);
    edges.add(target.replace(/\.tsx?$/, ''));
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
    ts.forEachChild(node, visit);
  }
  visit(tree);
  return [...edges];
}

it('follows static imports and re-exports while ignoring type-only dependencies', () => {
  expect(dependencies('store/a.ts', `
    import type { A } from './types';
    import { type B } from '@/store/types';
    import { type C, d } from './helper';
    export { e } from '@/store/core';
  `)).toEqual(['store/helper', 'store/core']);
});

it('keeps state slices independent of their owner and prevents static import cycles', () => {
  const graph = new Map<string, string[]>();
  for (const folder of folders) {
    const files = ts.sys.readDirectory('src/' + folder, ['.ts', '.tsx'], undefined, ['*'], 1);
    expect(files.length, folder).toBeGreaterThan(0);
    for (const file of files) {
      const path = file.slice('src/'.length);
      const key = path.replace(/\.tsx?$/, '');
      const source = ts.sys.readFile(file);
      if (source === undefined) throw new Error('Cannot read ' + file);
      const deps = dependencies(path, source);
      if (/^store\/(canvas|runtime)/.test(key)) {
        expect(deps, path).not.toContain('store/useCanvasStore');
        if (/^store\/runtime/.test(key)) expect(deps, path).not.toContain('store/useRuntimeStore');
        expect(deps.filter((dep) => dep.startsWith('components/')), path).toEqual([]);
      }
      graph.set(key, deps);
    }
  }
  expect(graph.has('store/useRuntimeStore')).toBe(true);
  expect(graph.has('store/useCanvasStore')).toBe(true);
  const seen = new Set<string>();
  function visit(file: string, stack: string[]) {
    if (seen.has(file)) return;
    if (stack.includes(file)) throw new Error([...stack, file].join(' -> '));
    for (const dep of graph.get(file) ?? []) visit(dep, [...stack, file]);
    seen.add(file);
  }
  for (const file of graph.keys()) visit(file, []);
});
