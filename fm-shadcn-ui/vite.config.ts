import path from 'path'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

// 每次构建生成唯一 build id：注入前端并写出 version.json，
// 已打开的旧页面据此检测更新（见 src/fm/update-check.tsx）。
const buildId = Date.now().toString(36)

export default defineConfig({
  base: '/static/',
  define: {
    __FM_BUILD_ID__: JSON.stringify(buildId),
  },
  plugins: [
    react(),
    tailwindcss(),
    {
      name: 'fm-version-json',
      generateBundle() {
        this.emitFile({
          type: 'asset',
          fileName: 'version.json',
          source: JSON.stringify({ buildId, builtAt: new Date().toISOString() }),
        })
      },
    },
  ],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  build: {
    outDir: 'dist',
    assetsDir: 'fm-assets',
    emptyOutDir: true,
  },
})
