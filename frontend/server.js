// Production static server for the React build (Azure App Service startup
// command: `node server.js`). Serves files from build/ only, with React
// Router fallback to index.html.
const http = require("http");
const fs = require("fs");
const path = require("path");

const buildDir = path.resolve(__dirname, "build");
const indexFile = path.join(buildDir, "index.html");
const port = process.env.PORT || 8080;

const mimeTypes = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".txt": "text/plain; charset=utf-8",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".gif": "image/gif",
  ".webp": "image/webp",
  ".svg": "image/svg+xml",
  ".ico": "image/x-icon",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".ttf": "font/ttf",
};

// The backend API's origin, which the CSP must allow the app to call. Set
// API_ORIGIN as an App Service application setting (falls back to
// REACT_APP_API_URL if that's present in the environment).
function apiOrigin() {
  const raw = process.env.API_ORIGIN || process.env.REACT_APP_API_URL || "";
  try {
    return raw ? new URL(raw).origin : "";
  } catch {
    return "";
  }
}
const API_ORIGIN = apiOrigin();
if (!API_ORIGIN) {
  console.warn("API_ORIGIN is not set — the Content-Security-Policy will flag every API call.");
}

// Which origins the browser may load from / talk to. Anything not listed is
// blocked (or, in report-only mode, logged to the browser console).
const contentSecurityPolicy = [
  "default-src 'self'",
  "script-src 'self'",
  // Ant Design injects inline <style> tags at runtime.
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "font-src 'self' data:",
  `connect-src 'self' ${API_ORIGIN} https://login.microsoftonline.com https://graph.microsoft.com`.replace(/\s+/g, " "),
  // MSAL's silent token renewal may use a hidden iframe to Microsoft login.
  "frame-src https://login.microsoftonline.com",
  "frame-ancestors 'self'",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
].join("; ");

// Report-only: the browser logs violations to the console (F12) but blocks
// nothing. Once the deployed app shows no CSP warnings, set
// CSP_ENFORCE=true (App Service application setting) to enforce it.
const cspHeaderName =
  process.env.CSP_ENFORCE === "true" ? "Content-Security-Policy" : "Content-Security-Policy-Report-Only";

// Sent on every response. X-Frame-Options is SAMEORIGIN, not DENY: MSAL's
// silent token renewal can load this app's own redirect page in a hidden
// iframe, which DENY would block.
const securityHeaders = {
  [cspHeaderName]: contentSecurityPolicy,
  "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "SAMEORIGIN",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
};

// Hashed bundle files (build/static/...) never change content under the same
// name, so they can be cached for a year; everything else (index.html) must
// always be re-fetched so a new deploy is picked up.
function cacheHeaderFor(filePath) {
  return filePath.startsWith(path.join(buildDir, "static") + path.sep)
    ? "public, max-age=31536000, immutable"
    : "no-cache, no-store, must-revalidate";
}

function send(res, status, headers, body) {
  res.writeHead(status, { ...securityHeaders, ...headers });
  res.end(body);
}

// Maps a request URL to a file inside build/, or null if the URL is malformed
// or would point outside build/ (e.g. "/../.env" or "/%2e%2e/.env").
function resolveRequestPath(url) {
  let requestPath;
  try {
    requestPath = decodeURIComponent(url.split("?")[0]);
  } catch {
    return null;
  }
  if (requestPath.includes("\0")) return null;

  const filePath = path.resolve(buildDir, "." + path.posix.normalize("/" + requestPath));
  if (filePath !== buildDir && !filePath.startsWith(buildDir + path.sep)) {
    return null;
  }
  return filePath;
}

function serveFile(req, res, filePath) {
  fs.readFile(filePath, (err, content) => {
    if (err) {
      send(res, 500, { "Content-Type": "text/plain" }, "Internal Server Error");
      return;
    }
    send(
      res,
      200,
      {
        "Content-Type": mimeTypes[path.extname(filePath)] || "application/octet-stream",
        "Cache-Control": cacheHeaderFor(filePath),
      },
      req.method === "HEAD" ? undefined : content
    );
  });
}

const server = http.createServer((req, res) => {
  if (req.method !== "GET" && req.method !== "HEAD") {
    send(res, 405, { "Content-Type": "text/plain", Allow: "GET, HEAD" }, "Method Not Allowed");
    return;
  }

  const filePath = resolveRequestPath(req.url || "/");
  if (filePath === null) {
    send(res, 400, { "Content-Type": "text/plain" }, "Bad Request");
    return;
  }

  fs.stat(filePath, (err, stats) => {
    // React Router fallback: unknown paths and directories get index.html.
    serveFile(req, res, !err && stats.isFile() ? filePath : indexFile);
  });
});

server.listen(port, "0.0.0.0", () => {
  console.log(`Frontend running on port ${port}`);
});
