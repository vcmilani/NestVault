#!/usr/bin/env python3
"""
migrate_to_sqlite.py — NestVault v10.6
Migra todos os dados de um banco PostgreSQL de volta para SQLite.

Uso:
    python migrate_to_sqlite.py \
        --postgres postgresql://nestvault:senha@localhost/nestvault \
        --sqlite   /caminho/para/backup_restored.db

As tabelas e colunas vêm do schema do servidor (server/database.py), em ordem de
foreign keys. Pare o servidor antes: a leitura é feita num snapshot único
(REPEATABLE READ), e o que for gravado depois dele não entra.

O script é idempotente: registros já existentes no destino são ignorados
(INSERT OR IGNORE). Pode ser re-executado com segurança. Use um arquivo SQLite
NOVO: em cima de um banco antigo, as linhas que já existem lá não são atualizadas.
"""

import argparse
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import NullPool

import migrate_common as mc

BATCH_SIZE = 500


def _apply_wal_pragmas(dst_engine):
    """WAL e parâmetros de performance no SQLite de destino (journal_mode persiste
    no arquivo; os demais valem só para a conexão de carga)."""
    with dst_engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
        conn.commit()


def _count(conn, table: str) -> int:
    return conn.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar()


def _migrate_table(src_conn, dst_conn, table: str, columns: list[str]) -> tuple[int, int]:
    """Copia a tabela num único cursor de streaming. Retorna (lidas, inseridas).

    Sem LIMIT/OFFSET: sem ORDER BY o Postgres não garante a mesma ordem entre
    consultas (linhas podiam sumir), e o OFFSET fica quadrático em version_files.
    """
    total = _count(src_conn, table)
    if total == 0:
        print(f"  [{table}] vazia — pulando")
        return 0, 0

    cols_sql = ", ".join(f'"{c}"' for c in columns)
    placeholders = ", ".join(f":{c}" for c in columns)
    insert_sql = text(f'INSERT OR IGNORE INTO "{table}" ({cols_sql}) VALUES ({placeholders})')

    result = src_conn.execution_options(stream_results=True).execute(
        text(f'SELECT {cols_sql} FROM "{table}"')
    )
    read = inserted = 0
    for rows in result.partitions(BATCH_SIZE):
        batch = [dict(zip(columns, r)) for r in rows]
        res = dst_conn.execute(insert_sql, batch)
        dst_conn.commit()
        read += len(rows)
        inserted += max(res.rowcount or 0, 0)
        print(f"  [{table}] {read}/{total}", end="\r", flush=True)

    ignored = read - inserted
    suffix = f" ({ignored} já existiam)" if ignored else ""
    print(f"  [{table}] {read}/{total} OK{suffix}          ")
    return read, inserted


def main():
    parser = argparse.ArgumentParser(
        description="Migra dados do NestVault de PostgreSQL para SQLite"
    )
    parser.add_argument("--postgres", required=True, help="URL de conexão PostgreSQL (postgresql://...)")
    parser.add_argument("--sqlite",   required=True, help="Caminho para o arquivo .db SQLite de destino")
    parser.add_argument("--dry-run",  action="store_true",
                        help="Verifica conexões e mostra o plano; não grava nada no destino")
    args = parser.parse_args()

    print("\n[1/5] Conectando ao PostgreSQL")
    try:
        src_engine = create_engine(args.postgres, pool_pre_ping=True)
        with src_engine.connect() as _:
            pass
    except Exception as e:
        print(f"ERRO ao conectar ao PostgreSQL: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"[2/5] SQLite de destino: {args.sqlite}"
          + ("" if os.path.exists(args.sqlite) else " (novo)"))
    if args.dry_run and not os.path.exists(args.sqlite):
        # Não cria o arquivo no dry-run: planeja contra uma base em memória vazia
        dst_engine = create_engine("sqlite://", poolclass=NullPool)
    else:
        dst_engine = create_engine(
            f"sqlite:///{args.sqlite}",
            connect_args={"check_same_thread": False},
            poolclass=NullPool,
        )

    metadata = mc.load_metadata()
    src_tables = inspect(src_engine).get_table_names()
    tables, missing, unknown = mc.plan_tables(metadata, src_tables)
    print(f"[3/5] {len(tables)} tabela(s) do schema a migrar: {', '.join(tables)}")
    col_plan = mc.plan_columns(src_engine, dst_engine, metadata, tables)
    dropped_any = mc.report_plan("SQLite", missing, unknown, col_plan)

    # Snapshot único do Postgres: contagens e cópias enxergam o mesmo estado
    src_opts = {"isolation_level": "REPEATABLE READ"} if src_engine.dialect.name == "postgresql" else {}

    with src_engine.connect().execution_options(**src_opts) as src_conn, \
         dst_engine.connect() as dst_conn:

        dst_existing = set(inspect(dst_engine).get_table_names())
        existing_rows = sum(_count(dst_conn, t) for t in tables if t in dst_existing)

        if args.dry_run:
            print("\n[dry-run] Linhas na origem:")
            for t in tables:
                print(f"  {t:<30} {_count(src_conn, t):>10}")
            if existing_rows:
                print(f"\n  O destino já contém {existing_rows} registros.")
            print("\n[dry-run] Conexões OK. Nada foi gravado.")
            return

        if dropped_any and not mc.confirm("Continuar descartando essas colunas?"):
            print("Migração cancelada.")
            sys.exit(0)

        if existing_rows > 0:
            print(f"\n⚠️  O arquivo SQLite já contém {existing_rows} registros.")
            if not mc.confirm("Continuar mesmo assim? Duplicatas serão ignoradas, não atualizadas."):
                print("Migração cancelada.")
                sys.exit(0)

        print("[4/5] Criando schema no SQLite e configurando WAL...")
        metadata.create_all(bind=dst_engine)
        _apply_wal_pragmas(dst_engine)
        # create_all pode ter criado tabelas: refaz o plano de colunas contra o destino real
        col_plan = mc.plan_columns(src_engine, dst_engine, metadata, tables)

        print(f"\n[5/5] Iniciando migração — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        t0 = time.time()
        summary: dict[str, tuple[int, int] | None] = {}

        for table in tables:
            try:
                summary[table] = _migrate_table(src_conn, dst_conn, table, col_plan[table]["columns"])
            except Exception as e:
                try:
                    dst_conn.rollback()
                except Exception:
                    pass
                print(f"  [{table}] ERRO: {str(e).splitlines()[0]}")
                summary[table] = None

        integrity = [r[0] for r in dst_conn.execute(text("PRAGMA integrity_check")).fetchall()]
        fk_violations = dst_conn.execute(text("PRAGMA foreign_key_check")).fetchall()

    elapsed = time.time() - t0

    print("\n" + "=" * 60)
    print(f"Migração concluída em {elapsed:.1f}s\n")
    total_read = total_ins = 0
    errors = 0
    for table, res in summary.items():
        if res is None:
            errors += 1
            print(f"  {table:<30} {'ERRO':>10}")
        else:
            read, ins = res
            total_read += read
            total_ins += ins
            print(f"  {table:<30} {read:>10} lidas  {ins:>10} inseridas")
    print("-" * 60)
    print(f"  {'TOTAL':<30} {total_read:>10} lidas  {total_ins:>10} inseridas")
    print("=" * 60)

    ok_integrity = integrity == ["ok"]
    print(f"\nPRAGMA integrity_check: {'ok' if ok_integrity else '; '.join(integrity[:5])}")
    print(f"PRAGMA foreign_key_check: {len(fk_violations)} violação(ões)")
    if fk_violations:
        by_table: dict[str, int] = {}
        for row in fk_violations:
            by_table[row[0]] = by_table.get(row[0], 0) + 1
        for t, n in sorted(by_table.items()):
            print(f"  {t}: {n}")

    if errors or not ok_integrity:
        print("\n❌ Houve erros — não troque o servidor para este arquivo antes de investigar.")
        sys.exit(1)

    print("\n✅ Pronto! Para usar o SQLite, em server/config.json (ou Configurações → Banco de dados):")
    print('   deixe database.url = "" e database.path apontando para:')
    print(f"   {os.path.abspath(args.sqlite)}")
    print("   e reinicie o NestVault.")


if __name__ == "__main__":
    main()
