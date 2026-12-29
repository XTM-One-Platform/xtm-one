// A git HTTP server whose first HANGS fetches never deliver: `silent` sends
// nothing, `keepalive` sends git's 5-byte keep-alive every 5 seconds. Any later
// fetch is served by git itself. Usage: node server.mjs PORT MODE HANGS ROOT
import { spawn, execFileSync } from "node:child_process";
import { createServer } from "node:http";
import { gunzipSync } from "node:zlib";
import { mkdirSync, writeFileSync } from "node:fs";

const [port, mode, hangs, root] = [Number(process.argv[2]), process.argv[3], Number(process.argv[4]), process.argv[5]];
const git = (...args) => execFileSync("/usr/bin/git", args, { encoding: "utf8" }).trim();
mkdirSync(`${root}/owner`, { recursive: true });
git("init", "-q", "-b", "main", `${root}/work`);
writeFileSync(`${root}/work/hello.txt`, "hello\n");
git("-C", `${root}/work`, "add", ".");
git("-C", `${root}/work`, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one");
git("clone", "-q", "--bare", `${root}/work`, `${root}/owner/repo`);
git("-C", `${root}/owner/repo`, "config", "uploadpack.allowAnySHA1InWant", "true");
writeFileSync(`${root}/sha`, git("-C", `${root}/work`, "rev-parse", "HEAD"));

const start = Date.now();
const log = (text) => console.log(`[server ${((Date.now() - start) / 1000).toFixed(1)}s] ${text}`);
let fetches = 0;
createServer((req, res) => {
  const chunks = [];
  req.on("data", (c) => chunks.push(c));
  req.on("end", () => {
    let body = Buffer.concat(chunks);
    if (req.headers["content-encoding"] === "gzip") body = gunzipSync(body);
    if (body.includes("command=fetch")) {
      fetches += 1;
      log(`fetch ${fetches}`);
      if (fetches <= hangs) {
        const n = fetches;
        let timer;
        if (mode === "keepalive") {
          res.writeHead(200, { "Content-Type": "application/x-git-upload-pack-result" });
          res.write("000dpackfile\n");
          timer = setInterval(() => res.write("0005\x02"), 5000);
        }
        res.on("close", () => {
          clearInterval(timer);
          log(`fetch ${n}: the client is gone`);
        });
        return;
      }
    }
    const [path, query = ""] = req.url.split("?");
    const cgi = spawn("/usr/bin/git", ["http-backend"], {
      env: {
        PATH: process.env.PATH, GIT_PROJECT_ROOT: root, GIT_HTTP_EXPORT_ALL: "1", REQUEST_METHOD: req.method,
        PATH_INFO: path, QUERY_STRING: query, CONTENT_TYPE: req.headers["content-type"] ?? "",
        GIT_PROTOCOL: req.headers["git-protocol"] ?? "", CONTENT_LENGTH: String(body.length),
        GIT_CONFIG_COUNT: "1", GIT_CONFIG_KEY_0: "safe.directory", GIT_CONFIG_VALUE_0: "*",
      },
    });
    const out = [];
    cgi.stdout.on("data", (c) => out.push(c));
    cgi.stderr.on("data", (c) => log(`git: ${c}`));
    cgi.on("close", () => {
      const all = Buffer.concat(out);
      const end = all.indexOf("\r\n\r\n");
      const headers = {};
      let status = 200;
      for (const line of all.subarray(0, end).toString().split("\r\n")) {
        const at = line.indexOf(": ");
        if (line.startsWith("Status")) status = Number(line.slice(at + 2, at + 5));
        else headers[line.slice(0, at)] = line.slice(at + 2);
      }
      res.writeHead(status, headers);
      res.end(all.subarray(end + 4));
    });
    cgi.stdin.end(body);
  });
}).listen(port, "127.0.0.1", () => {
  writeFileSync(`${root}/ready`, "");
  log(`listening, mode ${mode}, first ${hangs} fetch(es) hang`);
});
