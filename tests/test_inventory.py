import base64
import csv
import json
import time
from pathlib import Path

import pytest
import requests

import config
from clients.aria import AriaClient
from clients.aria.normalizer import (
    _mb_to_gb,
    build_vm_detail_view,
    extract_disks,
    find_machine_resource,
    normalize_vm_record,
)
from clients.aria.session import AriaSession
from core.inventory import InventoryStore
from tools import aria_query_tools


class _FakeResp:
    def __init__(self, status: int, data):
        self.status_code = status
        self._data = data
        self.content = b"x"
        self.text = json.dumps(data)

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _RouterHttp:
    """根據 URL 與參數回應測試資料的假 HTTP session"""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict | None]] = []

    def post(self, url, **kw):
        if url.endswith("/iaas/api/login"):
            payload = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 3600}).encode()).decode().rstrip("=")
            return _FakeResp(200, {"token": f"h.{payload}.s"})
        raise AssertionError(f"Unexpected POST: {url}")

    def get(self, url, **kw):
        params = kw.get("params")
        self.calls.append((url, params))
        return self.handler(url, params or {})


def _make_client(handler) -> tuple[AriaClient, _RouterHttp]:
    http = _RouterHttp(handler)
    session = AriaSession(base_url="https://aria", refresh_token="r", verify_ssl=True, http=http)
    return AriaClient(session=session), http


def test_list_all_machines_pagination_and_repeat_guard():
    def handler(url, params):
        if url.endswith("/iaas/api/machines"):
            skip = params.get("$skip", 0)
            if skip == 0:
                return _FakeResp(200, {"content": [{"id": "m1"}, {"id": "m2"}], "totalElements": 3})
            if skip == 2:
                return _FakeResp(200, {"content": [{"id": "m3"}], "totalElements": 3})
        return _FakeResp(200, {"content": []})

    client, _ = _make_client(handler)
    machines, truncated = client.iaas.list_all_machines_with_meta(page_size=2)
    assert [m["id"] for m in machines] == ["m1", "m2", "m3"]
    assert truncated is False

    # 伺服器回傳筆數小於 page_size 時，仍應依實際累計筆數推進 $skip
    def capped_handler(url, params):
        if url.endswith("/iaas/api/block-devices"):
            skip = params.get("$skip", 0)
            if skip == 0:
                return _FakeResp(200, {"content": [{"id": "d1"}, {"id": "d2"}], "totalElements": 3})
            if skip == 2:
                return _FakeResp(200, {"content": [{"id": "d3"}], "totalElements": 3})
        return _FakeResp(200, {"content": []})

    client_cap, _ = _make_client(capped_handler)
    disks, d_trunc = client_cap.iaas.list_all_block_devices_with_meta(page_size=500)
    assert [d["id"] for d in disks] == ["d1", "d2", "d3"]
    assert d_trunc is False

    # 重複頁防呆：API 忽略 $skip 時應立即停止
    client2, http2 = _make_client(
        lambda url, params: _FakeResp(200, {"content": [{"id": "m1"}, {"id": "m2"}], "totalElements": 999})
    )
    machines2, trunc2 = client2.iaas.list_all_machines_with_meta(page_size=2)
    assert [m["id"] for m in machines2] == ["m1", "m2"]
    assert trunc2 is False
    assert len(http2.calls) == 2


def test_extract_disks_filters_cdrom_and_detects_boot():
    raw = [
        {"name": "CD/DVD drive 1", "type": "CDROM", "capacityGb": 0},
        {"name": "vm-data-disk", "type": "HDD", "capacityGb": 500, "controllerUnitNumber": "1"},
        {"name": "vm-boot-disk", "type": "HDD", "capacityInGB": 100, "bootOrder": 1, "diskType": "SSD"},
    ]
    res = extract_disks(raw)
    assert res["disk_count"] == 2
    assert res["boot_disk_gb"] == 100
    assert res["extra_disk_gb"] == 500
    assert res["total_disk_gb"] == 600
    assert [d["name"] for d in res["extra_disks"]] == ["vm-data-disk"]

    # 無 bootOrder/boot 名稱時，fallback 取 controllerUnitNumber=0
    raw2 = [
        {"name": "disk-b", "type": "HDD", "capacityGb": 200, "controllerUnitNumber": "1"},
        {"name": "disk-a", "type": "HDD", "capacityGb": 80, "controllerUnitNumber": "0"},
    ]
    res2 = extract_disks(raw2)
    assert res2["boot_disk_gb"] == 80
    assert res2["extra_disk_gb"] == 200


def test_normalize_and_detail_view_with_day2_override():
    machine = {
        "id": "m-1",
        "name": "proj-a-ap01",
        "address": "10.0.0.10",
        "powerState": "ON",
        "projectId": "p-1",
        "deploymentId": "d-1",
        "externalId": "uuid-1",
        "customProperties": {
            "cpuCount": "8",
            "memoryGB": "32",
            "customAPOwner": "備援AP",
            "customOSOwner": "備援OS",
            "datastoreName": "vsan-ds1",
            "vcUuid": "vc-1",
        },
    }
    deployment = {
        "id": "d-1",
        "name": "proj-a-AP01",
        "status": "CREATE_SUCCESSFUL",
        "catalogItemId": "cat-1",
        "createdBy": "user1",
        "inputs": {
            "_catalogItemName": "[CIT] Ubuntu",
            "APOwner": "王小明",
            "OSOwner": "林大華",
            "APUnit": "資訊處",
            "CaseNo": "SRA001",
            "Description": "測試系統",
            "Cluster": "cl-01",
            "Datastore": "SSD",
            "NetworkSegment": "SEG_10",
            "sg": "ap",
            "OSimage": "ubuntu24",
            "IPmode": "DHCP",
            "cpuCount": 4,
            "memorySize": 16384,
        },
        "resources": [
            {
                "id": "r-1",
                "type": "Cloud.vSphere.Machine",
                "properties": {
                    "resourceId": "m-1",
                    "cpuCount": 8,
                    "memoryGB": "32",
                    "zone": "cl-01",
                    "osType": "LINUX",
                    "storage": {
                        "disks": [
                            {"name": "boot", "type": "HDD", "capacityGb": 100, "bootOrder": 1},
                            {"name": "data", "type": "HDD", "capacityGb": 300},
                        ]
                    },
                },
            }
        ],
    }

    rec = normalize_vm_record(machine, deployment=deployment, project_name="proj-a")
    assert rec["cpu_count"] == 8
    assert rec["memory_gb"] == 32
    assert rec["boot_disk_gb"] == 100
    assert rec["extra_disk_gb"] == 300
    assert rec["total_disk_gb"] == 400
    assert rec["ap_owner"] == "王小明"
    assert rec["os_owner"] == "林大華"
    assert rec["sg"] == "ap"

    view = build_vm_detail_view(rec, deployment=deployment)
    assert view["current_spec"]["cpu_count"] == 8
    assert view["custom_inputs"]["ap_owner"] == "王小明"
    assert len(view["spec_diff_notes"]) == 3  # CPU diff, RAM diff, extra disk


def test_query_vm_detail_ip_name_deployment_and_disk_fallback():
    machine_m1 = {
        "id": "m1",
        "name": "vm-alpha",
        "address": "10.1.1.10",
        "powerState": "ON",
        "projectId": "p1",
        "deploymentId": "d1",
        "customProperties": {"cpuCount": "4", "memoryGB": "16", "customAPOwner": "Alice"},
    }
    dep_d1 = {
        "id": "d1",
        "name": "dep-alpha",
        "status": "CREATE_SUCCESSFUL",
        "projectId": "p1",
        "inputs": {"APOwner": "Alice", "OSOwner": "Bob", "cpuCount": 4, "memorySize": 16384},
    }

    def handler(url, params):
        if url.endswith("/iaas/api/projects"):
            return _FakeResp(200, {"content": [{"id": "p1", "name": "proj-alpha"}]})
        if url.endswith("/iaas/api/machines"):
            flt = params.get("$filter", "")
            if "10.1.1.10" in flt or "vm-alpha" in flt:
                return _FakeResp(200, {"content": [machine_m1]})
            return _FakeResp(200, {"content": []})
        if url.endswith("/iaas/api/machines/m1"):
            return _FakeResp(200, machine_m1)
        if url.endswith("/iaas/api/machines/m1/disks"):
            return _FakeResp(200, {"content": [{"name": "boot", "type": "HDD", "capacityInGB": 120, "bootOrder": 1}]})
        if url.endswith("/deployment/api/deployments"):
            if params.get("search") == "ambig":
                return _FakeResp(200, {"content": [{"id": "d1", "name": "ambig-1"}, {"id": "d2", "name": "ambig-2"}]})
            if params.get("search") == "dep-alpha":
                return _FakeResp(200, {"content": [dep_d1]})
            return _FakeResp(200, {"content": []})
        if url.endswith("/deployment/api/deployments/d1"):
            return _FakeResp(200, dep_d1)
        if url.endswith("/deployment/api/deployments/d1/resources"):
            # 無 storage.disks，觸發單機查 /iaas/api/machines/m1/disks
            return _FakeResp(200, {"content": [{"id": "r1", "type": "Cloud.vSphere.Machine", "properties": {"resourceId": "m1"}}]})
        raise AssertionError(f"Unexpected GET {url} {params}")

    client, _ = _make_client(handler)

    by_ip = client.query_vm_detail("10.1.1.10")
    assert by_ip["found"] is True
    assert by_ip["current_spec"]["boot_disk_gb"] == 120
    assert by_ip["custom_inputs"]["os_owner"] == "Bob"

    by_name = client.query_vm_detail("vm-alpha")
    assert by_name["found"] is True
    assert by_name["current_spec"]["vm_name"] == "vm-alpha"

    by_dep = client.query_vm_detail("dep-alpha")
    assert by_dep["found"] is True
    assert by_dep["current_spec"]["deployment_name"] == "dep-alpha"

    ambig = client.query_vm_detail("ambig")
    assert ambig["found"] is False and ambig["ambiguous"] is True


def _sample_aria_client():
    projects = [{"id": "p1", "name": "proj-alpha"}, {"id": "p2", "name": "hqit-22HHTE"}]
    machines = [
        {
            "id": "m1", "name": "alpha-ap01", "address": "10.0.1.1", "powerState": "ON",
            "projectId": "p1", "deploymentId": "d1",
            "customProperties": {"cpuCount": "4", "memoryGB": "16"},
            "_links": {"disks": {"hrefs": ["/iaas/api/machines/m1/disks/bd-1"]}},
        },
        {
            "id": "m2", "name": "alpha-db01", "address": "10.0.1.2", "powerState": "OFF",
            "projectId": "p1", "deploymentId": "d2",
            "customProperties": {"cpuCount": "8", "memoryGB": "32"},
            "_links": {"disks": {"hrefs": [
                "/iaas/api/machines/m2/disks/bd-2",
                "/iaas/api/machines/m2/disks/bd-3",
                "/iaas/api/machines/m2/disks/bd-cd",
            ]}},
        },
        {
            "id": "m3", "name": "hqit-22HHTE-01", "address": "10.0.2.3", "powerState": "ON",
            "projectId": "p2", "deploymentId": None,
            "customProperties": {"cpuCount": "2", "memoryGB": "8", "customAPOwner": "王小明"},
            "_links": {"disks": {"hrefs": ["/iaas/api/machines/m3/disks/bd-4"]}},
        },
        {
            "id": "m4", "name": "hqit-GEAP-01", "address": "10.0.3.4", "powerState": "ON",
            "projectId": None, "deploymentId": None,
            "customProperties": {"cpuCount": "4", "memoryGB": "16"},
        },
    ]
    block_devices = [
        {"id": "bd-1", "name": "alpha-ap01-boot", "type": "HDD", "capacityInGB": 100, "customProperties": {"providerUniqueIdentifier": "Hard disk 1"}},
        {"id": "bd-2", "name": "alpha-db01-boot", "type": "HDD", "capacityInGB": 100, "customProperties": {"providerUniqueIdentifier": "Hard disk 1"}},
        {"id": "bd-3", "name": "alpha-db01-data", "type": "HDD", "capacityInGB": 400, "customProperties": {"providerUniqueIdentifier": "Hard disk 2"}},
        {"id": "bd-cd", "name": "CD/DVD drive 1", "type": "CDROM", "capacityInGB": 0},
        {"id": "bd-4", "name": "hhte-boot", "type": "HDD", "capacityInGB": 80, "customProperties": {"providerUniqueIdentifier": "Hard disk 1"}},
    ]
    deployments = [
        {
            "id": "d1", "name": "proj-alpha-AP01", "status": "CREATE_SUCCESSFUL", "projectId": "p1",
            "inputs": {"APOwner": "王小明", "OSOwner": "林大華", "APUnit": "一處", "Cluster": "cl-1"},
        },
        {
            "id": "d2", "name": "proj-alpha-DB01", "status": "CREATE_SUCCESSFUL", "projectId": "p1",
            "inputs": {"APOwner": "陳小美", "OSOwner": "王小明", "APUnit": "二處", "Cluster": "cl-2"},
        },
    ]

    def handler(url, params):
        if url.endswith("/iaas/api/projects"):
            return _FakeResp(200, {"content": projects})
        if url.endswith("/iaas/api/machines"):
            return _FakeResp(200, {"content": machines, "totalElements": len(machines)})
        if url.endswith("/iaas/api/block-devices"):
            return _FakeResp(200, {"content": block_devices, "totalElements": len(block_devices)})
        if url.endswith("/deployment/api/deployments"):
            assert "expand" not in params
            return _FakeResp(200, {"content": deployments, "last": True, "totalPages": 1})
        raise AssertionError(f"Unexpected bulk sync call: {url}")  # 不可逐台打 /disks!

    client, http = _make_client(handler)
    return client, http


def test_inventory_sync_ttl_summarize_search_and_export(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "exports")
    store = InventoryStore(tmp_path / "inventory.sqlite")
    client, http = _sample_aria_client()

    # 預先塞一筆非 vRA 資料，驗證 sync 只取代 source='vra'
    with store._lock:
        store._conn.execute(
            "INSERT INTO vms (machine_id, vm_name, source, power_state, cpu_count, memory_gb, total_disk_gb, disk_count) "
            "VALUES ('vrops-1', 'vc-only', 'vrops', 'ON', 2, 4, 50, 1)"
        )
        store._conn.commit()

    sync_res = store.sync_from_aria(aria=client)
    assert sync_res["vm_count"] == 5  # 4 vra + 1 vrops
    assert not any("/machines/" in url and "/disks" in url for url, _ in http.calls)

    # TTL 命中不重拉；強制刷新才重拉
    calls_before = len(http.calls)
    f1 = store.ensure_fresh(force_refresh=False, ttl_minutes=30, aria=client)
    assert f1["refreshed"] is False
    assert len(http.calls) == calls_before

    f2 = store.ensure_fresh(force_refresh=False, ttl_minutes=0, aria=client)
    assert f2["refreshed"] is True
    assert len(http.calls) > calls_before

    calls_mid = len(http.calls)
    f3 = store.ensure_fresh(force_refresh=True, ttl_minutes=30, aria=client)
    assert f3["refreshed"] is True
    assert len(http.calls) > calls_mid

    # summarize: 含開/關機、跨專案篩選、block-devices 磁碟統計、owner 跨欄位篩選、none 總計
    sum_proj = store.summarize(group_by="project", projects=["alpha", "22HHTE"])
    assert sum_proj["totals"]["vm_count"] == 3
    assert sum_proj["totals"]["powered_on"] == 2
    assert sum_proj["totals"]["powered_off"] == 1
    assert sum_proj["totals"]["total_cpu"] == 14
    assert sum_proj["totals"]["total_memory_gb"] == 56
    assert sum_proj["totals"]["total_disk_gb"] == 680
    assert sum_proj["totals"]["vms_without_disk_info"] == 0
    assert "unmatched_projects" not in sum_proj

    # 未命中專案診斷：拼字建議 + 非 vRA VM 名稱比對 + limit truncated
    sum_diag = store.summarize(group_by="project", projects=["alpha", "hqit-27HHTE", "hqit-GEAP"])
    assert sum_diag["totals"]["vm_count"] == 2
    assert set(sum_diag["unmatched_projects"]) == {"hqit-27HHTE", "hqit-GEAP"}
    assert "hqit-22HHTE" in sum_diag["project_suggestions"]["hqit-27HHTE"]
    assert sum_diag["unmanaged_name_matches"]["hqit-GEAP"]["vm_count"] == 1
    assert sum_diag["unmanaged_name_matches"]["hqit-GEAP"]["sample_vms"] == ["hqit-GEAP-01"]

    sum_trunc = store.summarize(group_by="project", limit=1)
    assert sum_trunc["truncated"] is True and len(sum_trunc["groups"]) == 1

    sum_owner = store.summarize(group_by="none", owner="王小明")
    assert sum_owner["totals"]["vm_count"] == 3
    assert sum_owner["groups"] == []

    with pytest.raises(ValueError):
        store.summarize(group_by="invalid_col")

    # search: 純查詢不得自動匯出 CSV
    search_res = store.search(projects=["alpha"], sort_by="cpu_count", descending=True, limit=1)
    assert search_res["total"] == 2
    assert search_res["returned"] == 1
    assert search_res["truncated"] is True
    assert search_res["vms"][0]["vm_name"] == "alpha-db01"
    assert not (tmp_path / "exports").exists()

    # export_csv: 顯式匯出完整筆數，並防路徑遍歷
    with pytest.raises(ValueError):
        store.export_csv(filename="../bad.csv")

    exp_res = store.export_csv(projects=["alpha"], filename="alpha_report")
    csv_path = Path(exp_res["file_path"])
    assert csv_path.exists() and csv_path.name == "alpha_report.csv"
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2
    assert {r["vm_name"] for r in rows} == {"alpha-ap01", "alpha-db01"}


def test_aria_query_tools_wrappers(tmp_path: Path, monkeypatch):
    client, _ = _sample_aria_client()
    store = InventoryStore(tmp_path / "tools_inv.sqlite")
    store.sync_from_aria(aria=client)

    monkeypatch.setattr(aria_query_tools, "get_aria_client", lambda: client)
    monkeypatch.setattr(aria_query_tools, "get_inventory_store", lambda: store)
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "exports")

    s_out = json.loads(aria_query_tools.summarize_vm_resources.invoke({"group_by": "project", "projects": ["alpha"]}))
    assert s_out["totals"]["vm_count"] == 2
    assert s_out["refreshed"] is False

    q_out = json.loads(aria_query_tools.search_vm_inventory.invoke({"owner": "陳小美"}))
    assert q_out["total"] == 1
    assert q_out["vms"][0]["vm_name"] == "alpha-db01"

    e_out = json.loads(aria_query_tools.export_vm_inventory.invoke({"owner": "王小明", "filename": "wang.csv"}))
    assert e_out["total"] == 3
    assert Path(e_out["file_path"]).exists()

    bad = aria_query_tools.summarize_vm_resources.invoke({"group_by": "bad"})
    assert bad.startswith("❌")


def test_security_and_edge_case_fixes(tmp_path: Path, monkeypatch):
    # 1. _mb_to_gb 明確依 MB 換算 + find_machine_resource 多機無匹配不誤取第一台
    assert _mb_to_gb(512) == 1
    assert _mb_to_gb(768) == 1
    assert _mb_to_gb(16384) == 16
    multi_dep = {
        "resources": [
            {"id": "r1", "type": "Cloud.vSphere.Machine", "properties": {"resourceId": "other-1"}},
            {"id": "r2", "type": "Cloud.vSphere.Machine", "properties": {"resourceId": "other-2"}},
        ]
    }
    assert find_machine_resource(multi_dep, {"id": "missing", "name": "missing"}) is None

    # 2. 單台查詢不可將原始 deployment.inputs 傳給 LLM；storage=None 不崩潰；同名多 Deployment 回報 ambiguous
    dep_secret = {
        "id": "d-sec",
        "name": "dup-dep",
        "projectId": "p1",
        "status": "CREATE_SUCCESSFUL",
        "inputs": {
            "APOwner": "Alice",
            "initPassword": "super-secret-password",
            "licenseKey": "XXXX-YYYY",
            "cpuCount": 4,
            "memorySize": 16384,
        },
    }
    m_sec = {
        "id": "m-sec",
        "name": "vm-sec",
        "address": "10.9.9.9",
        "powerState": "ON",
        "projectId": "p1",
        "deploymentId": "d-sec",
    }

    def sec_handler(url, params):
        if url.endswith("/iaas/api/projects"):
            return _FakeResp(200, {"content": [{"id": "p1", "name": "proj-sec"}]})
        if url.endswith("/iaas/api/machines"):
            flt = params.get("$filter", "")
            if "10.9.9.9" in flt:
                return _FakeResp(200, {"content": [m_sec]})
            return _FakeResp(200, {"content": []})
        if url.endswith("/iaas/api/machines/m-sec/disks"):
            return _FakeResp(200, {"content": []})
        if url.endswith("/deployment/api/deployments"):
            if params.get("search") == "dup-dep":
                return _FakeResp(200, {
                    "content": [
                        {"id": "d-sec", "name": "dup-dep", "projectId": "p1", "status": "CREATE_SUCCESSFUL"},
                        {"id": "d-sec-2", "name": "dup-dep", "projectId": "p2", "status": "CREATE_SUCCESSFUL"},
                    ]
                })
            return _FakeResp(200, {"content": []})
        if url.endswith("/deployment/api/deployments/d-sec"):
            return _FakeResp(200, dep_secret)
        if url.endswith("/deployment/api/deployments/d-sec/resources"):
            return _FakeResp(200, {"content": [{"id": "r1", "type": "Cloud.vSphere.Machine", "properties": {"resourceId": "m-sec", "storage": None}}]})
        raise AssertionError(f"Unexpected GET {url}")

    sec_client, _ = _make_client(sec_handler)
    detail = sec_client.query_vm_by_ip("10.9.9.9")
    assert detail["found"] is True
    assert "inputs" not in detail["deployment"]
    assert "super-secret-password" not in json.dumps(detail, ensure_ascii=False)
    assert detail["custom_inputs"]["ap_owner"] == "Alice"

    ambig_exact = sec_client.query_vm_detail("dup-dep")
    assert ambig_exact["found"] is False and ambig_exact["ambiguous"] is True
    assert len(ambig_exact["matches"]) == 2

    # 3. 分頁截斷偵測 (session / iaas / sync_meta status='partial')
    page_client, _ = _make_client(
        lambda url, params: _FakeResp(200, {"content": [{"id": f"x-{params.get('page', params.get('$skip', 0))}"}], "totalPages": 99, "totalElements": 99})
    )
    _, sess_trunc = page_client.session.get_all_pages_with_meta("/deployment/api/deployments", page_size=1, max_pages=2)
    assert sess_trunc is True
    _, iaas_trunc = page_client.iaas._get_all_with_meta("/iaas/api/machines", page_size=1, max_pages=2)
    assert iaas_trunc is True

    def partial_handler(url, params):
        if url.endswith("/iaas/api/projects"):
            return _FakeResp(200, {"content": [{"id": "p1", "name": "proj-1"}]})
        if url.endswith("/iaas/api/machines"):
            return _FakeResp(200, {"content": [{"id": "m1", "name": "vm-1", "projectId": "p1"}], "totalElements": 1})
        if url.endswith("/iaas/api/block-devices"):
            return _FakeResp(200, {"content": [], "totalElements": 0})
        if url.endswith("/deployment/api/deployments"):
            return _FakeResp(200, {"content": [{"id": f"d-{params.get('page', 0)}", "name": "dep", "projectId": "p1"}], "totalPages": 999, "last": False})
        raise AssertionError(f"Unexpected GET {url}")

    p_client, _ = _make_client(partial_handler)
    p_store = InventoryStore(tmp_path / "partial.sqlite")
    p_sync = p_store.sync_from_aria(aria=p_client)
    assert p_sync["status"] == "partial"
    assert "deployments" in p_sync["sync_warning"]
    assert "deployments" in p_store.summarize()["sync_warning"]

    # 4. 空同步 / 筆數驟降防呆 + force=True 覆蓋 + stale 降級
    base_client, _ = _sample_aria_client()
    guard_store = InventoryStore(tmp_path / "guard.sqlite")
    guard_store.sync_from_aria(aria=base_client)
    empty_client, _ = _make_client(lambda url, params: _FakeResp(200, {"content": [], "last": True}))
    with pytest.raises(RuntimeError):
        guard_store.sync_from_aria(aria=empty_client)
    assert guard_store.summarize(group_by="none")["totals"]["vm_count"] == 4  # 舊資料完整保留

    # ensure_fresh(force_refresh=True) 也不可繞過空同步/驟降覆蓋保護
    with pytest.raises(RuntimeError):
        guard_store.ensure_fresh(force_refresh=True, aria=empty_client)
    assert guard_store.summarize(group_by="none")["totals"]["vm_count"] == 4

    # 非強制 ensure_fresh 失敗時應降級使用舊快取
    def down_handler(url, params):
        raise requests.ConnectionError("aria down")

    down_client, _ = _make_client(down_handler)
    fresh_stale = guard_store.ensure_fresh(force_refresh=False, ttl_minutes=0, aria=down_client)
    assert fresh_stale["stale"] is True and fresh_stale["vm_count"] == 4
    with pytest.raises(requests.ConnectionError):
        guard_store.ensure_fresh(force_refresh=True, ttl_minutes=0, aria=down_client)

    # force=True 才允許覆蓋為空
    guard_store.sync_from_aria(aria=empty_client, force=True)
    assert guard_store.summarize(group_by="none")["totals"]["vm_count"] == 0

    # 5. _like 萬用字元跳脫 + search 欄位分級 + description 截斷 + audit 稽核
    like_store = InventoryStore(tmp_path / "like.sqlite")
    long_desc = "聯絡人資訊_" + ("A" * 120)
    with like_store._lock:
        like_store._conn.executemany(
            "INSERT INTO vms (machine_id, vm_name, ip, project_name, network_segment, ap_owner, description, power_state, cpu_count, memory_gb, total_disk_gb, disk_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'ON', 4, 8, 100, 1)",
            [
                ("id-1", "vm-SEG_10", "10.0.0.1", "proj-1", "SEG_10", "王小明", long_desc),
                ("id-2", "vm-SEGX10", "10.0.0.2", "proj-1", "SEGX10", "陳小美", "一般測試機"),
            ],
        )
        like_store._conn.execute(
            "INSERT INTO sync_meta (source, synced_at, synced_at_iso, duration_sec, vm_count, deployment_count, status) "
            "VALUES ('vra', ?, '2026-12-03 15:00:00', 1.0, 2, 2, 'ok')",
            (time.time(),),
        )
        like_store._conn.commit()

    # '_' 不得匹配任意字元；'%' 不得回傳全部
    assert like_store.search(keyword="SEG_10")["total"] == 1
    assert like_store.search(keyword="%")["total"] == 0

    # 欄位分級：預設不回傳 machine_id / ap_owner / description
    core_only = like_store.search(projects=["proj-1"])
    assert core_only["details_included"] is False
    for row in core_only["vms"]:
        assert "machine_id" not in row and "ap_owner" not in row and "description" not in row

    # include_details=True 才帶出且 description 截斷至 100 字
    with_det = like_store.search(projects=["proj-1"], include_details=True)
    assert with_det["details_included"] is True
    vm1 = next(v for v in with_det["vms"] if v["vm_name"] == "vm-SEG_10")
    assert vm1["ap_owner"] == "王小明"
    assert vm1["description"].endswith("…") and len(vm1["description"]) == 101

    # 稽核日誌驗證
    recorded_events: list[tuple[str, dict]] = []

    class _FakeAudit:
        def record(self, event: str, **details):
            recorded_events.append((event, details))

    monkeypatch.setattr(aria_query_tools, "get_inventory_store", lambda: like_store)
    monkeypatch.setattr(aria_query_tools, "get_audit_sink", lambda: _FakeAudit())
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "exports")

    aria_query_tools.search_vm_inventory.invoke({"projects": ["proj-1"]})
    aria_query_tools.export_vm_inventory.invoke({"projects": ["proj-1"], "filename": "audit_test"})
    assert [e[0] for e in recorded_events] == ["inventory_search", "inventory_export"]
    assert recorded_events[0][1]["details_included"] is False
    assert recorded_events[1][1]["total"] == 2
