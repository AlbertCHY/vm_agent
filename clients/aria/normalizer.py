"""Aria VM / Deployment 資料正規化 (供 Phase 1 單台詳情查詢與 Phase 2 本機資產快取共用)"""
from typing import Any, Optional


def _to_int(val: Any) -> Optional[int]:
    try:
        if val is None or (isinstance(val, str) and not val.strip()):
            return None
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _first(*vals: Any) -> Any:
    for v in vals:
        if v is None:
            continue
        if isinstance(v, str):
            if v.strip():
                return v.strip()
        elif v != "":
            return v
    return None


def _mb_to_gb(val: Any) -> Optional[int]:
    """已知 MB 欄位 (totalMemoryMB / memoryInMB / inputs.memorySize) 換算為 GB"""
    n = _to_int(val)
    if n is None or n <= 0:
        return None
    return max(1, (n + 512) // 1024)


def _is_cdrom(disk: dict[str, Any]) -> bool:
    dtype = _clean_str(disk.get("type")).upper()
    name = _clean_str(disk.get("name")).lower()
    return dtype == "CDROM" or "cd/dvd" in name or "cdrom" in name


def extract_disks(raw_disks: Optional[list[dict[str, Any]]]) -> dict[str, Any]:
    """正規化磁碟清單 (相容 Cloud.vSphere.Machine storage.disks 與 /iaas/api/machines/{id}/disks)"""
    if not raw_disks:
        return {
            "disks": [],
            "boot_disk_gb": None,
            "extra_disks": [],
            "extra_disk_gb": 0,
            "total_disk_gb": 0,
            "disk_count": 0,
        }

    filtered = [d for d in raw_disks if isinstance(d, dict) and not _is_cdrom(d)]
    if not filtered:
        return {
            "disks": [],
            "boot_disk_gb": None,
            "extra_disks": [],
            "extra_disk_gb": 0,
            "total_disk_gb": 0,
            "disk_count": 0,
        }

    boot_flags: list[bool] = []
    for d in filtered:
        cp = d.get("customProperties") or {}
        name_low = _clean_str(d.get("name")).lower()
        puid = _clean_str(d.get("providerUniqueIdentifier") or cp.get("providerUniqueIdentifier"))
        is_boot = (
            _to_int(d.get("bootOrder")) == 1
            or "boot" in name_low
            or puid.lower() == "hard disk 1"
        )
        boot_flags.append(is_boot)

    if not any(boot_flags):
        fallback_idx = next(
            (
                i for i, d in enumerate(filtered)
                if _clean_str(d.get("controllerUnitNumber") or (d.get("customProperties") or {}).get("controllerUnitNumber")) == "0"
            ),
            0,
        )
        boot_flags[fallback_idx] = True

    disks: list[dict[str, Any]] = []
    extra_disks: list[dict[str, Any]] = []
    boot_disk_gb: Optional[int] = None
    extra_disk_gb = 0
    total_disk_gb = 0

    for d, is_boot in zip(filtered, boot_flags):
        cp = d.get("customProperties") or {}
        cap = _to_int(_first(d.get("capacityGb"), d.get("capacityInGB"), cp.get("capacityGb"), cp.get("capacityInGB"))) or 0
        dtype = _clean_str(_first(d.get("diskType"), cp.get("diskType"), d.get("type")))
        name = _clean_str(d.get("name"))
        entry = {
            "name": name,
            "capacity_gb": cap,
            "type": dtype,
            "is_boot": is_boot,
        }
        disks.append(entry)
        total_disk_gb += cap
        if is_boot and boot_disk_gb is None:
            boot_disk_gb = cap
        else:
            extra_disk_gb += cap
            extra_disks.append({"name": name, "capacity_gb": cap, "type": dtype})

    return {
        "disks": disks,
        "boot_disk_gb": boot_disk_gb,
        "extra_disks": extra_disks,
        "extra_disk_gb": extra_disk_gb,
        "total_disk_gb": total_disk_gb,
        "disk_count": len(disks),
    }


def machine_disk_ids(machine: Optional[dict[str, Any]]) -> list[str]:
    """從 IaaS Machine 的 _links.disks.hrefs 擷取對應的 block-device ID 清單"""
    hrefs = (((machine or {}).get("_links") or {}).get("disks") or {}).get("hrefs") or []
    ids: list[str] = []
    for href in hrefs:
        if isinstance(href, str) and href.strip():
            did = href.rstrip("/").rsplit("/", 1)[-1].strip()
            if did:
                ids.append(did)
    return ids


def find_machine_resource(
    deployment: Optional[dict[str, Any]] = None,
    machine: Optional[dict[str, Any]] = None,
    resources: Optional[list[dict[str, Any]]] = None,
) -> Optional[dict[str, Any]]:
    """從 Deployment resources 找出對應的 Machine resource"""
    pool = resources if resources is not None else ((deployment or {}).get("resources") or [])
    machine_res = [r for r in pool if isinstance(r, dict) and "machine" in _clean_str(r.get("type")).lower()]
    if not machine_res:
        return None
    if machine:
        mid = _clean_str(machine.get("id"))
        mname = _clean_str(machine.get("name"))
        maddr = _clean_str(machine.get("address"))
        for r in machine_res:
            props = r.get("properties") or {}
            if mid and _clean_str(props.get("resourceId")) == mid:
                return r
        for r in machine_res:
            if mid and _clean_str(r.get("id")) == mid:
                return r
        for r in machine_res:
            props = r.get("properties") or {}
            if mname and _clean_str(props.get("resourceName")) == mname:
                return r
        for r in machine_res:
            props = r.get("properties") or {}
            if maddr and _clean_str(props.get("address")) == maddr:
                return r
    return machine_res[0] if len(machine_res) == 1 else None


def normalize_vm_record(
    machine: Optional[dict[str, Any]],
    deployment: Optional[dict[str, Any]] = None,
    machine_resource: Optional[dict[str, Any]] = None,
    project_name: Optional[str] = None,
    disks_override: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """將 IaaS Machine、Deployment 與 Machine Resource 合併正規化為統一 VM 紀錄"""
    m = machine or {}
    dep = deployment or {}
    res = machine_resource or find_machine_resource(dep, m) or {}

    cp = m.get("customProperties") or {}
    rprops = res.get("properties") or {}
    inputs = dep.get("inputs") if isinstance(dep.get("inputs"), dict) else {}

    raw_disks = disks_override if disks_override is not None else ((rprops.get("storage") or {}).get("disks"))
    disk_info = extract_disks(raw_disks)

    cpu_count = _to_int(_first(rprops.get("cpuCount"), cp.get("cpuCount"), m.get("cpuCount"), inputs.get("cpuCount")))
    memory_gb = _to_int(_first(rprops.get("memoryGB"), cp.get("memoryGB")))
    if memory_gb is None:
        memory_gb = _mb_to_gb(_first(rprops.get("totalMemoryMB"), cp.get("memoryInMB"), inputs.get("memorySize")))

    machine_id = _clean_str(_first(m.get("id"), rprops.get("resourceId"), res.get("id")))
    vm_name = _clean_str(_first(m.get("name"), rprops.get("resourceName"), res.get("name")))
    hostname = _clean_str(_first(m.get("hostname"), rprops.get("hostName"), vm_name))
    ip = _clean_str(_first(m.get("address"), rprops.get("address"), inputs.get("address")))
    power_state = _clean_str(_first(m.get("powerState"), rprops.get("powerState")))

    project_id = _clean_str(_first(m.get("projectId"), dep.get("projectId"), cp.get("project"), inputs.get("project")))
    deployment_id = _clean_str(_first(m.get("deploymentId"), dep.get("id")))
    deployment_name = _clean_str(_first(dep.get("name"), cp.get("customvRADeployment"), inputs.get("deploymentName")))

    return {
        "machine_id": machine_id,
        "external_id": _clean_str(_first(m.get("externalId"), cp.get("instanceUUID"), rprops.get("instanceUUID"))),
        "vc_uuid": _clean_str(_first(cp.get("vcUuid"), rprops.get("vcUuid"))),
        "vm_name": vm_name,
        "hostname": hostname,
        "ip": ip,
        "project_id": project_id,
        "project_name": _clean_str(project_name),
        "deployment_id": deployment_id,
        "deployment_name": deployment_name,
        "deployment_status": _clean_str(dep.get("status")),
        "source": "vra",
        "power_state": power_state,
        "cpu_count": cpu_count,
        "memory_gb": memory_gb,
        "boot_disk_gb": disk_info["boot_disk_gb"],
        "extra_disk_gb": disk_info["extra_disk_gb"],
        "total_disk_gb": disk_info["total_disk_gb"],
        "disk_count": disk_info["disk_count"],
        "disks": disk_info["disks"],
        "extra_disks": disk_info["extra_disks"],
        "os_type": _clean_str(_first(rprops.get("osType"), cp.get("osType"))),
        "os_image": _clean_str(_first(inputs.get("OSimage"), rprops.get("image"), cp.get("image"))),
        "software_name": _clean_str(_first(rprops.get("softwareName"), cp.get("softwareName"))),
        "cluster": _clean_str(_first(inputs.get("Cluster"), rprops.get("zone"))),
        "datastore": _clean_str(_first(rprops.get("datastoreName"), cp.get("datastoreName"), inputs.get("Datastore"))),
        "form_datastore": _clean_str(inputs.get("Datastore")),
        "network_segment": _clean_str(inputs.get("NetworkSegment")),
        "sg": _clean_str(inputs.get("sg")),
        "ip_mode": _clean_str(inputs.get("IPmode")),
        "ap_owner": _clean_str(_first(inputs.get("APOwner"), rprops.get("customAPOwner"), cp.get("customAPOwner"))),
        "os_owner": _clean_str(_first(inputs.get("OSOwner"), rprops.get("customOSOwner"), cp.get("customOSOwner"))),
        "db_owner": _clean_str(_first(inputs.get("DBOwner"), rprops.get("customDBOwner"), cp.get("customDBOwner"))),
        "ap_unit": _clean_str(_first(inputs.get("APUnit"), rprops.get("customAPUnit"), cp.get("customAPUnit"))),
        "case_no": _clean_str(_first(inputs.get("CaseNo"), rprops.get("customCaseNo"), cp.get("customCaseNo"))),
        "description": _clean_str(_first(inputs.get("Description"), rprops.get("customDescription"), cp.get("customDescription"))),
        "catalog_item_name": _clean_str(inputs.get("_catalogItemName")),
        "catalog_item_id": _clean_str(dep.get("catalogItemId")),
        "created_by": _clean_str(_first(dep.get("createdBy"), m.get("owner"))),
        "owned_by": _clean_str(_first(dep.get("ownedBy"), m.get("owner"))),
        "created_at": _clean_str(_first(m.get("createdAt"), dep.get("createdAt"))),
        "updated_at": _clean_str(_first(dep.get("lastUpdatedAt"), m.get("updatedAt"))),
    }


def build_vm_detail_view(record: dict[str, Any], deployment: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """組合 Phase 1 單台 VM 完整規格結構 (current_spec / custom_inputs / disks / spec_diff_notes)"""
    dep = deployment or {}
    inputs = dep.get("inputs") if isinstance(dep.get("inputs"), dict) else {}

    current_spec = {
        "vm_name": record.get("vm_name") or None,
        "hostname": record.get("hostname") or None,
        "ip": record.get("ip") or None,
        "power_state": record.get("power_state") or None,
        "project_name": record.get("project_name") or None,
        "deployment_name": record.get("deployment_name") or None,
        "cpu_count": record.get("cpu_count"),
        "memory_gb": record.get("memory_gb"),
        "boot_disk_gb": record.get("boot_disk_gb"),
        "extra_disk_gb": record.get("extra_disk_gb"),
        "total_disk_gb": record.get("total_disk_gb"),
        "os_type": record.get("os_type") or None,
        "os_image": record.get("os_image") or None,
        "software_name": record.get("software_name") or None,
        "cluster": record.get("cluster") or None,
        "datastore": record.get("datastore") or None,
        "network_segment": record.get("network_segment") or None,
        "sg": record.get("sg") or None,
        "ip_mode": record.get("ip_mode") or None,
    }

    custom_inputs = {
        "catalog_item_name": record.get("catalog_item_name") or None,
        "catalog_item_id": record.get("catalog_item_id") or None,
        "ap_owner": record.get("ap_owner") or None,
        "os_owner": record.get("os_owner") or None,
        "db_owner": record.get("db_owner") or None,
        "ap_unit": record.get("ap_unit") or None,
        "case_no": record.get("case_no") or None,
        "description": record.get("description") or None,
        "OSimage": record.get("os_image") or None,
        "Cluster": record.get("cluster") or None,
        "Datastore": record.get("form_datastore") or record.get("datastore") or None,
        "NetworkSegment": record.get("network_segment") or None,
        "sg": record.get("sg") or None,
        "IPmode": record.get("ip_mode") or None,
    }

    spec_diff_notes: list[str] = []
    orig_cpu = _to_int(inputs.get("cpuCount"))
    if orig_cpu is not None and record.get("cpu_count") is not None and orig_cpu != record["cpu_count"]:
        spec_diff_notes.append(
            f"CPU 已由原始申請值 {orig_cpu} 調整為現況 {record['cpu_count']} (請以現況為準)"
        )
    orig_mem_gb = _mb_to_gb(inputs.get("memorySize"))
    if orig_mem_gb is not None and record.get("memory_gb") is not None and orig_mem_gb != record["memory_gb"]:
        spec_diff_notes.append(
            f"記憶體已由原始申請值 {orig_mem_gb} GB 調整為現況 {record['memory_gb']} GB (請以現況為準)"
        )
    if record.get("extra_disks"):
        extras = ", ".join(
            f"{d['name'] or 'extra'} {d['capacity_gb']}GB" for d in record["extra_disks"]
        )
        spec_diff_notes.append(f"含額外資料硬碟：{extras} (共 {record.get('extra_disk_gb', 0)} GB)")

    return {
        "current_spec": {k: v for k, v in current_spec.items() if v is not None},
        "custom_inputs": {k: v for k, v in custom_inputs.items() if v is not None},
        "disks": record.get("disks") or [],
        "spec_diff_notes": spec_diff_notes,
    }
