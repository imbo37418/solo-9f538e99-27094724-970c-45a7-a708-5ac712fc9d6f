#!/usr/bin/env python3
"""组回执端到端自测:发布清单(2~8 键 + SHA-256)、同一时点签发、
整组查验、凭回执逐个取包、隔离/换轮作废、复验恢复原摘要仍须重新领用。

直接运行: /tmp/cache-venv/bin/python scripts/group_selftest.py
(或任意已安装 app/requirements.txt 的 python3)
脚本用临时 SQLite 库在随机端口拉起 app,跑完自动清理。仅用标准库。
"""
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "group-test-token"

passed = 0


def check(name, cond, detail=""):
    global passed
    if not cond:
        print(f"FAIL  {name}  {detail}")
        sys.exit(1)
    passed += 1
    print(f"ok    {name}")


def make_zip(marker):
    """Deterministic-ish distinct bundle bytes per marker; reuse the returned
    bytes object across uploads so repeated uploads share one SHA-256."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("assets/app.js",
                   f"/* runtime build {marker} */ console.log('{marker}');")
        z.writestr("assets/style.css",
                   f"body {{ content: '{marker}'; }}")
    return buf.getvalue()


class Client:
    def __init__(self, base):
        self.base = base

    def req(self, method, path, body=None, headers=None, expect=None):
        url = self.base + path
        data = None
        hdrs = dict(headers or {})
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        elif isinstance(body, bytes):
            data = body
        r = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(r) as resp:
                status, raw = resp.status, resp.read()
                ctype = resp.headers.get("Content-Type", "")
                cd = resp.headers.get("Content-Disposition", "")
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
            ctype = e.headers.get("Content-Type", "")
            cd = e.headers.get("Content-Disposition", "")
        if expect is not None:
            check(f"{method} {path} -> {expect}", status == expect,
                  f"got {status}: {raw[:200]}")
        if "application/json" in ctype:
            return status, json.loads(raw), cd
        return status, raw, cd

    def upload(self, receipt, blob, expect=200):
        boundary = "----groupselftestboundary"
        parts = (
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="receipt"\r\n\r\n{receipt}\r\n'
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="bundle"; filename="b.zip"\r\n'
            f"Content-Type: application/zip\r\n\r\n"
        ).encode() + blob + f"\r\n--{boundary}--\r\n".encode()
        return self.req("POST", "/api/upload", body=parts,
                        headers={"Content-Type":
                                 f"multipart/form-data; boundary={boundary}"},
                        expect=expect)


def main():
    tmp = tempfile.mkdtemp(prefix="group-selftest-")
    port = 18739
    env = dict(os.environ, DB_PATH=os.path.join(tmp, "group-cache.db"),
               PORT=str(port), MAINTAINER_TOKEN=TOKEN)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "app", "app.py")],
                            env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    c = Client(base)

    def seed(key, blob, worker="worker-seed"):
        _, r, _ = c.req("POST", "/api/receipts",
                        {"cache_key": key, "worker_id": worker}, expect=200)
        _, up, _ = c.upload(r["receipt"], blob)
        check(f"seed {key} -> available",
              up["state"] == "available", up)
        return hashlib.sha256(blob).hexdigest()

    try:
        for _ in range(100):
            try:
                c.req("GET", "/api/keys")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("server did not start")

        rt_v1 = make_zip("runtime-1")
        ui_v1 = make_zip("ui-1")
        ui_v2 = make_zip("ui-2-conflict")
        d_rt = seed("grp-runtime", rt_v1, "w-rt")
        d_ui = seed("grp-ui", ui_v1, "w-ui")
        d_vd = seed("grp-vendor", make_zip("vendor-1"), "w-vd")

        # --------------------------------------------- 清单形状校验(2~8)
        c.req("POST", "/api/group-receipts", {"items": []}, expect=400)
        check("0 个键被拒(至少 2)", True)
        c.req("POST", "/api/group-receipts",
              {"items": [{"cache_key": "a", "sha256": "x" * 64}]}, expect=400)
        check("1 个键被拒(至少 2)", True)
        nine = [{"cache_key": f"k{i}", "sha256": "a" * 64} for i in range(9)]
        c.req("POST", "/api/group-receipts", {"items": nine}, expect=400)
        check("9 个键被拒(至多 8)", True)
        c.req("POST", "/api/group-receipts",
              {"items": [{"cache_key": "a", "sha256": "zzz"},
                         {"cache_key": "b", "sha256": "0" * 64}]}, expect=400)
        check("非法 SHA-256 被拒", True)
        c.req("POST", "/api/group-receipts",
              {"items": [{"cache_key": "dup", "sha256": "0" * 64},
                         {"cache_key": "dup", "sha256": "1" * 64}]}, expect=400)
        check("重复 cache_key 被拒", True)
        c.req("POST", "/api/group-receipts",
              {"items": [{"cache_key": "  ", "sha256": "0" * 64},
                         {"cache_key": "b", "sha256": "1" * 64}]}, expect=400)
        check("空 cache_key 被拒", True)
        c.req("POST", "/api/group-receipts", {"items": "nope"}, expect=400)
        check("items 非列表被拒", True)

        # ----------------------------- 不满足时:409 + 逐个列出问题键,不发回执
        bad_manifest = [
            {"cache_key": "grp-runtime", "sha256": d_rt},
            {"cache_key": "grp-ui", "sha256": "f" * 64},
            {"cache_key": "grp-missing", "sha256": "e" * 64},
        ]
        st, bad, _ = c.req("POST", "/api/group-receipts",
                           {"items": bad_manifest}, expect=409)
        check("清单不满足返回 409", st == 409, bad)
        check("失败清单含 2 个问题键", len(bad.get("failures", [])) == 2, bad)
        by_key = {f["cache_key"]: f for f in bad["failures"]}
        check("摘要不符键被标出且回显实际摘要",
              by_key["grp-ui"]["reason"] == "digest_mismatch"
              and by_key["grp-ui"]["actual_sha256"] == d_ui, by_key["grp-ui"])
        check("未命中键被标出",
              by_key["grp-missing"]["reason"] == "missing", by_key["grp-missing"])
        check("不满足时不签发回执", "group_receipt" not in bad, bad)

        # ----------------------------- 正常领用:2 键(大写摘要归一化)
        good = [
            {"cache_key": "grp-runtime", "sha256": d_rt},
            {"cache_key": "grp-ui", "sha256": d_ui.upper()},
        ]
        st, g1, _ = c.req("POST", "/api/group-receipts",
                          {"items": good}, expect=200)
        check("正常清单签发组回执", st == 200 and bool(g1.get("group_receipt")), g1)
        t1 = g1["group_receipt"]
        check("回执绑定 2 个成员且快照轮次为 1",
              g1["member_count"] == 2
              and {m["cache_key"]: m["round"] for m in g1["members"]}
              == {"grp-runtime": 1, "grp-ui": 1}, g1)

        st, v1, _ = c.req("GET", f"/api/group-receipts/{t1}")
        check("查验新回执整组有效", st == 200 and v1["valid"] is True
              and len(v1["members"]) == 2, v1)
        check("查验结果带成员下载链接",
              all(m.get("download_url", "").startswith(
                  f"/api/group-receipts/{t1}/download/") for m in v1["members"]),
              v1["members"])

        for key, digest in (("grp-runtime", d_rt), ("grp-ui", d_ui)):
            st, body, cd = c.req(
                "GET", f"/api/group-receipts/{t1}/download/{key}", expect=200)
            check(f"凭组回执逐个取包 {key} 内容摘要吻合",
                  hashlib.sha256(body).hexdigest() == digest,
                  f"sha={hashlib.sha256(body).hexdigest()}")
            check(f"下载文件名带组前缀与摘要 {key}",
                  "group-" in cd and digest[:12] in cd, cd)

        # --------------------------------------------- 回执/成员边界 404
        c.req("GET", "/api/group-receipts/does-not-exist", expect=404)
        check("未知组回执查验 404", True)
        c.req("GET", "/api/group-receipts/does-not-exist/download/grp-ui",
              expect=404)
        check("未知组回执下载 404", True)
        c.req("GET", f"/api/group-receipts/{t1}/download/grp-vendor", expect=404)
        check("非清单成员不能凭该回执取包 404", True)

        # --------------------------------------------- 8 键上限 happy path
        eight = []
        digs8 = {}
        for i in range(8):
            blob = make_zip(f"batch-{i}")
            digs8[f"batch-k{i}"] = seed(f"batch-k{i}", blob, f"w-b{i}")
            eight.append({"cache_key": f"batch-k{i}", "sha256": digs8[f"batch-k{i}"]})
        _, g8, _ = c.req("POST", "/api/group-receipts", {"items": eight}, expect=200)
        t8 = g8["group_receipt"]
        _, v8, _ = c.req("GET", f"/api/group-receipts/{t8}")
        check("8 键清单签发且整组有效", v8["valid"] is True and v8["member_count"] == 8, v8)
        for key, digest in digs8.items():
            _, body, _ = c.req("GET", f"/api/group-receipts/{t8}/download/{key}",
                               expect=200)
            check(f"8 键组逐个取包 {key}", hashlib.sha256(body).hexdigest() == digest)

        # ----------------------------- 额外造一个复验中的键,验证领用当时拦截
        d_rev = seed("grp-rev", make_zip("rev-1"), "w-rev1")
        _, rrev, _ = c.req("POST", "/api/receipts",
                           {"cache_key": "grp-rev", "worker_id": "w-rev2"}, expect=200)
        c.upload(rrev["receipt"], make_zip("rev-2-conflict"))
        c.req("POST", "/api/keys/grp-rev/reverify",
              {"token": TOKEN}, expect=200)
        st, brv, _ = c.req("POST", "/api/group-receipts",
                           {"items": [{"cache_key": "grp-runtime", "sha256": d_rt},
                                      {"cache_key": "grp-rev", "sha256": d_rev}]},
                           expect=409)
        fr = {f["cache_key"]: f for f in brv["failures"]}
        check("领用时刻成员复验中 -> 409 reason=reverifying",
              fr["grp-rev"]["reason"] == "reverifying", brv)

        # ----------------------------- 隔离任一成员 -> 整组回执作废
        _, rchaos, _ = c.req("POST", "/api/receipts",
                             {"cache_key": "grp-ui", "worker_id": "worker-chaos"},
                             expect=200)
        _, upq, _ = c.upload(rchaos["receipt"], ui_v2)
        check("冲突上传把 grp-ui 隔离", upq["state"] == "quarantined", upq)

        _, v1b, _ = c.req("GET", f"/api/group-receipts/{t1}")
        check("隔离后旧组回执查验 invalid", v1b["valid"] is False, v1b)
        ui_member = next(m for m in v1b["members"] if m["cache_key"] == "grp-ui")
        rt_member = next(m for m in v1b["members"] if m["cache_key"] == "grp-runtime")
        check("被隔离成员原因 quarantined",
              ui_member["ok"] is False and ui_member["reason"] == "quarantined",
              ui_member)
        check("未出事成员的单项状态仍正常(但整组失效)",
              rt_member["ok"] is True and rt_member["current"]["state"] == "available",
              rt_member)

        st, denied_rt, _ = c.req(
            "GET", f"/api/group-receipts/{t1}/download/grp-runtime", expect=409)
        check("整组作废后健康成员也不能凭旧回执下载",
              st == 409 and denied_rt.get("reason") == "group_void"
              and any(f["cache_key"] == "grp-ui" for f in denied_rt["failures"]),
              denied_rt)
        c.req("GET", f"/api/group-receipts/{t1}/download/grp-ui", expect=409)
        check("被隔离成员凭旧组回执下载同样 409", True)

        # 单键入口保留且行为独立
        _, body_rt, _ = c.req("GET", "/download/grp-runtime", expect=200)
        check("单键下载:健康键不受组回执作废影响,内容一致",
              hashlib.sha256(body_rt).hexdigest() == d_rt)
        c.req("GET", "/download/grp-ui", expect=409)
        check("单键下载:隔离键仍 409", True)
        _, qui, _ = c.req("GET", "/api/keys/grp-ui")
        check("单键查询:隔离状态 quarantined",
              qui["hit"] is False and qui["miss_reason"] == "quarantined", qui)
        _, v8b, _ = c.req("GET", f"/api/group-receipts/{t8}")
        check("无关的 8 键组回执不受影响仍有效", v8b["valid"] is True, v8b)
        _, body_k0, _ = c.req("GET", f"/api/group-receipts/{t8}/download/batch-k0",
                              expect=200)
        check("无关组仍可凭回执取包",
              hashlib.sha256(body_k0).hexdigest() == digs8["batch-k0"])

        # ----------------------------- 维护者复验:恢复到【原摘要】
        c.req("POST", "/api/keys/grp-ui/reverify", {"token": "wrong-token"},
              expect=403)
        check("错误维护者令牌被拒", True)
        _, rv, _ = c.req("POST", "/api/keys/grp-ui/reverify",
                         {"token": TOKEN}, expect=200)
        check("维护者开复验进入第 2 轮",
              rv["state"] == "reverifying" and rv["round"] == 2, rv)

        _, v1c, _ = c.req("GET", f"/api/group-receipts/{t1}")
        ui_m = next(m for m in v1c["members"] if m["cache_key"] == "grp-ui")
        check("复验期间旧回执查验显示 reverifying",
              v1c["valid"] is False and ui_m["reason"] == "reverifying", ui_m)
        c.req("GET", f"/api/group-receipts/{t1}/download/grp-runtime", expect=409)
        check("复验期间旧回执仍不能取健康成员包", True)

        # 两台不同工作器交【原摘要】 ui_v1 -> 第 2 轮恢复 available
        _, ra, _ = c.req("POST", "/api/receipts",
                         {"cache_key": "grp-ui", "worker_id": "w-a"}, expect=200)
        _, rb, _ = c.req("POST", "/api/receipts",
                         {"cache_key": "grp-ui", "worker_id": "w-b"}, expect=200)
        check("复验回执绑定第 2 轮", ra["round"] == 2 and rb["round"] == 2, (ra, rb))
        _, upa, _ = c.upload(ra["receipt"], ui_v1)
        check("复验首包(原摘要)暂不恢复", upa["state"] == "reverifying", upa)
        _, upb, _ = c.upload(rb["receipt"], ui_v1)
        check("第二台工作器相同原摘要 -> 恢复 available",
              upb["state"] == "available" and upb["sha256"] == d_ui, upb)

        _, qui2, _ = c.req("GET", "/api/keys/grp-ui")
        check("恢复后单键查询命中且摘要是原摘要、轮次为 2",
              qui2["hit"] is True and qui2["digest"] == d_ui and qui2["round"] == 2,
              qui2)
        _, body_ui, _ = c.req("GET", "/download/grp-ui", expect=200)
        check("单键下载恢复到原摘要内容",
              hashlib.sha256(body_ui).hexdigest() == d_ui)

        # ---- 关键断言:原摘要已恢复,旧组回执依然作废(轮次绑定)
        _, v1d, _ = c.req("GET", f"/api/group-receipts/{t1}")
        check("恢复原摘要后旧回执仍判定 invalid", v1d["valid"] is False, v1d)
        ui_old = next(m for m in v1d["members"] if m["cache_key"] == "grp-ui")
        check("旧回执成员原因=rotated(轮次已变,即使摘要回到原值)",
              ui_old["ok"] is False and ui_old["reason"] == "rotated"
              and ui_old["expected_sha256"] == ui_old["current"]["digest"] == d_ui
              and ui_old["snapshot_round"] == 1
              and ui_old["current"]["round"] == 2, ui_old)
        st, old_rt, _ = c.req(
            "GET", f"/api/group-receipts/{t1}/download/grp-runtime", expect=409)
        check("旧回执在恢复后仍不能下载其他成员",
              st == 409 and old_rt.get("reason") == "group_void", old_rt)
        c.req("GET", f"/api/group-receipts/{t1}/download/grp-ui", expect=409)
        check("旧回执在恢复后仍不能下载被复验成员", True)

        # ----------------------------- 重新领用同清单 -> 新回执可用
        _, g2, _ = c.req("POST", "/api/group-receipts", {"items": good}, expect=200)
        t2 = g2["group_receipt"]
        check("同清单重新领用得到新回执", bool(t2) and t2 != t1, g2)
        rounds = {m["cache_key"]: m["round"] for m in g2["members"]}
        check("新回执快照反映当前轮次(ui=2, runtime=1)",
              rounds == {"grp-runtime": 1, "grp-ui": 2}, rounds)
        _, v2, _ = c.req("GET", f"/api/group-receipts/{t2}")
        check("新回执整组有效", v2["valid"] is True, v2)
        _, b_rt2, _ = c.req("GET", f"/api/group-receipts/{t2}/download/grp-runtime",
                             expect=200)
        _, b_ui2, _ = c.req("GET", f"/api/group-receipts/{t2}/download/grp-ui",
                             expect=200)
        check("新回执可逐个取回 runtime 原包",
              hashlib.sha256(b_rt2).hexdigest() == d_rt)
        check("新回执可逐个取回 ui 恢复后的原摘要包",
              hashlib.sha256(b_ui2).hexdigest() == d_ui)

        # ----------------------------- 原网页包含新入口且旧入口仍在
        st, html, _ = c.req("GET", "/")
        check("原网页 200", st == 200 and isinstance(html, bytes))
        page = html.decode("utf-8")
        for marker in ("发布清单", "/api/group-receipts", "g-rows",
                       "领用组回执", "查验整组", "从上方状态表预填"):
            check(f"原网页含组功能入口: {marker}", marker in page)
        for marker in ("领回执", "交 ZIP 包", "开启复验", "/download/"):
            check(f"原网页保留单键入口: {marker}", marker in page)

        print(f"\n全部通过:{passed} 项检查")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
