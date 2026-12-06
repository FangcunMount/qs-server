package runtimeclosure

import (
	"database/sql"
	"os"
	"testing"
	"time"

	domain "github.com/FangcunMount/qs-server/internal/apiserver/domain/modelcatalog"
	catalog "github.com/FangcunMount/qs-server/internal/apiserver/infra/mongo/modelcatalog"
	port "github.com/FangcunMount/qs-server/internal/apiserver/port/modelcatalog"
	migrationpkg "github.com/FangcunMount/qs-server/internal/pkg/migration"
	"github.com/FangcunMount/reliable-messaging/message"
	_ "github.com/go-sql-driver/mysql"
	"github.com/stretchr/testify/require"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/bson/primitive"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
)

func TestM1OwnedDeveloperBootstrap(t *testing.T) {
	const sqlName = "qs_runtime_closure_20261110"
	const mongoName = "qs_m1_test"
	sqlDB, err := sql.Open("mysql", os.Getenv("M1_TEST_SQL_DSN"))
	require.NoError(t, err)
	defer sqlDB.Close()
	client, err := mongo.Connect(t.Context(), options.Client().ApplyURI(os.Getenv("M1_TEST_MONGO_URI")))
	require.NoError(t, err)
	defer client.Disconnect(t.Context())

	pair := runtimeClosurePristinePair(t, sqlDB, sqlName, client, mongoName)
	_, _, err = migrationpkg.NewMigrator(sqlDB, pair.MySQLConfig(false)).Run()
	require.NoError(t, err)
	_, _, err = migrationpkg.NewMongoMigrator(client, pair.MongoConfig(false)).Run()
	require.NoError(t, err)
	_, err = sqlDB.ExecContext(t.Context(), "INSERT INTO rm_tx_binding VALUES(?,?,?,1)", "qs.mysql", "qs-dev-mysql", "dev-1")
	require.NoError(t, err)
	_, err = client.Database(mongoName).Collection("rm_tx_binding").InsertOne(t.Context(), bson.M{"_id": "qs.mongo", "store_id": "qs-dev-mongo", "writer_epoch": "dev-1", "schema_version": 1})
	require.NoError(t, err)
	sqlVersion, mongoVersion, _, err := migrationpkg.EmbeddedMigrationResources()
	require.NoError(t, err)
	require.EqualValues(t, 111, sqlVersion)
	require.EqualValues(t, 44, mongoVersion)
	repo := catalog.NewRepository(client.Database(mongoName))
	require.NoError(t, repo.UpsertPublishedModel(t.Context(), &port.PublishedModel{
		Kind: domain.KindScale, Code: "M1-OWNED-CATALOG", Version: "1", Title: "M1 isolated catalog fixture",
		ReleaseStatus: domain.ReleaseStatusActive, DefinitionV2: &domain.Definition{},
		QuestionnaireCode: "M1-OWNED-QUESTIONNAIRE", QuestionnaireVersion: "1",
	}))
	now := time.Now().UTC().Truncate(time.Millisecond)
	fixture, err := message.New(message.Input{
		Producer: "qs-server", ID: "f06-retained-oci-fixture", Destination: "qs.evaluation.lifecycle",
		EventType: "evaluation.retry_requested", SchemaVersion: "v1", Scope: "org:3", ContentType: "application/json",
		OccurredAt: now.Format(time.RFC3339Nano), Payload: []byte("{\"fixture\":true}"),
	})
	require.NoError(t, err)
	in, fingerprint := fixture.Input(), fixture.Fingerprint()
	_, err = sqlDB.ExecContext(t.Context(), `INSERT INTO rm_outbox
        (producer,message_id,destination,event_type,schema_version,scope,content_type,occurred_at,payload,fingerprint,state,next_attempt_at,version,attempt_count,transport_confirmed_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,'published',?,2,1,?)`,
		in.Producer, in.ID, in.Destination, in.EventType, in.SchemaVersion, in.Scope, in.ContentType, in.OccurredAt, in.Payload, fingerprint[:], now, now)
	require.NoError(t, err)
	_, err = client.Database(mongoName).Collection("rm_outbox").InsertOne(t.Context(), bson.D{
		{Key: "_id", Value: bson.D{{Key: "producer", Value: in.Producer}, {Key: "message_id", Value: in.ID}, {Key: "destination", Value: in.Destination}}},
		{Key: "producer", Value: in.Producer}, {Key: "message_id", Value: in.ID}, {Key: "destination", Value: in.Destination},
		{Key: "event_type", Value: in.EventType}, {Key: "schema_version", Value: in.SchemaVersion}, {Key: "scope", Value: in.Scope},
		{Key: "content_type", Value: in.ContentType}, {Key: "occurred_at", Value: in.OccurredAt},
		{Key: "payload", Value: primitive.Binary{Data: in.Payload}}, {Key: "fingerprint", Value: primitive.Binary{Data: fingerprint[:]}},
		{Key: "state", Value: "published"}, {Key: "version", Value: 2}, {Key: "attempt_count", Value: 1}, {Key: "transport_confirmed_at", Value: now},
	})
	require.NoError(t, err)
	t.Log("M1 owned schema pair, both fixture bindings and the synthetic catalog record installed")
}
