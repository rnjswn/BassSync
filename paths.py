# D:\Bass\paths.py
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "basssync.db"
CACHE_DIR = BASE_DIR / "cache"
SCORES_DIR = BASE_DIR / "scores"
PROJECTS_DIR = BASE_DIR / "projects"

# 프로젝트 하위에 생성될 표준 서브폴더 목록
PROJECT_SUBDIRS = (
    "cache",
    "tab_extraction",
    "tab_measure_mapping",
    "tab_timing",
    "tab_rendering",
    "vocal_extraction",
    "vocal_timing",
    "score_structure",
    "score_timeline",
)

def get_project_paths(project_id: str) -> dict[str, Path]:
    """곡별 프로젝트 폴더와 모든 하위 경로를 반환하고, 없으면 생성합니다."""
    root = PROJECTS_DIR / project_id
    paths = {"root": root, "manifest": root / "basssync_project.json"}
    root.mkdir(parents=True, exist_ok=True)

    for name in PROJECT_SUBDIRS:
        sub = root / name
        sub.mkdir(parents=True, exist_ok=True)
        paths[name] = sub

    return paths