package main

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"regexp"
	"strconv"

	"github.com/FangcunMount/qs-server/internal/pkg/mysqltls"
	"github.com/go-sql-driver/mysql"
)

const f06TargetNames = "('rm_outbox','qs_rm_outbox_history',?)"

var f06RetainedName = regexp.MustCompile("^[a-z][a-z0-9_]{0,63}$")

type f06CatalogQuery struct {
	name  string
	sql   string
	width int
	binds int
}

// Only the proposed retained name varies. SQL and schema boundaries stay
// fixed, and dependency identities or bodies are not emitted by this reader.
var f06CatalogQueries = []f06CatalogQuery{
	{"objects", `SELECT TABLE_NAME,TABLE_TYPE,ENGINE FROM information_schema.TABLES
WHERE BINARY TABLE_SCHEMA=DATABASE() AND BINARY TABLE_NAME IN ` + f06TargetNames + ` ORDER BY TABLE_NAME`, 3, 1},
	{"view_options", `SELECT TABLE_NAME,SECURITY_TYPE,IS_UPDATABLE,SHA2(VIEW_DEFINITION,256) FROM information_schema.VIEWS
WHERE BINARY TABLE_SCHEMA=DATABASE() AND BINARY TABLE_NAME IN ` + f06TargetNames + ` ORDER BY TABLE_NAME`, 4, 1},
	{"owned_view_dependencies", `SELECT TABLE_SCHEMA,TABLE_NAME FROM information_schema.VIEW_TABLE_USAGE
WHERE BINARY VIEW_SCHEMA=DATABASE() AND BINARY VIEW_NAME='qs_rm_outbox_history' ORDER BY TABLE_SCHEMA,TABLE_NAME`, 2, 0},
	{"foreign_keys", `SELECT TABLE_SCHEMA,TABLE_NAME,CONSTRAINT_NAME,ORDINAL_POSITION,COLUMN_NAME,
REFERENCED_TABLE_SCHEMA,REFERENCED_TABLE_NAME,REFERENCED_COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE
WHERE REFERENCED_TABLE_NAME IS NOT NULL AND ((BINARY TABLE_SCHEMA=DATABASE() AND BINARY TABLE_NAME IN ` + f06TargetNames + `)
OR (BINARY REFERENCED_TABLE_SCHEMA=DATABASE() AND BINARY REFERENCED_TABLE_NAME IN ` + f06TargetNames + `))
ORDER BY TABLE_SCHEMA,TABLE_NAME,CONSTRAINT_NAME,ORDINAL_POSITION`, 8, 2},
	{"dependent_views", `SELECT VIEW_SCHEMA,VIEW_NAME,TABLE_NAME FROM information_schema.VIEW_TABLE_USAGE
WHERE BINARY TABLE_SCHEMA=DATABASE() AND BINARY TABLE_NAME IN ` + f06TargetNames + `
ORDER BY VIEW_SCHEMA,VIEW_NAME,TABLE_NAME`, 3, 1},
	{"triggers", `SELECT TRIGGER_SCHEMA,TRIGGER_NAME,EVENT_OBJECT_SCHEMA,EVENT_OBJECT_TABLE,SHA2(ACTION_STATEMENT,256)
FROM information_schema.TRIGGERS WHERE (BINARY EVENT_OBJECT_SCHEMA=DATABASE() AND BINARY EVENT_OBJECT_TABLE IN ` + f06TargetNames + `)
OR LOCATE('rm_outbox',LOWER(ACTION_STATEMENT))>0 OR LOCATE(?,LOWER(ACTION_STATEMENT))>0
ORDER BY TRIGGER_SCHEMA,TRIGGER_NAME`, 5, 2},
	{"routines", `SELECT ROUTINE_SCHEMA,ROUTINE_NAME,ROUTINE_TYPE,SHA2(ROUTINE_DEFINITION,256)
FROM information_schema.ROUTINES WHERE LOCATE('rm_outbox',LOWER(ROUTINE_DEFINITION))>0 OR LOCATE(?,LOWER(ROUTINE_DEFINITION))>0
ORDER BY ROUTINE_SCHEMA,ROUTINE_TYPE,ROUTINE_NAME`, 4, 1},
	{"events", `SELECT EVENT_SCHEMA,EVENT_NAME,STATUS,SHA2(EVENT_DEFINITION,256)
FROM information_schema.EVENTS WHERE LOCATE('rm_outbox',LOWER(EVENT_DEFINITION))>0 OR LOCATE(?,LOWER(EVENT_DEFINITION))>0
ORDER BY EVENT_SCHEMA,EVENT_NAME`, 4, 1},
	{"definition_visibility", `SELECT
(SELECT COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_DEFINITION IS NULL),
(SELECT COUNT(*) FROM information_schema.EVENTS WHERE EVENT_DEFINITION IS NULL)`, 2, 0},
	{"mdl_instrument", `SELECT ENABLED FROM performance_schema.setup_instruments
WHERE NAME='wait/lock/metadata/sql/mdl'`, 1, 0},
	{"mdl_losses", `SELECT VARIABLE_VALUE FROM performance_schema.global_status
WHERE BINARY VARIABLE_NAME='Performance_schema_metadata_lock_lost'`, 1, 0},
	{"mdl", `SELECT OBJECT_NAME,LOCK_TYPE,LOCK_DURATION,LOCK_STATUS,OWNER_THREAD_ID FROM performance_schema.metadata_locks
WHERE OBJECT_TYPE='TABLE' AND BINARY OBJECT_SCHEMA=DATABASE() AND BINARY OBJECT_NAME IN ` + f06TargetNames + `
ORDER BY OBJECT_NAME,LOCK_STATUS,OWNER_THREAD_ID,LOCK_TYPE,LOCK_DURATION`, 5, 1},
}

type f06CatalogReceipt struct {
	FormatVersion       int                     `json:"format_version"`
	SourceSHA           string                  `json:"source_sha,omitempty"`
	RunID               string                  `json:"run_id,omitempty"`
	ExpectedTargetHash  string                  `json:"expected_target_hash,omitempty"`
	SourceTargetHash    string                  `json:"source_target_hash,omitempty"`
	MySQLIdentitySHA256 string                  `json:"mysql_identity_sha256,omitempty"`
	RetainedNameSHA256  string                  `json:"retained_name_sha256,omitempty"`
	ReadOnly            bool                    `json:"read_only"`
	CatalogOnly         bool                    `json:"f06_catalog_only"`
	ObservationsAtomic  bool                    `json:"observations_atomic"`
	FreezeVerified      bool                    `json:"freeze_verified"`
	Complete            bool                    `json:"complete"`
	QueryCount          int                     `json:"query_count"`
	ConnectionReleased  *bool                   `json:"connection_released"`
	DatabaseReleased    *bool                   `json:"database_released"`
	Measurements        *f06CatalogMeasurements `json:"measurements,omitempty"`
	ErrorCategory       string                  `json:"error_category"`
	FailureStage        string                  `json:"failure_stage"`
	QueryMySQLNumber    *uint16                 `json:"query_mysql_error_number,omitempty"`
}

type f06CatalogMeasurements struct {
	CurrentGrantsSHA256 string                    `json:"current_grants_sha256"`
	SampledAtMicros     uint64                    `json:"sampled_at_epoch_microseconds"`
	MySQLVersion        uint64                    `json:"mysql_version"`
	MySQLDirty          bool                      `json:"mysql_dirty"`
	MDLInstrument       bool                      `json:"mdl_instrument_enabled"`
	MDLLosses           uint64                    `json:"mdl_losses"`
	MDLStatus           map[string]uint64         `json:"mdl_status_counts"`
	UnseenRoutines      uint64                    `json:"unreadable_visible_routines"`
	UnseenEvents        uint64                    `json:"unreadable_visible_events"`
	Catalogs            map[string]catalogSummary `json:"catalogs"`
	OriginalTable       string                    `json:"original_kind"`
	RetainedTable       string                    `json:"retained_kind"`
	HistoryName         string                    `json:"history_kind"`
	ExpectedViewShape   bool                      `json:"expected_history_view_shape"`
}

func allowedF06Retained(name string) bool {
	return f06RetainedName.MatchString(name) && name != "rm_outbox" && name != "qs_rm_outbox_history"
}

func baseF06Catalog(b binding, retained string) f06CatalogReceipt {
	r := f06CatalogReceipt{FormatVersion: 1, ReadOnly: true, CatalogOnly: true, ErrorCategory: "input_invalid", FailureStage: "input"}
	if shaRE.MatchString(b.SHA) {
		r.SourceSHA = b.SHA
	}
	if runRE.MatchString(b.RunID) {
		r.RunID = b.RunID
	}
	if hashRE.MatchString(b.Expected) {
		r.ExpectedTargetHash = b.Expected
	}
	if allowedF06Retained(retained) {
		sum := sha256.Sum256([]byte(retained))
		r.RetainedNameSHA256 = hex.EncodeToString(sum[:])
	}
	return r
}

func (r *f06CatalogReceipt) fail(category, stage string, err error) {
	r.Complete = false
	r.Measurements = nil
	r.ErrorCategory = category
	r.FailureStage = stage
	if err != nil {
		var failure *readinessQueryFailure
		if errors.As(err, &failure) {
			r.ErrorCategory = failure.category
			r.QueryMySQLNumber = failure.number
		}
	}
}

func f06ObjectKind(row []sql.NullString) string {
	switch row[1].String {
	case "BASE TABLE":
		if row[2].String == "InnoDB" {
			return "innodb_table"
		}
		return "other_table"
	case "VIEW":
		return "view"
	default:
		return "other"
	}
}

func (m *f06CatalogMeasurements) applyCatalog(rows map[string][][]sql.NullString, retained string) error {
	m.OriginalTable, m.RetainedTable, m.HistoryName = "absent", "absent", "absent"
	kind := map[string]*string{"rm_outbox": &m.OriginalTable, retained: &m.RetainedTable, "qs_rm_outbox_history": &m.HistoryName}
	for _, row := range rows["objects"] {
		slot, present := kind[row[0].String]
		if !present || *slot != "absent" {
			return errors.New("invalid catalog object")
		}
		*slot = f06ObjectKind(row)
	}
	views, base := rows["view_options"], rows["owned_view_dependencies"]
	m.ExpectedViewShape = m.HistoryName == "view" && m.RetainedTable == "innodb_table" && m.OriginalTable == "absent" &&
		len(views) == 1 && views[0][0].String == "qs_rm_outbox_history" &&
		views[0][1].String == "INVOKER" && views[0][2].String == "NO" && hashRE.MatchString(views[0][3].String) &&
		len(base) == 1 && base[0][0].String == "qs" && base[0][1].String == retained
	instrument, losses, visibility := rows["mdl_instrument"], rows["mdl_losses"], rows["definition_visibility"]
	if len(instrument) != 1 || (instrument[0][0].String != "YES" && instrument[0][0].String != "NO") ||
		len(losses) != 1 || len(visibility) != 1 {
		return errors.New("invalid instrumentation or visibility")
	}
	for _, counter := range []struct {
		value string
		got   *uint64
	}{{losses[0][0].String, &m.MDLLosses}, {visibility[0][0].String, &m.UnseenRoutines}, {visibility[0][1].String, &m.UnseenEvents}} {
		n, err := strconv.ParseUint(counter.value, 10, 64)
		if err != nil {
			return err
		}
		*counter.got = n
	}
	m.MDLInstrument = instrument[0][0].String == "YES"
	m.MDLStatus = map[string]uint64{"granted": 0, "pending": 0, "other": 0}
	for _, row := range rows["mdl"] {
		switch row[3].String {
		case "GRANTED":
			m.MDLStatus["granted"]++
		case "PENDING":
			m.MDLStatus["pending"]++
		default:
			m.MDLStatus["other"]++
		}
	}
	return nil
}

func probeF06Catalog(ctx context.Context, db *sql.DB, cfg connection, b binding, retained string) (r f06CatalogReceipt) {
	r = baseF06Catalog(b, retained)
	if !validBinding(b) || !allowedF06Retained(retained) || cfg.Database != "qs" {
		return r
	}
	ctx, cancel := context.WithTimeout(ctx, totalLimit)
	defer cancel()
	conn, err := db.Conn(ctx)
	if err != nil {
		r.fail("connection_failed", "connect", nil)
		return r
	}
	defer func() {
		released := conn.Close() == nil
		r.ConnectionReleased = &released
		if !released {
			r.fail("connection_release_failed", "connection_release", nil)
		}
	}()
	r.QueryCount++
	before, err := readinessReadIdentity(ctx, conn)
	if err != nil {
		r.fail("identity_read_failed", "identity_before", nil)
		return r
	}
	actual := hashText(cfg.Host, strconv.Itoa(cfg.Port), cfg.Database, before.UUID)
	if before.Database != "qs" || actual != b.Expected {
		r.fail("target_hash_mismatch", "identity_before", nil)
		return r
	}
	r.SourceTargetHash = actual

	read := func(stage, query string, width int, args ...any) ([][]sql.NullString, bool) {
		r.QueryCount++
		result, err := readinessRows(ctx, conn, query, width, args...)
		if err != nil {
			category := "query_failed"
			if err.Error() == "metadata_invalid" || err.Error() == "metadata_truncated" {
				category = err.Error()
			}
			r.fail(category, stage, err)
			return nil, false
		}
		return result, true
	}
	grants, ok := read("global_grants", currentSQL, 1)
	if !ok {
		return r
	}
	text := make([]string, 0, len(grants))
	for _, row := range grants {
		text = append(text, row[0].String)
	}
	if allowed, known := unrestricted(text); !allowed || !known {
		r.fail("grants_unverified", "global_grants", nil)
		return r
	}
	ledger, ok := read("ledger", readinessMigrationSQL, 2)
	if !ok {
		return r
	}
	if len(ledger) != 1 {
		r.fail("metadata_invalid", "ledger", nil)
		return r
	}
	version, vErr := strconv.ParseUint(ledger[0][0].String, 10, 64)
	dirty, dErr := strconv.ParseBool(ledger[0][1].String)
	if vErr != nil || dErr != nil {
		r.fail("metadata_invalid", "ledger", nil)
		return r
	}

	measurements := &f06CatalogMeasurements{
		MySQLVersion: version, MySQLDirty: dirty,
		CurrentGrantsSHA256: summarizeCatalog(grants).Digest,
		Catalogs:            map[string]catalogSummary{},
	}
	catalog := make(map[string][][]sql.NullString, len(f06CatalogQueries))
	for _, q := range f06CatalogQueries {
		args := make([]any, q.binds)
		for index := range args {
			args[index] = retained
		}
		rows, ok := read(q.name, q.sql+" LIMIT 1001", q.width, args...)
		if !ok {
			return r
		}
		catalog[q.name] = rows
		measurements.Catalogs[q.name] = summarizeCatalog(rows)
	}
	if err := measurements.applyCatalog(catalog, retained); err != nil {
		r.fail("metadata_invalid", "catalog", nil)
		return r
	}
	if before.PerformanceSchema != 1 {
		measurements.MDLInstrument = false
	}
	timeRows, ok := read("sample_time", "SELECT CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED)", 1)
	if !ok {
		return r
	}
	if len(timeRows) != 1 {
		r.fail("metadata_invalid", "sample_time", nil)
		return r
	}
	measurements.SampledAtMicros, err = strconv.ParseUint(timeRows[0][0].String, 10, 64)
	if err != nil || measurements.SampledAtMicros == 0 {
		r.fail("metadata_invalid", "sample_time", nil)
		return r
	}
	r.QueryCount++
	after, err := readinessReadIdentity(ctx, conn)
	if err != nil || before != after {
		r.fail("session_identity_changed", "identity_after", nil)
		return r
	}
	identity, _ := json.Marshal([]string{"mysql_server_selected_v1", before.UUID, before.Database})
	sum := sha256.Sum256(identity)
	r.MySQLIdentitySHA256 = hex.EncodeToString(sum[:])
	r.Measurements = measurements
	r.Complete, r.ErrorCategory, r.FailureStage = true, "none", "none"
	return r
}

func runF06Catalog(retained string, get func(string) string, out io.Writer) int {
	_ = mysql.SetLogger(&mysql.NopLogger{})
	b := binding{SHA: get("PROFILE_SOURCE_SHA"), RunID: get("PROFILE_RUN_ID"), Expected: get("PROFILE_EXPECTED_TARGET_HASH")}
	r := baseF06Catalog(b, retained)
	if validBinding(b) && allowedF06Retained(retained) {
		cfg, ok := envConnection(get)
		if !ok || cfg.Database != "qs" {
			r.fail("connection_input_invalid", "input", nil)
		} else if connector, err := mysqltls.NewConnector(mysqlConfig(cfg)); err != nil {
			r.fail("connection_config_failed", "connect", nil)
		} else {
			db := sql.OpenDB(connector)
			db.SetMaxOpenConns(1)
			db.SetMaxIdleConns(1)
			r = probeF06Catalog(context.Background(), db, cfg, b, retained)
			released := db.Close() == nil
			r.DatabaseReleased = &released
			if !released {
				r.fail("database_release_failed", "database_release", nil)
			}
		}
	}
	if json.NewEncoder(out).Encode(r) != nil || !r.Complete {
		return 1
	}
	return 0
}
