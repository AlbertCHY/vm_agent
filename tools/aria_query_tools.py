"""Aria Automation 唯讀查詢與本機資產統計工具"""
import ipaddress
import json
from typing import Any, Optional

import requests
from langchain_core.tools import tool

from clients.aria import get_aria_client
from core.inventory import get_inventory_store
from core.secrets import get_audit_sink


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


def _attach_freshness(res: dict[str, Any], freshness: dict[str, Any]) -> None:
    res["refreshed"] = freshness.get("refreshed", False)
    if freshness.get("stale"):
        res["stale"] = True
        msg = f"Aria 同步失敗，暫時使用既有快取資料 ({freshness.get('sync_error')})"
        res["sync_warning"] = f"{res['sync_warning']}；{msg}" if res.get("sync_warning") else msg


def _compact_filters(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v not in (None, "", [], False)}


def _http_error_text(e: requests.RequestException) -> str:
    resp = getattr(e, "response", None)
    if resp is not None:
        return f"HTTP {resp.status_code}: {resp.text[:300]}"
    return str(e)


@tool
def query_vm_by_ip(ip: str) -> str:
    """查詢指定 IP 虛擬機的規格 (CPU/記憶體/電源狀態)、所在專案，以及所屬 Deployment 的所有關聯資源 (Disks、Networks、Security Groups)。
    參數 ip: 虛擬機的 IPv4/IPv6 位址，例如 10.1.2.3。"""
    try:
        ipaddress.ip_address(ip.strip())
    except ValueError:
        return f"❌ '{ip}' 不是有效的 IP 位址格式。"

    try:
        result = get_aria_client().query_vm_by_ip(ip)
    except requests.RequestException as e:
        return f"❌ 查詢 Aria Automation 失敗：{_http_error_text(e)}"
    except Exception as e:
        return f"❌ 查詢 IP {ip} 時發生錯誤：{type(e).__name__}: {e}"

    if not result.get("found"):
        return f"查無資料：Aria Automation 中找不到 IP 為 {ip} 的虛擬機 (可能不是由 Aria 管理，或 IP 有誤)。"
    return _dump(result)


@tool
def list_project_deployments(project_name: str) -> str:
    """查詢指定專案名稱 (或專案 ID) 下目前所有的 Deployments 清單，包含名稱、運行狀態、建立者、建立時間與其中的機器 (名稱/IP/規格/電源狀態)。
    參數 project_name: Aria 專案名稱，例如 proj-demo；支援部分名稱模糊比對。"""
    try:
        deployments = get_aria_client().list_deployments_by_project(project_name)
    except ValueError as e:
        return f"❌ {e}。可請使用者確認專案名稱。"
    except requests.RequestException as e:
        return f"❌ 查詢 Aria Automation 失敗：{_http_error_text(e)}"
    except Exception as e:
        return f"❌ 查詢專案 {project_name} 的 Deployments 時發生錯誤：{type(e).__name__}: {e}"

    if not deployments:
        return f"專案 '{project_name}' 目前沒有任何 Deployment。"

    status_count: dict[str, int] = {}
    for d in deployments:
        status_count[d.get("status") or "UNKNOWN"] = status_count.get(d.get("status") or "UNKNOWN", 0) + 1

    return _dump({
        "project_name": deployments[0].get("project_name"),
        "project_id": deployments[0].get("project_id"),
        "total": len(deployments),
        "status_summary": status_count,
        "deployments": [
            {k: v for k, v in d.items() if k not in ("project_id", "project_name")}
            for d in deployments
        ],
    })


@tool
def query_vm_detail(target: str) -> str:
    """即時向 Aria Automation 查詢單台虛擬機的完整規格與客製化表單參數 (支援 IP、VM 名稱或 Deployment 名稱)。
    回傳現況硬體規格 (CPU/記憶體/開機碟與額外資料碟/OS/Cluster/Datastore/SG/網路段) 與建機客製化參數 (APOwner/OSOwner/APUnit/DBOwner/CaseNo/Description)。
    參數 target: 虛擬機的 IPv4/IPv6 位址、VM 名稱或 Deployment 名稱。"""
    if not target or not target.strip():
        return "❌ 請提供虛擬機的 IP、VM 名稱或 Deployment 名稱。"
    try:
        result = get_aria_client().query_vm_detail(target)
    except requests.RequestException as e:
        return f"❌ 查詢 Aria Automation 失敗：{_http_error_text(e)}"
    except Exception as e:
        return f"❌ 查詢虛擬機 '{target}' 時發生錯誤：{type(e).__name__}: {e}"

    if not result.get("found"):
        if result.get("ambiguous"):
            return _dump(result)
        return result.get("message") or f"查無資料：找不到 '{target}' 對應的虛擬機。"
    return _dump(result)


@tool
def summarize_vm_resources(
    group_by: str = "project",
    projects: Optional[list[str]] = None,
    owner: Optional[str] = None,
    ap_owner: Optional[str] = None,
    os_owner: Optional[str] = None,
    db_owner: Optional[str] = None,
    ap_unit: Optional[str] = None,
    power_state: Optional[str] = None,
    os_type: Optional[str] = None,
    cluster: Optional[str] = None,
    datastore: Optional[str] = None,
    keyword: Optional[str] = None,
    limit: int = 30,
    force_refresh: bool = False,
) -> str:
    """統計本機資產快取中的 VM 數量與資源總量 (vCPU、記憶體 GB、磁碟 GB，含開機與關機台數)；快取過期或尚未建立時會自動向 Aria 同步。
    若指定 projects 有未命中項目，工具會直接回傳 unmatched_projects、project_suggestions (拼字建議) 與 unmanaged_name_matches (非 vRA 專案但 VM 名稱相符的線索)，請優先依提示用 search_vm_inventory 或修正專案名稱，不要不帶條件查詢全部專案清單。
    參數 group_by: 分組維度，可選 project / ap_owner / os_owner / db_owner / ap_unit / os_type / os_image / cluster / datastore / power_state / none (預設 project)。
    參數 projects: 專案名稱清單 (支援部分比對，例如 ["proj-a", "proj-b"])。
    參數 owner: 不分 AP/OS/DB 的負責人姓名關鍵字 (同時比對 ap_owner、os_owner、db_owner)。
    參數 ap_owner / os_owner / db_owner / ap_unit: 依特定負責人或單位關鍵字篩選。
    參數 power_state: 篩選電源狀態 ("ON" 或 "OFF")；不填則同時統計並各自列出開/關機數量。
    參數 os_type / cluster / datastore / keyword: 其他篩選關鍵字。
    參數 limit: 分組結果回傳上限 (預設 30，上限 100)。
    參數 force_refresh: 設為 True 時強制向 Aria 重新同步最新資料。"""
    store = get_inventory_store()
    try:
        freshness = store.ensure_fresh(force_refresh=force_refresh)
        res = store.summarize(
            group_by=group_by,
            projects=projects,
            owner=owner,
            ap_owner=ap_owner,
            os_owner=os_owner,
            db_owner=db_owner,
            ap_unit=ap_unit,
            power_state=power_state,
            os_type=os_type,
            cluster=cluster,
            datastore=datastore,
            keyword=keyword,
            limit=limit,
        )
        _attach_freshness(res, freshness)
        return _dump(res)
    except ValueError as e:
        return f"❌ {e}"
    except requests.RequestException as e:
        return f"❌ 同步 Aria 資產失敗：{_http_error_text(e)}"
    except Exception as e:
        return f"❌ 統計 VM 資源時發生錯誤：{type(e).__name__}: {e}"


@tool
def search_vm_inventory(
    projects: Optional[list[str]] = None,
    owner: Optional[str] = None,
    ap_owner: Optional[str] = None,
    os_owner: Optional[str] = None,
    db_owner: Optional[str] = None,
    ap_unit: Optional[str] = None,
    power_state: Optional[str] = None,
    os_type: Optional[str] = None,
    cluster: Optional[str] = None,
    datastore: Optional[str] = None,
    keyword: Optional[str] = None,
    min_cpu: Optional[int] = None,
    min_memory_gb: Optional[int] = None,
    min_disk_gb: Optional[int] = None,
    sort_by: str = "vm_name",
    descending: bool = False,
    limit: int = 30,
    include_details: bool = False,
    force_refresh: bool = False,
) -> str:
    """從本機資產快取依多條件搜尋 VM 清單 (純查詢、不匯出檔案)；回傳總筆數、資源小計與最多 limit 筆明細。
    預設只回傳核心規格欄位 (名稱/IP/專案/規格/電源)；僅在查詢條件包含負責人/單位/關鍵字或指定 include_details=True 時，才帶出負責人與描述 (description 截斷至 100 字)。
    參數 projects / owner / ap_owner / os_owner / db_owner / ap_unit / power_state / os_type / cluster / datastore / keyword: 篩選條件 (皆支援部分比對)。
    參數 min_cpu / min_memory_gb / min_disk_gb: 規格下限篩選。
    參數 sort_by: 排序欄位 (vm_name / cpu_count / memory_gb / total_disk_gb / project_name / created_at / ip)。
    參數 descending: 是否降冪排序 (預設 False)。
    參數 limit: 回傳明細筆數上限 (預設 30，上限 100)。
    參數 include_details: 是否額外帶出負責人、單位、單號與截斷後描述 (預設 False)。
    參數 force_refresh: 設為 True 時強制向 Aria 重新同步最新資料。"""
    store = get_inventory_store()
    try:
        freshness = store.ensure_fresh(force_refresh=force_refresh)
        res = store.search(
            projects=projects,
            owner=owner,
            ap_owner=ap_owner,
            os_owner=os_owner,
            db_owner=db_owner,
            ap_unit=ap_unit,
            power_state=power_state,
            os_type=os_type,
            cluster=cluster,
            datastore=datastore,
            keyword=keyword,
            min_cpu=min_cpu,
            min_memory_gb=min_memory_gb,
            min_disk_gb=min_disk_gb,
            sort_by=sort_by,
            descending=descending,
            limit=limit,
            include_details=include_details,
        )
        _attach_freshness(res, freshness)
        get_audit_sink().record(
            "inventory_search",
            filters=_compact_filters(
                projects=projects,
                owner=owner,
                ap_owner=ap_owner,
                os_owner=os_owner,
                db_owner=db_owner,
                ap_unit=ap_unit,
                power_state=power_state,
                os_type=os_type,
                cluster=cluster,
                datastore=datastore,
                keyword=keyword,
                min_cpu=min_cpu,
                min_memory_gb=min_memory_gb,
                min_disk_gb=min_disk_gb,
            ),
            total=res["total"],
            returned=res["returned"],
            details_included=res["details_included"],
        )
        return _dump(res)
    except ValueError as e:
        return f"❌ {e}"
    except requests.RequestException as e:
        return f"❌ 同步 Aria 資產失敗：{_http_error_text(e)}"
    except Exception as e:
        return f"❌ 搜尋 VM 清單時發生錯誤：{type(e).__name__}: {e}"


@tool
def export_vm_inventory(
    projects: Optional[list[str]] = None,
    owner: Optional[str] = None,
    ap_owner: Optional[str] = None,
    os_owner: Optional[str] = None,
    db_owner: Optional[str] = None,
    ap_unit: Optional[str] = None,
    power_state: Optional[str] = None,
    os_type: Optional[str] = None,
    cluster: Optional[str] = None,
    datastore: Optional[str] = None,
    keyword: Optional[str] = None,
    min_cpu: Optional[int] = None,
    min_memory_gb: Optional[int] = None,
    min_disk_gb: Optional[int] = None,
    filename: Optional[str] = None,
    force_refresh: bool = False,
) -> str:
    """將符合篩選條件的 VM 清單完整匯出為本機 CSV 檔案 (僅在使用者明確要求匯出或下載清冊時呼叫)。
    參數 filename: 自訂檔名 (僅檔名，不含路徑；省略時自動以時間戳命名)。其餘篩選條件同 search_vm_inventory。"""
    store = get_inventory_store()
    try:
        freshness = store.ensure_fresh(force_refresh=force_refresh)
        res = store.export_csv(
            projects=projects,
            owner=owner,
            ap_owner=ap_owner,
            os_owner=os_owner,
            db_owner=db_owner,
            ap_unit=ap_unit,
            power_state=power_state,
            os_type=os_type,
            cluster=cluster,
            datastore=datastore,
            keyword=keyword,
            min_cpu=min_cpu,
            min_memory_gb=min_memory_gb,
            min_disk_gb=min_disk_gb,
            filename=filename,
        )
        _attach_freshness(res, freshness)
        get_audit_sink().record(
            "inventory_export",
            filters=_compact_filters(
                projects=projects,
                owner=owner,
                ap_owner=ap_owner,
                os_owner=os_owner,
                db_owner=db_owner,
                ap_unit=ap_unit,
                power_state=power_state,
                os_type=os_type,
                cluster=cluster,
                datastore=datastore,
                keyword=keyword,
                min_cpu=min_cpu,
                min_memory_gb=min_memory_gb,
                min_disk_gb=min_disk_gb,
            ),
            total=res["total"],
            file_path=res["file_path"],
        )
        return _dump(res)
    except ValueError as e:
        return f"❌ {e}"
    except requests.RequestException as e:
        return f"❌ 同步 Aria 資產失敗：{_http_error_text(e)}"
    except Exception as e:
        return f"❌ 匯出 VM 清單時發生錯誤：{type(e).__name__}: {e}"
