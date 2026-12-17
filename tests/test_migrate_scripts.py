"""Scripts de migração SQLite <-> PostgreSQL (tools/migrate_*.py).

Sem Postgres na suíte, a origem do migrate_to_sqlite é outro SQLite: o que se
testa é o plano de tabelas/colunas e a cópia completa, que não dependem do backend.
"""

import datetime
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from sqlalchemy import BigInteger, Boolean, Date, DateTime, Float, Integer, create_engine, insert

from database import Base

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import migrate_common as mc  # noqa: E402


def _dummy(col, i):
    t = col.type
    if isinstance(t, Boolean):
        return i % 2 == 0
    if isinstance(t, (Integer, BigInteger)):
        return i + 1
    if isinstance(t, Float):
        return i + 0.5
    if isinstance(t, DateTime):
        return datetime.datetime(2026, 1, 1) + datetime.timedelta(minutes=i)
    if isinstance(t, Date):
        return datetime.date(2026, 1, 1) + datetime.timedelta(days=i)
    n = getattr(t, "length", None)
    s = f"{col.name}-{i}"
    return s.rjust(n, "0")[:n] if n else s


def _seed(path: Path, rows_per_table: dict[str, int]) -> None:
    """Uma linha válida (FKs incluídas) por índice em todas as tabelas do schema."""
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    vals = {}
    with eng.begin() as c:
        for tbl in Base.metadata.sorted_tables:
            rows = []
            for i in range(rows_per_table.get(tbl.name, 3)):
                r = {}
                for col in tbl.columns:
                    fks = list(col.foreign_keys)
                    if fks:
                        ref = vals[(fks[0].column.table.name, fks[0].column.name)]
                        r[col.name] = ref[i % len(ref)]
                    else:
                        r[col.name] = _dummy(col, i)
                rows.append(r)
            c.execute(insert(tbl), rows)
            for col in tbl.columns:
                vals[(tbl.name, col.name)] = [r[col.name] for r in rows]
    eng.dispose()


def _dump(path: Path) -> dict[str, list[str]]:
    con = sqlite3.connect(path)
    out = {}
    for t in Base.metadata.tables:
        cols = ", ".join(f'"{c.name}"' for c in Base.metadata.tables[t].columns)
        out[t] = sorted(map(repr, con.execute(f'SELECT {cols} FROM "{t}"')))
    con.close()
    return out


def _run(script: str, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "tools" / script), *args],
        input=stdin, capture_output=True, text=True, env=os.environ.copy(), timeout=120,
    )


def test_plan_covers_every_model_table_in_fk_order():
    tables, missing, unknown = mc.plan_tables(
        Base.metadata, list(Base.metadata.tables) + ["sqlite_sequence", "oauth_legacy"])
    assert set(tables) == set(Base.metadata.tables)
    assert {"users", "api_keys", "server_folders", "media_info"} <= set(tables)
    assert missing == []
    assert unknown == ["oauth_legacy"]
    pos = {t: i for i, t in enumerate(tables)}
    for t in Base.metadata.sorted_tables:
        for fk in t.foreign_keys:
            assert pos[fk.column.table.name] < pos[t.name], (t.name, fk.column.table.name)


def test_integer_pk_tables_include_users_and_api_keys():
    seq = mc.integer_pk_tables(Base.metadata)
    assert {"users", "api_keys", "backup_versions", "version_files"} <= set(seq)
    assert "file_contents" not in seq  # PK é sha256


def test_migrate_to_sqlite_copies_all_tables(tmp_path):
    src, dst = tmp_path / "src.db", tmp_path / "dst.db"
    # mais de um lote (BATCH_SIZE=500) nas tabelas grandes
    _seed(src, {"file_contents": 1100, "version_files": 1050})

    dry = _run("migrate_to_sqlite.py", "--postgres", f"sqlite:///{src}", "--sqlite", str(dst), "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert not dst.exists(), "dry-run não deve criar o arquivo de destino"

    res = _run("migrate_to_sqlite.py", "--postgres", f"sqlite:///{src}", "--sqlite", str(dst))
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PRAGMA integrity_check: ok" in res.stdout
    assert _dump(src) == _dump(dst)

    again = _run("migrate_to_sqlite.py", "--postgres", f"sqlite:///{src}", "--sqlite", str(dst), stdin="s\n")
    assert again.returncode == 0, again.stdout + again.stderr
    assert _dump(src) == _dump(dst)


def test_migrate_to_postgres_copies_all_tables(tmp_path):
    src, dst = tmp_path / "src.db", tmp_path / "dst.db"
    _seed(src, {"version_files": 600})
    res = _run("migrate_to_postgres.py", "--sqlite", str(src), "--postgres", f"sqlite:///{dst}")
    # o reset de sequences só existe no Postgres e falha aqui, por tabela, sem abortar
    assert res.returncode == 0, res.stdout + res.stderr
    assert _dump(src) == _dump(dst)


def test_extra_source_column_asks_before_dropping(tmp_path):
    src, dst = tmp_path / "src.db", tmp_path / "dst.db"
    _seed(src, {})
    con = sqlite3.connect(src)
    con.execute("ALTER TABLE users ADD COLUMN legado TEXT")
    con.commit()
    con.close()
    res = _run("migrate_to_sqlite.py", "--postgres", f"sqlite:///{src}", "--sqlite", str(dst), stdin="n\n")
    assert "DESCARTADAS: legado" in res.stdout
    assert "Migração cancelada" in res.stdout
