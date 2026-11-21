import { defineConfig } from 'vitest/config';

export default defineConfig({
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.tsx'],
    environmentOptions: { jsdom: { url: 'http://127.0.0.1:8765/' } },
    restoreMocks: true,
    unstubGlobals: true,
  },
});
