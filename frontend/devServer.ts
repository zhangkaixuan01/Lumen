import { configDotenv } from 'dotenv';
import type { Plugin, ServerOptions } from 'vite';

export function readDevPorts(file: string, overrides: Record<string, string>) {
  // The API and Compose use the root .env only. Vite also merges .env.local
  // and mode-specific files by default, which could silently change the API target.
  const { parsed, error } = configDotenv({ path: file, processEnv: {}, quiet: true });
  if (error && String(error.code) !== 'ENOENT') throw new Error('Cannot read the root .env.');
  const ports: Record<string, string> = {};
  for (const source of [parsed ?? {}, overrides]) {
    for (const [key, value] of Object.entries(source)) {
      const name = key.toUpperCase();
      if (name === 'LUMEN_WEB_PORT' || name === 'LUMEN_API_PORT') ports[name] = value;
    }
  }
  return ports;
}

function port(env: Record<string, string>, name: string, fallback: number) {
  const value = env[name];
  if (value == null) return fallback;
  if (!/^[1-9]\d{0,4}$/.test(value) || Number(value) > 65535) {
    throw new Error(`Invalid ${name}. Choose a port from 1 to 65535.`);
  }
  return Number(value);
}

export function devServer(env: Record<string, string>): ServerOptions {
  const web = port(env, 'LUMEN_WEB_PORT', 5173);
  const api = port(env, 'LUMEN_API_PORT', 8000);
  if (web === api) throw new Error('Choose different LUMEN_WEB_PORT and LUMEN_API_PORT.');
  const target = `http://127.0.0.1:${api}`;
  return {
    host: env.LUMEN_WEB_PORT ? '127.0.0.1' : 'localhost',
    port: web,
    strictPort: true,
    // HMR uses the browser's actual host and port, just like the speech socket.
    proxy: {
      '/api': { target, changeOrigin: true, ws: true },
      '/static': { target, changeOrigin: true },
    },
  };
}

export function guardWebPort(web: number): Plugin {
  return {
    name: 'lumen-web-port',
    configResolved({ server }) {
      if (server.port !== web) {
        throw new Error(`--port conflicts with LUMEN_WEB_PORT (${web}). Set the port in the root .env.`);
      }
    },
  };
}
