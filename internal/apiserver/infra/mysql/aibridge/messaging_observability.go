package aibridge

import (
	"context"
	"database/sql"
	"errors"
)

func MessagingSnapshot(ctx context.Context, db *sql.DB) (map[string]float64, error) {
	values, _, err := ObserveMessagingSnapshot(ctx, db)
	return values, err
}

// CommandReceiptCoverage counts only commands with a verified committed anchor.
type CommandReceiptCoverage struct {
	VerifiedCommands  uint64
	AwaitingReceipts  uint64
	UnverifiedAnchors uint64
}

func ObserveMessagingSnapshot(ctx context.Context, db *sql.DB) (map[string]float64, *uint64, error) {
	values, coverage, err := ObserveMessagingSnapshotWithCoverage(ctx, db)
	if coverage == nil {
		return values, nil, err
	}
	return values, &coverage.UnverifiedAnchors, err
}

// ObserveMessagingSnapshotWithCoverage uses one consistent read-only transaction.
// Proven gaps suppress the full snapshot but preserve the measured verified subset.
func ObserveMessagingSnapshotWithCoverage(ctx context.Context, db *sql.DB) (map[string]float64, *CommandReceiptCoverage, error) {
	if db == nil {
		return nil, nil, errors.New("MQ observation storage unavailable")
	}
	tx, err := db.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelRepeatableRead, ReadOnly: true})
	if err != nil {
		return nil, nil, err
	}
	defer func() { _ = tx.Rollback() }()
	// Retired publication queues are not backlog. This count is based on the
	// current operations and their own committed transaction archive.
	var commands uint64
	var held, oldest float64
	var coverage CommandReceiptCoverage
	err = tx.QueryRowContext(ctx, `SELECT /*+ MAX_EXECUTION_TIME(1000) */
 COUNT(*), COALESCE(SUM(anchor_verified),0),
 COALESCE(SUM(anchor_verified=1 AND decision NOT IN ('accepted','rejected')),0),
 COALESCE(SUM(decision='held'),0),
 COALESCE(GREATEST(MAX(CASE WHEN decision NOT IN ('accepted','rejected') THEN
 TIMESTAMPDIFF(MICROSECOND,created_at,UTC_TIMESTAMP(6)) END),0)/1000000,0)
 FROM (
  SELECT o.decision, o.created_at, CASE WHEN a.message_id IS NOT NULL AND e.execution_key IS NOT NULL
   AND w.branch_key IS NOT NULL AND e.state='committed' AND w.state='committed'
   AND w.reference=a.reference THEN 1 ELSE 0 END AS anchor_verified
  FROM ai_messaging_operations o
  LEFT JOIN ai_messaging_archive a ON a.producer='qs-server' AND a.destination='qs-ai'
   AND a.message_id=CAST(o.command_id AS BINARY)
  LEFT JOIN rm_tx_execution e ON e.execution_key=a.execution_key AND e.owner='qs.mysql'
  LEFT JOIN rm_tx_witness w ON w.execution_key=a.execution_key AND w.branch_key=a.branch_key
  WHERE o.retired=FALSE AND o.kind IN (1,2,3,4,5)
 ) command_anchors`).Scan(&commands, &coverage.VerifiedCommands, &coverage.AwaitingReceipts, &held, &oldest)
	if err != nil {
		return nil, nil, err
	}
	coverage.UnverifiedAnchors = commands - coverage.VerifiedCommands
	if coverage.UnverifiedAnchors != 0 {
		return nil, &coverage, ErrMessagingLedgerIntegrity
	}
	values := map[string]float64{
		"committed_commands":                      float64(coverage.VerifiedCommands),
		"awaiting_command_receipts":               float64(coverage.AwaitingReceipts),
		"held_command_receipts":                   held,
		"oldest_awaiting_command_receipt_seconds": oldest,
	}
	var inboxHeld float64
	if err = tx.QueryRowContext(ctx, "SELECT /*+ MAX_EXECUTION_TIME(1000) */ COUNT(*) FROM ai_messaging_inbox WHERE outcome='held'").Scan(&inboxHeld); err != nil {
		return nil, nil, err
	}
	values["held_inbox_events"] = inboxHeld
	for _, code := range []string{"authentication_failed", "identity_conflict", "technical_budget_exhausted", "failed_delivery"} {
		var n float64
		if err = tx.QueryRowContext(ctx, "SELECT /*+ MAX_EXECUTION_TIME(1000) */ COUNT(*) FROM ai_messaging_quarantine WHERE code=?", code).Scan(&n); err != nil {
			return nil, nil, err
		}
		values["quarantine_"+code+"_records"] = n
	}
	technical, err := collectTechnicalObservations(ctx, tx)
	if err != nil {
		return nil, nil, err
	}
	for kind, value := range technical {
		values[kind] = value
	}
	return values, &coverage, nil
}
