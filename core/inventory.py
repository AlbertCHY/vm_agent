"""本機 VM 資產快取 (SQLite)：同步 Aria Automation 資產、統計彙總、多條件搜尋與 CSV 匯出"""
from __future__ import annotations

import csv
import difflib
import json
import logging
import re
import sqlite3
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

import requests

import config
from clients.aria import get_aria_client
from clients.aria.normalizer import find_machine_resource, machine_disk_ids, normalize_vm_record
from core.progress import emit

logger = logging.getLogger(__name__)

GROUP_BY_COLUMNS: dict[str, Optional[str]] = {
    "project": "project_name",
    "ap_owner": "ap_owner",
    "os_owner": "os_owner",
    "db_owner": "db_owner",
    "ap_unit": "ap_unit",
    "os_type": "os_type",
    "os_image": "os_image",
    "cluster": "cluster",
    "datastore": "datastore",
    "power_state": "power_state",
    "none": None,
}

SORT_BY_COLUMNS: dict[str, str] = {
    "vm_name": "vm_name",
    "cpu_count": "COALESCE(cpu_count, 0)",
    "memory_gb": "COALESCE(memory_gb, 0)",
    "total_disk_gb": "COALESCE(total_disk_gb, 0)",
    "project_name": "project_name",
    "created_at": "created_at",
    "ip": "ip",
}

CSV_COLUMNS: tuple[str, ...] = (
    "vm_name",
    "ip",
    "project_name",
    "deployment_name",
    "power_state",
    "cpu_count",
    "memory_gb",
    "boot_disk_gb",
    "extra_disk_gb",
    "total_disk_gb",
    "disk_count",
    "os_type",
    "os_image",
    "software_name",
    "cluster",
    "datastore",
    "network_segment",
    "sg",
    "ap_owner",
    "os_owner",
    "db_owner",
    "ap_unit",
    "case_no",
    "description",
    "catalog_item_name",
    "created_by",
    "created_at",
)

_SEARCH_CORE_COLUMNS: tuple[str, ...] = (
    "vm_name",
    "ip",
    "project_name",
    "deployment_name",
    "power_state",
    "cpu_count",
    "memory_gb",
    "boot_disk_gb",
    "extra_disk_gb",
    "total_disk_gb",
    "disk_count",
    "os_type",
    "os_image",
    "cluster",
    "datastore",
    "network_segment",
    "sg",
)

_SEARCH_DETAIL_COLUMNS: tuple[str, ...] = (
    "ap_owner",
    "os_owner",
    "db_owner",
    "ap_unit",
    "case_no",
    "description",
)

_SYNC_META_KEYS = (
    "source",
    "synced_at",
    "synced_at_iso",
    "duration_sec",
    "vm_count",
    "deployment_count",
    "status",
    "warning",
)


def _format_iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _like(val: str) -> str:
    escaped = val.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _sanitize_csv_filename(filename: Optional[str]) -> str:
    if filename is None or not str(filename).strip():
        return f"vm_inventory_{time.strftime('%Y%m%d-%H%M%S')}.csv"
    raw = str(filename).strip()
    if "/" in raw or "\\" in raw or ".." in raw:
        raise ValueError("檔名不可包含路徑分隔符或 '..'")
    cleaned = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", raw).strip("._")
    if not cleaned:
        raise ValueError("無效的 CSV 檔名")
    if not cleaned.lower().endswith(".csv"):
        cleaned += ".csv"
    return cleaned


class InventoryStore:
    """本機 SQLite VM 資產快取與查詢引擎 (執行緒安全)"""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sync_meta (
                    source           TEXT PRIMARY KEY,
                    synced_at        REAL,
                    synced_at_iso    TEXT,
                    duration_sec     REAL,
                    vm_count         INTEGER DEFAULT 0,
                    deployment_count INTEGER DEFAULT 0,
                    status           TEXT DEFAULT '',
                    warning          TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS vms (
                    machine_id        TEXT PRIMARY KEY,
                    external_id       TEXT DEFAULT '',
                    vc_uuid           TEXT DEFAULT '',
                    vm_name           TEXT DEFAULT '',
                    hostname          TEXT DEFAULT '',
                    ip                TEXT DEFAULT '',
                    project_id        TEXT DEFAULT '',
                    project_name      TEXT DEFAULT '',
                    deployment_id     TEXT DEFAULT '',
                    deployment_name   TEXT DEFAULT '',
                    deployment_status TEXT DEFAULT '',
                    source            TEXT DEFAULT 'vra',
                    power_state       TEXT DEFAULT '',
                    cpu_count         INTEGER,
                    memory_gb         INTEGER,
                    boot_disk_gb      INTEGER,
                    extra_disk_gb     INTEGER DEFAULT 0,
                    total_disk_gb     INTEGER DEFAULT 0,
                    disk_count        INTEGER DEFAULT 0,
                    disks_json        TEXT DEFAULT '[]',
                    os_type           TEXT DEFAULT '',
                    os_image          TEXT DEFAULT '',
                    software_name     TEXT DEFAULT '',
                    cluster           TEXT DEFAULT '',
                    datastore         TEXT DEFAULT '',
                    form_datastore    TEXT DEFAULT '',
                    network_segment   TEXT DEFAULT '',
                    sg                TEXT DEFAULT '',
                    ip_mode           TEXT DEFAULT '',
                    ap_owner          TEXT DEFAULT '',
                    os_owner          TEXT DEFAULT '',
                    db_owner          TEXT DEFAULT '',
                    ap_unit           TEXT DEFAULT '',
                    case_no           TEXT DEFAULT '',
                    description       TEXT DEFAULT '',
                    catalog_item_name TEXT DEFAULT '',
                    catalog_item_id   TEXT DEFAULT '',
                    created_by        TEXT DEFAULT '',
                    owned_by          TEXT DEFAULT '',
                    created_at        TEXT DEFAULT '',
                    updated_at        TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_vms_project ON vms(project_name);
                CREATE INDEX IF NOT EXISTS idx_vms_ap_owner ON vms(ap_owner);
                CREATE INDEX IF NOT EXISTS idx_vms_os_owner ON vms(os_owner);
                CREATE INDEX IF NOT EXISTS idx_vms_ap_unit ON vms(ap_unit);
                CREATE INDEX IF NOT EXISTS idx_vms_name ON vms(vm_name);
                CREATE INDEX IF NOT EXISTS idx_vms_ip ON vms(ip);
                CREATE INDEX IF NOT EXISTS idx_vms_power ON vms(power_state);
                CREATE INDEX IF NOT EXISTS idx_vms_cluster ON vms(cluster);
                """
            )
            meta_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(sync_meta)").fetchall()}
            if "warning" not in meta_cols:
                self._conn.execute("ALTER TABLE sync_meta ADD COLUMN warning TEXT DEFAULT ''")
            self._conn.commit()

    def get_sync_meta(self, source: str = "vra") -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT source, synced_at, synced_at_iso, duration_sec, vm_count, deployment_count, status, "
                "COALESCE(warning, '') FROM sync_meta WHERE source = ?",
                (source,),
            ).fetchone()
        return dict(zip(_SYNC_META_KEYS, row)) if row else None

    def is_stale(self, ttl_minutes: Optional[int] = None, source: str = "vra") -> bool:
        meta = self.get_sync_meta(source=source)
        if not meta or not meta.get("synced_at") or meta.get("status") not in ("ok", "partial"):
            return True
        ttl = config.INVENTORY_TTL_MINUTES if ttl_minutes is None else ttl_minutes
        if ttl <= 0:
            return True
        return (time.time() - float(meta["synced_at"])) >= ttl * 60

    def _sync_from_aria_locked(self, aria=None, force: bool = False) -> dict[str, Any]:
        client = aria or get_aria_client()
        t0 = time.perf_counter()

        emit("[Inventory] 正在從 Aria Automation 同步專案清單...", stage="inventory_sync")
        projects = client.iaas.get_projects()
        project_names = {p["id"]: p.get("name", "") for p in projects if p.get("id")}

        emit("[Inventory] 正在拉取 IaaS Machines 清單...", stage="inventory_sync")
        machines, machines_truncated = client.iaas.list_all_machines_with_meta()

        emit("[Inventory] 正在拉取 IaaS Block Devices 磁碟清單...", stage="inventory_sync")
        block_devices, disks_truncated = client.iaas.list_all_block_devices_with_meta()
        disk_by_id = {d["id"]: d for d in block_devices if d.get("id")}

        emit("[Inventory] 正在拉取 Deployments 申請參數...", stage="inventory_sync")
        deployments, deps_truncated = client.deployments.list_all_with_meta()
        dep_by_id = {d["id"]: d for d in deployments if d.get("id")}

        truncated_sources = [
            name
            for name, flag in (
                ("machines", machines_truncated),
                ("block_devices", disks_truncated),
                ("deployments", deps_truncated),
            )
            if flag
        ]
        status = "partial" if truncated_sources else "ok"
        warning = (
            f"分頁達上限，以下來源可能不完整：{', '.join(truncated_sources)}"
            if truncated_sources
            else ""
        )

        records: list[dict[str, Any]] = []
        for m in machines:
            mid = str(m.get("id") or "").strip()
            if not mid:
                continue
            dep = dep_by_id.get(m.get("deploymentId") or "")
            res = find_machine_resource(dep, m) if dep else None
            pid = str(m.get("projectId") or (dep or {}).get("projectId") or "")
            raw_disks = [disk_by_id[did] for did in machine_disk_ids(m) if did in disk_by_id]
            rec = normalize_vm_record(
                machine=m,
                deployment=dep,
                machine_resource=res,
                project_name=project_names.get(pid, ""),
                disks_override=raw_disks,
            )
            records.append(rec)

        now = time.time()
        synced_at_iso = _format_iso(now) or ""
        duration_sec = round(time.perf_counter() - t0, 2)

        insert_cols = (
            "machine_id", "external_id", "vc_uuid", "vm_name", "hostname", "ip",
            "project_id", "project_name", "deployment_id", "deployment_name", "deployment_status",
            "source", "power_state", "cpu_count", "memory_gb",
            "boot_disk_gb", "extra_disk_gb", "total_disk_gb", "disk_count", "disks_json",
            "os_type", "os_image", "software_name", "cluster", "datastore", "form_datastore",
            "network_segment", "sg", "ip_mode",
            "ap_owner", "os_owner", "db_owner", "ap_unit", "case_no", "description",
            "catalog_item_name", "catalog_item_id", "created_by", "owned_by",
            "created_at", "updated_at",
        )
        placeholders = ",".join("?" for _ in insert_cols)
        rows = [
            (
                r["machine_id"], r["external_id"], r["vc_uuid"], r["vm_name"], r["hostname"], r["ip"],
                r["project_id"], r["project_name"], r["deployment_id"], r["deployment_name"], r["deployment_status"],
                "vra", r["power_state"], r["cpu_count"], r["memory_gb"],
                r["boot_disk_gb"], r["extra_disk_gb"], r["total_disk_gb"], r["disk_count"],
                json.dumps(r["disks"], ensure_ascii=False),
                r["os_type"], r["os_image"], r["software_name"], r["cluster"], r["datastore"], r["form_datastore"],
                r["network_segment"], r["sg"], r["ip_mode"],
                r["ap_owner"], r["os_owner"], r["db_owner"], r["ap_unit"], r["case_no"], r["description"],
                r["catalog_item_name"], r["catalog_item_id"], r["created_by"], r["owned_by"],
                r["created_at"], r["updated_at"],
            )
            for r in records
        ]

        with self._lock:
            prev_count = int(
                self._conn.execute("SELECT COUNT(*) FROM vms WHERE source = 'vra'").fetchone()[0]
            )
            if not force and prev_count > 0 and (
                len(records) == 0 or (prev_count >= 10 and len(records) < prev_count * 0.5)
            ):
                raise RuntimeError(
                    f"同步結果異常：僅取得 {len(records)} 台 VM（原快取有 {prev_count} 台），"
                    "已拒絕覆蓋以保留既有資料；若確認屬實請使用強制同步 (/sync --force)。"
                )
            self._conn.execute("BEGIN")
            try:
                self._conn.execute("DELETE FROM vms WHERE source = 'vra'")
                self._conn.executemany(
                    f"INSERT INTO vms ({','.join(insert_cols)}) VALUES ({placeholders})",
                    rows,
                )
                self._conn.execute(
                    """
                    INSERT INTO sync_meta (source, synced_at, synced_at_iso, duration_sec, vm_count, deployment_count, status, warning)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source) DO UPDATE SET
                        synced_at=excluded.synced_at,
                        synced_at_iso=excluded.synced_at_iso,
                        duration_sec=excluded.duration_sec,
                        vm_count=excluded.vm_count,
                        deployment_count=excluded.deployment_count,
                        status=excluded.status,
                        warning=excluded.warning
                    """,
                    ("vra", now, synced_at_iso, duration_sec, len(records), len(deployments), status, warning),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

        emit(f"[Inventory] 同步完成：共 {len(records)} 台 VM（耗時 {duration_sec}s）", stage="inventory_sync")
        summary = self._compute_totals("1=1", [])
        out: dict[str, Any] = {
            "source": "vra",
            "synced_at": now,
            "synced_at_iso": synced_at_iso,
            "duration_sec": duration_sec,
            "deployment_count": len(deployments),
            "status": status,
            **summary,
        }
        if warning:
            out["sync_warning"] = warning
        return out

    def sync_from_aria(self, aria=None, force: bool = False) -> dict[str, Any]:
        with self._sync_lock:
            return self._sync_from_aria_locked(aria=aria, force=force)

    def ensure_fresh(
        self,
        force_refresh: bool = False,
        ttl_minutes: Optional[int] = None,
        aria=None,
    ) -> dict[str, Any]:
        if not force_refresh and not self.is_stale(ttl_minutes=ttl_minutes):
            meta = self.get_sync_meta() or {}
            return {
                "refreshed": False,
                "synced_at": meta.get("synced_at"),
                "synced_at_iso": meta.get("synced_at_iso"),
                "vm_count": meta.get("vm_count", 0),
            }
        with self._sync_lock:
            if not force_refresh and not self.is_stale(ttl_minutes=ttl_minutes):
                meta = self.get_sync_meta() or {}
                return {
                    "refreshed": False,
                    "synced_at": meta.get("synced_at"),
                    "synced_at_iso": meta.get("synced_at_iso"),
                    "vm_count": meta.get("vm_count", 0),
                }
            try:
                res = self._sync_from_aria_locked(aria=aria, force=False)
                return {
                    "refreshed": True,
                    "synced_at": res["synced_at"],
                    "synced_at_iso": res["synced_at_iso"],
                    "vm_count": res["vm_count"],
                    "duration_sec": res["duration_sec"],
                }
            except (requests.RequestException, RuntimeError) as e:
                if not force_refresh:
                    meta = self.get_sync_meta()
                    if meta and (meta.get("vm_count") or 0) > 0:
                        logger.warning("Aria 同步失敗，降級使用既有本機快取：%s", e)
                        return {
                            "refreshed": False,
                            "stale": True,
                            "sync_error": str(e),
                            "synced_at": meta.get("synced_at"),
                            "synced_at_iso": meta.get("synced_at_iso"),
                            "vm_count": meta.get("vm_count", 0),
                        }
                raise

    @staticmethod
    def _build_where(
        projects: Optional[list[str] | str] = None,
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
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        args: list[Any] = []

        if projects:
            proj_list = [projects] if isinstance(projects, str) else list(projects)
            cleaned = [p.strip() for p in proj_list if p and str(p).strip()]
            if cleaned:
                sub = []
                for p in cleaned:
                    sub.append("(LOWER(project_name) LIKE ? ESCAPE '\\' OR project_id = ?)")
                    args.extend([_like(p), p])
                clauses.append("(" + " OR ".join(sub) + ")")

        if owner and owner.strip():
            kw = _like(owner)
            clauses.append(
                "(LOWER(ap_owner) LIKE ? ESCAPE '\\' OR LOWER(os_owner) LIKE ? ESCAPE '\\' "
                "OR LOWER(db_owner) LIKE ? ESCAPE '\\')"
            )
            args.extend([kw, kw, kw])

        for col, val in (
            ("ap_owner", ap_owner),
            ("os_owner", os_owner),
            ("db_owner", db_owner),
            ("ap_unit", ap_unit),
            ("cluster", cluster),
        ):
            if val and val.strip():
                clauses.append(f"LOWER({col}) LIKE ? ESCAPE '\\'")
                args.append(_like(val))

        if power_state and power_state.strip():
            clauses.append("UPPER(power_state) = ?")
            args.append(power_state.strip().upper())

        if os_type and os_type.strip():
            kw = _like(os_type)
            clauses.append(
                "(LOWER(os_type) LIKE ? ESCAPE '\\' OR LOWER(os_image) LIKE ? ESCAPE '\\' "
                "OR LOWER(software_name) LIKE ? ESCAPE '\\')"
            )
            args.extend([kw, kw, kw])

        if datastore and datastore.strip():
            kw = _like(datastore)
            clauses.append("(LOWER(datastore) LIKE ? ESCAPE '\\' OR LOWER(form_datastore) LIKE ? ESCAPE '\\')")
            args.extend([kw, kw])

        if keyword and keyword.strip():
            kw = _like(keyword)
            cols = (
                "vm_name", "hostname", "ip", "deployment_name", "description",
                "case_no", "project_name", "ap_owner", "os_owner",
            )
            clauses.append("(" + " OR ".join(f"LOWER({c}) LIKE ? ESCAPE '\\'" for c in cols) + ")")
            args.extend([kw] * len(cols))

        if min_cpu is not None:
            clauses.append("COALESCE(cpu_count, 0) >= ?")
            args.append(int(min_cpu))
        if min_memory_gb is not None:
            clauses.append("COALESCE(memory_gb, 0) >= ?")
            args.append(int(min_memory_gb))
        if min_disk_gb is not None:
            clauses.append("COALESCE(total_disk_gb, 0) >= ?")
            args.append(int(min_disk_gb))

        return (" AND ".join(clauses) if clauses else "1=1"), args

    def _compute_totals(self, where_sql: str, args: list[Any]) -> dict[str, Any]:
        sql = (
            "SELECT "
            "COUNT(*), "
            "COALESCE(SUM(CASE WHEN UPPER(power_state)='ON' THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN UPPER(power_state)='OFF' THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(COALESCE(cpu_count, 0)), 0), "
            "COALESCE(SUM(COALESCE(memory_gb, 0)), 0), "
            "COALESCE(SUM(COALESCE(total_disk_gb, 0)), 0), "
            "COALESCE(SUM(CASE WHEN COALESCE(disk_count, 0)=0 THEN 1 ELSE 0 END), 0) "
            f"FROM vms WHERE {where_sql}"
        )
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        return {
            "vm_count": int(row[0]),
            "powered_on": int(row[1]),
            "powered_off": int(row[2]),
            "total_cpu": int(row[3]),
            "total_memory_gb": int(row[4]),
            "total_disk_gb": int(row[5]),
            "vms_without_disk_info": int(row[6]),
        }

    def _diagnose_unmatched_projects(self, projects: Optional[list[str] | str]) -> dict[str, Any]:
        """當指定 projects 有未命中項目時，在本機提供拼字建議與非專案 VM 名稱線索"""
        if not projects:
            return {}
        proj_list = [projects] if isinstance(projects, str) else list(projects)
        cleaned = [str(p).strip() for p in proj_list if p and str(p).strip()]
        if not cleaned:
            return {}

        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT project_name, project_id FROM vms WHERE length(TRIM(project_name)) > 0"
            ).fetchall()

        lower_to_orig: dict[str, str] = {}
        project_ids: set[str] = set()
        for pname, pid in rows:
            if pname:
                lower_to_orig[pname.lower()] = pname
            if pid:
                project_ids.add(pid)
        lower_names = list(lower_to_orig.keys())

        unmatched: list[str] = []
        suggestions: dict[str, list[str]] = {}
        unmanaged_matches: dict[str, dict[str, Any]] = {}

        for q in cleaned:
            ql = q.lower()
            if q in project_ids or any(ql in pn for pn in lower_names):
                continue
            unmatched.append(q)

            close = difflib.get_close_matches(ql, lower_names, n=3, cutoff=0.55)
            if close:
                suggestions[q] = [lower_to_orig[c] for c in close]

            search_terms = [q]
            if "-" in q:
                suffix = q.split("-", 1)[1].strip()
                if len(suffix) >= 3 and suffix.lower() != ql:
                    search_terms.append(suffix)
            for term in search_terms:
                kw = _like(term)
                with self._lock:
                    cnt = int(
                        self._conn.execute(
                            "SELECT COUNT(*) FROM vms WHERE length(TRIM(project_name)) = 0 "
                            "AND LOWER(vm_name) LIKE ? ESCAPE '\\'",
                            (kw,),
                        ).fetchone()[0]
                    )
                    if cnt > 0:
                        samples = [
                            r[0]
                            for r in self._conn.execute(
                                "SELECT vm_name FROM vms WHERE length(TRIM(project_name)) = 0 "
                                "AND LOWER(vm_name) LIKE ? ESCAPE '\\' ORDER BY vm_name LIMIT 3",
                                (kw,),
                            ).fetchall()
                        ]
                        unmanaged_matches[q] = {
                            "matched_keyword": term,
                            "vm_count": cnt,
                            "sample_vms": samples,
                        }
                        break

        if not unmatched:
            return {}
        diag: dict[str, Any] = {"unmatched_projects": unmatched}
        if suggestions:
            diag["project_suggestions"] = suggestions
        if unmanaged_matches:
            diag["unmanaged_name_matches"] = unmanaged_matches
        return diag

    def summarize(
        self,
        group_by: str = "project",
        projects: Optional[list[str] | str] = None,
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
    ) -> dict[str, Any]:
        gb = (group_by or "project").strip().lower()
        if gb not in GROUP_BY_COLUMNS:
            valid = ", ".join(GROUP_BY_COLUMNS.keys())
            raise ValueError(f"不支援的 group_by='{group_by}'，可用值：{valid}")

        where_sql, args = self._build_where(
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
        )
        totals = self._compute_totals(where_sql, args)
        col = GROUP_BY_COLUMNS[gb]
        groups: list[dict[str, Any]] = []
        total_groups = 0

        if col is not None:
            group_expr = f"COALESCE(NULLIF(TRIM({col}), ''), '(未填寫)')"
            count_sql = f"SELECT COUNT(DISTINCT {group_expr}) FROM vms WHERE {where_sql}"
            sql = (
                f"SELECT {group_expr} AS grp, "
                "COUNT(*) AS vm_count, "
                "COALESCE(SUM(CASE WHEN UPPER(power_state)='ON' THEN 1 ELSE 0 END), 0) AS powered_on, "
                "COALESCE(SUM(CASE WHEN UPPER(power_state)='OFF' THEN 1 ELSE 0 END), 0) AS powered_off, "
                "COALESCE(SUM(COALESCE(cpu_count, 0)), 0) AS total_cpu, "
                "COALESCE(SUM(COALESCE(memory_gb, 0)), 0) AS total_memory_gb, "
                "COALESCE(SUM(COALESCE(total_disk_gb, 0)), 0) AS total_disk_gb "
                f"FROM vms WHERE {where_sql} "
                f"GROUP BY {group_expr} "
                "ORDER BY vm_count DESC, total_cpu DESC "
                "LIMIT ?"
            )
            clamped_limit = max(1, min(int(limit), 100))
            with self._lock:
                total_groups = int(self._conn.execute(count_sql, args).fetchone()[0])
                rows = self._conn.execute(sql, [*args, clamped_limit]).fetchall()
            groups = [
                {
                    "key": r[0],
                    "vm_count": int(r[1]),
                    "powered_on": int(r[2]),
                    "powered_off": int(r[3]),
                    "total_cpu": int(r[4]),
                    "total_memory_gb": int(r[5]),
                    "total_disk_gb": int(r[6]),
                }
                for r in rows
            ]

        meta = self.get_sync_meta() or {}
        out: dict[str, Any] = {
            "group_by": gb,
            "totals": totals,
            "total_groups": total_groups,
            "truncated": total_groups > len(groups),
            "groups": groups,
            "synced_at_iso": meta.get("synced_at_iso"),
        }
        if meta.get("warning"):
            out["sync_warning"] = meta["warning"]
        out.update(self._diagnose_unmatched_projects(projects))
        return out

    def search(
        self,
        projects: Optional[list[str] | str] = None,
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
    ) -> dict[str, Any]:
        sb = (sort_by or "vm_name").strip().lower()
        if sb not in SORT_BY_COLUMNS:
            valid = ", ".join(SORT_BY_COLUMNS.keys())
            raise ValueError(f"不支援的 sort_by='{sort_by}'，可用值：{valid}")

        clamped_limit = max(1, min(int(limit), 100))
        where_sql, args = self._build_where(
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
        )
        totals = self._compute_totals(where_sql, args)
        show_details = bool(
            include_details
            or any(x and str(x).strip() for x in (owner, ap_owner, os_owner, db_owner, ap_unit, keyword))
        )
        cols = _SEARCH_CORE_COLUMNS + _SEARCH_DETAIL_COLUMNS if show_details else _SEARCH_CORE_COLUMNS
        direction = "DESC" if descending else "ASC"
        order_expr = f"{SORT_BY_COLUMNS[sb]} {direction}, vm_name ASC"
        sql = (
            f"SELECT {','.join(cols)} FROM vms "
            f"WHERE {where_sql} ORDER BY {order_expr} LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, [*args, clamped_limit]).fetchall()

        vms: list[dict[str, Any]] = []
        for r in rows:
            item = {k: v for k, v in zip(cols, r) if v not in (None, "")}
            desc = item.get("description")
            if isinstance(desc, str) and len(desc) > 100:
                item["description"] = desc[:100] + "…"
            vms.append(item)

        total = totals["vm_count"]
        meta = self.get_sync_meta() or {}
        out: dict[str, Any] = {
            "total": total,
            "returned": len(vms),
            "truncated": total > len(vms),
            "details_included": show_details,
            "totals": totals,
            "vms": vms,
            "synced_at_iso": meta.get("synced_at_iso"),
        }
        if meta.get("warning"):
            out["sync_warning"] = meta["warning"]
        out.update(self._diagnose_unmatched_projects(projects))
        return out

    def export_csv(
        self,
        projects: Optional[list[str] | str] = None,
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
        output_dir: Optional[Path] = None,
        filename: Optional[str] = None,
    ) -> dict[str, Any]:
        where_sql, args = self._build_where(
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
        )
        totals = self._compute_totals(where_sql, args)
        safe_name = _sanitize_csv_filename(filename)
        dest_dir = output_dir or config.EXPORTS_DIR
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / safe_name

        sql = f"SELECT {','.join(CSV_COLUMNS)} FROM vms WHERE {where_sql} ORDER BY project_name ASC, vm_name ASC"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()

        with open(dest_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(CSV_COLUMNS)
            writer.writerows(rows)

        meta = self.get_sync_meta() or {}
        out: dict[str, Any] = {
            "file_path": str(dest_path),
            "total": len(rows),
            "totals": totals,
            "synced_at": meta.get("synced_at"),
            "synced_at_iso": meta.get("synced_at_iso"),
        }
        if meta.get("warning"):
            out["sync_warning"] = meta["warning"]
        return out


@lru_cache(maxsize=1)
def get_inventory_store() -> InventoryStore:
    return InventoryStore(config.INVENTORY_DB_PATH)
