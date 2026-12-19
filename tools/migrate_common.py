"""
migrate_common.py — partes compartilhadas por migrate_to_postgres.py e
migrate_to_sqlite.py.

O que migrar vem sempre do schema do servidor (database.Base.metadata), nunca de
uma lista fixa: a lista fixa antiga parou na v7.6 e deixava de fora users,
api_keys, server_folders etc. — quem migrava ficava sem login.
"""

import os
import sys

from sqlalchemy import Integer, inspect

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

# Tabelas internas do SQLite que não são dados do NestVault
_SQLITE_INTERNAL_PREFIX = "sqlite_"


def load_metadata():
    """Importa o schema do servidor. O import lê o config.json do servidor."""
    from database import Base
    return Base.metadata


def plan_tables(metadata, src_tables) -> tuple[list[str], list[str], list[str]]:
    """Retorna (a_migrar, ausentes_na_origem, desconhecidas_na_origem).

    a_migrar segue metadata.sorted_tables: pais antes de filhos (foreign keys).
    """
    src = set(src_tables)
    ordered = [t.name for t in metadata.sorted_tables]
    to_migrate = [t for t in ordered if t in src]
    missing = [t for t in ordered if t not in src]
    unknown = sorted(
        t for t in src
        if t not in metadata.tables and not t.startswith(_SQLITE_INTERNAL_PREFIX)
    )
    return to_migrate, missing, unknown


def destination_columns(dst_engine, metadata, table: str) -> list[str]:
    """Colunas do destino: as reais, se a tabela já existe; senão as do modelo
    (create_all vai criá-la assim)."""
    insp = inspect(dst_engine)
    if insp.has_table(table):
        return [c["name"] for c in insp.get_columns(table)]
    return [c.name for c in metadata.tables[table].columns]


def plan_columns(src_engine, dst_engine, metadata, tables) -> dict[str, dict]:
    """Para cada tabela: colunas a copiar (origem ∩ destino, na ordem da origem)
    e colunas da origem que o destino não tem (seriam descartadas)."""
    src_insp = inspect(src_engine)
    plan = {}
    for table in tables:
        src_cols = [c["name"] for c in src_insp.get_columns(table)]
        dst_cols = set(destination_columns(dst_engine, metadata, table))
        plan[table] = {
            "columns": [c for c in src_cols if c in dst_cols],
            "dropped": [c for c in src_cols if c not in dst_cols],
        }
    return plan


def integer_pk_tables(metadata) -> list[str]:
    """Tabelas com PK inteira única chamada id — as que têm sequence no Postgres."""
    out = []
    for t in metadata.sorted_tables:
        pk = list(t.primary_key.columns)
        if len(pk) == 1 and pk[0].name == "id" and isinstance(pk[0].type, Integer):
            out.append(t.name)
    return out


def report_plan(direction: str, missing, unknown, col_plan) -> bool:
    """Imprime avisos do plano. Retorna True se alguma coluna seria descartada."""
    if missing:
        print(f"  Tabelas do schema ausentes na origem (ficam vazias): {', '.join(missing)}")
    if unknown:
        print(f"  Tabelas da origem fora do schema atual (ignoradas): {', '.join(unknown)}")
    dropped_any = False
    for table, p in col_plan.items():
        if p["dropped"]:
            dropped_any = True
            print(f"  ⚠️  [{table}] colunas da origem que o destino ({direction}) não tem "
                  f"— serão DESCARTADAS: {', '.join(p['dropped'])}")
    if dropped_any:
        print("     O destino tem schema mais antigo. Para não perder essas colunas, use um\n"
              "     destino novo, ou inicie o servidor uma vez apontado para ele (o init_db\n"
              "     adiciona as colunas que faltam) e rode a migração de novo.")
    return dropped_any


def confirm(question: str) -> bool:
    return input(f"   {question} [s/N] ").strip().lower() == "s"
