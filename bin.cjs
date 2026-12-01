#!/usr/bin/env node
const { spawnSync } = require("node:child_process");
const result = spawnSync("uvx", ["--from","depyore==0.1.0","depyore",...process.argv.slice(2)], {stdio:"inherit"});
if (result.error) console.error("Install uv to provide uvx, then retry:", result.error.message);
process.exit(result.status ?? 1);
