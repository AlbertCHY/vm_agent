"""VMware Aria Automation REST API client (依服務拆分)

    from clients.aria import get_aria_client
    aria = get_aria_client()
    aria.catalog.list_items(project_id)      # Service Broker catalog
    aria.forms.get_form(form_id)             # Custom Form
    aria.iaas.resolve_project("proj-demo")   # IaaS
    aria.deployments.list_by_project(...)    # Deployment / Day-2
    aria.vro.run_action(module, name)        # 內嵌 vRO (實驗性)

業務規則 (網段、命名、預設值) 不在這裡，見 core.policy / policies/vm_defaults.toml。
"""
from functools import lru_cache
import ipaddress
from typing import Any, Optional

import requests

from clients.aria.catalog import CatalogAPI
from clients.aria.deployment import DeploymentAPI, group_resources
from clients.aria.forms import FormsAPI
from clients.aria.iaas import IaasAPI
from clients.aria.normalizer import (
    build_vm_detail_view,
    find_machine_resource,
    normalize_vm_record,
)
from clients.aria.session import AriaSession
from clients.aria.vro import VroAPI


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text.strip())
        return True
    except ValueError:
        return False


class AriaClient:
    """組合各服務 API 的入口；共用同一個登入 session"""

    def __init__(self, session: Optional[AriaSession] = None):
        self.session = session or AriaSession()
        self.catalog = CatalogAPI(self.session)
        self.forms = FormsAPI(self.session)
        self.iaas = IaasAPI(self.session)
        self.deployments = DeploymentAPI(self.session)
        self.vro = VroAPI(self.session)

    # ─── 跨服務的維運查詢 (唯讀工具使用) ───
    def _build_vm_detail(
        self,
        machine: dict[str, Any],
        deployment: Optional[dict[str, Any]] = None,
        resources: Optional[list[dict[str, Any]]] = None,
        other_matches: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        project_id = machine.get("projectId") or (deployment or {}).get("projectId")
        project_name = self.iaas.get_project_name(project_id) if project_id else None
        deployment_id = machine.get("deploymentId") or (deployment or {}).get("id")

        dep_error: Optional[str] = None
        res_error: Optional[str] = None
        if deployment_id and deployment is None:
            try:
                deployment = self.deployments.get(deployment_id)
            except requests.RequestException as e:
                dep_error = f"無法取得 Deployment 資訊: {e}"
        if deployment_id and resources is None:
            try:
                resources = self.deployments.resources(deployment_id)
            except requests.RequestException as e:
                res_error = f"無法取得 Deployment 資源: {e}"

        machine_resource = find_machine_resource(deployment, machine, resources)
        disks_override: Optional[list[dict[str, Any]]] = None
        has_storage_disks = bool((((machine_resource or {}).get("properties") or {}).get("storage") or {}).get("disks"))
        if not has_storage_disks and machine.get("id"):
            try:
                disks_override = self.iaas.get_machine_disks(machine["id"])
            except requests.RequestException:
                disks_override = None

        record = normalize_vm_record(
            machine=machine,
            deployment=deployment,
            machine_resource=machine_resource,
            project_name=project_name,
            disks_override=disks_override,
        )
        detail = build_vm_detail_view(record, deployment=deployment)

        result: dict[str, Any] = {
            "found": True,
            "ip": record.get("ip") or machine.get("address"),
            "machine": IaasAPI.summarize_machine(machine) if machine else {
                "id": record.get("machine_id"),
                "name": record.get("vm_name"),
                "address": record.get("ip"),
                "power_state": record.get("power_state"),
                "cpu_count": record.get("cpu_count"),
                "memory_gb": record.get("memory_gb"),
                "os_type": record.get("os_image"),
                "created_at": record.get("created_at"),
            },
            "project_id": project_id,
            "project_name": project_name,
            "deployment_id": deployment_id,
            **detail,
        }
        if other_matches:
            result["other_matches"] = [
                {"id": x.get("id"), "name": x.get("name"), "address": x.get("address")}
                for x in other_matches
            ]
        if deployment is not None:
            dep_info = {k: deployment.get(src) for k, src in
                        (("name", "name"), ("status", "status"), ("created_by", "createdBy"),
                         ("created_at", "createdAt"), ("catalog_item_id", "catalogItemId"),
                         ("last_updated_at", "lastUpdatedAt"))
                        if deployment.get(src) not in (None, "")}
            result["deployment"] = dep_info
        elif dep_error:
            result["deployment"] = {"error": dep_error}

        if resources is not None:
            result["deployment_resources"] = group_resources(resources)
        elif res_error:
            result["deployment_resources"] = {"error": res_error}
        return result

    def query_vm_by_ip(self, ip: str) -> dict[str, Any]:
        """以 IP 反查 VM 規格、客製化參數、所屬專案與同 Deployment 下的全部元件"""
        ip = ip.strip()
        machines = self.iaas.find_machines_by_ip(ip)
        if not machines:
            return {"found": False, "ip": ip, "message": f"找不到 IP 為 {ip} 的虛擬機"}
        return self._build_vm_detail(machines[0], other_matches=machines[1:] or None)

    def query_vm_detail(self, target: str) -> dict[str, Any]:
        """依 IP、VM 名稱或 Deployment 名稱即時查詢單台 VM 完整規格與客製化參數"""
        q = target.strip()
        if not q:
            return {"found": False, "query": target, "message": "請提供 VM 的 IP、名稱或 Deployment 名稱"}

        if _is_ip(q):
            machines = self.iaas.find_machines_by_ip(q)
            if not machines:
                return {"found": False, "query": q, "message": f"找不到 IP 為 {q} 的虛擬機"}
            return self._build_vm_detail(machines[0], other_matches=machines[1:] or None)

        machines = self.iaas.find_machines_by_name(q)
        if machines:
            return self._build_vm_detail(machines[0], other_matches=machines[1:] or None)

        deps = self.deployments.find_by_name(q)
        if not deps:
            return {"found": False, "query": q, "message": f"找不到名稱或 IP 為 '{q}' 的虛擬機或 Deployment"}
        if len(deps) > 1:
            return {
                "found": False,
                "ambiguous": True,
                "query": q,
                "message": f"找到 {len(deps)} 個相符的 Deployment，請指定更明確的名稱或 IP",
                "matches": [
                    {
                        "id": d.get("id"),
                        "name": d.get("name"),
                        "project_id": d.get("projectId"),
                        "status": d.get("status"),
                    }
                    for d in deps[:10]
                ],
            }

        dep = deps[0]
        resources: list[dict[str, Any]] = []
        try:
            resources = self.deployments.resources(dep["id"])
        except requests.RequestException:
            resources = []

        machine_res = find_machine_resource(dep, resources=resources)
        machine: Optional[dict[str, Any]] = None
        if machine_res:
            props = machine_res.get("properties") or {}
            rid = props.get("resourceId")
            if rid:
                try:
                    machine = self.iaas.get_machine(rid)
                except requests.RequestException:
                    machine = None
            if machine is None and props.get("address"):
                hits = self.iaas.find_machines_by_ip(str(props["address"]))
                if hits:
                    machine = hits[0]

        if machine is not None:
            return self._build_vm_detail(machine, deployment=dep, resources=resources)
        if machine_res is not None:
            return self._build_vm_detail({}, deployment=dep, resources=resources)
        return {"found": False, "query": q, "message": f"Deployment '{dep.get('name')}' 下找不到虛擬機資源"}

    def list_deployments_by_project(self, project_name: str) -> list[dict[str, Any]]:
        """列出指定專案下所有 Deployment 與機器；專案不存在時拋出 ValueError"""
        project = self.iaas.resolve_project(project_name)
        if not project:
            raise ValueError(f"找不到名稱或 ID 為 '{project_name}' 的專案")
        return [
            {**d, "project_id": project["id"], "project_name": project["name"]}
            for d in self.deployments.list_by_project(project["id"], expand_resources=True)
        ]


@lru_cache(maxsize=1)
def get_aria_client() -> AriaClient:
    """取得共用的 Aria client (測試時可用 get_aria_client.cache_clear() 或 monkeypatch 替換)"""
    return AriaClient()


__all__ = ["AriaClient", "AriaSession", "get_aria_client"]
