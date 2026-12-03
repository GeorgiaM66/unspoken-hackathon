import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { loadEnv } from 'vite';

export default defineConfig(({ command, mode }) => {
  const port = Number(loadEnv(mode, '.', 'CREATOR_').CREATOR_API_PORT || 8765);
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('Invalid Creator API port.');
  const backend = `http://127.0.0.1:${port}`;
  const proxy = { '/api/story-projects': backend };
  return {
    plugins: [react()],
    publicDir: command === 'serve' ? 'public' : false,
    server: { host: '127.0.0.1', strictPort: true, proxy: {
      ...proxy, '/__local-showcase': backend, '/__local-sample/paris-v4.mp4': backend,
    } },
    preview: { host: '127.0.0.1', strictPort: true, proxy },
    build: {
      outDir: 'dist/creator-prototype',
      rolldownOptions: { input: 'creator/index.html' },
    },
  };
});
