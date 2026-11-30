import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  build: {
    outDir: '../site',
    emptyOutDir: true,
    target: 'es2022',
    rollupOptions: {
      output: {
        chunkFileNames(chunk) {return 'assets/'+chunk.name.replace(/[^A-Za-z0-9_-]/g,'-')+'-[hash].js'},
        manualChunks(id) {
          if (id.includes('/node_modules/echarts/') || id.includes('/node_modules/zrender/')) return 'charts'
          if (id.includes('/node_modules/katex/')) return 'math'
          if (id.includes('/node_modules/')) return 'ui'
        },
      },
    },
  },
  server: { proxy: { '/api': 'http://127.0.0.1:8000', '/login': 'http://127.0.0.1:8000' } },
})
