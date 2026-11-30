import { defineConfig } from '@playwright/test'

const baseURL = 'http://127.0.0.1:4178'
export default defineConfig({
  testDir: './tests/e2e',
  workers: 1,
  use: {
    baseURL,
    launchOptions: { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined },
  },
  webServer: {
    command:
      'npx --no-install vite build && npx --no-install vite preview --host 127.0.0.1 --port 4178 --strictPort',
    url: baseURL,
    reuseExistingServer: false,
  },
})
