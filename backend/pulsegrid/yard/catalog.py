"""厂站间隔树。一个厂站一个公共地址，点号落在间隔上。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

YX_TYPES = {1, 2, 30}
YX2_TYPES = {3, 4, 31}
YC_TYPES = {5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 32, 33, 34, 35, 36, 37}
YK_TYPES = {45, 46, 47, 48, 49, 50, 51, 58, 59, 60, 61, 62, 63, 64}


def kind_accepts(kind: str, type_id: int) -> bool:
    if kind == "yx":
        return type_id in YX_TYPES
    if kind == "yx2":
        return type_id in YX2_TYPES
    if kind == "yc":
        return type_id in YC_TYPES
    if kind == "yk":
        return type_id in YK_TYPES
    return False


def _optional_float(value):
    if value is None or value == "":
        return None
    return float(value)


@dataclass
class Point:
    ioa: int
    name: str
    kind: str
    unit: str
    low: float | None
    high: float | None

    def public(self) -> dict:
        return {"ioa": self.ioa, "name": self.name, "kind": self.kind, "unit": self.unit, "low": self.low, "high": self.high}


@dataclass
class Bay:
    code: str
    name: str
    voltage_kv: int
    points: dict[int, Point] = field(default_factory=dict)

    def public(self) -> dict:
        ordered = [self.points[key].public() for key in sorted(self.points)]
        return {"code": self.code, "name": self.name, "voltage_kv": self.voltage_kv, "points": ordered}


@dataclass(frozen=True)
class IoaRange:
    low: int
    high: int
    label: str = ""

    def contains(self, ioa: int) -> bool:
        return self.low <= ioa <= self.high

    def public(self) -> dict:
        return {"low": self.low, "high": self.high, "label": self.label}


@dataclass
class Station:
    code: str
    name: str
    region: str
    common_addr: int
    link_phase: str
    k_max: int
    w_max: int
    bays: list[Bay]
    ioa_ranges: list[IoaRange] = field(default_factory=list)

    def public(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "region": self.region,
            "common_addr": self.common_addr,
            "link_phase": self.link_phase,
            "k_max": self.k_max,
            "w_max": self.w_max,
            "ioa_ranges": [item.public() for item in self.ioa_ranges],
            "bays": [bay.public() for bay in self.bays],
        }


class IoaCheck:
    """IOA 合法性裁决结果（地址量程面与点表面共用同一份结论）。"""

    def __init__(
        self,
        ok: bool,
        code: str,
        detail: str,
        bay_code: str,
        bay: Bay | None,
        point: Point | None,
    ):
        self.ok = ok
        self.code = code
        self.detail = detail
        self.bay_code = bay_code
        self.bay = bay
        self.point = point


class YardBook:
    def __init__(self, stations: list[Station]):
        self.stations = stations
        self.by_ca: dict[int, Station] = {}
        self.points: dict[tuple[int, int], tuple[Bay, Point]] = {}
        for station in stations:
            if station.common_addr in self.by_ca:
                raise RuntimeError(f"公共地址重复: {station.common_addr}")
            self.by_ca[station.common_addr] = station
            for bay in station.bays:
                for point in bay.points.values():
                    key = (station.common_addr, point.ioa)
                    if key in self.points:
                        raise RuntimeError(f"点号重复: CA{station.common_addr} IOA{point.ioa}")
                    self.points[key] = (bay, point)

    def has_ca(self, common_addr: int) -> bool:
        return common_addr in self.by_ca

    def peer_name(self, common_addr: int) -> str:
        station = self.by_ca.get(common_addr)
        if station is None:
            return f"公共地址{common_addr}"
        return f"{station.name}远动"

    def phase_of(self, common_addr: int) -> str:
        station = self.by_ca.get(common_addr)
        if station is None:
            return "传输中"
        return station.link_phase

    def window_of(self, common_addr: int) -> tuple[int, int]:
        station = self.by_ca.get(common_addr)
        if station is None:
            return 12, 8
        return station.k_max, station.w_max

    def point_at(self, common_addr: int, ioa: int) -> Point | None:
        found = self.points.get((common_addr, ioa))
        if found is None:
            return None
        return found[1]

    def ranges_of(self, common_addr: int) -> list[IoaRange]:
        station = self.by_ca.get(common_addr)
        return list(station.ioa_ranges) if station is not None else []

    def range_label_for(self, common_addr: int, ioa: int) -> str:
        for item in self.ranges_of(common_addr):
            if item.contains(ioa):
                return item.label or f"{item.low}-{item.high}"
        return ""

    def classify_ioa(self, common_addr: int, ioa: int) -> "IoaCheck":
        """IOA 三道同源闸门：厂站存在 → 地址量程区间 → 间隔点表登记。

        任一不过都判定 IOA_OOB；只有点表登记的地址才允许进入正式测点。
        """
        station = self.by_ca.get(common_addr)
        if station is None:
            return IoaCheck(False, "CA_UNKNOWN", f"公共地址{common_addr}不在厂站间隔树", "", None, None)
        if ioa == 0:
            # IOA=0 为广播/全局地址，不对应具体测点，监控帧不得写测点。
            return IoaCheck(False, "IOA_OOB", f"IOA 0 为广播地址，不对应任何间隔测点", station.code, None, None)
        ranges = station.ioa_ranges
        if ranges and not any(item.contains(ioa) for item in ranges):
            span = "、".join(f"[{item.low},{item.high}]" for item in ranges)
            return IoaCheck(
                False,
                "IOA_OOB",
                f"IOA {ioa} 超出{station.name}合法地址量程 {span}",
                station.code,
                None,
                None,
            )
        found = self.points.get((common_addr, ioa))
        if found is None:
            detail = f"IOA {ioa} 在{station.name}量程内但未登记到间隔点表" if ranges else f"IOA {ioa} 不在{station.name}间隔点表内"
            return IoaCheck(False, "IOA_OOB", detail, station.code, None, None)
        bay, point = found
        return IoaCheck(True, "", "", bay.code, bay, point)

    def allow(self, common_addr: int, ioa: int, direction: str) -> tuple[bool, str, str]:
        if ioa == 0 and direction != "monitor":
            return True, "", self.by_ca.get(common_addr).code if common_addr in self.by_ca else ""
        check = self.classify_ioa(common_addr, ioa)
        if not check.ok:
            return False, check.code, check.bay_code
        return True, "", check.bay_code

    def peer_rows(self) -> list[dict]:
        rows = [{"common_addr": 0, "peer_name": "链路广播", "phase": "传输中", "k_max": 12, "w_max": 8}]
        for station in self.stations:
            rows.append(
                {
                    "common_addr": station.common_addr,
                    "peer_name": f"{station.name}远动",
                    "phase": station.link_phase,
                    "k_max": station.k_max,
                    "w_max": station.w_max,
                }
            )
        return rows

    def to_tree(self) -> dict:
        return {"stations": [station.public() for station in self.stations]}

    @classmethod
    def load(cls, path: Path) -> "YardBook":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        stations: list[Station] = []
        for item in raw["stations"]:
            bays: list[Bay] = []
            for bay_raw in item["bays"]:
                points: dict[int, Point] = {}
                for point_raw in bay_raw["points"]:
                    point = Point(
                        ioa=int(point_raw["ioa"]),
                        name=str(point_raw["name"]),
                        kind=str(point_raw["kind"]),
                        unit=str(point_raw.get("unit") or ""),
                        low=_optional_float(point_raw.get("low")),
                        high=_optional_float(point_raw.get("high")),
                    )
                    points[point.ioa] = point
                bays.append(Bay(str(bay_raw["code"]), str(bay_raw["name"]), int(bay_raw["voltage_kv"]), points))
            ranges: list[IoaRange] = []
            for range_raw in item.get("ioa_ranges") or []:
                low = int(range_raw["low"])
                high = int(range_raw["high"])
                if low > high or low < 0 or high > 0xFFFFFF:
                    raise RuntimeError(f"厂站{item.get('code')} IOA量程非法: {range_raw}")
                ranges.append(IoaRange(low, high, str(range_raw.get("label") or "")))
            stations.append(
                Station(
                    code=str(item["code"]),
                    name=str(item["name"]),
                    region=str(item.get("region") or ""),
                    common_addr=int(item["common_addr"]),
                    link_phase=str(item.get("link_phase") or "传输中"),
                    k_max=int(item.get("k_max") or 12),
                    w_max=int(item.get("w_max") or 8),
                    bays=bays,
                    ioa_ranges=ranges,
                )
            )
        if not stations:
            raise RuntimeError("间隔树为空")
        return cls(stations)
