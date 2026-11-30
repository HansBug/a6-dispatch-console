import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [vue()],
  test: {
    include: ['tests/**/*.test.ts'],
    coverage: {
      provider: 'v8',
      reporter: ['text', 'lcov'],
      include: ['src/**/*.{ts,vue}'],
      thresholds: {
        statements: 44,
        branches: 44,
        functions: 35,
        lines: 51,
        'src/planSchema.ts': { statements: 95, branches: 80, functions: 95, lines: 95 },
        'src/planComparison.ts': { statements: 95, branches: 85, functions: 95, lines: 95 },
        'src/exposure.ts': { statements: 95, branches: 90, functions: 95, lines: 95 },
        'src/workspaceQueries.ts': { statements: 95, branches: 80, functions: 95, lines: 95 },
        'src/components/PlanWorkbench.vue': { statements: 90, branches: 78, functions: 80, lines: 95 },
        'src/components/PlanComparison.vue': { statements: 95, branches: 80, functions: 95, lines: 95 },
      },
    },
  },
})
