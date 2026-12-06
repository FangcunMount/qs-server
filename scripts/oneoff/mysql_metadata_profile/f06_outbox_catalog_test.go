package main

import (
	"bytes"
	"context"
	"database/sql/driver"
	"encoding/json"
	"strings"
	"testing"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/go-sql-driver/mysql"
)

const f06FixtureRetained = "fixture_retained"

func f06TestBinding() (connection, binding) {
	c := fixtureConnection
	c.Database = "qs"
	b := fixtureBinding()
	b.Expected = hashText(c.Host, "3306", c.Database, fixtureUUID)
	return c, b
}

func f06TestIdentity(id int64) *sqlmock.Rows {
	return readinessRowsFixture(7, []any{id, fixtureUUID, "qs", "8.0.36", "NONE", 1, "ON"})
}

func f06TestPrefix(m sqlmock.Sqlmock) {
	m.ExpectQuery(readinessIdentitySQL).WillReturnRows(f06TestIdentity(10))
	m.ExpectQuery(currentSQL).WillReturnRows(grants(positive()))
	m.ExpectQuery(readinessMigrationSQL).WillReturnRows(readinessRowsFixture(2, []any{111, false}))
}

func TestF06CatalogUsesFixedQueriesAndEmitsNoPrivateCatalogRows(t *testing.T) {
	for _, base := range []string{"qs", "other_schema"} {
		t.Run(base, func(t *testing.T) {
			db, mock := readinessMock(t)
			cfg, bound := f06TestBinding()
			f06TestPrefix(mock)
			values := map[string][][]any{
				"objects":                 {{"qs_rm_outbox_history", "VIEW", nil}, {f06FixtureRetained, "BASE TABLE", "InnoDB"}},
				"view_options":            {{"qs_rm_outbox_history", "INVOKER", "NO", strings.Repeat("c", 64)}},
				"owned_view_dependencies": {{base, f06FixtureRetained}},
				"mdl_instrument":          {{"YES"}}, "mdl_losses": {{"0"}},
				"definition_visibility": {{"0", "1"}},
				"mdl": {
					{f06FixtureRetained, "SHARED", "TRANSACTION", "GRANTED", "11"},
					{f06FixtureRetained, "EXCLUSIVE", "TRANSACTION", "PENDING", "22"},
				},
				"routines": {{fixtureSecret, "private_routine_name", "PROCEDURE", strings.Repeat("d", 64)}},
			}
			for _, q := range f06CatalogQueries {
				args := make([]driver.Value, q.binds)
				for i := range args {
					args[i] = f06FixtureRetained
				}
				mock.ExpectQuery(q.sql + " LIMIT 1001").WithArgs(args...).WillReturnRows(readinessRowsFixture(q.width, values[q.name]...))
			}
			mock.ExpectQuery("SELECT CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED)").WillReturnRows(readinessRowsFixture(1, []any{"1796450000000000"}))
			mock.ExpectQuery(readinessIdentitySQL).WillReturnRows(f06TestIdentity(10))
			receipt := probeF06Catalog(context.Background(), db, cfg, bound, f06FixtureRetained)
			if !receipt.Complete || !receipt.ReadOnly || !receipt.CatalogOnly || receipt.FreezeVerified ||
				receipt.ObservationsAtomic || receipt.QueryCount != len(f06CatalogQueries)+5 ||
				receipt.ConnectionReleased == nil || !*receipt.ConnectionReleased {
				t.Fatal("unexpected catalog result", receipt)
			}
			got := receipt.Measurements
			if got.MySQLVersion != 111 || got.MySQLDirty || got.ExpectedViewShape != (base == "qs") ||
				got.MDLStatus["granted"] != 1 || got.MDLStatus["pending"] != 1 ||
				got.Catalogs["routines"].Count != 1 || got.UnseenEvents != 1 ||
				got.CurrentGrantsSHA256 == "" || got.SampledAtMicros == 0 {
				t.Fatal("unexpected observations", got)
			}
			raw, err := json.Marshal(receipt)
			if err != nil {
				t.Fatal(err)
			}
			for _, private := range []string{fixtureSecret, fixtureUUID, f06FixtureRetained, "private_routine_name", "other_schema", "fixture_user"} {
				if bytes.Contains(raw, []byte(private)) {
					t.Fatal("catalog returned a private source value")
				}
			}
		})
	}
}

func TestF06CatalogRejectsPartialOrUnboundObservations(t *testing.T) {
	t.Run("wrong target", func(t *testing.T) {
		db, mock := readinessMock(t)
		cfg, bound := f06TestBinding()
		bound.Expected = strings.Repeat("f", 64)
		mock.ExpectQuery(readinessIdentitySQL).WillReturnRows(f06TestIdentity(10))
		r := probeF06Catalog(context.Background(), db, cfg, bound, f06FixtureRetained)
		if r.Complete || r.QueryCount != 1 || r.Measurements != nil || r.ErrorCategory != "target_hash_mismatch" {
			t.Fatal(r)
		}
	})
	t.Run("query denied", func(t *testing.T) {
		db, mock := readinessMock(t)
		cfg, bound := f06TestBinding()
		f06TestPrefix(mock)
		first := f06CatalogQueries[0]
		mock.ExpectQuery(first.sql + " LIMIT 1001").WithArgs(f06FixtureRetained).WillReturnRows(readinessRowsFixture(3, []any{"rm_outbox", "BASE TABLE", "InnoDB"}))
		second := f06CatalogQueries[1]
		mock.ExpectQuery(second.sql + " LIMIT 1001").WithArgs(f06FixtureRetained).WillReturnError(&mysql.MySQLError{Number: 1142, Message: fixtureSecret})
		r := probeF06Catalog(context.Background(), db, cfg, bound, f06FixtureRetained)
		if r.Complete || r.Measurements != nil || r.ErrorCategory != "query_permission_denied" ||
			r.QueryMySQLNumber == nil || *r.QueryMySQLNumber != 1142 || r.FailureStage != "view_options" {
			t.Fatal(r)
		}
	})
}

func TestF06CatalogEntryRejectsUnreviewedRetainedNames(t *testing.T) {
	for _, input := range []string{"rm_outbox", "qs_rm_outbox_history", "retained;SELECT", "other.name", strings.Repeat("a", 65)} {
		var out bytes.Buffer
		code := run([]string{"--f06-outbox-catalog", input}, func(string) string { return "" }, &out)
		var got f06CatalogReceipt
		if json.Unmarshal(out.Bytes(), &got) != nil || code != 1 || got.Complete ||
			!got.CatalogOnly || got.QueryCount != 0 || got.RetainedNameSHA256 != "" {
			t.Fatal("invalid name entered the catalog probe", got)
		}
	}
}
