#!/usr/bin/env python3
"""Extract original TypeScript sources from sourcemaps in the installed tau release.

Writes each package's sources under reference/<package>/ preserving original paths.
"""
import json, os, re, sys, glob

RELEASE = os.path.expanduser("~/.tau/agent/install/releases/1.9.0")
PKGS = ["tau-agent-core", "tau-ai", "tau-codemode", "tau-coding-agent",
        "tau-durable", "tau-env", "tau-images", "tau-mcp", "tau-schema",
        "tau-telemetry", "tau-tui"]
OUT = os.path.expanduser("~/tau-py/reference")

def norm_source(rel):
    # sources entries look like "../../src/foo.ts" or "src/foo.ts" or webpack:///./src/...
    s = rel.replace("webpack:///./", "").lstrip("./")
    s = re.sub(r"^(\.\./)+", "", s)
    return s

def main():
    written = {}
    for pkg in PKGS:
        base = os.path.join(RELEASE, "node_modules/@duangle", pkg)
        if not os.path.isdir(base):
            print(f"MISSING package {pkg}")
            continue
        count = 0
        for mapfile in glob.glob(os.path.join(base, "**", "*.js.map"), recursive=True):
            if "node_modules" in os.path.relpath(mapfile, base):
                continue
            try:
                m = json.load(open(mapfile))
            except Exception:
                continue
            sources = m.get("sources") or []
            contents = m.get("sourcesContent") or []
            if not contents:
                continue
            for rel, content in zip(sources, contents):
                if content is None:
                    continue
                path = norm_source(rel)
                if not path:
                    continue
                dst = os.path.join(OUT, pkg, path)
                if os.path.exists(dst) and open(dst).read() != content:
                    print(f"CONFLICT {dst}")
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "w") as f:
                    f.write(content)
                count += 1
        written[pkg] = count
        print(f"{pkg}: {count} files")
    print("total:", sum(written.values()))

if __name__ == "__main__":
    main()