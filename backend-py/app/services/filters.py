from __future__ import annotations

import posixpath

SKIP_DIR_PARTS = frozenset({
    "node_modules", ".git", "dist", "build", "target", ".next",
    "vendor", "__pycache__", ".idea", ".vscode", "coverage", "out",
    "cache", ".cache", "graphify-out",
})

ALLOWED_EXTENSIONS = frozenset({
    "java", "kt", "kts", "scala",
    "ts", "tsx", "js", "jsx", "mjs", "cjs",
    "py", "go", "rs", "rb", "php",
    "c", "h", "cpp", "hpp", "cs",
    "swift", "m", "mm",
    "md", "mdx", "txt",
    "yml", "yaml", "json", "toml", "xml",
    "properties", "gradle", "sql",
    "sh", "bash", "zsh",
    "tf", "dockerfile", "makefile",
    "html", "css", "scss", "sass",
    "vue", "svelte",
})

SKIP_FILENAMES = frozenset({
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "composer.lock",
    "cargo.lock",
    "poetry.lock",
    "uv.lock",
})


def is_eligible_code_file(file_path: str, size_bytes: int, max_file_bytes: int) -> bool:
    if not file_path or not file_path.strip() or size_bytes > max_file_bytes:
        return False
    norm = file_path.replace("\\", "/")
    lower = norm.lower()
    base = posixpath.basename(lower)

    # Explicitly allow GitHub Actions workflow YAML files inside .github/workflows/
    is_gh_workflow = (
        lower.startswith(".github/workflows/") or "/.github/workflows/" in lower
    ) and (base.endswith(".yml") or base.endswith(".yaml"))

    if not is_gh_workflow:
        for part in lower.split("/"):
            if part in SKIP_DIR_PARTS:
                return False
            if part.startswith(".") and len(part) > 1:
                return False

    if base in SKIP_FILENAMES:
        return False
    if base.startswith(".") or base.endswith(".min.js") or base.endswith(".min.css"):
        return False
    if base in ("dockerfile", "makefile") or base.startswith("dockerfile."):
        return True

    dot = base.rfind(".")
    if dot < 0:
        return False
    return base[dot + 1 :] in ALLOWED_EXTENSIONS


def detect_language(file_path: str) -> str:
    lower = file_path.replace("\\", "/").lower()
    base = posixpath.basename(lower)
    if base == "dockerfile" or base.startswith("dockerfile."):
        return "dockerfile"
    if base == "makefile":
        return "makefile"
    dot = base.rfind(".")
    return base[dot + 1 :] if dot >= 0 else "text"


def is_iac_repo_path(file_path: str) -> bool:
    lower = file_path.replace("\\", "/").lower()
    base = posixpath.basename(lower)
    return (
        base.endswith(".tf")
        or base == "dockerfile"
        or base.startswith("dockerfile.")
        or "docker-compose" in base
        or "compose.yml" in base
        or "compose.yaml" in base
        or ".github/workflows/" in lower
        or base == "render.yaml"
    )
