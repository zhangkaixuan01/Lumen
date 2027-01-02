import { devServer, guardWebPort, readDevPorts } from './devServer';
import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import { defineConfig, loadEnv } from 'vite';

const MARKDOWN_EXACT_PKGS = new Set([
  'react-markdown',
  'unified',
  'vfile',
  'character-entities',
  'decode-named-character-reference',
  'property-information',
  'markdown-table',
  'parse-entities',
  'stringify-entities',
  'style-to-object',
  'inline-style-parser',
  'trough',
  'zwitch',
  'bail',
  'ccount',
  'devlop',
  'html-url-attributes',
  'comma-separated-tokens',
  'space-separated-tokens',
  'trim-lines',
  'longest-streak',
  'is-alphabetical',
  'is-alphanumerical',
  'is-decimal',
  'is-hexadecimal',
  'is-plain-obj',
  'extend',
  'escape-string-regexp',
  'estree-util-is-identifier-name',
  'dequal',
  'debug',
  'ms',
  '@ungap/structured-clone',
]);

const MARKDOWN_PKG_PREFIXES = [
  'remark-',
  'rehype-',
  'micromark',
  'mdast-',
  'hast-',
  'unist-',
  'vfile-',
  'character-entities-',
];

function getNodeModulePackageName(id: string): string | null {
  const normalized = id.replace(/\\/g, '/');
  const idx = normalized.lastIndexOf('/node_modules/');
  if (idx === -1) return null;
  const rest = normalized.slice(idx + '/node_modules/'.length);
  const parts = rest.split('/');
  if (parts[0]?.startsWith('@') && parts.length >= 2) {
    return `${parts[0]}/${parts[1]}`;
  }
  return parts[0] || null;
}

function isMarkdownEcosystemPkg(pkgName: string): boolean {
  if (MARKDOWN_EXACT_PKGS.has(pkgName)) return true;
  return MARKDOWN_PKG_PREFIXES.some((prefix) => pkgName.startsWith(prefix));
}

export default defineConfig(({ command, isPreview, mode }) => {
  const dev = command === 'serve' && !isPreview && mode !== 'test';
  const server = devServer(dev ? readDevPorts('../.env', loadEnv(mode, false, ['LUMEN_', 'lumen_'])) : {});
  return {
    server,
    plugins: [react(), tailwindcss(), dev && guardWebPort(server.port!), {
      name: 'lumen-release',
      apply: 'build',
      generateBundle() {
        const build = loadEnv('production', false, 'GIT_COMMIT_SHA').GIT_COMMIT_SHA?.trim().toLowerCase();
        // Only a validated commit is public. Never embed server settings or instance identifiers.
        const commit = build && /^[0-9a-f]{7,64}$/.test(build) ? build : null;
        this.emitFile({ type: 'asset', fileName: 'lumen-release.json', source: JSON.stringify({ commit }) });
      },
    }],
    resolve: {
      alias: {
        '@': '/src',
      },
    },
    esbuild: {
      legalComments: 'none',
    },
    build: {
      sourcemap: false,
      rollupOptions: {
        output: {
          manualChunks(id) {
            if (!id.includes('node_modules')) return undefined;
            const pkgName = getNodeModulePackageName(id);
            if (id.includes('@xyflow')) return 'xyflow';
            if (id.includes('lucide-react')) return 'icons';
            if (pkgName && isMarkdownEcosystemPkg(pkgName)) return 'markdown';
            if (id.includes('immer')) return undefined;
            if (
              id.includes('react-dom') ||
              id.includes('/react/') ||
              id.includes('zustand')
            ) {
              return 'vendor';
            }
            return undefined;
          },
        },
      },
    },
  };
});
