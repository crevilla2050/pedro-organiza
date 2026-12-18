import { fileURLToPath } from "node:url";
import path from "node:path";

import { defineConfig } from
  "../../../music-ui/node_modules/vite/dist/node/index.js";

import react from
  "../../../music-ui/node_modules/@vitejs/plugin-react/dist/index.js";

const root = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(root, "../../..");
const modules = path.join(repo, "music-ui", "node_modules");

export default defineConfig({
  root,

  plugins: [react()],

  resolve: {
    alias: {
      react: path.join(modules, "react"),
      "react-dom": path.join(modules, "react-dom"),
    },
    dedupe: ["react", "react-dom"],
  },

  cacheDir: path.join(
    modules,
    ".vite-pedro-provider-test"
  ),

  server: {
    host: "127.0.0.1",
    strictPort: true,
    fs: {
      strict: true,
      allow: [
        root,
        path.join(repo, "music-ui", "src"),
        modules,
      ],
    },
  },
});
