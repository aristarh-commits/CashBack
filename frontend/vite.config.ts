import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "path";
import tailwindcss from "@tailwindcss/vite";
import fs from "fs";
import AutoImport from "unplugin-auto-import/vite";
import checker from "vite-plugin-checker";
import * as lucideIcons from "lucide-react";

// 获取所有 lucide-react 导出的符号名
// Кроме одноимённых со встроенными объектами JavaScript: у lucide есть иконки
// Infinity, Map, File, и автоимпорт молча подставлял их вместо самих объектов.
// Нужна такая иконка — импортируйте её явно, под другим именем.
const allLucideExports = Object.keys(lucideIcons).filter(
  (key) => key !== "default" && !(key in globalThis),
);

// 扫描 src 目录，找出实际使用的 lucide 图标
function getUsedLucideIcons() {
  const usedIcons = new Set<string>();
  const srcPath = path.resolve(__dirname, "./src");

  function scanDirectory(dir: string) {
    if (!fs.existsSync(dir)) return;

    const files = fs.readdirSync(dir);
    for (const file of files) {
      const filePath = path.join(dir, file);
      const stat = fs.statSync(filePath);

      if (stat.isDirectory()) {
        scanDirectory(filePath);
      } else if (/\.(tsx?|jsx?)$/.test(file)) {
        const content = fs.readFileSync(filePath, "utf-8");

        // 匹配 JSX 标签和标识符使用
        for (const icon of allLucideExports) {
          // 匹配: <IconName、{IconName、= IconName、: IconName 等
          const patterns = [
            new RegExp(`<${icon}[\\s/>]`, "g"),
            new RegExp(`[{\\s,=:]${icon}[\\s,})]`, "g"),
          ];

          if (patterns.some((pattern) => pattern.test(content))) {
            usedIcons.add(icon);
          }
        }
      }
    }
  }

  scanDirectory(srcPath);
  return Array.from(usedIcons);
}

const usedLucideIcons = getUsedLucideIcons();

// https://vite.dev/config/
export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
    AutoImport({
      dts: "auto-imports.d.ts",
      include: [/\.[tj]sx?$/],
      imports: [
        "react",
        {
          "lucide-react": usedLucideIcons.filter((name) => name !== "Activity"),
        },
        // Activity 同时存在于 react 和 lucide-react，设置高优先级让 lucide-react 胜出且不产生警告
        {
          from: "lucide-react",
          imports: ["Activity"],
          priority: 2,
        },
      ],
      eslintrc: {
        enabled: false,
      },
    }),
    checker({
      typescript: {
        tsconfigPath: "tsconfig.app.json",
      },
      enableBuild: true,
    }),
  ],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    port: 3000,
    proxy: {
      "/api/campaigns": {
        target: process.env.CAMPAIGN_API_TARGET ?? "http://localhost:8002",
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/api\/campaigns/, ""),
        // SSE через dev-proxy: без сжатия, длинный таймаут.
        configure: (proxy) => {
          proxy.on("proxyReq", (proxyReq, req) => {
            if (req.url && req.url.includes("/events/")) {
              proxyReq.setHeader("accept-encoding", "identity");
            }
          });
        },
      },
      "/api/mobile": {
        target: process.env.MOBILE_API_TARGET ?? "http://localhost:8003",
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/api\/mobile/, ""),
      },
    },
  },
  preview: { port: 3000 },
  build: {
    // Code-splitting (фаза 19): recharts — ~40% бандла, react-query/axios/
    // sonner редко меняются. Выносим в отдельные кэшируемые чанки, чтобы
    // основной index-чанк был < 300 KB и правка страницы не инвалидировала
    // весь вендор.
    rollupOptions: {
      // Админка и страница клиента: у каждой свой бандл, общий — только вендор.
      input: {
        main: path.resolve(__dirname, "index.html"),
        client: path.resolve(__dirname, "client/index.html"),
      },
      output: {
        manualChunks(id) {
          if (!id.includes("node_modules")) return undefined;
          if (id.includes("recharts") || id.includes("d3-") || id.includes("victory-vendor")) {
            return "recharts";
          }
          if (id.includes("react-dom") || id.includes("/react/") || id.includes("scheduler")) {
            return "react-vendor";
          }
          if (id.includes("@tanstack") || id.includes("axios") || id.includes("sonner")) {
            return "data-vendor";
          }
          return "vendor";
        },
      },
    },
    chunkSizeWarningLimit: 350,
  },
});
