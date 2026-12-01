# -*- coding: utf-8 -*-
"""每日投资简报：GitHub Pages → Kimi 静态托管 同步任务。

比对 github.io 与 kimi.link 上的最新简报日期；托管站落后时重新构建并发布。
幂等：托管站已是最新则直接跳过，不重复发布。
可作为 Kimi Automation 的 Python 入口（run(ctx)），也可直接 `python3 sync_kimi_host.py` 调试。
"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

REPO = "/Users/hammerli/Documents/kimi/tasks/2026-10-12/16-45-54-d4365d38/briefing-site"
GH_SITE = "https://lixiayang1.github.io/daily-market-briefing"
KK_SITE = "https://daily-market-briefing.ok.kimi.link"
WEBSITE_ID = "1a22f3f7-c9e2-88fe-8000-0000c92e46a2"

_BIN = "/Users/hammerli/Library/Application Support/kimi-desktop/daimon-share/daimon/command-process-owner/bin"
ENV = dict(os.environ, HOME=os.path.expanduser("~"),
           PATH=_BIN + os.pathsep + "/Users/hammerli/.kimi-work/bin" + os.pathsep
           + os.environ.get("PATH", "") + os.pathsep + "/usr/bin:/bin:/usr/sbin:/sbin")


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def latest_date(site):
    d = json.loads(http_get(f"{site}/briefings/index.json"))
    items = d.get("briefings") or []
    return items[0]["date"] if items else ""


def sh(args, cwd=REPO, timeout=600):
    print("+", " ".join(args), flush=True)
    return subprocess.run(args, cwd=cwd, env=ENV, timeout=timeout,
                        capture_output=True, text=True)


def git_pull():
    for i in range(3):
        r = sh(["git", "-c", "http.version=HTTP/1.1", "pull", "--rebase"])
        if r.returncode == 0:
            return True
        print(f"pull attempt{i} failed: {r.stderr.strip()[:300]}", flush=True)
        time.sleep(20)
    return False


def sync():
    gh = latest_date(GH_SITE)
    kk = latest_date(KK_SITE)
    print(f"github.io 最新: {gh} | kimi.link 最新: {kk}", flush=True)
    if kk >= gh:
        return {"status": "skipped", "detail": f"托管站已是最新（{kk}），跳过发布",
                "githubLatest": gh, "kimiLatest": kk}

    if not git_pull():
        raise RuntimeError("git pull 连续失败")

    r = sh(["npm", "run", "build"], timeout=600)
    if r.returncode != 0:
        raise RuntimeError("npm run build 失败: " + r.stderr[-500:])

    bundle = "/tmp/briefing-bundle-sync.zip"
    if os.path.exists(bundle):
        os.remove(bundle)
    shutil.make_archive(bundle[:-4], "zip", os.path.join(REPO, "dist"))

    r = sh(["kimix", "website", "publish", WEBSITE_ID, "static", bundle, "--wait"],
           timeout=600)
    if r.returncode != 0:
        raise RuntimeError("kimix publish 失败: " + (r.stdout + r.stderr)[-500:])

    # 发布后再验证一次
    time.sleep(5)
    kk2 = latest_date(KK_SITE)
    ok = kk2 >= gh
    print(f"发布后 kimi.link 最新: {kk2}", flush=True)
    return {"status": "published" if ok else "verify_failed",
            "detail": f"已发布，托管站最新日期 {kk2}",
            "githubLatest": gh, "kimiLatest": kk2}


def run(ctx):
    try:
        result = sync()
    except Exception as e:
        result = {"status": "failed", "detail": repr(e)}
    print("RESULT:", json.dumps(result, ensure_ascii=False), flush=True)
    return {"artifact": result}


if __name__ == "__main__":
    class _Ctx: pass
    out = run(_Ctx())
    print(json.dumps(out, ensure_ascii=False, indent=2))
    sys.exit(0 if out["artifact"]["status"] in ("skipped", "published") else 1)
