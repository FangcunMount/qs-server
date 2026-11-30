//go:build integration

package aibridge

import (
	"crypto/sha256"
	"database/sql"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	mysql "github.com/go-sql-driver/mysql"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

func TestF02NativeExposition(t *testing.T) {
	output := os.Getenv("F02_EXP_REPORT_DIR")
	if !filepath.IsAbs(output) {
		t.Fatal("fixture requires an absolute artifact directory")
	}
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	cfg, err := mysql.ParseDSN(os.Getenv("QS_AI_MQ_TEST_DSN"))
	must(err)
	if cfg.Net != "tcp" || cfg.Addr != "127.0.0.1:3306" || cfg.DBName != "qs_bridge_test" {
		t.Fatal("fixture requires the hosted job's loopback MySQL service")
	}
	db, err := sql.Open("mysql", cfg.FormatDSN())
	must(err)
	defer db.Close()
	var initial int
	must(db.QueryRowContext(t.Context(), "SELECT COUNT(*) FROM ai_messaging_operations").Scan(&initial))
	if initial != 0 {
		t.Fatal("fixture schema already contains commands")
	}
	run := func(query string, args ...any) {
		t.Helper()
		_, err := db.ExecContext(t.Context(), query, args...)
		must(err)
	}
	registry := prometheus.NewRegistry()
	must(registry.Register(newMessagingCollector(db)))
	handler := promhttp.HandlerFor(registry, promhttp.HandlerOpts{})
	names := []string{
		"verified_anchor_commands", "verified_anchor_awaiting_command_receipts",
		"unverified_transaction_anchors", "awaiting_command_receipts", "observation_available",
	}
	capture := func(name string, want ...int) {
		t.Helper()
		recorder := httptest.NewRecorder()
		handler.ServeHTTP(recorder, httptest.NewRequest("GET", "/metrics", nil))
		if recorder.Code != 200 {
			t.Fatalf("metric scrape returned %d", recorder.Code)
		}
		samples := map[string]string{}
		for _, line := range strings.Split(recorder.Body.String(), "\n") {
			fields := strings.Fields(line)
			if len(fields) == 2 && strings.HasPrefix(fields[0], "qs_server_ai_mq_") {
				samples[strings.TrimPrefix(fields[0], "qs_server_ai_mq_")] = fields[1]
			}
		}
		for index, metric := range names {
			value, present := samples[metric]
			if (want[index] < 0 && present) || (want[index] >= 0 && (!present || value != strconv.Itoa(want[index]))) {
				t.Fatalf("%s: %s=%q (present %v), want %d", name, metric, value, present, want[index])
			}
		}
		must(os.WriteFile(filepath.Join(output, name+".prom"), recorder.Body.Bytes(), 0o600))
	}

	capture("empty", 0, 0, 0, 0, 1)
	add := func(id, decision string, withAnchor bool) {
		t.Helper()
		key := sha256.Sum256([]byte(id))
		run(`INSERT INTO ai_messaging_operations(command_id,kind,body_sha256,organization_id,subject_id,resource_id,
			aggregate_key,aggregate_sequence,decision,created_at)
			VALUES(?,1,?,1,'fixture',?,?,1,?,UTC_TIMESTAMP(6))`, id, strings.Repeat("a", 64), id, id, decision)
		if !withAnchor {
			return
		}
		run(`INSERT INTO rm_tx_execution(execution_key,request_key,owner,operation_id,writer_epoch,fence,token,plan,state,lease_until)
			VALUES(?,?,'qs.mysql',?,'fixture',1,?,?,'committed',UTC_TIMESTAMP(6))`, key[:], key[:], id, key[:], []byte("fixture"))
		run("INSERT INTO rm_tx_witness(execution_key,branch_key,reference,state) VALUES(?,?,?,'committed')",
			key[:], key[:], []byte("fixture-reference"))
		run(`INSERT INTO ai_messaging_archive(producer,destination,message_id,organization_id,frozen_payload,
			first_wire,execution_key,branch_key,reference) VALUES('qs-server','qs-ai',?,1,?,?,?,?,?)`,
			id, []byte("fixture"), []byte("fixture"), key[:], key[:], []byte("fixture-reference"))
	}
	add("fixture-accepted", "accepted", true)
	add("fixture-pending", "", true)
	add("fixture-held", "held", true)
	capture("complete", 3, 2, 0, 2, 1)

	add("fixture-historical", "accepted", false)
	conflict := sha256.Sum256([]byte("fixture-pending"))
	run("UPDATE rm_tx_witness SET reference='fixture-conflict' WHERE execution_key=?", conflict[:])
	capture("mixed_pending", 2, 1, 2, -1, 0)
	run("UPDATE ai_messaging_operations SET decision='accepted' WHERE command_id='fixture-held'")
	capture("mixed_zero", 2, 0, 2, -1, 0)

	run("DELETE FROM ai_messaging_operations WHERE command_id='fixture-historical'")
	run("UPDATE rm_tx_witness SET reference='fixture-reference' WHERE execution_key=?", conflict[:])
	run("DROP TABLE ai_messaging_quarantine")
	capture("late_query_failure", -1, -1, -1, -1, 0)
}
