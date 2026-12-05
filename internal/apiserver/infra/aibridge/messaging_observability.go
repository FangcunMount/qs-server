package aibridge

import (
	"context"
	"database/sql"
	"time"

	store "github.com/FangcunMount/qs-server/internal/apiserver/infra/mysql/aibridge"
	"github.com/prometheus/client_golang/prometheus"
)

// Explicit runtime registration, pull-based collection, no observer task or pool.
type messagingCollector struct {
	db           *sql.DB
	descriptions map[string]*prometheus.Desc
}

func newMessagingCollector(db *sql.DB) *messagingCollector {
	descriptions := map[string]string{
		"observations_history_complete":                 "Recorded observations do not reconstruct missing history.",
		"observations_recording_since_epoch_seconds":    "UTC recording start of durable observation coverage.",
		"recorded_duplicate_event":                      "Committed duplicate event observations since installation.",
		"recorded_payload_fetch_unavailable":            "Durably recorded failed remote reference reads.",
		"recorded_payload_fetch_reference_mismatch":     "Durably recorded fetched reference mismatches.",
		"recorded_payload_fetch_workload_denied":        "Durably recorded remote workload refusals.",
		"recorded_payload_serve_reference_mismatch":     "Durably recorded local reference mismatches.",
		"recorded_payload_serve_workload_denied":        "Durably recorded local workload refusals.",
		"recorded_payload_serve_storage_unavailable":    "Durably recorded local storage failures.",
		"observation_available":                         "Whether the complete committed MQ state snapshot is available.",
		"unverified_transaction_anchors":                "Observed active commands with missing or conflicting transaction anchors.",
		"verified_anchor_commands":                      "Non-retired commands with matching committed transaction evidence; excludes unverified anchors.",
		"verified_anchor_awaiting_command_receipts":     "Commands awaiting a terminal AI receipt within the verified anchor subset.",
		"committed_commands":                            "Current commands with committed transaction evidence.",
		"awaiting_command_receipts":                     "Current commands without an accepted or rejected AI receipt.",
		"held_command_receipts":                         "Current commands whose latest admission receipt is held.",
		"oldest_awaiting_command_receipt_seconds":       "Age of the oldest current command awaiting AI admission.",
		"held_inbox_events":                             "Technically held Inbox events, separate from command admission receipts.",
		"quarantine_authentication_failed_records":      "Retained authentication-failure records, not lifetime errors.",
		"quarantine_identity_conflict_records":          "Retained identity-conflict records.",
		"quarantine_technical_budget_exhausted_records": "Retained technical budget quarantine records.",
		"quarantine_failed_delivery_records":            "Retained failed-delivery quarantine records.",
		"duplicate_observations_available":              "Whether durable duplicate observations exist.",
		"payload_error_observations_available":          "Whether durable payload error observations exist.",
	}
	c := &messagingCollector{db: db, descriptions: map[string]*prometheus.Desc{}}
	for name, help := range descriptions {
		c.descriptions[name] = prometheus.NewDesc("qs_server_ai_mq_"+name, help, nil, nil)
	}
	return c
}
func (c *messagingCollector) Describe(ch chan<- *prometheus.Desc) {
	for _, desc := range c.descriptions {
		ch <- desc
	}
}
func (c *messagingCollector) Collect(ch chan<- prometheus.Metric) {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	values, coverage, err := store.ObserveMessagingSnapshotWithCoverage(ctx, c.db)
	if coverage != nil {
		ch <- prometheus.MustNewConstMetric(c.descriptions["unverified_transaction_anchors"], prometheus.GaugeValue, float64(coverage.UnverifiedAnchors))
		ch <- prometheus.MustNewConstMetric(c.descriptions["verified_anchor_commands"], prometheus.GaugeValue, float64(coverage.VerifiedCommands))
		ch <- prometheus.MustNewConstMetric(c.descriptions["verified_anchor_awaiting_command_receipts"], prometheus.GaugeValue, float64(coverage.AwaitingReceipts))
	}
	if err != nil {
		ch <- prometheus.MustNewConstMetric(c.descriptions["observation_available"], prometheus.GaugeValue, 0)
		return
	}
	values["observation_available"] = 1
	for name, value := range values {
		if desc := c.descriptions[name]; desc != nil {
			ch <- prometheus.MustNewConstMetric(desc, prometheus.GaugeValue, value)
		}
	}
}
