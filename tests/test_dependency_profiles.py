from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _requirement_lines(name: str) -> set[str]:
    return {
        line.strip()
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def test_full_install_includes_all_supported_profiles():
    assert _requirement_lines("requirements.txt") == {
        "-r requirements-base.txt",
        "-r requirements-mcp.txt",
        "-r requirements-training.txt",
    }


def test_ci_profile_excludes_optional_heavy_dependencies():
    ci_lines = _requirement_lines("requirements-ci.txt")
    base_lines = _requirement_lines("requirements-base.txt")
    combined = "\n".join(sorted(ci_lines | base_lines)).lower()

    assert "-r requirements-base.txt" in ci_lines
    assert any(line.startswith(("pytest>=", "pytest==")) for line in ci_lines)
    for package in (
        "torch",
        "einops",
        "huggingface_hub",
        "safetensors",
        "mcp",
        "lightgbm",
    ):
        assert package not in combined


def test_model_workflow_tracks_model_paths_and_dependencies():
    workflow = (ROOT / ".github/workflows/model-tests.yml").read_text(
        encoding="utf-8"
    )

    assert "strategy/first_limit_alpha/train_sequence.py" in workflow
    assert "requirements*.txt" in workflow
    assert "requirements-ci.txt" in workflow
    assert "torch" in workflow
    assert "-k sequence" in workflow
    assert sorted(p.name for p in ROOT.glob("requirements*.txt")) == [
        "requirements-base.txt",
        "requirements-ci.txt",
        "requirements-mcp.txt",
        "requirements-training.txt",
        "requirements.txt",
    ]


def test_core_service_lazy_loads_torch_sequence_backend():
    service = (ROOT / "app/services/first_limit_alpha_service.py").read_text(
        encoding="utf-8"
    )

    import_line = "from strategy.first_limit_alpha.train_sequence import FirstLimitSequenceTrainer"
    assert service.index(import_line) > service.index("def train_sequence(")


def test_postgresql_runtime_dependencies_and_infra_contracts():
    base_lines = _requirement_lines("requirements-base.txt")
    assert any(line.startswith("psycopg[binary]==") for line in base_lines)
    assert any(line.startswith("psycopg-pool==") for line in base_lines)

    # Docker Compose: postgres:16-alpine runs over internal network only (never binds host 5432).
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    compose_code = "\n".join(
        line for line in compose.splitlines() if not line.lstrip().startswith("#")
    )
    assert "image: postgres:16-alpine" in compose_code
    assert "alpha_pg_data:/var/lib/postgresql/data" in compose_code
    assert "condition: service_healthy" in compose_code
    assert "5432:5432" not in compose_code

    # All 3 CI workflows provision a postgres:16-alpine service with DATABASE_URL & TEST_DATABASE_URL.
    for wf in ("tests.yml", "e2e.yml", "model-tests.yml"):
        text = (ROOT / ".github" / "workflows" / wf).read_text(encoding="utf-8")
        assert "postgres:16-alpine" in text, f"{wf} missing postgres:16-alpine service"
        assert "DATABASE_URL:" in text, f"{wf} missing DATABASE_URL"
        assert "TEST_DATABASE_URL:" in text, f"{wf} missing TEST_DATABASE_URL"
        assert "pg_isready" in text, f"{wf} missing pg_isready healthcheck"
