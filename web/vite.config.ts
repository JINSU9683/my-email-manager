import tailwindcss from '@tailwindcss/vite'
import { fileURLToPath, URL } from 'node:url'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// 개발 서버도 루프백에만 연다. /api 요청은 로컬 FastAPI 서버(127.0.0.1:8765)로 넘긴다.
// FastAPI는 `mailmgr serve --dev`로 띄워야 이 개발 서버의 Origin(5173)을 허용한다.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8765', changeOrigin: true },
    },
  },
})
