import csv
import json
import sqlite3
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

import cli.review as review_mod
import cli.session as session_mod
import config
from clients import llm as llm_mod
from clients.aria.models import FormField, FormOption
from clients.ssh_client import SSHClient
from core.inventory import InventoryStore
from core.persistence import AppStore
from core.privacy import (
    PrivacyMasker,
    bind_thread_mask_terms,
    get_privacy_masker,
    mask_tool_output,
    wrap_tool_for_privacy,
)
from core.secrets import get_audit_sink, set_audit_sink
from subgraphs.vm_provisioning import nodes as prov_nodes
from subgraphs.vm_provisioning import reasoning as prov_reasoning
from subgraphs.vm_provisioning.state import VMIntent
from subgraphs.vm_provisioning.tool import deploy_vm_pipeline
from tools import aria_query_tools, job_tools, ticket_tools, vm_diag_tools


def _make_masker(db_path: Path | None = None) -> PrivacyMasker:
    return PrivacyMasker(
        enabled=True,
        secret="unit-test-secret-key",
        ip_cidrs=("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"),
        inventory_db_path=db_path,
    )


def _seed_inventory_db(db_path: Path) -> InventoryStore:
    store = InventoryStore(db_path)
    with store._lock:
        store._conn.executemany(
            "INSERT INTO vms (machine_id, vm_name, ip, project_id, project_name, deployment_id, deployment_name, "
            "power_state, cpu_count, memory_gb, boot_disk_gb, extra_disk_gb, total_disk_gb, disk_count, "
            "ap_owner, os_owner, db_owner, ap_unit, description, created_by, owned_by) "
            "VALUES (?, ?, ?, 'p1', 'proj-demo', ?, ?, 'ON', 4, 16, 100, 100, 200, 2, ?, ?, ?, '一處', ?, ?, ?)",
            [
                ("m1", "demo-ap01", "10.51.54.26", "d1", "proj-demo-AP01", "王小明", "林大華", "", "含分機與聯絡人秘密備註", "f3235794", "f3235794"),
                ("m2", "demo-db01", "10.51.54.27", "d2", "proj-demo-DB01", "陳小美 / 王小明", "林大華", "張三", "另一段機密描述", "YZHFC1590", "YZHFC1590"),
            ],
        )
        store._conn.execute(
            "INSERT INTO sync_meta (source, synced_at, synced_at_iso, duration_sec, vm_count, deployment_count, status) "
            "VALUES ('vra', 9999999999.0, '2099-01-01 00:00:00', 1.0, 2, 2, 'ok')"
        )
        store._conn.commit()
    return store


def test_fail_fast_config_and_overlap():
    with pytest.raises(ValueError, match="PRIVACY_MASK_SECRET"):
        PrivacyMasker(enabled=True, secret="")
    with pytest.raises(ValueError, match="240.0.0.0/4"):
        PrivacyMasker(enabled=True, secret="sec", ip_cidrs=("240.0.0.0/8",))


def test_ipv4_bijection_preserves_last_octet_and_ignores_non_private():
    m = _make_masker()
    for orig in ("10.51.54.26", "172.20.1.1", "192.168.100.254"):
        masked = m.mask_ip(orig)
        assert masked != orig
        first = int(masked.split(".")[0])
        assert 240 <= first <= 254
        assert masked.split(".")[3] == orig.split(".")[3]
        assert m.mask_ip(masked) == masked  # 冪等
        assert m.unmask_ip(masked) == orig

    # 保留 /25 子網結構與第 4 段順序
    gw_m = m.mask_ip("10.51.54.1")
    h1_m = m.mask_ip("10.51.54.129")
    assert gw_m.rsplit(".", 1)[0] == h1_m.rsplit(".", 1)[0]
    assert gw_m.endswith(".1") and h1_m.endswith(".129")

    # 不可觸碰 loopback / netmask / 公網 / 版本號
    text = "gw=10.51.54.1 netmask=255.255.255.0 lo=127.0.0.1 any=0.0.0.0 dns=8.8.8.8 pkg-10.0.0.1 v6=::ffff:10.51.54.26"
    masked_text = m.mask_ips_in_text(text)
    assert "10.51.54.1" not in masked_text
    assert "255.255.255.0" in masked_text
    assert "127.0.0.1" in masked_text
    assert "0.0.0.0" in masked_text
    assert "8.8.8.8" in masked_text
    assert "pkg-10.0.0.1" in masked_text
    assert f"::ffff:{m.mask_ip('10.51.54.26')}" in masked_text
    assert m.unmask_ips_in_text(masked_text) == text


def test_name_bijection_delimiterless_and_stray_marker(tmp_path: Path):
    db_path = tmp_path / "inv.sqlite"
    _seed_inventory_db(db_path)
    m = _make_masker(db_path)

    # 常用繁體字雙射 -> 仍在標準 CJK 範圍且可逆
    masked = m.mask_name("王小明")
    assert masked.startswith("‹") and masked.endswith("›")
    inner = masked[1:-1]
    assert all("\u4e00" <= ch <= "\u9fff" for ch in inner)
    assert m.mask_name(masked) == masked
    assert m.unmask_name_value(masked) == "王小明"

    # 單字姓氏 / 部分比對也能對得上
    surname_masked = m.mask_name("王")
    assert surname_masked[1:-1] == inner[0]
    assert m.unmask_name_value(surname_masked) == "王"

    # 罕見字 (不在 Big5 L1) 與工號與多人分隔
    rare = "䶮測試"
    assert m.unmask_name_value(m.mask_name(rare)) == rare
    emp_masked = m.mask_name("f3235794")
    assert emp_masked != "f3235794"
    assert m.unmask_name_value(emp_masked) == "f3235794"
    multi = m.mask_name("陳小美 / 王小明")
    assert " / " in multi and m.unmask_name_value(multi) == "陳小美 / 王小明"

    # LLM 拿掉定界符時靠反查表還原；未遮罩的新人名不可誤轉成亂碼；殘留孤立定界符加 ⚠ 標記
    assert m.unmask_name_value("王大同") == "王大同"
    assert m.unmask_name_value(m.mask_name("王大同")) == "王大同"
    assert m.unmask_name_value(inner) == "王小明"  # 已知人名無定界符假名仍可還原

    bare_reply = f"負責人為 {inner} 先生，另外有個異常殘留 ‹未知假名"
    restored = m.unmask_text(bare_reply)
    assert "王小明 先生" in restored
    assert "⚠‹未知假名" in restored


def test_ssh_fail_closed_gate(tmp_path: Path, monkeypatch):
    masker = _make_masker(tmp_path / "inv.sqlite")
    monkeypatch.setattr("core.privacy.get_privacy_masker", lambda: masker)

    audit_events: list[tuple[str, dict]] = []

    class _FakeAudit:
        def record(self, event: str, **details):
            audit_events.append((event, details))

    orig_audit = get_audit_sink()
    set_audit_sink(_FakeAudit())
    try:
        ssh = SSHClient(key_path=tmp_path / "missing_key")
        masked_ip = masker.mask_ip("10.51.54.26")

        c1, _, err1 = ssh._connect(masked_ip)
        assert c1 is None and "安全攔截" in err1

        c2, _, err2 = ssh._connect("8.8.8.8")
        assert c2 is None and "安全攔截" in err2

        # 合法內網 IP 應通過門檻 (進到找不到私鑰檢查)
        c3, _, err3 = ssh._connect("10.51.54.26")
        assert c3 is None and "找不到 SSH 私鑰" in err3

        # PAM 改密碼與 wait_port_ready 也必須受同一道攔截防線保護
        pam_code, pam_err = ssh._handle_pam_expired_password(masked_ip, "user1", "old", "new")
        assert pam_code == SSHClient.ERR_CONFIG and "安全攔截" in pam_err
        assert ssh.wait_port_ready(masked_ip, initial_delay=0.0, timeout=0.1) is False

        assert [e[0] for e in audit_events] == [
            "ssh_ip_blocked",
            "ssh_ip_blocked",
            "ssh_ip_blocked",
            "ssh_ip_blocked",
        ]
    finally:
        set_audit_sink(orig_audit)


def test_tool_wrapper_masks_outputs_and_unmasks_inputs(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "inv.sqlite"
    store = _seed_inventory_db(db_path)
    masker = _make_masker(db_path)
    monkeypatch.setattr("core.privacy.get_privacy_masker", lambda: masker)
    monkeypatch.setattr(aria_query_tools, "get_inventory_store", lambda: store)
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "exports")

    # 1. search_vm_inventory: 省略 description、遮罩 IP/owner、支援無定界符 owner 參數與 ‹› keyword
    wrapped_search = wrap_tool_for_privacy(aria_query_tools.search_vm_inventory)
    bare_owner = masker.mask_name_bare("王小明")
    res_search = json.loads(wrapped_search.invoke({"owner": bare_owner, "include_details": True}))
    assert res_search["total"] == 2
    dumped_search = json.dumps(res_search, ensure_ascii=False)
    assert "王小明" not in dumped_search and "10.51.54.26" not in dumped_search
    assert "含分機與聯絡人秘密備註" not in dumped_search
    assert all("description" not in v for v in res_search["vms"])

    # keyword 用 ‹...› 內文可反查，一般關鍵字 ap01 不被亂轉
    res_kw = json.loads(wrapped_search.invoke({"keyword": masker.mask_name("王小明")}))
    assert res_kw["total"] == 2
    res_kw2 = json.loads(wrapped_search.invoke({"keyword": "ap01"}))
    assert res_kw2["total"] == 1

    # 2. summarize_vm_resources(group_by="ap_owner"): groups[].key 遮罩
    wrapped_sum = wrap_tool_for_privacy(aria_query_tools.summarize_vm_resources)
    res_sum = json.loads(wrapped_sum.invoke({"group_by": "ap_owner"}))
    sum_text = json.dumps(res_sum, ensure_ascii=False)
    assert "王小明" not in sum_text and "陳小美" not in sum_text

    # 3. query_vm_detail: 遮罩 IP / owner / created_by，並省略 description
    fake_aria = SimpleNamespace(
        query_vm_detail=lambda target: {
            "found": True,
            "ip": "10.51.54.26",
            "machine": {"name": "demo-ap01", "address": "10.51.54.26"},
            "current_spec": {"vm_name": "demo-ap01", "ip": "10.51.54.26"},
            "custom_inputs": {"ap_owner": "王小明", "os_owner": "林大華", "description": "不能外洩的備註"},
            "deployment": {"name": "proj-demo-AP01", "created_by": "f3235794"},
        }
    )
    monkeypatch.setattr(aria_query_tools, "get_aria_client", lambda: fake_aria)
    wrapped_detail = wrap_tool_for_privacy(aria_query_tools.query_vm_detail)
    res_detail = json.loads(wrapped_detail.invoke({"target": masker.mask_ip("10.51.54.26")}))
    detail_str = json.dumps(res_detail, ensure_ascii=False)
    assert "10.51.54.26" not in detail_str
    assert "王小明" not in detail_str and "林大華" not in detail_str and "f3235794" not in detail_str
    assert "不能外洩的備註" not in detail_str

    # 4. export_vm_inventory: 本機 CSV 必須寫入真值
    wrapped_export = wrap_tool_for_privacy(aria_query_tools.export_vm_inventory)
    res_exp = json.loads(wrapped_export.invoke({"owner": bare_owner, "filename": "real_export"}))
    with open(res_exp["file_path"], "r", encoding="utf-8-sig", newline="") as f:
        csv_rows = list(csv.DictReader(f))
    assert csv_rows[0]["ip"] == "10.51.54.26"
    assert csv_rows[0]["ap_owner"] == "王小明"
    assert csv_rows[0]["description"] == "含分機與聯絡人秘密備註"

    # 5. vm_diag_tools: 入口反解 IP 與 target_host；出口僅遮內網 IP、不動帳號、遮罩與網域
    seen_calls: list[tuple[str, dict | None]] = []
    monkeypatch.setattr(
        vm_diag_tools,
        "_run_diag_script",
        lambda ip, script, **kw: (
            seen_calls.append((ip, kw.get("env")))
            or (0, f"=== [SECTION:IFACE_AND_ROUTE] ===\nuser=cwchen ip={ip} mask=255.255.255.0 gw=10.51.54.1", "", "")
        ),
    )
    wrapped_diag = wrap_tool_for_privacy(vm_diag_tools.diagnose_vm_network)
    diag_out = wrapped_diag.invoke({
        "ip": masker.mask_ip("10.51.54.26"),
        "target_host": masker.mask_ip("10.51.54.99"),
    })
    assert seen_calls[0][0] == "10.51.54.26"
    assert seen_calls[0][1]["TARGET_HOST"] == "10.51.54.99"
    diag_domain = wrapped_diag.invoke({
        "ip": masker.mask_ip("10.51.54.26"),
        "target_host": "www.google.com",
    })
    assert seen_calls[1][1]["TARGET_HOST"] == "www.google.com"
    assert "10.51.54.26" not in diag_out and "10.51.54.1" not in diag_out
    assert "cwchen" in diag_out and "255.255.255.0" in diag_out

    # 6. ticket_tools: content 遮罩、artifact 保留真值，並將工單人名寫入對話詞表持久化
    app_store = AppStore(tmp_path / "ticket_app.sqlite")
    monkeypatch.setattr("core.persistence.get_app_store", lambda: app_store)
    monkeypatch.setattr(ticket_tools, "list_ticket_files", lambda: [tmp_path / "t1.txt"])
    (tmp_path / "t1.txt").write_text("dummy", encoding="utf-8")
    monkeypatch.setattr(
        ticket_tools,
        "parse_ticket_file",
        lambda p: SimpleNamespace(
            ticket_type="CREATE_VM",
            model_dump=lambda exclude=None: {
                "ticket_id": "REQ1",
                "applicant": "吳小華 (A123)",
                "department": "資訊部",
                "ticket_type": "CREATE_VM",
                "summary": "申請人吳小華需要 10.51.54.99",
                "approval_notes": "",
                "action_items": [{"ap_owner": "吳小華", "description": "替吳小華開機 IP 10.51.54.99"}],
            },
            action_items=[{"ap_owner": "吳小華", "description": "替吳小華開機 IP 10.51.54.99"}],
        ),
    )
    wrapped_ticket = wrap_tool_for_privacy(ticket_tools.scan_and_parse_tickets)
    with bind_thread_mask_terms([], thread_id="t-ticket"):
        t_msg = wrapped_ticket.func(filename=None)
        assert isinstance(t_msg, tuple) and len(t_msg) == 2
        t_content, t_artifact = t_msg
        assert "吳小華" not in t_content and "10.51.54.99" not in t_content
        assert t_artifact["tickets"][0]["applicant"] == "吳小華 (A123)"
        # 工單抽出的新人名已自動寫入目前 thread 詞表與對話上下文
        assert "吳小華" in app_store.get_mask_terms("t-ticket")
        assert "吳小華" in masker.unmask_text(masker.mask_name_bare("吳小華"))
        assert masker.detect_candidates("幫我查 吳小華 的機器")  # 下一句輸入也能偵測到

    # 7. track_vm_jobs: 遮罩 IP
    monkeypatch.setattr(job_tools, "list_jobs", lambda: [SimpleNamespace(stage="running", summary=lambda: {"job_id": "j1", "ip": "10.51.54.26"})])
    wrapped_jobs = wrap_tool_for_privacy(job_tools.track_vm_jobs)
    jobs_out = wrapped_jobs.invoke({})
    assert "10.51.54.26" not in jobs_out and masker.mask_ip("10.51.54.26") in jobs_out


def test_cli_input_confirmation_and_thread_terms_persistence(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "inv.sqlite"
    _seed_inventory_db(db_path)
    masker = _make_masker(db_path)
    monkeypatch.setattr("core.privacy.get_privacy_masker", lambda: masker)
    monkeypatch.setattr("cli.session.get_privacy_masker", lambda: masker)
    monkeypatch.setattr("cli.render.get_privacy_masker", lambda: masker)

    answers: deque[str] = deque()
    monkeypatch.setattr(session_mod.Prompt, "ask", staticmethod(lambda *a, **kw: answers.popleft() if answers else ""))

    # 1. 取消 (-1) + 補遮 (+新人名) + 行內 (@特定詞@)
    answers.extend(["-1", "+張無忌", ""])
    res = session_mod.confirm_and_mask_input("幫我查 10.51.54.26 的 王小明、張無忌 與 @秘語@")
    assert res is not None
    masked_text, new_terms = res
    assert "10.51.54.26" in masked_text  # -1 取消了 IP 遮罩
    assert "王小明" not in masked_text
    assert "張無忌" not in masked_text
    assert "秘語" not in masked_text and "@秘語@" not in masked_text
    assert set(new_terms) == {"張無忌", "秘語"}

    # 2. c 取消送出
    answers.extend(["c"])
    assert session_mod.confirm_and_mask_input("查 10.51.54.26") is None

    # 3. 無敏感詞不打擾使用者直接送出
    assert session_mod.confirm_and_mask_input("列出所有專案統計") == ("列出所有專案統計", [])

    # 4. AppStore 持久化 thread_mask_terms + run_turn 顯示層還原
    app_store = AppStore(tmp_path / "app.sqlite")
    monkeypatch.setattr(session_mod, "get_app_store", lambda: app_store)
    app_store.add_mask_terms("t-1", ["張無忌"])
    assert app_store.get_mask_terms("t-1") == ["張無忌"]

    class _FakeAgent:
        def get_state(self, cfg):
            return SimpleNamespace(interrupts=())

        def stream(self, payload, config=None, stream_mode=None, subgraphs=None):
            # 送入 LangGraph State 的 HumanMessage 必須已遮罩，且 AppStore session title 保持原文
            human = payload["messages"][0].content
            assert "10.51.54.26" not in human and "王小明" not in human and "張無忌" not in human
            yield (), "updates", {
                "model": {
                    "messages": [
                        AIMessage(content=f"已查詢 {masker.mask_ip('10.51.54.26')}，負責人 {masker.mask_name('王小明')} 與 {masker.mask_name('張無忌')}。")
                    ]
                }
            }

    answers.extend([""])  # confirm_and_mask_input 按 Enter 確認
    display = session_mod.run_turn(_FakeAgent(), "t-1", "幫我查 10.51.54.26 王小明 和 張無忌")
    assert "10.51.54.26" in display and "王小明" in display and "張無忌" in display
    assert app_store.get_session("t-1")["title"].startswith("幫我查 10.51.54.26")


def test_end_to_end_zero_leak_to_gemini_including_provisioning(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "inv.sqlite"
    _seed_inventory_db(db_path)
    masker = _make_masker(db_path)
    monkeypatch.setattr(config, "PRIVACY_MASK_ENABLED", True)
    monkeypatch.setattr(config, "PRIVACY_MASK_SECRET", "unit-test-secret-key")
    monkeypatch.setattr("core.privacy.get_privacy_masker", lambda: masker)
    monkeypatch.setattr("clients.llm.get_privacy_masker", lambda: masker)
    monkeypatch.setattr("subgraphs.vm_provisioning.nodes.get_privacy_masker", lambda: masker)
    llm_mod.get_llm.cache_clear()

    # 攔截 MaskingChatGoogleGenerativeAI 真正要送出去的 messages，檢查零外洩且 AIMessage 不變
    sent_batches: list[list] = []

    class _SpyMaskingLLM(llm_mod.MaskingChatGoogleGenerativeAI):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            masked_msgs = self._mask_messages(messages)
            sent_batches.append(masked_msgs)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    spy_llm = _SpyMaskingLLM(model="gemini-test", google_api_key="test-key")
    orig_ai = AIMessage(content="previous ai", additional_kwargs={"thought_signature": "sig-123"})
    spy_llm.invoke([
        SystemMessage(content="範例 IP 10.51.8.239，負責人 王小明"),
        orig_ai,
        HumanMessage(content="查 10.51.54.26"),
        ToolMessage(content="HTTP 500: 10.51.54.26 f3235794", tool_call_id="tc1"),
    ])
    assert len(sent_batches) == 1
    sent = sent_batches[0]
    assert sent[1] is orig_ai  # AIMessage 與 thought_signature 原封不動
    non_ai_dump = "\n".join(str(m.content) for m in sent if not isinstance(m, AIMessage))
    assert "10.51.8.239" not in non_ai_dump
    assert "10.51.54.26" not in non_ai_dump
    assert "王小明" not in non_ai_dump
    assert "f3235794" not in non_ai_dump

    # 測試 vm_provisioning：intent 保持遮罩態、choose() 不含敏感欄位、審核殘留攔截、submit 收真值
    masked_ip = masker.mask_ip("10.51.54.88")
    masked_owner = masker.mask_name("王小明")
    monkeypatch.setattr(prov_nodes, "get_vm_policy", lambda: SimpleNamespace(
        exclude_os_options=(), default_sg="ap", default_ip_mode="DHCP", default_storage_type="SSD",
        field_defaults={}, network_segment_for=lambda p: "SEG_10",
        clean_function=lambda f: f or "AP", name_prefix=lambda p, f: f"{p}-{f}",
        deployment_name=lambda p, f, s: f"{p}-{f}{s:02d}",
    ))
    submitted_payloads: list[dict] = []
    fake_aria = SimpleNamespace(
        iaas=SimpleNamespace(
            find_projects=lambda q: [{"id": "p1", "name": "proj-demo"}],
            get_images=lambda: {},
            find_machines_by_ip=lambda ip: [],
        ),
        catalog=SimpleNamespace(
            list_items=lambda pid: [SimpleNamespace(id="tpl-1", name="Ubuntu", description="Ubuntu")],
            get_version=lambda tid: SimpleNamespace(version="1.0", form_id="f1"),
            submit_request=lambda tid, pid, name, ver, inputs, reason="": (
                submitted_payloads.append({"name": name, "inputs": inputs, "reason": reason})
                or SimpleNamespace(deployment_id="dep-new", deployment_name=name)
            ),
        ),
        forms=SimpleNamespace(fields_for=lambda ver: [
            FormField(id="cpuCount", label="CPU", data_type="integer", required=True, default=4),
            FormField(id="memorySize", label="RAM", data_type="integer", required=True, default=8192),
            FormField(id="IPmode", label="IPMode", data_type="string", required=True, default="DHCP",
                      options=[FormOption(value="DHCP", label="DHCP"), FormOption(value="Manual", label="Manual")]),
            FormField(id="address", label="IP", data_type="string", required=False, default=""),
            FormField(id="APOwner", label="APOwner", data_type="string", required=True, default=""),
            FormField(id="Description", label="Desc", data_type="string", required=False, default=""),
        ]),
        deployments=SimpleNamespace(next_serial=lambda pid, prefix: 1),
    )
    monkeypatch.setattr(prov_nodes, "get_aria_client", lambda: fake_aria)

    # _context() 不得包含 ap_owner / static_ip / description
    state_in = {
        "messages": [HumanMessage(content=f"開 proj-demo Ubuntu 4C8G IP {masked_ip} 負責人 {masked_owner} 用途 測試系統")],
        "intent": {
            "project": "proj-demo",
            "os_family": "Ubuntu",
            "cpu": 4,
            "memory_gb": 8,
            "static_ip": masked_ip,
            "ap_owner": masked_owner,
            "description": f"幫 {masked_owner} 開在 {masked_ip}",
        },
        "project": {"id": "p1", "name": "proj-demo"},
        "template": {"id": "tpl-1", "name": "Ubuntu", "version": "1.0"},
        "fields": [f.model_dump() for f in fake_aria.forms.fields_for(None)],
    }
    ctx = prov_nodes._context(state_in)
    assert masked_ip not in ctx and masked_owner not in ctx and "10.51.54.88" not in ctx and "王小明" not in ctx

    # resolve_fields 還原真值給審核與送出；未被遮罩的新人名應原樣保留不可變成亂碼
    resolved = prov_nodes.resolve_fields(state_in)
    assert resolved["values"]["address"] == "10.51.54.88"
    assert resolved["values"]["APOwner"] == "王小明"
    assert resolved["values"]["Description"] == "幫 王小明 開在 10.51.54.88"

    resolved_new = prov_nodes.resolve_fields({
        **state_in,
        "intent": {**state_in["intent"], "ap_owner": "王大同"},
    })
    assert resolved_new["values"]["APOwner"] == "王大同"

    # validate 若偵測到遮罩殘留 (例如使用者 E 誤填 240.x 或 ‹›) 應阻擋
    bad_val_res = prov_nodes.validate({**state_in, "values": {**resolved["values"], "APOwner": masked_owner}})
    assert any("遮罩殘留" in e for e in bad_val_res["errors"])

    # 送出給 Aria 必須是真值
    prov_nodes.submit_request({**state_in, "values": resolved["values"], "sources": resolved["sources"]})
    assert submitted_payloads[0]["inputs"]["address"] == "10.51.54.88"
    assert submitted_payloads[0]["inputs"]["APOwner"] == "王小明"

    # deploy_vm_pipeline 出口回給 Supervisor 必須已遮罩 (且不應把明文傳回 Gemini)
    monkeypatch.setattr(
        "subgraphs.vm_provisioning.tool.run_vm_pipeline",
        lambda req, session_id=None, tool_call_id=None: SimpleNamespace(
            status="submitted",
            data={"execution_result": {"deployment_id": "d1"}},
            message="已送出\n- IP [address]: 10.51.54.88\n- AP負責人 [APOwner]: 王小明",
            to_tool_output=lambda: ("已送出\n- IP [address]: 10.51.54.88\n- AP負責人 [APOwner]: 王小明", {"ok": True}),
        ),
    )
    wrapped_deploy = wrap_tool_for_privacy(deploy_vm_pipeline)
    dep_out, _ = wrapped_deploy.func(requirement_description="demo", track=False)
    assert "10.51.54.88" not in dep_out and "王小明" not in dep_out
    assert masked_ip in dep_out and masked_owner in dep_out

    # 確保 parse_intent 呼叫 get_llm().with_structured_output(VMIntent) 在 MaskingChatGoogleGenerativeAI 下也正常相容
    assert hasattr(spy_llm.with_structured_output(VMIntent), "invoke")
