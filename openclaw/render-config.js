// Render openclaw.json from the template on every container start.
//
// Template-owned keys (provider URL, timezone, tool policy) are refreshed so
// a changed SCHEDULER_TZ takes effect on restart. Keys OpenClaw adds at
// runtime (commands, controlUi, meta, ...) survive, because the rendered
// template is deep-merged over the existing file instead of replacing it.
// Arrays are replaced, not merged. Agents and providers follow the template
// (see OWNED); elsewhere a key deleted from it stays in the live file.
//
// The proxy token is never written: the template's apiKey is an env
// SecretRef that OpenClaw resolves from PROXY_AUTH_TOKEN in its own process
// env, so a rotated token still takes effect on restart, and an agent tool
// that can read files finds a reference, not the value.
//
// Usage: node render-config.js <template> <target>
// Env:   OPENCLAW_TZ (default UTC); PROXY_AUTH_TOKEN is only checked
"use strict";
const fs = require("fs");

function substitute(text, env) {
  // split/join on already-parsed string values, so a value may contain any
  // character without breaking the JSON. ${PROXY_AUTH_TOKEN} is deliberately
  // left alone: OpenClaw reads that shorthand as an env SecretRef.
  return text.split("${OPENCLAW_TZ}").join(env.OPENCLAW_TZ || "UTC");
}

function render(value, env) {
  if (typeof value === "string") return substitute(value, env);
  if (Array.isArray(value)) return value.map((v) => render(v, env));
  if (value !== null && typeof value === "object") {
    const out = {};
    for (const key of Object.keys(value)) out[key] = render(value[key], env);
    return out;
  }
  return value;
}

function isObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

function merge(base, over) {
  for (const key of Object.keys(over)) {
    if (isObject(base[key]) && isObject(over[key])) merge(base[key], over[key]);
    else base[key] = over[key];
  }
  return base;
}

// An agent or provider the template no longer has must go from the live file
// too, or a retired agent keeps its tools. In one it still has, each key it
// sets (tools, sandbox, ...) is replaced whole, so a dropped permission goes;
// a key it never set stays, because OpenClaw wrote that.
const OWNED = [
  ["agents", "entries"],
  ["models", "providers"],
];

// The path of every key in `before` that `after` lacks. Names only.
function lost(before, after, path) {
  if (!isObject(before) || !isObject(after)) return [];
  return Object.keys(before).flatMap((key) =>
    Object.hasOwn(after, key)
      ? lost(before[key], after[key], `${path}.${key}`)
      : [`${path}.${key}`]
  );
}

function replaceOwned(current, rendered) {
  const removed = [];
  for (const [section, group] of OWNED) {
    const before = (current[section] || {})[group];
    const template = (rendered[section] || {})[group];
    if (!isObject(before) || !isObject(template)) continue;
    const after = {};
    for (const id of Object.keys(template)) {
      after[id] = isObject(before[id])
        ? { ...before[id], ...template[id] }
        : template[id];
    }
    removed.push(...lost(before, after, `${section}.${group}`));
    current[section][group] = after;
  }
  return removed;
}

function main(templatePath, targetPath, env) {
  if (!env.PROXY_AUTH_TOKEN) {
    // Rendered anyway so the gateway still starts, but the apiKey SecretRef
    // cannot resolve, so every proxied LLM call fails until the token is set.
    console.error(
      "render-config: WARNING PROXY_AUTH_TOKEN is empty; the provider apiKey " +
        "SecretRef cannot resolve and the workflows proxy will reject every request"
    );
  }
  const rendered = render(JSON.parse(fs.readFileSync(templatePath, "utf8")), env);
  let current = {};
  try {
    current = JSON.parse(fs.readFileSync(targetPath, "utf8"));
  } catch (err) {
    if (err.code !== "ENOENT") {
      // The file holds keys OpenClaw wrote at runtime (paired devices,
      // command settings). Replacing it with the bare template would drop
      // them silently, so stop and let the operator repair or remove it.
      throw new Error(
        `refusing to overwrite unreadable ${targetPath} (${err.message}); ` +
          "fix or delete it and restart"
      );
    }
  }
  // OpenClaw 2026.11.5 retired heartbeat config for automation jobs and
  // rejects a config that still has the keys. An older install has them, and
  // only doctor can turn them into the job, so stop rather than delete them
  // and hide a skipped migration.
  const agents = current.agents || {};
  const stale = Object.entries(agents.entries || {})
    .filter(([, a]) => isObject(a) && "heartbeat" in a)
    .map(([id]) => `agents.entries.${id}.heartbeat`);
  if (isObject(agents.defaults) && "heartbeat" in agents.defaults) {
    stale.unshift("agents.defaults.heartbeat");
  }
  if (stale.length) {
    throw new Error(
      `${targetPath} still has retired keys (${stale.join(", ")}); ` +
        "stop the container and run `openclaw doctor --fix --yes` to migrate " +
        "them into an automation job (docs/DEPLOYMENT_GUIDE.md, Upgrading OpenClaw)"
    );
  }
  const removed = replaceOwned(current, rendered);
  if (removed.length) {
    console.log(`render-config: removed, not in the template: ${removed.join(", ")}`);
  }
  const merged = merge(current, rendered);
  const tmp = `${targetPath}.tmp`;
  // Root writes into a directory the agents' user owns, so never write through
  // a link left at this name: drop it, then insist on creating the file.
  fs.rmSync(tmp, { force: true });
  fs.writeFileSync(tmp, JSON.stringify(merged, null, 2) + "\n", {
    mode: 0o600,
    flag: "wx",
  });
  fs.renameSync(tmp, targetPath);
}

if (require.main === module) {
  try {
    main(process.argv[2], process.argv[3], process.env);
  } catch (err) {
    console.error(`render-config: ${err.message}`);
    process.exit(1);
  }
}
module.exports = { render, merge, main };
