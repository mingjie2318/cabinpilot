"""Artifact 外置存储。

原则：**完整结果落盘，上下文只留结论**。工具返回的大 JSON 塞进上下文，既贵
又会把关键信息稀释掉（模型更容易忘掉用户约束）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Artifact:
    artifact_id: str
    kind: str
    path: Path
    sha256: str
    size: int

    def ref(self) -> dict[str, Any]:
        return {"artifact_id": self.artifact_id, "kind": self.kind, "size": self.size}


class ArtifactStore:
    """按 run 分目录，文件名带内容 hash 前缀，重复写入天然可去重。"""

    def __init__(self, root: Path, run_id: str) -> None:
        self.dir = Path(root) / run_id
        self.dir.mkdir(parents=True, exist_ok=True)

    def put(self, kind: str, payload: Any) -> Artifact:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        encoded = raw.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        artifact_id = f"a-{digest[:10]}"
        path = self.dir / f"{kind}-{digest}.json"
        if path.exists():
            if path.read_text(encoding="utf-8") != raw:
                raise RuntimeError(f"Artifact 哈希冲突: {path}")
        else:
            path.write_text(raw, encoding="utf-8")
        return Artifact(
            artifact_id=artifact_id,
            kind=kind,
            path=path,
            sha256=digest,
            size=len(encoded),
        )

    def load(self, path: Path | str) -> Any:
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def list(self) -> list[Path]:
        return sorted(self.dir.glob("*.json"))
